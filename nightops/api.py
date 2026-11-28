"""The file interface the console (and `python -m nightops start|stop`) uses. Pure file operations: no process launches.

request.json (written here, read by the controller):
  {"action": "start"|"stop", "plan": "<name>", "source": "console", "by": "<identity>", "at": "<iso>"}
status.json (written by the controller, read here): see STATUS_KEYS.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import yaml

from .common import NAME_RE, atomic_write_json, out_dir, parse_iso, read_json
from .config import PLANS_DIR

MAX_REQUEST_BYTES = 4096
ACTIONS = ("start", "stop")
SOURCES = ("console", "home_assistant", "schedule", "cli")
STATES = ("idle", "preflight", "running", "wrapping_up", "done", "error")
STATUS_KEYS = {"state": str, "since": str, "until": str, "plan": str, "source": str, "jobs": dict,
               "workers": dict, "power": dict, "reason": str, "morning_report": str}
FUTURE_SLACK_S = 300


class RequestError(ValueError):
    pass


def plan_dirs(plans_dir: Path | None = None) -> list[Path]:
    base = Path(plans_dir) if plans_dir else PLANS_DIR
    return [base / "local", base]          # a local plan shadows a committed one of the same name


def plan_path(name: str, plans_dir: Path | None = None) -> Path | None:
    if not isinstance(name, str) or not NAME_RE.match(name):
        return None
    for d in plan_dirs(plans_dir):
        p = d / f"{name}.yaml"
        if p.is_file():
            return p
    return None


def list_plans(plans_dir: Path | None = None) -> list[dict]:
    """[{name, description, local}] for every plan file (a local file shadows the committed one)."""
    out: dict[str, dict] = {}
    for d in reversed(plan_dirs(plans_dir)):
        local = d.name == "local"
        for p in sorted(d.glob("*.yaml")) if d.is_dir() else []:
            if not NAME_RE.match(p.stem):
                continue
            try:
                desc = str((yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("description", ""))
            except (OSError, yaml.YAMLError, AttributeError):
                desc = ""
            out[p.stem] = {"name": p.stem, "description": desc, "local": local}
    return [out[k] for k in sorted(out)]


def _clean_by(by) -> str:
    text = "".join(ch for ch in str(by) if ch.isprintable())[:64].strip()
    return text or "unknown"


def validate_request(raw: bytes | str, now: float, plans_dir: Path | None = None) -> dict:
    """Parse and check request.json content. Returns {action, plan, source, by, at, ts}; raises RequestError."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if len(raw) > MAX_REQUEST_BYTES:
        raise RequestError("request file is too large")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise RequestError("request file is not valid JSON") from None
    if not isinstance(doc, dict):
        raise RequestError("request must be a JSON object")
    action = doc.get("action")
    if action not in ACTIONS:
        raise RequestError("action must be start or stop")
    source = doc.get("source")
    if source not in SOURCES:
        raise RequestError("unknown source")
    plan = doc.get("plan", "")
    if action == "start":
        if not isinstance(plan, str) or not NAME_RE.match(plan) or plan_path(plan, plans_dir) is None:
            raise RequestError("unknown plan")
    else:
        plan = plan if isinstance(plan, str) and NAME_RE.match(plan) else ""
    try:
        ts = parse_iso(doc.get("at"))
    except (ValueError, TypeError):
        raise RequestError("bad timestamp") from None
    if ts > now + FUTURE_SLACK_S:
        raise RequestError("timestamp is in the future")
    return {"action": action, "plan": plan, "source": source, "by": _clean_by(doc.get("by", "")),
            "at": doc["at"], "ts": ts}


def _write_request(action: str, plan: str, source: str, by: str, root: Path | None, out: Path | None,
                   plans_dir: Path | None, now: datetime | None) -> dict:
    if source not in SOURCES:
        raise RequestError("unknown source")
    if action == "start" and plan_path(plan, plans_dir) is None:
        raise RequestError(f"unknown plan {plan!r}")
    stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    req = {"action": action, "plan": plan, "source": source, "by": _clean_by(by), "at": stamp}
    atomic_write_json((Path(out) if out else out_dir(root)) / "request.json", req)
    return req


def request_start(plan: str, source: str, by: str, root: Path | None = None, out: Path | None = None,
                  plans_dir: Path | None = None, now: datetime | None = None) -> dict:
    return _write_request("start", plan, source, by, root, out, plans_dir, now)


def request_stop(source: str, by: str, root: Path | None = None, out: Path | None = None,
                 now: datetime | None = None) -> dict:
    return _write_request("stop", "", source, by, root, out, None, now)


def default_status() -> dict:
    return {"state": "idle", "since": "", "until": "", "plan": "", "source": "",
            "jobs": {"planned": 0, "done": 0, "failed": 0}, "workers": {},
            "power": {"keep_awake": False, "plan_switched": False}, "reason": "", "morning_report": ""}


def validate_status(doc) -> list[str]:
    errs = []
    if not isinstance(doc, dict):
        return ["status must be an object"]
    for k, t in STATUS_KEYS.items():
        if k not in doc:
            errs.append(f"missing {k}")
        elif not isinstance(doc[k], t):
            errs.append(f"{k} must be {t.__name__}")
    if doc.get("state") not in STATES:
        errs.append("bad state")
    return errs


def read_status(root: Path | None = None, out: Path | None = None) -> dict:
    """status.json, or an idle status when missing or unreadable."""
    doc = read_json((Path(out) if out else out_dir(root)) / "status.json")
    return doc if doc is not None and not validate_status(doc) else default_status()
