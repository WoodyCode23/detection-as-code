"""python -m skillaudit <skill folder or file> [--allow-host HOST] [--json]"""

from __future__ import annotations

import argparse
import json
import sys

from skillaudit.audit import audit
from skillaudit.report import render


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m skillaudit", description="list what an agent skill would have an agent do; reads text only")
    ap.add_argument("path", help="a skill folder, or one file")
    ap.add_argument("--allow-host", action="append", default=[], help="a host you already trust (repeatable); subdomains count")
    ap.add_argument("--json", action="store_true", help="print the findings as JSON")
    args = ap.parse_args(argv)
    try:
        report = audit(args.path, args.allow_host)
    except FileNotFoundError:
        print(f"no such file or folder: {args.path}", file=sys.stderr)
        return 2
    out = json.dumps(report.to_dict(), indent=2) if args.json else render(report)
    sys.stdout.write(out.encode("utf-8", "replace").decode("utf-8") + "\n")
    return 1 if report.worst == "high" else 0
