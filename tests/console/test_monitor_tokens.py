"""Token counts on the Monitor: per run, model and machine from finished rows, and live for running jobs."""

from __future__ import annotations

from console.monitor import build_tokens, hb_slots

NOW = 1_800_000_000.0


def _row(jid, model, worker, p, g, ago, gen_s=10.0):
    return {"job_id": jid, "model": model, "worker": worker, "scenario": "h1_x", "condition": "c", "steps": 5,
            "tokens_prompt": p, "tokens_gen": g, "model_calls": 5, "gen_s": gen_s, "finished_wall": NOW - ago}


def test_totals_by_model_machine_and_window():
    rows = {r["job_id"]: r for r in [_row("a", "m1", "laptop", 1000, 100, 60), _row("b", "m1", "desktop", 3000, 300, 7200),
                                       _row("c", "m2", "desktop", 500, 50, 200000)]}
    rows["d"] = {**_row("d", "m3", "desktop", 10, 1, 30), "finished_wall": "2026-01-01T00:00:00Z"}  # an ISO string is accepted too
    t = build_tokens(rows, NOW, [{"tokens_prompt": 40, "tokens_gen": 4}])
    assert t["all"]["runs"] == 4 and t["all"]["total"] == 1100 + 3300 + 550 + 11
    assert t["hour"]["runs"] == 1 and t["hour"]["total"] == 1100
    assert t["day"]["runs"] == 2
    m1 = next(x for x in t["by_model"] if x["name"] == "m1")
    assert (m1["runs"], m1["prompt"], m1["gen"], m1["per_run"], m1["gen_tok_per_s"]) == (2, 4000, 400, 2200, 20.0)
    assert t["by_model"][0]["name"] == "m1" and {x["name"] for x in t["by_worker"]} == {"laptop", "desktop"}
    assert t["running"] == {"prompt": 40, "gen": 4, "total": 44, "jobs": 1}
    assert t["recent"][0]["job_id"] == "a"


def test_naive_iso_finish_times_are_read_as_local_time():
    from datetime import datetime
    iso = datetime.fromtimestamp(NOW - 120).strftime("%Y-%m-%dT%H:%M:%S")   # how result rows write it: local, no offset
    t = build_tokens({"a": {**_row("a", "m", "w", 10, 1, 0), "finished_wall": iso}}, NOW, [])
    assert t["hour"]["runs"] == 1


def test_rows_without_tokens_are_ignored_and_empty_is_safe():
    t = build_tokens({"x": {"job_id": "x", "model": "m"}}, NOW, [])
    assert t["all"]["runs"] == 0 and t["all"]["per_run"] is None and t["by_model"] == []


def test_heartbeat_slots_carry_live_tokens():
    hb = {"slots": [{"slot": 0, "job": "j1", "model": "m", "tokens_prompt": 1200, "tokens_gen": 80, "model_calls": 3}]}
    s = hb_slots(hb)[0]
    assert (s["tokens_prompt"], s["tokens_gen"], s["model_calls"]) == (1200, 80, 3)
    assert hb_slots({"slots": [{"slot": 0, "job": "j2", "model": "m"}]})[0]["tokens_gen"] == 0


def test_the_page_draws_the_tokens_panel_and_card_line():
    js = open("console/static/js/monitor.js", encoding="utf-8").read()
    assert "function renderTokens" in js and "renderTokens," in js and "r.tok" in js
    assert "innerHTML" not in js


def test_the_header_shows_the_token_total():
    js = open("console/static/js/monitor.js", encoding="utf-8").read()
    assert '"Tokens, all runs"' in js and "hd.tok" in js and "tk.all.total + tk.running.total" in js


def test_desktop_mode_buttons_live_on_its_machine_block_not_the_header():
    js = open("console/static/js/monitor.js", encoding="utf-8").read()
    assert "hd.modes" not in js and "function controllerModes" in js and "ctrlWorkers(d).includes(s.name) ? controllerModes(d)" in js
    assert '"/api/overnight/mode"' in js and '"/api/workers/mode"' in js
