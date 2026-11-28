"""End-to-end with a fake client: every feed answers from trimmed fixtures, nothing touches the network."""

import csv
import datetime as dt
import json

import pytest

from conftest import FakeClient, load_json, load_text
from intel import mapping, pipeline, report
from intel.feeds.nvd import Nvd
from intel.http import Client, FetchError, build_url
from intel.model import Asset, Software, Vendor
from intel.normalize import load_aliases

TODAY = dt.date(2026, 11, 27)


def nvd_page():
    page = load_json("nvd_cves.json")
    page["totalResults"] = 2
    return page


def routes(extra=None):
    r = [
        ("known_exploited_vulnerabilities", load_json("kev.json")),
        ("cves/2.0", nvd_page()),
        ("api.first.org", {"data": [{"cve": "CVE-2007-2768", "epss": "0.5", "percentile": "0.95"}]}),
        ("querybatch", load_json("osv_querybatch.json")),
        ("api.osv.dev/v1/vulns/", load_json("osv_vuln.json")),
        ("efts.sec.gov", load_json("edgar_8k.json")),
        ("data.wa.gov", load_json("wa_breaches.json")),
        ("data.delaware.gov", load_json("de_breaches.json")),
        ("OT/white/changes.csv", load_text("csaf_changes_ot.csv")),
        ("IT/white/changes.csv", FetchError("down")),
        ("OT/white/2026/", load_json("csaf_advisory_ot.json")),
    ]
    return (extra or []) + r


def stack():
    return [
        Asset("web01", "server", "Ubuntu", "internet", 4, [
            Software("openbsd", "OpenSSH", "9.1", "cpe:2.3:a:openbsd:openssh:*:*:*:*:*:*:*:*"),
            Software("synology", "DiskStation Manager (DSM)", "", None),  # no cpe: product-level KEV match
            Software("lodash", "lodash", "4.17.15", ecosystem="npm", package="lodash"),
        ]),
    ]


def vendors():
    return [
        Vendor("Synology", status="new", aliases=["Synology Inc"]),
        Vendor("Prism Medical Products", status="current"),
        Vendor("Vanguard", aliases=["Vanguard Group"], status="past", until=dt.date(2026, 1, 31)),
        Vendor("Old Gone Vendor", status="past", until=dt.date(2020, 1, 31)),
        Vendor("AutomationDirect", status="watched", products=[{"name": "C-More", "cpe": "cpe:2.3:a:automationdirect:c-more_ea9_programming_software:*:*:*:*:*:*:*:*"}]),
    ]


def run(client=None, **kw):
    opts = pipeline.Options(today=TODAY, **kw)
    return pipeline.run(stack(), vendors(), client or FakeClient(routes()), load_aliases(), opts)


def test_findings_are_scored_with_kev_epss_and_reasons():
    res = run()
    osv_ids = {t.finding.advisory for t in res.findings if t.finding.source == "osv"}
    assert "GHSA-29mw-wpgm-hmr9" in osv_ids
    ssh = [t for t in res.findings if t.finding.software == "OpenSSH 9.1"]
    assert {t.finding.cve for t in ssh} == {"CVE-2007-2768", "CVE-2008-3844"}
    top = next(t for t in ssh if t.finding.cve == "CVE-2007-2768")
    assert top.epss.probability == 0.5 and top.breakdown["epss"] == 30.0 and top.breakdown["exposure"] == 15
    assert top.kev is None and top.priority in ("P2", "P3")


def test_product_level_kev_match_for_software_without_cpe():
    res = run()
    syn = [t for t in res.findings if t.finding.source == "kev-name"]
    assert [t.finding.cve for t in syn] == ["CVE-2024-10441"]
    t = syn[0]
    assert t.finding.match == "product" and t.kev.ransomware and t.vendor_status == "new"
    assert t.priority == "P1"  # in KEV on an internet-facing asset
    assert any("version not verified" in r for r in t.reasons)


def test_version_specific_match_wins_over_product_match():
    s = stack()
    s[0].software[1] = Software("openbsd", "OpenSSH", "9.1", "cpe:2.3:a:openbsd:openssh:*:*:*:*:*:*:*:*")
    s[0].software[0] = Software("openbsd", "OpenSSH", "9.1", "cpe:2.3:a:openbsd:openssh:*:*:*:*:*:*:*:*")
    res = pipeline.run(s, vendors(), FakeClient(routes()), load_aliases(), pipeline.Options(today=TODAY))
    keys = [(t.finding.asset, t.finding.software, t.finding.cve) for t in res.findings]
    assert len(keys) == len(set(keys))


def test_watched_and_past_vendor_software_is_not_triaged():
    s = stack()
    s[0].software.append(Software("automationdirect", "C-More", "1.0", "cpe:2.3:a:automationdirect:c-more:*:*:*:*:*:*:*:*"))
    res = pipeline.run(s, vendors(), FakeClient(routes()), load_aliases(), pipeline.Options(today=TODAY))
    assert not [t for t in res.findings if t.finding.software.startswith("C-More")]
    assert any("watched vendor" in n for n in res.notes)


def test_disclosures_match_only_monitored_vendors():
    res = run()
    got = {(d.org.strip(), v.name) for d, v in res.disclosures}
    assert ("Prism Medical Products, LLC", "Prism Medical Products") in got
    assert ("Vanguard Group, Inc.", "Vanguard") in got  # past vendor, still inside its window
    res2 = pipeline.run(stack(), [Vendor("Vanguard", aliases=["Vanguard Group"], status="past", until=dt.date(2020, 1, 31))], FakeClient(routes()), load_aliases(), pipeline.Options(today=TODAY))
    assert res2.disclosures == []  # window ended: no longer monitored


def test_sec_source_skipped_when_user_agent_missing(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    res = run()
    sec = next(s for s in res.source_status if s.source == "sec-edgar-8k-1-05")
    assert sec.status == "skipped"
    monkeypatch.setenv("SEC_USER_AGENT", "Tester tester@example.org")
    res = run()
    assert next(s for s in res.source_status if s.source == "sec-edgar-8k-1-05").status == "ok"


def test_watched_vendor_gets_scorecard_and_csaf_match():
    res = run()
    card = next(c for c in res.scorecards if c.vendor == "AutomationDirect")
    assert card.cve_24m["C-More"] is not None and card.cve_24m["C-More"] > 0
    assert [(a.advisory_id, v) for a, v in res.advisories][:1] == [("ICSA-26-328-01", "AutomationDirect")]
    res = run(scorecard_volume=False)
    assert next(c for c in res.scorecards).cve_24m["C-More"] is None


def test_feed_outage_is_reported_and_run_continues():
    r = routes([("known_exploited_vulnerabilities", FetchError("HTTP 503")), ("cves/2.0", FetchError("HTTP 500"))])
    res = run(FakeClient(r))
    status = {s.source: s.status for s in res.source_status}
    assert status["cisa-kev"] == "error" and status["nvd-cve-2.0"] == "error"
    assert any("NVD query" in n for n in res.notes)
    assert [t for t in res.findings if t.finding.source == "osv"]  # other feeds still produced results


def test_source_selection():
    res = run(sources=frozenset({"kev"}))
    assert {s.source for s in res.source_status} == {"cisa-kev"}


def test_cpe_without_version_is_skipped_with_a_note():
    s = [Asset("a", software=[Software("f5", "nginx", "", "cpe:2.3:a:f5:nginx:*:*:*:*:*:*:*:*")])]
    res = pipeline.run(s, [], FakeClient(routes()), load_aliases(), pipeline.Options(today=TODAY, sources=frozenset({"nvd"})))
    assert res.findings == [] and any("no version" in n for n in res.notes)


# ---- outputs ---------------------------------------------------------------

def test_outputs_are_written_and_shaped_for_sentinel(tmp_path):
    res = run()
    meta = {"stack": "stack.example.yaml", "stack_kind": "example", "vendors": "vendors.example.yaml", "vendors_kind": "example", "sources": ["kev"]}
    paths = report.write_outputs(res, tmp_path / "intel-out", meta)
    assert {p.name for p in paths} == {"report.md", "report.json", "VulnerableAssets.csv", "VendorWatch.csv", "Disclosures.csv"}

    with open(tmp_path / "intel-out" / "VulnerableAssets.csv", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows and rows[0]["SearchKey"] == "web01" and {"CVE", "Priority", "InKEV", "EPSS", "Reasons"} <= set(rows[0])
    with open(tmp_path / "intel-out" / "VendorWatch.csv", newline="", encoding="utf-8") as fh:
        vw = list(csv.DictReader(fh))
    keys = [r["SearchKey"] for r in vw]
    assert "synology" in keys and "synology" in keys and "vanguard group" in keys and len(keys) == len(set(keys))
    assert next(r for r in vw if r["SearchKey"] == "old gone vendor")["Monitored"] == "0"

    data = json.loads((tmp_path / "intel-out" / "report.json").read_text(encoding="utf-8"))
    assert data["meta"]["stack_kind"] == "example" and data["findings"][0]["reasons"]
    md = (tmp_path / "intel-out" / "report.md").read_text(encoding="utf-8")
    assert "## Fix first" in md and "## Sources" in md and chr(0x2014) not in md


def test_csv_cells_cannot_inject_formulas():
    assert report.csv_safe("=HYPERLINK(\"http://x\")") == "'=HYPERLINK(\"http://x\")"
    assert report.csv_safe("+1") == "'+1" and report.csv_safe("@SUM(A1)") == "'@SUM(A1)"
    assert report.csv_safe("fine") == "fine" and report.csv_safe(None) == "" and report.csv_safe(3.5) == "3.5"
    assert "\n" not in report.csv_safe("a\nb")


def test_markdown_neutralises_untrusted_text():
    out = report.md("a | b\n<script>`x`</script>", 100)
    assert "|" not in out and "<" not in out and "`" not in out and "\n" not in out
    assert len(report.md("x" * 500, 50)) == 50


# ---- mapping ---------------------------------------------------------------

def test_load_inventory_validates():
    with pytest.raises(mapping.InventoryError):
        mapping.load_inventory(__file__)


def write_inv(tmp_path, data):
    p = tmp_path / "inv.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def linux_inv():
    return {
        "schema": "intel-inventory/1", "host": "web01",
        "os": {"family": "linux", "id": "ubuntu", "name": "Ubuntu 22.04.4 LTS", "version_id": "22.04"},
        "software": [
            {"name": "openssh-server", "version": "1:9.6p1-3ubuntu13.5"},
            {"name": "nginx", "version": "1.18.0-6ubuntu14"},
            {"name": "libfoo-dev", "version": "1.0"},
            "garbage",
            {"name": 5},
        ],
    }


def test_map_linux_uses_alias_table_and_drops_unknown_libraries(tmp_path):
    inv = mapping.load_inventory(write_inv(tmp_path, linux_inv()))
    m = mapping.Mapper(load_aliases(), None)
    a = mapping.inventory_to_asset(inv, m)
    by = {s.product: s for s in a.software}
    assert by["openssh"].version == "9.6p1" and by["openssh"].cpe == "cpe:2.3:a:openbsd:openssh:*:*:*:*:*:*:*:*"
    assert by["nginx"].cpe.startswith("cpe:2.3:a:f5:nginx")
    assert by["ubuntu_linux"].cpe == "cpe:2.3:o:canonical:ubuntu_linux:22.04:*:*:*:*:*:*:*"
    assert "libfoo-dev" not in by and m.stats.dropped == 1


def test_map_windows_marks_unmatched_for_review_and_maps_os_build(tmp_path):
    inv = mapping.load_inventory(write_inv(tmp_path, {
        "schema": "intel-inventory/1", "host": "LAB-WIN11",
        "os": {"family": "windows", "name": "Windows 11 Pro", "version": "10.0.22631", "build": "22631.4460"},
        "software": [
            {"name": "Microsoft Visual Studio Code", "version": "1.90.0", "publisher": "Microsoft Corporation"},
            {"name": "Mystery Tool", "version": "2.0", "publisher": "Nobody Inc"},
        ],
    }))
    m = mapping.Mapper(load_aliases(), None)
    a = mapping.inventory_to_asset(inv, m)
    os_sw = a.software[0]
    assert a.os == "Windows 11 23H2" and os_sw.cpe == "cpe:2.3:o:microsoft:windows_11_23h2:-:*:*:*:*:*:*:*"
    vsc = next(s for s in a.software if s.product == "visual_studio_code")
    assert vsc.vendor == "microsoft" and vsc.cpe
    mystery = next(s for s in a.software if s.product == "Mystery Tool")
    assert mystery.cpe is None and mystery.review and mystery.vendor == "nobody"
    assert m.stats.review == 1


def test_map_proposes_cpe_from_nvd_dictionary_within_budget():
    exact = {"totalResults": 1, "products": [{"cpe": {"cpeName": "cpe:2.3:a:acme:widget:-:*:*:*:*:*:*:*", "deprecated": False, "titles": [{"lang": "en", "title": "Acme Widget"}]}}]}
    fc = FakeClient([("cpeMatchString=cpe:2.3:a:acme:widget", exact), ("cpes/2.0", {"totalResults": 0, "products": []})])
    m = mapping.Mapper(load_aliases(), Nvd(fc, api_key=""), lookup_limit=1)
    assert m.propose_cpe("acme", "widget") == "cpe:2.3:a:acme:widget:*:*:*:*:*:*:*:*"
    assert m.propose_cpe("acme", "other") is None  # budget of one lookup is spent
    assert len(fc.calls) == 1


def test_map_keyword_fallback_picks_the_matching_vendor():
    products = [{"cpe": {"cpeName": f"cpe:2.3:a:{v}:{p}:1:*:*:*:*:*:*:*", "deprecated": False}} for v, p in
                [("acme", "widget_pro"), ("acme", "widget_pro"), ("other", "widget")]]
    fc = FakeClient([("cpeMatchString", {"totalResults": 0, "products": []}), ("keywordSearch", {"totalResults": 3, "products": products})])
    m = mapping.Mapper(load_aliases(), Nvd(fc, api_key=""), lookup_limit=5)
    assert m.propose_cpe("Acme", "Widget Pro") == "cpe:2.3:a:acme:widget_pro:*:*:*:*:*:*:*:*"


def test_merge_keeps_manual_entries_and_exposure(tmp_path):
    existing = [Asset("web01", "server", "old", "internet", 5, [Software("a", "manual-thing", "1", None, source="manual"), Software("b", "stale", "1", None, source="inventory")])]
    new = Asset("WEB01", "server", "Ubuntu 22.04", "lan", 3, [Software("openbsd", "openssh", "9.6p1", None, source="inventory")])
    merged = mapping.merge(existing, new)
    assert len(merged) == 1 and merged[0].exposure == "internet" and merged[0].criticality == 5
    assert [s.product for s in merged[0].software] == ["manual-thing", "openssh"] and merged[0].os == "Ubuntu 22.04"


def test_dump_stack_round_trips_through_the_loader(tmp_path):
    from intel import model

    inv = mapping.load_inventory(write_inv(tmp_path, linux_inv()))
    a = mapping.inventory_to_asset(inv, mapping.Mapper(load_aliases(), None))
    f = tmp_path / "stack.yaml"
    f.write_bytes(mapping.dump_stack([a]).encode("utf-8"))
    assert not f.read_bytes().startswith(b"\xef\xbb\xbf")
    back = model.load_stack(f)
    assert back[0].name == "web01" and back[0].software[0].source == "inventory"


def test_cli_map_refuses_to_overwrite_the_example(tmp_path, capsys):
    from intel.cli import main

    inv = write_inv(tmp_path, linux_inv())
    assert main(["map", str(inv), "--out", str(tmp_path / "stack.example.yaml"), "--no-lookup"]) == 2


def test_cli_map_writes_stack(tmp_path, capsys):
    from intel.cli import main

    inv = write_inv(tmp_path, linux_inv())
    out = tmp_path / "stack.yaml"
    assert main(["map", str(inv), "--out", str(out), "--no-lookup"]) == 0
    assert out.is_file() and "openssh" in out.read_text(encoding="utf-8")


# ---- http client -----------------------------------------------------------

def test_client_refuses_non_https_without_touching_the_network(tmp_path):
    c = Client(cache_dir=tmp_path)
    for url in ("http://example.org/x", "file:///etc/passwd", "ftp://example.org/x"):
        with pytest.raises(FetchError):
            c.get_json(url)


def test_build_url_drops_none_and_encodes():
    u = build_url("https://x.example/a", {"q": "a b", "skip": None, "n": 3})
    assert "q=a+b" in u and "skip" not in u and "n=3" in u
    assert build_url("https://x.example/a?z=1", {"y": 2}) == "https://x.example/a?z=1&y=2"


def test_disk_cache_round_trip_and_expiry(tmp_path):
    import os
    import time

    from intel.http import DiskCache

    c = DiskCache(tmp_path)
    c.put("k", {"a": 1})
    assert c.get("k", ttl=60) == {"a": 1}
    assert c.get("k", ttl=0) is None
    f = next(tmp_path.glob("*.json"))
    os.utime(f, (time.time() - 3600, time.time() - 3600))
    assert c.get("k", ttl=60) is None
    assert DiskCache(None).get("k", 60) is None
