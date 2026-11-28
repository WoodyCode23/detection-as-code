"""Run an incident through the real engine on a fake clock, from a script of human decisions.

The decisions script says who decides what at which fake time:

    start: "2026-11-27T10:00:00Z"        # fake clock at the moment the incident arrives
    signals: [ "+45m" ]                  # moments the rule fires AGAIN (what verification and monitoring see)
    events:
      - { at: "+20m", approver: bob, decision: contain }
      - { at: "+25m", approver: carol, decision: contain, tier: tier2, params: { suppress_for: P14D } }
    until: "+2d"                         # optional stop time; default: until nothing is pending

`at` is an offset from `start` (+30s, +15m, +2h, +1d, or combined like +1d30m) or an absolute UTC timestamp. An event at exactly a
tier's deadline arrives in time. The simulation uses the same engine code that a deployment would, with all
connectors in dry-run; the only simulated parts are the clock and the humans.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from . import audit as audit_mod
from .audit import AuditLog
from .clock import FakeClock, parse_time
from .config import Config, load_config
from .connectors import ConnectorSet
from .decisions import ApproverDirectory, TokenSigner
from .engine import Engine, Outcome, ScriptedSignals
from .model import Incident
from .playbooks import load_playbooks
from .store import JsonFileStore, Run

_OFFSET = re.compile(r"^\+((?:\d+[smhd])+)$")
_PART = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
DEFAULT_START = "2026-11-27T10:00:00Z"


class ScriptError(ValueError):
    pass


def parse_at(value, start: datetime) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else parse_time(value.isoformat())
    text = str(value).strip()
    m = _OFFSET.match(text)
    if m:
        delta = timedelta()
        for n, unit in _PART.findall(m.group(1)):
            delta += timedelta(**{_UNITS[unit]: int(n)})
        return start + delta
    try:
        return parse_time(text)
    except ValueError:
        raise ScriptError(f"bad time {value!r}: use +15m, +2h, +1d or an ISO UTC timestamp") from None


@dataclass
class Script:
    start: datetime
    events: list[dict] = field(default_factory=list)
    signals: list[datetime] = field(default_factory=list)
    until: datetime | None = None

    @classmethod
    def from_dict(cls, doc: dict | None) -> "Script":
        doc = doc or {}
        start = parse_at(doc.get("start", DEFAULT_START), parse_time(DEFAULT_START))
        events = []
        for i, ev in enumerate(doc.get("events") or []):
            missing = {"at", "approver", "decision"} - set(ev)
            if missing:
                raise ScriptError(f"event {i + 1} is missing {', '.join(sorted(missing))}")
            events.append({**ev, "at": parse_at(ev["at"], start)})
        events.sort(key=lambda e: e["at"])
        return cls(start, events, [parse_at(s, start) for s in doc.get("signals") or []],
                   parse_at(doc["until"], start) if doc.get("until") else None)

    @classmethod
    def load(cls, path: Path | str | None) -> "Script":
        if path is None:
            return cls.from_dict(None)
        return cls.from_dict(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def make_engine(*, config: Config | None = None, playbooks_dir: Path | str | None = None, state_dir: Path | str,
                clock=None, signer: TokenSigner | None = None, signals=None, feedback_dir="soar-out",
                connectors: ConnectorSet | None = None, console_out=None, env=None, rules=None) -> Engine:
    config = config or Config()
    state_dir = Path(state_dir)
    clock = clock or FakeClock(DEFAULT_START)
    connectors = connectors or ConnectorSet(config, env=env, console_out=console_out)
    return Engine(
        playbooks=load_playbooks(playbooks_dir or config.playbooks_dir),
        store=JsonFileStore(state_dir), audit=AuditLog(state_dir / "audit.jsonl", clock),
        signer=signer or TokenSigner.from_env(), directory=ApproverDirectory.load(config.approvers_path),
        connectors=connectors, clock=clock, config=config, signals=signals, feedback_dir=feedback_dir, rules=rules)


@dataclass
class SimResult:
    engine: Engine
    run: Run
    outcomes: list[tuple[dict, Outcome]]
    state_dir: Path

    @property
    def audit_path(self) -> Path:
        return self.state_dir / "audit.jsonl"


def simulate(incident: Incident, script: Script, *, config: Config | None = None, playbooks_dir=None,
             state_dir: Path | str | None = None, feedback_dir="soar-out", signer: TokenSigner | None = None,
             rules=None, env=None) -> SimResult:
    config = config or Config()
    state = Path(state_dir) if state_dir else Path(tempfile.mkdtemp(prefix="soar-sim-"))
    clock = FakeClock(script.start)
    engine = make_engine(
        config=config, playbooks_dir=playbooks_dir, state_dir=state, clock=clock,
        signer=signer or TokenSigner.ephemeral(), signals=ScriptedSignals(script.signals),
        feedback_dir=feedback_dir, console_out=lambda text: None, env={**(env or {}), "SOAR_FORCE_DRY_RUN": "1"}, rules=rules)   # a simulation never goes live
    engine.handle(incident)
    events, outcomes = list(script.events), []
    for _ in range(10_000):
        candidates = [t for t in (engine.next_due(), events[0]["at"] if events else None) if t is not None]
        if not candidates:
            break
        t = min(candidates)
        if script.until and t > script.until:
            break
        clock.set(max(t, clock.now()))
        while events and events[0]["at"] <= clock.now():
            ev = events.pop(0)
            outcomes.append((ev, _play(engine, incident.id, ev)))
        engine.tick()
    return SimResult(engine, engine.store.load(incident.id), outcomes, state)


def _play(engine: Engine, incident_id: str, ev: dict) -> Outcome:
    try:
        token = engine.mint_token(incident_id, ev["decision"], ev["approver"], ev.get("tier"))
    except ValueError:
        # Nobody reachable holds a role the tiers accept: mint it for tier 1 so the ENGINE rejects it and audits why.
        first = engine.playbooks[engine.store.load(incident_id).playbook_id].tiers[0]["name"]
        token = engine.mint_token(incident_id, ev["decision"], ev["approver"], first)
    return engine.decide(token, ev.get("params"), authenticated_as=ev.get("authenticated_as", ev["approver"]))


# --------------------------------------------------------------------- timeline
def _brief(d: dict, *keys) -> str:
    return " ".join(f"{k}={d[k]}" for k in keys if k in d and d[k] not in (None, "", [], {}))


def format_entry(e: dict, show_requests: bool = True) -> list[str]:
    d, ev = e["data"], e["event"]
    stamp = e["ts"].replace("T", " ").rstrip("Z")
    head = f"{stamp}  {ev:<20}"
    if ev == "state":
        lines = [f"{head} {d['from']} -> {d['to']}  ({d['why']})"]
    elif ev == "step":
        lines = [f"{head} [{d['status']}] {d['label']}" + (f": {d['detail']}" if d.get("detail") and d["status"] != "succeeded" else "")]
        if show_requests:
            for r in d.get("requests", []):
                body = f"  {json.dumps(r['body'], sort_keys=True)}" if r.get("body") else ""
                lines.append(f"{'':>22}{r['mode']:>8}  {r['method']} {r['url']}{body}")
    elif ev == "notify":
        lines = [f"{head} {d['kind']} -> {', '.join(d['channels'])} ({d['status']})"]
    elif ev == "decision.rejected":
        lines = [f"{head} REJECTED {d['code']}: {d['message']}" + (f" (approver {d['approver']})" if d.get("approver") else "")]
    elif ev == "guard.refused":
        lines = [f"{head} REFUSED {'; '.join(d.get('reasons') or [d.get('reason', '')])}"]
    else:
        lines = [f"{head} {_brief(d, *d.keys())}"]
    return lines


def timeline(path: Path | str, incident_id: str | None = None, show_requests: bool = True) -> str:
    out = []
    for e in AuditLog(path, FakeClock()).entries():
        if incident_id is None or e["incident"] in (incident_id, None):
            out += format_entry(e, show_requests)
    return "\n".join(out)


def summary(res: SimResult) -> str:
    run = res.run
    v = audit_mod.verify(res.audit_path)
    lines = [
        f"final state : {run.state}" + (f" ({run.closed_as})" if run.closed_as else ""),
        f"playbook    : {run.playbook_id}",
        f"decision    : {run.decision or '-'} by {run.decided_by or '-'}" + (" [automatic]" if run.auto else ""),
        f"requests    : {len(res.engine.connectors.log)} (all dry-run)" if all(
            r.mode == "dry_run" for r in res.engine.connectors.log.entries) else "requests    : includes LIVE calls",
        f"audit chain : {v.message}",
    ]
    if run.artefacts:
        lines.append("artefacts   : " + ", ".join(run.artefacts))
    return "\n".join(lines)
