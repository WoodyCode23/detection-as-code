"""Command line: python -m dac {lint,test,lock,attack-status,catalog,export,navigator,import-otrf}."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import attack_status, catalog, lock as rule_lock, export, hygiene, lint, navigator, otrf, runner
from .engine import KustoEngine, KustoError
from .rules import REPO_ROOT, load_rules

CATALOG_PATH = REPO_ROOT / "docs" / "catalog.md"


def _select(rules, pattern: str | None):
    if not pattern:
        return rules
    p = pattern.lower()
    return [r for r in rules if p in r.rel_path.lower() or p in r.name.lower()]


def cmd_lint(args) -> int:
    all_rules = load_rules()
    rules = _select(all_rules, args.rule)
    errors = lint.lint_rules(rules) + hygiene.check_repo()
    if not errors:  # the lock check hashes rule fields, so it needs well-formed rules
        errors += rule_lock.check_lock(rules, rule_lock.load_lock(), complete=len(rules) == len(all_rules))
    warnings = lint.lint_warnings(rules)
    for w in warnings:
        print(f"WARN  {w}")
    for e in errors:
        print(f"ERROR {e}")
    print(f"lint: {len(rules)} rules, {sum(len(r.tests) for r in rules)} tests, {len(errors)} errors, {len(warnings)} warnings")
    return 1 if errors else 0


def cmd_test(args) -> int:
    token = os.environ.get("KUSTO_ACCESS_TOKEN") if args.engine == "adx" else None
    if args.engine == "adx" and not token:
        print("set KUSTO_ACCESS_TOKEN for --engine adx", file=sys.stderr)
        return 2
    engine = KustoEngine(args.url, args.database, token)
    try:
        engine.wait_ready(timeout=args.wait)
    except KustoError as exc:
        print(f"engine unavailable: {exc}", file=sys.stderr)
        return 2

    rules = _select(load_rules(), args.rule)
    results = runner.run_all(engine, rules)
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        print(f"{status}  {r.rule.rel_path}  [{r.test.kind}] {r.test.name}: {r.message}")
    failed = sum(not r.passed for r in results)
    print(f"\n{len(results) - failed}/{len(results)} passed")

    if args.junit:
        Path(args.junit).parent.mkdir(parents=True, exist_ok=True)
        Path(args.junit).write_text(runner.junit_xml(results), encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(runner.summary_markdown(results))
    return 1 if failed or not results else 0


def cmd_lock(args) -> int:
    rules = load_rules()
    rule_lock.LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    rule_lock.LOCK_PATH.write_bytes(rule_lock.render_lock(rule_lock.build_lock(rules)).encode("utf-8"))
    print(f"wrote {rule_lock.LOCK_PATH.relative_to(REPO_ROOT)} ({len(rules)} rules)")
    return 0


def cmd_attack_status(args) -> int:
    print(attack_status.render_status(_select(load_rules(), args.rule)), end="")
    return 0


def cmd_catalog(args) -> int:
    text = catalog.render(load_rules())
    if args.check:
        current = CATALOG_PATH.read_text(encoding="utf-8") if CATALOG_PATH.exists() else ""
        if current.replace("\r\n", "\n") != text:
            print("docs/catalog.md is stale: run `python -m dac catalog` and commit the result")
            return 1
        print("docs/catalog.md is current")
        return 0
    CATALOG_PATH.write_bytes(text.encode("utf-8"))
    print(f"wrote {CATALOG_PATH.relative_to(REPO_ROOT)}")
    return 0


def cmd_import_otrf(args) -> int:
    sample = otrf.import_dataset(args.source, args.event_id, args.contains, args.description)
    n = len(sample["tables"]["SecurityEvent"])
    if not n:
        print("no matching events; nothing written", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes((json.dumps(sample, indent=2) + "\n").encode("utf-8"))
    print(f"wrote {n} SecurityEvent rows to {out}")
    return 0


def cmd_export(args) -> int:
    rules = _select(load_rules(), args.rule)
    if not rules:
        print("no rules selected", file=sys.stderr)
        return 1
    paths = export.export_rules(rules, Path(args.out), args.api_version)
    for p in paths:
        print(f"wrote {p}")
    print(f"export: {len(rules)} rules, SecurityInsights apiVersion {args.api_version}")
    return 0


def cmd_navigator(args) -> int:
    out = Path(args.out)
    if args.validate:
        errors = navigator.validate_dir(Path(args.validate))
        for e in errors:
            print(f"ERROR {e}")
        print(f"navigator: {len(errors)} errors in {args.validate}")
        return 1 if errors else 0
    rules = _select(load_rules(), args.rule)
    if not rules:
        print("no rules selected", file=sys.stderr)
        return 1
    paths = navigator.write_layers(rules, out, keep_ids=args.keep_ids)
    for p in paths:
        print(f"wrote {p}")
    if not args.keep_ids:
        for old, new in navigator.translations(rules).items():
            print(f"note: {old} is revoked in the current ATT&CK release, layers use {', '.join(new)}")
    errors = navigator.validate_dir(out)
    for e in errors:
        print(f"ERROR {e}")
    print(f"navigator: {len(rules)} rules, {len(paths)} layers, {len(errors)} errors")
    return 1 if errors else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dac", description="Detection-as-code tooling")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("lint", help="schema, sample and hygiene checks (offline)")
    p.add_argument("--rule", help="only rules whose path or name contains this")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("test", help="run rules against their samples on a Kusto engine")
    p.add_argument("--engine", choices=["emulator", "adx"], default="emulator")
    p.add_argument("--url", default="http://localhost:8080")
    p.add_argument("--database", default="NetDefaultDB")
    p.add_argument("--wait", type=int, default=300, help="seconds to wait for the engine to come up")
    p.add_argument("--rule", help="only rules whose path or name contains this")
    p.add_argument("--junit", help="write JUnit XML here")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("lock", help="regenerate rules/lock.json (rule version and content hash)")
    p.set_defaults(func=cmd_lock)

    p = sub.add_parser("attack-status", help="list revoked or deprecated ATT&CK ids per rule, with successors")
    p.add_argument("--rule", help="only rules whose path or name contains this")
    p.set_defaults(func=cmd_attack_status)

    p = sub.add_parser("catalog", help="regenerate docs/catalog.md")
    p.add_argument("--check", action="store_true", help="fail if the file is stale instead of writing it")
    p.set_defaults(func=cmd_catalog)

    p = sub.add_parser("export", help="write Sentinel ARM templates to build/sentinel/")
    p.add_argument("--out", default=str(export.DEFAULT_OUT))
    p.add_argument("--rule", help="only rules whose path or name contains this")
    p.add_argument("--api-version", default=export.API_VERSION, help="SecurityInsights apiVersion (default %(default)s)")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("navigator", help="write ATT&CK Navigator layers to build/navigator/")
    p.add_argument("--out", default=str(navigator.DEFAULT_OUT))
    p.add_argument("--rule", help="only rules whose path or name contains this")
    p.add_argument("--keep-ids", action="store_true", help="emit technique ids exactly as written in the rules (layers say ATT&CK 18)")
    p.add_argument("--validate", metavar="DIR", help="only check the shape of the layer files in DIR against layer format 4.5")
    p.set_defaults(func=cmd_navigator)

    p = sub.add_parser("import-otrf", help="turn an OTRF Security-Datasets zip into a sample")
    p.add_argument("source", help="https URL or local path of the dataset .zip")
    p.add_argument("--out", required=True)
    p.add_argument("--event-id", type=int, action="append", default=None, help="repeatable; default 4688")
    p.add_argument("--contains", help="keep only events whose JSON contains this text")
    p.add_argument("--description", default="Imported from OTRF Security-Datasets")
    p.set_defaults(func=cmd_import_otrf)

    args = ap.parse_args(argv)
    if getattr(args, "event_id", "unset") is None:
        args.event_id = [4688]
    return args.func(args)
