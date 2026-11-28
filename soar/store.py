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
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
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

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in (
            "playbook_id", "state", "tier_index", "deadline", "due", "decision", "decided_by", "auto",
            "approvals", "required_approvals", "top_tier_approved", "plan", "steps", "params",
            "closed_as", "artefacts", "note")}
        d["incident"] = self.incident.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Run":
        d = dict(d)
        inc = Incident.from_dict(d.pop("incident"))
        return cls(incident=inc, **d)


class StateStore(ABC):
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
        """Record a nonce. Returns False if it was already used (a replay)."""

    @abstractmethod
    def record_containment(self, when: datetime) -> None: ...

    @abstractmethod
    def containments_since(self, since: datetime) -> int: ...


def _safe_name(incident_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in incident_id)


class JsonFileStore(StateStore):
    def __init__(self, root: Path | str):
        self.root = Path(root)
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        self._shared = self.root / "shared.json"

    # incident runs ---------------------------------------------------------
    def _run_path(self, incident_id: str) -> Path:
        return self.root / "runs" / f"{_safe_name(incident_id)}.json"

    def load(self, incident_id: str) -> Run | None:
        p = self._run_path(incident_id)
        if not p.is_file():
            return None
        return Run.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def save(self, run: Run) -> None:
        self._write(self._run_path(run.incident.id), run.to_dict())

    def list_ids(self) -> list[str]:
        out = []
        for p in sorted((self.root / "runs").glob("*.json")):
            out.append(json.loads(p.read_text(encoding="utf-8"))["incident"]["id"])
        return out

    # shared: nonces and containment timestamps -----------------------------
    def _read_shared(self) -> dict:
        if not self._shared.is_file():
            return {"nonces": {}, "containments": []}
        return json.loads(self._shared.read_text(encoding="utf-8"))

    def nonce_seen(self, nonce: str) -> bool:
        return nonce in self._read_shared()["nonces"]

    def consume_nonce(self, nonce: str, expires: datetime, now: datetime) -> bool:
        data = self._read_shared()
        if nonce in data["nonces"]:
            return False
        # Expired tokens are rejected before the nonce check, so their nonces can be dropped.
        data["nonces"] = {n: e for n, e in data["nonces"].items() if parse_time(e) > now}
        data["nonces"][nonce] = iso(expires)
        self._write(self._shared, data)
        return True

    def record_containment(self, when: datetime) -> None:
        data = self._read_shared()
        data["containments"].append(iso(when))
        data["containments"] = data["containments"][-500:]
        self._write(self._shared, data)

    def containments_since(self, since: datetime) -> int:
        return sum(1 for t in self._read_shared()["containments"] if parse_time(t) > since)

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        # Write-then-rename so a crash never leaves a half-written state file.
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
