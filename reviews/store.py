"""The owner's review notes: an append-only JSONL file (reviews-out/reviews.jsonl).

Events: status (set an item's status), comment (new, optionally a reply), edit (new text for a comment),
retry (jobs queued because of an item), grade (a structured grade of a virtual security team case),
verdict (a one-tap verdict on a sandbox run, see reviews/verdicts.py). Nothing is rewritten; the current state is folded from the events.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

STATUSES = ("finding", "investigate", "retry", "ok", "dismissed")
OPEN_STATUSES = ("finding", "investigate", "retry")
MAX_TEXT = 10_000
_LOCK = threading.Lock()


class ReviewError(ValueError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReviewStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    # -- reading ------------------------------------------------------------------------------
    def events(self) -> list[dict]:
        if not self.path.is_file():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def state(self) -> dict[str, dict]:
        """item id -> {status, status_ts, comments, retries, last_ts}"""
        items: dict[str, dict] = {}
        by_cid: dict[str, dict] = {}
        for ev in self.events():
            it = items.setdefault(ev["item"], {"status": None, "status_ts": None, "status_by": None, "comments": [], "retries": [], "grade": None, "grades": [], "verdict": None, "verdict_ts": None, "verdict_note": "", "last_ts": ev["ts"]})
            it["last_ts"] = max(it["last_ts"], ev["ts"])
            kind = ev["ev"]
            if kind == "status":
                it["status"], it["status_ts"], it["status_by"] = ev["status"], ev["ts"], ev.get("author", "local")
            elif kind == "comment":
                c = {"cid": ev["cid"], "parent": ev.get("parent"), "text": ev["text"], "ts": ev["ts"], "author": ev.get("author", "local"), "edited_ts": None, "edited_by": None, "history": []}
                by_cid[c["cid"]] = c
                it["comments"].append(c)
            elif kind == "edit" and ev["cid"] in by_cid:
                c = by_cid[ev["cid"]]
                c["history"].append(c["text"])
                c["text"], c["edited_ts"], c["edited_by"] = ev["text"], ev["ts"], ev.get("author", "local")
            elif kind == "grade":
                g = {"ts": ev["ts"], "author": ev.get("author", "local"), **ev["grade"]}
                it["grade"] = g  # the latest grade wins; earlier ones stay in `grades`
                it["grades"].append(g)
            elif kind == "verdict":
                it["verdict"], it["verdict_ts"], it["verdict_note"] = ev["verdict"], ev["ts"], ev.get("note", "")
            elif kind == "retry":
                it["retries"].append({"ts": ev["ts"], "author": ev.get("author", "local"), "mode": ev["mode"], "jobs": ev["jobs"], "detail": ev.get("detail", "")})
        return items

    def for_item(self, item_id: str) -> dict:
        return self.state().get(item_id) or {"status": None, "status_ts": None, "status_by": None, "comments": [], "retries": [], "grade": None, "grades": [], "verdict": None, "verdict_ts": None, "verdict_note": "", "last_ts": None}

    # -- writing ------------------------------------------------------------------------------
    def _append(self, ev: dict) -> dict:
        ev = {"ts": now_iso(), **ev}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(ev, ensure_ascii=True, sort_keys=True) + "\n")
        return ev

    @staticmethod
    def _text(text) -> str:
        if not isinstance(text, str) or not text.strip():
            raise ReviewError("comment text is required")
        if len(text) > MAX_TEXT:
            raise ReviewError(f"comment is longer than {MAX_TEXT} characters")
        return text.strip()

    def set_status(self, item: str, status: str, author: str = "local") -> dict:
        if status not in STATUSES:
            raise ReviewError(f"status must be one of {', '.join(STATUSES)}")
        return self._append({"ev": "status", "item": item, "status": status, "author": author})

    def add_comment(self, item: str, text: str, parent: str | None = None, author: str = "local") -> dict:
        text = self._text(text)
        if parent is not None and parent not in {c["cid"] for c in self.for_item(item)["comments"]}:
            raise ReviewError("the comment you are replying to does not exist on this item")
        return self._append({"ev": "comment", "item": item, "cid": uuid.uuid4().hex[:12], "text": text, "parent": parent, "author": author})

    def edit_comment(self, item: str, cid: str, text: str, author: str = "local") -> dict:
        text = self._text(text)
        if cid not in {c["cid"] for c in self.for_item(item)["comments"]}:
            raise ReviewError("no such comment on this item")
        return self._append({"ev": "edit", "item": item, "cid": cid, "text": text, "author": author})

    def record_grade(self, item: str, grade: dict, author: str = "local") -> dict:
        """A structured grade (see reviews/grades.py). The shape is validated here; whether its ids exist is the caller's job."""
        from .grades import validate_grade
        return self._append({"ev": "grade", "item": item, "grade": validate_grade(grade), "author": author})

    def set_verdict(self, item: str, verdict: str, note: str = "", author: str = "local", via: str = "") -> dict:
        from .verdicts import VERDICT_KEYS
        if verdict not in VERDICT_KEYS:
            raise ReviewError(f"verdict must be one of {', '.join(VERDICT_KEYS)}")
        if not isinstance(note, str) or len(note) > MAX_TEXT:
            raise ReviewError("note is too long")
        ev = {"ev": "verdict", "item": item, "verdict": verdict, "author": author}
        if note.strip():
            ev["note"] = note.strip()
        if via:
            ev["via"] = via[:80]  # the item whose "apply to similar" set this one
        return self._append(ev)

    def record_retry(self, item: str, mode: str, jobs: list[str], detail: str = "", author: str = "local") -> dict:
        return self._append({"ev": "retry", "item": item, "mode": mode, "jobs": jobs, "detail": detail, "author": author})
