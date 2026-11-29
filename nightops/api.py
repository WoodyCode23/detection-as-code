"""The file interface the console (and `python -m nightops start|stop`) uses. Pure file operations: no process launches.

request.json (written here, read by the controller):
  {"action": "start"|"stop"|"mode", "plan": "<name>", "source": "console", "by": "<identity>", "at": "<iso>",
   "mode": "off"|"spare"|"away" (action "mode" only), "until": "HH:MM" (optional, away only)}
  "start" means Away until the configured end time and "stop" means Off, so older writers keep working.
status.json (written by the controller, read here): see STATUS_KEYS.
apps-running.json (written by the controller, read here): the GUI apps the owner could tick.
overnight/apps.yaml (gitignored; written here, read by the controller): the apps Away mode may close, keyed by exe path.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import yaml

from . import safety
from .common import HHMM_RE, NAME_RE, PKG_ROOT, atomic_write_json, out_dir, parse_iso, read_json
from .config import CONFIG_DIR, PLANS_DIR

MAX_REQUEST_BYTES = 4096
ACTIONS = ("start", "stop", "mode")
MODES = ("off", "spare", "away")
APPS_PATH = CONFIG_DIR / "apps.yaml"
RUNNING_APPS_STALE_S = 120
SOURCES = ("console", "home_assistant", "schedule", "cli", "watch")
CI_REQUEST_NAME = "ci-request.json"          # a run_ci request lives in its own file so it never overwrites a pending start or stop
CI_SOURCES = ("watch", "cli")
STATES = ("idle", "preflight", "running", "wrapping_up", "done", "error")
STATUS_KEYS = {"state": str, "since": str, "until": str, "plan": str, "source": str, "jobs": dict,
               "workers": dict, "power": dict, "reason": str, "morning_report": str, "mode": str, "apps": dict}
OPTIONAL_STATUS_KEYS = {"mode", "apps"}        # a status file written before run modes lacks them and still reads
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
    mode = {"start": "away", "stop": "off"}.get(action)
    until = ""
    if action == "mode":
        mode = doc.get("mode")
        if mode not in MODES:
            raise RequestError("mode must be off, spare or away")
        until = doc.get("until", "")
        if until != "" and (mode != "away" or not isinstance(until, str) or not HHMM_RE.match(until)):
            raise RequestError("until must be HH:MM and only applies to away")
    if action == "start" or (action == "mode" and mode != "off" and plan != ""):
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
    return {"action": action, "mode": mode, "until": until, "plan": plan, "source": source,
            "by": _clean_by(doc.get("by", "")), "at": doc["at"], "ts": ts}


def _write_request(action: str, plan: str, source: str, by: str, root: Path | None, out: Path | None,
                   plans_dir: Path | None, now: datetime | None, mode: str = "", until: str = "") -> dict:
    if source not in SOURCES:
        raise RequestError("unknown source")
    if (action == "start" or (action == "mode" and mode != "off" and plan)) and plan_path(plan, plans_dir) is None:
        raise RequestError(f"unknown plan {plan!r}")
    stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    req = {"action": action, "plan": plan, "source": source, "by": _clean_by(by), "at": stamp}
    if action == "mode":
        if mode not in MODES:
            raise RequestError("mode must be off, spare or away")
        if until and (mode != "away" or not HHMM_RE.match(until)):
            raise RequestError("until must be HH:MM and only applies to away")
        req["mode"] = mode
        if until:
            req["until"] = until
    atomic_write_json((Path(out) if out else out_dir(root)) / "request.json", req)
    return req


def request_start(plan: str, source: str, by: str, root: Path | None = None, out: Path | None = None,
                  plans_dir: Path | None = None, now: datetime | None = None) -> dict:
    return _write_request("start", plan, source, by, root, out, plans_dir, now)


def request_mode(mode: str, source: str, by: str, plan: str = "", until: str = "", root: Path | None = None,
                 out: Path | None = None, plans_dir: Path | None = None, now: datetime | None = None) -> dict:
    """Ask for Off, Spare capacity or Away. An empty plan means the configured default plan."""
    return _write_request("mode", plan, source, by, root, out, plans_dir, now, mode, until)


def request_stop(source: str, by: str, root: Path | None = None, out: Path | None = None,
                 now: datetime | None = None) -> dict:
    return _write_request("stop", "", source, by, root, out, None, now)


def default_status() -> dict:
    return {"state": "idle", "since": "", "until": "", "plan": "", "source": "",
            "jobs": {"planned": 0, "done": 0, "failed": 0}, "workers": {},
            "power": {"keep_awake": False, "plan_switched": False}, "reason": "", "morning_report": "",
            "mode": "off", "apps": default_apps()}


def default_apps() -> dict:
    return {"closed": [], "still_running": [], "refused": [], "relaunched": [], "relaunch_failed": [], "relaunch_refused": [],
            "pending_relaunch": 0, "note": ""}


def validate_status(doc) -> list[str]:
    errs = []
    if not isinstance(doc, dict):
        return ["status must be an object"]
    for k, t in STATUS_KEYS.items():
        if k not in doc:
            if k not in OPTIONAL_STATUS_KEYS:
                errs.append(f"missing {k}")
        elif not isinstance(doc[k], t):
            errs.append(f"{k} must be {t.__name__}")
    if doc.get("state") not in STATES:
        errs.append("bad state")
    if "mode" in doc and doc["mode"] not in MODES:
        errs.append("bad mode")
    return errs


def read_status(root: Path | None = None, out: Path | None = None) -> dict:
    """status.json, or an idle status when missing or unreadable."""
    doc = read_json((Path(out) if out else out_dir(root)) / "status.json")
    if doc is None or validate_status(doc):
        return default_status()
    base = default_status()
    return {**base, **doc, "apps": {**base["apps"], **doc.get("apps", {})}}     # a status written before run modes still reads


# -- the apps Away mode may close ------------------------------------------------------------------------------------------
def read_apps(path: Path | None = None) -> list[dict]:
    """[{exe, name}] from overnight/apps.yaml. A missing or damaged file is an empty list (nothing may be closed)."""
    try:
        doc = yaml.safe_load(Path(path or APPS_PATH).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    rows = doc.get("apps") if isinstance(doc, dict) else None
    out, seen = [], set()
    for r in rows if isinstance(rows, list) else []:
        exe = r.get("exe") if isinstance(r, dict) else None
        if safety.valid_exe_path(exe) and safety.norm_exe(exe) not in seen:
            seen.add(safety.norm_exe(exe))
            out.append({"exe": exe, "name": safety.exe_name(exe)})
    return out


def allowed_exes(path: Path | None = None) -> set[str]:
    """Normalised exe paths on the allowlist, minus anything the never-close list covers (it wins over the file)."""
    roots = safety.repo_roots(PKG_ROOT)
    return {safety.norm_exe(a["exe"]) for a in read_apps(path) if not safety.allow_problem(a["exe"], roots)}


def save_apps(exes, path: Path | None = None) -> list[dict]:
    """Replace the allowlist. Refuses the whole save if any entry is not a plain exe path or is on the never-close list."""
    if not isinstance(exes, list) or len(exes) > safety.MAX_APPS:
        raise RequestError(f"send a list of at most {safety.MAX_APPS} exe paths")
    roots, rows, seen = safety.repo_roots(PKG_ROOT), [], set()
    for exe in exes:
        why = safety.allow_problem(exe, roots)
        if why:
            raise RequestError(f"{str(exe)[:80]}: {why}")
        key = safety.norm_exe(exe)
        if key not in seen:
            seen.add(key)
            rows.append({"exe": exe, "name": safety.exe_name(exe)})
    p = Path(path or APPS_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text("# Apps that Away mode may close, and bring back when it ends. Written by the console.\n"
                   + yaml.safe_dump({"apps": rows}, sort_keys=False), encoding="utf-8")
    tmp.replace(p)
    return rows


def write_running_apps(apps: list[dict], root: Path | None = None, out: Path | None = None, now: float | None = None) -> None:
    import time
    atomic_write_json((Path(out) if out else out_dir(root)) / "apps-running.json", {"at": now if now is not None else time.time(), "apps": apps})


def running_apps(root: Path | None = None, out: Path | None = None, now: float | None = None, apps_path: Path | None = None) -> dict:
    """The apps the controller last saw running, with a ticked flag from the allowlist. stale: the controller is not updating it."""
    import time
    doc = read_json((Path(out) if out else out_dir(root)) / "apps-running.json") or {}
    at = doc.get("at") if isinstance(doc.get("at"), (int, float)) else 0
    ticked = {safety.norm_exe(a["exe"]) for a in read_apps(apps_path)}
    apps = []
    for r in doc.get("apps", []) if isinstance(doc.get("apps"), list) else []:
        if isinstance(r, dict) and safety.valid_exe_path(r.get("exe")):
            apps.append({"exe": r["exe"], "name": str(r.get("name", ""))[:80], "title": str(r.get("title", ""))[:120],
                         "ram_mb": float(r.get("ram_mb") or 0), "windows": int(r.get("windows") or 0),
                         "protected": str(r.get("protected", ""))[:120], "ticked": safety.norm_exe(r["exe"]) in ticked})
    age = (now if now is not None else time.time()) - at if at else None
    return {"apps": apps, "age_s": age, "stale": age is None or age > RUNNING_APPS_STALE_S}


# -- run_ci: ask the controller to re-run the detection test suite (the controller rate limits it) ------------------------
def request_run_ci(source: str, by: str, root: Path | None = None, out: Path | None = None, now: datetime | None = None) -> dict:
    """Write ci-request.json. The request carries no argument: the controller runs one fixed, allowlisted command."""
    if source not in CI_SOURCES:
        raise RequestError("unknown source")
    stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    req = {"action": "run_ci", "source": source, "by": _clean_by(by), "at": stamp}
    atomic_write_json((Path(out) if out else out_dir(root)) / CI_REQUEST_NAME, req)
    return req


def validate_ci_request(raw: bytes | str, now: float) -> dict:
    """Parse ci-request.json. Returns {source, by, at, ts}; raises RequestError."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if len(raw) > MAX_REQUEST_BYTES:
        raise RequestError("request file is too large")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise RequestError("request file is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("action") != "run_ci":
        raise RequestError("action must be run_ci")
    if doc.get("source") not in CI_SOURCES:
        raise RequestError("unknown source")
    try:
        ts = parse_iso(doc.get("at"))
    except (ValueError, TypeError):
        raise RequestError("bad timestamp") from None
    if ts > now + FUTURE_SLACK_S:
        raise RequestError("timestamp is in the future")
    return {"source": doc["source"], "by": _clean_by(doc.get("by", "")), "at": doc["at"], "ts": ts}
