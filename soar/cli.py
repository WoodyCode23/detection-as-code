"""Command line: python -m soar {simulate,handle,token,decide,tick,audit}.

simulate     run an incident through the engine on a fake clock from a decisions script (dry-run, no key needed)
handle       feed an incident to a persistent state directory (what the Azure Function does)
token        mint a decision token for an approver (lab use; needs SOAR_SIGNING_KEY)
decide       submit a decision token
tick         process timers that are due (escalations, verifications, re-checks)
audit verify check the hash chain of an audit log
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import audit as audit_mod
from . import simulate as sim
from .clock import Clock
from .config import ConfigError, load_config
from .decisions import SigningKeyError, TokenSigner
from .model import Incident
from .playbooks import load_playbooks, validate_playbook, validate_set

DEFAULT_STATE = Path("soar-state")


def _load_incident(path: str) -> Incident:
    return Incident.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def _engine(args, clock=None):
    config = load_config(getattr(args, "config", None))
    return sim.make_engine(config=config, playbooks_dir=getattr(args, "playbooks", None),
                           state_dir=args.state_dir, clock=clock or Clock(), feedback_dir=args.out)


def cmd_simulate(args) -> int:
    config = load_config(args.config)
    incident = _load_incident(args.incident)
    script = sim.Script.load(args.decisions)
    state = args.state_dir
    res = sim.simulate(incident, script, config=config, playbooks_dir=args.playbooks, state_dir=state,
                       feedback_dir=args.out)
    print(f"Incident {incident.number}: {incident.title} [{incident.severity}]")
    print(f"Simulated from {script.start.isoformat().replace('+00:00', 'Z')}; connectors in dry-run; fake clock\n")
    print(sim.timeline(res.audit_path, incident.id, show_requests=not args.quiet))
    print("\n" + sim.summary(res))
    if state is None:
        shutil.rmtree(res.state_dir, ignore_errors=True)
    if args.expect_state and res.run.state != args.expect_state:
        print(f"expected final state {args.expect_state}, got {res.run.state}", file=sys.stderr)
        return 1
    return 0


def cmd_handle(args) -> int:
    engine = _engine(args)
    run = engine.handle(_load_incident(args.incident))
    print(f"incident {run.incident.id}: {run.state}, playbook {run.playbook_id}")
    return 0


def cmd_token(args) -> int:
    engine = _engine(args)
    print(engine.mint_token(args.incident_id, args.decision, args.approver, args.tier))
    return 0


def cmd_decide(args) -> int:
    engine = _engine(args)
    token = args.token if args.token != "-" else sys.stdin.readline().strip()
    out = engine.decide(token, args.authenticated_as, {"suppress_for": args.suppress_for} if args.suppress_for else None)
    print(f"{'accepted' if out.ok else 'REJECTED'}: {out.code}: {out.message} (state {out.state or 'unknown'})")
    return 0 if out.ok else 1


def cmd_tick(args) -> int:
    engine = _engine(args)
    engine.tick()
    for i in engine.store.list_ids():
        run = engine.store.load(i)
        print(f"{i}: {run.state}")
    return 0


def cmd_audit_verify(args) -> int:
    res = audit_mod.verify(args.log, args.expect_head)
    print(res.message)
    return 0 if res.ok else 1


def cmd_playbooks(args) -> int:
    d = Path(args.dir or load_config(args.config).playbooks_dir)
    from .playbooks import load_playbook
    pbs = [load_playbook(p) for p in sorted(d.glob("*.yaml"))]
    errors = validate_set(pbs) + [e for pb in pbs for e in validate_playbook(pb.data)]
    for e in errors:
        print(f"ERROR {e}")
    print(f"playbooks: {len(pbs)} checked, {len(errors)} errors")
    return 1 if errors else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="soar", description="Response pipelines for Sentinel incidents")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, state=True):
        p.add_argument("--config", help="connector/policy config (default: all dry-run)")
        p.add_argument("--playbooks", help="playbook directory (default: response/playbooks)")
        if state:
            p.add_argument("--state-dir", default=DEFAULT_STATE, type=Path)
        p.add_argument("--out", default="soar-out", help="where feedback drafts are written (gitignored)")

    p = sub.add_parser("simulate", help="run an incident through the engine on a fake clock")
    p.add_argument("incident", help="incident JSON")
    p.add_argument("--decisions", help="decisions script YAML (who decides what, when)")
    common(p, state=False)
    p.add_argument("--state-dir", type=Path, default=None, help="keep state and the audit log here (default: temporary)")
    p.add_argument("--quiet", action="store_true", help="hide the dry-run request lines")
    p.add_argument("--expect-state", help="exit 1 unless the run ends in this state (CI)")
    p.set_defaults(func=cmd_simulate)

    p = sub.add_parser("handle", help="start an incident in a persistent state directory")
    p.add_argument("incident")
    common(p)
    p.set_defaults(func=cmd_handle)

    p = sub.add_parser("token", help="mint a decision token (needs SOAR_SIGNING_KEY)")
    p.add_argument("incident_id")
    p.add_argument("--approver", required=True)
    p.add_argument("--decision", required=True, choices=["contain", "monitor", "false_positive", "benign_true_positive"])
    p.add_argument("--tier")
    common(p)
    p.set_defaults(func=cmd_token)

    p = sub.add_parser("decide", help="submit a decision token (use - to read it from stdin)")
    p.add_argument("token")
    p.add_argument("--authenticated-as", required=True,
                   help="the identity the caller proved (required); must equal the token's approver")
    p.add_argument("--suppress-for", help="ISO duration for a benign_true_positive suppression (capped by the playbook)")
    common(p)
    p.set_defaults(func=cmd_decide)

    p = sub.add_parser("tick", help="process due timers")
    common(p)
    p.set_defaults(func=cmd_tick)

    p = sub.add_parser("playbooks", help="validate the playbooks")
    p.add_argument("dir", nargs="?")
    p.add_argument("--config")
    p.set_defaults(func=cmd_playbooks)

    a = sub.add_parser("audit", help="audit log tools").add_subparsers(dest="audit_cmd", required=True)
    p = a.add_parser("verify", help="verify the hash chain")
    p.add_argument("log", type=Path, nargs="?", default=DEFAULT_STATE / "audit.jsonl")
    p.add_argument("--expect-head", help="the head hash recorded elsewhere; detects a truncated tail")
    p.set_defaults(func=cmd_audit_verify)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (SigningKeyError, ConfigError, KeyError, ValueError, LookupError, sim.ScriptError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
