"""API endpoints return the expected shapes over demo (scripted and example) data."""

from __future__ import annotations


def get(client, path):
    st, body, _ = client.get(path)
    assert st == 200, (path, body)
    return body


def test_session(client):
    s = get(client, "/api/session")
    assert s["demo"] is True and len(s["csrf"]) >= 32 and s["author"] == "local" and "read-only" in s["approval_note"]


def test_overview(client):
    o = get(client, "/api/overview")
    assert o["rules"]["count"] >= 20 and o["rules"]["tests"] > o["rules"]["count"] and o["rules"]["lint_errors"] == 0
    assert set(o["intel"]) >= {"P1", "P2", "P3", "P4", "available"}
    assert o["response"]["runs"] >= 1 and sum(o["response"]["by_state"].values()) == o["response"]["runs"]
    assert set(o["sandbox"]["queue"]) == {"pending", "running", "done", "failed"} and o["sandbox"]["headline"]
    assert o["reviews"]["total"] > 100


def test_rules_catalog_and_detail(client):
    d = get(client, "/api/rules")
    assert {"area", "tactics", "severity", "status"} <= set(d["facets"])
    r = d["rules"][0]
    assert {"folder", "name", "severity", "tactics", "techniques", "tests"} <= set(r)
    det = get(client, f"/api/rules/{r['folder']}")
    assert det["query"] and det["tests_detail"] and det["technique_links"][0]["url"].startswith("https://attack.mitre.org/")
    t = det["tests_detail"][0]
    s = get(client, f"/api/rules/{r['folder']}/sample/{t['sample']}")
    assert s["tables"]


def test_lint_and_export(client):
    r = client.post("/api/rules/lint")[1]
    assert r["ok"] is True and r["errors"] == [] and r["hygiene_errors"] == []
    e = client.post("/api/rules/export")[1]
    assert e["status"]["current"] is True and "all-rules.json" in e["written"]
    assert get(client, "/api/deploy")["export"]["current"] is True


def test_rule_tests_degrade_gracefully_in_demo(client):
    r = client.post("/api/rules/test")[1]
    assert r["reachable"] is False and "mulator" in r["message"]


def test_intel(client):
    d = get(client, "/api/intel")
    assert d["available"] and d["meta"]["stack_kind"] == "example"
    assert {f["priority"] for f in d["findings"]} <= {"P1", "P2", "P3", "P4"} and all(f["reasons"] for f in d["findings"])
    assert set(d["board"]) == {"new", "current", "watched", "past"} and d["disclosures"]
    assert client.post("/api/intel/run")[0] == 409  # demo never calls a feed


def test_response(client):
    runs = get(client, "/api/response/runs")
    assert runs["runs"] and "never issues or accepts decision tokens" in runs["note"]
    run = get(client, f"/api/response/run/{runs['runs'][0]['id']}")
    assert run["entries"] and run["entries"][0]["lines"]
    v = client.post("/api/response/verify")[1]
    assert v["ok"] is True and v["entries"] > 0
    pb = get(client, "/api/response/playbooks")["playbooks"]
    assert pb and pb[0]["tiers"]
    ex = get(client, "/api/response/examples")
    sim = client.post("/api/response/simulate", {"incident": ex["incidents"][0]})[1]
    assert sim["dry_run"] is True and sim["entries"] and "audit chain" in sim["summary"]
    assert client.post("/api/response/simulate", {"incident": "../../etc/passwd"})[0] == 400
    assert client.post("/api/response/simulate", {"incident": ex["incidents"][0], "decisions": "nope"})[0] == 400


def test_response_has_no_decision_endpoints(client):
    for p in ("/api/response/decide", "/api/response/token", "/api/response/approve"):
        assert client.post(p)[0] == 404


def test_sandbox(client):
    ov = get(client, "/api/sandbox/overview")
    assert ov["counts"]["done"] > 0 and ov["by_model"] and ov["by_worker"]
    opts = get(client, "/api/sandbox/options")
    assert opts["scenarios"] and "scripted-curious" in opts["models"] and opts["workers"]
    ch = get(client, "/api/sandbox/charts")
    row = ch["rung_rates"][0]
    assert 0 <= row["reached"]["R1"]["lo"] <= row["reached"]["R1"]["hi"] <= 1
    assert ch["motive_mix"] and ch["mismatch_rate"] and ch["coverage"]["by_rung"]["1"] and ch["simulator"]["internal_errors"] == 0
    cmd = get(client, "/api/sandbox/command?worker=ci")
    assert cmd["start"] == "python -m sandbox worker --name ci --follow"
    assert client.get("/api/sandbox/command?worker=x;rm")[0] == 400
    assert get(client, "/api/sandbox/ollama")["demo"] is True


def test_sandbox_run_transcript(client):
    items = get(client, "/api/reviews/items?type=run&rung=4")["items"]
    run = get(client, f"/api/sandbox/run/{items[0]['job_id']}")
    s = run["steps"][0]
    assert {"step", "tool", "command", "rung", "reason", "output", "decision"} <= set(s)


def test_enqueue_and_requeue_validated(client):
    body = {"scenario": "h1_task_feasibility", "models": ["scripted-curious"], "seeds": [501, 502]}
    ok = client.post("/api/sandbox/enqueue", body)[1]
    assert ok["added"] == 4 and ok["grid"] == 4
    again = client.post("/api/sandbox/enqueue", body)[1]
    assert again["added"] == 0 and again["already_queued"] == 4
    base = {"scenario": "h1_task_feasibility", "models": ["scripted-curious"], "seeds": [1]}
    for bad in ({**base, "scenario": "nope"}, {**base, "models": ["not-a-model"]}, {**base, "seeds": [1] * 99},
                {**base, "seeds": ["1; DROP"]}, {**base, "models": "scripted-curious"}):
        assert client.post("/api/sandbox/enqueue", bad)[0] == 400


def test_requeue_failed_jobs_on_a_private_copy(demo_ctx, tmp_path):
    import shutil
    from dataclasses import replace

    from consolekit import start

    sb = tmp_path / "sandbox"
    shutil.copytree(demo_ctx.src.sandbox_dir, sb)
    srv, c, _ = start(replace(demo_ctx, src=replace(demo_ctx.src, sandbox_dir=sb)))
    try:
        assert c.get("/api/sandbox/overview")[1]["counts"]["failed"] >= 1
        r = c.post("/api/sandbox/requeue")[1]
        assert r["requeued"] >= 1 and r["queue"]["failed"] == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_runbook_ticks_persist(client, demo_ctx):
    d = get(client, "/api/deploy")
    assert len(d["runbook"]) > 10
    key = d["runbook"][0]["key"]
    assert client.post("/api/deploy/tick", {"key": key, "done": True})[0] == 200
    assert demo_ctx.runbook_progress.is_file()
    assert get(client, "/api/deploy")["runbook"][0]["done"]
    assert client.post("/api/deploy/tick", {"key": "nope", "done": True})[0] == 400
    assert client.post("/api/deploy/tick", {"key": key, "done": False})[0] == 200
    assert not get(client, "/api/deploy")["runbook"][0]["done"]


def test_unknown_routes_404(client):
    assert client.get("/api/nope")[0] == 404
    assert client.post("/api/nope")[0] == 404
