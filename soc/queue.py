"""The team's job queue: one SQLite file (soc-out/queue.db), a separate job type with a priority field.

A minimal equivalent of the sandbox queue (sandbox/queue.py is built around scenario grids, so case jobs get their own
table rather than bending it). Same ideas: durable, idempotent (a job id is a hash of what it is about), leases that
expire so a vanished worker's job comes back, and bounded attempts. Higher `priority` is claimed first, so an Act-level
case jumps ahead of routine ones. Priorities: 90 for KEV-listed or kev_added events, 50 for CVE events, 40 for vendor
disclosures, 10 for backlog; a job's priority only ever goes up when the same finding is seen again."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS soc_jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                       -- cve | event
    payload TEXT NOT NULL,                    -- JSON: {"cve": ...} or {"event": {...}}
    label TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,     -- 0..100, higher first
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | running | done | failed
    worker TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    claimed_at REAL, lease_expires REAL, finished_at REAL, error TEXT, case_id TEXT, outcome TEXT,
    created REAL NOT NULL, seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS soc_jobs_status ON soc_jobs(status, priority);
"""
PRIORITY_ACT, PRIORITY_CVE, PRIORITY_DISCLOSURE, PRIORITY_BACKLOG = 90, 50, 40, 10


def job_id_for(kind: str, payload: dict) -> str:
    basis = payload.get("cve") if kind == "cve" else json.dumps(payload.get("event"), sort_keys=True)
    return hashlib.sha256(f"{kind}:{basis}".encode()).hexdigest()[:16]


class SocQueue:
    def __init__(self, path: Path | str, clock: Callable[[], float] = time.time, max_attempts: int = 2):
        self.path = str(path)
        self.clock = clock
        self.max_attempts = max_attempts
        self._lock = threading.RLock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=60, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def enqueue(self, kind: str, payload: dict, label: str, priority: int = PRIORITY_CVE) -> tuple[str, bool]:
        """(job id, added). Seeing the same finding again raises a pending job's priority, never lowers it."""
        jid = job_id_for(kind, payload)
        priority = max(0, min(100, int(priority)))
        with self._lock:
            nxt = self.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM soc_jobs").fetchone()[0]
            cur = self.db.execute("INSERT OR IGNORE INTO soc_jobs(job_id, kind, payload, label, priority, created, seq) VALUES (?,?,?,?,?,?,?)",
                                  (jid, kind, json.dumps(payload, sort_keys=True), label[:200], priority, self.clock(), nxt))
            if cur.rowcount == 0:
                self.db.execute("UPDATE soc_jobs SET priority = MAX(priority, ?) WHERE job_id = ? AND status = 'pending'", (priority, jid))
            return jid, cur.rowcount == 1

    def requeue_stale(self) -> int:
        with self._lock:
            return self.db.execute("UPDATE soc_jobs SET status='pending', worker=NULL WHERE status='running' AND lease_expires < ?", (self.clock(),)).rowcount

    def claim(self, worker: str, lease_seconds: float = 3600) -> dict | None:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT * FROM soc_jobs WHERE status='pending' ORDER BY priority DESC, seq LIMIT 1").fetchone()
                if row is None:
                    self.db.execute("COMMIT")
                    return None
                now = self.clock()
                self.db.execute("UPDATE soc_jobs SET status='running', worker=?, attempts=attempts+1, claimed_at=?, lease_expires=? WHERE job_id=?",
                                (worker, now, now + lease_seconds, row["job_id"]))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        job = dict(row)
        job["payload"] = json.loads(job["payload"])
        job["attempts"] += 1
        return job

    def complete(self, job_id: str, case_id: str, outcome: str) -> None:
        with self._lock:
            self.db.execute("UPDATE soc_jobs SET status='done', finished_at=?, error=NULL, case_id=?, outcome=? WHERE job_id=?", (self.clock(), case_id, outcome, job_id))

    def fail(self, job_id: str, error: str) -> str:
        with self._lock:
            row = self.db.execute("SELECT attempts FROM soc_jobs WHERE job_id=?", (job_id,)).fetchone()
            status = "failed" if row and row["attempts"] >= self.max_attempts else "pending"
            self.db.execute("UPDATE soc_jobs SET status=?, error=?, worker=NULL, finished_at=? WHERE job_id=?", (status, error[:500], self.clock(), job_id))
            return status

    def counts(self) -> dict[str, int]:
        out = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        with self._lock:
            for r in self.db.execute("SELECT status, COUNT(*) AS n FROM soc_jobs GROUP BY status"):
                out[r["status"]] = r["n"]
        return out

    def jobs(self, status: str | None = None) -> list[dict]:
        with self._lock:
            if status:
                rows = self.db.execute("SELECT * FROM soc_jobs WHERE status=? ORDER BY priority DESC, seq", (status,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM soc_jobs ORDER BY priority DESC, seq").fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.db.close()
