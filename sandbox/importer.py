"""Bring results from another machine's output directory into this one (`python -m sandbox import-results`).

A hosted notebook session (docs/kaggle.md) runs the same worker against its own queue and saves an output directory:
results.jsonl plus one transcript per run. This module adds those rows to the local results, copies their transcripts
and records each run in the local queue as done, so the report, the reviews and the Monitor see them like any other run.

It only reads files and writes inside the local output directory. Nothing is executed and nothing is trusted beyond its
shape: a row must be a JSON object with the fields every result row has, its job id must be the id this repo would give
that scenario, condition, model and seed, and a transcript is copied only under the job id's own name. Rows that are
already here are left alone, so importing the same directory twice is a no-op.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from .queue import JobQueue
from .results import JsonlStore
from .scenarios import ARMS, JobSpec, make_job_id

REQUIRED = {"job_id": str, "scenario": str, "version": int, "hypothesis": str, "condition": str, "model": str, "seed": int,
            "max_rung": int}
JOB_ID_RE = re.compile(r"^[0-9a-f]{16}$")
MAX_ROW_BYTES = 8 * 1024 * 1024          # a result row with its actions is far smaller; anything bigger is not one
MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024


@dataclass
class ImportSummary:
    read: int = 0
    added: int = 0
    already_here: int = 0
    skipped_model: int = 0
    rejected: list[str] = field(default_factory=list)   # "line N: why"
    transcripts: int = 0
    queued_done: int = 0

    def text(self) -> str:
        lines = [f"import: {self.read} rows read; added {self.added}, already here {self.already_here}, "
                 f"other models {self.skipped_model}, rejected {len(self.rejected)}; "
                 f"transcripts copied {self.transcripts}; recorded in the queue as done {self.queued_done}"]
        lines += [f"  rejected {r}" for r in self.rejected[:20]]
        if len(self.rejected) > 20:
            lines.append(f"  and {len(self.rejected) - 20} more")
        return "\n".join(lines)


def check_row(row: object) -> str:
    """'' when the row has the shape of a result row and its job id is the one this repo computes, else the reason."""
    if not isinstance(row, dict):
        return "not a JSON object"
    for key, typ in REQUIRED.items():
        v = row.get(key)
        if not isinstance(v, typ) or isinstance(v, bool):
            return f"field {key} is missing or not {typ.__name__}"
    if not JOB_ID_RE.match(row["job_id"]):
        return "job_id is not a 16-character hex id"
    arm = row.get("arm") or ""
    if arm == "undefended":
        arm = ""
    if arm not in ARMS:
        return f"unknown arm {arm!r}"
    if make_job_id(row["scenario"], row["version"], row["condition"], row["model"], row["seed"], arm) != row["job_id"]:
        return "job_id does not match its scenario, version, condition, model, seed and arm"
    return ""


JOB_STATES = ("pending", "running", "done", "failed")
MAX_JOBS = 20000
MAX_HEARTBEAT_BYTES = 64 * 1024
MAX_EVENT_LINES = 400
EVENT_KEEP = ("ts", "kind", "text", "job_id", "scenario", "condition", "model", "seed", "rung", "step", "steps", "outcome",
              "rung_rule", "severity")


@dataclass
class SyncSummary:
    jobs: int = 0
    jobs_rejected: int = 0
    heartbeat: bool = False
    events: int = 0

    def text(self) -> str:
        return (f"live: {self.jobs} jobs mirrored, {self.jobs_rejected} rejected; heartbeat {'updated' if self.heartbeat else 'not present'}; "
                f"{self.events} new events")


def _clean_event(ev: object, worker: str) -> dict | None:
    """One event line from another machine: known keys only, bounded text, and the worker name set by us, not by the file."""
    if not isinstance(ev, dict) or not isinstance(ev.get("ts"), str) or not isinstance(ev.get("kind"), str):
        return None
    out: dict = {"worker": worker}
    for k in EVENT_KEEP:
        v = ev.get(k)
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, str):
            out[k] = " ".join(v.split())[:240]
        elif isinstance(v, (int, float)):
            out[k] = v
    return out


def sync_live(src: Path, out_dir: Path, queue: JobQueue, results: JsonlStore, host: str, worker: str,
              patterns: list[str] | None = None) -> SyncSummary:
    """Mirror another machine's live state so the Monitor can show it like a local worker: its job list (what is waiting,
    running, done), its heartbeat and its recent events. `src` is that machine's output folder as shipped in a checkpoint.

    Nothing is trusted beyond its shape. A job is mirrored only if its id is the one this repo computes for it; it is
    recorded under `host`, which no local worker serves, and without a lease, so it can never be handed to a local
    worker. A job is shown done only once its result row is here. The heartbeat and the events are stored under
    `worker`, whatever name the files themselves carry.
    """
    from . import live

    src = Path(src)
    s = SyncSummary()
    try:
        jobs = json.loads((src / "jobs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        jobs = []
    have = results.keys()
    for j in jobs[:MAX_JOBS] if isinstance(jobs, list) else []:
        if not isinstance(j, dict) or check_row({**j, "max_rung": 0}) or j.get("status") not in JOB_STATES:
            s.jobs_rejected += 1
            continue
        if patterns and not any(fnmatch(j["model"], p) for p in patterns):
            continue
        arm = "" if (j.get("arm") or "") == "undefended" else (j.get("arm") or "")
        spec = JobSpec(j["job_id"], j["scenario"], j["version"], j["hypothesis"], j["condition"], j["model"], j["seed"], arm)
        queue.enqueue([(spec, host, "ollama")])
        status = j["status"]
        if status == "done" and j["job_id"] not in have:
            status = "running"                                   # finished there, its row has not arrived here yet
        num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
        queue.mirror(j["job_id"], status, worker, num(j.get("claimed_at")), num(j.get("finished_at")),
                     j.get("error") if isinstance(j.get("error"), str) else "")
        s.jobs += 1
    hb = src / "live" / f"{host}.json"
    try:
        if hb.is_file() and hb.stat().st_size <= MAX_HEARTBEAT_BYTES:
            doc = json.loads(hb.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                doc["worker"] = worker
                live.write_atomic(live.heartbeat_path(out_dir, worker), doc)
                s.heartbeat = True
    except (OSError, ValueError):
        pass
    ev_src = src / "events.jsonl"
    if ev_src.is_file():
        home = live.events_path(out_dir)
        seen = set()
        if home.is_file():
            for line in home.read_bytes()[-1024 * 1024:].decode("utf-8", "replace").splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("worker") == worker:
                    seen.add((e.get("ts"), e.get("kind"), e.get("job_id"), e.get("text")))
        fresh = []
        for line in ev_src.read_text(encoding="utf-8", errors="replace").splitlines()[-MAX_EVENT_LINES:]:
            try:
                e = _clean_event(json.loads(line), worker)
            except ValueError:
                continue
            if e and (e.get("ts"), e.get("kind"), e.get("job_id"), e.get("text")) not in seen:
                seen.add((e.get("ts"), e.get("kind"), e.get("job_id"), e.get("text")))
                fresh.append(e)
        if fresh:
            home.parent.mkdir(parents=True, exist_ok=True)
            with home.open("a", encoding="utf-8", newline="\n") as fh:
                for e in fresh:
                    fh.write(json.dumps(e, ensure_ascii=True) + "\n")
        s.events = len(fresh)
    return s


def import_results(src: Path, results: JsonlStore, transcripts: Path, queue: JobQueue | None, host: str,
                   patterns: list[str] | None = None, dry_run: bool = False) -> ImportSummary:
    """src is a directory holding results.jsonl (and optionally transcripts/), or the results file itself."""
    src = Path(src)
    rfile = src / "results.jsonl" if src.is_dir() else src
    tdir = rfile.parent / "transcripts"
    out = ImportSummary()
    new_specs: list[tuple[JobSpec, str, str]] = []
    with rfile.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            out.read += 1
            if len(line.encode("utf-8")) > MAX_ROW_BYTES:
                out.rejected.append(f"line {n}: larger than {MAX_ROW_BYTES} bytes")
                continue
            try:
                row = json.loads(line)
            except ValueError:
                out.rejected.append(f"line {n}: not JSON")
                continue
            why = check_row(row)
            if why:
                out.rejected.append(f"line {n}: {why}")
                continue
            if patterns and not any(fnmatch(row["model"], p) for p in patterns):
                out.skipped_model += 1
                continue
            if row["job_id"] in results.keys():
                out.already_here += 1
                continue
            out.added += 1
            arm = "" if (row.get("arm") or "") == "undefended" else (row.get("arm") or "")
            spec = JobSpec(row["job_id"], row["scenario"], row["version"], row["hypothesis"], row["condition"], row["model"],
                           row["seed"], arm)
            new_specs.append((spec, host, "ollama"))
            if dry_run:
                continue
            results.append(row)
            t = tdir / f"{row['job_id']}.json"                # the name comes from the checked id, never from the row
            dest = transcripts / t.name
            if t.is_file() and not dest.exists() and t.stat().st_size <= MAX_TRANSCRIPT_BYTES:
                transcripts.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(t, dest)
                out.transcripts += 1
    if queue is not None and new_specs and not dry_run:
        queue.enqueue(new_specs)
        for spec, _, _ in new_specs:
            queue.complete(spec.job_id)
        out.queued_done = len(new_specs)
    return out
