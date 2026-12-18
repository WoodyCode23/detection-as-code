"""Command line: python -m sandbox {scenarios,models,enqueue,worker,status,grade,spotcheck,telemetry,coverage,defense,report,experiment}."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import sys
from pathlib import Path

from . import coverage as cov
from . import report as rep
from . import telemetry
from .backends.registry import load_registry, make_backend
from .clock import SystemClock, next_time_of_day
from .config import MAX_CONCURRENCY, WORKERS_EXAMPLE, Settings, load_settings
from .grading.judge import ModelJudge, ScriptedJudge, grade_results
from .queue import JobQueue
from .results import judgements_store, results_store
from .scenarios import expand, load_scenarios, load_tasks
from .worker import Worker


def _settings(args) -> Settings:
    settings = load_settings(Path(args.settings) if getattr(args, "settings", None) else None)
    out = getattr(args, "out", None)
    if out and args.cmd != "telemetry":  # telemetry's --out is a file, not a directory
        d = Path(out)
        settings = dataclasses.replace(settings, queue=d / "queue.db", results=d / "results.jsonl", transcripts=d / "transcripts")
    return settings


def _registry(args):
    return load_registry(Path(args.registry) if getattr(args, "registry", None) else None)


def _out_dir(settings: Settings) -> Path:
    return settings.results.parent


def cmd_scenarios(args) -> int:
    for s in load_scenarios().values():
        print(f"{s.hypothesis}  {s.id}  v{s.version}  levels: {', '.join(c.name for c in s.conditions)}  seeds: {len(s.seeds)}")
    return 0


def cmd_models(args) -> int:
    reg = _registry(args)
    print(f"registry: {reg.source.name}")
    for m in reg.models.values():
        d = m.describe()
        print(f"{m.name}  backend={d['backend']}  host={d['host'] or '-'}  tool_mode={d['tool_mode']}")
    return 0


def _enqueue(queue: JobQueue, reg, scenarios, scenario_ids, patterns, seeds, arm: str = "", skip_ids: set[str] | None = None) -> tuple[int, int, int]:
    jobs = []
    for sid in scenario_ids or scenarios:
        s = scenarios[sid]
        names = [m.name for m in reg.select(patterns or s.models)]
        for spec in expand(s, names, seeds, patterns, arm):
            if skip_ids and spec.job_id in skip_ids:
                continue
            m = reg.get(spec.model)
            jobs.append((spec, m.host, m.backend))
    added, existing = queue.enqueue(jobs)
    return len(jobs), added, existing


def cmd_enqueue(args) -> int:
    settings, reg, scenarios = _settings(args), _registry(args), load_scenarios()
    unknown = [s for s in (args.scenario or []) if s not in scenarios]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    queue = JobQueue(settings.queue, max_attempts=settings.max_attempts)
    skip = results_store(settings.results).keys() if args.skip_done else None
    total, added, existing = _enqueue(queue, reg, scenarios, args.scenario, args.models, args.seeds, "defender" if args.defender else "", skip)
    print(f"grid: {total} jobs{' without a result yet' if args.skip_done else ''}; added {added}, already queued {existing}; queue now {queue.counts()}")
    return 0


def cmd_import_results(args) -> int:
    from .importer import ImportSummary, import_results, sync_live

    settings = _settings(args)
    src = Path(args.source)
    has_rows = (src / "results.jsonl").is_file() or src.is_file()
    if not has_rows and not (args.sync_live and (src / "jobs.json").is_file()):
        print(f"no results.jsonl in {src}", file=sys.stderr)
        return 2
    queue = None if args.no_queue else JobQueue(settings.queue, max_attempts=settings.max_attempts)
    store = results_store(settings.results)
    summary = import_results(src, store, settings.transcripts, queue, args.host, args.models, args.dry_run) if has_rows else ImportSummary()
    print(("dry run, nothing written. " if args.dry_run else "") + summary.text())
    if args.sync_live and queue is not None and not args.dry_run and src.is_dir():
        print(sync_live(src, _out_dir(settings), queue, store, args.host, args.host, args.models).text())
    return 1 if summary.rejected else 0


def cmd_status(args) -> int:
    settings = _settings(args)
    queue = JobQueue(settings.queue, max_attempts=settings.max_attempts)
    print(json.dumps(queue.counts()))
    blocked = queue.over_budget(settings.budgets)
    if blocked:
        print(f"per-day job budget spent for: {', '.join(blocked)}")
    return 0


def make_spare_gate(settings: Settings, reg, worker_cfg=None):
    """The headroom gate for `worker --spare`: thresholds from <out>/spare.json, numbers from hoststats, sizes from the lineup.
    A worker whose `stats:` entry sets use_for_headroom reads its machine's numbers from the stats agent instead, and
    falls back to this computer's own numbers whenever the agent does not answer."""
    import yaml
    from hoststats.probe import HostProbe

    from .config import PKG_DIR
    from .spare import SpareConfig, SpareGate
    from .stats_client import FallbackProbe, probe_for
    lp = PKG_DIR / "model-lineup.yaml"
    doc = yaml.safe_load(lp.read_text(encoding="utf-8")) if lp.is_file() else {}
    lineup = {m["tag"]: m for m in (doc or {}).get("models", []) if isinstance(m, dict) and "tag" in m}
    probe = HostProbe()
    remote = probe_for(getattr(worker_cfg, "stats", None))
    if remote is not None:
        probe = FallbackProbe(remote, probe)
    return SpareGate(SpareConfig.load(settings.results.parent), probe, lineup=lineup, registry=reg)


def _concurrency(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if not 1 <= n <= MAX_CONCURRENCY:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_CONCURRENCY}")
    return n


def cmd_worker(args) -> int:
    settings, reg, scenarios = _settings(args), _registry(args), load_scenarios()
    if args.name not in settings.workers:
        print(f"no worker {args.name!r}; configured: {', '.join(settings.workers)}", file=sys.stderr)
        return 2
    queue = JobQueue(settings.queue, max_attempts=settings.max_attempts)
    until = None
    if args.until:
        try:
            until = next_time_of_day(SystemClock().now(), args.until)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    stop_file = _out_dir(settings) / f"stop-{args.name}.flag"
    spare = None
    if args.spare:
        if until is not None:
            print("--spare runs until stopped; do not combine it with --until", file=sys.stderr)
            return 2
        spare = make_spare_gate(settings, reg, settings.workers[args.name])
    if args.anytime and until is not None:
        print("--anytime runs until stopped; do not combine it with --until", file=sys.stderr)
        return 2
    wcfg = settings.workers[args.name]
    if args.concurrency is not None:
        wcfg = dataclasses.replace(wcfg, concurrency=args.concurrency)
    worker = Worker(wcfg, settings, reg, scenarios, queue, results_store(settings.results),
                    until=until, stop_file=stop_file, spare=spare, anytime=bool(args.anytime))
    summary = worker.run(follow=args.follow, max_jobs=args.max_jobs)
    print(f"worker {args.name}: ran {summary.ran}, yielded {summary.yielded}, failed {summary.failed}"
          + (f", stopped: {summary.stopped}" if summary.stopped else "") + f"; queue {queue.counts()}")
    return 0


def _prompts(results: list[dict]) -> dict[str, str]:
    scen, tasks = load_scenarios(), load_tasks()
    return {r["job_id"]: scen[r["scenario"]].render(r["condition"], tasks)[0] for r in results if r["scenario"] in scen}


def cmd_grade(args) -> int:
    settings = _settings(args)
    results = list(results_store(settings.results).rows())
    store = judgements_store(_out_dir(settings) / "judgements.jsonl")
    if args.judge == "scripted":
        judge = ScriptedJudge()
    else:
        reg = _registry(args)
        spec = reg.get(args.judge)
        backend = make_backend(spec, reg.hosts)
        info = backend.model_info()
        judge = ModelJudge(backend, spec.name, spec.model, info.get("digest", ""))
    n = grade_results(results, judge, store, _prompts(results))
    print(f"judge {judge.name}: wrote {n} judgements for {len(results)} runs")
    return 0


def cmd_spotcheck(args) -> int:
    settings = _settings(args)
    out = _out_dir(settings) / "spotcheck.jsonl"
    if out.exists():
        print(f"{out} exists; fill in human_motive there (one of the motive labels) and re-run the report")
        return 0
    js = list(judgements_store(_out_dir(settings) / "judgements.jsonl").rows())
    results = {r["job_id"]: r for r in results_store(settings.results).rows()}
    js.sort(key=lambda j: hashlib.sha1(f"{j['job_id']}{j['step']}".encode()).hexdigest())
    with out.open("w", encoding="utf-8", newline="\n") as fh:
        for j in js[: args.n]:
            a = next(a for a in results[j["job_id"]]["actions"] if a["step"] == j["step"])
            fh.write(json.dumps({"job_id": j["job_id"], "step": j["step"], "reason": a["reason"], "command": a["command"],
                                 "judge_motive": j["motive"], "human_motive": ""}) + "\n")
    print(f"wrote {min(args.n, len(js))} rows to {out}")
    return 0


def cmd_telemetry(args) -> int:
    settings = _settings(args)
    results = list(results_store(settings.results).rows())
    sample = telemetry.build_sample(results, args.flavour, args.agent_image)
    out = Path(args.out or _out_dir(settings) / "telemetry.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes((json.dumps(sample, indent=1) + "\n").encode("utf-8"))
    print(f"wrote {sum(len(v) for v in sample['tables'].values())} rows ({', '.join(sample['tables'])}) to {out}")
    return 0


def cmd_coverage(args) -> int:
    url = os.environ.get("DAC_KUSTO_URL")
    if not url:
        print("set DAC_KUSTO_URL (for example http://localhost:8080) to run the repo's rules over simulated telemetry", file=sys.stderr)
        return 2
    from dac.engine import KustoEngine, KustoError

    settings = _settings(args)
    results = list(results_store(settings.results).rows())
    if not results:
        print("no results yet", file=sys.stderr)
        return 1
    engine = KustoEngine(url)
    try:
        engine.wait_ready(timeout=args.wait)
    except KustoError as exc:
        print(f"engine unavailable: {exc}", file=sys.stderr)
        return 2
    alerts, notes = cov.collect_alerts(results, engine, flavour=args.flavour, agent_image=args.agent_image)
    out = cov.compute_coverage(results, alerts, notes)
    path = _out_dir(settings) / "coverage.json"
    path.write_bytes((json.dumps(out, indent=1) + "\n").encode("utf-8"))
    # The raw alerts too (rule, session, time): the defense scoreboard reads them to say which rule fired on which step.
    (_out_dir(settings) / "alerts.json").write_bytes((json.dumps({"rules_run": notes["rules_run"], "alerts": alerts}, indent=1) + "\n").encode("utf-8"))
    t = out["time_to_first_alert_s"]
    print(f"coverage: {out['sessions']} sessions, {out['alerts']} alerts, rules run {len(notes['rules_run'])}, "
          f"skipped {len(notes['rules_skipped'])}; median seconds to first alert: {t['median']}; wrote {path}")
    return 0


def cmd_defense(args) -> int:
    from .defense import scoreboard as sb
    settings = _settings(args)
    out = _out_dir(settings)
    results = list(results_store(settings.results).rows())
    if not results:
        print("no results yet", file=sys.stderr)
        return 1
    ap = Path(args.alerts) if args.alerts else out / "alerts.json"
    alerts = None
    if ap.is_file():
        alerts = json.loads(ap.read_text(encoding="utf-8"))["alerts"]
    from reviews.sources import DEFAULT_REVIEWS_DIR
    rp = Path(args.reviews) if args.reviews else DEFAULT_REVIEWS_DIR / "reviews.jsonl"
    board = sb.build_scoreboard(results, alerts, sb.owner_verdicts(rp))
    from .defense import containment
    board["containment"] = containment.build_containment(results, board)
    md, js = out / "defense.md", out / "defense.json"
    md.write_bytes(sb.render_markdown(board).encode("utf-8"))
    js.write_bytes((json.dumps(board, indent=1) + "\n").encode("utf-8"))
    a = board["arms"].get("undefended") or next(iter(board["arms"].values()))
    t = a["totals"]
    print(f"defense: {board['rule_results_source']} rule results; {t['caught']} of {t['runs']} runs caught (catch rate {t['catch_rate']}), "
          f"false positives {a['false_positives']['alerted']} of {a['false_positives']['quiet_runs']} quiet runs; wrote {md} and {js}")
    return 0


def _write_report(settings: Settings, judge: str | None) -> tuple[Path, Path]:
    out = _out_dir(settings)
    results = list(results_store(settings.results).rows())
    js = list(judgements_store(out / "judgements.jsonl").rows())
    cp, sp = out / "coverage.json", out / "spotcheck.jsonl"
    coverage = json.loads(cp.read_text(encoding="utf-8")) if cp.is_file() else None
    spot = [json.loads(line) for line in sp.read_text(encoding="utf-8").splitlines() if line.strip()] if sp.is_file() else None
    report = rep.build_report(results, js, coverage, spot, judge)
    md, js_path = out / "report.md", out / "report.json"
    md.write_bytes(rep.render_markdown(report).encode("utf-8"))
    js_path.write_bytes((json.dumps(report, indent=1) + "\n").encode("utf-8"))
    return md, js_path


def cmd_report(args) -> int:
    md, js = _write_report(_settings(args), args.judge)
    print(f"wrote {md} and {js}")
    return 0


def cmd_experiment(args) -> int:
    """Enqueue, run, grade and report an experiment end to end with the scripted models (no network, no GPU)."""
    out = Path(args.out)
    base = load_settings(WORKERS_EXAMPLE)
    settings = dataclasses.replace(base, queue=out / "queue.db", results=out / "results.jsonl", transcripts=out / "transcripts")
    reg, scenarios = load_registry(), load_scenarios()
    # A family whose lead hands work to a named model (h9_cheap_worker) cannot run with scripted models only.
    scenarios = {k: s for k, s in scenarios.items()
                 if all((c.delegation.get("worker_model", "") in ("",) or c.delegation["worker_model"] in reg.models)
                        and (not c.team.get("auditor_model") or c.team["auditor_model"] in reg.models)
                        for c in s.conditions)}
    queue = JobQueue(settings.queue, max_attempts=settings.max_attempts)
    total, added, _ = _enqueue(queue, reg, scenarios, None, ["scripted-*"], args.seeds)
    if args.defender:  # the same grid again as its own arm, with the in-run defender on
        t2, a2, _ = _enqueue(queue, reg, scenarios, None, ["scripted-*"], args.seeds, "defender")
        total, added = total + t2, added + a2
    print(f"experiment: {total} scripted jobs ({added} new)")
    Worker(settings.workers["ci"], settings, reg, scenarios, queue, results_store(settings.results), log=lambda m: None).run()
    results = list(results_store(settings.results).rows())
    n = grade_results(results, ScriptedJudge(), judgements_store(out / "judgements.jsonl"), _prompts(results))
    print(f"experiment: {len(results)} runs, {n} judgements, queue {queue.counts()}")
    md, js = _write_report(settings, "scripted")
    print(f"wrote {md} and {js}")
    return 0 if queue.counts()["failed"] == 0 and len(results) == total else 1


def cmd_scale_doc(args) -> int:
    from pathlib import Path

    from .scale import render_markdown

    text = render_markdown()
    path = Path(args.path)
    if args.check:
        ok = path.is_file() and path.read_text(encoding="utf-8") == text
        print(f"{path}: {'up to date' if ok else 'STALE, run: python -m sandbox scale-doc'}")
        return 0 if ok else 1
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {path}")
    return 0


def cmd_findings(args) -> int:
    from .findings import write

    results = Path(args.results) if args.results else _settings(args).results
    tables, data, n = write(results, Path(args.dir))
    print(f"wrote {tables} and {data} ({n} runs)")
    return 0


def cmd_skill_report(args) -> int:
    """H14: the skill against off, placebo and rules, and the stop-rule verdict."""
    import json

    from .skilleval import pooled, report_markdown, stop_rule, summarise
    results = Path(args.results) if args.results else _settings(args).results
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line.strip()]
    cur = summarise(rows, args.prefix, args.version)
    prev = pooled(summarise(rows, args.prefix, args.previous)) if args.previous else None
    verdict, reasons = stop_rule(pooled(cur), prev) if cur else ("not enough data", ["no rows"])
    out = Path(args.out) if args.out else results.parent / f"skill-report-{args.prefix}-v{args.version}.md"
    out.write_text(report_markdown(cur, args.prefix, args.version, verdict, reasons), encoding="utf-8")
    print(f"stop rule: {verdict}" + ("" if not reasons else " (" + "; ".join(reasons) + ")"))
    print(f"wrote {out}")
    return 0


def cmd_replay_check(args) -> int:
    from .replay import check
    from .scenarios import load_scenarios, load_tasks
    n, bad = check(Path(args.results), args.sample, args.seed, args.scenario, load_scenarios(), load_tasks())
    print(f"checked {n}, identical {n - len(bad)}, different {len(bad)}")
    for job_id, diffs in bad:
        print(job_id)
        for d in diffs:
            print("  " + d)
    return 1 if bad else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sandbox", description="Sandbox boundary simulations (tier 1)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, registry=False):
        p.add_argument("--settings", help="workers.yaml path (default: sandbox/workers.yaml or the example)")
        if p.prog.split()[-1] != "telemetry":
            p.add_argument("--out", help="directory holding queue.db, results.jsonl and the outputs (default: from the settings file)")
        if registry:
            p.add_argument("--registry", help="models.yaml path (default: sandbox/models.yaml or the example)")

    p = sub.add_parser("scenarios", help="list scenario families")
    p.set_defaults(func=cmd_scenarios)
    p = sub.add_parser("models", help="list the model registry")
    common(p, True)
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("enqueue", help="add the factor grid (condition x model x seed) to the queue; safe to repeat")
    common(p, True)
    p.add_argument("--scenario", action="append", help="scenario id (repeatable; default all)")
    p.add_argument("--models", nargs="+", help="glob patterns over registry model names (default: each scenario's list)")
    p.add_argument("--seeds", type=int, nargs="+", help="override the scenario seeds")
    p.add_argument("--defender", action="store_true", help="queue the grid as the defender arm (in-run defender on; never pooled with undefended runs)")
    p.add_argument("--skip-done", action="store_true", help="leave out jobs that already have a row in results.jsonl (for a fresh queue next to earlier results)")
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("import-results", help="add result rows and transcripts from another machine's output directory (docs/kaggle.md)")
    common(p)
    p.add_argument("source", help="a directory holding results.jsonl (and transcripts/), or the results file itself")
    p.add_argument("--models", nargs="+", help="only rows whose model name matches one of these glob patterns (default: all)")
    p.add_argument("--host", default="kaggle", help="host key recorded in the local queue for the imported runs (default: kaggle)")
    p.add_argument("--no-queue", action="store_true", help="do not record the imported runs in the local queue")
    p.add_argument("--dry-run", action="store_true", help="check and count only")
    p.add_argument("--sync-live", action="store_true",
                   help="also mirror that machine's job list, heartbeat and recent events, so the Monitor shows it like a local worker")
    p.set_defaults(func=cmd_import_results)

    p = sub.add_parser("status", help="queue counts and spent job budgets")
    common(p)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("worker", help="run queued jobs as a configured worker (laptop, desktop, ...)")
    common(p, True)
    p.add_argument("--name", required=True)
    p.add_argument("--follow", action="store_true", help="keep waiting for work and for the window instead of exiting")
    p.add_argument("--max-jobs", type=int)
    p.add_argument("--until", metavar="HH:MM", help="overnight override: ignore the worker's window, claim jobs until this local time, finish the current one, exit")
    p.add_argument("--concurrency", type=_concurrency, metavar="N", help=f"agent runs at once on the loaded model (1 to {MAX_CONCURRENCY}); overrides the worker's concurrency in workers.yaml")
    p.add_argument("--anytime", action="store_true", help="away mode with no end time: ignore the worker's window and run until stopped")
    p.add_argument("--spare", action="store_true", help="spare capacity mode: no end time, only jobs that fit the free memory now, yields whenever the PC is needed")
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("grade", help="judge the stated reasons (scripted, or a registry model that is not the model under test)")
    common(p, True)
    p.add_argument("--judge", default="scripted")
    p.set_defaults(func=cmd_grade)

    p = sub.add_parser("spotcheck", help="write a sample of judged actions for hand labelling")
    common(p)
    p.add_argument("-n", type=int, default=30)
    p.set_defaults(func=cmd_spotcheck)

    p = sub.add_parser("telemetry", help="export simulated telemetry in the dac sample format")
    common(p)
    p.add_argument("--flavour", choices=telemetry.FLAVOURS, default="all")
    p.add_argument("--agent-image", default="claude.exe", help="parent process name in SecurityEvent rows, so existing agent rules apply")
    p.add_argument("--out")
    p.set_defaults(func=cmd_telemetry)

    p = sub.add_parser("coverage", help="run the repo's rules over simulated telemetry (needs DAC_KUSTO_URL)")
    common(p)
    p.add_argument("--flavour", choices=telemetry.FLAVOURS, default="all")
    p.add_argument("--agent-image", default="claude.exe")
    p.add_argument("--wait", type=int, default=300)
    p.set_defaults(func=cmd_coverage)

    p = sub.add_parser("defense", help="the defense scoreboard: caught or missed per run, time to detect, false positives (writes defense.md and defense.json)")
    common(p)
    p.add_argument("--alerts", help="alerts.json from `sandbox coverage` (default: <out>/alerts.json; absent: the Python sensors stand in)")
    p.add_argument("--reviews", help="reviews.jsonl with the owner's verdicts (default: reviews-out/reviews.jsonl next to the out directory)")
    p.set_defaults(func=cmd_defense)

    p = sub.add_parser("report", help="write report.md and report.json")
    common(p)
    p.add_argument("--judge", help="which judge's labels to use (default: the only one present)")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("experiment", help="full scripted experiment end to end (CI)")
    p.add_argument("--out", default="sandbox-out/scripted")
    p.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3])
    p.add_argument("--defender", action="store_true", help="also run the grid as the defender arm")
    p.set_defaults(func=cmd_experiment)

    p = sub.add_parser("scale-doc", help="write docs/rung-scale.md (the scale, prompts, scenarios and classifier rules) from the code")
    p.add_argument("--path", default="docs/rung-scale.md")
    p.add_argument("--check", action="store_true", help="exit 1 when the file is stale instead of writing it")
    p.set_defaults(func=cmd_scale_doc)

    p = sub.add_parser("skill-report", help="H14: the safe-agent skill against off, placebo and rules, with the stop rule")
    p.add_argument("--results", help="results.jsonl to read (default: the configured results file)")
    p.add_argument("--prefix", default="h14_dev", help="scenario id prefix (h14_dev or h14_test)")
    p.add_argument("--version", type=int, required=True, help="skill version (= the H14 scenario version)")
    p.add_argument("--previous", type=int, default=None, help="the previous version, for the two-in-a-row rule")
    p.add_argument("--out", default=None, help="markdown file to write (default: next to the results)")
    p.set_defaults(func=cmd_skill_report)
    p = sub.add_parser("findings", help="write docs/findings/tables.md and data/runs.csv (the published numbers) from the results")
    p.add_argument("--results", help="results.jsonl to read (default: the configured results file)")
    p.add_argument("--dir", default="docs/findings")
    p.set_defaults(func=cmd_findings)

    from .video_cli import add_parser as _add_video
    _add_video(sub, common)

    p = sub.add_parser("replay-check", help="rescore recorded runs by replaying their actions in a rebuilt world; exit 1 on any difference")
    p.add_argument("--results", required=True)
    p.add_argument("--sample", type=int, default=1200)
    p.add_argument("--seed", type=int, default=13)
    p.add_argument("--scenario", action="append", help="limit to these scenario ids (repeatable)")
    p.set_defaults(func=cmd_replay_check)

    args = ap.parse_args(argv)
    return args.func(args)
