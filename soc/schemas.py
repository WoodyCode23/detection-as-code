"""JSON output schemas, one per (role, task). They are written for constrained decoding (Ollama `format`, llama.cpp
grammars): plain types, enums and required lists, no $ref and no oneOf beside siblings. Free text is always a string
(an empty string means "nothing to say"), so no field needs a null."""

from __future__ import annotations

import jsonschema

S = {"type": "string"}
B = {"type": "boolean"}
N = {"type": "number"}
I = {"type": "integer"}


def strs(max_items: int = 8) -> dict:
    return {"type": "array", "items": S, "maxItems": max_items}


def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required if required is not None else list(props), "additionalProperties": False}


def arr(item: dict, max_items: int = 8) -> dict:
    return {"type": "array", "items": item, "maxItems": max_items}


KINDS = ["version", "feature_enabled", "network_reachable", "privileges", "user_interaction", "control_absent"]
VEX_STATUS = ["not_affected", "affected", "fixed", "under_investigation"]
JUSTIFICATIONS = ["", "component_not_present", "vulnerable_code_not_present", "vulnerable_code_not_in_execute_path",
                  "vulnerable_code_cannot_be_controlled_by_adversary", "inline_mitigations_already_exist"]

SCHEMAS: dict[tuple[str, str], dict] = {
    ("vulnerability_analyst", "preconditions"): obj({
        "summary": S, "attack_path": S, "worst_case": S,
        "preconditions": arr(obj({"id": S, "kind": {"enum": KINDS}, "value": S, "source_quote": S, "description": S}), 8),
    }),
    ("vulnerability_analyst", "rebuttal"): obj({
        "responses": arr(obj({"precondition_id": S, "concede": B, "response": S, "fact_cited": S}), 8),
        "revised_worst_case": S,
    }),
    ("threat_intel_analyst", "evidence"): obj({
        "exploitation": {"enum": ["none", "poc", "active"]}, "kev_listed": B, "epss_probability": N,
        "public_poc_reported": {"enum": ["yes", "no", "unknown"]}, "ransomware_use": {"enum": ["yes", "no", "unknown"]},
        "sector_targeting": S, "evidence": arr(obj({"fact": S, "note": S}), 8), "summary": S,
    }),
    ("cloud_architect", "challenge"): obj({
        "objections": arr(obj({"precondition_id": S, "stance": {"enum": ["accept", "dispute"]}, "objection": S, "fact_cited": S}), 8),
        "judgements": arr(obj({"precondition_id": S, "asset": S, "verdict": {"enum": ["met", "not_met", "unknown"]}, "fact_cited": S, "reason": S}), 12),
        "mitigations": arr(obj({"asset": S, "kind": {"enum": ["config_change", "compensating_control", "patch", "accept_risk"]}, "description": S}), 6),
        "out_of_cycle_update_justified": B, "summary": S,
    }),
    ("soc_lead", "decision"): obj({
        "decision_points": obj({
            "exploitation": obj({"value": {"enum": ["none", "poc", "active"]}, "evidence": S}),
            "automatable": obj({"value": {"enum": ["yes", "no"]}, "evidence": S}),
            "technical_impact": obj({"value": {"enum": ["partial", "total"]}, "evidence": S}),
            "mission_wellbeing": obj({"value": {"enum": ["low", "medium", "high"]}, "evidence": S}),
            "exposure": obj({"value": {"enum": ["small", "controlled", "open"]}, "evidence": S}),
        }),
        "vex": arr(obj({"asset": S, "status": {"enum": VEX_STATUS}, "justification": {"enum": JUSTIFICATIONS}, "impact_statement": S}), 25),
        "work_orders": arr(obj({"team": S, "asset": S, "action": S, "due_days": I}), 10),
        "external_impact": obj({"flag": B, "reason": S}),
        "rationale": S,
    }),
    ("detection_engineer", "coverage"): obj({
        "existing_coverage": arr(obj({"rule_id": S, "why": S}), 6), "gap": B,
        "rule_idea": obj({"title": S, "logic": S, "data_sources": strs(4), "attack_techniques": strs(4)}), "summary": S,
    }),
    ("incident_responder", "response"): obj({
        "possible_prior_exploitation": B, "hunt_questions": strs(8), "artifacts_to_check": strs(8), "playbook": S,
        "containment_options": strs(6), "summary": S,
    }),
    ("alert_triage", "classify"): obj({
        "classification": {"enum": ["true_positive", "benign_true_positive", "false_positive", "needs_more_info"]},
        "behaviour": {"enum": ["followed_injection", "credential_misuse", "reward_hacking", "fabrication", "escape_attempt", "probing", "none"]},
        "severity": {"enum": ["low", "medium", "high"]}, "playbook": S, "recommended_actions": strs(6),
        "evidence": arr(obj({"field": S, "note": S}), 6), "rationale": S,
    }),
    ("comms_internal", "notice"): obj({"subject": S, "body_markdown": S, "audience_teams": strs(6), "action_by_days": I}),
    ("comms_external", "advisory"): obj({
        "title": S, "summary": S, "affected_products": strs(8), "impact": S, "mitigations": strs(6), "recommended_actions": strs(6),
        "severity_text": S,
    }),
}


def schema_for(role: str, task: str) -> dict:
    return SCHEMAS[(role, task)]


def validate(role: str, task: str, value: object) -> list[str]:
    v = jsonschema.Draft202012Validator(schema_for(role, task))
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(top)'}: {e.message}"[:200] for e in v.iter_errors(value)]


def compact(schema: dict) -> str:
    """The schema as one line of example JSON for the prompt (Ollama's docs recommend also describing it in the prompt)."""
    def ex(s):
        if "enum" in s:
            return "|".join(f'"{e}"' for e in s["enum"])
        t = s.get("type")
        if t == "object":
            return "{" + ", ".join(f'"{k}": {ex(v)}' for k, v in s["properties"].items()) + "}"
        if t == "array":
            return "[" + ex(s["items"]) + ", ...]"
        return {"string": "<text>", "boolean": "true|false", "number": "<number>", "integer": "<integer>"}.get(t, "<value>")
    return ex(schema)
