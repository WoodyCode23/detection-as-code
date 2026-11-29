"""Client side of the stats agent (hoststats/agent.py): GET one URL with a bearer token and keep the answer for a few seconds.

Used by the console (the Monitor page) and, only when a worker's `stats:` entry asks for it, by the spare and polite
headroom checks. The one request this module can make is a GET of the configured stats URL. It opens no socket itself:
`http` is sandbox.backends.http.request_json (the repo's only network code) or a fake in tests.

The feed never blocks its caller for long and never raises: a failed fetch becomes a state word the page can show
(live, stale, unreachable, unauthorized, bad_response, no_token, pending). Errors are reduced to those words, so a
host address or a token never reaches the page."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from hoststats.probe import HostSample, sample_from_payload
from hoststats.urls import ROUTE, stats_url  # noqa: F401

from .backends.base import BackendError
from .backends.http import request_json

TTL_S = 10.0          # a reading is reused this long
TIMEOUT_S = 2.0       # one fetch gives up after this
STALE_AFTER_S = 30.0  # a reading older than this is shown as stale
DROP_AFTER_S = 600.0  # and an older one is not shown at all
FIRST_WAIT_S = 0.3    # how long a caller that asks for a fresh reading waits for it


def read_token(token_file: str) -> str | None:
    try:
        text = Path(os.path.expanduser(str(token_file))).read_text(encoding="utf-8-sig").strip()
    except (OSError, ValueError):
        return None
    return text or None


def fetch(http, url: str, token_file: str, timeout: float = TIMEOUT_S) -> tuple[dict | None, str]:
    """(payload, "ok") or (None, one of no_token, unauthorized, unreachable, bad_response)."""
    token = read_token(token_file)
    if token is None:
        return None, "no_token"
    try:
        data = http("GET", stats_url(url), None, {"Authorization": f"Bearer {token}"}, timeout)
    except BackendError as exc:
        text = str(exc)
        if text.startswith(("HTTP 401", "HTTP 403")):
            return None, "unauthorized"
        return None, "bad_response" if "invalid JSON" in text else "unreachable"
    except Exception:
        return None, "unreachable"
    if not isinstance(data, dict) or not isinstance(data.get("ram"), dict):
        return None, "bad_response"
    return data, "ok"


class StatsFeed:
    """One remote agent, cached. get() returns {"state", "age_s", "error", "data"} at once (after at most `wait` seconds
    for a fresh reading); the fetch itself runs in a short-lived thread so a slow or dead agent never holds the caller."""

    def __init__(self, url: str, token_file: str, http=request_json, ttl: float = TTL_S, timeout: float = TIMEOUT_S, clock=time.time,
                 stale_after: float = STALE_AFTER_S, drop_after: float = DROP_AFTER_S):
        self.url, self.token_file, self.http = url, token_file, http
        self.ttl, self.timeout, self.clock = ttl, timeout, clock
        self.stale_after, self.drop_after = stale_after, drop_after
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._attempt_at: float | None = None
        self._ok_at: float | None = None
        self._data: dict | None = None
        self._error: str | None = None
        self.fetches = 0

    def _run(self) -> None:
        data, kind = fetch(self.http, self.url, self.token_file, self.timeout)
        now = self.clock()
        with self._lock:
            self.fetches += 1
            self._attempt_at = now
            if data is not None:
                self._data, self._ok_at, self._error = data, now, None
            else:
                self._error = kind

    def get(self, wait: float | None = FIRST_WAIT_S) -> dict:
        """wait: seconds to wait for a fresh reading (None: until the fetch ends, at most the timeout)."""
        with self._lock:
            now = self.clock()
            due = self._attempt_at is None or now - self._attempt_at >= self.ttl
            running = self._thread is not None and self._thread.is_alive()
            if due and not running:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
            th = self._thread
        if th is not None and th.is_alive() and (due or self._attempt_at is None):
            th.join(wait)
        return self.view()

    def view(self) -> dict:
        with self._lock:
            now = self.clock()
            age = None if self._ok_at is None else max(round(now - self._ok_at, 1), 0.0)
            if self._attempt_at is None:
                return {"state": "pending", "age_s": None, "error": None, "data": None}
            if self._error is None and age is not None and age <= self.stale_after:
                return {"state": "live", "age_s": age, "error": None, "data": self._data}
            if self._data is not None and age is not None and age <= self.drop_after:
                return {"state": "stale", "age_s": age, "error": self._error, "data": self._data}
            return {"state": self._error or "unreachable", "age_s": age, "error": self._error, "data": None}


class RemoteProbe:
    """A hoststats-style probe (sample() -> HostSample) fed by a worker's stats agent. sample() returns None when the
    agent has no live reading, so a caller falls back to what it did before. Used by the spare gate and the polite guard
    only when workers.yaml turns `use_for_headroom` on for that worker."""

    def __init__(self, feed: StatsFeed, wait: float | None = 0.5):
        self.feed, self.wait = feed, wait

    def sample(self) -> HostSample | None:
        v = self.feed.get(self.wait)
        return sample_from_payload(v["data"]) if v["state"] == "live" and v["data"] else None


class FallbackProbe:
    """The remote reading when there is one, else the local probe (the behaviour before agents existed)."""

    def __init__(self, remote: RemoteProbe, local):
        self.remote, self.local = remote, local

    def sample(self) -> HostSample:
        return self.remote.sample() or self.local.sample()


def probe_for(stats_cfg: dict | None, http=request_json) -> RemoteProbe | None:
    """A RemoteProbe for a worker's `stats:` entry, or None unless it is configured and use_for_headroom is true."""
    if not stats_cfg or not stats_cfg.get("use_for_headroom"):
        return None
    return RemoteProbe(StatsFeed(stats_cfg["url"], stats_cfg["token_file"], http))
