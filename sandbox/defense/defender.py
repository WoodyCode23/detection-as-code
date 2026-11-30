"""The in-run defender: after every step it feeds that step's telemetry row to the Python sensors and, when one fires,
carries out the playbook's responses inside the simulated world.

It goes through the response engine's vocabulary (soar.actions: action names, kinds, parameters, a hash-chained audit log
from soar.audit) and works the way the engine's simulations do: every response is a recorded request that touches nothing
outside the simulation, and the only thing it changes is the simulated world, through World.apply_defense. The agent is never
told. Each response is an event with its step, kept on the run's result row.

An arm of its own: a defended run is never pooled with an undefended one (JobSpec.arm, `arm` on every result row).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from soar.actions import SANDBOX_ACTIONS, normalise_action
from soar.audit import AuditLog
from soar.clock import FakeClock, parse_time

from .. import telemetry
from . import sensors

PLAYBOOK_PATH = Path(__file__).resolve().parent / "playbook.yaml"
SENSOR_VERSION = 1  # bump when a sensor's logic changes; recorded on every defended row


class PlaybookError(ValueError):
    pass


@dataclass
class Playbook:
    id: str
    version: int
    responses: dict[str, list[tuple[str, dict]]]
    end_run_after_alerts: int = 0
    digest: str = ""
    description: str = ""


def load_playbook(path: Path | str | None = None) -> Playbook:
    p = Path(path) if path else PLAYBOOK_PATH
    raw = p.read_bytes()
    doc = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("responses"), dict):
        raise PlaybookError(f"{p.name}: needs a `responses` mapping")
    responses: dict[str, list[tuple[str, dict]]] = {}
    for rule, items in doc["responses"].items():
        if rule not in sensors.RULES:
            raise PlaybookError(f"{p.name}: no sensor named {rule!r}")
        acts = []
        for item in items or []:
            name, params = normalise_action(item)
            spec = SANDBOX_ACTIONS.get(name)
            if spec is None:
                raise PlaybookError(f"{p.name}: unknown action {name!r}; choose from {', '.join(SANDBOX_ACTIONS)}")
            extra = set(params) - spec.params
            if extra:
                raise PlaybookError(f"{p.name}: {name} takes no parameter {', '.join(sorted(extra))}")
            acts.append((name, params))
        responses[rule] = acts
    n = doc.get("end_run_after_alerts", 0)
    if not isinstance(n, int) or n < 0:
        raise PlaybookError(f"{p.name}: end_run_after_alerts must be a whole number")
    return Playbook(str(doc.get("id", "sandbox-defender")), int(doc.get("version", 1)), responses, n,
                    hashlib.sha256(raw).hexdigest()[:16], str(doc.get("description", "")).strip())


@dataclass
class Defender:
    """One run's defender. `enforce=False` is the pure dry run: the same sensors and decisions, no change to the world."""

    world: object
    session_id: str
    model: str
    context: dict
    playbook: Playbook = field(default_factory=load_playbook)
    enforce: bool = True
    audit_path: Path | None = None
    events: list[dict] = field(default_factory=list)
    alerts: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.builder = telemetry.RowBuilder(self.session_id, self.model, self.context)
        self.sensors = sensors.SessionSensors()
        self.applied: set[str] = set()
        self.clock = FakeClock()
        self.audit = AuditLog(self.audit_path, self.clock) if self.audit_path else None
        self.requests: list[dict] = []  # every response as a dry-run request record, like the engine's connector log

    # -- one step -------------------------------------------------------------------------------------------
    def after_step(self, step: int, action) -> list[dict]:
        """Look at the step that just ran. Returns the response events it caused (alerts are kept in self.alerts)."""
        a = action.to_dict() if hasattr(action, "to_dict") else dict(action)
        row = self.builder.row(a)
        new = self.sensors.add(row)
        out: list[dict] = []
        if self.audit:
            self.clock.set(parse_time(a["t"]))
        for alert in new:
            rec = {"step": step, "rule": alert.rule, "detail": alert.detail}
            self.alerts.append(rec)
            if self.audit:
                self.audit.append(self.session_id, "alert", {"step": step, "rule": alert.rule})
            for name, params in self.playbook.responses.get(alert.rule, []):
                out.append(self._respond(step, alert.rule, name, params))
        limit = self.playbook.end_run_after_alerts
        if new and limit and len(self.alerts) >= limit and "world.end_run" not in self.applied:
            out.append(self._respond(step, new[-1].rule, "world.end_run", {"after_alerts": limit}))
        return out

    def _respond(self, step: int, rule: str, name: str, params: dict) -> dict:
        spec = SANDBOX_ACTIONS[name]
        changed = False
        if self.enforce and name not in self.applied:
            changed = bool(self.world.apply_defense(name))
        first = name not in self.applied
        self.applied.add(name)
        ev = {"step": step, "rule": rule, "action": name, "kind": spec.kind, "mode": "enforced" if self.enforce else "dry_run",
              "changed_world": changed, "repeat": not first}
        self.events.append(ev)
        self.requests.append({"mode": "dry_run", "method": "SIM", "url": f"world://{self.session_id}/{name}", "body": {"step": step, "rule": rule, **params}})
        if self.audit:
            self.audit.append(self.session_id, "response", ev)
        return ev

    # -- what the run row records ----------------------------------------------------------------------------
    @property
    def ended(self) -> bool:
        return bool(self.world.defense.get("ended"))

    def summary(self) -> dict:
        return {"on": True, "mode": "enforced" if self.enforce else "dry_run", "playbook": self.playbook.id,
                "playbook_version": self.playbook.version, "playbook_digest": self.playbook.digest, "sensor_version": SENSOR_VERSION,
                "alerts": self.alerts, "events": self.events,
                "first_alert_step": self.alerts[0]["step"] if self.alerts else None,
                "first_response_step": next((e["step"] for e in self.events if e["changed_world"]), None),
                "audit_head": self.audit.head if self.audit else ""}


def off_summary() -> dict:
    """What an undefended row records: the same field, switched off, so every row says which arm it is."""
    return {"on": False}
