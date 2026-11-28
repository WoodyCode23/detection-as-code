import datetime as dt

import pytest

from intel.feeds import csaf, epss, kev, nvd, osv
from intel.http import FetchError

from conftest import FakeClient, load_json, load_text


# ---- KEV -------------------------------------------------------------------

def test_kev_parse_fixture():
    entries = kev.parse(load_json("kev.json"))
    assert len(entries) == 5
    by = kev.by_cve(entries)
    syn = by["CVE-2024-10441"]
    assert syn.vendor == "Synology"
    assert syn.ransomware is True
    assert syn.date_added == dt.date(2026, 11, 18)
    assert by["CVE-2026-120705"].ransomware is False


def test_kev_parse_is_defensive():
    assert kev.parse(None) == []
    assert kev.parse({"vulnerabilities": "nope"}) == []
    junk = {"vulnerabilities": [None, 7, {"cveID": "not-a-cve"}, {"cveID": "CVE-2024-0001", "dateAdded": "garbage", "vendorProject": "x" * 5000}]}
    out = kev.parse(junk)
    assert len(out) == 1 and out[0].date_added is None and len(out[0].vendor) <= 120


# ---- NVD -------------------------------------------------------------------

def test_nvd_parse_cves_fixture():
    cves, total = nvd.parse_cves(load_json("nvd_cves.json"))
    assert total == 37 and len(cves) == 2
    c = cves[0]
    assert c.cve == "CVE-2007-2768"
    assert c.cvss == 4.3 and c.vector.startswith("AV:N")
    assert "OpenSSH" in c.description


def test_nvd_prefers_newest_cvss_and_primary_source():
    metrics = {
        "cvssMetricV31": [
            {"type": "Secondary", "cvssData": {"baseScore": 5.0, "baseSeverity": "MEDIUM"}},
            {"type": "Primary", "cvssData": {"baseScore": 9.8, "baseSeverity": "CRITICAL", "vectorString": "CVSS:3.1/AV:N"}},
        ],
        "cvssMetricV2": [{"type": "Primary", "cvssData": {"baseScore": 7.5}}],
    }
    score, sev, vec = nvd._best_metric(metrics)
    assert (score, sev) == (9.8, "CRITICAL") and vec.startswith("CVSS:3.1")


def test_nvd_parse_drops_rejected_and_junk():
    data = {"totalResults": 3, "vulnerabilities": [
        {"cve": {"id": "CVE-2024-0001", "vulnStatus": "Rejected"}},
        {"cve": {"id": "CVE-2024-0002", "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 99}}]}}},
        {"cve": {"id": "oops"}},
        "string",
    ]}
    cves, total = nvd.parse_cves(data)
    assert [c.cve for c in cves] == ["CVE-2024-0002"]
    assert cves[0].cvss is None  # out-of-range score is ignored, not trusted
    assert nvd.parse_cves("garbage") == ([], 0)


def test_nvd_parse_cpes_fixture():
    products, total = nvd.parse_cpes(load_json("nvd_cpes.json"))
    assert total == 311 and len(products) == 3
    assert products[0].cpe_name == "cpe:2.3:a:openbsd:openssh:-:*:*:*:*:*:*:*"
    assert products[0].title == "OpenBSD OpenSSH"


def test_nvd_query_by_cpe_name_and_fallback():
    page = load_json("nvd_cves.json")
    page["totalResults"] = 2
    fc = FakeClient([("cpeName=", FetchError("nope", 404)), ("virtualMatchString=", page)])
    n = nvd.Nvd(fc, api_key="")
    got = n.cves_for_cpe("cpe:2.3:a:openbsd:openssh:9.1:*:*:*:*:*:*:*")
    assert len(got) == 2
    assert fc.calls[0][1].count("cpeName=") == 1 and "virtualMatchString=" in fc.calls[1][1]


def test_nvd_pagination_and_rate_limit_interval():
    page = load_json("nvd_cves.json")
    page["totalResults"] = 400
    fc = FakeClient([("cves/2.0", page)])
    n = nvd.Nvd(fc, api_key="")
    n.cves(cpe_name="cpe:2.3:a:x:y:1:*:*:*:*:*:*:*")
    assert len(fc.calls) == 2  # 400 results at 200 per page
    assert fc.intervals[nvd.HOST] >= 6  # no key: stay under 5 requests per 30 s
    nvd.Nvd(fc, api_key="k")
    assert fc.intervals[nvd.HOST] < 1


def test_nvd_count_published_uses_windows_of_at_most_120_days():
    fc = FakeClient([("cves/2.0", {"totalResults": 3, "vulnerabilities": []})])
    n = nvd.Nvd(fc, api_key="")
    total = n.count_published("cpe:2.3:a:x:y", dt.date(2024, 11, 27), dt.date(2026, 11, 27))
    assert total == 3 * len(fc.calls)
    assert 6 <= len(fc.calls) <= 8


# ---- EPSS ------------------------------------------------------------------

def test_epss_parse_fixture():
    m = epss.parse(load_json("epss.json"))
    assert m["CVE-2024-6387"].probability == pytest.approx(0.60503)
    assert m["CVE-2024-6387"].percentile == pytest.approx(0.99363)


def test_epss_rejects_out_of_range_values():
    bad = {"data": [{"cve": "CVE-2024-0001", "epss": "7", "percentile": "0.5"}, {"cve": "CVE-2024-0002", "epss": "nan", "percentile": "0.1"}]}
    assert epss.parse(bad) == {}


def test_epss_fetch_batches_requests():
    fc = FakeClient([("epss", {"data": []})])
    epss.fetch(fc, [f"CVE-2024-{i:04d}" for i in range(1, 121)] + ["junk"])
    assert len(fc.calls) == 3  # 120 ids at 50 per request


# ---- OSV -------------------------------------------------------------------

def test_osv_parse_batch_is_positional():
    out = osv.parse_batch(load_json("osv_querybatch.json"), 3)
    assert out[0][0] == "GHSA-29mw-wpgm-hmr9" and len(out) == 3 and out[2] == []


def test_osv_parse_vuln_fixture():
    v = osv.parse_vuln(load_json("osv_vuln.json"))
    assert v.cves == ("CVE-2020-28500",)
    assert v.severity == "MODERATE"
    assert v.cvss == 5.3 and v.cvss_estimated is False  # computed from the CVSS 3.1 vector
    assert "4.17.21" in v.fixed


def test_osv_query_batch_request_shape():
    fc = FakeClient([("querybatch", load_json("osv_querybatch.json"))])
    osv.query_batch(fc, [("npm", "lodash", "4.17.15"), ("PyPI", "requests", "2.19.0")])
    body = fc.calls[0][2]
    assert body["queries"][0] == {"package": {"name": "lodash", "ecosystem": "npm"}, "version": "4.17.15"}


def test_osv_parse_vuln_rejects_junk():
    assert osv.parse_vuln([]) is None
    assert osv.parse_vuln({"summary": "no id"}) is None


# ---- CSAF ------------------------------------------------------------------

def test_csaf_parse_ot_advisory():
    a = csaf.parse_advisory(load_json("csaf_advisory_ot.json"), "u")
    assert a.advisory_id == "ICSA-26-328-01"
    assert a.vendors == ("AutomationDirect",)
    assert "C-More EA9 Programming Software" in a.products
    assert a.cves == ("CVE-2026-127280",)


def test_csaf_parse_it_vex_advisory_uses_structured_vendor_branch():
    a = csaf.parse_advisory(load_json("csaf_advisory_it.json"))
    assert a.vendors == ("U.S. Department of the Interior",)
    assert a.cves and a.cves[0].startswith("CVE-")


def test_csaf_changes_rejects_path_tricks():
    text = load_text("csaf_changes_ot.csv") + '"../evil.json","2026-01-01"\n"/abs.json","2026-01-01"\n"notjson.txt","2026"\n'
    rows = csaf.parse_changes(text, 10)
    assert [r[0] for r in rows] == ["2026/icsa-26-328-03.json", "2026/icsa-26-328-02.json", "2026/icsa-26-328-01.json"]
    assert len(csaf.parse_changes(text, 2)) == 2


def test_csaf_fetch_reads_listed_advisories():
    adv = load_json("csaf_advisory_ot.json")
    fc = FakeClient([("OT/white/changes.csv", load_text("csaf_changes_ot.csv")), ("IT/white/changes.csv", FetchError("down")), ("OT/white/2026/", adv)])
    out = csaf.fetch(fc, per_feed=2)
    assert len(out) == 2 and all(a.advisory_id == "ICSA-26-328-01" for a in out)


def test_csaf_parse_rejects_junk():
    assert csaf.parse_advisory({"document": {}}) is None
    assert csaf.parse_advisory("x") is None


def test_osv_falls_back_to_severity_label_when_vector_is_unscoreable():
    data = {"id": "GHSA-x", "aliases": [], "severity": [{"type": "CVSS_V4", "score": "CVSS:4.0/AV:N"}], "database_specific": {"severity": "CRITICAL"}}
    v = osv.parse_vuln(data)
    assert v.cvss == 9.5 and v.cvss_estimated is True and v.cves == ()


@pytest.mark.parametrize(
    "vector,expected",
    [
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 9.8),
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:U/C:H/I:H/A:H", 8.8),
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H", 10.0),
        ("CVSS:3.1/AV:L/AC:L/PR:L/UI:N/S:U/C:H/I:H/A:H", 7.8),
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:N", 0.0),
        ("CVSS:3.0/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:L", 5.3),
    ],
)
def test_cvss_v3_base_scores_match_the_spec(vector, expected):
    from intel.feeds import cvss

    assert cvss.base_score(vector) == expected


@pytest.mark.parametrize("bad", [None, 5, "", "CVSS:4.0/AV:N", "CVSS:3.1/AV:X/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", "CVSS:3.1/AV:N", "x" * 500])
def test_cvss_rejects_unscoreable_input(bad):
    from intel.feeds import cvss

    assert cvss.base_score(bad) is None
