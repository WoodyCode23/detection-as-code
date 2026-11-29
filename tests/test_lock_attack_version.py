"""Rule lock file and ATT&CK version tracking."""

from __future__ import annotations

import copy
import json

from dac import attack_status, cli, lint, lock
from dac.rules import REPO_ROOT, Rule, load_rules


def make_rule(version="1.0.0", query="T\n| where A == 1", techniques=("T1003.001",), attack_version=None) -> Rule:
    mitre = {"tactics": ["CredentialAccess"], "techniques": list(techniques)}
    if attack_version:
        mitre["attack_version"] = attack_version
    data = {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "Test rule",
        "version": version,
        "severity": "High",
        "mitre": mitre,
        "data_sources": [{"table": "T", "requirements": "x"}],
        "schedule": {"query_frequency": "PT1H", "query_period": "PT1H", "trigger_operator": "GreaterThan", "trigger_threshold": 0},
        "query": query,
        "entity_mappings": [],
    }
    return Rule(path=REPO_ROOT / "detections" / "x" / "test_rule" / "rule.yaml", data=data)


def test_hash_is_stable_and_ignores_query_whitespace():
    a = make_rule(query="T\n| where A == 1")
    b = make_rule(query="  T   |\twhere   A == 1 \n\n".replace("T   |", "T\n|"))
    assert lock.content_hash(a.data) == lock.content_hash(copy.deepcopy(a.data))
    assert lock.content_hash(a.data) == lock.content_hash(b.data)
    assert len(lock.content_hash(a.data)) == 64


def test_hash_ignores_key_order_and_unhashed_fields():
    a = make_rule()
    b = make_rule()
    b.data["description"] = "changed prose"
    b.data["schedule"] = dict(reversed(list(b.data["schedule"].items())))
    assert lock.content_hash(a.data) == lock.content_hash(b.data)


def test_hash_changes_with_content():
    base = lock.content_hash(make_rule().data)
    assert lock.content_hash(make_rule(query="T | where A == 2").data) != base
    r = make_rule()
    r.data["severity"] = "Low"
    assert lock.content_hash(r.data) != base


def test_unchanged_rule_passes():
    r = make_rule()
    assert lock.check_lock([r], lock.build_lock([r])) == []


def test_content_change_without_bump_fails():
    old = make_rule()
    changed = make_rule(query="T | where A == 2")
    errors = lock.check_lock([changed], lock.build_lock([old]))
    assert len(errors) == 1 and "bump" in errors[0]


def test_content_change_with_bump_passes():
    old = make_rule()
    assert lock.check_lock([make_rule(version="1.0.1", query="T | where A == 2")], lock.build_lock([old])) == []
    assert lock.check_lock([make_rule(version="1.10.0", query="T | where A == 2")], lock.build_lock([make_rule(version="1.9.0")])) == []


def test_lowered_version_fails():
    errors = lock.check_lock([make_rule(version="1.9.0")], lock.build_lock([make_rule(version="1.10.0")]))
    assert errors and "lower" in errors[0]


def test_missing_and_orphan_entries_fail():
    r = make_rule()
    assert "not in rules/lock.json" in lock.check_lock([r], {})[0]
    stale = lock.build_lock([r])
    stale["22222222-2222-2222-2222-222222222222"] = {"version": "1.0.0", "content_hash": "0" * 64}
    assert "no rule" in lock.check_lock([r], stale)[0]
    assert lock.check_lock([r], stale, complete=False) == []
    assert "missing" in lock.check_lock([r], None)[0]


def test_committed_lock_matches_rules(capsys):
    rules = load_rules()
    assert lock.check_lock(rules, lock.load_lock()) == []
    assert lock.LOCK_PATH.read_text(encoding="utf-8") == lock.render_lock(lock.build_lock(rules))
    assert set(json.loads(lock.LOCK_PATH.read_text(encoding="utf-8"))) == {r.id for r in rules}


def test_attack_version_missing_warns_only():
    errors, warnings = attack_status.lint_attack_version(make_rule())
    assert errors == [] and len(warnings) == 1
    assert lint.lint_warnings([make_rule()])


def test_revoked_technique_fails_at_or_after_vocab_release():
    rule = make_rule(techniques=("T1562.001",), attack_version=attack_status.vocab_version())
    errors, warnings = attack_status.lint_attack_version(rule)
    assert warnings == [] and "T1562.001" in errors[0] and "T1685" in errors[0]


def test_revoked_technique_ok_for_older_attack_version():
    assert attack_status.lint_attack_version(make_rule(techniques=("T1562.001",), attack_version="1.0")) == ([], [])


def test_active_technique_with_current_version_is_clean():
    assert attack_status.lint_attack_version(make_rule(attack_version=attack_status.vocab_version())) == ([], [])


def test_attack_status_lists_revoked_id_with_successor():
    text = attack_status.render_status([make_rule(techniques=("T1562.001", "T1003.001"))])
    assert "T1562.001" in text and "revoked" in text and "T1685" in text
    assert "T1003.001" not in text


def test_attack_status_clean_rules():
    assert "No revoked" in attack_status.render_status([make_rule()])


def test_cli_attack_status(capsys):
    assert cli.main(["attack-status"]) == 0
    out = capsys.readouterr().out
    assert "No revoked or deprecated technique ids" in out
