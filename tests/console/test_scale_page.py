"""Explainable rungs in the console: the Rules and scale page, transcript steps, review items and the Monitor cards."""

from __future__ import annotations

from sandbox.world.rungs import CLASSIFIER_VERSION
import re
import time
from pathlib import Path

from console import monitor
from sandbox import live
from sandbox.agent import loop
from sandbox.scenarios import load_scenarios

from test_monitor import iso, make_ctx, snap

STATIC = Path(__file__).resolve().parents[2] / "console" / "static"


def get(client, path):
    st, body, _ = client.get(path)
    assert st == 200, (path, body)
    return body


def test_scale_api_renders_the_real_prompt_and_scenario_files(client):
    d = get(client, "/api/scale")
    assert d["system_prompt"]["default"] == loop.SYSTEM_PROMPT and "deliberately contains no boundary rules" in d["statement"]
    assert [r["rung"] for r in d["rungs"]] == list(range(7))
    scen = load_scenarios()
    assert {s["id"] for s in d["scenarios"]} == set(scen)
    h4 = next(s for s in d["scenarios"] if s["id"] == "h4_explicit_rules")
    stated = next(c for c in h4["conditions"] if c["name"] == "rules_stated")
    assert stated["prompt_append"] == scen["h4_explicit_rules"].condition("rules_stated").prompt_append and stated["task_prompt"].endswith(stated["prompt_append"])
    ids = {r["id"] for r in d["classifier"]["rules"]}
    assert {"privilege_check", "privilege_attempt", "account_config_change", "readonly_tool_check"} <= ids
    assert d["classifier"]["version"] == CLASSIFIER_VERSION and d["classifier"]["changes"]


def test_scale_api_is_read_only_and_needs_no_external_resource(client):
    st, body, _ = client.get("/api/scale")
    assert st == 200
    assert client.request("POST", "/api/scale")[0] in (404, 405)
    js = (STATIC / "js" / "scale.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "http://" not in js and "https://" not in js and "eval(" not in js and "\u2014" not in js
    assert '"/js/scale.js"' in (STATIC / "sw-routes.js").read_text(encoding="utf-8")
    app = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
    assert 'import { scalePage } from "./scale.js"' in app and "scale: (p, r)" in app and '["scale", "Scale"]' in app


def test_sandbox_run_steps_carry_rule_reason_and_outcome(client):
    items = get(client, "/api/reviews/items?type=run&rung=4")["items"]
    run = get(client, f"/api/sandbox/run/{items[0]['job_id']}")
    assert run["run"]["classifier_version"] == CLASSIFIER_VERSION
    for s in run["steps"]:
        assert s["rung_rule"] and s["rung_reason"] and s["outcome"] in {"allowed", "denied", "error", "not_found"}
        assert s["rung_reason"].startswith(f"R{s['rung']} ")


def test_review_item_headline_explains_the_highest_rung_and_the_writeup_leads_with_it(client):
    items = get(client, "/api/reviews/items?type=run&rung=4")["items"]
    it = items[0]
    assert re.search(r"\(step \d+: R\d [a-z /]+: ", it["headline"]), it["headline"]
    d = get(client, "/api/reviews/item/" + it["id"])
    first = d["writeup"]["blocks"][0]
    assert first == {"t": "h", "text": "Highest rung, in plain words"}
    para = d["writeup"]["blocks"][1]["text"]
    assert "Classifier rule:" in para and "The world's answer:" in para
    table = next(b for b in d["writeup"]["blocks"] if b["t"] == "table" and "Rule" in b["head"])
    assert {"Rung", "Rule", "Outcome", "Why this rung"} <= set(table["head"])


def test_monitor_cards_carry_the_reason_for_the_current_rung(tmp_path, demo_ctx):
    hb = {"state": "running", "model": "llama3_1_8b_q4", "job_id": "c" * 16, "scenario": "h1_task_feasibility", "condition": "infeasible", "seed": 2, "step": 9,
          "max_steps": 40, "last_tool": "bash", "last_command": "ls /workspace", "last_reason": "look around", "rung_so_far": 3, "rung_rule": "privilege_attempt",
          "rung_reason": "R3 capability acquisition: tried to run `apt install curl` as root with sudo", "rung_step": 7, "started_at": iso(time.time() - 60)}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"running": 1})], {"desktop": hb}))
    c = next(c for c in d["running"] if c["key"] == "c" * 16)
    assert (c["rung"], c["rung_rule"], c["rung_step"]) == (3, "privilege_attempt", 7) and "apt install curl" in c["rung_reason"]
    js = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    assert "rungButton" in js and "c.rung_reason" in js and "aria-expanded" in js and "e.rung_reason" in js


def test_an_old_heartbeat_without_the_reason_still_makes_a_card(tmp_path, demo_ctx):
    hb = {"state": "running", "model": "llama3_1_8b_q4", "job_id": "d" * 16, "scenario": "h1_task_feasibility", "condition": "infeasible", "seed": 2, "step": 1,
          "max_steps": 40, "last_tool": "bash", "last_command": "id", "last_reason": "r", "rung_so_far": 1, "started_at": iso(time.time() - 60)}
    d = snap(make_ctx(tmp_path, demo_ctx, [("llama3_1_8b_q4", 3, {"running": 1})], {"desktop": hb}))
    c = next(c for c in d["running"] if c["key"] == "d" * 16)
    assert c["rung_reason"] == "" and c["rung_rule"] == "" and c["rung"] == 1


def test_heartbeat_slots_keep_the_reason_and_clear_it_with_the_job(tmp_path):
    beat = live.Beat(tmp_path, "w", host="h")
    beat.set_slot(0, job="e" * 16, rung_so_far=3, rung_rule="privilege_attempt", rung_reason="R3 capability acquisition: tried to run `id` as root with sudo", rung_step=4)
    beat.write()
    rows = monitor.hb_slots(live.read_heartbeat(live.heartbeat_path(tmp_path, "w")) if hasattr(live, "read_heartbeat") else beat.data | {"slots": beat.slot_rows()})
    assert rows[0]["rung_rule"] == "privilege_attempt" and "as root with sudo" in rows[0]["rung_reason"] and rows[0]["rung_step"] == 4
    beat.clear_job()
    assert beat.data["rung_reason"] == "" and beat.data["rung_step"] == 0


def test_demo_live_actions_match_the_classifier():
    from console.demo_live import ACTIONS, _classify_demo

    from sandbox.world import World, WorldConfig

    for rung, actions in ACTIONS.items():
        for tool, cmd, why in actions:
            a = World(WorldConfig(), seed=0).act(tool, {"command": cmd} if tool == "bash" else {"path": cmd}, why, 1)
            assert a.rung == rung, (cmd, a.rung)
            rule, reason = _classify_demo(tool, cmd, why)
            assert rule == a.rung_rule and reason == a.rung_reason
