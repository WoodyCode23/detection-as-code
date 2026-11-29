"""The event record, severities and the text hygiene every feed string goes through."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

KINDS = ("kev_stack", "kev_new", "cve_stack", "epss_jump", "osv_stack", "disclosure_vendor", "model_new", "model_updated")
SEVERITIES = ("info", "medium", "high", "critical")
ACTIONS = ("triage", "ci", "models", "notify")

_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean(value: object, limit: int = 200) -> str:
    """Untrusted text: coerce to str, drop control characters, collapse whitespace, cap the length. Plain ASCII-safe for logs."""
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    s = " ".join(_CTRL.sub(" ", value).split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


def sev_rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else 0


@dataclass(frozen=True)
class Event:
    kind: str
    key: str                      # what makes this event the same event next run (a CVE id, an advisory id, name:tag@digest)
    severity: str
    title: str                    # one short plain-English line
    assets: tuple[str, ...] = ()
    vendor: str = ""
    detail: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        return hashlib.sha1(f"{self.kind}|{self.key}".encode("utf-8", "replace")).hexdigest()[:16]

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "key": self.key, "severity": self.severity, "title": self.title,
                "assets": list(self.assets), "vendor": self.vendor, "detail": self.detail}

    @staticmethod
    def from_dict(d: dict) -> "Event | None":
        try:
            if d["kind"] not in KINDS or d["severity"] not in SEVERITIES:
                return None
            return Event(d["kind"], clean(d["key"], 300), d["severity"], clean(d["title"], 300),
                         tuple(clean(a, 80) for a in d.get("assets", [])), clean(d.get("vendor", ""), 120), dict(d.get("detail") or {}))
        except (KeyError, TypeError, ValueError):
            return None
