"""Consume the event watcher's output, if there is any.

The watcher (built on another branch) appends one JSON object per line to watch-out/events.jsonl. This module codes
defensively against its absence and against anything odd in it: a missing file or an empty one is "no events", a bad
line is skipped and counted, and unknown event kinds are ignored. Fields the team reads (all optional except one id):

  ts        ISO time of the event
  kind      cve | new_cve | cve_published | kev_added   (a CVE event)
            disclosure | vendor_disclosure | advisory     (a vendor disclosure, no CVE needed)
  cve       the CVE id (also read from cve_id or id)
  kev       true when the watcher already knows the CVE is in CISA KEV (raises the job's priority)
  vendor, product, title, summary, source, url, cves   (disclosures; url is stored, never fetched)
  priority  optional integer 0..100 overriding the default

Progress is a byte offset in soc-out/watch-cursor.json, so an event is handled once; if the file shrinks (rotated or
rewritten) the cursor restarts at the top, and the queue's idempotent job ids absorb any repeats."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from intel.feeds import is_cve

from . import queue as q
from .facts import WATCH_CVE_KINDS, WATCH_DISCLOSURE_KINDS

MAX_LINE = 20000
MAX_EVENTS_PER_RUN = 500


@dataclass
class WatchBatch:
    events: list[dict] = field(default_factory=list)
    skipped: int = 0
    present: bool = False
    next_offset: int = 0


def _cursor(path: Path) -> int:
    try:
        return int(json.loads(path.read_text(encoding="utf-8")).get("offset", 0))
    except (OSError, ValueError, AttributeError):
        return 0


def save_cursor(path: Path, offset: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"offset": offset}), encoding="utf-8")


def normalise(ev: object) -> dict | None:
    """A handled event: {kind, cve?, priority, label, event}, or None when it is not one the team handles."""
    if not isinstance(ev, dict):
        return None
    kind = str(ev.get("kind", "")).lower()
    cve = next((str(ev[k]).upper() for k in ("cve", "cve_id", "id") if is_cve(str(ev.get(k, "")).upper())), "")
    prio = ev.get("priority")
    if kind in WATCH_CVE_KINDS and cve:
        default = q.PRIORITY_ACT if (kind == "kev_added" or ev.get("kev") is True) else q.PRIORITY_CVE
        label = cve
    elif kind in WATCH_DISCLOSURE_KINDS and (ev.get("title") or ev.get("summary")):
        default, label = q.PRIORITY_DISCLOSURE, str(ev.get("title") or ev.get("vendor") or "disclosure")[:120]
        cve = ""
    else:
        return None
    flat = {k: v for k, v in ev.items() if isinstance(v, (str, int, float, bool)) or (k == "cves" and isinstance(v, list))}
    return {"kind": kind, "cve": cve, "priority": int(prio) if isinstance(prio, int) and not isinstance(prio, bool) else default, "label": label, "event": flat}


def read_new(watch_file: Path, cursor_file: Path, advance: bool = True) -> WatchBatch:
    batch = WatchBatch()
    try:
        size = watch_file.stat().st_size
    except OSError:
        return batch
    batch.present = True
    offset = _cursor(cursor_file)
    if offset > size:
        offset = 0
    try:
        with watch_file.open("rb") as fh:
            fh.seek(offset)
            raw = fh.read()
    except OSError:
        return batch
    consumed = offset
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b"\n") and consumed + len(line) >= size:
            break  # a half-written last line: wait for the rest
        consumed += len(line)
        if len(line) > MAX_LINE or not line.strip():
            batch.skipped += 1 if line.strip() else 0
            continue
        try:
            ev = normalise(json.loads(line))
        except ValueError:
            ev = None
        if ev is None:
            batch.skipped += 1
        else:
            batch.events.append(ev)
        if len(batch.events) >= MAX_EVENTS_PER_RUN:
            break
    batch.next_offset = consumed
    if advance and batch.present:
        save_cursor(cursor_file, consumed)
    return batch


def enqueue_events(queue: q.SocQueue, events: list[dict]) -> tuple[int, int]:
    added = present = 0
    for e in events:
        if e["cve"]:
            _, new = queue.enqueue("cve", {"cve": e["cve"]}, e["label"], e["priority"])
        else:
            _, new = queue.enqueue("event", {"event": e["event"]}, e["label"], e["priority"])
        added += new
        present += not new
    return added, present
