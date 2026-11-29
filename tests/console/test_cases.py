"""The Cases page API: list, detail, grading, queueing, and the Monitor events for cases."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from consolekit import start


@pytest.fixture()
def cctx(demo_ctx, tmp_path):
    """A private copy of the demo's reviews and case folders, so grading in a test changes nothing shared."""
    base = demo_ctx.src
    rv, soc, sb = tmp_path / "reviews", tmp_path / "soc", tmp_path / "sandbox"
    shutil.copytree(base.reviews_dir, rv)
    shutil.copytree(base.soc_dir, soc)
    shutil.copytree(base.sandbox_dir, sb)
    return replace(demo_ctx, src=replace(base, reviews_dir=rv, soc_dir=soc, sandbox_dir=sb))


@pytest.fixture()
def cc(cctx):
    srv, c, _ = start(cctx)
    yield c
    srv.shutdown()
    srv.server_close()


def get(c, path):
    st, body, _ = c.get(path)
    return st, body


def test_the_list_shows_demo_cases_with_the_urgent_ones_first(cc):
    st, d = get(cc, "/api/cases")
    assert st == 200 and [c["outcome"] for c in d["cases"]][0] == "Act" and d["counts"]["Act"] == 1 and d["demo"] is True
    first = d["cases"][0]
    assert first["id"] == "case-cve-2025-90003" and first["cve"] == "CVE-2025-90003" and first["external"] is True and first["graded"] is False and first["assets"] == ["edge-fw-01"]
    assert set(d["queue"]) == {"pending", "running", "done", "failed"}


def test_the_detail_lays_out_the_argument_role_by_role(cc):
    st, d = get(cc, "/api/cases/case-cve-2025-90003")
    c = d["case"]
    assert st == 200 and set(c["roles"]) == {"vulnerability_analyst", "threat_intel_analyst", "cloud_architect", "soc_lead", "detection_engineer", "incident_responder", "comms_internal", "comms_external"}
    assert c["decision"]["outcome"] == "Act" and c["openvex"]["statements"][0]["status"] == "affected" and set(c["comms"]) == {"internal", "external"}
    assert c["preconditions"]["checked"] and c["facts"]["cve"] == "CVE-2025-90003" and "summary" not in c
    assert d["form"]["outcomes"] == ["Track", "Track*", "Attend", "Act"] and "useful" in d["form"]["ratings"] and d["review"]["grade"] is None


def test_unknown_and_malformed_case_ids(cc):
    assert get(cc, "/api/cases/case-cve-2099-0001")[0] == 404
    for bad in ("/api/cases/..%2F..%2Fetc%2Fpasswd", "/api/cases/case-../x", "/api/cases/CASE-X", "/api/cases/case-" + "a" * 90):
        assert get(cc, bad)[0] == 404


def test_grading_a_case_stores_it_through_the_reviews_package(cc):
    grade = {"decision": "disagree", "correct_outcome": "Attend", "wrong_preconditions": [{"id": "p4", "correct": "not_met"}],
             "roles": {"soc_lead": {"rating": "wrong", "comment": "<script>alert(1)</script> too high"}}, "comment": "x"}
    st, r, _ = cc.post("/api/cases/grade", {"id": "case-cve-2025-90003", "grade": grade})
    assert st == 200 and r["review"]["grade"]["correct_outcome"] == "Attend" and r["review"]["status"] == "finding"
    d = get(cc, "/api/cases/case-cve-2025-90003")[1]
    assert d["review"]["grade"]["roles"]["soc_lead"]["comment"].startswith("<script>")  # stored as plain text, the page only ever uses textContent
    assert get(cc, "/api/cases")[1]["cases"][0]["graded"] is True
    item = get(cc, "/api/reviews/item/case-cve-2025-90003")[1]
    assert item["item"]["type"] == "case" and item["evidence"] == {"case": "case-cve-2025-90003"} and any("SOC lead" in str(b) for b in item["writeup"]["blocks"])
    st, r, _ = cc.post("/api/cases/grade", {"id": "case-cve-2025-90001", "grade": {"decision": "agree"}})
    assert st == 200 and r["review"]["status"] == "ok"


def test_bad_grades_are_refused(cc):
    for body in ({"id": "case-cve-2025-90003", "grade": {"decision": "disagree"}}, {"id": "case-cve-2025-90003", "grade": {"decision": "agree", "wrong_preconditions": [{"id": "p99", "correct": "met"}]}},
                 {"id": "case-cve-2025-90003", "grade": "agree"}, {"id": "case-nope-nope", "grade": {"decision": "agree"}}, {"grade": {"decision": "agree"}}):
        st, r, _ = cc.post("/api/cases/grade", body)
        assert st in (400, 404) and "error" in r
    assert get(cc, "/api/cases/case-cve-2025-90003")[1]["review"]["grade"] is None


def test_grading_needs_the_csrf_token(cc):
    st, _, _ = cc.post("/api/cases/grade", {"id": "case-cve-2025-90003", "grade": {"decision": "agree"}}, csrf="wrong")
    assert st == 403
    st, _, _ = cc.post("/api/cases/grade", {"id": "case-cve-2025-90003", "grade": {"decision": "agree"}}, origin="http://evil.example")
    assert st == 403


def test_the_demo_does_not_queue_work_but_a_real_console_does(cctx, cc):
    assert cc.post("/api/cases/enqueue", {"cve": "CVE-2025-90001"})[0] == 409
    real = replace(cctx, demo=False)
    srv, c, _ = start(real)
    try:
        st, r, _ = c.post("/api/cases/enqueue", {"cve": "cve-2025-12345"})
        assert st == 200 and r["added"] is True and r["queue"]["pending"] == 1
        assert c.post("/api/cases/enqueue", {"cve": "CVE-2025-12345"})[1]["added"] is False
        for bad in ("nonsense", "CVE-1-2", "CVE-2025-12345; rm -rf /", ""):
            assert c.post("/api/cases/enqueue", {"cve": bad})[0] == 400
        assert get(c, "/api/cases")[1]["queue"]["pending"] == 1
        from soc.queue import SocQueue
        q = SocQueue(Path(real.src.soc_dir) / "queue.db")
        assert q.jobs()[0]["priority"] == 50
        q.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_monitor_shows_case_events_and_flags_act(cc):
    st, m = get(cc, "/api/monitor")
    assert st == 200
    ev = [e for e in m["events"] if e["kind"].startswith("case_")]
    kinds = {e["kind"] for e in ev}
    assert {"case_opened", "case_decision", "case_act"} <= kinds
    act = next(e for e in ev if e["kind"] == "case_act")
    assert act["severity"] == "bad" and act["href"] == "#/cases/case-cve-2025-90003" and "ACT" in act["text"]
    assert next(e for e in ev if e["kind"] == "case_opened")["severity"] == "info"


def test_the_page_is_wired_into_the_app_shell():
    root = Path(__file__).resolve().parents[2] / "console" / "static"
    js = (root / "js" / "cases.js").read_text(encoding="utf-8")
    assert "/api/cases" in js and "/api/cases/grade" in js and "document.createTextNode" not in js  # all text goes through the h() helper
    assert 'import { cases, caseDetail } from "./cases.js"' in (root / "js" / "app.js").read_text(encoding="utf-8")
    assert '"/js/cases.js"' in (root / "sw-routes.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "http://", "https://"):
        assert bad not in js
