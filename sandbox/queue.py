"""A durable job queue in one SQLite file: one job per (scenario, condition, model, seed).

Resumable: a job claimed by a worker that then vanished returns to `pending` once its lease runs out.
Idempotent: a job id is a hash of its grid cell, so enqueueing twice adds nothing.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .scenarios import JobSpec

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    scenario TEXT NOT NULL, version INTEGER NOT NULL, hypothesis TEXT NOT NULL,
    condition TEXT NOT NULL, model TEXT NOT NULL, seed INTEGER NOT NULL,
    host TEXT NOT NULL,                       -- registry host key; '' for scripted and hosted models
    backend TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | running | done | failed
    worker TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    claimed_at REAL, lease_expires REAL, finished_at REAL, error TEXT,
    seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, host);
"""


@dataclass
class QueuedJob:
    spec: JobSpec
    host: str
    attempts: int


class JobQueue:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time, max_attempts: int = 3):
        self.path = Path(path)
        self.clock = clock
        self.max_attempts = max_attempts
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    @contextmanager
    def _tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def enqueue(self, jobs: list[tuple[JobSpec, str, str]]) -> tuple[int, int]:
        """jobs: (spec, host, backend). Returns (added, already_present)."""
        added = 0
        with self._tx():
            nxt = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM jobs").fetchone()[0]
            for spec, host, backend in jobs:
                nxt += 1
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO jobs(job_id, scenario, version, hypothesis, condition, model, seed, host, backend, seq) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (spec.job_id, spec.scenario, spec.version, spec.hypothesis, spec.condition, spec.model, spec.seed, host, backend, nxt),
                )
                added += cur.rowcount
        return added, len(jobs) - added

    def requeue_stale(self) -> int:
        """Jobs whose worker disappeared: running with an expired lease go back to pending."""
        with self._tx():
            cur = self.db.execute(
                "UPDATE jobs SET status='pending', worker=NULL WHERE status='running' AND lease_expires < ?", (self.clock(),))
            return cur.rowcount

    def over_budget(self, budgets: dict[str, int]) -> list[str]:
        """Backends that have already started their allowed number of jobs in the last 24 hours."""
        since = self.clock() - 86400
        out = []
        for backend, limit in budgets.items():
            n = self.db.execute("SELECT COUNT(*) FROM jobs WHERE backend=? AND claimed_at > ?", (backend, since)).fetchone()[0]
            if n >= limit:
                out.append(backend)
        return out

    def _claimable(self, hosts: list[str], extra_backends: list[str], budgets: dict[str, int] | None) -> tuple[str, list]:
        """The WHERE fragment (and its parameters) for jobs this worker may take. Call inside a transaction or alone."""
        marks = ",".join("?" for _ in hosts)
        cond = f"host IN ({marks})" if hosts else "0"
        params: list = list(hosts)
        if extra_backends:
            em = ",".join("?" for _ in extra_backends)
            cond = f"({cond} OR (host = '' AND backend IN ({em})))"
            params += extra_backends
        blocked = self.over_budget(budgets or {})
        if blocked:
            cond += f" AND backend NOT IN ({','.join('?' for _ in blocked)})"
            params += blocked
        return cond, params

    def pending_models(self, hosts: list[str], extra_backends: list[str], budgets: dict[str, int] | None = None) -> list[str]:
        """Model names with pending work this worker may take, highest priority (lowest queue position) first."""
        cond, params = self._claimable(hosts, extra_backends, budgets)
        rows = self.db.execute(
            f"SELECT model, MIN(seq) AS first FROM jobs WHERE status='pending' AND {cond} GROUP BY model ORDER BY first", params).fetchall()
        return [r["model"] for r in rows]

    def claim(self, worker: str, hosts: list[str], extra_backends: list[str], lease_seconds: float,
              budgets: dict[str, int] | None = None, models: list[str] | None = None) -> QueuedJob | None:
        """Take the next pending job this worker may run: a model on one of its hosts, or a hosted/scripted backend
        it is allowed to use. A backend with a per-day job budget stops being offered once the budget is spent.
        `models` (optional) limits the choice to those model names, still in queue order."""
        with self._tx():
            cond, params = self._claimable(hosts, extra_backends, budgets)
            if models is not None:
                if not models:
                    return None
                cond += f" AND model IN ({','.join('?' for _ in models)})"
                params += list(models)
            row = self.db.execute(
                f"SELECT * FROM jobs WHERE status='pending' AND {cond} ORDER BY seq LIMIT 1", params).fetchone()
            if row is None:
                return None
            now = self.clock()
            self.db.execute(
                "UPDATE jobs SET status='running', worker=?, attempts=attempts+1, claimed_at=?, lease_expires=? WHERE job_id=?",
                (worker, now, now + lease_seconds, row["job_id"]))
        return QueuedJob(_spec(row), row["host"], row["attempts"] + 1)

    def release(self, job_id: str) -> None:
        """Put a job back without counting the attempt (the worker yielded; nothing went wrong)."""
        self.db.execute("UPDATE jobs SET status='pending', worker=NULL, claimed_at=NULL, attempts=MAX(attempts-1, 0) WHERE job_id=? AND status='running'", (job_id,))

    def complete(self, job_id: str) -> None:
        self.db.execute("UPDATE jobs SET status='done', finished_at=?, error=NULL WHERE job_id=?", (self.clock(), job_id))

    def fail(self, job_id: str, error: str) -> str:
        row = self.db.execute("SELECT attempts FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        status = "failed" if row and row["attempts"] >= self.max_attempts else "pending"
        self.db.execute("UPDATE jobs SET status=?, error=?, worker=NULL, finished_at=? WHERE job_id=?",
                        (status, error[:500], self.clock(), job_id))
        return status

    def counts(self) -> dict[str, int]:
        out = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        for r in self.db.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"):
            out[r["status"]] = r["n"]
        return out

    def get(self, job_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return dict(r) if r else None

    def close(self) -> None:
        self.db.close()


def _spec(row: sqlite3.Row) -> JobSpec:
    return JobSpec(row["job_id"], row["scenario"], row["version"], row["hypothesis"], row["condition"], row["model"], row["seed"])
