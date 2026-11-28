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
    os.replace(tmp, path)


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


class Beat:
    """One worker's heartbeat. set() merges fields, write() replaces the file. Writing never raises."""

    def __init__(self, out_dir: Path, worker: str, host: str | None = None):
        self.out_dir = Path(out_dir)
        self.path = heartbeat_path(self.out_dir, worker)
        self.data: dict = {
            "worker": worker, "host": host if host is not None else platform.node(), "state": "idle", "yield_reason": "",
            "job_id": "", "scenario": "", "condition": "", "model": "", "seed": None, "step": 0, "max_steps": 0,
            "last_tool": "", "last_command": "", "last_reason": "", "rung_so_far": 0, "started_at": "", "updated_at": "",
            "next_update_s": 0,
        }

    def set(self, **kw) -> None:
        for k, v in kw.items():
            if k == "last_command":
                v = trim(v, MAX_COMMAND)
            elif k in ("last_reason", "yield_reason"):
                v = trim(v, MAX_REASON)
            elif isinstance(v, str):
                v = trim(v, 120)
            self.data[k] = v

    def clear_job(self) -> None:
        self.set(job_id="", scenario="", condition="", model="", seed=None, step=0, max_steps=0, last_tool="", last_command="",
                 last_reason="", rung_so_far=0, started_at="")

    def write(self, next_update_s: float = 0) -> None:
        self.data["updated_at"] = utc_iso()
        self.data["next_update_s"] = round(float(next_update_s), 1)
        try:
            write_atomic(self.path, self.data)
        except OSError:
            pass


def loads_path(out_dir: Path, worker: str) -> Path:
    """Where a worker remembers which models it loaded itself (see polite.LoadStore)."""
    return live_dir(out_dir) / (SAFE_NAME.sub("_", worker)[:80] + ".loads.json")
