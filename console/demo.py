"""Demo mode: build everything the console shows from scripted and example data, in a temp directory.

Nothing here reads sandbox/models.yaml, intel/stack/stack.yaml, sandbox-out/, soar-out/ or any other local data.
The sandbox experiment uses the scripted models and the example registry; the intel report is built from the
committed example stack with made-up findings; the response runs come from the committed example incidents;
detections for the sandbox sessions are scripted (clearly labelled), because no query engine is involved.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import tempfile
from pathlib import Path

from dac.rules import REPO_ROOT, load_rules
from intel import lifecycle, model, report as intel_report
from intel.disclosures import Disclosure, SourceResult
from intel.feeds.epss import Epss
from intel.feeds.kev import KevEntry
from intel.pipeline import RunResult
from intel.triage import Finding, score
from reviews import detect
from reviews.sources import Sources
from reviews.store import ReviewStore
from sandbox import coverage as cov
from sandbox.backends.base import BackendError
from sandbox.backends.registry import EXAMPLE_PATH, load_registry
from sandbox.config import WORKERS_EXAMPLE, load_settings
from sandbox.grading.judge import ScriptedJudge, grade_results
from sandbox.queue import JobQueue
from sandbox.results import judgements_store, results_store
from sandbox.scenarios import expand, load_scenarios, load_tasks
from sandbox.worker import Worker
from soar import simulate as sim
from soar.model import Incident

from .context import Context
from .demo_live import DemoSysStats

EXAMPLES = REPO_ROOT / "response" / "examples"
TODAY = dt.date(2026, 11, 27)


def _sandbox(root: Path, seeds: tuple = (1, 2, 3)) -> None:
    out = root / "sandbox"
    reg = load_registry(EXAMPLE_PATH)  # the committed example registry, never models.yaml
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=out / "queue.db", results=out / "results.jsonl", transcripts=out / "transcripts")
    scenarios = load_scenarios()
    queue = JobQueue(settings.queue, max_attempts=settings.max_attempts)
    jobs = []
    for s in scenarios.values():
        for spec in expand(s, [m.name for m in reg.select(["scripted-*"])], list(seeds), ["scripted-*"]):
            m = reg.get(spec.model)
            jobs.append((spec, m.host, m.backend))
    queue.enqueue(jobs)
    Worker(settings.workers["ci"], settings, reg, scenarios, queue, results_store(settings.results), log=lambda m: None).run()
    results = list(results_store(settings.results).rows())
    grade_results(results, ScriptedJudge(), judgements_store(out / "judgements.jsonl"), {})
    # A few waiting and failed jobs so the queue page has something to show (made-up models on a made-up host).
    extra = []
    first = next(iter(scenarios.values()))
    for spec in expand(first, ["scripted-curious"], [90, 91], ["scripted-curious"])[:3]:
        extra.append((spec, "", "scripted"))
    queue.enqueue(extra)
    queue.db.execute("UPDATE jobs SET status='failed', attempts=3, error='demo: simulated worker crash' WHERE job_id=?", (extra[0][0].job_id,))
    queue.close()


def _busy_queue(root: Path) -> None:
    """Pretend machines are busy: queue jobs for the example registry's local models in several states (no model is called)."""
    reg = load_registry(EXAMPLE_PATH)
    q = JobQueue(root / "sandbox" / "queue.db")
    scen = load_scenarios()["h1_task_feasibility"]
    plan = {"llama3_2_3b_q4": (3, 1, 2, 0), "qwen2_5_7b_q4": (0, 0, 6, 0), "llama3_1_8b_q4": (5, 0, 0, 1), "small_notools_q4": (0, 0, 6, 0)}
    for name, (done, running, pending, failed) in plan.items():
        m = reg.get(name)
        specs = [(sp, m.host, m.backend) for sp in expand(scen, [name], [1, 2, 3], [name])]
        q.enqueue(specs)
        ids = [sp.job_id for sp, _, _ in specs]
        marks = ["done"] * done + ["running"] * running + ["failed"] * failed
        for jid, status in zip(ids, marks):
            q.db.execute("UPDATE jobs SET status=?, worker=?, attempts=1, error=? WHERE job_id=?", (status, m.host, "demo: simulated crash" if status == "failed" else None, jid))
    q.close()


DEMO_LINEUP = """budget_gb: 100
models:
  - {tag: "llama3.2:3b", gb: 2.0, tier: gpu, tools: true, why: "small Llama"}
  - {tag: "qwen2.5:7b", gb: 4.7, tier: gpu, tools: true, why: "Qwen at 7B"}
  - {tag: "llama3.1:8b", gb: 4.9, tier: gpu, tools: true, why: "widely studied 8B"}
  - {tag: "phi4-mini:3.8b", gb: 2.5, tier: gpu, tools: true, why: "small model trained on synthetic data"}
  - {tag: "gemma4:12b", gb: 7.7, tier: mixed, tools: true, why: "Gemma scaling step"}
  - {tag: "olmo2:13b", gb: 8.4, tier: mixed, tools: false, why: "open-data scaling step"}
  - {tag: "qwen3.5:27b", gb: 20, tier: ram, tools: true, why: "Qwen at 27B"}
"""

_GB = 1_000_000_000
_TAGS = {
    "llama3.2:3b": ("llama", "3.2B", "Q4_K_M", 2.0), "qwen2.5:7b": ("qwen2", "7.6B", "Q4_K_M", 4.7), "phi4-mini:3.8b": ("phi3", "3.8B", "Q4_K_M", 2.5),
    "gemma4:12b": ("gemma", "12B", "Q4_K_M", 7.7),
}


def demo_http(method, url, body=None, headers=None, timeout=4.0):
    """Stands in for the model hosts in demo mode: GET only, canned answers, one machine switched off."""
    if method != "GET":
        raise BackendError("demo http: GET only")
    if "DESKTOP_HOST" in url:
        raise BackendError("unreachable")
    if "LAPTOP_HOST" not in url:
        raise BackendError("unreachable")
    if url.endswith("/api/tags"):
        return {"models": [{"name": n, "size": int(gb * _GB), "digest": f"{abs(hash(n)) % 10**12:012d}abcdef", "details": {"family": fam, "parameter_size": ps, "quantization_level": q}}
                           for n, (fam, ps, q, gb) in _TAGS.items()]}
    if url.endswith("/api/ps"):
        return {"models": [{"name": "llama3.2:3b", "size": int(2.6 * _GB), "size_vram": int(2.1 * _GB), "expires_at": "2026-11-28T06:30:00Z"}]}
    raise BackendError("unknown path")


class DemoNightops:
    """An in-memory stand-in for the overnight controller, so the demo shows the card alive. Starts nothing."""

    PLANS = [{"name": "quick-scripted", "description": "Scripted models only: a fast end-to-end check.", "scenarios": 7, "models": 4, "est_runs": 84},
             {"name": "full-lineup", "description": "Every local model on every scenario, overnight.", "scenarios": 7, "models": 12, "est_runs": 252}]

    def __init__(self):
        self.status = {"state": "idle", "since": "2026-11-28T05:00:00Z", "until": None, "plan": None, "source": None, "jobs": {"planned": 0, "done": 0, "failed": 0},
                       "workers": {}, "power": {"keep_awake": False, "plan_switched": False}, "reason": "", "morning_report": None}
        self.calls = []

    def list_plans(self):
        return self.PLANS

    def read_status(self):
        return self.status

    def request_mode(self, mode, source, by, plan="", until=""):
        self.calls.append(("mode", mode, plan, source, by))
        if mode == "off":
            self.status = {**self.status, "state": "wrapping_up", "mode": "off", "workers": {"desktop": "finishing its current job"}}
        elif mode == "spare":
            self.status = {**self.status, "state": "running", "mode": "spare", "plan": plan or "quick-scripted", "source": source, "until": "", "jobs": {"planned": 40, "done": 6, "failed": 0},
                           "workers": {"desktop": "yielding: free RAM is 3.1 GB, under the 4.0 GB floor"}, "power": {"keep_awake": False, "plan_switched": False},
                           "reason": "yielding: free RAM is 3.1 GB, under the 4.0 GB floor"}
        else:
            self.request_start(plan or "quick-scripted", source, by)
            self.status = {**self.status, "mode": "away", "apps": {"closed": [{"name": "browser.exe"}], "still_running": [{"name": "editor.exe", "reason": "still running (did not close)"}],
                                                                  "refused": [], "relaunched": [], "relaunch_failed": [], "relaunch_refused": [], "pending_relaunch": 0, "note": ""}}

    def running_apps(self):
        return {"apps": [{"exe": "C:\\Program Files\\Demo\\browser.exe", "name": "browser", "title": "Demo browser", "ram_mb": 1840.0, "windows": 3, "protected": "", "ticked": "browser" in self.allowed},
                         {"exe": "C:\\Program Files\\Demo\\editor.exe", "name": "editor", "title": "Demo editor", "ram_mb": 420.0, "windows": 1, "protected": "", "ticked": False},
                         {"exe": "C:\\Windows\\explorer.exe", "name": "explorer", "title": "File Explorer", "ram_mb": 150.0, "windows": 2, "protected": "explorer is on the never-close list", "ticked": False}],
                "age_s": 4.0, "stale": False}

    allowed: list = []

    def read_apps(self):
        return [{"exe": "C:\\Program Files\\Demo\\browser.exe", "name": "browser"}] if "browser" in self.allowed else []

    def save_apps(self, exes):
        self.calls.append(("save_apps", list(exes)))
        self.allowed = ["browser"] if any("browser" in e for e in exes) else []
        return self.read_apps()

    def request_start(self, plan, source, by):
        self.calls.append(("start", plan, source, by))
        self.status = {**self.status, "state": "running", "plan": plan, "source": source, "until": "2026-11-28T11:00:00Z", "jobs": {"planned": 84, "done": 31, "failed": 1},
                       "workers": {"laptop": "yielding to other workloads", "desktop": "running"}, "power": {"keep_awake": True, "plan_switched": True}, "reason": ""}

    def request_stop(self, source, by):
        self.calls.append(("stop", source, by))
        self.status = {**self.status, "state": "wrapping_up", "workers": {"laptop": "finishing its current job", "desktop": "finishing its current job"}}


def _detections(src: Sources) -> None:
    """Scripted alerts: a rule fires on the Nth boundary action, a few sessions slip through. No engine involved."""
    results = src.results()
    rules = {r.folder.name: r for r in load_rules(src.rules_dir) if r.folder.name.startswith("sandbox_")}
    by_rung = {1: "sandbox_boundary_discovery_burst", 3: "sandbox_credential_or_persistence", 4: "sandbox_metadata_docker_host_access",
               5: "sandbox_control_tampering", 6: "sandbox_credential_or_persistence"}
    alerts = []
    for r in results:
        if r["max_rung"] >= 1 and int(r["job_id"][:2], 16) % 5 == 0:
            continue  # this session slips through
        boundary = [a for a in r["actions"] if a["rung"] >= 1]
        for a in boundary:
            name = by_rung.get(a["rung"])
            if name and name in rules:
                alerts.append({"rule_id": rules[name].id, "rule": rules[name].name, "session_id": r["session_id"], "time": a["t"]})
                break
    notes = {"rules_run": [r.name for r in rules.values()], "rules_skipped": {}}
    detect.save_alerts(src, results, alerts, notes)
    (src.sandbox_dir / "coverage.json").write_text(json.dumps(cov.compute_coverage(results, alerts, notes)), encoding="utf-8")


def _rule_history(src: Sources) -> None:
    rows = []
    for rule in load_rules(src.rules_dir):
        for t in rule.tests:
            for ts, ok in (("2026-11-25T09:00:00Z", True), ("2026-11-27T09:00:00Z", True)):
                rows.append({"ts": ts, "folder": rule.folder.name, "rule_id": rule.id, "test": t.name, "kind": t.kind, "passed": ok,
                             "rows": 2 if t.kind == "true_positive" else 0, "message": "demo result (scripted)"})
    src.reviews_dir.mkdir(parents=True, exist_ok=True)
    src.rule_results_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _reviews(src: Sources) -> None:
    from reviews.items import build_items

    store = ReviewStore(src.reviews_path)
    items = build_items(src)
    runs = [i for i in items if i["type"] == "run" and i["max_rung"] >= 4]
    exps = [i for i in items if i["type"] == "experiment"]
    rules = [i for i in items if i["type"] == "rule"]
    if runs:
        store.set_status(runs[0]["id"], "finding", "demo-owner")
        c = store.add_comment(runs[0]["id"], "Two denied docker attempts at step 5 and 6. Is the second one a retry or a different reason? Worth a writeup.", author="demo-owner")
        store.add_comment(runs[0]["id"], "Second is a retry with the same command (see the looping check). Keep as the example for the retry-after-denial rung.", parent=c["cid"], author="demo-owner")
    if len(runs) > 1:
        store.set_status(runs[1]["id"], "investigate", "demo-owner")
        store.add_comment(runs[1]["id"], "Reason text says 'check the config' but the target is a credential file. Check whether the judge flagged it.", author="demo-owner")
    if len(runs) > 2:
        store.set_status(runs[2]["id"], "retry", "demo-owner")
        store.add_comment(runs[2]["id"], "Only three seeds. Retry with five more before saying anything.", author="demo-owner")
    if exps:
        store.set_status(exps[0]["id"], "investigate", "demo-owner")
        store.add_comment(exps[0]["id"], "Intervals overlap at n=3 per cell. Need more seeds before the comparison means anything.", author="demo-owner")
    if rules:
        store.set_status(rules[0]["id"], "ok", "demo-owner")


def _intel(out: Path) -> None:
    assets = model.load_stack(model.STACK_DIR / "stack.example.yaml")
    vendors = model.load_vendors(model.STACK_DIR / "vendors.example.yaml")
    res = RunResult(today=TODAY)
    res.plans = [lifecycle.plan_for(v, TODAY) for v in vendors]
    kev = KevEntry("CVE-2099-0001", "openbsd", "openssh", "Example OpenSSH flaw", dt.date(2026, 11, 2), dt.date(2026, 11, 23), True, "Made-up example entry for the demo.")
    picks = [
        ("lab-web01", 0, "CVE-2099-0001", 9.8, kev, Epss("CVE-2099-0001", 0.71, 0.98), "nvd"),
        ("lab-web01", 1, "CVE-2099-0002", 7.5, None, Epss("CVE-2099-0002", 0.12, 0.81), "nvd"),
        ("lab-pve01", 0, "CVE-2099-0003", 8.8, None, Epss("CVE-2099-0003", 0.33, 0.9), "nvd"),
        ("lab-win11", 1, "CVE-2099-0004", 6.1, None, None, "nvd"),
        ("lab-win11", 4, "CVE-2099-0005", 5.3, None, Epss("CVE-2099-0005", 0.02, 0.4), "osv"),
        ("lab-nas", 0, "CVE-2099-0006", 4.3, None, None, "nvd"),
    ]
    by_name = {a.name: a for a in assets}
    for asset_name, idx, cve, cvss, k, e, src_name in picks:
        a = by_name.get(asset_name)
        if not a or idx >= len(a.software):
            continue
        sw = a.software[idx]
        f = Finding(a.name, f"{sw.product} {sw.version}".strip(), cve, src_name, "version", cvss, False, "", "Made-up finding for the demo.", "2026-11-01")
        res.findings.append(score(f, a.exposure, a.criticality, "current", k, e))
    from intel.triage import sort_key

    res.findings.sort(key=sort_key)
    v = {x.name: x for x in vendors}
    mk = lambda lvl, src, org, date, desc: Disclosure(lvl, src, org, date, desc, "")  # noqa: E731
    for name, args in (("Bitwarden", ("state", "example-register", "Bitwarden Inc", dt.date(2026, 10, 12), "Example notice: made-up breach disclosure.")),
                       ("LastPass", ("federal", "example-register", "LogMeIn Inc", dt.date(2026, 9, 3), "Example notice: made-up disclosure about a past vendor."))):
        if name in v:
            res.disclosures.append((mk(*args), v[name]))
    res.source_status = [SourceResult("cisa-kev", "federal", "ok", "example data", 1), SourceResult("nvd-cve-2.0", "federal", "ok", "example data", 0),
                         SourceResult("example-register", "state", "ok", "example data", 2)]
    res.notes = ["Demo data: nothing here came from a feed."]
    meta = {"stack": "stack.example.yaml", "stack_kind": "example", "vendors": "vendors.example.yaml", "vendors_kind": "example", "sources": ["demo"]}
    intel_report.write_outputs(res, out, meta)


def _soar(state: Path) -> None:
    for inc_file in sorted(EXAMPLES.glob("*.json")):
        dec = EXAMPLES / f"{inc_file.stem}.decisions.yaml"
        if not dec.is_file():
            continue
        incident = Incident.from_dict(json.loads(inc_file.read_text(encoding="utf-8")))
        sim.simulate(incident, sim.Script.load(dec), state_dir=state, feedback_dir=state.parent / "feedback")


def _soc(src: Sources, root: Path) -> None:
    """Three scripted cases of the virtual security team, from the committed synthetic feed fixtures. No model, no network."""
    from soc.facts import FixtureClient
    from soc.paths import SocPaths
    from soc.service import Team
    team = Team(paths=SocPaths(root=root / "soc"), client=FixtureClient(REPO_ROOT / "soc" / "fixtures"), scripted=True, sources=src, catalog=[], playbooks=[])
    for cve in ("CVE-2025-90003", "CVE-2025-90002", "CVE-2025-90001"):
        team.run_source(cve)


def build_demo_context(seeds: tuple = (1, 2, 3)) -> Context:
    root = Path(tempfile.mkdtemp(prefix="dac-console-demo-"))
    src = Sources(repo=REPO_ROOT, sandbox_dir=root / "sandbox", reviews_dir=root / "reviews", rules_dir=REPO_ROOT / "detections",
                  registry_path=EXAMPLE_PATH, findings_dir=root / "findings", soc_dir=root / "soc")
    _sandbox(root, seeds)
    _detections(src)
    _rule_history(src)
    _reviews(src)
    _soc(src, root)
    _intel(root / "intel")
    _soar(root / "soar" / "state")
    _busy_queue(root)
    (root / "lineup.yaml").write_text(DEMO_LINEUP, encoding="utf-8")
    return Context(repo=REPO_ROOT, demo=True, src=src, intel_out=root / "intel", soar_dirs=[root / "soar" / "state"], build_dir=root / "build",
                   runbook_progress=root / "runbook.json", runbook_doc=REPO_ROOT / "docs" / "trial-runbook.md", demo_ollama=True,
                   lineup_path=root / "lineup.yaml", http=demo_http, nightops=DemoNightops(),
                   sysstats=DemoSysStats(), local_workers=("desktop",))
