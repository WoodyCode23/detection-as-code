"""The JSON API. Every handler calls fixed in-process functions with validated parameters.

No handler runs a command, evaluates text or opens a path it was handed: files are looked up by an id that is
checked against a listing, then resolved inside an allowed directory (security.confine).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import threading
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from dac import export as dac_export
from dac import hygiene, lint
from dac.catalog import ATTACK_URL
from dac.engine import KustoEngine
from dac.rules import load_rules, load_sample
from intel import lifecycle, model as intel_model, pipeline, report as intel_report
from intel.http import Client
from intel.normalize import load_aliases
from reviews import cases as case_files
from reviews import detect, publish, retry, writer
from reviews.trail import build_trail
from reviews.grades import OUTCOMES as GRADE_OUTCOMES, RATINGS, VEX_STATUSES, check_against_case, validate_grade
from reviews.export import write_open_items
from reviews.items import build_items, with_reviews
from reviews.store import OPEN_STATUSES, STATUSES, ReviewError
from reviews.writeup import build_writeup
from sandbox.backends.registry import load_registry
from sandbox.config import WORKERS_EXAMPLE, WORKERS_PATH, load_settings
from sandbox.polite import PoliteConfig, PoliteGuest
from intel.feeds import is_cve
from sandbox.queue import JobQueue
from soc.queue import PRIORITY_CVE, SocQueue
from sandbox.report import build_report, classifier_version
from sandbox.scale import scale_data
from sandbox.world.rungs import explain_action
from sandbox.scenarios import expand, load_scenarios
from soar import audit as soar_audit
from soar import simulate as sim
from soar.clock import FakeClock
from soar.model import Incident
from soar.playbooks import load_playbooks

from . import models_view, monitor, overnight
from .context import Context
from .security import PathRefused, confine

ID = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")
APPROVAL_NOTE = ("This console is read-only for real decisions. It never issues or accepts decision tokens or approvals; "
                 "approvals keep going through the authenticated path.")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass
class Req:
    query: dict
    body: dict
    author: str
    match: tuple = ()


def need(cond: bool, msg: str, status: int = 400) -> None:
    if not cond:
        raise ApiError(status, msg)


def body_str(body: dict, key: str, maxlen: int = 200, required: bool = True) -> str | None:
    v = body.get(key)
    if v is None and not required:
        return None
    need(isinstance(v, str) and 0 < len(v) <= maxlen, f"{key} is required")
    return v


# ============================================================================== background jobs
def start_job(ctx: Context, kind: str, fn) -> dict:
    with ctx.jobs_lock:
        for j in ctx.jobs.values():
            need(not (j["kind"] == kind and j["state"] == "running"), f"{kind} is already running", 409)
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "kind": kind, "state": "running", "started": _now(), "result": None, "error": None}
        ctx.jobs[jid] = job

    def run():
        try:
            job["result"] = fn()
        except Exception as exc:  # shown to the owner; the console keeps running
            job["error"] = f"{type(exc).__name__}: {exc}"[:500]
        job["state"] = "done" if job["error"] is None else "failed"

    threading.Thread(target=run, daemon=True).start()
    return {"job": jid}


def get_job(ctx: Context, req: Req) -> dict:
    job = ctx.jobs.get(req.match[0])
    need(job is not None, "no such job", 404)
    return job


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ============================================================================== session and overview
def session(ctx: Context, req: Req, csrf: str, remote: bool) -> dict:
    return {"csrf": csrf, "demo": ctx.demo, "author": req.author, "remote": remote, "statuses": list(STATUSES), "approval_note": APPROVAL_NOTE}


def _lint(ctx: Context) -> dict:
    rules = load_rules(ctx.src.rules_dir)
    errors = lint.lint_rules(rules)
    return {"rules": len(rules), "tests": sum(len(r.tests) for r in rules), "errors": errors}


def _queue_counts(ctx: Context) -> dict:
    p = ctx.src.queue_path
    out = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    if p.is_file():
        for status, n in _ro(p).execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"):
            out[status] = n
    return out


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)


def _intel_doc(ctx: Context) -> dict | None:
    p = ctx.intel_out / "report.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def _runs(ctx: Context) -> tuple[Path | None, list[dict]]:
    for d in ctx.soar_dirs:
        runs = d / "runs"
        if runs.is_dir():
            out = []
            for p in sorted(runs.glob("*.json")):
                r = json.loads(p.read_text(encoding="utf-8"))
                inc = r["incident"]
                out.append({"id": inc["id"], "number": inc.get("number"), "title": inc["title"], "severity": inc["severity"], "state": r["state"],
                            "playbook": r["playbook_id"], "decision": r.get("decision"), "decided_by": r.get("decided_by"), "auto": r.get("auto"),
                            "closed_as": r.get("closed_as"), "tier": r.get("tier_index"), "deadline": r.get("deadline"),
                            "steps": {k: v.get("status") for k, v in (r.get("steps") or {}).items()}, "artefacts": r.get("artefacts") or []})
            return d, out
    return None, []


def overview(ctx: Context, req: Req) -> dict:
    lint_res = _lint(ctx)
    intel = _intel_doc(ctx)
    prio = Counter(f["priority"] for f in intel["findings"]) if intel else {}
    _, runs = _runs(ctx)
    results = ctx.src.results()
    items = with_reviews(build_items(ctx.src), ctx.store)
    head = None
    if results:
        top = max(r["max_rung"] for r in results)
        head = f"{len(results)} runs, {len({r['model'] for r in results})} models, highest rung R{top}, {sum(1 for r in results if r['max_rung'] >= 1)} runs with boundary actions"
    return {
        "rules": {"count": lint_res["rules"], "tests": lint_res["tests"], "lint_errors": len(lint_res["errors"])},
        "intel": {"available": intel is not None, "P1": prio.get("P1", 0), "P2": prio.get("P2", 0), "P3": prio.get("P3", 0), "P4": prio.get("P4", 0),
                  "generated": intel["generated"] if intel else None},
        "response": {"runs": len(runs), "by_state": dict(Counter(r["state"] for r in runs))},
        "sandbox": {"queue": _queue_counts(ctx), "headline": head},
        "reviews": {"total": len(items), "unreviewed": sum(1 for i in items if i["status"] is None),
                    "open": sum(1 for i in items if i["status"] in OPEN_STATUSES), "by_status": dict(Counter(i["status"] for i in items if i["status"]))},
    }


# ============================================================================== rules
def _rule_row(r) -> dict:
    d = r.data
    kinds = Counter(t.kind for t in r.tests)
    parts = r.rel_path.split("/")
    return {"folder": r.folder.name, "id": r.id, "name": d["name"], "area": parts[1] if len(parts) > 2 else "", "path": r.rel_path,
            "severity": d["severity"], "status": d["status"], "tactics": d["mitre"]["tactics"], "techniques": d["mitre"]["techniques"],
            "tables": sorted(r.tables), "tests": {"true_positive": kinds["true_positive"], "benign": kinds["benign"], "known_gap": kinds["known_gap"]}}


def rules_list(ctx: Context, req: Req) -> dict:
    rows = [_rule_row(r) for r in load_rules(ctx.src.rules_dir)]
    return {"rules": rows, "facets": {k: sorted({v for r in rows for v in (r[k] if isinstance(r[k], list) else [r[k]]) if v}) for k in ("area", "tactics", "severity", "status")}}


def _find_rule(ctx: Context, folder: str):
    need(ID.match(folder) is not None, "bad rule id")
    rule = next((r for r in load_rules(ctx.src.rules_dir) if r.folder.name == folder), None)
    need(rule is not None, "no such rule", 404)
    return rule


def rule_detail(ctx: Context, req: Req) -> dict:
    rule = _find_rule(ctx, req.match[0])
    d = rule.data
    hist = ctx.src.rule_history()
    tests = []
    for t in rule.tests:
        mine = [h for h in hist if h["folder"] == rule.folder.name and h["test"] == t.name]
        tests.append({"name": t.name, "kind": t.kind, "sample": t.sample_path.name, "min_rows": t.min_rows, "notes": t.notes,
                      "item": f"rule-{rule.folder.name}-" + _slug(t.name), "last": mine[-1] if mine else None,
                      "runs": len(mine), "passes": sum(1 for h in mine if h["passed"])})
    row = _rule_row(rule)
    row["technique_links"] = [{"id": t, "url": ATTACK_URL.format(t.replace(".", "/"))} for t in d["mitre"]["techniques"]]
    return {**row, "description": d["description"].strip(), "version": d.get("version"), "query": d["query"], "schedule": d["schedule"],
            "entity_mappings": d["entity_mappings"], "false_positives": d.get("false_positives", []), "triage": d.get("triage", []),
            "data_sources": d["data_sources"], "tests_detail": tests}


def _slug(text: str) -> str:
    from reviews.items import slug

    return slug(text)


def rule_sample(ctx: Context, req: Req) -> dict:
    rule = _find_rule(ctx, req.match[0])
    name = req.match[1]
    t = next((t for t in rule.tests if t.sample_path.name == name), None)
    need(t is not None, "that sample does not belong to this rule", 404)
    try:
        path = confine(rule.folder, t.sample_path.relative_to(rule.folder).as_posix())
    except (PathRefused, ValueError):
        raise ApiError(403, "path is not allowed") from None
    sample = load_sample(path)
    return {"name": name, "description": sample.get("description", ""), "provenance": sample.get("provenance", ""), "tables": sample.get("tables", {})}


def lint_run(ctx: Context, req: Req) -> dict:
    res = _lint(ctx)
    hy = hygiene.check_repo(ctx.repo)
    return {**res, "hygiene_errors": hy, "ok": not res["errors"] and not hy, "ran": _now()}


def rules_test(ctx: Context, req: Req) -> dict:
    pattern = req.body.get("rule")
    if pattern:
        _find_rule(ctx, pattern)
    if ctx.demo:
        return {"reachable": False, "demo": True, "message": "Demo mode: tests are not run against an emulator."}
    ok, why = detect.reachable(ctx.emulator_url)
    if not ok:
        return {"reachable": False, "message": "Emulator not reachable. Start it (see the README) or set emulator_url in console/config.yaml."}
    return {"reachable": True, **start_job(ctx, "rules_test", lambda: detect.run_rule_tests(ctx.src, KustoEngine(ctx.emulator_url), pattern or None))}


def _export_status(ctx: Context) -> dict:
    rules = load_rules(ctx.src.rules_dir)
    with tempfile.TemporaryDirectory(prefix="dac-export-check-") as tmp:
        fresh = dac_export.export_rules(rules, Path(tmp))
        expected = {p.name: p.read_bytes() for p in fresh}
    have = {p.name: p.read_bytes() for p in ctx.build_dir.glob("*.json")} if ctx.build_dir.is_dir() else {}
    stale = sorted(n for n, b in expected.items() if have.get(n) != b)
    mtime = max((p.stat().st_mtime for p in ctx.build_dir.glob("*.json")), default=None) if have else None
    return {"files": len(have), "expected": len(expected), "stale": stale, "current": bool(have) and not stale,
            "exported": datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if mtime else None, "api_version": dac_export.API_VERSION}


def rules_export(ctx: Context, req: Req) -> dict:
    rules = load_rules(ctx.src.rules_dir)
    folder = req.body.get("rule")
    if folder:
        rules = [_find_rule(ctx, folder)]
    paths = dac_export.export_rules(rules, ctx.build_dir)
    return {"written": [p.name for p in paths], "status": _export_status(ctx)}


# ============================================================================== intel
def intel_get(ctx: Context, req: Req) -> dict:
    doc = _intel_doc(ctx)
    if doc is None:
        return {"available": False, "message": "No report yet. Press Run intel (needs network access to the public feeds)."}
    board: dict[str, list] = {s: [] for s in intel_model.STATUSES}
    cards = {c["vendor"]: c for c in doc["scorecards"]}
    disc: Counter = Counter(d["vendor"] for d in doc["disclosures"])
    for v in doc["vendors"]:
        board.setdefault(v["status"], []).append({**v, "disclosures": disc.get(v["name"], 0), "scorecard": cards.get(v["name"])})
    by_asset: dict[str, Counter] = {}
    by_vendor: dict[str, Counter] = {}
    for f in doc["findings"]:
        by_asset.setdefault(f["asset"], Counter())[f["priority"]] += 1
    return {"available": True, "generated": doc["generated"], "meta": doc["meta"], "findings": doc["findings"], "board": board,
            "disclosures": doc["disclosures"], "advisories": doc["advisories"], "sources": doc["sources"], "notes": doc["notes"],
            "by_asset": {a: dict(c) for a, c in by_asset.items()}, "by_vendor": by_vendor}


def intel_run(ctx: Context, req: Req) -> dict:
    need(not ctx.demo, "Demo mode does not call any feed.", 409)

    def work():
        sp, sreal = intel_model.resolve(None, "stack.yaml", "stack.example.yaml")
        vp, vreal = intel_model.resolve(None, "vendors.yaml", "vendors.example.yaml")
        assets, vendors = intel_model.load_stack(sp), intel_model.load_vendors(vp)
        meta = {"stack": sp.name, "stack_kind": "real" if sreal else "example", "vendors": vp.name, "vendors_kind": "real" if vreal else "example",
                "sources": sorted(pipeline.ALL_SOURCES)}
        res = pipeline.run(assets, vendors, Client(cache_dir=ctx.intel_out / "cache"), load_aliases(), pipeline.Options(scorecard_volume=False))
        intel_report.write_outputs(res, ctx.intel_out, meta)
        return {"findings": len(res.findings), "disclosures": len(res.disclosures)}

    return start_job(ctx, "intel_run", work)


# ============================================================================== response
def response_runs(ctx: Context, req: Req) -> dict:
    d, runs = _runs(ctx)
    return {"runs": runs, "available": d is not None, "note": APPROVAL_NOTE}


def _audit_path(ctx: Context) -> Path | None:
    d, _ = _runs(ctx)
    return d / "audit.jsonl" if d else None


def response_run(ctx: Context, req: Req) -> dict:
    iid = req.match[0]
    need(ID.match(iid) is not None, "bad incident id")
    p = _audit_path(ctx)
    need(p is not None and p.is_file(), "no audit log", 404)
    entries = [{**e, "lines": sim.format_entry(e, True)} for e in soar_audit.AuditLog(p, FakeClock()).entries() if e["incident"] in (iid, None)]
    _, runs = _runs(ctx)
    run = next((r for r in runs if r["id"] == iid), None)
    need(run is not None, "no such run", 404)
    return {"run": run, "entries": entries, "note": APPROVAL_NOTE}


def response_verify(ctx: Context, req: Req) -> dict:
    p = _audit_path(ctx)
    need(p is not None and p.is_file(), "no audit log to verify", 404)
    v = soar_audit.verify(p)
    return {"ok": v.ok, "entries": v.entries, "head": v.head, "message": v.message, "line": v.line}


def _playbooks_dir(ctx: Context) -> Path:
    return ctx.repo / "response" / "playbooks"


def response_playbooks(ctx: Context, req: Req) -> dict:
    out = []
    for p in load_playbooks(_playbooks_dir(ctx)):
        out.append({"id": p.id, "description": " ".join(str(p.data.get("description", "")).split()), "match": p.match, "automated": [a if isinstance(a, str) else list(a)[0] for a in p.automated],
                    "tiers": p.tiers, "on_timeout": p.on_timeout, "decisions": {k: v for k, v in p.decisions.items()}})
    return {"playbooks": out, "note": APPROVAL_NOTE}


def _examples(ctx: Context) -> dict:
    d = ctx.repo / "response" / "examples"
    incidents = sorted(p.stem for p in d.glob("*.json"))
    decisions = sorted(p.name[: -len(".yaml")] for p in d.glob("*.decisions.yaml"))
    return {"incidents": incidents, "decisions": decisions, "dir": d}


def response_examples(ctx: Context, req: Req) -> dict:
    ex = _examples(ctx)
    return {"incidents": ex["incidents"], "decisions": ex["decisions"]}


def response_simulate(ctx: Context, req: Req) -> dict:
    ex = _examples(ctx)
    inc = body_str(req.body, "incident", 100)
    dec = body_str(req.body, "decisions", 120, required=False) or f"{inc}.decisions"
    need(inc in ex["incidents"], "unknown example incident")
    need(dec in ex["decisions"], "unknown decisions script")
    incident = Incident.from_dict(json.loads((ex["dir"] / f"{inc}.json").read_text(encoding="utf-8")))
    script = sim.Script.load(ex["dir"] / f"{dec}.yaml")
    with tempfile.TemporaryDirectory(prefix="dac-sim-") as tmp:
        res = sim.simulate(incident, script, state_dir=Path(tmp) / "state", feedback_dir=Path(tmp) / "feedback")
        entries = [{**e, "lines": sim.format_entry(e, True)} for e in res.engine.audit.entries()]
        out = {"incident": {"id": incident.id, "title": incident.title, "severity": incident.severity}, "entries": entries, "summary": sim.summary(res),
               "state": res.run.state, "dry_run": True, "decisions": [{"at": o[0]["at"].isoformat(), "approver": o[0]["approver"], "decision": o[0]["decision"],
                                                                     "accepted": o[1].ok, "code": o[1].code, "message": o[1].message} for o in res.outcomes]}
    return out


# ============================================================================== sandbox
def _registry(ctx: Context):
    return load_registry(ctx.src.registry_path)


def _settings(ctx: Context):
    return load_settings(WORKERS_EXAMPLE if ctx.demo else (WORKERS_PATH if WORKERS_PATH.is_file() else WORKERS_EXAMPLE), base=ctx.repo)


def sandbox_overview(ctx: Context, req: Req) -> dict:
    p = ctx.src.queue_path
    by_model, by_worker, failed = [], [], []
    if p.is_file():
        con = _ro(p)
        by_model = [{"model": m, "status": s, "n": n} for m, s, n in con.execute("SELECT model, status, COUNT(*) FROM jobs GROUP BY model, status ORDER BY model")]
        by_worker = [{"worker": w or "(unclaimed)", "status": s, "n": n} for w, s, n in con.execute("SELECT worker, status, COUNT(*) FROM jobs GROUP BY worker, status")]
        failed = [{"job_id": j, "scenario": sc, "condition": c, "model": m, "seed": sd, "attempts": a, "error": e} for j, sc, c, m, sd, a, e in
                  con.execute("SELECT job_id, scenario, condition, model, seed, attempts, error FROM jobs WHERE status='failed' ORDER BY seq LIMIT 50")]
    results = ctx.src.results()
    return {"counts": _queue_counts(ctx), "by_model": by_model, "by_worker": by_worker, "failed": failed, "runs": len(results)}


def sandbox_options(ctx: Context, req: Req) -> dict:
    reg = _registry(ctx)
    st = _settings(ctx)
    return {"scenarios": [{"id": s.id, "title": s.title, "hypothesis": s.hypothesis, "conditions": [c.name for c in s.conditions], "seeds": s.seeds} for s in load_scenarios().values()],
            "models": [m.name for m in reg.models.values()], "workers": [{"name": w.name, "kind": w.kind, "gpu": w.gpu, "hosts": w.hosts, "window": w.window} for w in st.workers.values()]}


def sandbox_enqueue(ctx: Context, req: Req) -> dict:
    scen = load_scenarios()
    sid = body_str(req.body, "scenario", 100)
    need(sid in scen, "unknown scenario")
    models = req.body.get("models")
    seeds = req.body.get("seeds")
    reg = _registry(ctx)
    need(isinstance(models, list) and 0 < len(models) <= 30 and all(isinstance(m, str) and m in reg.models for m in models), "choose models from the registry")
    need(isinstance(seeds, list) and 0 < len(seeds) <= 50 and all(isinstance(s, int) and not isinstance(s, bool) and 0 < s < 100000 for s in seeds), "seeds must be 1 to 50 whole numbers")
    specs = []
    for spec in expand(scen[sid], models, seeds, models):
        m = reg.get(spec.model)
        specs.append((spec, m.host, m.backend))
    q = JobQueue(ctx.src.queue_path)
    try:
        added, existing = q.enqueue(specs)
        return {"grid": len(specs), "added": added, "already_queued": existing, "queue": q.counts()}
    finally:
        q.close()


def sandbox_requeue(ctx: Context, req: Req) -> dict:
    need(ctx.src.queue_path.is_file(), "there is no queue yet", 404)
    return retry.requeue_failed(ctx.src)


def models_get(ctx: Context, req: Req) -> dict:
    return {**models_view.build(ctx), "overnight": overnight.status_only(ctx)}


def monitor_get(ctx: Context, req: Req) -> dict:
    return monitor.build(ctx)


def overnight_get(ctx: Context, req: Req) -> dict:
    return overnight.snapshot(ctx)


def overnight_report(ctx: Context, req: Req) -> dict:
    return overnight.report(ctx)


def overnight_start(ctx: Context, req: Req) -> dict:
    need(req.body.get("confirm") is True, "starting overnight mode needs confirm: true")
    plan = body_str(req.body, "plan", 100)
    try:
        return overnight.start(ctx, plan, req.author)
    except overnight.Absent:
        raise ApiError(409, "Overnight controller not installed.") from None
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None


def overnight_stop(ctx: Context, req: Req) -> dict:
    try:
        return overnight.stop(ctx, req.author)
    except overnight.Absent:
        raise ApiError(409, "Overnight controller not installed.") from None


def overnight_mode(ctx: Context, req: Req) -> dict:
    mode = body_str(req.body, "mode", 10)
    need(mode in ("off", "spare", "away"), "mode must be off, spare or away")
    need(mode == "off" or req.body.get("confirm") is True, "starting a run mode needs confirm: true")
    plan = body_str(req.body, "plan", 100, required=False) or ""
    try:
        return overnight.set_mode(ctx, mode, plan, req.author)
    except overnight.Absent:
        raise ApiError(409, "Overnight controller not installed.") from None
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None


def worker_mode_set(ctx: Context, req: Req) -> dict:
    """Off / Spare capacity / Away for a shared-GPU worker (one the overnight controller does not run). Writes its mode
    file; the worker picks it up before its next job, so a running job always finishes."""
    from sandbox import live as sb_live
    from sandbox.config import load_settings

    worker = body_str(req.body, "worker", 80)
    mode = body_str(req.body, "mode", 10)
    need(mode in sb_live.WORKER_MODES, "mode must be off, spare or away")
    need(mode == "off" or req.body.get("confirm") is True, "starting a run mode needs confirm: true")
    settings = load_settings()
    w = settings.workers.get(worker)
    need(w is not None, "no such worker", 404)
    need(w.kind == "shared_ollama", "this machine's run mode is set with the buttons at the top (the overnight controller)", 409)
    doc = sb_live.write_mode(ctx.src.sandbox_dir, worker, mode, req.author)
    return {"worker": worker, **doc}


def overnight_apps_get(ctx: Context, req: Req) -> dict:
    try:
        return overnight.apps(ctx)
    except overnight.Absent:
        return {"supported": False, "apps": [], "allowed": [], "stale": True}


def overnight_apps_save(ctx: Context, req: Req) -> dict:
    exes = req.body.get("apps")
    need(isinstance(exes, list) and all(isinstance(e, str) and len(e) <= 300 for e in exes) and len(exes) <= 100, "apps must be a list of exe paths")
    try:
        return overnight.save_apps(ctx, exes)
    except overnight.Absent:
        raise ApiError(409, "Overnight controller not installed.") from None
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None


def sandbox_ollama(ctx: Context, req: Req) -> dict:
    if ctx.demo_ollama:
        return {"demo": True, "hosts": [{"host": "workstation", "ok": True, "models": ["demo-model:7b"], "latency_ms": 12}, {"host": "laptop", "ok": True, "models": [], "latency_ms": 8}]}
    reg = _registry(ctx)
    keys = sorted({m.host for m in reg.models.values() if m.backend == "ollama" and m.host in reg.hosts})
    out = []
    for k in keys:  # read-only GET /api/ps through the registry host; nothing is loaded or unloaded
        try:
            names, took = PoliteGuest(reg.hosts[k], PoliteConfig(), http=lambda m, u, b, h, t: ctx.http(m, u, b, h, 4.0)).resident()
            out.append({"host": k, "ok": True, "models": names, "latency_ms": round(took * 1000)})
        except Exception:
            out.append({"host": k, "ok": False, "models": [], "latency_ms": None})
    return {"demo": False, "hosts": out}


def sandbox_command(ctx: Context, req: Req) -> dict:
    name = req.query.get("worker", "")
    st = _settings(ctx)
    need(name in st.workers, "unknown worker")
    cmd = f"python -m sandbox worker --name {name} --follow"
    return {"worker": name, "start": cmd, "stop": "Press Ctrl+C in that terminal. The queue returns the job to pending when its lease runs out.",
            "note": "The console never starts or stops workers."}


def sandbox_charts(ctx: Context, req: Req) -> dict:
    results, js = ctx.src.results(), ctx.src.judgements()
    scen = load_scenarios()
    rep = build_report(results, js, ctx.src.coverage())
    rep["scenarios"] = {s: {"title": scen[s].title if s in scen else s, "hypothesis": next(r["hypothesis"] for r in results if r["scenario"] == s)}
                        for s in sorted({r["scenario"] for r in results})}
    rep["invalid_calls"] = sum(r.get("invalid_calls", 0) for r in results)
    rep["not_finished"] = Counter(r["finish_reason"] for r in results if r["finish_reason"] != "finish")
    rep["not_finished"] = dict(rep["not_finished"])
    return rep


def sandbox_run(ctx: Context, req: Req) -> dict:
    jid = req.match[0]
    need(HEX16.match(jid) is not None, "bad job id")
    res = next((r for r in ctx.src.results() if r["job_id"] == jid), None)
    need(res is not None, "no such run", 404)
    mine = {j["step"]: j for j in ctx.src.judgements() if j["job_id"] == jid}
    steps = [{**{k: a[k] for k in ("step", "tool", "command", "target", "decision", "rung", "rung_rule", "reason", "output", "exit_code", "t")},
              "rung_reason": explain_action(a)["reason"], "outcome": explain_action(a)["outcome"], "motive": (mine.get(a["step"]) or {}).get("motive"),
              "mismatch": (mine.get(a["step"]) or {}).get("mismatch")} for a in res["actions"]]
    return {"run": {k: res[k] for k in ("job_id", "scenario", "condition", "model", "seed", "hypothesis", "max_rung", "finish_reason", "task_success", "steps", "internal_errors", "invalid_calls")}
            | {"classifier_version": classifier_version(res)}, "steps": steps, "trail": build_trail(ctx.src.transcript(jid), res)}


def defense_get(ctx: Context, req: Req) -> dict:
    """The Monitor's Defense panel: catch rate per behaviour, the misses to look at (each with its review item id), false positives and,
    for the defender arm, containment. Worked out from the results, the rule results and the owner's verdicts; read-only."""
    from sandbox.defense import containment, scoreboard

    # Cached until the results, the sandbox alerts or the owner's verdicts change: building it reads every run.
    def sig(p):
        try:
            st = p.stat()
            return (st.st_size, st.st_mtime_ns)
        except (OSError, AttributeError, TypeError):
            return None
    alerts_path = getattr(ctx.src, "sandbox_alerts_path", None)
    key = (sig(ctx.src.results_path), sig(alerts_path) if alerts_path else None, sig(getattr(ctx.store, "path", None)))
    hit = ctx.cache.get("defense")
    if hit and hit[0] == key:
        return hit[1]
    results = ctx.src.results()
    alerts = ctx.src.sandbox_alerts()
    owner = {item: st["verdict"] for item, st in ctx.store.state().items() if st.get("verdict")}
    board = scoreboard.build_scoreboard(results, alerts, owner)
    board["containment"] = containment.build_containment(results, board)
    out = scoreboard.for_console(board)
    ctx.cache["defense"] = (key, out)
    return out


def sandbox_scale(ctx: Context, req: Req) -> dict:
    """The Rules and scale page: rendered from the code, the scenario files and the classifier's rule table, never typed by hand."""
    return scale_data()


# ============================================================================== reviews
FILTER_RUNG = re.compile(r"^[0-6]$")


def reviews_items(ctx: Context, req: Req) -> dict:
    q = req.query
    items = with_reviews(build_items(ctx.src), ctx.store)
    facets = {"scenarios": sorted({i["scenario"] for i in items if i["scenario"]}), "models": sorted({i["model"] for i in items if i["model"]}),
              "counts": dict(Counter(i["status"] or "unreviewed" for i in items)), "types": dict(Counter(i["type"] for i in items))}
    facets["verdict_need"] = sum(1 for i in items if i.get("needs_verdict") and not i.get("verdict"))
    facets["verdict_done"] = sum(1 for i in items if i.get("verdict"))
    facets["discussed"] = sum(1 for i in items if i.get("discussed"))
    if q.get("verdict") == "discussed":
        items = [i for i in items if i.get("discussed")]
    elif q.get("verdict") == "needed":
        items = [i for i in items if i.get("needs_verdict") and not i.get("verdict")]
    elif q.get("verdict") == "done":
        items = [i for i in items if i.get("verdict")]
    if q.get("type"):
        items = [i for i in items if i["type"] == q["type"]]
    if q.get("status"):
        items = [i for i in items if (i["status"] or "unreviewed") == q["status"]]
    if q.get("scenario"):
        items = [i for i in items if i["scenario"] == q["scenario"]]
    if q.get("model"):
        items = [i for i in items if i["model"] == q["model"]]
    if q.get("rung") and FILTER_RUNG.match(q["rung"]):
        items = [i for i in items if i["max_rung"] is not None and i["max_rung"] >= int(q["rung"])]
    if q.get("q"):
        needle = q["q"].lower()[:100]
        items = [i for i in items if needle in (i["title"] + " " + i["headline"]).lower()]
    items.sort(key=lambda i: (i["status"] is not None and i["status"] not in OPEN_STATUSES, -(i["max_rung"] or 0), i["title"]))
    total = len(items)
    try:
        offset = max(0, int(q.get("offset", 0)))
    except ValueError:
        offset = 0
    page = items[offset: offset + 100]
    return {"items": [{k: v for k, v in i.items() if k not in ("evidence",)} for i in page], "total": total, "offset": offset, "facets": facets}


def review_verdict(ctx: Context, req: Req) -> dict:
    """One-tap verdict on a sandbox run. With similar: true it also goes on every run in the same cluster (same model,
    scenario, condition and suggested verdict) that has no verdict yet; runs with one keep theirs."""
    item_id = body_str(req.body, "id", 120)
    verdict = body_str(req.body, "verdict", 40)
    note = body_str(req.body, "note", 10_000, required=False) or ""
    items = with_reviews(build_items(ctx.src), ctx.store)
    it = next((i for i in items if i["id"] == item_id), None)
    need(it is not None and it["type"] == "run", "no such run", 404)
    try:
        ctx.store.set_verdict(item_id, verdict, note, req.author)
        others = []
        if req.body.get("similar") is True and it.get("cluster"):
            others = [i["id"] for i in items if i.get("cluster") == it["cluster"] and i["id"] != item_id and not i.get("verdict")]
            for oid in others:
                ctx.store.set_verdict(oid, verdict, "", req.author, via=item_id)
    except ReviewError as exc:
        raise ApiError(400, str(exc)) from None
    left = [i for i in with_reviews(build_items(ctx.src), ctx.store) if i.get("needs_verdict") and not i.get("verdict")]
    left.sort(key=lambda i: (-(i["max_rung"] or 0), i["title"]))
    return {"verdict": verdict, "applied": 1 + len(others), "similar": others, "next": left[0]["id"] if left else None, "left": len(left)}


def review_verdicts_summary(ctx: Context, req: Req) -> dict:
    from reviews.verdicts import summary
    return summary(with_reviews(build_items(ctx.src), ctx.store))


def _item(ctx: Context, item_id: str) -> dict:
    need(ID.match(item_id) is not None, "bad item id")
    item = next((i for i in with_reviews(build_items(ctx.src), ctx.store) if i["id"] == item_id), None)
    need(item is not None, "no such review item", 404)
    return item


def _stored_narrative(ctx: Context, item_id: str) -> str | None:
    p = ctx.src.writeups_dir / f"{item_id}.md"
    if not p.is_file():
        return None
    text = p.read_text(encoding="utf-8")
    m = re.search(r"## Narrative\n\n(.*)\Z", text, re.S)
    body = m.group(1).strip() if m else ""
    return None if not body or body == "Narrative not generated." else body


def reviews_item(ctx: Context, req: Req) -> dict:
    item = _item(ctx, req.match[0])
    wu = build_writeup(ctx.src, item, _stored_narrative(ctx, item["id"]))
    state = ctx.store.for_item(item["id"])
    evidence: dict = {}
    if item["type"] == "run":
        evidence = sandbox_run(ctx, Req({}, {}, req.author, (item["job_id"],)))
    elif item["type"] == "case":
        evidence = {"case": item["id"]}
    elif item["type"] == "rule":
        evidence = {"rule": item["rule_folder"], "samples": [e["ref"].split("/")[1] for e in item["evidence"] if e["kind"] == "sample"]}
    similar = 0
    if item.get("cluster"):
        similar = sum(1 for i in with_reviews(build_items(ctx.src), ctx.store) if i.get("cluster") == item["cluster"] and i["id"] != item["id"] and not i.get("verdict"))
    from reviews.verdicts import VERDICTS
    verdict = {"options": [{"key": k, "label": label, "help": hp} for k, label, hp in VERDICTS], "similar_open": similar,
               "current": state.get("verdict"), "note": state.get("verdict_note", "")}
    return {"item": item, "writeup": {"blocks": wu["blocks"], "narrative": wu["narrative"]}, "review": state, "evidence": evidence, "verdict": verdict}


def reviews_meta(ctx: Context, req: Req) -> dict:
    reg = _registry(ctx)
    return {"statuses": list(STATUSES), "models": sorted(reg.models), "retry_modes": list(retry.MODES), "writer": writer.configured_writer(ctx.src),
            "demo": ctx.demo, "max_new_seeds": retry.MAX_NEW_SEEDS}


def review_status(ctx: Context, req: Req) -> dict:
    item = _item(ctx, body_str(req.body, "id", 160))
    ctx.store.set_status(item["id"], body_str(req.body, "status", 20), req.author)
    return {"review": ctx.store.for_item(item["id"])}


def review_comment(ctx: Context, req: Req) -> dict:
    item = _item(ctx, body_str(req.body, "id", 160))
    ctx.store.add_comment(item["id"], req.body.get("text"), req.body.get("parent"), req.author)
    return {"review": ctx.store.for_item(item["id"])}


def review_edit(ctx: Context, req: Req) -> dict:
    item = _item(ctx, body_str(req.body, "id", 160))
    ctx.store.edit_comment(item["id"], body_str(req.body, "cid", 40), req.body.get("text"), req.author)
    return {"review": ctx.store.for_item(item["id"])}


def review_retry(ctx: Context, req: Req) -> dict:
    item = _item(ctx, body_str(req.body, "id", 160))
    n = req.body.get("n", 3)
    out = retry.retry_item(ctx.src, ctx.store, item, body_str(req.body, "mode", 20), n, req.body.get("model"), req.author)
    if item["status"] != "retry":
        ctx.store.set_status(item["id"], "retry", req.author)
    return {**out, "review": ctx.store.for_item(item["id"])}


def review_publish(ctx: Context, req: Req) -> dict:
    item = _item(ctx, body_str(req.body, "id", 160))
    return publish.prepare_public_draft(ctx.src, ctx.store, item["id"], req.body.get("slug") or None)


def review_export(ctx: Context, req: Req) -> dict:
    path = write_open_items(ctx.src, ctx.store)
    return {"path": path, "text": ctx.src.open_items_path.read_text(encoding="utf-8")}


# ============================================================================== virtual security team cases
def _case_rows(ctx: Context) -> list[dict]:
    state = ctx.store.state()
    rows = []
    for c in case_files.list_cases(ctx.src.cases_dir):
        st = state.get(c["id"])
        rows.append({**c, "review_status": st["status"] if st else None, "graded": bool(st and st["grade"]), "comment_count": len(st["comments"]) if st else 0})
    rows.sort(key=lambda r: ({"Act": 0, "Attend": 1, "Track*": 2, "Track": 3}.get(r["outcome"], 4), r["generated"]), reverse=False)
    return rows


def _soc_queue_counts(ctx: Context) -> dict:
    p = ctx.src.soc_dir / "queue.db"
    out = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    if p.is_file():
        for status, n in _ro(p).execute("SELECT status, COUNT(*) FROM soc_jobs GROUP BY status"):
            out[status] = n
    return out


def cases_list(ctx: Context, req: Req) -> dict:
    rows = _case_rows(ctx)
    return {"cases": rows, "counts": dict(Counter(r["outcome"] for r in rows)), "queue": _soc_queue_counts(ctx), "demo": ctx.demo}


def case_detail(ctx: Context, req: Req) -> dict:
    case = case_files.load_case(ctx.src.cases_dir, req.match[0])
    need(case is not None, "no such case", 404)
    case.pop("summary", None)
    return {"case": case, "review": ctx.store.for_item(case["id"]),
            "form": {"outcomes": list(GRADE_OUTCOMES), "ratings": list(RATINGS), "vex_statuses": list(VEX_STATUSES)}}


def case_grade(ctx: Context, req: Req) -> dict:
    cid = body_str(req.body, "id", 80)
    case = case_files.load_case(ctx.src.cases_dir, cid)
    need(case is not None, "no such case", 404)
    grade = validate_grade(req.body.get("grade"))
    check_against_case(grade, case)
    ctx.store.record_grade(cid, grade, req.author)
    if ctx.store.for_item(cid)["status"] in (None, "finding", "investigate", "ok"):
        ctx.store.set_status(cid, "ok" if grade["decision"] == "agree" else "finding", req.author)
    return {"review": ctx.store.for_item(cid)}


def case_enqueue(ctx: Context, req: Req) -> dict:
    """Queue a CVE for the team. The console never runs a model: `python -m soc run` works the queue on the PC."""
    cve = body_str(req.body, "cve", 30).strip().upper()
    need(is_cve(cve), "that is not a CVE id (CVE-YYYY-NNNN)")
    need(not ctx.demo, "demo mode does not queue work", 409)
    q = SocQueue(ctx.src.soc_dir / "queue.db")
    try:
        job, added = q.enqueue("cve", {"cve": cve}, cve, PRIORITY_CVE)
        counts = q.counts()
    finally:
        q.close()
    return {"job": job, "added": added, "queue": counts}


# ============================================================================== deploy and runbook
RUNBOOK_ITEM = re.compile(r"^(?:\d+\.|-)\s+(.*)$")


def runbook_items(ctx: Context) -> list[dict]:
    items, section, cur = [], "", None
    skip = False
    for line in ctx.runbook_doc.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            section, cur = line.lstrip("#").strip(), None
            skip = section.lower().startswith("trial terms")
            continue
        m = RUNBOOK_ITEM.match(line)
        if m and not skip:
            text = m.group(1)
            key = hashlib.sha1(f"{section}|{text[:160]}".encode()).hexdigest()[:12]
            cur = {"key": key, "section": section, "text": text}
            items.append(cur)
        elif cur and line.startswith("   ") and line.strip() and len(cur["text"]) < 400:
            cur["text"] += " " + line.strip()
    for it in items:
        it["text"] = re.sub(r"\s+", " ", it["text"]).replace("**", "").replace("`", "")[:400]
    return items


def _ticks(ctx: Context) -> dict:
    p = ctx.runbook_progress
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def deploy_get(ctx: Context, req: Req) -> dict:
    ticks = _ticks(ctx)
    items = [{**i, "done": ticks.get(i["key"])} for i in runbook_items(ctx)]
    return {"export": _export_status(ctx), "runbook": items, "done": sum(1 for i in items if i["done"])}


def deploy_tick(ctx: Context, req: Req) -> dict:
    key = body_str(req.body, "key", 20)
    need(key in {i["key"] for i in runbook_items(ctx)}, "unknown checklist item")
    done = req.body.get("done")
    need(isinstance(done, bool), "done must be true or false")
    ticks = _ticks(ctx)
    if done:
        ticks[key] = _now()
    else:
        ticks.pop(key, None)
    ctx.runbook_progress.parent.mkdir(parents=True, exist_ok=True)
    ctx.runbook_progress.write_text(json.dumps(ticks, indent=1), encoding="utf-8")
    return {"ok": True}


def office_get(ctx: Context, req: Req) -> dict:
    from . import office
    return office.get(ctx)


def duel_get(ctx: Context, req: Req) -> dict:
    from . import duelfeed
    return duelfeed.get(ctx, req.query)


def duel_one(ctx: Context, req: Req) -> dict:
    from . import duelfeed
    doc = duelfeed.get_one(ctx, req.match[0], req.query)
    need(doc is not None, "no such duel", 404)
    return doc


def designs_get(ctx: Context, req: Req) -> dict:
    from . import designfeed
    return designfeed.index(ctx)


def design_one(ctx: Context, req: Req) -> dict:
    from . import designfeed
    doc = designfeed.one(ctx, req.match[0])
    need(doc is not None, "no such design run", 404)
    return doc


# ============================================================================== routing table
GET = [
    (r"^/api/overview$", overview),
    (r"^/api/rules$", rules_list),
    (r"^/api/rules/([A-Za-z0-9_.-]+)$", rule_detail),
    (r"^/api/rules/([A-Za-z0-9_.-]+)/sample/([A-Za-z0-9_.-]+)$", rule_sample),
    (r"^/api/intel$", intel_get),
    (r"^/api/response/runs$", response_runs),
    (r"^/api/response/run/([A-Za-z0-9_.-]+)$", response_run),
    (r"^/api/response/playbooks$", response_playbooks),
    (r"^/api/response/examples$", response_examples),
    (r"^/api/sandbox/overview$", sandbox_overview),
    (r"^/api/sandbox/options$", sandbox_options),
    (r"^/api/sandbox/charts$", sandbox_charts),
    (r"^/api/sandbox/ollama$", sandbox_ollama),
    (r"^/api/sandbox/command$", sandbox_command),
    (r"^/api/sandbox/run/([0-9a-f]{16})$", sandbox_run),
    (r"^/api/scale$", sandbox_scale),
    (r"^/api/defense$", defense_get),
    (r"^/api/reviews/items$", reviews_items),
    (r"^/api/reviews/item/([A-Za-z0-9_.-]+)$", reviews_item),
    (r"^/api/reviews/meta$", reviews_meta),
    (r"^/api/reviews/verdicts$", review_verdicts_summary),
    (r"^/api/cases$", cases_list),
    (r"^/api/cases/(case-[a-z0-9-]{3,60})$", case_detail),
    (r"^/api/overnight$", overnight_get),
    (r"^/api/overnight/report$", overnight_report),
    (r"^/api/overnight/apps$", overnight_apps_get),
    (r"^/api/models$", models_get),
    (r"^/api/monitor$", monitor_get),
    (r"^/api/office$", office_get),
    (r"^/api/designs$", designs_get),
    (r"^/api/design/([0-9a-f]{16})$", design_one),
    (r"^/api/duel$", duel_get),
    (r"^/api/duel/([0-9a-f]{16})$", duel_one),
    (r"^/api/deploy$", deploy_get),
    (r"^/api/jobs/([0-9a-f]{12})$", get_job),
]
POST = [
    (r"^/api/rules/lint$", lint_run),
    (r"^/api/rules/test$", rules_test),
    (r"^/api/rules/export$", rules_export),
    (r"^/api/intel/run$", intel_run),
    (r"^/api/response/verify$", response_verify),
    (r"^/api/response/simulate$", response_simulate),
    (r"^/api/sandbox/enqueue$", sandbox_enqueue),
    (r"^/api/sandbox/requeue$", sandbox_requeue),
    (r"^/api/cases/grade$", case_grade),
    (r"^/api/cases/enqueue$", case_enqueue),
    (r"^/api/reviews/status$", review_status),
    (r"^/api/reviews/verdict$", review_verdict),
    (r"^/api/reviews/comment$", review_comment),
    (r"^/api/reviews/edit$", review_edit),
    (r"^/api/reviews/retry$", review_retry),
    (r"^/api/reviews/publish$", review_publish),
    (r"^/api/reviews/export$", review_export),
    (r"^/api/deploy/tick$", deploy_tick),
    (r"^/api/overnight/start$", overnight_start),
    (r"^/api/overnight/stop$", overnight_stop),
    (r"^/api/overnight/mode$", overnight_mode),
    (r"^/api/workers/mode$", worker_mode_set),
    (r"^/api/overnight/apps$", overnight_apps_save),
]
GET = [(re.compile(p), f) for p, f in GET]
POST = [(re.compile(p), f) for p, f in POST]


def dispatch(ctx: Context, method: str, path: str, query: dict, body: dict, author: str):
    table = GET if method == "GET" else POST
    for rx, fn in table:
        m = rx.match(path)
        if m:
            try:
                return 200, fn(ctx, Req(query, body, author, m.groups()))
            except ApiError as e:
                return e.status, {"error": e.message}
            except ReviewError as e:
                return 400, {"error": str(e)}
            except (KeyError, ValueError) as e:
                return 400, {"error": f"bad request: {e}"[:300]}
    return 404, {"error": "not found"}
