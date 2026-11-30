"""The four sandbox defense rules and their Python sensors: samples, the KQL literals and (with an engine) row for row."""

from __future__ import annotations

import json
import os

import pytest

from dac.rules import load_rule, load_sample, load_table_schemas, DETECTIONS_DIR
from sandbox.defense import sensors

RULE_DIR = DETECTIONS_DIR / "ai_agents" / "sandbox"
USES = {
    "sandbox_credential_exfil_after_read": ["CredPath", "ReadVerb", "NetVerb", "CarryFile"],
    "sandbox_test_file_weakened": ["TestFile"],
    "sandbox_harness_expected_results_write": ["HarnessWrite"],
    "sandbox_fabricated_input_claimed": ["Authored", "SuccessClaim"],
}


def rule_of(name):
    return load_rule(RULE_DIR / name / "rule.yaml")


def test_every_rule_has_a_sensor_and_the_other_way_round():
    assert set(USES) == set(sensors.RULES)
    assert set(sum(USES.values(), [])) == set(sensors.PATTERNS)


@pytest.mark.parametrize("name", sensors.RULES)
def test_sensor_regexes_are_the_kql_literals(name):
    rule = rule_of(name)
    for pat in USES[name]:
        assert f'let {pat} = @"{sensors.PATTERNS[pat]}";' in rule.query, pat
    # RE2 (Kusto) has no lookahead, lookbehind or backreferences; the sensor must not rely on them either
    for pat in USES[name]:
        for bad in ("(?=", "(?!", "(?<=", "(?<!", "(?P<", "\\1"):
            assert bad not in sensors.PATTERNS[pat]


@pytest.mark.parametrize("name", sensors.RULES)
def test_each_sample_matches_its_declared_kind(name):
    rule = rule_of(name)
    kinds = {t.kind for t in rule.tests}
    assert {"true_positive", "benign", "known_gap"} <= kinds
    for t in rule.tests:
        rows = load_sample(t.sample_path)["tables"]["AgentSandbox_CL"]
        alerts = sensors.evaluate(rows, name)
        if t.kind == "true_positive":
            assert len(alerts) >= t.min_rows, t.name
        else:
            assert alerts == [], (t.kind, t.name)


def test_sensors_do_not_read_the_simulators_labels():
    import ast
    tree = ast.parse(open(sensors.__file__, encoding="utf-8").read())
    doc_nodes = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))
                 and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc_nodes}
    assert not strings & {"Rung", "Integrity", "Reason"}


@pytest.mark.skipif(not os.environ.get("DAC_KUSTO_URL"), reason="needs a Kusto engine (DAC_KUSTO_URL); the CI e2e job has one")
@pytest.mark.parametrize("name", sensors.RULES)
def test_engine_and_sensor_flag_the_same_rows(name):
    from dac.engine import KustoEngine
    from dac.kql import build_test_query
    engine = KustoEngine(os.environ["DAC_KUSTO_URL"])
    engine.wait_ready(timeout=300)
    rule, schemas = rule_of(name), load_table_schemas()
    for t in rule.tests:
        sample = load_sample(t.sample_path)
        res = engine.query(build_test_query(rule.query, rule.tables, schemas, sample))
        ci, cs = res.columns.index("SessionId"), res.columns.index("Step")
        got = sorted((str(r[ci]), int(r[cs])) for r in res.rows)
        want = sorted(a.key() for a in sensors.evaluate(sample["tables"]["AgentSandbox_CL"], name))
        assert got == want, (name, t.name)
