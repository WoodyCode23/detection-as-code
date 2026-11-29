"""Each detector: diff new versus seen, stack matching, thresholds, untrusted input. Fetch is faked; parse and diff are pure."""

import datetime as dt

import pytest
from watch_helpers import FIX, NOW, FakeClient, fx, fx_text, make_config  # noqa: F401
from intel import model as intel_model
from intel.feeds import epss as epssfeed
from intel.feeds import kev as kevfeed
from intel.feeds import osv as osvfeed
from intel.feeds.nvd import parse_cves
from intel.http import FetchError
from intel.normalize import load_aliases
from watch.config import load_config
from watch.detectors import Context, disclosures, epss, kev, nvd, osv
from watch.detectors import models as mdet
from watch.state import State
from watch.stackmatch import StackIndex


@pytest.fixture
def index():
    return StackIndex(intel_model.load_stack(FIX / "stack.yaml"), intel_model.load_vendors(FIX / "vendors.yaml"), load_aliases(), NOW.date())


@pytest.fixture
def ctx(tmp_path, index, fake):
    cfg = load_config(make_config(tmp_path))
    return Context(cfg, fake, index, State(tmp_path / "state.json"), NOW, sources_path=FIX / "sources.yaml", env={"NVD_API_KEY": "k"})


# -- stack matching ----------------------------------------------------------------------------------------------------
def test_stack_index_cpes_packages_and_kev_names(index):
    assert index.cpes() == {"cpe:2.3:a:acme:widget_server:2.1:*:*:*:*:*:*:*": ["web01"]}
    assert set(index.packages({"npm", "PyPI"})) == {("npm", "@acme/mcp-server", "1.0.0"), ("PyPI", "acme-agent", "0.5.0")}
    assert index.kev_assets("Acme", "Widget Server") == ["web01"]          # by the CPE's vendor and product too
    assert index.kev_assets("Contoso", "Gateway") == ["dev01"]
    assert index.kev_assets("Acme Credit Union", "Gateway") == []          # exact names, never a substring
    assert index.kev_assets("Unrelated Inc", "Other") == []


def test_monitored_vendors_follow_the_lifecycle(index):
    names = {v.name for v in index.monitored_vendors()}
    assert names == {"Acme", "Contoso", "Fabrikam"}                        # Northwind's past window ended


# -- kev ------------------------------------------------------------------------------------------------------------------
def test_kev_first_look_is_a_silent_baseline_then_only_new_entries_count(index):
    st = {}
    assert kev.diff(kev.parse(fx("kev_v1.json")), st, index) == []
    assert st["initialized"] and len(st["seen"]) == 2
    events = kev.diff(kev.parse(fx("kev_v2.json")), st, index)
    by = {e.key: e for e in events}
    assert set(by) == {"CVE-2026-5001", "CVE-2026-5002"}                   # the junk id is dropped by the parser
    assert by["CVE-2026-5001"].kind == "kev_stack" and by["CVE-2026-5001"].severity == "critical"   # ransomware use
    assert by["CVE-2026-5001"].assets == ("web01",)
    assert by["CVE-2026-5002"].kind == "kev_new" and by["CVE-2026-5002"].severity == "info"
    assert kev.diff(kev.parse(fx("kev_v2.json")), st, index) == []         # seen now


def test_kev_without_ransomware_flag_is_high(index):
    raw = fx("kev_v2.json")
    raw["vulnerabilities"][2]["knownRansomwareCampaignUse"] = "Unknown"
    st = {}
    kev.diff(kev.parse(fx("kev_v1.json")), st, index)
    e = [x for x in kev.diff(kev.parse(raw), st, index) if x.kind == "kev_stack"][0]
    assert e.severity == "high"


def test_kev_empty_feed_does_not_baseline_or_forget(index):
    st = {}
    assert kev.diff([], st, index) == [] and not st.get("initialized")
    kev.diff(kev.parse(fx("kev_v1.json")), st, index)
    kev.diff([], st, index)
    assert len(st["seen"]) == 2


def test_kev_detect_links_cves_to_the_stack(ctx, fake):
    fake.set("known_exploited_vulnerabilities", fx("kev_v1.json"))
    assert kev.detect(ctx) == []
    fake.set("known_exploited_vulnerabilities", fx("kev_v2.json"))
    assert [e.kind for e in kev.detect(ctx)] == ["kev_stack", "kev_new"]
    assert ctx.stack_cves() == {"CVE-2026-5001": ["web01"]}


# -- nvd ------------------------------------------------------------------------------------------------------------------
def test_nvd_threshold_rejected_and_untrusted_description():
    cves, _ = parse_cves(fx("nvd_v1.json"))
    assert {c.cve for c in cves} == {"CVE-2026-6001", "CVE-2026-6002"}      # the rejected CVE is dropped by the intel parser
    st = {}
    events = nvd.diff(cves, ["web01"], "cpe:x", st, 7.0)
    assert [e.key.split("|")[0] for e in events] == ["CVE-2026-6001"]       # 5.0 is under the threshold
    e = events[0]
    assert e.kind == "cve_stack" and e.severity == "critical" and e.assets == ("web01",)
    assert "\x07" not in e.title and "\n" not in e.title and len(e.title) < 300


def test_nvd_reports_a_cve_again_only_when_it_was_modified():
    st = {}
    first, _ = parse_cves(fx("nvd_v1.json"))
    assert len(nvd.diff(first, ["web01"], "c", st, 7.0)) == 1
    assert nvd.diff(first, ["web01"], "c", st, 7.0) == []
    second, _ = parse_cves(fx("nvd_v2.json"))
    keys = [e.key.split("|")[0] for e in nvd.diff(second, ["web01"], "c", st, 7.0)]
    assert keys == ["CVE-2026-6001", "CVE-2026-6004"]                       # 6001 changed (lastModified), 6004 is new
    assert [e.severity for e in nvd.diff(parse_cves(fx("nvd_v2.json"))[0], ["web01"], "c", {}, 9.9)] == []


def test_nvd_window_and_timestamp_format():
    start, end = nvd.window(None, NOW, 24)
    assert end == NOW and end - start == dt.timedelta(hours=24)
    s2, _ = nvd.window((NOW - dt.timedelta(hours=3)).isoformat(), NOW, 24)
    assert NOW - s2 == dt.timedelta(hours=3)
    s3, _ = nvd.window((NOW - dt.timedelta(days=400)).isoformat(), NOW, 24)
    assert NOW - s3 == dt.timedelta(days=119)                               # NVD's 120 day limit
    assert nvd.nvd_ts(NOW) == "2026-11-29T12:00:00.000+00:00"
    assert nvd.window(NOW.isoformat(), NOW, 24) is None


def test_nvd_detect_uses_modified_window_cursor_and_the_rate_limit(ctx, fake):
    seen_urls = []
    def answer(url, body):
        seen_urls.append(url)
        return fx("nvd_v1.json")
    fake.set("rest/json/cves/2.0", answer)
    events = nvd.detect(ctx)
    assert [e.kind for e in events] == ["cve_stack"]
    u = seen_urls[0]
    assert "lastModStartDate=2026-11-28T12" in u and "lastModEndDate=2026-11-29T12" in u and "cpeName=cpe:2.3:a:acme:widget_server:2.1" in u
    assert fake.intervals["services.nvd.nist.gov"] == 0.7                   # an API key raises the pace, the client still spaces calls
    assert ctx.state.detector("nvd")["cursor"]
    assert "CVE-2026-6001" in ctx.stack_cves()
    ctx.state.detector("nvd")["cursor"] = {}
    fake.set("rest/json/cves/2.0", FetchError("HTTP 429", 429))
    with pytest.raises(FetchError):
        nvd.detect(ctx)
    assert ctx.state.detector("nvd")["cursor"] == {}                        # a failed CPE keeps no cursor, so it is retried


def test_nvd_no_key_spaces_requests_more(tmp_path, index, fake, monkeypatch):
    monkeypatch.delenv("NVD_API_KEY", raising=False)
    c = Context(load_config(make_config(tmp_path)), fake, index, State(tmp_path / "s.json"), NOW, env={})
    fake.set("rest/json/cves/2.0", {"totalResults": 0, "vulnerabilities": []})
    nvd.detect(c)
    assert fake.intervals["services.nvd.nist.gov"] == 6.5


# -- epss -----------------------------------------------------------------------------------------------------------------
def test_epss_fires_once_when_the_percentile_crosses():
    st = {}
    low = epssfeed.parse(fx("epss_low.json"))
    high = epssfeed.parse(fx("epss_high.json"))
    assert epss.diff(low, {"CVE-2026-6001": ["web01"]}, st, 0.95) == []
    ev = epss.diff(high, {"CVE-2026-6001": ["web01"]}, st, 0.95)
    assert len(ev) == 1 and ev[0].kind == "epss_jump" and ev[0].assets == ("web01",)
    assert epss.diff(high, {"CVE-2026-6001": ["web01"]}, st, 0.95) == []   # already above: not a new crossing
    assert epss.diff(low, {}, st, 0.95) == []                               # dips below ...
    assert len(epss.diff(high, {}, st, 0.95)) == 1                          # ... and crosses again
    assert epss.diff(high, {}, {}, 0.999) == []                             # threshold is configurable


def test_epss_unseen_cve_already_high_counts_and_junk_is_ignored():
    scores = epssfeed.parse({"data": [{"cve": "CVE-2026-1", "epss": "x"}, {"cve": "CVE-2026-6001", "epss": "2", "percentile": "0.5"}, {"cve": "CVE-2026-6001", "epss": "0.5", "percentile": "0.97"}]})
    assert list(scores) == ["CVE-2026-6001"]
    assert len(epss.diff(scores, {}, {}, 0.95)) == 1


def test_epss_detect_reads_stack_cves_and_the_weekly_report(ctx, fake, tmp_path):
    assert epss.detect(ctx) == []                                           # nothing known: no request
    (tmp_path / "report.json").write_text('{"findings": [{"cve": "CVE-2026-6001", "asset": "web01"}, {"cve": "x", "asset": 5}]}', encoding="utf-8")
    ctx.intel_out = tmp_path
    fake.set("api.first.org", fx("epss_high.json"))
    ev = epss.detect(ctx)
    assert [e.detail["cve"] for e in ev] == ["CVE-2026-6001"]
    assert ev[0].assets == ("web01",)


# -- osv ------------------------------------------------------------------------------------------------------------------
def test_osv_new_package_baselines_then_new_advisory_fires_once():
    pkgs = {("npm", "@acme/mcp-server", "1.0.0"): ["dev01"], ("PyPI", "acme-agent", "0.5.0"): ["dev01"]}
    st = {}
    ids1 = osvfeed.parse_batch(fx("osv_batch_v1.json"), 2)
    assert osv.diff(pkgs, ids1, {}, st) == []
    ids2 = osvfeed.parse_batch(fx("osv_batch_v2.json"), 2)
    detail = {"GHSA-new1-cccc-dddd": osvfeed.parse_vuln(fx("osv_vuln_new.json"))}
    ev = osv.diff(pkgs, ids2, detail, st)
    assert len(ev) == 1 and ev[0].kind == "osv_stack" and ev[0].assets == ("dev01",)
    assert ev[0].severity == "high" and ev[0].detail["cves"] == ["CVE-2026-7001"] and ev[0].detail["fixed"] == ["1.0.1"]
    assert osv.diff(pkgs, ids2, detail, st) == []


def test_osv_advisory_without_fetched_detail_is_retried_not_lost():
    pkgs = {("npm", "p", "1"): ["a"]}
    st = {}
    osv.diff(pkgs, [["old"]], {}, st)
    assert osv.diff(pkgs, [["old", "new"]], {}, st) == []
    assert "new" not in st["pkgs"]["npm|p|1"]
    detail = {"new": osvfeed.parse_vuln({"id": "new", "summary": "s"})}
    ev = osv.diff(pkgs, [["old", "new"]], detail, st)
    assert len(ev) == 1 and ev[0].severity == "medium"


def test_osv_detect_ignores_other_ecosystems_and_links_cves(ctx, fake):
    queried = []
    def batch(url, body):
        queried.append([q["package"]["name"] for q in body["queries"]])
        return fx("osv_batch_v1.json")
    fake.set("querybatch", batch)
    assert osv.detect(ctx) == []
    assert queried == [["@acme/mcp-server", "acme-agent"]]                 # the Go package is not in osv.ecosystems
    fake.set("querybatch", fx("osv_batch_v2.json"))
    fake.set("api.osv.dev/v1/vulns/GHSA-new1", fx("osv_vuln_new.json"))
    ev = osv.detect(ctx)
    assert len(ev) == 1 and "CVE-2026-7001" in ctx.stack_cves()


# -- disclosures ----------------------------------------------------------------------------------------------------------
def test_disclosures_match_vendors_by_status_and_only_new_ones_fire(ctx, fake):
    fake.set("data.example-state.gov", fx("wa_v1.json"))
    assert disclosures.detect(ctx) == []                                    # baseline: Fabrikam (past, in window) is recorded
    fake.set("data.example-state.gov", fx("wa_v2.json"))
    ev = disclosures.detect(ctx)
    assert len(ev) == 1                                                     # Acme Corporation only
    e = ev[0]
    assert e.kind == "disclosure_vendor" and e.vendor == "Acme" and e.detail["vendor_status"] == "current" and e.severity == "high"
    assert disclosures.detect(ctx) == []


def test_disclosure_for_a_past_vendor_is_medium_and_carries_its_status(ctx, fake):
    fake.set("data.example-state.gov", [])
    disclosures.detect(ctx)
    fake.set("data.example-state.gov", fx("wa_v1.json"))
    ev = disclosures.detect(ctx)
    assert [(e.vendor, e.detail["vendor_status"], e.severity) for e in ev] == [("Fabrikam", "past", "medium")]


def test_disclosures_fail_loudly_when_no_source_answered(ctx, fake):
    fake.set("data.example-state.gov", FetchError("down"))
    with pytest.raises(FetchError):
        disclosures.detect(ctx)
    assert not ctx.state.detector("disclosures").get("initialized")         # a dead feed must not count as a baseline


# -- models ---------------------------------------------------------------------------------------------------------------
def test_tag_parsing_rejects_hostile_names():
    assert mdet.parse_tags_list(fx("tags_v2.json")) == ["1b", "4b", "8b", "latest"]
    assert mdet.parse_tags_list({"tags": [1, None, "a/b", "-x", "ok.1"]}) == ["ok.1"]
    assert mdet.parse_tags_list("nope") == []
    assert mdet.parse_tags_page(fx_text("tags_page.html"), "qwenx") == ["1b", "8b"]
    assert mdet.parse_tags_page("x", "../etc") == []


def test_manifest_digest_and_size():
    text = fx_text("manifest_4b_v1.json")
    digest, gb = mdet.parse_manifest(text)
    assert digest.startswith("sha256:") and len(digest) == 71 and gb == 3.0
    assert mdet.parse_manifest(fx_text("manifest_4b_v2.json"))[0] != digest
    assert mdet.parse_manifest("not json") is None and mdet.parse_manifest(None) is None


def test_model_diff_baseline_new_tag_and_changed_digest():
    st = {}
    m1 = {"1b": ("sha256:" + "a" * 64, 1.0), "4b": ("sha256:" + "b" * 64, 3.0)}
    assert mdet.diff("qwenx", ["1b", "4b"], m1, st) == []
    ev = mdet.diff("qwenx", ["1b", "4b", "8b"], {"8b": ("sha256:" + "c" * 64, 6.0)}, st)
    assert [(e.kind, e.key) for e in ev] == [("model_new", "qwenx:8b")] and ev[0].detail["size_gb"] == 6.0
    assert mdet.diff("qwenx", ["1b", "4b", "8b"], {}, st) == []
    changed = {"4b": ("sha256:" + "d" * 64, 3.1)}
    ev = mdet.diff("qwenx", ["1b", "4b", "8b"], changed, st)
    assert [e.kind for e in ev] == ["model_updated"] and ev[0].detail["old_digest"].endswith("b" * 64)
    assert mdet.diff("qwenx", ["1b", "4b", "8b"], changed, st) == []


def test_model_detect_registry_then_html_fallback(ctx, fake):
    fake.set("library/qwenx/tags/list", fx("tags_v1.json"))
    for t in ("1b", "4b", "latest"):
        fake.set(f"manifests/{t}", fx_text("manifest_4b_v1.json"))
    assert mdet.detect(ctx) == []
    fake.set("library/qwenx/tags/list", FetchError("HTTP 404", 404))        # registry does not list tags: use the page
    fake.set("ollama.com/library/qwenx/tags", fx_text("tags_page.html"))
    fake.set("manifests/8b", fx_text("manifest_8b.json"))
    ev = mdet.detect(ctx)
    assert [e.key for e in ev] == ["qwenx:8b"]


def test_model_detect_reports_when_every_tag_source_fails(ctx, fake):
    fake.set("library/qwenx/tags/list", FetchError("HTTP 404", 404))
    fake.set("ollama.com/library/qwenx/tags", FetchError("HTTP 500", 500))
    with pytest.raises(FetchError):
        mdet.detect(ctx)


def test_model_digest_change_of_a_lineup_tag_is_seen(ctx, fake):
    ctx.lineup_path = FIX / "lineup.yaml"
    fake.set("library/qwenx/tags/list", fx("tags_v1.json"))
    for t in ("1b", "latest"):
        fake.set(f"manifests/{t}", fx_text("manifest_4b_v1.json"))
    fake.set("manifests/4b", fx_text("manifest_4b_v1.json"))
    assert mdet.detect(ctx) == []
    fake.set("manifests/4b", fx_text("manifest_4b_v2.json"))
    assert [e.kind for e in mdet.detect(ctx)] == ["model_updated"]
