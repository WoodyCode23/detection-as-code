"""Scenario 10: a rule's true-positive sample runs on the Kusto emulator, the alert rows become an
incident with entities from the rule's own entity_mappings, and the matching playbook runs in simulation.

Needs a query engine, so it is skipped unless DAC_KUSTO_URL is set (CI sets it for the `e2e` job).
"""

from __future__ import annotations

import os

import pytest

from dac.engine import KustoEngine
from dac.kql import build_test_query
from dac.rules import load_rules, load_sample, load_table_schemas
from soar.decisions import TokenSigner
from soar.model import Alert, Incident, entities_from_rows
from soar.simulate import Script, simulate
from soar.store import CLOSED

pytestmark = pytest.mark.skipif(not os.environ.get("DAC_KUSTO_URL"), reason="set DAC_KUSTO_URL to run against a Kusto engine")

LSASS = "4fe7134f-ab7b-4e05-9990-90765803c995"
MCP = "2e45a447-1cd8-4809-86a1-821b32ec11e9"


@pytest.fixture(scope="module")
def engine():
    eng = KustoEngine(os.environ["DAC_KUSTO_URL"])
    eng.wait_ready(timeout=300)
    return eng


@pytest.fixture
def signer():
    key = os.environ.get("SOAR_SIGNING_KEY")
    return TokenSigner(key) if key else TokenSigner.ephemeral()


def incident_from_rule_run(engine, rule_id: str, sample_name: str, number: int) -> tuple[Incident, int]:
    rule = next(r for r in load_rules() if r.id == rule_id)
    test = next(t for t in rule.tests if t.sample_path.name == sample_name)
    csl = build_test_query(rule.query, rule.tables, load_table_schemas(), load_sample(test.sample_path))
    result = engine.query(csl)
    assert result.rows, f"{rule.name} did not fire on {sample_name}"
    rows = [dict(zip(result.columns, r)) for r in result.rows]
    inc = Incident(
        id=f"e2e-{number}", number=number, title=rule.name, severity=rule.data["severity"],
        rule_ids=[rule.id], tactics=list(rule.data["mitre"]["tactics"]), tables=list(rule.tables),
        entities=entities_from_rows(rule.data["entity_mappings"], rows),
        alerts=[Alert(rule.id, rule.name, rule.tables[0], str(rows[0].get("TimeGenerated", "")), rows)])
    return inc, len(rows)


def test_10_lsass_true_positive_runs_through_the_matching_playbook(engine, signer, tmp_path):
    inc, n = incident_from_rule_run(engine, LSASS, "tp_ordinal_renamed_binary.json", 9001)
    assert n >= 1
    kinds = {(e.type, e.identifiers.get("HostName") or e.identifiers.get("Name")) for e in inc.entities if e.type != "Process"}
    assert ("Host", "LAB-WIN11") in kinds and ("Account", "labadmin") in kinds, "entities come from the rule's entity_mappings"

    script = Script.from_dict({"events": [{"at": "+20m", "approver": "bob", "decision": "contain"}]})
    res = simulate(inc, script, state_dir=tmp_path / "state", feedback_dir=tmp_path / "out", signer=signer)
    assert res.run.playbook_id == "credential-access-endpoint"
    assert res.run.state == CLOSED and res.run.closed_as == "TruePositive"
    posts = [r for r in res.engine.connectors.log.entries if r.method == "POST"]
    assert any(r.url.endswith("/isolate") for r in posts)
    assert any("revokeSignInSessions" in r.url for r in posts)
    assert all(r.mode == "dry_run" for r in res.engine.connectors.log.entries)


def test_10_mcp_true_positive_benign_verdict_writes_a_suppression_draft(engine, signer, tmp_path):
    inc, n = incident_from_rule_run(engine, MCP, "tp_unapproved_servers.json", 9002)
    assert n == 2
    script = Script.from_dict({"events": [{"at": "+10m", "approver": "alice", "decision": "benign_true_positive"}]})
    res = simulate(inc, script, state_dir=tmp_path / "state", feedback_dir=tmp_path / "out", signer=signer)
    assert res.run.playbook_id == "ai-agent-mcp" and res.run.closed_as == "BenignPositive"
    draft = (tmp_path / "out" / "incident-9002" / "suppression-draft.yaml").read_text(encoding="utf-8")
    assert "mcp-clipboard-bridge" in draft and "@example-untrusted/mcp-notes-sync" in draft
