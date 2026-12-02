"""Saves a running session's results to a private dataset every few minutes (docs/kaggle.md, "Checkpoints").

A hosted session only keeps its output folder if it ends cleanly, so a session that dies takes every finished run with
it. This script runs next to the worker inside the session. On each pass it copies the result rows, the transcripts and
a small progress file into a staging folder and uploads that folder as a new version of one private dataset owned by
the account that runs the notebook. At home the dataset is downloaded and read with `python -m sandbox import-results`.

It reads files and uploads them; it starts nothing and executes nothing from the results. The upload uses the session's
own login through the hosting service's library, so no credential is written here or in the notebook.

    python kaggle/checkpoint.py --out /kaggle/working/sandbox-out --stage /tmp/dac-checkpoint --minutes 5
    python kaggle/checkpoint.py --out ... --stage ... --once          one upload, then exit

It stops after the pass that follows the appearance of `<out>/checkpoint.stop`.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

DATASET_SLUG = "dac-sandbox-live"
STOP_NAME = "checkpoint.stop"
EVENTS_TAIL_BYTES = 256 * 1024
JOB_COLUMNS = ("job_id", "scenario", "version", "hypothesis", "condition", "model", "seed", "arm", "status", "worker",
               "claimed_at", "finished_at", "error")


def job_list(out: Path) -> list[dict]:
    """Every job in the session's queue with its status, so the home Monitor can show what is waiting and running."""
    db = out / "queue.db"
    if not db.is_file():
        return []
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(f"SELECT {', '.join(JOB_COLUMNS)} FROM jobs ORDER BY seq").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    jobs = []
    for r in rows:
        d = dict(zip(JOB_COLUMNS, r))
        d["error"] = (d["error"] or "")[:160]
        jobs.append(d)
    return jobs


def queue_counts(out: Path) -> dict:
    """Job counts per status and per model, read-only. An unreadable queue gives empty counts, not an error."""
    counts: dict = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    by_model: dict = {}
    db = out / "queue.db"
    if not db.is_file():
        return {"counts": counts, "models": by_model}
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            for model, status, n in con.execute("SELECT model, status, COUNT(*) FROM jobs GROUP BY model, status"):
                counts[status] = counts.get(status, 0) + n
                by_model.setdefault(model, {})[status] = n
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return {"counts": counts, "models": by_model}


def progress(out: Path, started: float, now: float, final: bool) -> dict:
    doc = {"updated": now, "started": started, "final": final, **queue_counts(out)}
    hb = out / "live" / "kaggle.json"
    try:
        beat = json.loads(hb.read_text(encoding="utf-8"))
        doc["now"] = {k: beat.get(k) for k in ("state", "model", "scenario", "condition", "updated_at")}
    except (OSError, ValueError):
        doc["now"] = None
    commit = out / "repo-commit.txt"
    doc["repo_commit"] = commit.read_text(encoding="utf-8").strip()[:40] if commit.is_file() else ""
    return doc


def stage(out: Path, staging: Path, doc: dict) -> int:
    """Copy what a checkpoint holds into staging/sandbox-out. Returns the number of result rows staged."""
    dest = staging / "sandbox-out"
    dest.mkdir(parents=True, exist_ok=True)
    rows = 0
    res = out / "results.jsonl"
    if res.is_file():
        shutil.copyfile(res, dest / "results.jsonl")
        with (dest / "results.jsonl").open(encoding="utf-8") as fh:
            rows = sum(1 for line in fh if line.strip())
    tdir = out / "transcripts"
    if tdir.is_dir():
        (dest / "transcripts").mkdir(exist_ok=True)
        for p in tdir.glob("*.json"):
            target = dest / "transcripts" / p.name
            if not target.exists() or target.stat().st_size != p.stat().st_size:
                shutil.copyfile(p, target)
    hb = out / "live" / "kaggle.json"                      # what the worker is doing right now, slot by slot
    if hb.is_file():
        (dest / "live").mkdir(exist_ok=True)
        shutil.copyfile(hb, dest / "live" / "kaggle.json")
    ev = out / "events.jsonl"
    if ev.is_file():                                       # the recent events only: whole lines from the last part of the log
        data = ev.read_bytes()[-EVENTS_TAIL_BYTES:]
        (dest / "events.jsonl").write_bytes(data[data.find(b"\n") + 1:] if len(data) == EVENTS_TAIL_BYTES else data)
    (dest / "jobs.json").write_text(json.dumps(job_list(out)), encoding="utf-8")
    doc["result_rows"] = rows
    (dest / "progress.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return rows


def upload(staging: Path, note: str) -> str:
    """Upload the staging folder as a new version of the account's private dataset. Returns the dataset handle."""
    import kagglehub  # only present inside a hosted session

    handle = f"{kagglehub.whoami()['username']}/{DATASET_SLUG}"
    kagglehub.dataset_upload(handle, str(staging), version_notes=note)
    return handle


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Save a running session's results to a private dataset every few minutes")
    ap.add_argument("--out", required=True, help="the session's sandbox output folder")
    ap.add_argument("--stage", required=True, help="a scratch folder to build each upload in")
    ap.add_argument("--minutes", type=float, default=3.0, help="minutes between uploads (default 3)")
    ap.add_argument("--once", action="store_true", help="one upload, then exit")
    args = ap.parse_args(argv)
    out, staging = Path(args.out), Path(args.stage)
    started = time.time()
    while True:
        stopping = args.once or (out / STOP_NAME).exists()
        now = time.time()
        doc = progress(out, started, now, final=stopping)
        rows = stage(out, staging, doc)
        try:      # every pass: the heartbeat and the job list change even when no run has finished
            handle = upload(staging, f"{rows} rows, {doc['counts']['pending']} waiting" + (" (final)" if stopping else ""))
            print(f"checkpoint: {rows} rows saved to {handle}", flush=True)
        except Exception as exc:                          # a failed upload must never stop the run; the next pass retries
            print(f"checkpoint: upload failed, will retry: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
        if stopping:
            return 0
        deadline = time.time() + max(args.minutes, 0.5) * 60
        while time.time() < deadline and not (out / STOP_NAME).exists():
            time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
