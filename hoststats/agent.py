"""The stats agent: this machine's hoststats snapshot on ONE read-only HTTP endpoint, GET /v1/stats.

Why it exists: the console shows RAM, VRAM, disk, CPU and headroom only for the machine it runs on. A worker for another
machine only talks to that machine's Ollama API, so the console cannot see the rest. Run this agent on that machine and
point the worker's `stats:` entry (sandbox/workers.yaml) at it.

What it does and does not do:
  * Exactly one route, GET /v1/stats. Everything else is 404 (unknown path) or 405 (other methods). The query string is
    never read, a request body is never read (a GET that announces one is refused), and no request value changes what
    is measured or returned.
  * The reply is the existing hoststats snapshot (SysStats) plus uptime and input idle. The host name is never sent;
    only the configured `label`.
  * A bearer token from a file is required on every request (constant-time compare, 401 otherwise). The token is read
    once at start. A missing, empty or short token file means the agent refuses to start.
  * Per-client rate limit (and a stricter one for failed tokens), a cap on simultaneous connections, short socket
    timeouts, a cap on the response size. HTTP/1.0 and Connection: close, so there are no kept-alive requests.
  * It runs no program and evaluates nothing. It only reads system numbers through hoststats.sysinfo.
  * Standard library only. Works on Windows and Linux; without an NVIDIA GPU the VRAM and GPU fields are null/unavailable.
"""

from __future__ import annotations

import hmac
import json
import os
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .sysinfo import SAMPLE_EVERY_S, Reader, SysStats, default_models_dir

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 11500
ROUTE = "/v1/stats"
SCHEMA = 1
MAX_RESPONSE_BYTES = 64 * 1024
MIN_TOKEN_LEN = 16
MAX_TOKEN_LEN = 512
SOCKET_TIMEOUT_S = 5.0
MAX_LABEL = 64
CONFIG_KEYS = {"bind", "port", "token_file", "label", "models_dir", "rate_per_minute", "max_connections"}


class AgentError(ValueError):
    pass


def default_dir() -> Path:
    return Path(os.path.expanduser("~")) / ".dac-stats-agent"


@dataclass
class AgentConfig:
    bind: str = DEFAULT_BIND
    port: int = DEFAULT_PORT
    token_file: Path | None = None
    label: str = ""
    models_dir: str = ""
    rate_per_minute: int = 60       # requests per client address per minute
    max_connections: int = 8        # simultaneous connections being served


def load_config(path: str | Path | None = None, overrides: dict | None = None) -> AgentConfig:
    """Defaults, then the JSON config file, then command line values (None means not given)."""
    p = Path(path) if path else default_dir() / "config.json"
    doc: dict = {}
    if p.is_file():
        try:
            doc = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise AgentError(f"cannot read config {p}: {exc}") from None
        if not isinstance(doc, dict):
            raise AgentError(f"config {p} must be a JSON object")
    elif path:
        raise AgentError(f"config file not found: {p}")
    unknown = set(doc) - CONFIG_KEYS
    if unknown:
        raise AgentError(f"unknown config keys: {', '.join(sorted(unknown))}")
    merged = {**doc, **{k: v for k, v in (overrides or {}).items() if v is not None}}
    cfg = AgentConfig()
    cfg.bind = str(merged.get("bind", cfg.bind))
    port = merged.get("port", cfg.port)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise AgentError("port must be a whole number from 1 to 65535")
    cfg.port = port
    cfg.token_file = Path(os.path.expanduser(str(merged["token_file"]))) if merged.get("token_file") else default_dir() / "token"
    label = str(merged.get("label") or "").strip()
    if len(label) > MAX_LABEL or any(ord(c) < 32 for c in label):
        raise AgentError(f"label must be plain text of at most {MAX_LABEL} characters")
    cfg.label = label
    cfg.models_dir = os.path.expanduser(str(merged.get("models_dir") or "")) or default_models_dir_guess()
    for key in ("rate_per_minute", "max_connections"):
        v = merged.get(key, getattr(cfg, key))
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 10000:
            raise AgentError(f"{key} must be a whole number from 1 to 10000")
        setattr(cfg, key, v)
    try:
        socket.getaddrinfo(cfg.bind, cfg.port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except OSError:
        raise AgentError(f"bind must be an IP address, got {cfg.bind!r}") from None
    return cfg


def default_models_dir_guess() -> str:
    """OLLAMA_MODELS, else the per-user default folder, if it exists. Empty when neither does."""
    env = os.environ.get("OLLAMA_MODELS", "")
    for cand in (env, str(Path(os.path.expanduser("~")) / ".ollama" / "models")):
        if cand and default_models_dir(cand) is not None:
            return cand
    return ""


def read_token(path: Path) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        raise AgentError(f"cannot read the token file {path}: {exc.strerror or exc}") from None
    if not MIN_TOKEN_LEN <= len(text) <= MAX_TOKEN_LEN or not text.isprintable() or any(c.isspace() for c in text):
        raise AgentError(f"the token in {path} must be {MIN_TOKEN_LEN} to {MAX_TOKEN_LEN} printable characters with no spaces")
    return text


class RateLimiter:
    """At most `limit` events per `window` seconds per key. Remembers a bounded number of keys."""

    def __init__(self, limit: int, window: float = 60.0, clock=time.monotonic, max_keys: int = 1024):
        self.limit, self.window, self.clock, self.max_keys = limit, window, clock, max_keys
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque:
        q = self._hits.setdefault(key, deque())
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(self._hits) > self.max_keys:
            for k in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window]:
                self._hits.pop(k, None)
            while len(self._hits) > self.max_keys:
                self._hits.pop(next(iter(self._hits)), None)
            q = self._hits.setdefault(key, q)
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key, self.clock())) >= self.limit

    def hit(self, key: str) -> bool:
        """Record one event. False when the key is over its limit (the event is not counted then)."""
        with self._lock:
            now = self.clock()
            q = self._recent(key, now)
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True


def build_payload(stats: SysStats, label: str = "", clock=time.time) -> dict:
    """The one document: the hoststats snapshot, plus uptime and input idle. No host name, no paths."""
    snap = dict(stats.snapshot())
    rd = stats.reader
    try:
        idle = rd.input_idle_seconds()
    except Exception:
        idle = None
    return {"schema": SCHEMA, "label": label or None, "generated": clock(), **snap,
            "uptime_s": rd.uptime_seconds() if hasattr(rd, "uptime_seconds") else None,
            "input_idle_s": None if idle is None else round(idle, 1)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"      # one request per connection
    server_version = "dac-stats-agent"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_S
    server: StatsServer

    def log_message(self, fmt, *args):  # quiet: nothing about requests is logged
        pass

    def _send(self, status: int, obj: dict, extra: dict | None = None) -> None:
        self._send_raw(status, json.dumps(obj, separators=(",", ":")).encode("utf-8"), extra)

    def _send_raw(self, status: int, body: bytes, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization") or ""
        scheme, _, given = header.partition(" ")
        given = given.strip()
        ok = scheme.lower() == "bearer" and hmac.compare_digest(given.encode("utf-8", "replace"), self.server.token_bytes)
        return ok

    def do_GET(self):
        srv = self.server
        client = self.client_address[0]
        if not srv.limiter.hit(client):
            self._send(429, {"error": "too many requests"}, {"Retry-After": "30"})
            return
        if srv.fail_limiter.blocked(client):
            self._send(429, {"error": "too many failed attempts"}, {"Retry-After": "60"})
            return
        if not self._authorized():
            srv.fail_limiter.hit(client)
            self._send(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Bearer realm="stats"'})
            return
        if self.path != ROUTE:
            self._send(404, {"error": "not found"})
            return
        if self.headers.get("Content-Length") not in (None, "", "0") or self.headers.get("Transfer-Encoding"):
            self._send(400, {"error": "a request body is not accepted"})
            return
        try:
            body = json.dumps(build_payload(srv.stats, srv.label), separators=(",", ":")).encode("utf-8")
        except Exception:
            self._send(500, {"error": "stats unavailable"})
            return
        if len(body) > srv.max_response:
            self._send(500, {"error": "response too large"})
            return
        self._send_raw(200, body)

    def _refuse_method(self):
        self._send(405, {"error": "method not allowed"}, {"Allow": "GET"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _refuse_method


class StatsServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, addr: tuple[str, int], token: str, stats: SysStats, label: str = "", rate_per_minute: int = 60, max_connections: int = 8,
                 max_response: int = MAX_RESPONSE_BYTES, clock=time.monotonic):
        if not MIN_TOKEN_LEN <= len(token):
            raise AgentError(f"the token must be at least {MIN_TOKEN_LEN} characters")
        self.address_family = socket.AF_INET6 if ":" in addr[0] else socket.AF_INET
        self.token_bytes = token.encode("utf-8")
        self.stats, self.label, self.max_response = stats, label, max_response
        self.limiter = RateLimiter(rate_per_minute, 60.0, clock)
        self.fail_limiter = RateLimiter(10, 60.0, clock)
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(addr, Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)   # too many at once: drop it, nothing is read
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_server(cfg: AgentConfig, token: str, reader: Reader | None = None, repo: Path | None = None) -> StatsServer:
    models = Path(cfg.models_dir) if cfg.models_dir else None
    stats = SysStats(repo or Path(__file__).resolve().parent.parent, models if models and models.is_dir() else None, reader)
    return StatsServer((cfg.bind, cfg.port), token, stats, cfg.label, cfg.rate_per_minute, cfg.max_connections)


def _sampler(stats: SysStats, stop: threading.Event) -> None:
    """Keeps the CPU reading (a difference between two samples) and the 30 minute history filled between requests."""
    while not stop.is_set():
        try:
            stats.snapshot()
        except Exception:
            pass
        stop.wait(SAMPLE_EVERY_S)


def serve(cfg: AgentConfig) -> int:
    token = read_token(cfg.token_file)  # type: ignore[arg-type]
    try:
        srv = make_server(cfg, token)
    except OSError as exc:
        raise AgentError(f"cannot listen on {cfg.bind}:{cfg.port}: {exc.strerror or exc}") from None
    stop = threading.Event()
    threading.Thread(target=_sampler, args=(srv.stats, stop), daemon=True).start()
    print(f"stats agent listening on {cfg.bind}:{cfg.port} (GET {ROUTE}, bearer token from {cfg.token_file})", flush=True)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
    return 0
