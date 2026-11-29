"""notify: append every event to watch-out/events.jsonl and send ONE short Home Assistant message per batch.

The message uses the existing nightops path (nightops.config for the token and notify service, nightops.ha.HAClient).
Events below notify.ha_min_severity are logged but do not make a message."""

from __future__ import annotations

import json
import os
import threading

from nightops.config import ConfigError, ha_token, load_config
from nightops.ha import HAClient

from ..events import Event, clean, sev_rank
from . import Env

MAX_MESSAGE = 240
MAX_LOG_BYTES = 3 * 1024 * 1024
_LOCK = threading.Lock()


class _Ha:
    def __init__(self, client: HAClient, service: str):
        self.client, self.service = client, service

    def notify(self, message: str) -> bool:
        return self.client.notify(self.service, message)


def default_ha(env: Env):
    """The nightops Home Assistant client, or None when no notify service or token is configured."""
    try:
        cfg = load_config()
    except (ConfigError, OSError):
        return None
    h = cfg["home_assistant"]
    token = ha_token(cfg)
    if not h["notify_service"] or not token:
        return None
    return _Ha(HAClient(h["base_url"], token), h["notify_service"])


def plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def summarize(events: list[Event], results: dict) -> str:
    """For example: '2 stack CVEs (1 in KEV): triage ready, CI requested'."""
    kev_cves = {e.detail.get("cve") for e in events if e.kind == "kev_stack"}
    cves = {e.detail.get("cve") for e in events if e.kind in ("kev_stack", "cve_stack")}
    parts = []
    if cves:
        s = plural(len(cves), "stack CVE", "stack CVEs")
        parts.append(s + (f" ({len(kev_cves & cves)} in KEV)" if kev_cves else ""))
    n = sum(e.kind == "epss_jump" for e in events)
    if n:
        parts.append(plural(n, "CVE likely to be exploited", "CVEs likely to be exploited"))
    n = sum(e.kind == "osv_stack" for e in events)
    if n:
        parts.append(plural(n, "package advisory", "package advisories"))
    n = sum(e.kind == "disclosure_vendor" for e in events)
    if n:
        parts.append(plural(n, "vendor disclosure", "vendor disclosures"))
    n = sum(e.kind == "kev_new" for e in events)
    if n:
        parts.append(plural(n, "other KEV entry", "other KEV entries"))
    n = sum(e.kind in ("model_new", "model_updated") for e in events)
    if n:
        parts.append(plural(n, "model change", "model changes"))
    msg = ", ".join(parts) or plural(len(events), "event", "events")
    tail = []
    if results.get("triage", {}).get("outcome") == "ok":
        tail.append("triage ready")
    if results.get("ci", {}).get("outcome") in ("requested", "coalesced"):
        tail.append("CI requested")
    pulled = results.get("pulled") or []
    if pulled:
        tail.append("pulled " + ", ".join(clean(m, 40) for m in pulled[:2]))
    if tail:
        msg += ": " + ", ".join(tail)
    return clean(msg, MAX_MESSAGE)


def _append(path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        if path.is_file() and path.stat().st_size > MAX_LOG_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            for ln in lines:
                fh.write(json.dumps(ln, ensure_ascii=True, sort_keys=True) + "\n")


def run(events: list[Event], env: Env, results: dict | None = None) -> dict:
    ts = env.now.strftime("%Y-%m-%dT%H:%M:%SZ")
    _append(env.out / "events.jsonl", [{"ts": ts, "kind": "watch", "event": e.kind, "severity": e.severity, "id": e.id,
                                         "text": clean(e.title, 240), "assets": list(e.assets)[:10]} for e in events])
    loud = [e for e in events if sev_rank(e.severity) >= sev_rank(env.cfg["notify"]["ha_min_severity"])]
    if not loud:
        return {"outcome": "logged", "sent": False}
    ha = (env.ha_factory or default_ha)(env)
    if ha is None:
        return {"outcome": "logged", "sent": False, "detail": "no Home Assistant notify service or token configured"}
    msg = summarize(loud, results or {})
    return {"outcome": "sent" if ha.notify(msg) else "send_failed", "sent": True, "message": msg}
