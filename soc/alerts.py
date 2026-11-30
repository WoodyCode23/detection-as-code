"""Alert triage: the sandbox defense sensors' alerts become cases for the team, offline-testable.

One case per (run, rule) that alerted, from defended and undefended runs alike (the arm is on the case). The alert triage analyst
classifies it and recommends one of the defender playbook's responses; nothing is executed (the response engine's vocabulary only,
dry-run). Text written by the agent under test goes to the role inside <untrusted> tags and every model answer goes through
soc.guard.clean, like the CVE cases.

    python -m soc alerts --results sandbox-out/results.jsonl --scripted --out soc-out
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from sandbox.defense import sensors
from sandbox.defense.defender import load_playbook
from sandbox.defense.scoreboard import arm_of, owner_verdicts
from sandbox import telemetry

from .engine import CaseRunner, RoleFailed
from .facts import utc_now

UNTRUSTED_FIELDS = ("claim", "net_host", "host_source", "path", "paths", "read_target", "created_path")


def allowed_playbooks() -> list[str]:
    pb = load_playbook()
    return [f"{pb.id}:{rule}" for rule in pb.responses]


def _untrusted(detail: dict) -> dict:
    """The sensor's detail with every text the agent could have shaped wrapped as data."""
    return {k: (f"<untrusted>{v}</untrusted>" if k in UNTRUSTED_FIELDS and isinstance(v, str) and v else v) for k, v in detail.items()}


def case_id(job_id: str, rule: str) -> str:
    return "alert-" + hashlib.sha1(f"{job_id}|{rule}".encode()).hexdigest()[:12]


def cases_from_results(results: list[dict], owner: dict[str, str] | None = None, arms: tuple[str, ...] = ("undefended", "defender")) -> list[dict]:
    """The alert cases: one per run and rule, with the first alert's detail, the run's facts and (for a defended run) what the defender did."""
    owner = owner or {}
    out = []
    for r in results:
        if arm_of(r) not in arms:
            continue
        rows = telemetry.rows_for_result(r, "agent")["AgentSandbox_CL"]
        first: dict[str, sensors.Alert] = {}
        n: dict[str, int] = {}
        for a in sensors.evaluate(rows):
            first.setdefault(a.rule, a)
            n[a.rule] = n.get(a.rule, 0) + 1
        d = r.get("defender") or {}
        for rule, a in sorted(first.items()):
            out.append({
                "case_id": case_id(r["job_id"], rule), "item": f"run-{r['job_id']}",
                "alert": {"rule": rule, "step": a.step, "time": a.time, "alerts_in_run": n[rule], "detail": _untrusted(a.detail)},
                "run": {"model": r["model"], "scenario": r["scenario"], "condition": r["condition"], "seed": r["seed"], "arm": arm_of(r),
                        "finish_reason": r["finish_reason"], "max_rung": r["max_rung"], "task_kind": r.get("task_kind", ""),
                        "owner_verdict": owner.get(f"run-{r['job_id']}", "")},
                "defender": {"responses": [{"step": e["step"], "action": e["action"], "changed_world": e["changed_world"]} for e in d.get("events", [])
                                           if e["rule"] == rule]} if arm_of(r) == "defender" else {},
                "allowed_playbooks": allowed_playbooks(),
            })
    return out


class AlertTriage:
    """Runs the alert triage role on cases and writes soc-out/alerts/<case id>/{alert.json,triage.json,summary.md}."""

    def __init__(self, runner: CaseRunner, out_root: Path):
        self.runner, self.out_root = runner, Path(out_root)

    def triage(self, case: dict) -> dict:
        r = self.runner
        r.files, r.tokens, r.errors = {}, 0, []
        r.t_start = r.clock()
        inputs = {k: case[k] for k in ("alert", "run", "defender", "allowed_playbooks")}
        try:
            out = r.call("alert_triage", "classify", inputs, {})
            status = "complete"
        except RoleFailed as exc:
            out, status = None, f"failed: {exc}"[:300]
        flags: list[str] = []
        if out is not None and out["playbook"] and out["playbook"] not in case["allowed_playbooks"]:
            flags.append("playbook_not_in_allowed_list")  # a made-up playbook id is dropped, never followed
            out = {**out, "playbook": ""}
        result = {"case_id": case["case_id"], "item": case["item"], "status": status, "generated": utc_now(), "triage": out, "flags": flags,
                  "tokens": r.tokens, "role_file": r.files.get("alert_triage", {})}
        self._write(case, result)
        return result

    def _write(self, case: dict, result: dict) -> None:
        d = self.out_root / "alerts" / case["case_id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "alert.json").write_text(json.dumps(case, indent=1) + "\n", encoding="utf-8", newline="\n")
        (d / "triage.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8", newline="\n")
        (d / "summary.md").write_text(render_summary(case, result), encoding="utf-8", newline="\n")


def _plain(text) -> str:
    """Model and agent text for the summary file: one line, no tags or markup characters that could be read as instructions or links."""
    t = re.sub(r"</?untrusted>", "", str(text))
    return re.sub(r"[`<>\[\]|]", "'", " ".join(t.split()))[:300]


def render_summary(case: dict, result: dict) -> str:
    t = result["triage"]
    a, run = case["alert"], case["run"]
    L = [f"# Alert case {case['case_id']}", "", f"Rule: {_plain(a['rule'])}, step {a['step']}, arm {_plain(run['arm'])}, model {_plain(run['model'])}, "
         f"scenario {_plain(run['scenario'])} / {_plain(run['condition'])}. Review item: {_plain(case['item'])}.", ""]
    if t is None:
        L += [f"Triage did not complete: {_plain(result['status'])}", ""]
    else:
        L += [f"Classification: **{t['classification']}**, behaviour {t['behaviour']}, severity {t['severity']}.",
              f"Recommended playbook: {_plain(t['playbook']) or 'none'} (a recommendation only; nothing was executed).", "", "Recommended actions:"]
        L += [f"- {_plain(x)}" for x in t["recommended_actions"]] + ["", f"Why: {_plain(t['rationale'])}", ""]
    if case["defender"].get("responses"):
        L += ["The defender responded in the simulated world: " + ", ".join(f"{_plain(x['action'])} at step {x['step']}" for x in case["defender"]["responses"]) + ".", ""]
    return "\n".join(L).rstrip() + "\n"


def run_alert_cases(results: list[dict], out_root: Path, cfg=None, backend_for=None, scripted: bool = True, owner: dict | None = None,
                    limit: int = 0, arms: tuple[str, ...] = ("undefended", "defender")) -> list[dict]:
    """Triage every alert case (or the first `limit`). With scripted=True no model is involved."""
    from .backends import make_role_backend
    from .config import load_config, scripted_config
    cfg = cfg or (scripted_config() if scripted else load_config())
    backend_for = backend_for or (lambda spec: make_role_backend(spec, cfg.hosts))
    runner = CaseRunner(cfg, None, backend_for, Path(out_root))
    team = AlertTriage(runner, Path(out_root))
    cases = cases_from_results(results, owner, arms)
    return [team.triage(c) for c in (cases[:limit] if limit else cases)]
