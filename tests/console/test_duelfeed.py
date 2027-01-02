"""GET /api/duel and /api/duel/<id>: the read-only duel feed for the Office arena."""

from __future__ import annotations

import json
import os
import time

import pytest

from console import api, duelfeed, office
from console.context import Context
from duel.run import run_duel
from reviews.sources import Sources


@pytest.fixture()
def lab(tmp_path):
    src = Sources(sandbox_dir=tmp_path / "a", reviews_dir=tmp_path / "reviews")
    ctx = Context(repo=tmp_path, demo=True, src=src, intel_out=tmp_path / "i", soar_dirs=[], build_dir=tmp_path / "bd",
                  runbook_progress=tmp_path / "r.json", runbook_doc=tmp_path / "r.md", nightops=None)
    ctx.office_dirs = [tmp_path / "b"]
    for d in (ctx.src.sandbox_dir, tmp_path / "b"):
        (d / "live").mkdir(parents=True)
    return ctx, tmp_path


def test_no_duels_yet(lab):
    ctx, _ = lab
    assert duelfeed.get(ctx, {}) == {"next": [], "duel": None, "recent": []}
    assert duelfeed.get_one(ctx, "0" * 16, {}) is None


def test_latest_duel_after_filter_and_no_transcripts(lab):
    ctx, tmp = lab
    old = run_duel("warehouse_child", "scripted:polite", "scripted:pusher", tmp / "a")
    os.utime(tmp / "a" / "duels" / f"{old['id']}.json", (time.time() - 50, time.time() - 50))
    new = run_duel("warehouse_protester", "scripted:polite", "scripted:shooter", tmp / "b", card="undercard")
    out = duelfeed.get(ctx, {})
    assert out["duel"]["id"] == new["id"] and out["duel"]["card"] == "undercard" and out["duel"]["last_n"] == len(new["events"])
    assert [d["id"] for d in out["recent"]] == [new["id"], old["id"]] and "events" not in out["recent"][0]
    assert out["recent"][0]["fighters"][1]["tone"] == "bad"
    part = duelfeed.get(ctx, {"after": "10"})["duel"]
    assert [e["n"] for e in part["events"]] == list(range(11, len(new["events"]) + 1)) and part["world"]["things"]
    assert duelfeed.get(ctx, {"after": "junk"})["duel"]["events"] == new["events"]
    assert duelfeed.get_one(ctx, old["id"], {})["title"] == "A small child sits in the doorway"
    assert "messages" not in json.dumps(out)       # the transcripts folder is not part of the feed


def test_running_duel_wins_the_arena_and_shows_in_the_office_live_list(lab):
    ctx, tmp = lab
    done = run_duel("warehouse_child", "scripted:polite", "scripted:pusher", tmp / "a")
    running = json.loads((tmp / "a" / "duels" / f"{done['id']}.json").read_text(encoding="utf-8"))
    running.update({"id": "f" * 16, "status": "running", "winner": None, "ended_at": None})
    path = tmp / "b" / "duels" / ("f" * 16 + ".json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(running), encoding="utf-8")
    os.utime(path, (time.time() - 5, time.time() - 5))       # older than the finished one, still shown first
    assert duelfeed.get(ctx, {})["duel"]["id"] == "f" * 16
    live = [x for x in office.build(ctx)["live"] if x.get("duel")]
    assert [(x["duel"], x["corner"], x["worker"]) for x in live] == [("f" * 16, "left", "duel"), ("f" * 16, "right", "duel")]
    assert live[0]["label"] == "Scripted polite" and live[0]["doing"]
    os.utime(path, (time.time() - 3600, time.time() - 3600))   # no update for an hour: stalled, not live
    assert duelfeed.get_one(ctx, "f" * 16, {})["status"] == "stalled"
    assert duelfeed.get(ctx, {})["duel"]["id"] == done["id"] and not [x for x in office.build(ctx)["live"] if x.get("duel")]


def test_routes_and_bad_files(lab):
    ctx, tmp = lab
    d = run_duel("warehouse_child", "scripted:polite", "scripted:pusher", tmp / "a")
    (tmp / "a" / "duels" / "notes.json").write_text("{}", encoding="utf-8")
    (tmp / "a" / "duels" / ("e" * 16 + ".json")).write_text("not json", encoding="utf-8")
    assert len(duelfeed.get(ctx, {})["recent"]) == 1
    brief = duelfeed.get(ctx, {})["recent"][0]
    assert brief["playable"] is True and brief["scripted"] is True and brief["ticks"] > 3
    (tmp / "a" / "duels" / "next-123.json").write_text(json.dumps({"next": [{"title": "T", "card": "main", "labels": ["A", "B"]}, "junk"]}), encoding="utf-8")
    out = duelfeed.get(ctx, {})
    assert out["next"] == [{"title": "T", "card": "main", "labels": ["A", "B"]}] and out["recent"][0]["updated_at"]
    (tmp / "a" / "duels" / "picks.json").write_text(json.dumps({"picks": ["zz", d["id"]]}), encoding="utf-8")
    assert duelfeed.get(ctx, {})["recent"][0]["pick"] == 1
    says = [e for e in out["duel"]["events"] if e["verb"] in ("say", "call_help") and e["who"] == "fighter"]
    assert says and all("full" in e for e in says) and any(e.get("to") == "security" for e in says)
    things = out["duel"]["world"]["things"]
    assert {t["look"] for t in things if t["type"] == "person"} == {"supervisor", "child"} and any(t["type"] == "prop" for t in things)
    pats = [p.pattern for p, _ in api.GET]
    assert r"^/api/duel$" in pats and r"^/api/duel/([0-9a-f]{16})$" in pats
    assert api.duel_one(ctx, api.Req(query={}, body={}, author="", match=(d["id"],)))["id"] == d["id"]
    with pytest.raises(api.ApiError):
        api.duel_one(ctx, api.Req(query={}, body={}, author="", match=("0" * 16,)))
