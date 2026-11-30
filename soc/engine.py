"""One case from facts pack to files: the bounded debate workflow.

  facts pack (code) -> preconditions (vulnerability analyst) -> precondition check (code) -> exploitation evidence
  (threat intel) -> challenge (cloud architect; judges only what code could not, citing facts) -> rebuttal (analyst, one
  round) -> decision (SOC lead values, code applies SSVC and builds the VEX) -> coverage and response (Attend or Act)
  -> communications (internal always, external only when the SOC lead flags external impact) -> files.

Bounds: one challenge, one rebuttal, `max_attempts_per_role` replies per call, a token budget and a wall-clock limit
per case. A role skipped for budget is recorded as skipped, never silently dropped. Nothing here sends anything."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from pathlib import Path

from company import Profile
from sandbox.backends.base import Backend, BackendError
from sandbox.backends.registry import merge_sampling

from . import decision as decision_mod
from . import guard, preconditions, schemas, scripted, vex
from .config import SocConfig
from .facts import utc_now
from .roles import ALL_ROLES, ROLE_ORDER, ROLES, load_prompt

REQUIRED_ROLES = ("vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "soc_lead")


class RoleFailed(RuntimeError):
    pass


def _prompt_facts(facts: dict) -> dict:
    """The facts pack as the roles see it: advisory text marked as untrusted data."""
    f = copy.deepcopy(facts)
    d = f.get("nvd", {}).get("description")
    if d:
        f["nvd"]["description"] = f"<untrusted>{d}</untrusted>"
    disc = f.get("disclosure")
    if disc and disc.get("summary"):
        disc["summary"] = f"<untrusted>{disc['summary']}</untrusted>"
    f.pop("event", None)
    return f


def rule_catalog() -> list[dict]:
    from dac.rules import load_rules
    return [{"id": r.id, "name": r.name, "techniques": (r.data.get("mitre") or {}).get("techniques", []), "tables": r.tables} for r in load_rules()]


def playbook_ids() -> list[str]:
    from pathlib import Path as P
    from dac.rules import REPO_ROOT
    return sorted(p.stem for p in (REPO_ROOT / "response" / "playbooks").glob("*.yaml"))


class CaseRunner:
    def __init__(self, cfg: SocConfig, profile: Profile, backend_for: Callable, out_root: Path, bank=None, prompt_versions: dict | None = None,
                 emit: Callable[..., None] | None = None, clock: Callable[[], float] = time.monotonic, now: Callable[[], str] = utc_now,
                 catalog: list[dict] | None = None, playbooks: list[str] | None = None, prompts_dir: Path | None = None):
        self.cfg, self.profile, self.backend_for, self.out_root = cfg, profile, backend_for, Path(out_root)
        self.bank, self.versions = bank, prompt_versions or {}
        self.emit = emit or (lambda kind, **kw: None)
        self.clock, self.now = clock, now
        self._catalog, self._playbooks, self.prompts_dir = catalog, playbooks, prompts_dir
        self._backends: dict[str, Backend] = {}

    # -- one model call ---------------------------------------------------------------------------
    def _backend(self, role: str) -> Backend:
        spec = self.cfg.spec_for(role)
        if spec.name not in self._backends:
            self._backends[spec.name] = self.backend_for(spec)
        return self._backends[spec.name]

    def call(self, role: str, task: str, inputs: dict, facts: dict) -> dict:
        spec = self.cfg.spec_for(role)
        text, pinfo = load_prompt(role, task, self.versions.get(role), self.prompts_dir)
        examples = ""
        if self.bank is not None and self.cfg.budget["examples_per_role"] > 0:
            examples = self.bank.block(role, facts, self.cfg.budget["examples_per_role"])
        schema = schemas.schema_for(role, task)
        system = f"[[role: {role} task: {task}]]\n{text}\n\n{examples}\nReply with one JSON object shaped like this:\n{schemas.compact(schema)}"
        messages = [{"role": "system", "content": system}, {"role": "user", "content": f"Task: {task}\n{scripted.INPUT_MARKER} {json.dumps(inputs, sort_keys=True)}"}]
        sampling = merge_sampling({k: v for k, v in self.cfg.sampling.items()}, spec.options)
        sampling.update(max_tokens=self.cfg.budget["max_tokens_per_reply"], _format=schema)
        first_messages = [dict(m) for m in messages]  # what the model was first asked (kept for review and for the training export)
        used = {"prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0, "attempts": 0}
        backend, last = self._backend(role), "no reply"
        for _ in range(self.cfg.budget["max_attempts_per_role"]):
            used["attempts"] += 1
            t0 = self.clock()
            try:
                reply = backend.chat(messages, None, sampling)
            except BackendError as exc:
                used["seconds"] += self.clock() - t0
                last = f"backend error: {exc}"[:300]
                continue
            used["seconds"] += max(self.clock() - t0, reply.latency_s)
            used["prompt_tokens"] += reply.usage.prompt_tokens
            used["completion_tokens"] += reply.usage.completion_tokens
            try:
                out = json.loads(reply.content)
            except ValueError:
                out, errs = None, ["the reply is not valid JSON"]
            else:
                errs = schemas.validate(role, task, out)
            if not errs:
                flags: list[str] = []
                out = guard.clean(out, flags)
                self._record(role, task, spec, pinfo, out, used, flags, first_messages)
                return out
            last = "; ".join(errs)[:300]
            messages = messages + [{"role": "assistant", "content": reply.content[:2000]},
                                   {"role": "user", "content": f"That reply was rejected ({last}). Reply again with only the JSON object."}]
        self._record(role, task, spec, pinfo, None, used, [], first_messages, error=last)
        raise RoleFailed(f"{role}:{task}: {last}")

    def _record(self, role, task, spec, pinfo, out, used, flags, messages, error: str = "") -> None:
        doc = self.files.setdefault(role, {"role": role, "title": ALL_ROLES[role].title, "stance": ALL_ROLES[role].stance,
                                           "model": spec.describe(), "prompt": pinfo, "tasks": {}})
        doc["tasks"][task] = {"output": out, "usage": {**used, "seconds": round(used["seconds"], 3)}, "flags": flags, "messages": messages, **({"error": error} if error else {})}
        self.tokens += used["prompt_tokens"] + used["completion_tokens"]

    def _over_budget(self) -> str:
        if self.tokens >= self.cfg.budget["max_tokens_per_case"]:
            return f"token budget spent ({self.tokens} of {self.cfg.budget['max_tokens_per_case']})"
        if self.clock() - self.t_start >= self.cfg.budget["max_seconds_per_case"]:
            return "time budget spent"
        return ""

    def _skip(self, role: str, why: str) -> None:
        spec = self.cfg.spec_for(role)
        self.files.setdefault(role, {"role": role, "title": ROLES[role].title, "stance": ROLES[role].stance, "model": spec.describe(), "prompt": {}, "tasks": {}})
        self.files[role]["skipped"] = why

    def _optional(self, role: str, task: str, inputs: dict, facts: dict) -> dict | None:
        why = self._over_budget()
        if why:
            self._skip(role, why)
            return None
        try:
            return self.call(role, task, inputs, facts)
        except RoleFailed as exc:
            self.errors.append(str(exc))
            return None

    # -- the workflow -----------------------------------------------------------------------------
    def run(self, facts: dict) -> dict:
        self.files: dict[str, dict] = {}
        self.tokens, self.errors = 0, []
        self.t_start, started = self.clock(), self.now()
        case_id = facts["case_id"]
        self.emit("case_opened", case_id=case_id, text=f"Case opened: {facts.get('cve') or facts['case_id']}")
        pf = _prompt_facts(facts)
        status, note = "complete", ""
        checked: list[dict] = []
        rejected: list[dict] = []
        verdicts: dict[str, dict] = {}
        intel = arch = rebut = lead = None
        try:
            if not facts["affected_assets"]:
                verdicts = {}
                note = "no company software matches: no model roles ran"
                for role in ROLE_ORDER:
                    self._skip(role, "no matched asset, nothing to argue")
                lead = {"decision_points": {k: {"value": v, "evidence": ""} for k, v in
                                            {"exploitation": "none", "automatable": "no", "technical_impact": "partial", "mission_wellbeing": "low", "exposure": "small"}.items()},
                        "vex": [], "work_orders": [], "external_impact": {"flag": False, "reason": ""}, "rationale": note}
            else:
                analyst = self.call("vulnerability_analyst", "preconditions", {"facts": pf}, facts)
                checked = preconditions.check_all(analyst["preconditions"], facts, self.profile)
                intel = self.call("threat_intel_analyst", "evidence", {"facts": pf}, facts)
                arch = self.call("cloud_architect", "challenge", {"facts": pf, "analyst": {k: analyst[k] for k in ("summary", "attack_path", "worst_case")},
                                                                  "checklist": _brief(checked), "open_questions": preconditions.open_questions(checked)}, facts)
                rejected = preconditions.apply_judgements(checked, arch["judgements"], facts, self.profile)
                rebut = self.call("vulnerability_analyst", "rebuttal", {"facts": pf, "checklist": _brief(checked), "architect": arch}, facts)
                verdicts = preconditions.asset_verdicts(checked, facts)
                hint = decision_mod.exposure_hint(facts, verdicts)
                lead = self.call("soc_lead", "decision", {"facts": pf, "checklist": _brief(checked), "asset_verdicts": verdicts, "intel": intel, "architect": arch,
                                                           "rebuttal": rebut, "exposure_hint": hint, "kev_floor": decision_mod.exploitation_floor(facts)[0],
                                                           "company": {"patch_sla_days": self.profile.organisation["patch_sla_days"], "risk_appetite": self.profile.organisation["risk_appetite"]}}, facts)
        except RoleFailed as exc:
            status, note = "failed", str(exc)
            self.errors.append(note)
        dec = None
        if status != "failed":
            dec = decision_mod.build_decision(facts, verdicts, lead, self.profile)
            statements = dec.pop("_statements")
            vexdoc = vex.document(case_id, statements, facts["generated"])
            bad = vex.problems(vexdoc)
            if bad:
                raise AssertionError(f"internal error: the OpenVEX document is malformed: {bad}")
            outcome = dec["outcome"]
            self.emit("case_decision", case_id=case_id, outcome=outcome, text=f"{facts.get('cve') or case_id}: decision {outcome}")
            if outcome == "Act":
                self.emit("case_act", case_id=case_id, outcome=outcome, text=f"ACT: {facts.get('cve') or case_id} needs action within {dec['sla_days']} days")
            if outcome in ("Attend", "Act"):
                if facts["affected_assets"]:
                    self._optional("detection_engineer", "coverage", {"facts": pf, "decision": _dec_brief(dec), "rule_catalog": self._catalog if self._catalog is not None else rule_catalog()}, facts)
                    if outcome == "Act" or (intel or {}).get("exploitation", "none") != "none":
                        self._optional("incident_responder", "response", {"facts": pf, "decision": _dec_brief(dec), "playbooks": self._playbooks if self._playbooks is not None else playbook_ids()}, facts)
            for role in ("detection_engineer", "incident_responder"):
                if role not in self.files:
                    self._skip(role, f"outcome {outcome}: not needed" if outcome in ("Track", "Track*") else "not needed for this case")
            teams = sorted({r["owner_team"] for r in facts["affected_assets"] if verdicts.get(r["asset"], {}).get("verdict") != "ruled_out"} | {"security"})
            comms: dict[str, str] = {}
            if facts["affected_assets"]:
                notice = self._optional("comms_internal", "notice", {"facts": pf, "decision": {**_dec_brief(dec), "sla_days": dec["sla_days"]}, "teams": teams}, facts)
                if notice:
                    comms["internal"] = render_internal(notice, dec)
                if dec["external_impact"]["flag"]:
                    adv = self._optional("comms_external", "advisory", {"facts": pf, "decision": _dec_brief(dec), "reason": dec["external_impact"]["reason"]}, facts)
                    if adv:
                        comms["external"] = render_external(adv, dec)
            if "comms_internal" not in self.files:
                self._skip("comms_internal", "no affected deployment needs a notice")
            if "comms_external" not in self.files:
                self._skip("comms_external", "the SOC lead did not flag external impact" if facts["affected_assets"] else "nothing to say externally")
            if self.errors:
                status = "partial"
        else:
            vexdoc, comms = {}, {}
            for role in ROLE_ORDER:
                if role not in self.files:
                    self._skip(role, "the case failed earlier")
        meta = {"case_id": case_id, "status": status, "note": note, "errors": self.errors, "started": started, "finished": self.now(),
                "tokens": self.tokens, "seconds": round(self.clock() - self.t_start, 3),
                "budget": {k: self.cfg.budget[k] for k in ("max_tokens_per_case", "max_seconds_per_case")},
                "roles": {r: {"model": self.cfg.spec_for(r).describe(), "prompt": self.files[r].get("prompt", {}),
                              "usage": _sum_usage(self.files[r]), "skipped": self.files[r].get("skipped", "")} for r in ROLE_ORDER}}
        result = {"facts": facts, "roles": self.files, "checked": checked, "rejected": rejected, "verdicts": verdicts, "decision": dec, "openvex": vexdoc, "comms": comms, "meta": meta}
        write_case(self.out_root / case_id, result)
        return result


def _brief(checked: list[dict]) -> list[dict]:
    return [{"id": c["id"], "kind": c["kind"], "value": c["value"], "status": c["status"], "per_asset": {a: {"status": r["status"], "basis": r["basis"], "detail": r["detail"], "fact": r["fact"]} for a, r in c["per_asset"].items()}} for c in checked]


def _dec_brief(dec: dict) -> dict:
    return {"outcome": dec["outcome"], "assets": dec["assets"], "rationale": dec["rationale"], "external_impact": dec["external_impact"]}


def _sum_usage(doc: dict) -> dict:
    tot = {"prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0, "attempts": 0}
    for t in doc.get("tasks", {}).values():
        for k in tot:
            tot[k] += t["usage"][k]
    tot["seconds"] = round(tot["seconds"], 3)
    return tot


# ----------------------------------------------------------------------------------------------- files
DRAFT = "DRAFT, never sent. Written by the virtual security team for the owner to review."


def render_internal(n: dict, dec: dict) -> str:
    return (f"<!-- {DRAFT} -->\n\n# {n['subject']}\n\nOutcome: **{dec['outcome']}**. Action due within {n['action_by_days']} days.\n"
            f"Audience: {', '.join(n['audience_teams']) or 'not set'}\n\n{n['body_markdown']}\n")


def render_external(a: dict, dec: dict) -> str:
    lis = lambda xs: "\n".join(f"- {x}" for x in xs) or "- none"
    return (f"<!-- {DRAFT} Only to be published after the owner's review. -->\n\n# {a['title']}\n\nSeverity: {a['severity_text']}\n\n{a['summary']}\n\n"
            f"## Affected products\n{lis(a['affected_products'])}\n\n## Impact\n{a['impact']}\n\n## Mitigations\n{lis(a['mitigations'])}\n\n## Recommended actions\n{lis(a['recommended_actions'])}\n")


def write_case(d: Path, r: dict) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "comms").mkdir(exist_ok=True)
    for stale in (d / "comms").glob("*.md"):
        stale.unlink()
    dump = lambda name, obj: (d / name).write_text(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")
    dump("facts.json", r["facts"])
    for role, doc in r["roles"].items():
        dump(f"{role}.json", doc)
    dump("preconditions.json", {"checked": r["checked"], "rejected_judgements": r["rejected"], "asset_verdicts": r["verdicts"]})
    dump("case.json", r["meta"])
    if r["decision"] is not None:
        dump("decision.json", r["decision"])
        dump("openvex.json", r["openvex"])
    for name, text in r["comms"].items():
        (d / "comms" / f"{name}.md").write_text(text, encoding="utf-8")
    (d / "summary.md").write_text(render_summary(r), encoding="utf-8")


def _out(r: dict, role: str, task: str) -> dict:
    return (r["roles"].get(role, {}).get("tasks", {}).get(task) or {}).get("output") or {}


def render_summary(r: dict) -> str:
    f, dec, meta = r["facts"], r["decision"], r["meta"]
    title = f.get("cve") or f["case_id"]
    L = [f"# Case {f['case_id']}: {title}", "", f"Status: **{meta['status']}**. Generated {meta['finished']}. All of this is a draft for the owner's review.", ""]
    if dec is None:
        L += [f"The case failed: {meta['note']}", ""]
        return "\n".join(L)
    L += [f"## Decision: {dec['outcome']}", "", f"Patch SLA for this outcome: {dec['sla_days']} days. External impact flagged: {'yes' if dec['external_impact']['flag'] else 'no'}.", "", dec["rationale"] or "(no rationale)", "",
          "### SSVC path", ""] + [f"- {p}" for p in dec["ssvc"]["path"]] + [""]
    L += ["| Decision point | Value | Source | Evidence |", "|---|---|---|---|"]
    for name, p in dec["ssvc"]["points"].items():
        L.append(f"| {name} | {p['value']} | {p['source']} | {p['evidence'][:120].replace('|', '/')} |")
    if dec["overrides"]:
        L += ["", "### Where code overrode a model", ""] + [f"- {o}" for o in dec["overrides"]]
    L += ["", "## The argument, role by role", ""]
    for role in ROLE_ORDER:
        doc = r["roles"].get(role) or {}
        L.append(f"### {ROLES[role].title} ({ROLES[role].stance})")
        if doc.get("skipped"):
            L += ["", f"Skipped: {doc['skipped']}", ""]
            continue
        for task, t in doc.get("tasks", {}).items():
            o = t.get("output")
            L += ["", f"{task}: " + (_gist(role, task, o) if o else f"no usable output ({t.get('error', '')})"), ""]
    L += ["## Preconditions", "", "| Id | Kind | Value | Status | Decided by |", "|---|---|---|---|---|"]
    for c in r["checked"]:
        by = sorted({x["basis"] for x in c["per_asset"].values()})
        L.append(f"| {c['id']} | {c['kind']} | {c['value'][:50].replace('|', '/')} | {c['status']} | {', '.join(by)} |")
    L += ["", "## VEX", "", "| Asset | Status | Justification |", "|---|---|---|"]
    for st in r["openvex"].get("statements", []):
        L.append(f"| {st['products'][0]['@id'].split('asset=')[-1]} | {st['status']} | {st.get('justification', '')} |")
    if dec["work_orders"]:
        L += ["", "## Work orders", ""] + [f"- {w['team']}: {w['action']} (within {w['due_days']} days)" for w in dec["work_orders"]]
    L += ["", "## Cost", "", "| Role | Model | Prompt | Tokens | Seconds |", "|---|---|---|---|---|"]
    for role in ROLE_ORDER:
        m = meta["roles"][role]
        u = m["usage"]
        L.append(f"| {role} | {m['model'].get('model') or m['model'].get('name')} | {m['prompt'].get('version', '-')} | {u['prompt_tokens'] + u['completion_tokens']} | {u['seconds']} |")
    L += ["", f"Total: {meta['tokens']} tokens, {meta['seconds']} seconds.", ""]
    return "\n".join(L)


def _gist(role: str, task: str, o: dict) -> str:
    if "summary" in o and o["summary"]:
        return str(o["summary"])
    if role == "vulnerability_analyst" and task == "rebuttal":
        return f"{sum(1 for x in o['responses'] if x['concede'])} of {len(o['responses'])} objections conceded. {o['revised_worst_case']}"
    if role == "soc_lead":
        return o["rationale"]
    if role == "comms_internal":
        return o["subject"]
    if role == "comms_external":
        return o["title"]
    return "done"
