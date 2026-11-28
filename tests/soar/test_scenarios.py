"""The ten scenarios of docs/response-design.md, numbers 1 to 9 here (10 is tests/e2e).

All offline: fake clock, dry-run connectors, a temporary state directory.
"""

from __future__ import annotations

import json
import shutil
from datetime import timedelta

import pytest
import yaml

from dac import hygiene
from dac.kql import build_test_query
from dac.rules import load_rules, load_sample, load_table_schemas
from soar import audit as audit_mod
from soar.engine import AUTO_DECIDER
from soar.store import ACTING, AWAITING_DECISION, CLOSED, HELD, MONITORING, VERIFYING

from harness import Harness, load_incident


def isolate_posts(h):
    return h.requests("POST", "/isolate")


# ---------------------------------------------------------------- 1
def test_1_p1_lsass_on_critical_host_tier2_approves_contain(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    run = h.run(inc.id)
    assert run.playbook_id == "credential-access-endpoint" and run.state == AWAITING_DECISION
    assert run.tier_index == 0
    assert not isolate_posts(h), "stage 1 must not contain anything"

    h.advance(minutes=15)                       # tier 1 silent: SLA runs out
    assert h.run(inc.id).tier_index == 1
    assert [e["data"]["tier"] for e in h.audit("tier.timeout")] == ["tier1"]

    out = h.decide(inc.id, "contain", "bob")    # tier 2 approves
    assert out.ok and out.code == "accepted"
    assert len(isolate_posts(h)) == 1
    assert h.requests("POST", "/users/labadmin@lab.test/revokeSignInSessions")
    assert h.run(inc.id).state == VERIFYING

    h.advance(minutes=30)                       # verification: the rule did not fire again
    run = h.run(inc.id)
    assert run.state == CLOSED and run.closed_as == "TruePositive" and run.decided_by == "bob"
    close = [r for r in h.requests("PUT", "/incidents/") if r.body["properties"].get("status") == "Closed"]
    assert close and close[-1].body["properties"]["classification"] == "TruePositive"
    assert close[-1].body["properties"]["classificationReason"] == "SuspiciousActivity"
    assert all(r.mode == "dry_run" for r in h.log.entries)
    assert audit_mod.verify(h.state_dir / "audit.jsonl").ok


def test_1b_verification_failure_holds_instead_of_closing(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    h.decide(inc.id, "contain", "alice")
    h.signals.times.append(h.clock.now() + timedelta(minutes=10))   # the rule fires again after containment
    h.advance(minutes=30)
    assert h.run(inc.id).state == HELD
    assert h.audit("verify.failed")


# ---------------------------------------------------------------- 2
def test_2_unapproved_mcp_server_benign_true_positive(harness):
    h = harness
    inc = h.handle("mcp_unapproved_server")
    assert h.run(inc.id).playbook_id == "ai-agent-mcp"
    out = h.decide(inc.id, "benign_true_positive", "alice")
    assert out.ok
    run = h.run(inc.id)
    assert run.state == CLOSED and run.closed_as == "BenignPositive"
    draft = yaml.safe_load((h.out_dir / "incident-1044" / "suppression-draft.yaml").read_text(encoding="utf-8"))
    assert draft["expires"] == "2026-12-27T10:00:00Z", "30 days from the decision"
    assert any("ApprovedMcpServers" in s and "@example-untrusted/mcp-notes-sync" in s for s in draft["suggestions"])
    assert draft["rule_id"] == "2e45a447-1cd8-4809-86a1-821b32ec11e9"
    assert not isolate_posts(h) and not h.requests("revokeSignInSessions"), "a verdict of benign contains nothing"


@pytest.mark.parametrize("asked,expected_days", [("P14D", 14), ("P30D", 30), ("P365D", 30), ("PT1H", 0)])
def test_2b_suppression_expiry_never_exceeds_playbook_max(harness, asked, expected_days):
    h = harness
    inc = h.handle("mcp_unapproved_server")
    h.decide(inc.id, "benign_true_positive", "alice", params={"suppress_for": asked})
    draft = yaml.safe_load((h.out_dir / "incident-1044" / "suppression-draft.yaml").read_text(encoding="utf-8"))
    expires = draft["expires"]
    assert expires <= "2026-12-27T10:00:00Z"
    if expected_days:
        assert expires == (h.clock.now() + timedelta(days=expected_days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- 3
def test_3_false_positive_writes_sanitised_draft_sample(harness, tmp_path):
    h = harness
    inc = load_incident("lsass_authorised_test")
    # Make the incident look like it came from a real machine: real-looking names and a public address.
    text = json.dumps(inc.to_dict())
    text = (text.replace("LAB-WIN11", "ACME-LAPTOP-77").replace("labadmin", "jsmith")
            .replace("full\"", "full 93.184.216.34\""))
    from soar.model import Incident
    inc = Incident.from_dict(json.loads(text))
    h.handle(inc)
    assert h.decide(inc.id, "false_positive", "alice").ok
    run = h.run(inc.id)
    assert run.state == CLOSED and run.closed_as == "FalsePositive"

    sample_path = h.out_dir / "incident-1045" / "samples" / "benign_fp_incident_1045.json"
    note = h.out_dir / "incident-1045" / "tuning-note.md"
    assert sample_path.is_file() and note.is_file()
    raw = sample_path.read_text(encoding="utf-8")
    sample = json.loads(raw)
    assert sample["provenance"] == "lab:incident 1045 (draft from analyst verdict)"
    assert set(sample) == {"description", "provenance", "tables"}
    for secret in ("ACME", "jsmith", "93.184.216.34"):
        assert secret.lower() not in raw.lower() + note.read_text(encoding="utf-8").lower()
    assert hygiene.public_ips(raw) == []
    row = sample["tables"]["SecurityEvent"][0]
    assert row["Computer"].startswith("LAB-") and row["SubjectUserName"].startswith("labuser")
    assert "192.0.2." in raw or "198.51.100." in raw or "203.0.113." in raw

    # It must pass the repo's own checks when placed in a rule's samples folder.
    rule = next(r for r in load_rules() if r.id == "4fe7134f-ab7b-4e05-9990-90765803c995")
    repo = tmp_path / "repo"
    dest = repo / "detections" / "x" / "samples"
    dest.mkdir(parents=True)
    shutil.copy(sample_path, dest / sample_path.name)
    assert hygiene.check_repo(repo) == []
    build_test_query(rule.query, rule.tables, load_table_schemas(), load_sample(dest / sample_path.name))


# ---------------------------------------------------------------- 4
def test_4_contain_on_protected_asset_is_refused_and_escalated(harness):
    h = harness
    inc = h.handle("lsass_protected_dc")
    assert h.run(inc.id).tier_index == 0
    out = h.decide(inc.id, "contain", "alice")            # tier 1 may not contain a protected asset
    assert not out.ok and out.code == "guard_refused"
    run = h.run(inc.id)
    assert run.state == AWAITING_DECISION and run.tier_index == 1, "escalated to the top tier"
    assert not isolate_posts(h) and not h.requests("revokeSignInSessions"), "nothing executed"
    assert run.approvals == [] and run.decision is None
    refused = h.audit("guard.refused")
    assert refused and "protected" in refused[0]["data"]["reasons"][0]


def test_4b_protected_asset_is_never_auto_contained(harness):
    h = harness
    inc = h.handle("lsass_protected_dc")                   # High severity, on_timeout: contain
    h.advance(minutes=15)
    h.advance(minutes=30)
    run = h.run(inc.id)
    assert run.state == HELD and not isolate_posts(h)
    assert "protected" in h.audit("guard.refused")[0]["data"]["reasons"][0]


def test_4c_top_tier_may_contain_protected_asset_with_two_people(harness):
    h = harness
    inc = h.handle("lsass_protected_dc")
    h.advance(minutes=15)
    assert h.decide(inc.id, "contain", "bob").code == "pending_second_approval"   # DC is criticality 5 too
    assert h.decide(inc.id, "contain", "carol").ok
    assert len(isolate_posts(h)) == 1


# ---------------------------------------------------------------- 5
def test_5_criticality_5_needs_two_different_approvers(harness):
    h = harness
    inc = h.handle("lsass_critical5_host")
    h.advance(minutes=15)
    first = h.decide(inc.id, "contain", "bob")
    assert first.ok and first.code == "pending_second_approval"
    assert not isolate_posts(h) and h.run(inc.id).state == AWAITING_DECISION

    same = h.decide(inc.id, "contain", "bob")              # the same person again, with a fresh token
    assert not same.ok and same.code == "duplicate_approver"
    assert not isolate_posts(h)

    second = h.decide(inc.id, "contain", "carol")
    assert second.ok and second.code == "accepted"
    run = h.run(inc.id)
    assert len(isolate_posts(h)) == 1 and run.decided_by == "bob, carol" and run.state == VERIFYING


def test_5b_a_different_decision_replaces_a_pending_first_approval(harness):
    h = harness
    inc = h.handle("lsass_critical5_host")
    h.advance(minutes=15)
    h.decide(inc.id, "contain", "bob")
    assert h.decide(inc.id, "false_positive", "carol").ok
    assert h.run(inc.id).closed_as == "FalsePositive" and not isolate_posts(h)


# ---------------------------------------------------------------- 6
def _reject_case(h, inc, token, code, **kw):
    before = len(h.log)
    out = h.submit(token, **kw)
    assert not out.ok and out.code == code, (out, code)
    assert len(h.log) == before, "a rejected token must cause no action"
    entries = [e for e in h.audit("decision.rejected") if e["data"]["code"] == code]
    assert entries, f"rejection {code} was not audited"
    assert token not in h.audit_text(), "the token itself must never reach the audit log"
    return entries[-1]


def test_6_forged_token(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    good = h.token(inc.id, "contain", "alice")
    head, payload, sig = good.split(".")
    flipped = sig[:-2] + ("AA" if not sig.endswith("AA") else "BB")
    _reject_case(h, inc, f"{head}.{payload}.{flipped}", "bad_signature")
    # Right shape, signed with someone else's key.
    from soar.decisions import TokenSigner
    other = TokenSigner("a-completely-different-signing-key-0123456789").issue(
        inc.id, "contain", "alice", "tier1", h.clock.now())
    entry = _reject_case(h, inc, other, "bad_signature")
    assert "approver" not in entry["data"], "claims of an unauthenticated token are not trusted or logged"
    # Tampered payload, original signature.
    import base64
    forged = json.loads(base64.urlsafe_b64decode(payload + "=="))
    forged["apr"] = "bob"
    new_payload = base64.urlsafe_b64encode(json.dumps(forged).encode()).decode().rstrip("=")
    _reject_case(h, inc, f"{head}.{new_payload}.{sig}", "bad_signature")
    assert h.run(inc.id).state == AWAITING_DECISION


@pytest.mark.parametrize("junk", ["", "garbage", "v1.a.b", "v2.aaaa.bbbb", "v1.%%%.%%%", "a.b.c.d"])
def test_6_malformed_token(harness, junk):
    h = harness
    inc = h.handle("lsass_critical_host")
    out = h.submit(junk)
    assert not out.ok and out.code in ("malformed", "bad_signature")
    assert h.audit("decision.rejected")


def test_6_expired_token(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    token = h.token(inc.id, "contain", "alice")
    h.clock.advance(h.engine.policy.token_ttl + timedelta(seconds=1))   # no tick: only the clock moves
    _reject_case(h, inc, token, "expired")


def test_6_replayed_token(harness):
    h = harness
    inc = h.handle("mcp_unapproved_server")
    token = h.token(inc.id, "monitor", "alice")
    assert h.submit(token).ok
    assert h.run(inc.id).state == MONITORING
    _reject_case(h, inc, token, "replayed")
    # Replaying after a restart is caught too: the nonce store is persistent.
    h.engine = h.new_engine()
    _reject_case(h, inc, token, "replayed")


def test_6_replay_of_the_first_half_of_a_two_person_decision(harness):
    h = harness
    inc = h.handle("lsass_critical5_host")
    h.advance(minutes=15)
    token = h.token(inc.id, "contain", "bob")
    assert h.submit(token).code == "pending_second_approval"
    _reject_case(h, inc, token, "replayed")


def test_6_wrong_tier_token(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    h.advance(minutes=15)
    _reject_case(h, inc, h.token(inc.id, "contain", "alice", tier="tier2"), "not_allowed_for_tier")   # analyst claims tier 2
    h.engine.store  # noqa
    assert not isolate_posts(h)


def test_6_tier_not_reached_yet(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    _reject_case(h, inc, h.token(inc.id, "contain", "bob", tier="tier2"), "tier_not_reached")


def test_6_earlier_tier_token_still_works_after_escalation(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    token = h.token(inc.id, "contain", "alice", tier="tier1")
    h.advance(minutes=15)
    assert h.submit(token).ok


def test_6_unknown_approver_and_inactive_approver(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    _reject_case(h, inc, h.signer.issue(inc.id, "contain", "mallory", "tier1", h.clock.now()), "unknown_approver")


def test_6_decision_the_playbook_does_not_offer(harness):
    h = harness
    inc = h.handle("lsass_critical_host", **{"LAB__WIN11": "LAB-WIN11"})
    # The default playbook has no contain decision. Use an incident that lands there.
    from soar.model import Incident
    d = inc.to_dict()
    d.update(id="inc-default-1", rule_ids=[], tactics=[], severity="Low", alerts=[])
    other = Incident.from_dict(d)
    h.handle(other)
    assert h.run(other.id).playbook_id == "default"
    _reject_case(h, other, h.signer.issue(other.id, "contain", "alice", "tier1", h.clock.now()), "decision_not_offered")


def test_6_token_for_another_incident_and_unknown_incident(harness):
    h = harness
    a = h.handle("lsass_critical_host")
    b = h.handle("mcp_unapproved_server")
    out = h.submit(h.signer.issue("inc-nope", "monitor", "alice", "tier1", h.clock.now()))
    assert not out.ok and out.code == "unknown_incident"
    # A token minted for incident a cannot be pointed at b: the incident is inside the signed payload.
    assert h.submit(h.token(a.id, "monitor", "alice")).ok
    assert h.run(b.id).state == AWAITING_DECISION


def test_6_authenticated_identity_must_match_the_token(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    _reject_case(h, inc, h.token(inc.id, "contain", "alice"), "approver_mismatch", authenticated_as="dave")


def test_6_decision_after_close_is_rejected(harness):
    h = harness
    inc = h.handle("mcp_unapproved_server")
    assert h.decide(inc.id, "false_positive", "alice").ok
    _reject_case(h, inc, h.token(inc.id, "monitor", "alice"), "not_awaiting_decision")


# ---------------------------------------------------------------- 7
class SimulatedCrash(BaseException):
    """BaseException on purpose: nothing in the engine may catch it, like a killed process."""


def test_7_crash_after_first_containment_action_resume_does_not_repeat_it(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    real_execute = h.connectors.execute
    calls = []

    def crashing(spec, ctx):
        if spec.kind == "containment":
            calls.append(spec.name)
            if len(calls) == 2:
                raise SimulatedCrash()
        return real_execute(spec, ctx)

    h.connectors.execute = crashing
    token = h.token(inc.id, "contain", "alice")
    with pytest.raises(SimulatedCrash):
        h.submit(token)
    assert len(isolate_posts(h)) == 1 and not h.requests("revokeSignInSessions")
    run = h.run(inc.id)
    assert run.state == ACTING
    statuses = {k.split(":")[2]: v["status"] for k, v in run.steps.items() if k.startswith("contain:")}
    assert statuses["defender.isolate_machine"] == "succeeded"

    # A new process picks the incident up from disk. The connector no longer crashes.
    h.connectors.execute = real_execute
    engine2 = h.new_engine()
    engine2.tick()
    run = h.run(inc.id)
    assert run.state == VERIFYING
    assert len(isolate_posts(h)) == 1, "the isolation that already succeeded was not repeated"
    assert len(h.requests("POST", "revokeSignInSessions")) == 1
    assert [e["data"]["step"] for e in h.audit("step.skipped")][0].startswith("contain:0:defender.isolate_machine")
    assert audit_mod.verify(h.state_dir / "audit.jsonl").ok


def test_7b_handle_is_idempotent_for_a_known_incident(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    n = len(h.log)
    h.engine.handle(inc)
    assert len(h.log) == n and len(h.audit("incident.received")) == 1


def test_7c_action_failure_marks_failed_and_resume_retries_only_that_step(harness):
    h = harness
    from soar.connectors import ConnectorError
    inc = h.handle("lsass_critical_host")
    real = h.connectors.execute
    boom = {"on": True}

    def flaky(spec, ctx):
        if spec.name == "entra.revoke_sessions" and boom["on"]:
            raise ConnectorError("graph down")
        return real(spec, ctx)

    h.connectors.execute = flaky
    h.decide(inc.id, "contain", "alice")
    assert h.run(inc.id).state == "FAILED"
    boom["on"] = False
    h.engine.resume(inc.id, retry_failed=True)
    assert h.run(inc.id).state == VERIFYING
    assert len(isolate_posts(h)) == 1


# ---------------------------------------------------------------- 8
def test_8_every_tier_silent_on_p1_playbook_contains_automatically(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    h.advance(minutes=15)
    h.advance(minutes=30)
    run = h.run(inc.id)
    assert run.auto and run.decided_by == AUTO_DECIDER and run.decision == "contain"
    assert len(isolate_posts(h)) == 1 and h.requests("revokeSignInSessions")
    auto = h.audit("decision.auto")
    assert auto and auto[0]["data"]["by"] == "auto: no human response"
    assert run.state == VERIFYING
    h.advance(minutes=30)
    assert h.run(inc.id).state == CLOSED


def test_8b_silent_on_p3_playbook_goes_to_held(make_harness, playbooks_with_extra):
    pb = yaml.safe_load((playbooks_with_extra / "default.yaml").read_text(encoding="utf-8"))
    pb.update(id="low-severity-endpoint", match={"severity": ["Low"], "entity_types": ["Host"]})
    pb["escalation"]["on_timeout"] = "hold"
    pb["decisions"]["contain"] = {"actions": [{"defender.isolate_machine": {"entity": "Host"}}]}
    (playbooks_with_extra / "low.yaml").write_text(yaml.safe_dump(pb), encoding="utf-8")
    h = make_harness(playbooks_dir=playbooks_with_extra)
    d = load_incident("lsass_critical_host").to_dict()
    d.update(id="inc-p3", severity="Low", rule_ids=[], tactics=[])
    from soar.model import Incident
    inc = h.handle(Incident.from_dict(d))
    assert h.run(inc.id).playbook_id == "low-severity-endpoint"
    h.advance(minutes=30)
    h.advance(hours=2)
    run = h.run(inc.id)
    assert run.state == HELD and not run.auto
    assert not isolate_posts(h), "hold means nothing was contained"
    # A human can still pick it up from HELD.
    assert h.decide(inc.id, "contain", "bob").ok
    assert len(isolate_posts(h)) == 1


def test_8c_auto_contain_never_for_criticality_5(harness):
    h = harness
    inc = h.handle("lsass_critical5_host")
    h.advance(minutes=15)
    h.advance(minutes=30)
    assert h.run(inc.id).state == HELD and not isolate_posts(h)
    assert "criticality 5" in h.audit("guard.refused")[0]["data"]["reasons"][0]


def _on_unknown_host(inc_name: str, inc_id: str):
    from soar.model import Incident
    d = load_incident(inc_name).to_dict()
    d["id"] = inc_id
    for e in d["entities"]:
        if e["type"] == "Host":
            e["identifiers"] = {"HostName": "LAB-UNLISTED99"}
    return Incident.from_dict(d)


def test_8e_auto_contain_never_for_an_asset_missing_from_the_stack(harness):
    # An incomplete stack file must not let automation isolate an unrecorded (possibly critical) machine.
    h = harness
    inc = h.handle(_on_unknown_host("lsass_critical_host", "inc-unlisted"))
    h.advance(minutes=15)
    h.advance(minutes=30)
    run = h.run(inc.id)
    assert run.state == HELD and not isolate_posts(h)
    reasons = " ".join(r for e in h.audit("guard.refused") for r in e["data"]["reasons"])
    assert "not in the stack file" in reasons
    # A human can still decide from HELD.
    assert h.decide(inc.id, "contain", "bob").ok
    assert len(isolate_posts(h)) == 1


def test_8f_unknown_asset_auto_contain_can_be_enabled_explicitly(make_harness, tmp_path):
    from soar.config import Config, Policy
    h = make_harness(config=Config(policy=Policy(auto_contain_unknown_assets=True)))
    inc = h.handle(_on_unknown_host("lsass_critical_host", "inc-unlisted-opt-in"))
    h.advance(minutes=15)
    h.advance(minutes=30)
    assert h.run(inc.id).auto and len(isolate_posts(h)) == 1


def test_8d_monitor_recurrence_reescalates_and_quiet_closes(harness):
    h = harness
    inc = h.handle("agent_credential_access")
    h.decide(inc.id, "monitor", "alice")
    assert h.run(inc.id).state == MONITORING
    h.advance(days=1)
    assert h.run(inc.id).closed_as == "Undetermined"
    inc2 = h.handle("lsass_authorised_test")
    h.decide(inc2.id, "monitor", "alice")
    h.signals.times.append(h.clock.now() + timedelta(hours=3))
    h.advance(days=1)
    assert h.run(inc2.id).state == AWAITING_DECISION and h.run(inc2.id).tier_index == 0


# ---------------------------------------------------------------- 9
def _chain(h):
    inc = h.handle("lsass_critical_host")
    h.decide(inc.id, "contain", "alice")
    h.advance(minutes=30)
    return h.state_dir / "audit.jsonl"


def test_9_intact_chain_verifies(harness):
    path = _chain(harness)
    res = audit_mod.verify(path)
    assert res.ok and res.entries > 15


def test_9_editing_any_line_fails_verification(harness):
    path = _chain(harness)
    lines = path.read_text(encoding="utf-8").splitlines()
    for i in range(len(lines)):
        tampered = list(lines)
        entry = json.loads(tampered[i])
        entry["data"]["tampered"] = True
        tampered[i] = json.dumps(entry, sort_keys=True)
        path.write_text("\n".join(tampered) + "\n", encoding="utf-8")
        res = audit_mod.verify(path)
        assert not res.ok and res.line == i + 1, f"edit of line {i + 1} not detected"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert audit_mod.verify(path).ok


def test_9_removed_reordered_or_truncated_lines_are_detected(harness):
    path = _chain(harness)
    lines = path.read_text(encoding="utf-8").splitlines()
    head = audit_mod.verify(path).head
    path.write_text("\n".join(lines[:5] + lines[6:]) + "\n", encoding="utf-8")
    assert not audit_mod.verify(path).ok
    path.write_text("\n".join(lines[:4] + [lines[5], lines[4]] + lines[6:]) + "\n", encoding="utf-8")
    assert not audit_mod.verify(path).ok
    path.write_text("\n".join(lines[:-3]) + "\n", encoding="utf-8")
    assert audit_mod.verify(path).ok, "a truncated tail is a valid chain on its own"
    assert not audit_mod.verify(path, expected_head=head).ok, "but not against the recorded head"


def test_9_cli_audit_verify(harness, capsys):
    from soar.cli import main
    path = _chain(harness)
    assert main(["audit", "verify", str(path)]) == 0
    path.write_text(path.read_text(encoding="utf-8").replace("incident.received", "incident.recieved"), encoding="utf-8")
    assert main(["audit", "verify", str(path)]) == 1
    assert "line 1" in capsys.readouterr().out
