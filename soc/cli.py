"""python -m soc {case,run,eval,status,grade,export}"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from reviews import cases as case_files
from reviews.grades import check_against_case
from reviews.store import ReviewError

from . import evaluation, export as export_mod, queue as q, watch
from .facts import FactsError, FixtureClient, build_facts, utc_now
from .paths import SocPaths
from .roles import ROLES, adopted_versions, available_versions
from .service import Team


def _team(args, **kw) -> Team:
    paths = SocPaths(root=Path(args.out)) if getattr(args, "out", None) else SocPaths()
    if getattr(args, "watch_file", None):
        paths = SocPaths(root=paths.root, watch_file=Path(args.watch_file))
    client = FixtureClient(args.fixtures) if getattr(args, "fixtures", None) else None
    if getattr(args, "prompts_dir", None):
        kw["prompts_dir"] = Path(args.prompts_dir)
    from .config import load_config
    cfg = load_config(args.config) if getattr(args, "config", None) else None
    return Team(paths=paths, cfg=cfg, client=client, scripted=getattr(args, "scripted", False), **kw)


def _show(result: dict) -> None:
    f, d = result["facts"], result["decision"]
    print(f"{f['case_id']}: {d['outcome'] if d else 'FAILED'} ({result['meta']['status']}, {result['meta']['tokens']} tokens, {result['meta']['seconds']} s)")
    if d:
        print(f"  assets: " + ", ".join(f"{a}={v['verdict']}" for a, v in d["assets"].items()) if d["assets"] else "  no matching asset")
        for o in d["overrides"]:
            print(f"  override: {o}")
    if result["meta"]["errors"]:
        print("  errors: " + "; ".join(result["meta"]["errors"]))


def cmd_case(args) -> int:
    team = _team(args)
    if args.event_file:
        try:
            source = json.loads(Path(args.event_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"cannot read the event file: {exc}", file=sys.stderr)
            return 2
    else:
        source = args.cve
    try:
        result = team.run_source(source)
    except FactsError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _show(result)
    print(f"  files: {team.paths.cases_dir / result['facts']['case_id']}")
    return 0 if result["meta"]["status"] != "failed" else 1


def cmd_run(args) -> int:
    team = _team(args)
    added = present = 0
    for cve in args.cve or []:
        _, new = team.queue.enqueue("cve", {"cve": cve.upper()}, cve.upper(), q.PRIORITY_CVE if not args.priority else args.priority)
        added += new
        present += not new
    if args.from_watch:
        batch = watch.read_new(team.paths.watch_file, team.paths.cursor_path)
        if not batch.present:
            print(f"no watch events: {team.paths.watch_file} does not exist yet (the event watcher has not run)")
        else:
            a, p = watch.enqueue_events(team.queue, batch.events)
            added, present = added + a, present + p
            print(f"watch: {len(batch.events)} usable event(s), {batch.skipped} skipped")
    print(f"queued {added} new job(s), {present} already known; {team.queue.counts()}")
    if args.enqueue_only:
        return 0
    done = team.work(limit=args.limit)
    print(f"ran {len(done)} job(s)")
    return 1 if any("error" in d for d in done) else 0


def _parse_candidates(items: list[str] | None, directory: Path | None = None) -> dict[str, str]:
    out = {}
    for it in items or []:
        role, _, ver = it.partition("=")
        if role not in ROLES or not ver.startswith("v") or ver not in available_versions(role, directory):
            raise SystemExit(f"--candidate {it}: use ROLE=VERSION with a role of the team and an existing prompt file (soc/prompts/ROLE.VERSION.md)")
        out[role] = ver
    return out


def cmd_eval(args) -> int:
    team = _team(args)
    if args.freeze:
        done = evaluation.freeze(team.paths.cases_dir, team.store, team.paths.golden_dir, utc_now())
        print(f"froze {len(done)} graded case(s) into {team.paths.golden_dir}")
        return 0
    golden = evaluation.load_golden(team.paths.golden_dir)
    scratch = team.paths.eval_dir / "scratch"

    def make_runner(case_id, versions):
        return team.runner(out_root=scratch, versions=versions, exclude={case_id}, emit=False)

    baseline = team.versions()
    cand = _parse_candidates(args.candidate, team.prompts_dir)
    if cand:
        adopted_path = (team.prompts_dir / "adopted.yaml") if team.prompts_dir else None
        res = evaluation.compare_and_adopt(golden, make_runner, baseline, cand, args.adopt, adopted_path)
        report = res
        print("baseline:  ", res["baseline"]["scores"])
        print("candidate: ", res["candidate"]["scores"])
        print("regressions:", res["regressions"] or "none")
        for p in res["problems"]:
            print("problem:", p)
        print("ADOPTED" if res["adopted"] else ("adoptable (use --adopt)" if res["adoptable"] else "not adopted"))
        rc = 0 if res["adoptable"] else 1
    else:
        report = evaluation.run_eval(golden, make_runner, baseline)
        print(report["scores"])
        for e in report["errors"]:
            print("error:", e["case_id"], e["error"])
        rc = 0 if golden else 1
        if not golden:
            print("the golden set is empty: grade cases, then run `python -m soc eval --freeze`")
    team.paths.eval_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().replace(":", "").replace("-", "")
    (team.paths.eval_dir / f"eval-{stamp}.json").write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return rc


def cmd_status(args) -> int:
    team = _team(args)
    cfg = team.cfg
    print(f"company: {team.profile.name} ({len(team.profile.assets)} assets)")
    print(f"config:  {cfg.source.name}")
    adopted = team.versions()
    for role, r in ROLES.items():
        spec = cfg.spec_for(role)
        print(f"  {role:24} {spec.model or spec.script:16} ({spec.backend}, {spec.tool_mode})  prompt {adopted.get(role, 'v1')}")
    print(f"queue:   {team.queue.counts()}")
    rows = case_files.list_cases(team.paths.cases_dir)
    by: dict[str, int] = {}
    for r in rows:
        by[r["outcome"]] = by.get(r["outcome"], 0) + 1
    state = team.store.state()
    print(f"cases:   {len(rows)} {by}; graded {sum(1 for r in rows if (state.get(r['id']) or {}).get('grade'))}")
    print(f"golden:  {len(evaluation.load_golden(team.paths.golden_dir))} frozen case(s)")
    print(f"watch:   {'present' if team.paths.watch_file.is_file() else 'no events file yet'} ({team.paths.watch_file})")
    return 0


def cmd_grade(args) -> int:
    team = _team(args)
    case = case_files.load_case(team.paths.cases_dir, args.case_id)
    if case is None:
        print(f"no such case: {args.case_id}", file=sys.stderr)
        return 2
    try:
        grade = json.loads(Path(args.file).read_text(encoding="utf-8")) if args.file else {"decision": "agree"}
        from reviews.grades import validate_grade
        check_against_case(validate_grade(grade), case)
        team.store.record_grade(args.case_id, grade, author="cli")
    except (OSError, ValueError, ReviewError) as exc:
        print(f"grade refused: {exc}", file=sys.stderr)
        return 2
    print(f"graded {args.case_id}")
    return 0


def cmd_export(args) -> int:
    team = _team(args)
    rows = export_mod.export_examples(team.paths.cases_dir, team.store, include_rated=args.include_rated)
    path = Path(args.to) if args.to else team.paths.export_dir / "examples.jsonl"
    print(f"wrote {export_mod.write_jsonl(rows, path)} example(s) to {path}")
    return 0


def cmd_alerts(args) -> int:
    """Triage the sandbox defense alerts of a results file: one case per run and rule, defended and undefended runs alike."""
    from reviews.sources import DEFAULT_REVIEWS_DIR
    from sandbox.defense.scoreboard import owner_verdicts
    from sandbox.results import results_store

    from .alerts import run_alert_cases
    results = list(results_store(Path(args.results)).rows())
    if not results:
        print("no results to triage", file=sys.stderr)
        return 1
    from .config import load_config
    out = Path(args.out) if args.out else SocPaths().root
    cfg = load_config(args.config) if getattr(args, "config", None) else None
    arms = tuple(args.arm) if args.arm else ("undefended", "defender")
    done = run_alert_cases(results, out, cfg=cfg, scripted=args.scripted, owner=owner_verdicts(DEFAULT_REVIEWS_DIR / "reviews.jsonl"), limit=args.limit, arms=arms)
    ok = [d for d in done if d["triage"]]
    by_cls: dict[str, int] = {}
    for d in ok:
        by_cls[d["triage"]["classification"]] = by_cls.get(d["triage"]["classification"], 0) + 1
    print(f"alert cases: {len(done)} triaged ({len(done) - len(ok)} failed); " + ", ".join(f"{k} {v}" for k, v in sorted(by_cls.items())) + f"; wrote {out / 'alerts'}")
    return 0 if len(ok) == len(done) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="soc", description="The virtual security team (fictional company, local models, drafts only)")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="a config file (default soc/config.yaml, else the example)")
    common.add_argument("--out", help="output folder (default soc-out/)")
    common.add_argument("--fixtures", help="read NVD, KEV and EPSS from this folder instead of the network (offline)")
    common.add_argument("--prompts-dir", help="read role prompts and adopted.yaml from this folder instead of soc/prompts/")
    common.add_argument("--scripted", action="store_true", help="use the scripted model instead of Ollama (offline)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("case", parents=[common], help="run one case now")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("cve", nargs="?", help="a CVE id")
    g.add_argument("--event-file", help="a JSON file holding one watch event")
    p.set_defaults(func=cmd_case)
    p = sub.add_parser("run", parents=[common], help="queue findings and work the queue, highest priority first")
    p.add_argument("--cve", action="append", help="queue this CVE (repeatable)")
    p.add_argument("--from-watch", action="store_true", help="queue new events from watch-out/events.jsonl if it exists")
    p.add_argument("--watch-file", help="read events from this file instead")
    p.add_argument("--priority", type=int, help="priority for --cve jobs (0..100, default 50)")
    p.add_argument("--limit", type=int, default=0, help="run at most this many jobs (0: until the queue is empty)")
    p.add_argument("--enqueue-only", action="store_true")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("eval", parents=[common], help="score the team on the golden set of reviewed cases")
    p.add_argument("--freeze", action="store_true", help="turn every graded case into a golden case")
    p.add_argument("--candidate", action="append", help="ROLE=VERSION: compare this prompt version with the adopted one")
    p.add_argument("--adopt", action="store_true", help="adopt the candidate when nothing regresses")
    p.set_defaults(func=cmd_eval)
    p = sub.add_parser("alerts", parents=[common], help="triage the sandbox defense alerts (defended and undefended runs) as cases")
    p.add_argument("--results", default="sandbox-out/results.jsonl", help="the sandbox results file")
    p.add_argument("--arm", action="append", choices=["undefended", "defender"], help="only this arm (repeatable; default both)")
    p.add_argument("--limit", type=int, default=0, help="triage at most this many alert cases (0: all)")
    p.set_defaults(func=cmd_alerts)
    p = sub.add_parser("status", parents=[common], help="models per role, queue, cases, golden set")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("grade", parents=[common], help="grade a case from a JSON file (or --agree)")
    p.add_argument("case_id")
    p.add_argument("--file", help="a grade JSON (see reviews/grades.py); omit to just agree")
    p.set_defaults(func=cmd_grade)
    p = sub.add_parser("export", parents=[common], help="reviewed examples as chat-format JSONL")
    p.add_argument("--to", help="output file (default soc-out/export/examples.jsonl)")
    p.add_argument("--include-rated", action="store_true", help="also export wrong and incomplete outputs (marked in the metadata)")
    p.set_defaults(func=cmd_export)
    args = ap.parse_args(argv)
    return args.func(args)
