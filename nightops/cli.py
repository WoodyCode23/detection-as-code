"""Command line: python -m nightops {serve,start,stop,mode,status,plan}."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
import time
from pathlib import Path

from . import api
from .common import next_occurrence
from .config import ConfigError, ha_token, load_config
from .controller import Controller, ControllerBusy
from .ha import HAClient
from .plan import PlanError, load_plan, size_plan
from .procs import Launcher


def _cfg(args):
    return load_config(Path(args.config) if args.config else None)


def _launcher(cfg, root: Path, settings) -> Launcher:
    return Launcher(settings.workers.keys(), cfg["power"]["extra_guids"], cwd=root, log_dir=root / "nightops-out")


def cmd_serve(args) -> int:
    from sandbox.config import load_settings
    cfg, root = _cfg(args), Path.cwd()
    if sys.stdout is None:        # started by pythonw (Task Scheduler): keep a log instead of a console
        (root / "nightops-out").mkdir(exist_ok=True)
        sys.stdout = sys.stderr = open(root / "nightops-out" / "serve.log", "a", encoding="utf-8", buffering=1)
    settings = load_settings(base=root)
    ha = None
    h = cfg["home_assistant"]
    if h["enabled"]:
        token = ha_token(cfg)
        if not token:
            print("home_assistant.enabled is true but no token found (env var or token_file); HA polling will report an auth error",
                  file=sys.stderr)
        ha = HAClient(h["base_url"], token)
    ctrl = Controller(cfg, root, _launcher(cfg, root, settings), ha=ha, settings=settings, log=lambda m: print(m, flush=True))
    try:
        notes = ctrl.recover()
    except ControllerBusy as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for n in notes:
        print(f"nightops: {n}", flush=True)
    print(f"nightops: serving (end_time {cfg['end_time']}, HA {'on' if ha else 'off'}, auto_start {'on' if cfg['auto_start']['enabled'] else 'off'})", flush=True)
    try:
        while True:
            ctrl.tick()
            ctrl.clock.sleep(cfg["tick_seconds"])
    except KeyboardInterrupt:
        ctrl.shutdown()
        return 0


def cmd_start(args) -> int:
    cfg = _cfg(args)
    try:
        req = api.request_start(args.plan or cfg["default_plan"], "cli", getpass.getuser())
    except api.RequestError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"start requested ({req['plan']}); the controller (`python -m nightops serve`) picks it up")
    return 0


def cmd_mode(args) -> int:
    try:
        api.request_mode(args.mode, "cli", getpass.getuser(), plan=args.plan or "", until=args.until or "")
    except api.RequestError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"run mode {args.mode} requested; the controller (`python -m nightops serve`) picks it up")
    return 0


def cmd_stop(args) -> int:
    api.request_stop("cli", getpass.getuser())
    print("stop requested")
    return 0


def cmd_status(args) -> int:
    print(json.dumps(api.read_status(), indent=1))
    return 0


def cmd_plan(args) -> int:
    if not args.dry_run:
        print("only --dry-run is supported: it shows what tonight's plan would run, without starting anything", file=sys.stderr)
        return 2
    from sandbox.backends.registry import load_registry
    from sandbox.config import load_settings
    from sandbox.scenarios import load_scenarios
    cfg, root = _cfg(args), Path.cwd()
    name = args.name or cfg["default_plan"]
    try:
        plan = load_plan(name)
    except PlanError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    settings, reg = load_settings(base=root), load_registry()
    import yaml
    from sandbox.config import PKG_DIR
    lp = PKG_DIR / "model-lineup.yaml"
    lineup = yaml.safe_load(lp.read_text(encoding="utf-8")) if lp.is_file() else {}
    from sandbox.results import results_store
    results = list(results_store(settings.results).rows())
    now = time.time()
    until = next_occurrence(now, cfg["end_time"])
    sz = size_plan(plan, reg, settings, load_scenarios(), until - now, results, lineup, cfg["sizing"])
    print(f"plan {plan.name}: {plan.description}")
    print(f"night: now to {cfg['end_time']} ({(until - now) / 3600:.1f} h); download check skipped in a dry run")
    for w, mp in sz.machines.items():
        print(f"  {w}: {len(mp.jobs)} runs fit (est {mp.est_s / 3600:.1f} h of {mp.budget_s / 3600:.1f} h), "
              f"{mp.trimmed} do not fit, {mp.already_done} already done")
        for m, src in mp.sources.items():
            print(f"      {m}: estimate from {src}")
    for what, why in sz.dropped:
        print(f"  left out: {what}: {why}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nightops", description="Overnight mode controller")
    ap.add_argument("--config", help="config yaml (default overnight/config.yaml or the example)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the controller in the foreground").set_defaults(func=cmd_serve)
    p = sub.add_parser("start", help="ask the controller to start a night")
    p.add_argument("--plan")
    p.set_defaults(func=cmd_start)
    sub.add_parser("stop", help="ask the controller to stop the night (the same as: mode off)").set_defaults(func=cmd_stop)
    p = sub.add_parser("mode", help="ask for a run mode: off, spare (spare capacity, until switched off) or away (apps closed, full plan)")
    p.add_argument("mode", choices=api.MODES)
    p.add_argument("--plan")
    p.add_argument("--until", metavar="HH:MM", help="away only: end time; without it Away is a toggle, on until switched off")
    p.set_defaults(func=cmd_mode)
    sub.add_parser("status", help="print status.json").set_defaults(func=cmd_status)
    p = sub.add_parser("plan", help="show what a plan would run tonight")
    p.add_argument("name", nargs="?")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_plan)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
