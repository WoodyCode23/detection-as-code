"""The only network code in the project: JSON over HTTP to the configured model backend.

Nothing a model outputs ever reaches this module as a URL; hosts come from the model registry.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .base import BackendError


def request_json(method: str, url: str, body: dict | None = None, headers: dict | None = None, timeout: float = 300.0) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise BackendError(f"HTTP {exc.code} from {url}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise BackendError(f"cannot reach {url}: {exc}") from None
    try:
        return json.loads(payload.decode("utf-8") or "{}")
    except ValueError as exc:
        raise BackendError(f"{url} returned invalid JSON: {exc}") from None
