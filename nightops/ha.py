"""Home Assistant over its REST API: poll one helper, mirror a status line, send one notification.

Outbound only: the PC never listens. The token comes from the environment or a gitignored file, never the repo.
`http` is injectable so tests never touch a network."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

from .common import ENTITY_RE, parse_iso

MAX_BODY = 1_000_000


def http_json(method: str, url: str, headers: dict, body: dict | None, timeout: float):
    """(status, parsed json or None). Network failures give status 0."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, payload = resp.status, resp.read(MAX_BODY)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, None
    try:
        return status, json.loads(payload.decode("utf-8") or "null")
    except ValueError:
        return status, None


@dataclass
class Poll:
    kind: str            # event | unavailable | auth_error | error
    action: str = ""     # start | stop (for kind event)
    ts: float = 0.0
    detail: str = ""


class HAClient:
    def __init__(self, base_url: str, token: str, http=http_json, timeout: float = 10.0):
        self.base = base_url.rstrip("/")
        self.token = token
        self.http = http
        self.timeout = timeout

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    def poll_switch(self, entity: str) -> Poll:
        if not self.token:
            return Poll("auth_error", detail="no token configured")
        if not ENTITY_RE.match(entity):
            return Poll("error", detail="bad entity id")
        status, doc = self.http("GET", f"{self.base}/api/states/{entity}", self._headers(), None, self.timeout)
        if status in (401, 403):
            return Poll("auth_error", detail=f"HTTP {status}")
        if status != 200 or not isinstance(doc, dict):
            return Poll("error", detail=f"HTTP {status}")
        state = doc.get("state")
        if state not in ("on", "off"):
            return Poll("unavailable", detail=str(state)[:40])
        try:
            ts = parse_iso(doc.get("last_changed"))
        except (ValueError, TypeError):
            return Poll("error", detail="bad last_changed")
        return Poll("event", "start" if state == "on" else "stop", ts)

    def poll_mode(self, entity: str) -> Poll:
        """Read the run-mode input_select. off, spare and away are events; anything else (unavailable, a typo) is not."""
        if not self.token:
            return Poll("auth_error", detail="no token configured")
        if not ENTITY_RE.match(entity):
            return Poll("error", detail="bad entity id")
        status, doc = self.http("GET", f"{self.base}/api/states/{entity}", self._headers(), None, self.timeout)
        if status in (401, 403):
            return Poll("auth_error", detail=f"HTTP {status}")
        if status != 200 or not isinstance(doc, dict):
            return Poll("error", detail=f"HTTP {status}")
        state = doc.get("state")
        if state not in ("off", "spare", "away"):
            return Poll("unavailable", detail=str(state)[:40])
        try:
            ts = parse_iso(doc.get("last_changed"))
        except (ValueError, TypeError):
            return Poll("error", detail="bad last_changed")
        return Poll("event", state, ts)        # action carries the mode name here

    def _service(self, domain: str, service: str, data: dict) -> bool:
        if not self.token:
            return False
        status, _ = self.http("POST", f"{self.base}/api/services/{domain}/{service}", self._headers(), data, self.timeout)
        return status == 200

    def set_text(self, entity: str, value: str) -> bool:
        if not ENTITY_RE.match(entity):
            return False
        return self._service("input_text", "set_value", {"entity_id": entity, "value": value[:250]})

    def turn_off(self, entity: str) -> bool:
        if not ENTITY_RE.match(entity):
            return False
        return self._service("input_boolean", "turn_off", {"entity_id": entity})

    def set_select(self, entity: str, option: str) -> bool:
        if not ENTITY_RE.match(entity) or option not in ("off", "spare", "away"):
            return False
        return self._service("input_select", "select_option", {"entity_id": entity, "option": option})

    def notify(self, service: str, message: str) -> bool:
        if not ENTITY_RE.match(service) or not service.startswith("notify."):
            return False
        return self._service("notify", service.split(".", 1)[1], {"message": message[:500]})
