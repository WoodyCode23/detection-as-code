import datetime as dt

import pytest

from intel import lifecycle
from intel.feeds.epss import Epss
from intel.feeds.kev import KevEntry
from intel.model import Vendor
from intel.triage import Finding, score

TODAY = dt.date(2026, 11, 27)


def kev(ransomware=False, added=dt.date(2026, 11, 1)):
    return KevEntry("CVE-2024-0001", "Acme", "Widget", "Acme Widget flaw", added, dt.date(2026, 11, 22), ransomware, "")


def finding(cvss=7.5, match="version", estimated=False):
    return Finding("host1", "Widget 1.0", "CVE-2024-0001", "nvd", match, cvss, estimated)


def test_kev_dominates_and_is_always_at_least_p2():
    t = score(finding(cvss=2.0), "isolated", 1, "current", kev(), None)
    assert t.breakdown["kev"] == 50 and t.priority == "P2"
    quiet = score(finding(cvss=9.8), "isolated", 1, "current", None, Epss("CVE-2024-0001", 0.0, 0.0))
    assert quiet.priority != "P1" and quiet.score < t.score + 20


def test_kev_on_internet_facing_asset_is_p1():
    t = score(finding(cvss=2.0), "internet", 1, "current", kev(), None)
    assert t.priority == "P1"


def test_ransomware_flag_adds_points_and_a_reason():
    plain = score(finding(), "lan", 3, "current", kev(False), None)
    ransom = score(finding(), "lan", 3, "current", kev(True), None)
    assert ransom.score - plain.score == 10
    assert any("ransomware" in r for r in ransom.reasons)


def test_epss_scales_and_saturates():
    lo = score(finding(), "lan", 3, "current", None, Epss("c", 0.05, 0.5))
    hi = score(finding(), "lan", 3, "current", None, Epss("c", 0.9, 0.99))
    assert lo.breakdown["epss"] == 3.0 and hi.breakdown["epss"] == 30.0


def test_exposure_and_criticality_weights():
    a = score(finding(), "internet", 5, "current", None, None)
    b = score(finding(), "isolated", 1, "current", None, None)
    assert a.breakdown["exposure"] == 15 and a.breakdown["criticality"] == 12
    assert b.breakdown["exposure"] == 0 and b.breakdown["criticality"] == 0


def test_new_vendor_bump_only_for_new():
    assert "new_vendor" in score(finding(), "lan", 3, "new", None, None).breakdown
    assert "new_vendor" not in score(finding(), "lan", 3, "current", None, None).breakdown


def test_priority_bands():
    from intel.triage import _priority

    assert [_priority(x, False, "lan") for x in (80, 79.9, 55, 54.9, 30, 29.9)] == ["P1", "P2", "P2", "P3", "P3", "P4"]


def test_non_kev_worst_case_is_p2_not_p1():
    t = score(finding(10.0), "internet", 5, "current", None, Epss("c", 1.0, 1.0))
    assert t.score == 77.0 and t.priority == "P2"


def test_every_point_has_a_reason():
    t = score(finding(), "internet", 4, "new", kev(True), Epss("c", 0.4, 0.97))
    assert round(sum(t.breakdown.values()), 1) == t.score
    for key in ("in CISA KEV", "ransomware", "EPSS", "CVSS", "exposure", "criticality", "new vendor"):
        assert any(key in r for r in t.reasons), key


def test_missing_scores_are_explained_not_hidden():
    t = score(finding(cvss=None), "lan", 3, "current", None, None)
    assert any("no CVSS" in r for r in t.reasons) and any("no EPSS" in r for r in t.reasons)


def test_estimated_cvss_and_product_level_match_are_flagged():
    t = score(finding(8.0, "product", True), "lan", 3, "current", None, None)
    assert any("estimated" in r for r in t.reasons) and any("version not verified" in r for r in t.reasons)


# ---- lifecycle -------------------------------------------------------------

def test_add_months_clamps_day():
    assert lifecycle.add_months(dt.date(2026, 1, 31), 1) == dt.date(2026, 2, 28)
    assert lifecycle.add_months(dt.date(2026, 11, 27), -24) == dt.date(2024, 11, 27)
    assert lifecycle.add_months(dt.date(2026, 11, 15), 2) == dt.date(2027, 1, 15)


@pytest.mark.parametrize("status,triage,scorecard", [("new", True, False), ("current", True, False), ("watched", False, True), ("past", False, False)])
def test_plan_by_status(status, triage, scorecard):
    v = Vendor("V", status=status, until=dt.date(2026, 1, 31))
    p = lifecycle.plan_for(v, TODAY)
    assert (p.triage, p.scorecard) == (triage, scorecard)
    assert p.monitor is True  # all four are monitored on this date


def test_past_vendor_is_monitored_only_inside_the_window():
    v = Vendor("Gone", status="past", until=dt.date(2025, 1, 31))
    assert lifecycle.plan_for(v, dt.date(2027, 1, 31), 24).monitor is True
    ended = lifecycle.plan_for(v, dt.date(2027, 2, 1), 24)
    assert ended.monitor is False and "ended" in ended.label
    assert lifecycle.plan_for(v, dt.date(2026, 6, 1), 6).monitor is False  # shorter window configured
    assert not lifecycle.plan_for(v, TODAY).triage


def test_scorecard_counts_kev_in_window_and_matches_aliases():
    vendor = Vendor("Acme", aliases=["Acme Systems"], status="watched")
    entries = [
        KevEntry("CVE-2025-0001", "Acme Systems", "A", "n", dt.date(2026, 6, 1), None, True, ""),
        KevEntry("CVE-2020-0001", "Acme", "A", "old", dt.date(2020, 6, 1), None, False, ""),
        KevEntry("CVE-2025-0002", "Acme Credit Union", "A", "other", dt.date(2026, 6, 1), None, False, ""),
    ]
    sc = lifecycle.build_scorecard(vendor, entries, {"A": 12, "B": None}, 0, TODAY)
    assert (sc.kev_total, sc.kev_24m, sc.ransomware_24m) == (2, 1, 1)
    assert sc.signal == "high" and sc.cve_24m == {"A": 12, "B": None}


def test_scorecard_signal_levels():
    v = Vendor("Quiet", status="watched")
    assert lifecycle.build_scorecard(v, [], {}, 0, TODAY).signal == "low"
    assert lifecycle.build_scorecard(v, [], {"p": 150}, 0, TODAY).signal == "medium"
    assert lifecycle.build_scorecard(v, [], {}, 1, TODAY).signal == "high"
