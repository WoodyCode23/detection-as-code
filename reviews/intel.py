"""Review items raised by the event watcher: a stack finding or a vendor disclosure that a person should look at.

The item list is derived data for the other item types (results, rules), but a watcher finding has no other
home, so these are kept in reviews-out/intel-items.json (gitignored with the rest of reviews-out/). The owner's
status and notes live in the usual ReviewStore, keyed by the item id, so they survive a re-run.
"""

from __future__ import annotations

import json
import os
import re
import tempfile

from .sources import Sources
from .store import ReviewStore, now_iso

MAX_ITEMS = 500
ID_RE = re.compile(r"^intel-[a-z0-9][a-z0-9._-]{0,120}$")


def intel_id(*parts: str) -> str:
    """Content-based id, so the same finding is the same item on every run."""
    raw = "-".join(re.sub(r"[^a-z0-9._]+", "-", str(p).lower()).strip("-") for p in parts if p)
    return ("intel-" + raw)[:120].rstrip("-.")


def _read(src: Sources) -> list[dict]:
    try:
        doc = json.loads(src.intel_items_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = doc.get("items") if isinstance(doc, dict) else None
    return [r for r in rows if isinstance(r, dict) and ID_RE.match(str(r.get("id", "")))] if isinstance(rows, list) else []


def load_intel_items(src: Sources) -> list[dict]:
    """Items in the shape build_items() returns for every other type."""
    out = []
    for r in _read(src):
        out.append({
            "id": r["id"], "type": "intel", "title": str(r.get("title", ""))[:200], "scenario": "", "hypothesis": "", "condition": "",
            "model": "", "seed": None, "max_rung": None, "group": "", "when": str(r.get("when", "")), "headline": str(r.get("headline", ""))[:300],
            "summary": str(r.get("summary", ""))[:4000],
            "evidence": [{"kind": "report", "label": "Triage report", "ref": r["id"], "path": str(r.get("report", ""))[:300]}],
        })
    return out


def _write(src: Sources, rows: list[dict]) -> None:
    src.reviews_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="intel-items.", suffix=".tmp", dir=str(src.reviews_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"items": rows[-MAX_ITEMS:]}, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, src.intel_items_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def add_intel_item(src: Sources, store: ReviewStore, item_id: str, title: str, headline: str, summary: str, report: str = "",
                   status: str = "finding", author: str = "watch") -> bool:
    """Create the item (once) and put the plain-English summary in as its first note. Returns False if it already existed."""
    if not ID_RE.match(item_id):
        raise ValueError("bad intel item id")
    rows = _read(src)
    if any(r["id"] == item_id for r in rows):
        return False
    rows.append({"id": item_id, "title": title, "headline": headline, "summary": summary, "report": report, "when": now_iso()})
    _write(src, rows)
    store.set_status(item_id, status, author)
    store.add_comment(item_id, summary, author=author)
    return True
