"""Command line: python -m intel {check,map,run}."""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from . import mapping, model, pipeline, report
from .feeds.nvd import Nvd
from .http import Client
from .normalize import load_aliases

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "intel-out"


def _load(args) -> tuple[list, list, dict]:
    stack_path, stack_real = model.resolve(args.stack, "stack.yaml", "stack.example.yaml")
    vendors_path, vendors_real = model.resolve(args.vendors, "vendors.yaml", "vendors.example.yaml")
    print(f"stack:   {stack_path} ({'REAL, private' if stack_real else 'example'})")
    print(f"vendors: {vendors_path} ({'REAL, private' if vendors_real else 'example'})")
    assets = model.load_stack(stack_path)
    vendors = model.load_vendors(vendors_path)
    meta = {
        "stack": stack_path.name, "stack_kind": "real" if stack_real else "example",
        "vendors": vendors_path.name, "vendors_kind": "real" if vendors_real else "example",
    }
    return assets, vendors, meta


def cmd_check(args) -> int:
    try:
        assets, vendors, _ = _load(args)
    except (model.ModelError, OSError) as exc:
        for p in getattr(exc, "problems", [str(exc)]):
            print(f"ERROR {p}")
        return 1
    n = sum(len(a.software) for a in assets)
    print(f"ok: {len(assets)} assets, {n} software entries, {len(vendors)} vendors")
    return 0


def cmd_run(args) -> int:
    try:
        assets, vendors, meta = _load(args)
    except (model.ModelError, OSError) as exc:
        for p in getattr(exc, "problems", [str(exc)]):
            print(f"ERROR {p}", file=sys.stderr)
        return 1
    out = Path(args.out)
    client = Client(cache_dir=out / "cache")
    sources = frozenset(s.strip() for s in args.sources.split(",") if s.strip())
    unknown = sources - set(pipeline.ALL_SOURCES)
    if unknown:
        print(f"unknown sources: {', '.join(sorted(unknown))}; choose from {', '.join(pipeline.ALL_SOURCES)}", file=sys.stderr)
        return 2
    opts = pipeline.Options(sources=sources, past_months=args.past_months, scorecard_volume=not args.no_volume)
    meta["sources"] = sorted(sources)
    res = pipeline.run(assets, vendors, client, load_aliases(), opts)
    paths = report.write_outputs(res, out, meta)
    c = {p: sum(t.priority == p for t in res.findings) for p in ("P1", "P2", "P3", "P4")}
    print(f"findings: {len(res.findings)}  P1 {c['P1']}  P2 {c['P2']}  P3 {c['P3']}  P4 {c['P4']}  disclosures: {len(res.disclosures)}")
    for s in res.source_status:
        print(f"  {s.status:7} {s.source}: {s.message}")
    for p in paths:
        print(f"wrote {p}")
    return 0


def cmd_map(args) -> int:
    aliases = load_aliases()
    out = Path(args.out) if args.out else model.STACK_DIR / "stack.yaml"
    if ".example." in out.name:
        print("refusing to write into an *.example.yaml file; the example is committed", file=sys.stderr)
        return 2
    client = Client(cache_dir=DEFAULT_OUT / "cache")
    nvd = None if args.no_lookup else Nvd(client)
    mapper = mapping.Mapper(aliases, nvd, args.lookup_limit)
    assets = model.load_stack(out) if out.is_file() else []
    for path in args.inventory:
        try:
            inv = mapping.load_inventory(Path(path))
        except mapping.InventoryError as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            return 1
        asset = mapping.inventory_to_asset(inv, mapper, args.include_unmatched)
        assets = mapping.merge(assets, asset)
        print(f"{asset.name}: {len(asset.software)} software entries")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(mapping.dump_stack(assets).encode("utf-8"))
    s = mapper.stats
    print(f"packages {s.total}: alias table {s.alias_hits}, NVD {s.nvd_hits}, need review {s.review}, skipped {s.dropped}; NVD lookups {s.lookups}")
    print(f"wrote {out}")
    if out.resolve().is_relative_to(REPO_ROOT) and "stack" not in out.parts:
        print("warning: that path is inside the repo and not git-ignored; keep real stacks under intel/stack/", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="intel", description="Stack mapping, CVE triage and vendor intel")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--stack", help="stack file (default: intel/stack/stack.yaml if present, else the example)")
        p.add_argument("--vendors", help="vendors file (default: intel/stack/vendors.yaml if present, else the example)")

    p = sub.add_parser("check", help="validate the stack and vendors files")
    common(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("run", help="pull feeds, triage, write intel-out/")
    common(p)
    p.add_argument("--out", default=str(DEFAULT_OUT), help="output directory (default: intel-out/, git-ignored)")
    p.add_argument("--sources", default=",".join(pipeline.ALL_SOURCES), help="comma list of: " + ",".join(pipeline.ALL_SOURCES))
    p.add_argument("--past-months", type=int, default=24, help="keep monitoring a past vendor this long after its until date")
    p.add_argument("--no-volume", action="store_true", help="skip the slow 24-month NVD CVE counts in watched-vendor scorecards")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("map", help="merge collector inventory JSON into a stack file")
    p.add_argument("inventory", nargs="+", help="inventory JSON from collectors/")
    p.add_argument("--out", help="stack file to write/merge (default: intel/stack/stack.yaml)")
    p.add_argument("--no-lookup", action="store_true", help="alias table only; no NVD CPE lookups")
    p.add_argument("--lookup-limit", type=int, default=25, help="max NVD CPE dictionary calls per run")
    p.add_argument("--include-unmatched", action="store_true", help="Linux: also keep packages the alias table does not know")
    p.set_defaults(func=cmd_map)

    args = ap.parse_args(argv)
    return args.func(args)
