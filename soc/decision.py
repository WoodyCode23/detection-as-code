"""The SOC lead's decision, made reproducible: the model supplies decision-point values with evidence, code applies the
CISA SSVC tree, fixes what code can fix (KEV floors exploitation, the profile fixes exposure) and builds the VEX statements.

Overrides are never silent: every change code makes to a model's value is listed in decision["overrides"]."""

from __future__ import annotations

from company import Profile

from . import citations, ssvc, vex


def exposure_hint(facts: dict, verdicts: dict[str, dict]) -> str:
    """small / controlled / open from the profile, for the assets that are not ruled out."""
    live = [r for r in facts.get("affected_assets", []) if verdicts.get(r["asset"], {}).get("verdict") != "ruled_out"]
    if not live:
        return "small"
    if any(r["exposure"] == "internet" for r in live):
        return "open"
    return "controlled"


def exploitation_floor(facts: dict) -> tuple[str, str]:
    if (facts.get("kev") or {}).get("in_kev"):
        return "active", "facts.kev.in_kev"
    if (facts.get("exploit_metadata") or {}).get("nvd_exploit_tagged_references", 0) > 0:
        return "poc", "facts.exploit_metadata.nvd_exploit_tagged_references"
    return "none", ""


_RANK = {"none": 0, "poc": 1, "active": 2}


def build_decision(facts: dict, verdicts: dict[str, dict], lead: dict, profile: Profile) -> dict:
    overrides: list[str] = []
    live = [a for a, v in verdicts.items() if v["verdict"] != "ruled_out"]
    points: dict[str, dict] = {}
    dp = lead.get("decision_points", {})
    for name in ("exploitation", "automatable", "technical_impact", "mission_wellbeing", "exposure"):
        entry = dp.get(name) or {}
        value, evidence = entry.get("value"), str(entry.get("evidence", "")).strip()
        ref = evidence.split()[0].rstrip(",;:.") if evidence else ""
        found, _ = citations.resolve(ref, facts, profile) if ref else (False, None)
        points[name] = {"value": value, "model_value": value, "evidence": evidence, "evidence_resolved": found, "source": "model"}
    floor, floor_fact = exploitation_floor(facts)
    if _RANK[floor] > _RANK.get(points["exploitation"]["value"], 0):
        overrides.append(f"exploitation raised from {points['exploitation']['value']} to {floor} by code ({floor_fact})")
        points["exploitation"].update(value=floor, evidence=f"{floor_fact} (code floor); model said: {points['exploitation']['evidence']}", evidence_resolved=True, source="code")
    hint = exposure_hint(facts, verdicts)
    if points["exposure"]["value"] != hint:
        overrides.append(f"exposure set to {hint} by code from the company profile (model said {points['exposure']['value']})")
        points["exposure"].update(value=hint, evidence="company profile: zones and asset exposure of the assets not ruled out", evidence_resolved=True, source="code")
    applicable = bool(live)
    if applicable:
        res = ssvc.decide(points["exploitation"]["value"], points["automatable"]["value"], points["technical_impact"]["value"],
                          points["mission_wellbeing"]["value"], points["exposure"]["value"])
        outcome, path = res.outcome, res.path
    else:
        outcome, path = "Track", ["no affected deployment is left after the precondition checks: nothing to patch, so Track"]
        overrides.append("outcome fixed at Track by code: every matched product is ruled out (or none matched)")
    # VEX: one statement per matched product
    ts = facts["generated"]
    statements: list[dict] = []
    lead_vex = {v["asset"]: v for v in lead.get("vex", []) if isinstance(v, dict)}
    cve = facts.get("cve") or facts["case_id"]
    for row in facts.get("affected_assets", []):
        a, sw = row["asset"], row["software"]
        pid = vex.product_id(sw["vendor"], sw["product"], sw["version"], a)
        v = verdicts[a]
        if v["verdict"] == "ruled_out":
            statements.append(vex.statement(cve, pid, "not_affected", ts, v["justification"], v.get("detail", "")))
            if lead_vex.get(a, {}).get("status") not in (None, "not_affected"):
                overrides.append(f"{a}: VEX not_affected set by code ({v['kind']} precondition not met; model said {lead_vex[a]['status']})")
        elif v["verdict"] == "exploitable":
            statements.append(vex.statement(cve, pid, "affected", ts, action=f"Apply the vendor fix within {profile.sla_days(outcome)} days ({outcome})."))
            if lead_vex.get(a, {}).get("status") not in (None, "affected"):
                overrides.append(f"{a}: VEX affected set by code (every precondition met; model said {lead_vex[a]['status']})")
        else:
            said = lead_vex.get(a, {}).get("status")
            status = "affected" if said == "affected" else "under_investigation"
            if said == "not_affected":
                overrides.append(f"{a}: VEX not_affected refused: preconditions {', '.join(v['unknown_items'])} are still unknown")
            statements.append(vex.statement(cve, pid, status, ts, action=f"Apply the vendor fix within {profile.sla_days(outcome)} days ({outcome})." if status == "affected" else ""))
    if not facts.get("affected_assets"):
        statements.append(vex.statement(cve, "pkg:generic/corranmoor/estate", "not_affected", ts, "component_not_present", "No software in the company profile matches the affected products."))
    # work orders
    sla = profile.sla_days(outcome)
    teams = {t["id"] for t in profile.data["teams"]}
    orders = []
    for w in lead.get("work_orders", []):
        if w.get("team") in teams and (not w.get("asset") or w["asset"] in verdicts):
            orders.append({"team": w["team"], "asset": w.get("asset", ""), "action": w.get("action", ""), "due_days": max(1, min(int(w.get("due_days") or sla), sla))})
    if applicable and outcome in ("Attend", "Act") and not orders:
        for t in sorted({r["owner_team"] for r in facts["affected_assets"] if r["asset"] in live}):
            orders.append({"team": t, "asset": "", "action": f"Apply the vendor fix for {cve}.", "due_days": sla})
    ext = lead.get("external_impact") or {}
    external = bool(ext.get("flag")) and applicable
    if ext.get("flag") and not applicable:
        overrides.append("external communication refused: no affected deployment is left")
    return {"case_id": facts["case_id"], "cve": facts.get("cve", ""), "outcome": outcome, "sla_days": sla, "ssvc": {"applicable": applicable, "points": points, "path": path},
            "assets": {a: {"verdict": v["verdict"], **({"justification": v["justification"], "by": v["by"]} if v["verdict"] == "ruled_out" else {})} for a, v in verdicts.items()},
            "work_orders": orders, "external_impact": {"flag": external, "reason": str(ext.get("reason", ""))}, "rationale": str(lead.get("rationale", "")),
            "overrides": overrides, "_statements": statements}
