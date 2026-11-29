"""Offline tests for the Sentinel ARM exporter."""

import json

from dac import export
from dac.rules import load_rules

RULES = load_rules()


def _res(rule, **kw):
    return export.rule_resource(rule, **kw)


def test_every_rule_exports(tmp_path):
    paths = export.export_rules(RULES, tmp_path)
    assert {p.name for p in paths} == {f"{r.folder.name}.json" for r in RULES} | {"all-rules.json"}
    combined = json.loads((tmp_path / "all-rules.json").read_text(encoding="utf-8"))
    assert len(combined["resources"]) == len(RULES)
    assert "workspaceName" in combined["parameters"]
    for r in RULES:
        single = json.loads((tmp_path / f"{r.folder.name}.json").read_text(encoding="utf-8"))
        assert len(single["resources"]) == 1


def test_ids_preserved_and_type():
    for r in RULES:
        res = _res(r)
        assert res["type"] == "Microsoft.OperationalInsights/workspaces/providers/alertRules"
        assert res["kind"] == "Scheduled"
        assert r.id in res["name"]
        assert "parameters('workspaceName')" in res["name"]


def test_split_techniques():
    assert export.split_techniques(["T1003.001", "T1059", "T1003.002"]) == (
        ["T1003", "T1059"],
        ["T1003.001", "T1003.002"],
    )


def test_lsass_sub_technique():
    rule = next(r for r in RULES if "lsass" in r.rel_path)
    p = _res(rule)["properties"]
    assert p["techniques"] == ["T1003"]
    assert p["subTechniques"] == ["T1003.001"]


def test_ga_version_folds_sub_techniques():
    rule = next(r for r in RULES if "lsass" in r.rel_path)
    p = _res(rule, api_version="2025-09-01")["properties"]
    assert "subTechniques" not in p
    assert p["techniques"] == ["T1003", "T1003.001"]


def test_fields_and_entity_mappings():
    for r in RULES:
        p = _res(r)["properties"]
        d = r.data
        assert p["displayName"] == d["name"]
        assert p["severity"] == d["severity"]
        assert p["query"].strip() == d["query"].strip()
        assert p["queryFrequency"] == d["schedule"]["query_frequency"]
        assert p["queryPeriod"] == d["schedule"]["query_period"]
        assert p["triggerOperator"] == d["schedule"]["trigger_operator"]
        assert p["triggerThreshold"] == d["schedule"]["trigger_threshold"]
        assert p["tactics"] == (d["mitre"].get("sentinel") or d["mitre"])["tactics"]
        expected = [
            (m["entity_type"], [(f["identifier"], f["column"]) for f in m["field_mappings"]])
            for m in d["entity_mappings"]
        ]
        got = [
            (m["entityType"], [(f["identifier"], f["columnName"]) for f in m["fieldMappings"]])
            for m in p["entityMappings"]
        ]
        assert got == expected
        assert p["incidentConfiguration"]["createIncident"] is True
        g = p["incidentConfiguration"]["groupingConfiguration"]
        assert (g["matchingMethod"], g["lookbackDuration"]) == ("AllEntities", "PT5H")
        assert p["suppressionEnabled"] is False


def test_output_is_deterministic(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    export.export_rules(RULES, a)
    export.export_rules(list(reversed(RULES)), b)
    for f in a.iterdir():
        assert f.read_bytes() == (b / f.name).read_bytes()


def test_leading_bracket_is_escaped():
    assert export._arm_text("[x] y") == "[[x] y"
    assert export._arm_text("x") == "x"
