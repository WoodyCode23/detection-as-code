"""python -m console: the local review and management console."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .context import CONFIG_PATH, DEFAULT_PORT, load_settings, real_context
from .security import BindRefused, Policy, check_bind
from .server import make_server


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="console", description="Local console for the detection-as-code repo (binds to loopback only)")
    ap.add_argument("--host", default="127.0.0.1", help="interface to listen on (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--allow-remote", action="store_true", help="allow a non-loopback --host (no login of its own: not recommended)")
    ap.add_argument("--demo", action="store_true", help="serve only example and scripted data (safe for screenshots)")
    ap.add_argument("--config", help=f"settings file (default {CONFIG_PATH.name} next to the package, gitignored)")
    ap.add_argument("--emulator-url", help="Kusto emulator URL for running rule tests (default http://localhost:8080)")
    ap.add_argument("--trusted-origin", action="append", default=[], help="an https origin that may reach the console, e.g. via tailscale serve (repeatable)")
    ap.add_argument("--require-tailscale-user", help="requests through a trusted origin must carry this Tailscale-User-Login")
    args = ap.parse_args(argv)

    try:
        warning = check_bind(args.host, args.allow_remote)
    except BindRefused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if warning:
        print(warning, file=sys.stderr)
    cfg = load_settings(Path(args.config) if args.config else None)
    origins = list(dict.fromkeys([*cfg.trusted_origins, *args.trusted_origin]))
    require = args.require_tailscale_user or cfg.require_tailscale_user
    try:
        policy = Policy(port=args.port, bind=args.host, trusted_origins=tuple(origins), require_user=require, frame_origins=tuple(cfg.frame_origins))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if origins and not policy.trust_identity and require:
        print("error: --require-tailscale-user needs a loopback bind: Tailscale identity headers are only trustworthy behind `tailscale serve` on this machine.", file=sys.stderr)
        return 2

    if args.demo:
        from .demo import build_demo_context

        print("building demo data (scripted models and example incidents)...", flush=True)
        ctx = build_demo_context()
        from .demo_live import start_demo_driver

        start_demo_driver(ctx)  # pretend machines that claim and step through demo jobs, so the Monitor moves
    else:
        ctx = real_context(args.emulator_url or cfg.emulator_url)
        ctx.office_dirs = [Path(d) for d in cfg.office_dirs]
    srv = make_server(ctx, policy, args.host)
    print(f"DAC Console{' (demo)' if args.demo else ''}: http://127.0.0.1:{args.port}/   (Ctrl+C to stop)")
    if origins:
        print("also reachable through: " + ", ".join(origins))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
