"""The precondition checker: each kind decided by code, model verdicts only for what is left and only with a real citation."""

from __future__ import annotations

import pytest

from soc import citations, preconditions as pc
from soc.facts import build_facts
from tests.soc.conftest import NOW


def row(asset, product, version, status="in_range", profile=None):
    a = profile.asset(asset)
    sw = next(s for s in a["software"] if s["product"] == product)
    return {"asset": asset, "software": {"vendor": sw["vendor"], "product": product, "version": version}, "version_status": status, "matched_range": {}}


def facts_for(profile, *rows):
    return {"case_id": "case-x", "cve": "CVE-2025-1", "nvd": {"description": "a crafted request crashes the worker when the mp4 module is enabled"},
            "affected_assets": list(rows), "cvss": {"derived": {"privileges_required": "none", "user_interaction": "none", "attack_vector": "network"}}, "kev": {"in_kev": False}}


def one(profile, item, asset, product, version, status="in_range"):
    f = facts_for(profile, row(asset, product, version, status, profile))
    return pc.check_all([item], f, profile)[0]["per_asset"][asset]


def test_version_uses_the_nvd_range_verdict(profile):
    assert one(profile, {"kind": "version", "value": "< 1.25"}, "edge-proxy-01", "nginx", "1.24.0")["status"] == "met"
    r = one(profile, {"kind": "version", "value": "< 1.25"}, "edge-proxy-01", "nginx", "1.24.0", status="out_of_range")
    assert r["status"] == "not_met" and r["basis"] == "code"


def test_version_falls_back_to_the_checklist_expression(profile):
    r = one(profile, {"kind": "version", "value": "< 1.20"}, "edge-proxy-01", "nginx", "1.24.0", status="unknown")
    assert r["status"] == "not_met" and "outside" in r["detail"]
    assert one(profile, {"kind": "version", "value": ">= 1.0, < 1.25"}, "edge-proxy-01", "nginx", "1.24.0", status="unknown")["status"] == "met"
    assert one(profile, {"kind": "version", "value": "latest"}, "edge-proxy-01", "nginx", "1.24.0", status="unknown")["status"] == "unknown"


def test_feature_enabled_reads_config_flags_and_features(profile):
    off = one(profile, {"kind": "feature_enabled", "value": "mp4 module"}, "edge-proxy-01", "nginx", "1.24.0")
    assert off["status"] == "not_met" and off["fact"].endswith("config.mp4_module_enabled") and off["basis"] == "code"
    assert one(profile, {"kind": "feature_enabled", "value": "ngx_http_mp4_module"}, "edge-proxy-01", "nginx", "1.24.0")["status"] == "not_met"
    on = one(profile, {"kind": "feature_enabled", "value": "spoolss"}, "file-srv-01", "samba", "4.17.5")
    assert on["status"] == "met"
    feat = one(profile, {"kind": "feature_enabled", "value": "tls-auth"}, "edge-fw-01", "openvpn", "2.6.3")
    assert feat["status"] == "met" and feat["fact"].endswith("features")
    assert one(profile, {"kind": "feature_enabled", "value": "websocket compression"}, "edge-proxy-01", "nginx", "1.24.0")["status"] == "unknown"


def test_network_reachable_from_the_internet(profile):
    assert one(profile, {"kind": "network_reachable", "value": "internet"}, "edge-fw-01", "openvpn", "2.6.3")["status"] == "met"
    r = one(profile, {"kind": "network_reachable", "value": "internet"}, "wms-db-01", "postgresql", "15.2")
    assert r["status"] == "not_met" and "pivoting" in r["detail"]


def test_network_reachable_other_positions(profile):
    assert one(profile, {"kind": "network_reachable", "value": "network"}, "file-srv-01", "samba", "4.17.5")["status"] == "met"
    assert one(profile, {"kind": "network_reachable", "value": "network"}, "office-ws-pool", "7-zip", "23.01")["status"] == "unknown"
    assert one(profile, {"kind": "network_reachable", "value": "local"}, "office-ws-pool", "7-zip", "23.01")["status"] == "met"
    assert one(profile, {"kind": "network_reachable", "value": "adjacent"}, "wms-db-01", "postgresql", "15.2")["status"] == "met"
    r = one(profile, {"kind": "network_reachable", "value": "corporate"}, "wms-db-01", "postgresql", "15.2")
    assert r["status"] == "not_met" and "listens on postgres" in r["detail"]  # corporate reaches production, but only on https and smb
    assert one(profile, {"kind": "network_reachable", "value": "dmz"}, "wms-db-01", "postgresql", "15.2")["status"] == "met"
    assert one(profile, {"kind": "network_reachable", "value": "production"}, "wms-db-01", "postgresql", "15.2")["status"] == "met"
    assert one(profile, {"kind": "network_reachable", "value": "dmz"}, "backup-srv-01", "borgbackup", "1.2.4")["status"] == "not_met"  # nothing opens connections into management
    assert one(profile, {"kind": "network_reachable", "value": "carrier pigeon"}, "wms-db-01", "postgresql", "15.2")["status"] == "unknown"


def test_privileges(profile):
    assert one(profile, {"kind": "privileges", "value": "none"}, "file-srv-01", "samba", "4.17.5")["status"] == "met"
    assert one(profile, {"kind": "privileges", "value": "unauthenticated"}, "file-srv-01", "samba", "4.17.5")["status"] == "met"
    r = one(profile, {"kind": "privileges", "value": "low"}, "file-srv-01", "samba", "4.17.5")
    assert r["status"] == "unknown" and r["basis"] == "none"


def test_user_interaction(profile):
    assert one(profile, {"kind": "user_interaction", "value": "none"}, "file-srv-01", "samba", "4.17.5")["status"] == "met"
    assert one(profile, {"kind": "user_interaction", "value": "required"}, "office-ws-pool", "7-zip", "23.01")["status"] == "met"
    r = one(profile, {"kind": "user_interaction", "value": "required"}, "wms-app-01", "jenkins", "2.401.1")
    assert r["status"] == "unknown"  # jenkins has no interactive_users flag
    r = one(profile, {"kind": "user_interaction", "value": "required"}, "ad-dc-01", "windows_server_2022", "10.0.20348")
    assert r["status"] == "not_met" and "no interactive" in r["detail"]


def test_control_absent(profile):
    waf = one(profile, {"kind": "control_absent", "value": "WAF"}, "web-portal-01", "tomcat", "9.0.71")
    assert waf["status"] == "not_met" and waf["fact"] == "control:ctl-waf"
    assert one(profile, {"kind": "control_absent", "value": "web application firewall"}, "file-srv-01", "samba", "4.17.5")["status"] == "met"
    monitor_only = one(profile, {"kind": "control_absent", "value": "egress filtering"}, "wms-app-01", "jenkins", "2.401.1")
    assert monitor_only["status"] == "met" and "only monitors" in monitor_only["detail"]
    assert one(profile, {"kind": "control_absent", "value": "logging"}, "edge-fw-01", "openvpn", "2.6.3")["status"] == "met"
    assert one(profile, {"kind": "control_absent", "value": "magic shield"}, "edge-fw-01", "openvpn", "2.6.3")["status"] == "unknown"


def test_unknown_kinds_and_quote_verification(profile):
    f = facts_for(profile, row("edge-proxy-01", "nginx", "1.24.0", profile=profile))
    out = pc.check_all([{"id": "p1", "kind": "telepathy", "value": "x", "source_quote": "when the mp4 module is enabled"}, {"id": "p2", "kind": "version", "value": "<1.25", "source_quote": "not in the advisory at all"}], f, profile)
    assert out[0]["per_asset"]["edge-proxy-01"]["status"] == "unknown" and out[0]["kind"] == "unknown_kind"
    assert out[0]["quote_verified"] is True and out[1]["quote_verified"] is False
    assert pc.verify_quote("", "anything") is False


def test_ids_are_made_unique(profile):
    items = pc.normalise_items([{"id": "p1", "kind": "version"}, {"id": "p1", "kind": "privileges"}, {"kind": "version"}])
    assert len({i["id"] for i in items}) == 3


# ----------------------------------------------------------------------------------------------- model judgements
@pytest.fixture()
def samba(profile, client):
    f = build_facts("CVE-2025-90002", profile, client, now=NOW)
    items = [{"id": "p1", "kind": "version", "value": "< 4.19.5"}, {"id": "p2", "kind": "privileges", "value": "low"}, {"id": "p3", "kind": "network_reachable", "value": "network"}]
    return f, pc.check_all(items, f, profile)


def test_open_questions_list_only_what_code_could_not_decide(samba):
    f, checked = samba
    qs = pc.open_questions(checked)
    assert [(q["precondition_id"], q["asset"]) for q in qs] == [("p2", "file-srv-01")]


def test_a_model_verdict_with_a_real_citation_is_accepted(profile, samba):
    f, checked = samba
    rej = pc.apply_judgements(checked, [{"precondition_id": "p2", "asset": "file-srv-01", "verdict": "met", "fact_cited": "asset:file-srv-01.zone", "reason": "any domain user"}], f, profile)
    assert rej == []
    r = checked[1]["per_asset"]["file-srv-01"]
    assert r["status"] == "met" and r["basis"] == "model" and r["fact"] == "asset:file-srv-01.zone" and "corporate" in r["detail"]
    assert checked[1]["status"] == "met"


def test_a_verdict_without_a_citation_or_with_an_invented_one_is_thrown_away(profile, samba):
    f, checked = samba
    rej = pc.apply_judgements(checked, [{"precondition_id": "p2", "verdict": "not_met", "fact_cited": "", "reason": "trust me"},
                                        {"precondition_id": "p2", "verdict": "met", "fact_cited": "asset:file-srv-01.software.samba.config.totally_made_up", "reason": "x"}], f, profile)
    assert len(rej) == 2 and all("does not exist" in r["rejected"] for r in rej)
    assert checked[1]["per_asset"]["file-srv-01"]["status"] == "unknown"


def test_a_model_cannot_overturn_what_code_decided(profile, samba):
    f, checked = samba
    rej = pc.apply_judgements(checked, [{"precondition_id": "p1", "asset": "file-srv-01", "verdict": "not_met", "fact_cited": "facts.cve", "reason": "x"}], f, profile)
    assert rej and "code already decided" in rej[0]["rejected"]
    assert checked[0]["per_asset"]["file-srv-01"]["status"] == "met" and checked[0]["per_asset"]["file-srv-01"]["basis"] == "code"


def test_bad_judgements_are_rejected_with_a_reason(profile, samba):
    f, checked = samba
    rej = pc.apply_judgements(checked, [{"precondition_id": "p9", "verdict": "met", "fact_cited": "facts.cve"}, {"precondition_id": "p2", "verdict": "maybe", "fact_cited": "facts.cve"},
                                        {"precondition_id": "p2", "asset": "no-such", "verdict": "met", "fact_cited": "facts.cve"}], f, profile)
    assert [r["rejected"] for r in rej] == ["no such precondition", "verdict must be met, not_met or unknown", "no such asset in this case"]


def test_asset_verdicts(profile, client):
    f = build_facts("CVE-2025-90005", profile, client, now=NOW)
    checked = pc.check_all([{"id": "p1", "kind": "version", "value": ">= 9.0.0, < 10.0.0"}, {"id": "p2", "kind": "feature_enabled", "value": "public dashboards"}], f, profile)
    v = pc.asset_verdicts(checked, f)
    assert v["telematics-ingest-01"]["verdict"] == "ruled_out" and v["telematics-ingest-01"]["justification"] == "vulnerable_code_not_present"
    assert v["monitor-01"]["verdict"] == "ruled_out" and v["monitor-01"]["justification"] == "vulnerable_code_not_in_execute_path" and v["monitor-01"]["kind"] == "feature_enabled"
    f3 = build_facts("CVE-2025-90003", profile, client, now=NOW)
    ok = pc.check_all([{"id": "p1", "kind": "version", "value": ""}, {"id": "p2", "kind": "network_reachable", "value": "internet"}], f3, profile)
    assert pc.asset_verdicts(ok, f3)["edge-fw-01"]["verdict"] == "exploitable"
    f2 = build_facts("CVE-2025-90002", profile, client, now=NOW)
    op = pc.check_all([{"id": "p1", "kind": "privileges", "value": "low"}], f2, profile)
    assert pc.asset_verdicts(op, f2)["file-srv-01"] == {"verdict": "open", "unknown_items": ["p1"]}


def test_a_missing_version_item_does_not_hide_an_out_of_range_asset(profile, client):
    f = build_facts("CVE-2025-90005", profile, client, now=NOW)
    v = pc.asset_verdicts(pc.check_all([], f, profile), f)
    assert v["telematics-ingest-01"]["verdict"] == "ruled_out" and v["monitor-01"]["verdict"] == "open"


def test_citation_forms(profile, client):
    f = build_facts("CVE-2025-90003", profile, client, now=NOW)
    ok = ["facts.kev.in_kev", "facts.affected_assets.0.version_status", "asset:edge-fw-01.zone", "asset:edge-fw-01.software.openvpn.version", "asset:edge-fw-01.software.openvpn.features.0",
          "control:ctl-waf", "zone:dmz", "policy.patch_sla_days.Act", "asset:edge-fw-01"]
    for ref in ok:
        assert citations.resolve(ref, f, profile)[0], ref
    for ref in ["", "facts.nothing", "asset:ghost.zone", "control:none", "zone:moon", "policy.x", "random text", None, 5, "facts." + "a" * 300]:
        assert citations.resolve(ref, f, profile)[0] is False, ref
    assert citations.resolve("asset:edge-fw-01.software.openvpn.version", f, profile)[1] == "2.6.3"
