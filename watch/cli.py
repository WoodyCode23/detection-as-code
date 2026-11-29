"""python -m watch once|serve|status"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import sys
import time
from pathlib import Path

from .config import ConfigError, REPO_ROOT, load_config
from .runner import DETECTORS, LockBusy, Options, once
from .state import State


def _opts(args) -> Options:
    only = tuple(s.strip() for s in (getattr(args, "only", "") or "").split(",") if s.strip())
    bad = set(only) - set(DETECTORS)
    if bad:
        raise SystemExit(f"unknown detector(s): {', '.join(sorted(bad))}; choose from {', '.join(DETECTORS)}")
    return Options(root=REPO_ROOT, config_path=Path(args.config) if args.config else None, only=only, dry_run=getattr(args, "dry_run", False),
                   stack_path=Path(args.stack) if getattr(args, "stack", None) else None,
                   vendors_path=Path(args.vendors) if getattr(args, "vendors", None) else None)


def _print(summary: dict) -> None:
    for name, s in summary["detectors"].items():
        print(f"  {name:12} " + (f"ok, {s['events']} new" if s["ok"] else f"ERROR {s['error']}"))
    for e in summary["new_events"]:
        print(f"  event {e['severity']:8} {e['kind']}: {e['title']}")
    if not summary["dry_run"]:
        r = summary.get("actions", {})
        done = [k for k in ("triage", "ci", "models", "notify") if k in r]
        print(f"  actions: {', '.join(done) or 'none'}; failed {len(r.get('failed', []))}; still pending {summary.get('pending_left', 0)}")


def cmd_once(args) -> int:
    try:
        summary = once(_opts(args))
    except LockBusy as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (ConfigError, OSError, ValueError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    print(f"watch pass at {summary['at']}" + (" (dry run, nothing saved)" if summary["dry_run"] else ""))
    _print(summary)
    return 0 if all(s["ok"] for s in summary["detectors"].values()) else 3


def cmd_serve(args, sleep=time.sleep, max_loops: int | None = None) -> int:
    if sys.stdout is None:                      # started by pythonw: keep a log instead of a console
        (REPO_ROOT / "watch-out").mkdir(exist_ok=True)
        sys.stdout = sys.stderr = open(REPO_ROOT / "watch-out" / "serve.log", "a", encoding="utf-8", buffering=1)
    try:
        cfg = load_config(Path(args.config) if args.config else None)
    except (ConfigError, OSError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    interval = float(args.interval if args.interval else cfg["interval_minutes"]) * 60
    loops = 0
    try:
        while True:
            try:
                cmd_once(args)
            except Exception as exc:            # never let the loop die
                print(f"watch pass failed: {type(exc).__name__}: {exc}", flush=True)
            loops += 1
            if max_loops is not None and loops >= max_loops:
                return 0
            sleep(interval + random.uniform(0, float(cfg["jitter_seconds"])))
    except KeyboardInterrupt:
        return 0


def cmd_status(args) -> int:
    out = REPO_ROOT / "watch-out"
    st = State(out / "state.json")
    try:
        last = json.loads((out / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = None
    print(f"state: {out / 'state.json'}")
    print(f"pending events: {len(st.pending)}   handled events: {len(st.done)}")
    for p in list(st.pending.values())[:10]:
        e = p["event"]
        print(f"  pending {e['severity']:8} {e['kind']}: {e['title'][:100]} (todo {', '.join(p['todo']) or 'nothing'}, attempts {p.get('attempts', 0)})")
    if not last:
        print("no pass has finished yet")
        return 0
    print(f"last pass: {last['at']}")
    for name, s in last["detectors"].items():
        print(f"  {name:12} " + (f"ok, {s['events']} new" if s["ok"] else f"ERROR {s['error']}"))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="watch", description="Event watcher: CVEs, vendor disclosures and new models in, triage and tests out")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--config", help="config file (default: watch/config.yaml if present, else the example)")
        p.add_argument("--stack", help="stack file (default: intel/stack/stack.yaml if present, else the example)")
        p.add_argument("--vendors", help="vendors file (default: intel/stack/vendors.yaml if present, else the example)")
        p.add_argument("--only", default="", help="comma list of detectors: " + ",".join(DETECTORS))

    p = sub.add_parser("once", help="one pass: detect, act, record. Safe to run twice")
    common(p)
    p.add_argument("--dry-run", action="store_true", help="show the new events without saving state or acting")
    p.set_defaults(func=cmd_once)
    p = sub.add_parser("serve", help="loop `once` forever (interval from config, plus jitter)")
    common(p)
    p.add_argument("--interval", type=float, help="minutes between passes (default: interval_minutes in config)")
    p.set_defaults(func=cmd_serve, dry_run=False)
    p = sub.add_parser("status", help="pending events and the last pass")
    p.set_defaults(func=cmd_status)
    args = ap.parse_args(argv)
    return args.func(args)
