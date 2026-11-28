import datetime as dt

import pytest

from conftest import FakeClient, load_json
from intel.disclosures import Disclosure, collect, edgar, hhs, load_sources, match_vendors, opendata
from intel.http import FetchError
from intel.model import Vendor

SINCE = dt.date(2026, 5, 1)
TODAY = dt.date(2026, 11, 27)


def test_edgar_keeps_only_item_105_filings():
    rows = edgar.parse(load_json("edgar_8k.json"))
    assert [r.org for r in rows] == ["Astrana Health, Inc. (ASTH) (CIK 0001083446)", "Park Dental Partners, Inc. (PARK) (CIK 0002069604)"]
    first = rows[0]
    assert first.level == "federal" and first.date == dt.date(2026, 9, 23)
    assert first.url == "https://www.sec.gov/Archives/edgar/data/1083446/000110465926109813/asth-20260922x8k.htm"


def test_edgar_rejects_hostile_filename_in_url():
    data = load_json("edgar_8k.json")
    data["hits"]["hits"][0]["_id"] = "0001104659-26-109813:../../x.htm"
    assert edgar.parse(data)[0].url == ""
    assert edgar.parse({"hits": "no"}) == [] and edgar.parse(None) == []


def test_edgar_fetch_queries_each_form_and_sends_given_user_agent():
    seen = []

    class C(FakeClient):
        def get_json(self, url, params=None, **kw):
            seen.append((params["forms"], kw["headers"]["User-Agent"]))
            return load_json("edgar_8k.json")

    rows = edgar.fetch(C([]), "Test Agent test@example.org", SINCE, TODAY)
    assert [f for f, _ in seen] == ["8-K", "8-K/A"] and {u for _, u in seen} == {"Test Agent test@example.org"}
    assert len(rows) == 4


def test_socrata_state_dataset_parsing_wa():
    cfg = {"id": "wa", "level": "state", "type": "socrata", "domain": "data.wa.gov", "dataset": "sb4j-ca4h", "org_field": "name",
           "date_field": "datesubmitted", "description_fields": ["databreachcause", "washingtoniansaffected"], "url": "https://data.wa.gov/d/sb4j-ca4h"}
    rows = opendata.parse(load_json("wa_breaches.json"), cfg)
    assert len(rows) == 2
    assert rows[0].org == "Prism Medical Products, LLC" and rows[0].date == dt.date(2026, 11, 14)
    assert "databreachcause: Unauthorized Access" in rows[0].description
    assert rows[0].url == "https://data.wa.gov/d/sb4j-ca4h"


def test_socrata_state_dataset_parsing_de_with_url_object():
    cfg = {"id": "de", "level": "state", "type": "socrata", "domain": "data.delaware.gov", "dataset": "dir6-wx8v", "org_field": "company_name",
           "date_field": "date_of_notice", "url_field": "sample_of_notice", "url": "https://fallback.example/"}
    rows = opendata.parse(load_json("de_breaches.json"), cfg)
    assert rows[0].org == "Prism Medical Products, LLC"
    assert rows[0].url.startswith("https://attorneygeneral.delaware.gov/")
    assert rows[2].org.strip() == "Vanguard Group, Inc."


def test_url_from_data_must_be_https():
    cfg = {"id": "x", "type": "ckan", "domain": "d.example", "dataset": "r", "org_field": "o", "date_field": "d", "url_field": "link"}
    rows = opendata.parse([{"o": "Acme", "d": "2026-10-01", "link": "javascript:alert(1)"}], cfg)
    assert rows[0].url == ""


def test_socrata_fetch_builds_filtered_query():
    cfg = {"id": "wa", "type": "socrata", "domain": "data.wa.gov", "dataset": "sb4j-ca4h", "org_field": "name", "date_field": "datesubmitted"}
    fc = FakeClient([("data.wa.gov/resource/sb4j-ca4h.json", load_json("wa_breaches.json"))])
    opendata.fetch(fc, cfg, SINCE)
    url = fc.calls[0][1]
    assert "%24where=datesubmitted" in url and "2026-05-01" in url and "%24order=datesubmitted+DESC" in url


def test_ckan_fetch_reads_datastore_records():
    cfg = {"id": "c", "level": "local", "type": "ckan", "domain": "data.city.example", "dataset": "abc", "org_field": "org", "date_field": "when"}
    payload = {"result": {"records": [{"org": "Acme Corp", "when": "2026-10-02T00:00:00"}]}}
    fc = FakeClient([("datastore_search", payload)])
    rows = opendata.fetch(fc, cfg, SINCE)
    assert rows[0].org == "Acme Corp" and rows[0].level == "local"


@pytest.mark.parametrize(
    "patch",
    [{"domain": "evil.com/../x"}, {"dataset": "a b"}, {"org_field": "name; DROP"}, {"date_field": "d'--"}, {"type": "ftp"}, {"org_field": None}],
)
def test_opendata_config_is_validated(patch):
    cfg = {"id": "x", "type": "socrata", "domain": "data.wa.gov", "dataset": "sb4j-ca4h", "org_field": "name", "date_field": "d", **patch}
    with pytest.raises(ValueError):
        opendata._check(cfg)


def test_vendor_matching_uses_exact_names_and_aliases():
    vendors = [Vendor("Vanguard", aliases=["Vanguard Group"]), Vendor("Park Dental"), Vendor("Prism")]
    rows = [
        Disclosure("state", "de", "Vanguard Group, Inc. ", dt.date(2026, 11, 6), "", ""),
        Disclosure("federal", "sec", "Park Dental Partners, Inc.  (PARK)  (CIK 1)", None, "", ""),  # not an alias: no match
        Disclosure("state", "wa", "Prism Medical Products, LLC", None, "", ""),  # 'Prism' is only a prefix: no match
    ]
    got = match_vendors(rows, vendors)
    assert [(d.org.strip(), v.name) for d, v in got] == [("Vanguard Group, Inc.", "Vanguard")]


def test_the_free_text_description_is_never_matched():
    v = [Vendor("Acme")]
    d = Disclosure("state", "x", "Other Org", None, "breach at Acme caused it", "")
    assert match_vendors([d], v) == []


def test_sec_source_is_skipped_without_user_agent():
    cfg = {"sources": [{"id": "sec", "type": "edgar_8k_item_105", "level": "federal"}]}
    rows, results = collect(FakeClient([]), cfg, SINCE, TODAY, env={})
    assert rows == [] and results[0].status == "skipped" and "SEC_USER_AGENT" in results[0].message


def test_a_failing_source_does_not_stop_the_others():
    cfg = {"sources": [
        {"id": "bad", "type": "socrata", "level": "state", "domain": "down.example", "dataset": "aaaa-bbbb", "org_field": "n", "date_field": "d"},
        {"id": "good", "type": "socrata", "level": "state", "domain": "data.wa.gov", "dataset": "sb4j-ca4h", "org_field": "name", "date_field": "datesubmitted"},
        {"id": "off", "type": "socrata", "level": "state", "enabled": False},
    ]}
    fc = FakeClient([("down.example", FetchError("HTTP 503")), ("data.wa.gov", load_json("wa_breaches.json"))])
    rows, results = collect(fc, cfg, SINCE, TODAY, env={})
    assert [r.status for r in results] == ["error", "ok"] and len(rows) == 2


def test_collect_drops_records_older_than_since():
    cfg = {"sources": [{"id": "wa", "type": "socrata", "level": "state", "domain": "data.wa.gov", "dataset": "sb4j-ca4h", "org_field": "name", "date_field": "datesubmitted"}]}
    fc = FakeClient([("data.wa.gov", load_json("wa_breaches.json"))])
    rows, _ = collect(fc, cfg, dt.date(2026, 11, 14), TODAY, env={})
    assert all(r.date >= dt.date(2026, 11, 14) for r in rows) and len(rows) == 1


def test_hhs_is_a_documented_stub():
    assert hhs.fetch(None) == [] and "no stable" in hhs.REASON
    cfg = {"sources": [{"id": "hhs", "type": "hhs_ocr_stub", "level": "federal"}]}
    _, results = collect(FakeClient([]), cfg, SINCE, TODAY, env={})
    assert results[0].status == "skipped"


def test_shipped_sources_yaml_is_valid_and_lists_each_level():
    cfg = load_sources()
    levels = {s["level"] for s in cfg["sources"]}
    assert levels == {"federal", "state", "local"}
    for s in cfg["sources"]:
        if s["type"] in ("socrata", "ckan"):
            opendata._check({**s})
    ids = [s["id"] for s in cfg["sources"] if s.get("enabled", True)]
    assert "wa-ag-breach-notifications" in ids and "de-doj-breach-database" in ids
