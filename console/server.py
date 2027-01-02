"""The HTTP server: stdlib ThreadingHTTPServer, a JSON API and the static files in console/static/."""

from __future__ import annotations

import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from . import api
from .context import STATIC, Context
from .security import MAX_BODY, PathRefused, Policy, confine, security_headers

STATIC_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".json": "application/json", ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml", ".png": "image/png",
                ".ttf": "font/ttf", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8", ".ico": "image/x-icon"}
SW_HEADERS = {"Service-Worker-Allowed": "/"}


class Handler(BaseHTTPRequestHandler):
    server_version = "dac-console"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    ctx: Context
    policy: Policy

    # quiet: the default handler logs every request to stderr
    def log_message(self, fmt, *args):  # noqa: D401
        pass

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "no-cache")
        for k, v in {**security_headers(self.policy.frame_origins), **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def _gate(self, method: str):
        d = self.policy.check(method, self.headers)
        if not d.ok:
            self._json(d.status, {"error": d.message})
            return None
        return d

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        d = self._gate("GET")
        if d is None:
            return
        parts = urlsplit(self.path)
        path = parts.path
        if path.startswith("/api/"):
            query = dict(parse_qsl(parts.query, keep_blank_values=True)[:20])
            if path == "/api/session":
                req = api.Req(query, {}, d.author)
                return self._json(200, api.session(self.ctx, req, self.policy.csrf, d.remote))
            if path.startswith("/api/design/") and path.endswith(".stl"):     # the one binary answer: a baked mesh
                from . import designfeed
                data = designfeed.mesh(self.ctx, path)
                if data is None:
                    return self._json(404, {"error": "no such mesh"})
                return self._send(200, data, "model/stl")
            status, obj = api.dispatch(self.ctx, "GET", path, query, {}, d.author)
            return self._json(status, obj)
        self._static(path)

    def do_POST(self):
        d = self._gate("POST")
        if d is None:
            return
        parts = urlsplit(self.path)
        if not parts.path.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "bad Content-Length"})
        if length < 0 or length > MAX_BODY:
            return self._json(413, {"error": "request body too large"})
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"error": "body is not valid JSON"})
        if not isinstance(body, dict):
            return self._json(400, {"error": "body must be a JSON object"})
        status, obj = api.dispatch(self.ctx, "POST", parts.path, {}, body, d.author)
        self._json(status, obj)

    def do_PUT(self):
        self._json(405, {"error": "method not allowed"})

    do_DELETE = do_PATCH = do_PUT

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        try:
            target = confine(STATIC, rel)
        except PathRefused:
            return self._json(404, {"error": "not found"})
        if not target.is_file() or target.suffix.lower() not in STATIC_TYPES:
            return self._json(404, {"error": "not found"})
        extra = SW_HEADERS if target.name == "sw.js" else None
        self._send(200, target.read_bytes(), STATIC_TYPES[target.suffix.lower()], extra)


def make_server(ctx: Context, policy: Policy, bind: str = "127.0.0.1") -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"ctx": ctx, "policy": policy})
    srv = ThreadingHTTPServer((bind, policy.port), handler)
    srv.daemon_threads = True
    return srv
