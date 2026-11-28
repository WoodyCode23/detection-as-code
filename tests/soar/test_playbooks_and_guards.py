"""Playbook validation and selection, rate limit, and the approver/token unit behaviour."""

from __future__ import annotations

import copy
import json
from datetime import timedelta

import pytest
import yaml

from soar.config import Config, Policy
from soar.decisions import ApproverDirectory, SigningKeyError, TokenSigner
from soar.guards import action_allowed
from soar.model import Incident, entities_from_rows
from soar.playbooks import load_playbooks, select, validate_playbook, validate_set
from soar.store import AWAITING_DECISION, HELD, VERIFYING

from harness import EXAMPLES, KEY, PLAYBOOKS, load_incident


def base() -> dict:
    return copy.deepcopy(yaml.safe_load((PLAYBOOKS / "credential-access-endpoint.yaml").read_text(encoding="utf-8")))


def test_shipped_playbooks_are_valid_and_complete():
    pbs = load_playbooks(PLAYBOOKS)
    assert {p.id for p in pbs} == {
        "credential-access-endpoint", "ai-agent-mcp", "identity-account-compromise",
        "cloud-privilege-change", "linux-ssh-bruteforce", "default"}
    assert validate_set(pbs) == []


def test_on_timeout_contain_requires_high_severity_match():
    pb = base()
    assert validate_playbook(pb) == []
    for match in ({"rule_ids": pb["match"]["rule_ids"]},                    # no severity at all
                  {**pb["match"], "severity": ["High", "Medium"]},          # not restricted to High
                  {**pb["match"], "severity": ["Medium"]},
                  {**pb["match"], "priority": ["P2"]}):
        bad = copy.deepcopy(pb)
        bad["match"] = match
        errors = validate_playbook(bad)
        assert any("on_timeout: contain is only allowed" in e for e in errors), match
    ok = copy.deepcopy(pb)
    ok["match"] = {**pb["match"], "severity": None}
    del ok["match"]["severity"]
    ok["match"]["priority"] = ["P1"]
    assert validate_playbook(ok) == []


def test_on_timeout_contain_needs_a_contain_decision():
    pb = base()
    del pb["decisions"]["contain"]
    assert any("needs a contain decision" in e for e in validate_playbook(pb))


@pytest.mark.parametrize("decision", ["monitor", "false_positive", "benign_true_positive"])
def test_only_contain_may_run_containment_actions(decision):
    pb = base()
    pb["decisions"][decision]["actions"] = [{"defender.isolate_machine": {"entity": "Host"}}]
    assert any("is not allowed for the" in e for e in validate_playbook(pb))


def test_stage_one_may_only_run_safe_actions():
    pb = base()
    pb["automated"].append("entra.disable_user")
    assert any("stage 1 may only run safe actions" in e for e in validate_playbook(pb))


@pytest.mark.parametrize("mutate,expect", [
    (lambda p: p["automated"].append("nope.nothing"), "unknown action"),
    (lambda p: p["automated"].append({"sentinel.tag": {"tags": ["x"], "bogus": 1}}), "no parameter"),
    (lambda p: p["decisions"]["contain"]["actions"].append({"defender.isolate_machine": {"entity": "Account"}}), "works on Host"),
    (lambda p: p["decisions"]["contain"].update(actions=["sentinel.comment"]), "at least one containment action"),
    (lambda p: p["escalation"]["tiers"][0].update(sla="15 minutes"), "does not match"),
    (lambda p: p["escalation"]["tiers"].append(dict(p["escalation"]["tiers"][0])), "tier names must be unique"),
    (lambda p: p["decisions"]["false_positive"].update(close_as="TruePositive"), "is not one of"),
    (lambda p: p["decisions"]["benign_true_positive"].update(suppression_max="P365D"), "may not exceed"),
    (lambda p: p.update(unexpected=1), "Additional properties"),
])
def test_playbook_validation_errors(mutate, expect):
    pb = base()
    mutate(pb)
    assert any(expect in e for e in validate_playbook(pb)), validate_playbook(pb)


def test_default_playbook_is_required_and_must_be_unconditional():
    pbs = [p for p in load_playbooks(PLAYBOOKS, validate=False) if p.id != "default"]
    assert any("default" in e for e in validate_set(pbs))
    d = yaml.safe_load((PLAYBOOKS / "default.yaml").read_text(encoding="utf-8"))
    d["match"] = {"severity": ["High"]}
    assert any("empty match" in e for e in validate_playbook(d))


@pytest.mark.parametrize("example,playbook", [
    ("lsass_critical_host", "credential-access-endpoint"),
    ("agent_credential_access", "credential-access-endpoint"),
    ("mcp_unapproved_server", "ai-agent-mcp"),
    ("identity_signin_anomaly", "identity-account-compromise"),
    ("cloud_role_assignment", "cloud-privilege-change"),
    ("ssh_bruteforce", "linux-ssh-bruteforce"),
])
def test_every_example_selects_its_playbook(example, playbook):
    assert select(load_incident(example), load_playbooks(PLAYBOOKS)).id == playbook


def test_selection_order_rule_then_tactic_then_severity_then_default():
    pbs = load_playbooks(PLAYBOOKS)
    inc = load_incident("lsass_critical_host")
    assert select(inc, pbs).id == "credential-access-endpoint"            # rule id
    inc.severity = "Medium"                                               # rule playbook needs High: falls to tactic
    assert select(inc, pbs).id == "identity-account-compromise"
    inc.entities = [e for e in inc.entities if e.type != "Account"]       # no account: tactic playbooks no longer fit
    assert select(inc, pbs).id == "default"
    extra = yaml.safe_load((PLAYBOOKS / "default.yaml").read_text(encoding="utf-8"))
    extra.update(id="sev-high-only", match={"severity": ["High"]})
    from soar.playbooks import Playbook
    inc.severity = "High"
    inc.rule_ids = []
    assert select(inc, pbs + [Playbook(None, extra)]).id == "sev-high-only"   # severity beats default


def test_incident_from_sentinel_arm_shape():
    arm = {
        "name": "0b8f6e2a-0000-4000-8000-000000000001",
        "properties": {
            "incidentNumber": 77, "title": "T", "severity": "High", "status": "New",
            "relatedAnalyticRuleIds": ["/subscriptions/s/resourceGroups/r/providers/Microsoft.OperationalInsights/workspaces/w/providers/Microsoft.SecurityInsights/alertRules/4fe7134f-ab7b-4e05-9990-90765803c995"],
            "additionalData": {"tactics": ["CredentialAccess"]}, "labels": [{"labelName": "x", "labelType": "User"}],
        },
        "entities": [{"kind": "Host", "properties": {"hostName": "LAB-WIN11"}},
                     {"kind": "Account", "properties": {"accountName": "labuser", "ntDomain": "LAB"}},
                     {"kind": "Ip", "properties": {"address": "203.0.113.5"}}],
    }
    inc = Incident.from_dict(arm)
    assert (inc.number, inc.severity, inc.priority, inc.tags) == (77, "High", "P1", ["x"])
    assert inc.rule_ids == ["4fe7134f-ab7b-4e05-9990-90765803c995"] and inc.tactics == ["CredentialAccess"]
    assert [(e.type, e.label) for e in inc.entities] == [("Host", "LAB-WIN11"), ("Account", "LAB\\labuser"), ("IP", "203.0.113.5")]


def test_entities_from_rows_dedupes_and_skips_empty():
    mappings = [{"entity_type": "Host", "field_mappings": [{"identifier": "HostName", "column": "Computer"}]},
                {"entity_type": "Account", "field_mappings": [{"identifier": "Name", "column": "U"}, {"identifier": "NTDomain", "column": "D"}]}]
    ents = entities_from_rows(mappings, [{"Computer": "A", "U": "x", "D": "LAB"}, {"Computer": "A", "U": "", "D": ""}])
    assert [(e.type, e.label) for e in ents] == [("Host", "A"), ("Account", "LAB\\x")]


def test_action_allowed_matrix():
    assert action_allowed("contain", "defender.isolate_machine") and action_allowed("contain", "sentinel.comment")
    assert not action_allowed("monitor", "entra.disable_user") and action_allowed("monitor", "sentinel.tag")
    assert not action_allowed("contain", "defender.release_machine"), "recovery actions are never in a playbook"
    assert not action_allowed("contain", "made.up")


# ------------------------------------------------------------------ rate limit
def test_rate_limit_caps_containment_per_hour(make_harness):
    h = make_harness(config=Config(policy=Policy(max_containment_per_hour=2)))
    a = h.handle("lsass_critical_host")
    assert h.decide(a.id, "contain", "alice").ok                         # two actions: isolate + revoke
    b = h.handle("agent_credential_access")
    out = h.decide(b.id, "contain", "alice")
    assert not out.ok and out.code == "guard_refused" and "rate limit" in out.message
    assert h.run(b.id).state == HELD and len(h.requests("POST", "/isolate")) == 1

    h.advance(hours=1, minutes=1)                                        # the window moves on; a human decides again
    assert h.decide(b.id, "contain", "bob").ok
    assert len(h.requests("POST", "/isolate")) == 2
    assert h.run(b.id).state == VERIFYING


def test_rate_limit_blocks_auto_containment_too(make_harness):
    h = make_harness(config=Config(policy=Policy(max_containment_per_hour=1)))
    inc = h.handle("lsass_critical_host")
    h.advance(minutes=15)
    h.advance(minutes=30)
    assert h.run(inc.id).state == HELD and not h.requests("POST", "/isolate")


# ------------------------------------------------------------------ tokens
def test_signing_key_rules(monkeypatch):
    with pytest.raises(SigningKeyError):
        TokenSigner("short")
    monkeypatch.delenv("SOAR_SIGNING_KEY", raising=False)
    with pytest.raises(SigningKeyError):
        TokenSigner.from_env()
    monkeypatch.setenv("SOAR_SIGNING_KEY", KEY)
    assert TokenSigner.from_env().issue("i", "contain", "a", "t", __import__("soar.clock", fromlist=["x"]).parse_time("2026-11-27T10:00:00Z"))


def test_token_shape_never_contains_the_key_and_signature_covers_prefix():
    from soar.clock import parse_time
    now = parse_time("2026-11-27T10:00:00Z")
    t = TokenSigner(KEY).issue("inc", "contain", "alice", "tier1", now)
    assert KEY not in t and t.startswith("v1.") and len(t.split(".")) == 3
    assert TokenSigner(KEY).verify(t, now).approver == "alice"
    with pytest.raises(Exception):
        TokenSigner(KEY).verify("v2." + t[3:], now)


def test_approver_directory_roles_and_inactive(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text("approvers:\n  x: {roles: [lead]}\n  y: {roles: [lead], active: false}\n", encoding="utf-8")
    d = ApproverDirectory.load(f)
    tier = {"approvers": ["lead"]}
    assert d.allowed_at("x", tier) and not d.allowed_at("y", tier) and not d.allowed_at("z", tier)
    assert d.approvers_for(tier) == ["x"]


def test_shared_channel_carries_no_credentials_and_dry_run_logs_private_delivery(harness):
    h = harness
    h.handle("lsass_critical_host")
    shared = [r for r in h.log.entries if r.connector == "notify" and r.url == "env:SOAR_NOTIFY_DISCORD_URL"]
    assert shared, "tier 1 was told"
    private = [r for r in h.log.entries if r.connector == "notify" and "APPROVER" in r.url]
    assert {r.body["to"] for r in private} == {"alice", "dave"}, "one private delivery per tier-1 approver"
    assert all("would deliver 4 decision links privately to" in r.body["note"] for r in private)
    blob = json.dumps([r.to_dict() for r in h.log.entries]) + h.audit_text()
    import re
    assert "token=" not in blob and not re.search(r"v1\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", blob)
    assert KEY not in blob
    assert h.audit("token.delivery")
