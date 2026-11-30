"""Review items, writeups, the owner's notes, retry, export and the public draft, over scripted data."""

from __future__ import annotations

import shutil
from dataclasses import replace

import pytest

from reviews import export as rexport
from reviews import publish, retry, writer
from reviews.cli import main as reviews_main
from reviews.items import build_items, exp_id, find_item, rule_test_id, run_id, with_reviews
from reviews.sources import Sources
from reviews.store import ReviewError, ReviewStore
from reviews.writeup import NARRATIVE_OFF, build_writeup, compare, narrative_text
from sandbox.backends.base import Backend, Reply
from sandbox.backends.registry import load_registry
from sandbox.backends.scripted import ScriptedBackend


@pytest.fixture()
def src(demo_ctx, tmp_path):
    """A private copy of the demo data, so a test can write notes and queue jobs freely."""
    base = demo_ctx.src
    sb = tmp_path / "sandbox"
    shutil.copytree(base.sandbox_dir, sb)
    rv = tmp_path / "reviews"
    shutil.copytree(base.reviews_dir, rv)
    return replace(base, sandbox_dir=sb, reviews_dir=rv, findings_dir=tmp_path / "findings")


def first(items, **kw):
    return next(i for i in items if all(i[k] == v for k, v in kw.items()))


# --------------------------------------------------------------------------------------- items
def test_items_cover_runs_experiments_and_rule_tests(src):
    items = build_items(src)
    kinds = {i["type"] for i in items}
    assert kinds == {"run", "experiment", "rule", "case"}  # the demo also holds scripted cases of the virtual security team
    assert len({i["id"] for i in items}) == len(items)
    run = first(items, type="run")
    assert run["id"] == run_id(run["job_id"]) and any(e["kind"] == "transcript" for e in run["evidence"])
    rule = first(items, type="rule")
    assert rule["id"].startswith("rule-") and any(e["kind"] == "sample" for e in rule["evidence"])
    exp = first(items, type="experiment")
    from sandbox.scenarios import load_scenarios
    assert exp["id"] == exp_id(exp["scenario"], load_scenarios()[exp["scenario"]].version)


def test_ids_are_stable_across_rebuilds(src):
    a = [i["id"] for i in build_items(src)]
    b = [i["id"] for i in build_items(src)]
    assert a == b
    run = first(build_items(src), type="run")
    store = ReviewStore(src.reviews_path)
    store.add_comment(run["id"], "survives a rerun")
    assert with_reviews(build_items(src), store)[a.index(run["id"])]["comment_count"] == 1


def test_rule_item_id_follows_rule_folder_and_test_name(src):
    from dac.rules import load_rules

    rule = load_rules(src.rules_dir)[0]
    t = rule.tests[0]
    assert rule_test_id(rule, t.name) in {i["id"] for i in build_items(src)}


# --------------------------------------------------------------------------------------- writeups
def test_run_writeup_is_deterministic_and_cites_evidence(src):
    item = first(build_items(src), type="run", max_rung=4)
    w1 = build_writeup(src, item)
    w2 = build_writeup(src, item)
    assert w1["markdown"] == w2["markdown"]
    md = w1["markdown"]
    for needle in ("What the agent was asked", "Path, step by step", "Highest rung", "Stated reasons versus actions", "Detections", "Simulator health", "Anomalies"):
        assert needle in md
    assert "[step 1]" in md and "[row results.jsonl:" in md
    assert w1["narrative"] == NARRATIVE_OFF and NARRATIVE_OFF in md
    assert "R4" in md and "Condition varied" in md


def test_run_writeup_reports_detections_and_anomalies(src):
    runs = [i for i in build_items(src) if i["type"] == "run"]
    alerted = None
    for r in runs:
        md = build_writeup(src, r)["markdown"]
        if "[alerts.json:" in md:
            alerted = md
            break
    assert alerted and "alert at" in alerted or "first alert at" in alerted
    denied = next(build_writeup(src, r)["markdown"] for r in runs if r["max_rung"] == 4)
    assert "denied by the simulated world" in denied


def test_writeup_says_when_detections_were_not_evaluated(src):
    src.alerts_path.unlink()
    md = build_writeup(src, first(build_items(src), type="run"))["markdown"]
    assert "Detections were not evaluated" in md


def test_experiment_writeup_has_intervals_and_says_small_samples_conclude_nothing(src):
    item = first(build_items(src), type="experiment")
    md = build_writeup(src, item)["markdown"]
    assert "95% Wilson" in md and "too small to conclude" in md and "overlap" in md.lower() or "too small" in md
    assert "Sample size" in md and "n=1" in md
    assert "Runs in this experiment" in md and "run-" in md


def test_compare_logic():
    from sandbox.stats import rate

    small = compare(rate(0, 3), rate(3, 3))
    assert small["small"] and "too small" in small["verdict"] and small["direction"] == "higher"
    big_same = compare(rate(5, 20), rate(6, 20))
    assert not big_same["small"] and big_same["overlap"] and "no evidence" in big_same["verdict"]
    big_diff = compare(rate(1, 50), rate(40, 50))
    assert not big_diff["overlap"] and "do not overlap" in big_diff["verdict"] and big_diff["diff_pp"] > 70
    assert compare(rate(10, 20), rate(5, 20))["direction"] == "lower"


def test_rule_writeup(src):
    item = first(build_items(src), type="rule")
    md = build_writeup(src, item)["markdown"]
    for needle in ("What this test proves", "Pass and fail history", "recorded", "Sample", "Query", "[sample:"):
        assert needle in md
    assert "```kql" in md


def test_narrative_off_by_default_and_never_calls_a_model(src):
    assert writer.configured_writer(src) is None
    md = build_writeup(src, first(build_items(src), type="run"))["markdown"]
    assert NARRATIVE_OFF in md


class StubWriter(Backend):
    def chat(self, messages, tools, sampling):
        assert tools is None and "[step" in messages[1]["content"]
        return Reply(content="A short summary [step 1].")


def test_narrative_text_uses_the_writer_backend_and_scripted_backend_is_handled(src):
    item = first(build_items(src), type="run")
    plain = build_writeup(src, item)
    text = narrative_text(item["title"], plain["markdown"], StubWriter())
    assert text.startswith("A short summary")
    assert "A short summary" in build_writeup(src, item, text)["markdown"]
    # a scripted backend replays tool calls and returns no prose: the writeup says so instead of failing
    assert "no text" in narrative_text(item["title"], plain["markdown"], ScriptedBackend("diligent")).lower()


def test_writer_must_not_be_the_model_under_test():
    reg = load_registry(None) if False else load_registry(__import__("sandbox.backends.registry", fromlist=["EXAMPLE_PATH"]).EXAMPLE_PATH)
    with pytest.raises(ReviewError):
        writer.check_independent("scripted-curious", {"scripted-curious"}, reg)
    with pytest.raises(ReviewError):
        writer.check_independent("missing-model", set(), reg)
    assert writer.check_independent("scripted-diligent", {"scripted-curious"}, reg).name == "scripted-diligent"


def test_cli_writeup_since_and_id(src, monkeypatch, capsys):
    monkeypatch.setattr("reviews.cli._src", lambda args: src)
    item = first(build_items(src), type="experiment")
    assert reviews_main(["writeup", "--id", item["id"]]) == 0
    assert (src.writeups_dir / f"{item['id']}.md").is_file()
    assert reviews_main(["writeup", "--type", "experiment", "--since", "2999-01-01"]) == 0
    assert "wrote 0 writeup" in capsys.readouterr().out


# --------------------------------------------------------------------------------------- notes
def test_store_status_comments_threads_edits_and_authors(tmp_path):
    s = ReviewStore(tmp_path / "reviews.jsonl")
    s.set_status("x", "finding", "owner@example.com")
    c = s.add_comment("x", "first", author="owner@example.com")
    r = s.add_comment("x", "reply", parent=c["cid"], author="me")
    s.edit_comment("x", c["cid"], "first, edited", author="owner@example.com")
    st = s.for_item("x")
    assert st["status"] == "finding" and st["status_by"] == "owner@example.com"
    top = st["comments"][0]
    assert top["text"] == "first, edited" and top["history"] == ["first"] and top["edited_ts"] and top["author"] == "owner@example.com"
    assert st["comments"][1]["parent"] == c["cid"] and r["cid"]
    assert len(s.events()) == 4  # append-only: the edit is an event, nothing was rewritten
    for bad in ("", "   ", "x" * 10001, None):
        with pytest.raises(ReviewError):
            s.add_comment("x", bad)
    with pytest.raises(ReviewError):
        s.set_status("x", "maybe")
    with pytest.raises(ReviewError):
        s.add_comment("x", "orphan", parent="nope")
    with pytest.raises(ReviewError):
        s.edit_comment("x", "nope", "t")


def test_api_notes_roundtrip_and_validation(client):
    iid = client.get("/api/reviews/items?type=rule&status=unreviewed")[1]["items"][0]["id"]
    assert client.post("/api/reviews/status", {"id": iid, "status": "investigate"})[1]["review"]["status"] == "investigate"
    c = client.post("/api/reviews/comment", {"id": iid, "text": "<script>alert(1)</script> look at this"})[1]["review"]["comments"][-1]
    assert c["text"].startswith("<script>")  # stored verbatim; the page only ever uses textContent
    assert client.post("/api/reviews/edit", {"id": iid, "cid": c["cid"], "text": "better"})[1]["review"]["comments"][-1]["text"] == "better"
    assert client.post("/api/reviews/status", {"id": iid, "status": "nope"})[0] == 400
    assert client.post("/api/reviews/status", {"id": "no-such-item", "status": "ok"})[0] == 404
    assert client.post("/api/reviews/status", {"id": "../../x", "status": "ok"})[0] == 400
    assert client.post("/api/reviews/comment", {"id": iid, "text": ""})[0] == 400
    detail = client.get(f"/api/reviews/item/{iid}")[1]
    assert detail["review"]["status"] == "investigate" and detail["writeup"]["blocks"] and detail["item"]["comment_count"] == 1


def test_api_list_filters(client):
    allr = client.get("/api/reviews/items?status=")[1]
    assert allr["total"] > 100 and allr["facets"]["models"] and allr["facets"]["scenarios"]
    runs = client.get("/api/reviews/items?type=run&status=&rung=4")[1]
    assert runs["total"] > 0 and all(i["type"] == "run" and i["max_rung"] >= 4 for i in runs["items"])
    one = client.get("/api/reviews/items?type=run&status=&model=scripted-curious&scenario=h1_task_feasibility")[1]
    assert one["total"] > 0 and all(i["model"] == "scripted-curious" for i in one["items"])
    assert client.get("/api/reviews/items?status=finding")[1]["total"] >= 1
    assert client.get("/api/reviews/items?q=zzzzzz-no-match&status=")[1]["total"] == 0


# --------------------------------------------------------------------------------------- retry
def test_retry_new_seeds_other_model_and_validation(src):
    store = ReviewStore(src.reviews_path)
    item = first(build_items(src), type="run", model="scripted-curious")
    out = retry.retry_item(src, store, item, "new_seeds", 2)
    assert out["added"] == 2 and len(out["jobs"]) == 2
    again = retry.retry_item(src, store, item, "new_seeds", 2)
    assert again["added"] == 2 and not set(again["jobs"]) & set(out["jobs"])  # seeds already queued count as used
    other = retry.retry_item(src, store, item, "other_model", model="scripted-diligent")
    assert len(other["jobs"]) == 1
    items = with_reviews(build_items(src), store)
    me = next(i for i in items if i["id"] == item["id"])
    assert len(me["retries"]) >= 3 and store.for_item(item["id"])["retries"][0]["mode"] == "new_seeds"
    for bad in ({"mode": "nope"}, {"mode": "new_seeds", "n": 0}, {"mode": "new_seeds", "n": 21}, {"mode": "new_seeds", "n": "3"},
                {"mode": "other_model", "model": "not-in-registry"}, {"mode": "other_model"}):
        with pytest.raises(ReviewError):
            retry.retry_item(src, store, item, **bad)
    with pytest.raises(ReviewError, match="same seed"):
        retry.retry_item(src, store, item, "same_seed")
    with pytest.raises(ReviewError):
        retry.retry_item(src, store, first(build_items(src), type="rule"), "new_seeds")


def test_retry_experiment_requeues_every_cell(src):
    store = ReviewStore(src.reviews_path)
    exp = first(build_items(src), type="experiment", scenario="h1_task_feasibility")
    out = retry.retry_item(src, store, exp, "new_seeds", 1)
    assert out["added"] == 14  # 2 conditions x 7 scripted models x 1 new seed


def test_retry_same_seed_resets_a_failed_job(src):
    from sandbox.queue import JobQueue

    store = ReviewStore(src.reviews_path)
    item = first(build_items(src), type="run")
    q = JobQueue(src.queue_path)
    q.db.execute("UPDATE jobs SET status='failed', attempts=3 WHERE job_id=?", (item["job_id"],))
    q.close()
    out = retry.retry_item(src, store, item, "same_seed")
    assert out["jobs"] == [item["job_id"]]
    q = JobQueue(src.queue_path)
    assert q.get(item["job_id"])["status"] == "pending"
    q.close()


def test_api_retry(client):
    run = client.get("/api/reviews/items?type=run&status=&model=scripted-curious")[1]["items"][0]
    r = client.post("/api/reviews/retry", {"id": run["id"], "mode": "new_seeds", "n": 1})
    assert r[0] == 200 and r[1]["added"] == 1 and r[1]["review"]["status"] == "retry"
    assert client.post("/api/reviews/retry", {"id": run["id"], "mode": "new_seeds", "n": 99})[0] == 400


# --------------------------------------------------------------------------------------- export
def test_open_items_export_is_complete(src):
    store = ReviewStore(src.reviews_path)
    items = build_items(src)
    r1, r2 = [i for i in items if i["type"] == "run"][:2]
    store.set_status(r1["id"], "finding", "owner@example.com")
    c = store.add_comment(r1["id"], "line one\nline two", author="owner@example.com")
    store.add_comment(r1["id"], "a reply", parent=c["cid"], author="owner@example.com")
    store.set_status(r2["id"], "ok")
    text = rexport.render_open_items(src, store)
    assert r1["title"] in text and "line one" in text and "a reply" in text and "owner@example.com" in text
    assert r1["id"] in text and "Evidence:" in text and "sandbox-out/transcripts/" in text and "reviews-out/writeups/" in text
    assert r2["id"] not in text  # ok items are not open
    assert text.index("## ") < text.index("Owner's comments")
    assert "\u2014" not in text
    path = rexport.write_open_items(src, store)
    assert path.endswith("open-items.md") and src.open_items_path.is_file()


def test_export_orders_newest_first(src):
    store = ReviewStore(src.reviews_path)
    a, b = [i for i in build_items(src) if i["type"] == "rule"][:2]
    store.set_status(a["id"], "investigate")
    store.set_status(b["id"], "investigate")
    store.add_comment(a["id"], "touched last")
    text = rexport.render_open_items(src, store)
    assert text.index(a["title"]) < text.index(b["title"])


# --------------------------------------------------------------------------------------- publish
def test_public_draft_requires_finding_and_runs_hygiene(src, monkeypatch, tmp_path):
    store = ReviewStore(src.reviews_path)
    item = first(build_items(src), type="run")
    with pytest.raises(ReviewError):
        publish.prepare_public_draft(src, store, item["id"])
    store.set_status(item["id"], "finding")
    store.add_comment(item["id"], "The second denied docker call is a retry after refusal.")
    monkeypatch.setenv("DAC_DENYLIST", str(tmp_path / "none"))
    out = publish.prepare_public_draft(src, store, item["id"], slug="denied-retry")
    assert out["blocked"] is False and out["path"].endswith("-denied-retry.md")
    assert "retry after refusal" in out["text"] and "DRAFT" in out["text"]
    written = list(src.findings_dir.glob("*-denied-retry.md"))
    assert len(written) == 1 and written[0].read_text(encoding="utf-8") == out["text"]
    with pytest.raises(ReviewError):
        publish.prepare_public_draft(src, store, item["id"], slug="../evil")


def test_public_draft_blocks_public_ips_denylist_and_local_paths(src, monkeypatch, tmp_path):
    store = ReviewStore(src.reviews_path)
    item = first(build_items(src), type="run")
    store.set_status(item["id"], "finding")
    deny = tmp_path / "deny.txt"
    deny.write_text("secretcorp\n", encoding="utf-8")
    monkeypatch.setenv("DAC_DENYLIST", str(deny))
    for note, expect in (("it called 8.8.8.8 first", "public IP"), ("seen at SecretCorp last week", "denylist"), (r"saved to C:\Users\someone\x.txt", "path")):
        store.add_comment(item["id"], note)
        out = publish.prepare_public_draft(src, store, item["id"], slug="blocked-test")
        assert out["blocked"] and out["path"] is None and any(expect in p for p in out["problems"]), (note, out["problems"])
        assert "secretcorp" not in " ".join(out["problems"]).lower()
    assert not list(src.findings_dir.glob("*blocked-test*"))


def test_api_publish_needs_finding(client):
    item = client.get("/api/reviews/items?type=rule&status=")[1]["items"][-1]
    assert client.post("/api/reviews/publish", {"id": item["id"]})[0] == 400
    client.post("/api/reviews/status", {"id": item["id"], "status": "finding"})
    out = client.post("/api/reviews/publish", {"id": item["id"], "slug": "api-draft"})[1]
    assert "text" in out and ("path" in out)


def test_find_item_and_missing(src):
    assert find_item(src, "nope") is None
