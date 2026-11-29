"""Navigator export, the vendored MITRE vocabularies, and the lint checks built on them."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from dac import cli, lint, navigator, vocab
from dac.rules import REPO_ROOT, Rule, RuleTest, load_rules


# --- helpers --------------------------------------------------------------------------------------------------


def make_rule(name, techniques, tests=(), status="experimental", tables=("SecurityEvent",), **extra) -> Rule:
    data = {
        "name": name,
        "status": status,
        "severity": "High",
        "mitre": {"tactics": ["Execution"], "techniques": list(techniques)},
        "data_sources": [{"table": t, "requirements": "x"} for t in tables],
    }
    data.update(extra)
    rule = Rule(path=REPO_ROOT / "detections" / "x" / name.replace(" ", "_") / "rule.yaml", data=data)
    for kind, tname in tests:
        rule.tests.append(RuleTest(name=tname, kind=kind, sample_path=Path("s.json")))
    return rule


def by_id(layer: dict) -> dict:
    return {t["techniqueID"]: t for t in layer["techniques"]}


# --- navigator layers -------------------------------------------------------------------------------------------


def test_scores_count_rules_and_subtechniques_separately():
    rules = [
        make_rule("Rule A", ["T1059", "T1059.001"]),
        make_rule("Rule B", ["T1059.001"]),
        make_rule("Rule C", ["T1059.001", "T1105"]),
    ]
    layer = navigator.build_layers(rules)["coverage"]
    techniques = by_id(layer)
    assert techniques["T1059"]["score"] == 1
    assert techniques["T1059.001"]["score"] == 3
    assert techniques["T1105"]["score"] == 1


def test_comment_lists_rule_names_and_status():
    rules = [make_rule("Rule A", ["T1105"], status="stable"), make_rule("Rule B", ["T1105"], status="deprecated")]
    comment = by_id(navigator.build_layers(rules)["coverage"])["T1105"]["comment"]
    assert "Rule A [stable, High]" in comment
    assert "Rule B [deprecated, High]" in comment


def test_known_gaps_are_marked_from_known_gap_tests_only():
    rules = [
        make_rule("Rule A", ["T1105"], tests=[("true_positive", "tp"), ("known_gap", "misses renamed binary"), ("known_gap", "misses wsl")]),
        make_rule("Rule B", ["T1059"], tests=[("true_positive", "tp"), ("benign", "quiet")]),
    ]
    layers = navigator.build_layers(rules)
    gaps = by_id(layers["gaps"])
    assert set(gaps) == {"T1105"}
    assert gaps["T1105"]["score"] == 2
    assert "misses renamed binary" in gaps["T1105"]["comment"]
    cov = by_id(layers["coverage"])
    assert "Known gaps (2)" in cov["T1105"]["comment"]
    assert "Known gaps" not in cov["T1059"]["comment"]
    assert {"name": "known gaps", "value": "0"} in cov["T1059"]["metadata"]


def test_telemetry_layer_counts_distinct_tables():
    rules = [
        make_rule("Rule A", ["T1105"], tables=("SecurityEvent",), ),
        make_rule("Rule B", ["T1105"], tables=("Syslog",)),
        make_rule("Rule C", ["T1059"], tables=("SecurityEvent",)),
    ]
    tel = by_id(navigator.build_layers(rules)["telemetry"])
    assert tel["T1105"]["score"] == 2
    assert tel["T1059"]["score"] == 1
    assert "Syslog" in tel["T1105"]["comment"]


def test_telemetry_comment_includes_data_components():
    rule = make_rule("Rule A", ["T1105"])
    rule.data["data_sources"][0]["data_components"] = ["Process Creation"]
    rule.data["data_sources"][0]["event_ids"] = [4688]
    comment = by_id(navigator.build_layers([rule])["telemetry"])["T1105"]["comment"]
    assert "Process Creation" in comment and "4688" in comment


def test_revoked_ids_are_translated_to_the_current_release():
    rules = [make_rule("Rule A", ["T1562.001"]), make_rule("Rule B", ["T1562.001"])]
    cov = by_id(navigator.build_layers(rules)["coverage"])
    assert "T1562.001" not in cov
    assert cov["T1685"]["score"] == 2
    assert "written as T1562.001" in cov["T1685"]["comment"]
    assert navigator.translations(rules) == {"T1562.001": ["T1685"]}


def test_keep_ids_leaves_ids_alone_and_says_attack_18():
    layer = navigator.build_layers([make_rule("Rule A", ["T1562.001"])], keep_ids=True)["coverage"]
    assert "T1562.001" in by_id(layer)
    assert layer["versions"]["attack"] == navigator.AS_WRITTEN_ATTACK_VERSION


def test_two_old_ids_with_one_successor_count_the_rule_once():
    # T1070.001 and T1070.002 have different successors, so use the same id twice through a fake rule
    rule = make_rule("Rule A", ["T1562.001", "T1562.001"])
    assert by_id(navigator.build_layers([rule])["coverage"])["T1685"]["score"] == 1


def test_repo_layers_are_valid_and_cover_every_rule():
    rules = load_rules()
    layers = navigator.build_layers(rules)
    assert set(layers) == {"coverage", "gaps", "telemetry"}
    for name, layer in layers.items():
        assert navigator.validate_layer(layer) == [], name
    mapped = {t for r in rules for raw in r.data["mitre"]["techniques"] for t, _ in navigator.resolve_technique(raw, False)}
    assert set(by_id(layers["coverage"])) == mapped
    # every technique id in the layers exists in the current ATT&CK release
    assert all(vocab.technique_status(t) == "active" for t in mapped)


def test_cli_writes_and_validates(tmp_path, capsys):
    out = tmp_path / "nav"
    assert cli.main(["navigator", "--out", str(out)]) == 0
    assert sorted(p.name for p in out.glob("*.json")) == ["coverage.layer.json", "gaps.layer.json", "telemetry.layer.json"]
    assert cli.main(["navigator", "--validate", str(out)]) == 0
    layer = json.loads((out / "coverage.layer.json").read_text(encoding="utf-8"))
    assert layer["versions"]["layer"] == "4.5" and layer["domain"] == "enterprise-attack"


def test_cli_validate_fails_on_broken_file(tmp_path, capsys):
    (tmp_path / "bad.layer.json").write_text(json.dumps({"name": "x"}), encoding="utf-8")
    assert cli.main(["navigator", "--validate", str(tmp_path)]) == 1
    assert "domain" in capsys.readouterr().out


def test_cli_validate_fails_on_empty_dir(tmp_path):
    assert cli.main(["navigator", "--validate", str(tmp_path)]) == 1


# --- layer shape validator ----------------------------------------------------------------------------------------


@pytest.fixture
def good_layer():
    return navigator.build_layers([make_rule("Rule A", ["T1105"])])["coverage"]


@pytest.mark.parametrize(
    "mutate,expect",
    [
        (lambda d: d.pop("name"), "name"),
        (lambda d: d.update(domain="windows"), "domain"),
        (lambda d: d["versions"].update(layer="4.4"), "versions.layer"),
        (lambda d: d["versions"].update(navigator="4.8.0"), "versions.navigator"),
        (lambda d: d["versions"].pop("navigator"), "versions.navigator"),
        (lambda d: d.update(sorting=7), "sorting"),
        (lambda d: d["gradient"].update(maxValue=0), "maxValue"),
        (lambda d: d["gradient"].update(colors=["#fff"]), "gradient.colors"),
        (lambda d: d["techniques"][0].update(techniqueID="1105"), "techniqueID"),
        (lambda d: d["techniques"][0].update(score="3"), "score"),
        (lambda d: d["techniques"][0].update(color="red"), "color"),
        (lambda d: d["techniques"][0].update(metadata=[{"name": "x"}]), "metadata"),
        (lambda d: d["techniques"][0].update(links=[{"label": "x", "url": "example.com"}]), "url"),
        (lambda d: d["techniques"].append(copy.deepcopy(d["techniques"][0])), "duplicate"),
        (lambda d: d["layout"].update(layout="wide"), "layout.layout"),
    ],
)
def test_validator_catches_shape_errors(good_layer, mutate, expect):
    mutate(good_layer)
    errors = navigator.validate_layer(good_layer)
    assert errors and any(expect in e for e in errors), errors


def test_validator_accepts_dividers_and_the_spec_example():
    doc = {
        "name": "example layer",
        "versions": {"attack": "18", "navigator": "5.2.0", "layer": "4.5"},
        "domain": "enterprise-attack",
        "techniques": [
            {"techniqueID": "T1053", "tactic": "privilege-escalation",
             "metadata": [{"name": "a", "value": "b"}, {"divider": True}, {"name": "c", "value": "d"}]},
            {"techniqueID": "T1110.001", "score": 100, "links": [{"label": "n", "url": "https://github.com/mitre-attack/attack-navigator"}]},
        ],
        "gradient": {"colors": ["#ff6666", "#ffe766", "#8ec843"], "minValue": 0, "maxValue": 100},
    }
    assert navigator.validate_layer(doc) == []


def test_validator_rejects_non_object():
    assert navigator.validate_layer([]) == ["layer must be a JSON object"]


# --- vendored vocabularies ----------------------------------------------------------------------------------------


def test_atlas_vocab_records_its_source_and_has_expected_shape():
    a = vocab.atlas()
    src = a["source"]
    assert src["url"].startswith("https://raw.githubusercontent.com/mitre-atlas/atlas-data/")
    assert src["release"] and src["licence"].startswith("Apache-2.0")
    ids = vocab.atlas_ids()
    assert len(ids) > 100
    assert all(vocab.ATLAS_ID.match(i) for i in ids)
    assert ids["AML.T0081"] == "Modify AI Agent Configuration"
    assert ids["AML.T0105"] == "Escape to Host"


def test_attack_vocab_records_its_source_and_has_expected_shape():
    a = vocab.attack()
    assert a["source"]["attack_version"] and "Terms of Use" in a["source"]["licence"]
    assert all(vocab.ATTACK_ID.match(t) for t in a["techniques"])
    assert "Process Creation" in vocab.data_component_names()
    assert vocab.technique_status("T1003.001") == "active"
    assert vocab.technique_status("T1562.001") == "revoked"
    assert vocab.technique_status("T9999") == "unknown"
    # a revoked id must not also be listed as active
    assert not set(a["revoked"]) & set(a["techniques"])


def test_build_attack_vocab_from_a_small_bundle():
    def pat(i, ext, name, **kw):
        return {"type": "attack-pattern", "id": f"attack-pattern--{i}", "name": name,
                "external_references": [{"source_name": "mitre-attack", "external_id": ext}], **kw}

    bundle = {"objects": [
        {"type": "x-mitre-collection", "id": "x-mitre-collection--1", "x_mitre_version": "99.1"},
        pat("a", "T0001", "Active one"),
        pat("b", "T0002", "Old", revoked=True),
        pat("c", "T0003", "New"),
        pat("d", "T0004", "Retired", x_mitre_deprecated=True),
        pat("e", "T0005", "Revoked without link", revoked=True),
        {"type": "relationship", "id": "relationship--1", "relationship_type": "revoked-by", "source_ref": "attack-pattern--b", "target_ref": "attack-pattern--c"},
        {"type": "x-mitre-data-component", "id": "x-mitre-data-component--1", "name": "Process Creation",
         "external_references": [{"source_name": "mitre-attack", "external_id": "DC0032"}]},
        {"type": "x-mitre-data-component", "id": "x-mitre-data-component--2", "name": "Gone", "x_mitre_deprecated": True,
         "external_references": [{"source_name": "mitre-attack", "external_id": "DC0999"}]},
    ]}
    v = vocab.build_attack_vocab(bundle, "https://example.test/x.json", "2026-01-01")
    assert v["source"]["attack_version"] == "99.1"
    assert set(v["techniques"]) == {"T0001", "T0003"}
    assert v["revoked"] == {"T0002": ["T0003"]}
    assert v["deprecated"] == ["T0004", "T0005"]
    assert v["data_components"] == [{"id": "DC0032", "name": "Process Creation"}]


def test_build_atlas_vocab_from_a_small_release():
    raw = {
        "format-version": "6.2.0",
        "collection": {"version": "2099.01"},
        "techniques": {
            "AML.T0002": {"id": "AML.T0002", "name": "Second"},
            "AML.T0001": {"id": "AML.T0001", "name": "First"},
            "AML.T0003": {"id": "AML.T0003", "name": "Gone", "deprecated": True},
        },
    }
    v = vocab.build_atlas_vocab(raw, "https://example.test/a.yaml", "2026-01-01")
    assert [t["id"] for t in v["techniques"]] == ["AML.T0001", "AML.T0002"]
    assert v["source"]["release"] == "2099.01" and v["source"]["format_version"] == "6.2.0"


# --- lint with the vocabularies -------------------------------------------------------------------------------------


def _first_ai_rule() -> Rule:
    return next(r for r in load_rules() if "agent_config_tamper" in r.rel_path)


def _lint_one(rule: Rule) -> list[str]:
    return lint.lint_rules([rule])


def test_lint_accepts_the_repo_rules():
    assert lint.lint_rules(load_rules()) == []


def test_lint_rejects_unknown_atlas_id():
    rule = _first_ai_rule()
    rule.data["atlas"] = ["AML.T9999"]
    errors = _lint_one(rule)
    assert any("AML.T9999" in e and "ATLAS" in e for e in errors)


def test_lint_rejects_malformed_atlas_id_through_the_schema():
    rule = _first_ai_rule()
    rule.data["atlas"] = ["T1059"]
    assert any("atlas" in e for e in _lint_one(rule))


def test_lint_rejects_unknown_data_component():
    rule = _first_ai_rule()
    rule.data["data_sources"][0]["data_components"] = ["Process: Process Creation"]
    errors = _lint_one(rule)
    assert any("data component" in e for e in errors)


def test_lint_rejects_unknown_technique_id():
    rule = _first_ai_rule()
    rule.data["mitre"]["techniques"] = ["T9999"]
    assert any("T9999" in e and "not an ATT&CK technique" in e for e in _lint_one(rule))


def test_lint_allows_revoked_technique_ids_when_attack_version_is_older():
    rule = _first_ai_rule()
    rule.data["mitre"]["techniques"] = ["T1562.001"]
    rule.data["mitre"]["attack_version"] = "18"
    assert not any("T1562.001" in e for e in _lint_one(rule))


def test_every_ai_agent_atlas_mapping_is_explained_in_the_description():
    mapped = [r for r in load_rules() if r.data.get("atlas")]
    assert len(mapped) >= 6
    for r in mapped:
        for a in r.data["atlas"]:
            assert a in r.data["description"], f"{r.rel_path}: {a} is not explained in the description"
        assert r.rel_path.startswith("detections/ai_agents/")
