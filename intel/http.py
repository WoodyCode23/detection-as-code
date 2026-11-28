"""One small HTTP client for every feed: HTTPS only, size capped, rate limited, cached.

Why a shared client: the feeds are public and rate limited (NVD allows 5 requests
per 30 seconds without an API key), and everything they return is untrusted. Doing
the safety work once here keeps each adapter a thin fetch()/parse() pair, and lets
tests swap in a fake client so no test touches the network.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_UA = "detection-as-code-intel/1.0 (+https://github.com/WoodyCode23/detection-as-code)"


class FetchError(Exception):
    """A request failed in a way the caller should report and carry on from."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def build_url(url: str, params: dict[str, Any] | None = None) -> str:
    if not params:
        return url
    clean = {k: str(v) for k, v in params.items() if v is not None}
    return url + ("&" if "?" in url else "?") + urllib.parse.urlencode(clean, safe=":,*")


class DiskCache:
    """Tiny JSON cache keyed by URL (and body). Entries expire by age."""

    def __init__(self, directory: Path | None):
        self.dir = Path(directory) if directory else None

    def _path(self, key: str) -> Path | None:
        if not self.dir:
            return None
        return self.dir / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + ".json")

    def get(self, key: str, ttl: float) -> Any | None:
        p = self._path(key)
        if not p or ttl <= 0 or not p.is_file():
            return None
        try:
            if time.time() - p.stat().st_mtime > ttl:
                return None
            return json.loads(p.read_text(encoding="utf-8"))["data"]
        except (OSError, ValueError, KeyError):
            return None

    def put(self, key: str, data: Any) -> None:
        p = self._path(key)
        if not p:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"key": key, "data": data}), encoding="utf-8")
        except OSError:
            pass  # a cache that cannot be written is only slower, never wrong


class Client:
    """Fetch JSON or text over HTTPS.

    Intervals are per host, in seconds. Tests replace this whole class with a
    fake that exposes the same get_json/post_json/get_text methods.
    """

    def __init__(self, cache_dir: Path | None = None, user_agent: str = DEFAULT_UA, timeout: float = 45.0):
        self.cache = DiskCache(cache_dir)
        self.user_agent = user_agent
        self.timeout = timeout
        self._last: dict[str, float] = {}
        self.intervals: dict[str, float] = {}

    def set_interval(self, host: str, seconds: float) -> None:
        self.intervals[host] = seconds

    def _throttle(self, host: str) -> None:
        gap = self.intervals.get(host, 0.0)
        wait = self._last.get(host, 0.0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def _raw(self, url: str, data: bytes | None, headers: dict[str, str], max_bytes: int, retries: int) -> bytes:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise FetchError(f"refusing non-https url: {parts.scheme}://{parts.hostname}")
        hdrs = {"User-Agent": self.user_agent, "Accept": "application/json", **headers}
        for attempt in range(retries + 1):
            self._throttle(parts.hostname)
            req = urllib.request.Request(url, data=data, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read(max_bytes + 1)
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(min(30.0, 5.0 * (attempt + 1)))
                    continue
                raise FetchError(f"HTTP {exc.code} from {parts.hostname}{parts.path}", exc.code) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise FetchError(f"network error for {parts.hostname}: {exc}") from exc
            if len(raw) > max_bytes:
                raise FetchError(f"response from {parts.hostname} exceeds {max_bytes} bytes")
            return raw
        raise FetchError("unreachable")

    def get_text(self, url: str, params: dict[str, Any] | None = None, *, ttl: float = 0, headers: dict[str, str] | None = None, max_bytes: int = DEFAULT_MAX_BYTES, retries: int = 2) -> str:
        full = build_url(url, params)
        cached = self.cache.get("T " + full, ttl)
        if cached is not None:
            return cached
        text = self._raw(full, None, headers or {}, max_bytes, retries).decode("utf-8", errors="replace")
        if ttl > 0:
            self.cache.put("T " + full, text)
        return text

    def get_json(self, url: str, params: dict[str, Any] | None = None, *, ttl: float = 0, headers: dict[str, str] | None = None, max_bytes: int = DEFAULT_MAX_BYTES, retries: int = 2) -> Any:
        full = build_url(url, params)
        cached = self.cache.get("G " + full, ttl)
        if cached is not None:
            return cached
        data = self._decode(self._raw(full, None, headers or {}, max_bytes, retries), full)
        if ttl > 0:
            self.cache.put("G " + full, data)
        return data

    def post_json(self, url: str, body: Any, *, ttl: float = 0, headers: dict[str, str] | None = None, max_bytes: int = DEFAULT_MAX_BYTES, retries: int = 2) -> Any:
        payload = json.dumps(body, separators=(",", ":"))
        key = "P " + url + " " + payload
        cached = self.cache.get(key, ttl)
        if cached is not None:
            return cached
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        data = self._decode(self._raw(url, payload.encode("utf-8"), hdrs, max_bytes, retries), url)
        if ttl > 0:
            self.cache.put(key, data)
        return data

    @staticmethod
    def _decode(raw: bytes, url: str) -> Any:
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise FetchError(f"invalid JSON from {urllib.parse.urlsplit(url).hostname}") from exc
