"""Overnight mode: the console only writes a request and reads a status, through the nightops package's API.

It never starts a process. If the nightops package is not installed the page says so. `ctx.nightops` is "auto"
(import it if present), None (treat as absent) or any object with the four API functions (tests and demo mode).
"""

from __future__ import annotations

from pathlib import Path

from .context import Context
from .security import PathRefused, confine


class Absent(Exception):
    pass


def get_api(ctx: Context):
    if ctx.nightops is None:
        raise Absent()
    if ctx.nightops != "auto":
        return ctx.nightops
    try:
        from nightops import api  # type: ignore
    except ImportError:
        raise Absent() from None
    return api


def snapshot(ctx: Context) -> dict:
    try:
        api = get_api(ctx)
    except Absent:
        return {"installed": False, "message": "Overnight controller not installed.", "status": None, "plans": []}
    try:
        status = api.read_status()
        plans = api.list_plans()
        return {"installed": True, "status": status, "plans": plans, "error": None}
    except Exception as exc:  # the controller misbehaving must not take the console down
        return {"installed": True, "status": None, "plans": [], "error": f"{type(exc).__name__}: {exc}"[:300]}


def status_only(ctx: Context) -> dict | None:
    try:
        return get_api(ctx).read_status()
    except Exception:
        return None


def start(ctx: Context, plan: str, by: str) -> dict:
    api = get_api(ctx)
    names = {p["name"] for p in api.list_plans()}
    if plan not in names:
        raise ValueError("unknown plan")
    api.request_start(plan, "console", by)
    return {"requested": "start", "plan": plan, "by": by}


def stop(ctx: Context, by: str) -> dict:
    get_api(ctx).request_stop("console", by)
    return {"requested": "stop", "by": by}


def report(ctx: Context) -> dict:
    st = status_only(ctx) or {}
    rel = st.get("morning_report")
    if not rel:
        return {"available": False}
    try:
        p = Path(rel)
        path = confine(ctx.repo, p.relative_to(ctx.repo).as_posix() if p.is_absolute() else rel)
    except (PathRefused, ValueError):
        return {"available": False, "message": "The report is outside this repository, so the console will not open it."}
    if path.suffix.lower() not in (".md", ".txt") or not path.is_file():
        return {"available": False, "message": "The report file is not there."}
    return {"available": True, "path": path.relative_to(ctx.repo.resolve()).as_posix(), "text": path.read_text(encoding="utf-8")[:200_000]}
