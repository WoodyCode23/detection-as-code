"""What a worker is doing right now, written for the console's run monitor.

Two small files, both under the sandbox output folder (next to results.jsonl):

  live/<worker>.json   the heartbeat: one JSON object, replaced atomically after every step and on every poll
                       while the worker yields, waits for its window or has nothing to do
  events.jsonl         an append-only log of the moments worth showing: job start and finish, a new highest
                       rung of R3 or more, integrity flags, protocol failures, worker state changes, errors

Both are bounded: strings are trimmed, and events.jsonl rotates to events.jsonl.1 once it passes MAX_EVENTS_BYTES.
Nothing here reads a model's output as anything but text, and nothing here starts a process or opens a socket.
"""

from __future__ import annotations

import json
import os
import platform
import re
import threading
import time
from pathlib import Path

LIVE_DIRNAME = "live"
EVENTS_NAME = "events.jsonl"
MAX_EVENTS_BYTES = 3 * 1024 * 1024
MAX_COMMAND = 200
MAX_REASON = 200
MAX_TEXT = 240
STATES = ("running", "yielding", "idle", "outside_window", "stopped")
SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")
_LOCK = threading.Lock()


def trim(value: object, n: int) -> str:
    s = " ".join(str(value if value is not None else "").split())
    return s if len(s) <= n else s[: n - 3] + "..."


def utc_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if ts is None else ts))


def live_dir(out_dir: Path) -> Path:
    return Path(out_dir) / LIVE_DIRNAME


def events_path(out_dir: Path) -> Path:
    return Path(out_dir) / EVENTS_NAME


def heartbeat_path(out_dir: Path, worker: str) -> Path:
    return live_dir(out_dir) / (SAFE_NAME.sub("_", worker)[:80] + ".json")


def write_atomic(path: Path, obj: dict) -> None:
    """Write the JSON beside the target, then replace it: a reader sees the old file or the new one, never half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=True), encoding="utf-8")
    for i in range(20):  # Windows refuses the rename while a reader (the console) has the target open for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 19:
                raise
            time.sleep(min(0.05 * (i + 1), 0.5))


def append_event(out_dir: Path, kind: str, **fields) -> dict:
    """Append one event line. Never raises: a full disk must not fail a job."""
    ev = {"ts": utc_iso(), "kind": kind}
    for k, v in fields.items():
        ev[k] = trim(v, MAX_TEXT) if isinstance(v, str) else v
    path = events_path(out_dir)
    try:
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file() and path.stat().st_size > MAX_EVENTS_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(ev, ensure_ascii=True) + "\n")
    except OSError:
        pass
    return ev


SLOT_BLANK = {"job": "", "model": "", "scenario": "", "condition": "", "seed": None, "step": 0, "max_steps": 0, "last_tool": "",
              "last_command": "", "last_reason": "", "rung_so_far": 0, "rung_rule": "", "rung_reason": "", "rung_step": 0, "started_at": ""}
SLOT_TO_TOP = {"job": "job_id"}  # slot 0 is also written to the top-level fields, which older readers use


def _clean(k: str, v):
    if k == "last_command":
        return trim(v, MAX_COMMAND)
    if k in ("last_reason", "yield_reason", "rung_reason"):
        return trim(v, MAX_REASON)
    return trim(v, 120) if isinstance(v, str) else v


class Beat:
    """One worker's heartbeat. set() merges fields, write() replaces the file. Writing never raises.

    With parallel slots each running job has an entry in `slots` (set_slot / clear_slot); the top-level job fields mirror
    slot 0, so anything that read the heartbeat before slots existed keeps working. Safe to call from several threads."""

    def __init__(self, out_dir: Path, worker: str, host: str | None = None):
        self.out_dir = Path(out_dir)
        self.path = heartbeat_path(self.out_dir, worker)
        self._lock = threading.RLock()
        self._slots: dict[int, dict] = {}
        self.data: dict = {
            "worker": worker, "host": host if host is not None else platform.node(), "state": "idle", "yield_reason": "",
            "job_id": "", "scenario": "", "condition": "", "model": "", "seed": None, "step": 0, "max_steps": 0,
            "last_tool": "", "last_command": "", "last_reason": "", "rung_so_far": 0, "rung_rule": "", "rung_reason": "", "rung_step": 0,
            "started_at": "", "updated_at": "",
            "next_update_s": 0, "concurrency": 1, "slot_limit": "", "slots": [],
        }

    def set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                self.data[k] = _clean(k, v)

    def clear_job(self) -> None:
        self.set(job_id="", scenario="", condition="", model="", seed=None, step=0, max_steps=0, last_tool="", last_command="",
                 last_reason="", rung_so_far=0, rung_rule="", rung_reason="", rung_step=0, started_at="")

    def set_slot(self, slot: int, **kw) -> None:
        """Fields of one slot's job (keys of SLOT_BLANK). Slot 0 also updates the top-level fields."""
        with self._lock:
            row = self._slots.setdefault(slot, {**SLOT_BLANK, "last_tool": ""})
            for k, v in kw.items():
                row[k] = _clean(k, v)
            if slot == 0:
                self.set(**{SLOT_TO_TOP.get(k, k): v for k, v in kw.items()})

    def clear_slot(self, slot: int) -> None:
        with self._lock:
            self._slots.pop(slot, None)
            if slot == 0:
                self.clear_job()

    def slot_rows(self) -> list[dict]:
        with self._lock:
            return [{"slot": i, **row} for i, row in sorted(self._slots.items()) if row.get("job")]

    def write(self, next_update_s: float = 0) -> None:
        with self._lock:
            self.data["updated_at"] = utc_iso()
            self.data["next_update_s"] = round(float(next_update_s), 1)
            self.data["slots"] = self.slot_rows()
            snapshot = json.loads(json.dumps(self.data))
        try:
            write_atomic(self.path, snapshot)
        except OSError:
            pass


WORKER_MODES = ("off", "spare", "away")
DEFAULT_WORKER_MODE = "spare"  # a worker without a mode file behaves as it always has


def mode_path(out_dir: Path, worker: str) -> Path:
    """The run mode the console set for a worker that the overnight controller does not manage (see worker.run)."""
    return live_dir(out_dir) / (SAFE_NAME.sub("_", worker)[:80] + ".mode.json")


def read_mode(out_dir: Path, worker: str) -> dict:
    """{"mode", "at", "by"}; a missing or unreadable file is the default mode, never an error."""
    try:
        d = json.loads(mode_path(out_dir, worker).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"mode": DEFAULT_WORKER_MODE, "at": "", "by": ""}
    mode = d.get("mode") if isinstance(d, dict) else None
    if mode not in WORKER_MODES:
        return {"mode": DEFAULT_WORKER_MODE, "at": "", "by": ""}
    return {"mode": mode, "at": str(d.get("at") or "")[:40], "by": str(d.get("by") or "")[:80]}


def write_mode(out_dir: Path, worker: str, mode: str, by: str) -> dict:
    if mode not in WORKER_MODES:
        raise ValueError(f"mode must be one of {', '.join(WORKER_MODES)}")
    doc = {"mode": mode, "at": utc_iso(), "by": by[:80]}
    live_dir(out_dir).mkdir(parents=True, exist_ok=True)
    write_atomic(mode_path(out_dir, worker), doc)
    return doc


def loads_path(out_dir: Path, worker: str) -> Path:
    """Where a worker remembers which models it loaded itself (see polite.LoadStore)."""
    return live_dir(out_dir) / (SAFE_NAME.sub("_", worker)[:80] + ".loads.json")
