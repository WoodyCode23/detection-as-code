"""The fictional company profile: schema, cross references, the intel stack mapping, reachability."""

from __future__ import annotations

import copy

import pytest
import yaml

from company import CompanyError, load_profile, profile_problems, validate_profile
from company.loader import PROFILE_PATH


@pytest.fixture()
def raw():
    return yaml.safe_load(PROFILE_PATH.read_text(encoding="utf-8"))


def test_the_committed_profile_is_valid_and_sized(profile):
    assert 15 <= len(profile.assets) <= 25
    assert profile.name == "Corranmoor Freight and Logistics"
    assert set(profile.zone_ids()) >= {"internet", "internet_edge", "dmz", "corporate", "production", "management"}
    assert set(profile.organisation["patch_sla_days"]) == {"Track", "Track*", "Attend", "Act"}
    assert profile.sla_days("Act") < profile.sla_days("Attend") < profile.sla_days("Track*") < profile.sla_days("Track")


def test_every_asset_has_versioned_software_and_the_controls_are_mapped(profile):
    for a in profile.assets:
        assert a["software"] and all(s["version"] for s in a["software"])
    types = {c["type"] for c in profile.data["controls"]}
    assert types == {"edr", "waf", "mfa", "segmentation", "egress_filtering", "logging"}
    assert profile.controls_for("edge-proxy-01")[0]["type"] in types


def test_exploitability_flags_exist_on_the_software(profile):
    flags = [k for a in profile.assets for s in a["software"] for k in s.get("config", {})]
    assert len(flags) >= 30 and "smb_signing_required" in flags and "spoolss_enabled" in flags


def test_assets_map_onto_the_intel_stack_model(profile):
    stack = profile.intel_assets()
    assert len(stack) == len(profile.assets)
    assert {a.exposure for a in stack} <= {"internet", "lan", "isolated"}
    assert any(s.cpe for a in stack for s in a.software)


def test_it_is_clearly_fictional(profile):
    text = PROFILE_PATH.read_text(encoding="utf-8")
    assert "FICTIONAL" in text
    for t in profile.data["teams"]:
        assert t["mailbox"].endswith(".example")
    assert "\u2014" not in text


def test_reachability_is_directed_and_chained(profile):
    assert profile.reachable_from("internet", "dmz")["reachable"]
    chain = profile.reachable_from("internet", "production")
    assert chain["reachable"] and chain["path"][0] == "internet" and chain["path"][-1] == "production" and len(chain["path"]) > 2
    assert not profile.reachable_from("dmz", "management")["reachable"]
    assert profile.reachable_from("dmz", "dmz")["reachable"]
    assert profile.direct_services("internet", "internet_edge") == ["https", "vpn"]


def test_validation_reports_every_problem_at_once(raw):
    bad = copy.deepcopy(raw)
    bad["assets"][0]["zone"] = "moon"
    bad["assets"][1]["owner_team"] = "ghosts"
    bad["controls"][0]["covers"].append("nonexistent-asset")
    bad["teams"][0]["lead"] = "p-nobody"
    problems = profile_problems(bad)
    joined = "\n".join(problems)
    assert "unknown zone moon" in joined and "unknown owner team ghosts" in joined and "nonexistent-asset" in joined and "p-nobody" in joined
    with pytest.raises(CompanyError) as exc:
        validate_profile(bad)
    assert len(exc.value.problems) >= 4


def test_schema_errors_come_first(raw):
    bad = copy.deepcopy(raw)
    del bad["organisation"]["patch_sla_days"]["Act"]
    bad["assets"][0]["criticality"] = 9
    assert any("Act" in p for p in profile_problems(bad)) and any("criticality" in p or "9" in p for p in profile_problems(bad))


def test_duplicate_ids_and_internet_in_the_wrong_zone_are_refused(raw):
    bad = copy.deepcopy(raw)
    bad["assets"][1]["id"] = bad["assets"][0]["id"]
    bad["assets"][2]["exposure"] = "internet"
    bad["assets"][2]["zone"] = "production"
    p = "\n".join(profile_problems(bad))
    assert "duplicate asset id" in p and "internet exposure only fits" in p


def test_a_bad_cpe_is_caught_through_the_intel_model(raw):
    bad = copy.deepcopy(raw)
    bad["assets"][0]["software"][0]["cpe"] = "not-a-cpe"
    assert any("intel stack model" in p for p in profile_problems(bad))


def test_loader_reads_a_given_path(tmp_path, raw):
    p = tmp_path / "p.yaml"
    p.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert load_profile(p).name == raw["organisation"]["name"]
