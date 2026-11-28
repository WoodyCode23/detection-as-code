"""Where pipeline state lives.

`StateStore` is the interface the engine needs; `JsonFileStore` is the
implementation used in simulation and the lab (one JSON file per incident, plus
a small file for the shared things: used nonces and containment timestamps).
An Azure Table implementation would satisfy the same interface, which is why
the engine never touches the files itself.

State per incident is a `Run`. Every step the engine takes is recorded in
`run.steps` under an idempotency key, which is what makes a crashed run safe
to resume: a step with status `succeeded` is never executed twice.
"""

from __future__ import annotations

import json
import os
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .clock import iso, parse_time
from .model import Incident

# Run states (docs/response-design.md). MONITORING is the wait after a `monitor` decision.
NEW, ENRICHED, AWAITING_DECISION, DECIDED, ACTING, VERIFYING = (
    "NEW", "ENRICHED", "AWAITING_DECISION", "DECIDED", "ACTING", "VERIFYING")
MONITORING, CLOSED, HELD, FAILED = "MONITORING", "CLOSED", "HELD", "FAILED"
TERMINAL = {CLOSED}


@dataclass
class Run:
    incident: Incident
    playbook_id: str
    state: str = NEW
    tier_index: int = 0
    deadline: str | None = None          # when the current tier's SLA runs out
    due: dict | None = None              # {"kind": "verify"|"monitor", "at": iso, "since": iso}
    decision: str | None = None
    decided_by: str | None = None        # approver id, or "auto: no human response"
    auto: bool = False
    approvals: list[dict] = field(default_factory=list)   # accepted approvals for the pending decision
    required_approvals: int = 1
    top_tier_approved: bool = False
    plan: list[dict] = field(default_factory=list)        # frozen at decision time
    steps: dict[str, dict] = field(default_factory=dict)  # idempotency key -> {status, ...}
    params: dict = field(default_factory=dict)            # unsigned hints from the decider (suppression period)
    closed_as: str | None = None
    artefacts: list[str] = field(default_factory=list)
    note: str = ""
    version: int = 0                      # optimistic concurrency: save() fails if the stored copy moved on

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in (
            "playbook_id", "state", "tier_index", "deadline", "due", "decision", "decided_by", "auto",
            "approvals", "required_approvals", "top_tier_approved", "plan", "steps", "params",
            "closed_as", "artefacts", "note", "version")}
        d["incident"] = self.incident.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Run":
        d = dict(d)
        inc = Incident.from_dict(d.pop("incident"))
        return cls(incident=inc, **d)


try:                      # POSIX
    import fcntl
except ImportError:       # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None


def _try_lock(fd: int) -> bool:
    """Non-blocking exclusive lock on the whole file (byte 0 on Windows). True if we got it."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


class StaleRunError(RuntimeError):
    """save() was given a run that someone else changed since it was loaded."""


class LockTimeout(RuntimeError):
    pass


class StateStore(ABC):
    @abstractmethod
    def lock(self, name: str):
        """Context manager serialising work on `name` (an incident) across threads and processes.
        Re-entrant for the same thread. An Azure Table deployment uses the entity ETag instead
        (save() with If-Match on `version`)."""

    @abstractmethod
    def load(self, incident_id: str) -> Run | None: ...

    @abstractmethod
    def save(self, run: Run) -> None: ...

    @abstractmethod
    def list_ids(self) -> list[str]: ...

    @abstractmethod
    def nonce_seen(self, nonce: str) -> bool: ...

    @abstractmethod
    def consume_nonce(self, nonce: str, expires: datetime, now: datetime) -> bool:
        """Atomic check-and-set: record the nonce and return True, or return False if it was already
        used. This is the single gate every state-changing decision passes through. Azure Table
        equivalent: a conditional insert (If-None-Match: *) of a row keyed by the nonce; 409 means replay."""

    @abstractmethod
    def record_containment(self, when: datetime) -> None: ...

    @abstractmethod
    def containments_since(self, since: datetime) -> int: ...


def _safe_name(incident_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in incident_id)


class JsonFileStore(StateStore):
    LOCK_TIMEOUT = 20.0

    def __init__(self, root: Path | str):
        self.root = Path(root)
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        (self.root / "nonces").mkdir(exist_ok=True)
        (self.root / "locks").mkdir(exist_ok=True)
        self._shared = self.root / "shared.json"
        self._local = threading.local()

    # locking ---------------------------------------------------------------
    @contextmanager
    def lock(self, name: str):
        """An OS advisory lock on a lock file that is never deleted.

        flock (POSIX) or msvcrt.locking (Windows) is released by the kernel when the holder dies, so
        there is no stale-lock heuristic to get wrong: a slow holder keeps its lock for as long as it
        is alive, and nobody can steal it or delete it from under it."""
        held = getattr(self._local, "held", None)
        if held is None:
            held = self._local.held = {}
        if held.get(name):
            held[name] += 1
            try:
                yield
            finally:
                held[name] -= 1
            return
        fd = os.open(self.root / "locks" / f"{_safe_name(name)}.lock", os.O_CREAT | os.O_RDWR)
        deadline = time.monotonic() + self.LOCK_TIMEOUT
        try:
            while not _try_lock(fd):
                if time.monotonic() > deadline:
                    raise LockTimeout(f"could not lock {name}")
                time.sleep(0.01)
        except BaseException:
            os.close(fd)
            raise
        held[name] = 1
        try:
            yield
        finally:
            held[name] = 0
            _unlock(fd)
            os.close(fd)

    # incident runs ---------------------------------------------------------
    def _run_path(self, incident_id: str) -> Path:
        return self.root / "runs" / f"{_safe_name(incident_id)}.json"

    def load(self, incident_id: str) -> Run | None:
        p = self._run_path(incident_id)
        if not p.is_file():
            return None
        return Run.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def save(self, run: Run) -> None:
        p = self._run_path(run.incident.id)
        with self.lock(f"save-{run.incident.id}"):
            stored = json.loads(p.read_text(encoding="utf-8")).get("version", 0) if p.is_file() else None
            expected = run.version if stored is not None else 0
            if (stored is None and run.version != 0) or (stored is not None and stored != run.version):
                raise StaleRunError(f"{run.incident.id}: stored version {stored}, this copy is version {run.version}")
            run.version += 1
            self._write(p, run.to_dict())

    def list_ids(self) -> list[str]:
        out = []
        for p in sorted((self.root / "runs").glob("*.json")):
            out.append(json.loads(p.read_text(encoding="utf-8"))["incident"]["id"])
        return out

    # nonces: one O_EXCL marker file per nonce ----------------------------------
    def _nonce_path(self, nonce: str) -> Path:
        return self.root / "nonces" / _safe_name(nonce)

    def nonce_seen(self, nonce: str) -> bool:
        return self._nonce_path(nonce).exists()

    def consume_nonce(self, nonce: str, expires: datetime, now: datetime) -> bool:
        try:
            fd = os.open(self._nonce_path(nonce), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(iso(expires))
        self._prune_nonces(now)
        return True

    def _prune_nonces(self, now: datetime) -> None:
        # Expired tokens are rejected before the nonce check, so their markers are no longer needed.
        for p in (self.root / "nonces").iterdir():
            try:
                if parse_time(p.read_text(encoding="utf-8")) < now - timedelta(days=1):
                    p.unlink()
            except (OSError, ValueError):
                pass

    # containment timestamps (shared across incidents) -----------------------------
    def _read_shared(self) -> dict:
        if not self._shared.is_file():
            return {"containments": []}
        return json.loads(self._shared.read_text(encoding="utf-8"))

    def record_containment(self, when: datetime) -> None:
        with self.lock("shared"):
            data = self._read_shared()
            data["containments"].append(iso(when))
            data["containments"] = data["containments"][-500:]
            self._write(self._shared, data)

    def containments_since(self, since: datetime) -> int:
        return sum(1 for t in self._read_shared()["containments"] if parse_time(t) > since)

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        # Write-then-rename so a crash never leaves a half-written state file.
        tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
