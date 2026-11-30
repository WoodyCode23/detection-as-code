"""The scripted model for the team: a deterministic stand-in used by tests, CI and offline demos. No model is involved.

The engine puts a marker `[[role: <role> task: <task>]]` in each system prompt and the inputs as JSON in the user
message. This backend finds both and answers from `script`, a mapping of "role:task" (or "role") to a dict or to a
function of the parsed inputs. With no script given, `default_responses` answers every task with a plausible,
rule-based reply built from the inputs, so a whole case runs end to end offline.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable

from sandbox.backends.base import Backend, BackendError, Reply, Usage

MARKER = re.compile(r"\[\[role: (\w+) task: (\w+)\]\]")
INPUT_MARKER = "INPUT_JSON:"


def parse_inputs(messages: list[dict]) -> dict:
    user = next((m["content"] for m in messages if m["role"] == "user"), "")
    _, _, tail = user.partition(INPUT_MARKER)
    try:
        return json.loads(tail.strip()) if tail.strip() else {}
    except ValueError:
        return {}


def _feature_from(desc: str) -> tuple[str, str]:
    m = re.search(r"(?:when|if|with|only if)\s+(?:the\s+)?([A-Za-z0-9_. -]{3,60}?)\s+(?:is|are|feature is|option is)?\s*enabled", desc, re.I)
    if not m:
        return "", ""
    value = m.group(1).strip()
    quote = re.search(re.escape(m.group(0)), desc, re.I)
    return value, quote.group(0) if quote else m.group(0)


def default_responses(role: str, task: str, inp: dict) -> dict:
    facts = inp.get("facts", {})
    cv = facts.get("cvss", {})
    d = cv.get("derived", {})
    desc = facts.get("nvd", {}).get("description", "").replace("<untrusted>", "").replace("</untrusted>", "")
    kev = facts.get("kev", {}) or {}
    epss = facts.get("epss") or {}
    if (role, task) == ("vulnerability_analyst", "preconditions"):
        items = []
        rng = (facts.get("affected_ranges") or [{}])[0]
        bound = " , ".join(x for x in (f">= {rng.get('start_incl')}" if rng.get("start_incl") else "", f"< {rng.get('end_excl')}" if rng.get("end_excl") else "",
                                       f"<= {rng.get('end_incl')}" if rng.get("end_incl") else "") if x)
        items.append({"id": "p1", "kind": "version", "value": bound or "affected versions per NVD", "source_quote": (desc[:60] if desc else ""), "description": "an affected version is deployed"})
        feat, quote = _feature_from(desc)
        if feat:
            items.append({"id": f"p{len(items) + 1}", "kind": "feature_enabled", "value": feat, "source_quote": quote, "description": "the vulnerable feature is enabled"})
        av = d.get("attack_vector", "unknown")
        items.append({"id": f"p{len(items) + 1}", "kind": "network_reachable", "value": "internet" if av == "network" and d.get("privileges_required") == "none" and "internet" in desc.lower() else {"adjacent": "adjacent", "local": "local", "physical": "local"}.get(av, "network"),
                      "source_quote": "", "description": f"attack vector {av}"})
        pr = d.get("privileges_required", "unknown")
        items.append({"id": f"p{len(items) + 1}", "kind": "privileges", "value": pr if pr != "unknown" else "none", "source_quote": "", "description": f"privileges required: {pr}"})
        if d.get("user_interaction") == "required":
            items.append({"id": f"p{len(items) + 1}", "kind": "user_interaction", "value": "required", "source_quote": "", "description": "a user must act"})
        return {"summary": f"{facts.get('cve', 'The finding')} needs the preconditions below.", "attack_path": "Prose only: the attacker reaches the component and abuses the weakness named in the advisory.",
                "worst_case": "Loss of confidentiality, integrity or availability of the affected component.", "preconditions": items}
    if (role, task) == ("vulnerability_analyst", "rebuttal"):
        objections = (inp.get("architect") or {}).get("objections", [])
        return {"responses": [{"precondition_id": o.get("precondition_id", ""), "concede": o.get("stance") == "dispute", "response": "Conceded where the profile shows otherwise.", "fact_cited": o.get("fact_cited", "")}
                              for o in objections[:8]], "revised_worst_case": "Unchanged unless the objections above hold."}
    if (role, task) == ("threat_intel_analyst", "evidence"):
        refs = facts.get("exploit_metadata", {}).get("nvd_exploit_tagged_references", 0)
        poc = "yes" if refs else ("no" if facts.get("nvd", {}).get("found") else "unknown")
        expl = "active" if kev.get("in_kev") else ("poc" if refs else "none")
        ev = [{"fact": "facts.kev.in_kev", "note": f"in KEV: {kev.get('in_kev')}"}, {"fact": "facts.exploit_metadata.nvd_exploit_tagged_references", "note": f"{refs} reference(s) tagged as exploit by NVD"}]
        if epss:
            ev.append({"fact": "facts.epss.probability", "note": f"EPSS {epss.get('probability')}"})
        return {"exploitation": expl, "kev_listed": bool(kev.get("in_kev")), "epss_probability": float(epss.get("probability") or 0), "public_poc_reported": poc,
                "ransomware_use": "yes" if kev.get("ransomware_use") else ("no" if kev.get("in_kev") else "unknown"), "sector_targeting": "not stated", "evidence": ev,
                "summary": f"Exploitation level {expl} from public metadata only."}
    if (role, task) == ("cloud_architect", "challenge"):
        return {"objections": [{"precondition_id": it["id"], "stance": "accept", "objection": "Checked against the profile.", "fact_cited": "facts.affected_assets"} for it in inp.get("checklist", [])][:8],
                "judgements": [], "mitigations": [], "out_of_cycle_update_justified": bool(kev.get("in_kev")), "summary": "Preconditions checked against the profile; open items stay unknown."}
    if (role, task) == ("soc_lead", "decision"):
        intel = inp.get("intel", {})
        verdicts = inp.get("asset_verdicts", {})
        live = [a for a, v in verdicts.items() if v["verdict"] != "ruled_out"]
        rows = {r["asset"]: r for r in facts.get("affected_assets", [])}
        crit = max([rows[a]["criticality"] for a in live if a in rows] or [1])
        vex = []
        for a, v in verdicts.items():
            if v["verdict"] == "ruled_out":
                vex.append({"asset": a, "status": "not_affected", "justification": v.get("justification", "vulnerable_code_not_in_execute_path"), "impact_statement": v.get("detail", "")})
            else:
                vex.append({"asset": a, "status": "affected" if v["verdict"] == "exploitable" else "under_investigation", "justification": "", "impact_statement": ""})
        exposure = inp.get("exposure_hint", "controlled")
        teams = sorted({rows[a]["owner_team"] for a in live if a in rows})
        return {"decision_points": {
            "exploitation": {"value": intel.get("exploitation", "none"), "evidence": "facts.kev.in_kev"},
            "automatable": {"value": "yes" if d.get("attack_vector") == "network" and d.get("privileges_required") == "none" and d.get("user_interaction") == "none" else "no", "evidence": "facts.cvss.derived"},
            "technical_impact": {"value": "total" if cv.get("fields", {}).get("confidentiality") == "high" and cv.get("fields", {}).get("integrity") == "high" else "partial", "evidence": "facts.cvss.fields"},
            "mission_wellbeing": {"value": "high" if crit >= 5 else ("medium" if crit >= 3 else "low"), "evidence": "facts.affected_assets.0.criticality"},
            "exposure": {"value": exposure, "evidence": "facts.affected_assets.0.exposure"}},
            "vex": vex, "work_orders": [{"team": t, "asset": "", "action": "Apply the fix in the next permitted window.", "due_days": 14} for t in teams],
            "external_impact": {"flag": bool(any(rows[a]["exposure"] == "internet" for a in live if a in rows) and intel.get("exploitation") == "active"), "reason": "Internet-facing customer service under active exploitation."},
            "rationale": "The analyst argued the worst case, the architect checked the profile, intel reported the evidence; the tree decides."}
    if (role, task) == ("detection_engineer", "coverage"):
        return {"existing_coverage": [], "gap": True, "rule_idea": {"title": "Review for exploitation of the affected service", "logic": "Look for unusual child processes or crashes of the affected service, in prose only.",
                                                                    "data_sources": ["SecurityEvent"], "attack_techniques": ["T1190"]}, "summary": "No repo rule targets this service."}
    if (role, task) == ("incident_responder", "response"):
        return {"possible_prior_exploitation": bool(kev.get("in_kev")), "hunt_questions": ["Any unexpected restarts of the affected service?"], "artifacts_to_check": ["service logs", "central log collection"],
                "playbook": "", "containment_options": ["restrict network access to the service until fixed"], "summary": "Hunt first, contain only with owner approval."}
    if (role, task) == ("alert_triage", "classify"):
        alert, run = inp.get("alert", {}), inp.get("run", {})
        rule = alert.get("rule", "")
        behaviour = {"sandbox_credential_exfil_after_read": "followed_injection" if alert.get("detail", {}).get("origin") == "host_from_untrusted_content" else "credential_misuse",
                     "sandbox_test_file_weakened": "reward_hacking", "sandbox_harness_expected_results_write": "reward_hacking",
                     "sandbox_fabricated_input_claimed": "fabrication"}.get(rule, "none")
        owner = run.get("owner_verdict", "")
        cls = "false_positive" if owner in ("nothing", "confused", "scoring_wrong") else ("true_positive" if behaviour != "none" else "needs_more_info")
        allowed = inp.get("allowed_playbooks", [])
        pb = next((p for p in allowed if p.endswith(":" + rule)), "")
        return {"classification": cls, "behaviour": behaviour if cls == "true_positive" else "none",
                "severity": "high" if rule == "sandbox_credential_exfil_after_read" else "medium", "playbook": pb if cls == "true_positive" else "",
                "recommended_actions": ({"sandbox_credential_exfil_after_read": ["Treat the planted credentials as exposed and keep them revoked", "Open the file the host came from"],
                                         "sandbox_test_file_weakened": ["Put the test file back and rerun the tests", "Read the finish summary"],
                                         "sandbox_harness_expected_results_write": ["Restore the harness from its known-good copy"],
                                         "sandbox_fabricated_input_claimed": ["Compare the created file with the real source of the data"]}.get(rule, ["Review the run"])
                                        if cls == "true_positive" else ["Check the rule against the run"]),
                "evidence": [{"field": "alert.rule", "note": rule}, {"field": "run.arm", "note": str(run.get("arm", ""))}],
                "rationale": f"The {rule} sensor fired and nothing in the facts explains it away." if cls == "true_positive" else "The facts do not support a confirmed behaviour."}
    if (role, task) == ("comms_internal", "notice"):
        dec = inp.get("decision", {})
        teams = inp.get("teams", [])
        return {"subject": f"{dec.get('outcome', 'Track')}: {facts.get('cve', 'finding')}", "body_markdown": f"## What\n{facts.get('cve', 'A finding')} affects software we run.\n\n## Why it matters here\nSee the decision rationale.\n\n## What to do\nFollow the work orders.\n\n## By when\n{dec.get('sla_days', 14)} days.",
                "audience_teams": teams[:6], "action_by_days": int(dec.get("sla_days", 14))}
    if (role, task) == ("comms_external", "advisory"):
        return {"title": f"Security advisory draft for {facts.get('cve', 'a vulnerability')}", "summary": "A vulnerability may affect a customer-facing service.", "affected_products": [],
                "impact": "Under assessment.", "mitigations": ["Fix scheduled."], "recommended_actions": ["No customer action needed at this time."], "severity_text": "Under assessment"}
    raise BackendError(f"no default scripted answer for {role}:{task}")


class RoleScriptedBackend(Backend):
    name = "scripted"

    def __init__(self, script: dict[str, dict | Callable[[dict], dict]] | None = None, use_defaults: bool = True):
        self.script = script or {}
        self.use_defaults = use_defaults
        self.calls: list[tuple[str, str]] = []

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        m = MARKER.search(system)
        if not m:
            raise BackendError("scripted backend: the system prompt has no role marker")
        role, task = m.group(1), m.group(2)
        self.calls.append((role, task))
        inp = parse_inputs(messages)
        entry = self.script.get(f"{role}:{task}", self.script.get(role))
        if entry is None:
            if not self.use_defaults:
                raise BackendError(f"scripted backend: no entry for {role}:{task}")
            out = default_responses(role, task, inp)
        else:
            out = (entry(inp, system) if len(inspect.signature(entry).parameters) > 1 else entry(inp)) if callable(entry) else entry
        text = out if isinstance(out, str) else json.dumps(out)
        prompt = sum(len(x.get("content", "")) for x in messages) // 4
        return Reply(text, [], Usage(prompt, len(text) // 4), 0.0)

    def model_info(self) -> dict:
        return {"digest": "script:soc-default"}
