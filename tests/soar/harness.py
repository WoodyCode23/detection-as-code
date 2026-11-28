"""Test harness: a real engine on a fake clock with dry-run connectors and a temporary state directory."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path

from soar.clock import FakeClock
from soar.config import Config
from soar.connectors import ConnectorSet
from soar.decisions import TokenSigner
from soar.engine import ScriptedSignals
from soar.model import Incident
from soar.simulate import make_engine

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "response" / "examples"
PLAYBOOKS = REPO / "response" / "playbooks"
KEY = "unit-test-signing-key-0123456789abcdef-not-a-secret"


def load_incident(name: str, **replace: str) -> Incident:
    text = (EXAMPLES / f"{name}.json").read_text(encoding="utf-8")
    for old, new in replace.items():
        text = text.replace(old.replace("__", "-"), new)
    return Incident.from_dict(json.loads(text))


class Harness:
    def __init__(self, tmp_path: Path, *, config: Config | None = None, playbooks_dir=None, connectors=None,
                 key: str = KEY):
        self.tmp = tmp_path
        self.config = config or Config()
        self.clock = FakeClock("2026-11-27T10:00:00Z")
        self.signer = TokenSigner(key)
        self.signals = ScriptedSignals([])
        self.connectors = connectors or ConnectorSet(self.config, env={}, console_out=lambda s: None)
        self.log = self.connectors.log
        self.state_dir = tmp_path / "state"
        self.out_dir = tmp_path / "out"
        self.playbooks_dir = playbooks_dir
        self.engine = self.new_engine()

    def new_engine(self):
        """A fresh engine over the SAME state directory: what a restarted process looks like."""
        return make_engine(config=self.config, playbooks_dir=self.playbooks_dir, state_dir=self.state_dir,
                           clock=self.clock, signer=self.signer, signals=self.signals, feedback_dir=self.out_dir,
                           connectors=self.connectors)

    # ----- actions
    def handle(self, incident: Incident | str, **replace):
        inc = load_incident(incident, **replace) if isinstance(incident, str) else incident
        self.engine.handle(inc)
        return inc

    def advance(self, **delta):
        from datetime import timedelta
        self.clock.advance(timedelta(**delta))
        self.engine.tick()

    def token(self, incident_id, decision, approver, tier=None) -> str:
        return self.engine.mint_token(incident_id, decision, approver, tier)

    def submit(self, token: str, authenticated_as="__token__", params=None):
        """What the decision endpoint does: the caller's authenticated identity defaults to the token's approver."""
        if authenticated_as == "__token__":
            try:
                body = token.split(".")[1]
                authenticated_as = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["apr"]
            except Exception:
                authenticated_as = "unknown"
        return self.engine.decide(token, authenticated_as, params)

    def decide(self, incident_id, decision, approver, tier=None, params=None, authenticated_as="__token__"):
        return self.submit(self.token(incident_id, decision, approver, tier), authenticated_as, params)

    # ----- inspection
    def run(self, incident_id):
        return self.engine.store.load(incident_id)

    def requests(self, *needles: str):
        return [r for r in self.log.entries if all(n in f"{r.method} {r.url}" for n in needles)]

    def audit(self, event: str | None = None, incident: str | None = None):
        return [e for e in self.engine.audit.entries(incident) if event is None or e["event"] == event]

    def audit_text(self) -> str:
        return (self.state_dir / "audit.jsonl").read_text(encoding="utf-8")


