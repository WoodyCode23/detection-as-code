"""The facts pack: built by code only, from NVD, CVSS, CWE, KEV, EPSS fixtures and the company profile."""

from __future__ import annotations

import pytest

from intel.http import FetchError
from soc import cvss, versions
from soc.facts import FactsError, build_facts, case_id_for
from tests.soc.conftest import NOW


def test_a_cve_pack_has_every_section(profile, client):
    f = build_facts("CVE-2025-90003", profile, client, now=NOW)
    assert f["case_id"] == "case-cve-2025-90003" and f["kind"] == "cve" and f["generated"] == NOW
    assert f["nvd"]["found"] and "tls-auth" in f["nvd"]["description"]
    assert f["cvss"]["score"] == 9.8 and f["cvss"]["severity"] == "CRITICAL"
    assert f["cvss"]["fields"]["attack_vector"] == "network" and f["cvss"]["fields"]["privileges_required"] == "none"
    assert f["cvss"]["derived"] == {"attack_vector": "network", "privileges_required": "none", "user_interaction": "none"}
    assert f["cwe"] == ["CWE-787"]
    assert f["kev"]["in_kev"] is True and f["kev"]["ransomware_use"] is True
    assert f["epss"] == {"probability": 0.72, "percentile": 0.99}
    assert f["exploit_metadata"]["nvd_exploit_tagged_references"] == 0 and "no exploit code" in f["exploit_metadata"]["note"]


def test_affected_assets_come_from_the_profile_with_a_code_version_verdict(profile, client):
    f = build_facts("CVE-2025-90003", profile, client, now=NOW)
    assert [(r["asset"], r["version_status"]) for r in f["affected_assets"]] == [("edge-fw-01", "in_range")]
    row = f["affected_assets"][0]
    assert row["zone"] == "internet_edge" and row["exposure"] == "internet" and row["software"]["version"] == "2.6.3"
    nginx = build_facts("CVE-2025-90001", profile, client, now=NOW)["affected_assets"]
    assert {r["asset"]: r["version_status"] for r in nginx} == {"edge-proxy-01": "in_range", "depot-scan-gw-01": "in_range"}
    g = build_facts("CVE-2025-90005", profile, client, now=NOW)["affected_assets"]
    assert {r["asset"]: r["version_status"] for r in g} == {"telematics-ingest-01": "out_of_range", "monitor-01": "in_range"}


def test_a_cve_with_no_matching_software(profile, client):
    f = build_facts("CVE-2025-90006", profile, client, now=NOW)
    assert f["affected_assets"] == [] and any("no company software" in n for n in f["notes"])
    assert f["kev"] == {"in_kev": False} and f["epss"] is None


def test_a_cve_nvd_does_not_know_still_builds_a_pack(profile, client):
    f = build_facts("CVE-2025-99999", profile, client, now=NOW)
    assert f["nvd"]["found"] is False and f["affected_assets"] == [] and any("NVD has no record" in n for n in f["notes"])


def test_bad_ids_are_refused(profile, client):
    with pytest.raises(FactsError):
        build_facts("not-a-cve", profile, client)


def test_a_failing_kev_feed_is_reported_not_guessed(profile):
    class Down:
        def get_json(self, url, params=None, ttl=0, headers=None):
            if "known_exploited" in url:
                raise FetchError("down", status=503)
            from soc.facts import FixtureClient
            from tests.soc.conftest import FIXTURES
            return FixtureClient(FIXTURES).get_json(url, params)
    f = build_facts("CVE-2025-90003", profile, Down(), now=NOW)
    assert f["kev"] == {"in_kev": None} and any("KEV" in n for n in f["notes"])


def test_exploit_references_are_counted_as_metadata_only(profile, client):
    f = build_facts("CVE-2025-90002", profile, client, now=NOW)
    assert f["exploit_metadata"]["nvd_exploit_tagged_references"] == 1
    assert "http" not in str(f["exploit_metadata"])  # no link to exploit material is kept


def test_a_watch_event_for_a_cve_and_for_a_disclosure(profile, client):
    f = build_facts({"kind": "kev_added", "cve": "CVE-2025-90003", "ts": "x"}, profile, client, now=NOW)
    assert f["cve"] == "CVE-2025-90003" and f["event"]["kind"] == "kev_added"
    d = build_facts({"kind": "disclosure", "vendor": "Samba", "title": "Printing issue", "summary": "samba spoolss service"}, profile, client, now=NOW)
    assert d["kind"] == "disclosure" and d["case_id"].startswith("case-disc-") and any(r["asset"] == "file-srv-01" for r in d["affected_assets"])
    assert all(r["version_status"] == "unknown" for r in d["affected_assets"])
    assert d["case_id"] == case_id_for(event={"kind": "disclosure", "vendor": "Samba", "title": "Printing issue", "summary": "samba spoolss service"})


def test_cvss_vector_parsing():
    p = cvss.parse_vector("CVSS:3.1/AV:L/AC:H/PR:L/UI:R/S:C/C:H/I:L/A:N")
    assert p["version"] == "3.1" and p["fields"]["attack_vector"] == "local" and p["fields"]["scope"] == "changed" and p["fields"]["availability"] == "none"
    assert cvss.privileges("CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:N/I:N/A:N") == "high"
    assert cvss.user_interaction("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:U/C:N/I:N/A:N") == "required"
    v2 = cvss.parse_vector("AV:N/AC:L/Au:N/C:P/I:P/A:P")
    assert v2["version"] == "2.0" and cvss.privileges("AV:N/AC:L/Au:S/C:P/I:P/A:P") == "low"
    v4 = cvss.parse_vector("CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N")
    assert v4["fields"]["vuln_confidentiality"] == "high"
    for junk in ("", "nonsense", "AV", None, "x" * 400):
        assert cvss.parse_vector(junk) == {}
    assert cvss.attack_vector("") == "unknown"


def test_version_comparison_and_ranges():
    assert versions.compare("9.0.71", "9.0.9") == 1 and versions.compare("2.6.3", "2.6.3") == 0 and versions.compare("1.0rc1", "1.0") == -1
    assert versions.compare("garbage", "1.0") is None
    assert versions.in_range("2.6.3", "2.4.0", "", "2.6.8", "") is True
    assert versions.in_range("2.6.9", "2.4.0", "", "2.6.8", "") is False
    assert versions.in_range("23.01", end_excl="24.07") is True and versions.in_range("24.07", end_excl="24.07") is False
    assert versions.in_range("weird", end_excl="1.0") is None
    assert versions.in_range("1.0") is True  # no bounds: every version
    assert versions.parse_expression("< 1.20.2") == [{"start_incl": "", "start_excl": "", "end_incl": "", "end_excl": "1.20.2"}]
    assert versions.parse_expression(">=1.0, <1.4")[0]["start_incl"] == "1.0"
    assert versions.parse_expression("1.0 to 1.4")[0]["end_incl"] == "1.4"
    assert versions.parse_expression("whenever") is None
