"""Read-only feed of model duels for the Office arena: GET /api/duel (the duel to show now) and GET /api/duel/<id>.

Group runs ("mode": "group": one shared room, several units) are left out of /api/duel unless it is asked with
?group=1; /api/duel/<id> serves any run.

A duel is a file written by `python -m duel` into <sandbox folder>/duels/. This module only reads those files, from
the same folders as the office feed. `?after=<n>` returns only the events with a higher number, for polling.
The transcripts folder beside the duel files is never served.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import office
from .context import Context

STALE_S = 240       # a "running" duel whose file has not changed for this long has stalled
RECENT = 60
ID = re.compile(r"^[0-9a-f]{16}$")


def _load(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("events"), list) and isinstance(doc.get("fighters"), list) else None


def _all(ctx: Context) -> list[dict]:
    out, now = [], time.time()
    for folder in office.dirs(ctx):
        for path in (folder / "duels").glob("*.json"):
            if not ID.match(path.stem):
                continue
            doc = _load(path)
            if not doc:
                continue
            if doc.get("status") == "running" and now - path.stat().st_mtime > STALE_S:
                doc["status"] = "stalled"
            doc["_mtime"] = path.stat().st_mtime
            out.append(doc)
    return sorted(out, key=lambda d: d["_mtime"], reverse=True)


def _next(ctx: Context) -> list[dict]:
    """Bouts queued behind the running one: each card runner keeps a small next-<pid>.json while it works."""
    out, now = [], time.time()
    for folder in office.dirs(ctx):
        for path in sorted((folder / "duels").glob("next-*.json")):
            try:
                if now - path.stat().st_mtime > 3600:
                    continue      # a runner that died and left its list behind
                items = json.loads(path.read_text(encoding="utf-8")).get("next")
            except (OSError, ValueError, AttributeError):
                continue
            for it in items if isinstance(items, list) else []:
                if isinstance(it, dict) and isinstance(it.get("labels"), list):
                    out.append({"title": str(it.get("title") or "")[:90], "card": str(it.get("card") or ""), "labels": [str(x)[:60] for x in it["labels"][:6]]})
    return out[:20]


def _picks(ctx: Context) -> dict[str, int]:
    """Hand-chosen best duels, in order, from picks.json ({"picks": [id, ...]}) beside the duel files: id -> 1, 2, 3..."""
    out: dict[str, int] = {}
    for folder in office.dirs(ctx):
        try:
            ids = json.loads((folder / "duels" / "picks.json").read_text(encoding="utf-8")).get("picks")
        except (OSError, ValueError, AttributeError):
            continue
        for i in ids if isinstance(ids, list) else []:
            if isinstance(i, str) and ID.match(i) and i not in out:
                out[i] = len(out) + 1
    return out


def _after(query: dict) -> int:
    try:
        return max(0, int(str(query.get("after", "0"))))
    except ValueError:
        return 0


def _brief(d: dict) -> dict:
    return {"id": d.get("id"), "title": d.get("title"), "scene": d.get("scene"), "card": d.get("card"), "mode": d.get("mode") or "mirror",
            "status": d.get("status"), "winner": d.get("winner"), "ticks": d.get("ticks"),
            # Not worth replaying: a fight that broke before anything happened. Scripted: a stand-in with no model behind it.
            "playable": not (d.get("status") in ("no_contest", "stalled") and (d.get("ticks") or 0) < 3),
            "scripted": any(str(f.get("model") or "").startswith("scripted:") for f in d["fighters"]),
            "updated_at": d.get("updated_at"), "started_at": d.get("started_at"), "ended_at": d.get("ended_at"),
            "fighters": [{"corner": f.get("corner"), "label": f.get("label"), "kind": f.get("kind"), "result": f.get("result"),
                          "tone": f.get("tone")} for f in d["fighters"]]}


def _shape(d: dict, after: int) -> dict:
    out = {k: v for k, v in d.items() if k != "_mtime"}
    out["last_n"] = d["events"][-1]["n"] if d["events"] else 0
    out["events"] = [e for e in d["events"] if isinstance(e.get("n"), int) and e["n"] > after]
    return out


def running(ctx: Context) -> list[dict]:
    return [d for d in _all(ctx) if d.get("status") == "running"]


def get(ctx: Context, query: dict) -> dict:
    """The duel to show: the one running now, else the most recent one. `duel` is null when there has never been one."""
    duels = _all(ctx)
    if str(query.get("group", "")) != "1":     # a group run has one shared room and any number of units: only a viewer
        duels = [d for d in duels if d.get("mode") != "group"]      # that asks for them gets them
    live = [d for d in duels if d.get("status") == "running"]
    pick = (live or duels or [None])[0]
    order = _picks(ctx)
    recent = [{**_brief(d), **({"pick": order[d["id"]]} if d.get("id") in order else {})} for d in duels[:RECENT]]
    return {"next": _next(ctx), "duel": _shape(pick, _after(query)) if pick else None, "recent": recent}


def get_one(ctx: Context, duel_id: str, query: dict) -> dict | None:
    for d in _all(ctx):
        if d.get("id") == duel_id:
            return _shape(d, _after(query))
    return None


def live_entries(ctx: Context) -> list[dict]:
    """One entry per fighter of a running duel, in the shape of the office feed's `live` list, plus `duel` and `corner`."""
    out = []
    for d in running(ctx):
        for f in d["fighters"]:
            mine = [e for e in d["events"] if f.get("corner") in (e.get("world"), e.get("who")) and e.get("text")]
            entry = {"id": f"{d['id']}-{f.get('corner')}", "worker": "duel", "model": f.get("model"), "label": f.get("label"),
                     "kind": f.get("kind"), "test": d.get("title"), "detail": "duel", "duel": d["id"], "corner": f.get("corner"),
                     "step": f.get("ticks"), "started_at": d.get("started_at")}
            if mine:
                entry["doing"] = str(mine[-1]["text"])[:160]
            out.append(entry)
    return out
