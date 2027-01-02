"""Read-only feed of finished 3D design runs for the Office lab: GET /api/designs, /api/design/<id> and the meshes.

The files are baked elsewhere (the design benchmark's own `labfeed` tool) into <sandbox folder>/designs/: index.json,
<id>.json and <id>/<stage>/<part>.stl. This module only hands those files out. Ids, stages and part names are matched
against strict patterns before any path is built, so a request can never reach outside a designs folder.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import office
from .context import Context

ID = re.compile(r"^[0-9a-f]{16}$")
STAGES = ("final", "first_draft")
PART = re.compile(r"^[A-Za-z0-9_]{1,40}$")
MESH_PATH = re.compile(r"^/api/design/([0-9a-f]{16})/mesh/(final|first_draft)/([A-Za-z0-9_]{1,40})\.stl$")
MAX_MESH_BYTES = 8_000_000


def _folders(ctx: Context) -> list[Path]:
    return [f / "designs" for f in office.dirs(ctx) if (f / "designs").is_dir()]


def _read(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def index(ctx: Context) -> dict:
    tasks, runs, picks, seen = {}, [], [], set()
    for folder in _folders(ctx):
        doc = _read(folder / "index.json") or {}
        for t in doc.get("tasks") or []:
            if isinstance(t, dict) and t.get("id"):
                tasks.setdefault(str(t["id"]), t)
        for r in doc.get("runs") or []:
            if isinstance(r, dict) and ID.match(str(r.get("id") or "")) and r["id"] not in seen:
                seen.add(r["id"])
                runs.append(r)
        extra = _read(folder / "picks.json") or {}
        picks += [p for p in (extra.get("picks") or doc.get("picks") or []) if isinstance(p, str) and ID.match(p)]
    by_id = {r["id"]: r for r in runs}
    order, count = {}, {}
    for p in dict.fromkeys(picks):          # numbered 1, 2, 3 within each task, in the order they were picked
        if p in by_id:
            task = by_id[p].get("task")
            count[task] = count.get(task, 0) + 1
            order[p] = count[task]
    return {"tasks": [tasks[k] for k in sorted(tasks)], "runs": [{**r, **({"pick": order[r["id"]]} if r["id"] in order else {})} for r in runs]}


def one(ctx: Context, run_id: str) -> dict | None:
    if not ID.match(run_id):
        return None
    for folder in _folders(ctx):
        doc = _read(folder / f"{run_id}.json")
        if doc:
            return doc
    return None


def mesh(ctx: Context, path: str) -> bytes | None:
    """The bytes of one baked mesh for a request path, or None. Only a path that matches MESH_PATH is ever looked up."""
    m = MESH_PATH.match(path)
    if not m:
        return None
    run_id, stage, part = m.groups()
    for folder in _folders(ctx):
        f = folder / run_id / stage / f"{part}.stl"
        try:
            if f.is_file() and f.resolve().is_relative_to(folder.resolve()) and f.stat().st_size <= MAX_MESH_BYTES:
                return f.read_bytes()
        except OSError:
            continue
    return None
