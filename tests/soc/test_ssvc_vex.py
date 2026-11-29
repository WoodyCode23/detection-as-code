"""The SSVC tree (every path) and the OpenVEX documents."""

from __future__ import annotations

import itertools

import pytest

from soc import ssvc, vex


def all_paths():
    return itertools.product(*(ssvc.POINTS[k] for k in ("exploitation", "automatable", "technical_impact", "mission_wellbeing", "exposure")))


def test_every_path_gives_one_of_the_four_outcomes_and_a_trace():
    n = 0
    for e, a, t, m, x in all_paths():
        r = ssvc.decide(e, a, t, m, x)
        assert r.outcome in ssvc.OUTCOMES and len(r.path) >= 3
        n += 1
    assert n == 3 * 2 * 2 * 3 * 3 == 108


def test_base_tree_is_complete():
    assert len(ssvc.BASE_TREE) == 12 and set(ssvc.BASE_TREE.values()) == set(ssvc.OUTCOMES)


def test_anchor_paths():
    assert ssvc.decide("active", "yes", "total", "high", "open").outcome == "Act"
    assert ssvc.decide("active", "yes", "total", "medium", "open").outcome == "Act"
    assert ssvc.decide("active", "no", "partial", "medium", "controlled").outcome == "Attend"
    assert ssvc.decide("poc", "yes", "total", "medium", "controlled").outcome == "Attend"
    assert ssvc.decide("poc", "no", "total", "medium", "open").outcome == "Track*"
    assert ssvc.decide("none", "no", "partial", "medium", "open").outcome == "Track"
    assert ssvc.decide("none", "yes", "total", "medium", "open").outcome == "Track*"


def test_mission_moves_the_outcome_one_step():
    assert ssvc.decide("poc", "no", "total", "high", "open").outcome == "Attend"
    assert ssvc.decide("poc", "no", "total", "low", "open").outcome == "Track"
    assert ssvc.decide("none", "no", "partial", "low", "open").outcome == "Track"  # never below Track


def test_small_exposure_moves_it_down_and_act_needs_active_exploitation():
    assert ssvc.decide("active", "yes", "total", "medium", "small").outcome == "Attend"
    r = ssvc.decide("poc", "yes", "total", "high", "open")  # Attend, +1 would be Act, but there is no active exploitation
    assert r.outcome == "Attend" and any("capped at Attend" in p for p in r.path)


def test_the_outcome_never_falls_when_the_risk_rises():
    order = {o: i for i, o in enumerate(ssvc.OUTCOMES)}
    for e in ssvc.POINTS["exploitation"][:-1]:
        for a, t, m, x in itertools.product(ssvc.POINTS["automatable"], ssvc.POINTS["technical_impact"], ssvc.POINTS["mission_wellbeing"], ssvc.POINTS["exposure"]):
            nxt = ssvc.POINTS["exploitation"][ssvc.POINTS["exploitation"].index(e) + 1]
            assert order[ssvc.decide(nxt, a, t, m, x).outcome] >= order[ssvc.decide(e, a, t, m, x).outcome]
    for m1, m2 in (("low", "medium"), ("medium", "high")):
        for e, a, t, x in itertools.product(ssvc.POINTS["exploitation"], ssvc.POINTS["automatable"], ssvc.POINTS["technical_impact"], ssvc.POINTS["exposure"]):
            assert order[ssvc.decide(e, a, t, m2, x).outcome] >= order[ssvc.decide(e, a, t, m1, x).outcome]


def test_bad_values_are_refused():
    with pytest.raises(ssvc.SsvcError):
        ssvc.decide("maybe", "yes", "total", "high", "open")
    with pytest.raises(ssvc.SsvcError):
        ssvc.decide("active", "yes", "total", "huge", "open")


# ----------------------------------------------------------------------------------------------- OpenVEX
def test_statement_shapes_for_each_status():
    pid = vex.product_id("F5", "nginx", "1.24.0", "edge-proxy-01")
    assert pid == "pkg:generic/f5/nginx@1.24.0?asset=edge-proxy-01"
    na = vex.statement("CVE-2025-1", pid, "not_affected", "2026-01-01T00:00:00Z", "vulnerable_code_not_in_execute_path", "feature off")
    assert na["justification"] == "vulnerable_code_not_in_execute_path" and na["impact_statement"] == "feature off" and "action_statement" not in na
    af = vex.statement("CVE-2025-1", pid, "affected", "2026-01-01T00:00:00Z")
    assert af["action_statement"] and "justification" not in af
    ui = vex.statement("CVE-2025-1", pid, "under_investigation", "2026-01-01T00:00:00Z")
    assert set(ui) == {"vulnerability", "timestamp", "products", "status"}
    assert vex.statement("CVE-2025-1", pid, "fixed", "t")["status"] == "fixed"


def test_bad_statements_are_refused():
    with pytest.raises(ValueError):
        vex.statement("CVE-2025-1", "p", "not_affected", "t", "because")
    with pytest.raises(ValueError):
        vex.statement("CVE-2025-1", "p", "who_knows", "t")


def test_the_five_standard_justifications_and_the_kind_mapping():
    assert set(vex.JUSTIFICATIONS) == {"component_not_present", "vulnerable_code_not_present", "vulnerable_code_not_in_execute_path",
                                       "vulnerable_code_cannot_be_controlled_by_adversary", "inline_mitigations_already_exist"}
    assert set(vex.JUSTIFICATION_BY_KIND.values()) <= set(vex.JUSTIFICATIONS) and len(vex.JUSTIFICATION_BY_KIND) == 6


def test_document_shape_and_problems():
    st = vex.statement("CVE-2025-1", "pkg:generic/x@1", "affected", "2026-01-01T00:00:00Z")
    doc = vex.document("case-cve-2025-1", [st], "2026-01-01T00:00:00Z")
    assert doc["@context"] == "https://openvex.dev/ns/v0.2.0" and doc["version"] == 1 and doc["@id"].endswith("case-cve-2025-1") and "example" in doc["@id"]
    assert vex.problems(doc) == []
    bad = {**doc, "@context": "x", "statements": [{"vulnerability": {}, "products": [], "status": "not_affected"}, {"vulnerability": {"name": "c"}, "products": [{"@id": "p"}], "status": "affected", "justification": "j"}]}
    p = "\n".join(vex.problems(bad))
    assert "@context" in p and "vulnerability.name" in p and "products is required" in p and "standard justification" in p and "action_statement" in p and "only goes with not_affected" in p
    assert "statements must not be empty" in "\n".join(vex.problems({**doc, "statements": []}))
