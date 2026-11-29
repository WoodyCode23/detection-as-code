"""ATT&CK 20.1 migration: tactic vocabularies, the mitre.sentinel block, export and lint."""

from __future__ import annotations

import copy
import json

import jsonschema

from dac import attack_status, cli, export, lint, vocab
from dac.rules import load_rule_json_schema, load_rules

RULES = load_rules()
REMAPPED = {
    "agent_config_tamper": (["Persistence", "DefenseImpairment"], ["T1546", "T1685"]),
    "agent_security_tool_tamper": (["DefenseImpairment"], ["T1685", "T1686"]),
    "sandbox_control_tampering": (["DefenseImpairment"], ["T1685", "T1685.006"]),
    "log_pipeline_deleted": (["DefenseImpairment"], ["T1685.002"]),
    "security_log_cleared": (["DefenseImpairment"], ["T1685.005"]),
}


def _rule(name):
    return next(r for r in RULES if r.folder.name == name)


def _schema_enum(*path):
    node = load_rule_json_schema()["properties"]["mitre"]["properties"]
    for key in path:
        node = node[key]
    return set(node["items"]["enum"])


def _validate(mitre):
    base = copy.deepcopy(_rule("security_log_cleared").data)
    base["mitre"] = mitre
    validator = jsonschema.Draft202012Validator(load_rule_json_schema())
    return [e.message for e in validator.iter_errors(base)]


def test_every_rule_declares_attack_20_1():
    assert vocab.attack()["source"]["attack_version"] == "20.1"
    assert all(r.data["mitre"]["attack_version"] == "20.1" for r in RULES)


def test_attack_status_reports_no_revoked_ids():
    assert "No revoked or deprecated technique ids" in attack_status.render_status(RULES)
    assert all(not attack_status.revoked_in_rule(r) for r in RULES)


def test_remapped_rules_use_20_1_ids_and_tactics():
    for name, (tactics, techniques) in REMAPPED.items():
        m = _rule(name).data["mitre"]
        assert m["tactics"] == tactics and m["techniques"] == techniques, name
        assert m["sentinel"]["tactics"] and m["sentinel"]["techniques"]
        for t in techniques:
            assert vocab.technique_status(t) == "active"


def test_successor_tactics_come_from_the_vocab():
    for t in ("T1685", "T1685.002", "T1685.005", "T1685.006", "T1686"):
        assert vocab.technique_tactics(t) == ["DefenseImpairment"]


def test_schema_tactic_enums_match_the_vocab():
    assert _schema_enum("tactics") == set(vocab.SENTINEL_TACTICS) | set(vocab.attack_tactics())
    assert _schema_enum("sentinel", "properties", "tactics") == set(vocab.SENTINEL_TACTICS)
    assert {"Stealth", "DefenseImpairment"} <= set(vocab.attack_tactics())


def test_schema_accepts_both_tactic_vocabularies():
    techniques = ["T1070"]
    assert _validate({"tactics": ["DefenseEvasion"], "techniques": techniques}) == []
    assert _validate({"tactics": ["Stealth", "DefenseImpairment"], "techniques": techniques}) == []
    sentinel = {"tactics": ["DefenseEvasion"], "techniques": ["T1070.001"]}
    assert _validate({"tactics": ["DefenseImpairment"], "techniques": ["T1685.005"], "sentinel": sentinel}) == []


def test_schema_rejects_new_tactics_in_the_sentinel_block_and_unknown_names():
    bad = {"tactics": ["Stealth"], "techniques": ["T1070.001"]}
    assert _validate({"tactics": ["DefenseImpairment"], "techniques": ["T1685.005"], "sentinel": bad})
    assert _validate({"tactics": ["Sneaking"], "techniques": ["T1070"]})


def test_export_uses_the_sentinel_block():
    for name, (_, _) in REMAPPED.items():
        rule = _rule(name)
        p = export.rule_resource(rule)["properties"]
        block = rule.data["mitre"]["sentinel"]
        assert p["tactics"] == block["tactics"]
        parents, subs = export.split_techniques(block["techniques"])
        assert p["techniques"] == parents and p["subTechniques"] == subs
        assert set(p["tactics"]) <= set(vocab.SENTINEL_TACTICS)
        assert not any(t.startswith("T1685") or t.startswith("T1686") for t in p["techniques"] + p["subTechniques"])


def test_export_falls_back_to_mitre_without_a_sentinel_block():
    rule = _rule("lsass_dump_comsvcs")
    assert "sentinel" not in rule.data["mitre"]
    p = export.rule_resource(rule)["properties"]
    assert p["tactics"] == rule.data["mitre"]["tactics"]
    assert p["subTechniques"] == ["T1003.001"]


def test_every_exported_tactic_is_a_sentinel_name():
    for r in RULES:
        assert set(export.rule_resource(r)["properties"]["tactics"]) <= set(vocab.SENTINEL_TACTICS)


def test_export_refuses_20_1_tactics_without_a_sentinel_block():
    rule = copy.deepcopy(_rule("security_log_cleared"))
    del rule.data["mitre"]["sentinel"]
    try:
        export.rule_resource(rule)
    except ValueError as exc:
        assert "mitre.sentinel" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_lint_rejects_revoked_ids_in_mitre_techniques_at_20_1():
    rule = copy.deepcopy(_rule("security_log_cleared"))
    rule.data["mitre"]["techniques"] = ["T1070.001"]
    errors = lint.lint_rules([rule])
    assert any("T1070.001" in e and "revoked" in e and "T1685.005" in e for e in errors)


def test_lint_allows_revoked_ids_in_the_sentinel_block():
    rule = copy.deepcopy(_rule("security_log_cleared"))
    assert rule.data["mitre"]["sentinel"]["techniques"] == ["T1070.001"]
    assert [e for e in lint.lint_rules([rule]) if "T1070.001" in e] == []


def test_lint_rejects_unknown_ids_in_the_sentinel_block():
    rule = copy.deepcopy(_rule("security_log_cleared"))
    rule.data["mitre"]["sentinel"]["techniques"] = ["T9999"]
    assert any("mitre.sentinel.techniques" in e and "T9999" in e for e in lint.lint_rules([rule]))


def test_lint_rejects_sentinel_only_tactics_in_mitre_tactics_at_20_1():
    rule = copy.deepcopy(_rule("security_log_cleared"))
    rule.data["mitre"]["tactics"] = ["DefenseEvasion"]
    assert any("DefenseEvasion" in e and "mitre.tactics" in e for e in lint.lint_rules([rule]))


def test_repo_lints_clean_with_no_warnings():
    assert lint.lint_rules(RULES) == []
    assert lint.lint_warnings(RULES) == []


def test_navigator_needs_no_translation():
    from dac import navigator

    assert navigator.translations(RULES) == {}
