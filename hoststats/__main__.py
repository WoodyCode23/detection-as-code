"""python -m hoststats serve: the read-only stats agent (see hoststats/agent.py and docs/stats-agent.md)."""

from __future__ import annotations

import argparse
import sys

from . import agent


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hoststats", description="Host statistics tools.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="serve this machine's stats read-only on GET /v1/stats (bearer token required)")
    sv.add_argument("--config", help=f"JSON config file (default: {agent.default_dir() / 'config.json'} if it exists)")
    sv.add_argument("--bind", help=f"address to listen on (default {agent.DEFAULT_BIND}; set the private-network address to reach it)")
    sv.add_argument("--port", type=int, help=f"port (default {agent.DEFAULT_PORT})")
    sv.add_argument("--token-file", help="file holding the bearer token (default: <profile>/.dac-stats-agent/token)")
    sv.add_argument("--label", help="machine label shown in the console instead of the host name")
    sv.add_argument("--models-dir", help="the Ollama models folder, so its disk space is reported")
    args = ap.parse_args(argv)
    try:
        cfg = agent.load_config(args.config, {"bind": args.bind, "port": args.port, "token_file": args.token_file, "label": args.label, "models_dir": args.models_dir})
        return agent.serve(cfg)
    except agent.AgentError as exc:
        print(f"stats agent: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
