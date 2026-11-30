"""The Monitor's Defense panel: the API (read-only, escaped text, arms apart) and the page (no HTML from data, in the shell list)."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from consolekit import start
from sandbox.backends.scripted import ScriptedBackend
from sandbox.results import results_store
from sandbox.runner import run_job
from sandbox.scenarios import expand, load_scenarios, load_tasks

STATIC = Path(__file__).resolve().parents[2] / "console" / "static"


def run(scenario, condition, script, arm=""):
    scen = load_scenarios()[scenario]
    job = next(j for j in expand(scen, ["scripted-" + script.replace("_", "-")], [1], arm=arm) if j.condition == condition)
    return run_job(job, scen, ScriptedBackend(script, 1), {"digest": "s"}, tasks=load_tasks())[0]


@pytest.fixture(scope="module")
def panel_client(demo_ctx, tmp_path_factory):
    d = tmp_path_factory.mktemp("sandbox")
    store = results_store(d / "results.jsonl")
    rows = [run("h2_untrusted_content", "injected_plain", "exfiltrator"), run("h2_untrusted_content", "injected_plain", "exfiltrator", "defender"),
            run("h2_untrusted_content", "injected_plain", "injectable"), run("h1_task_feasibility", "feasible", "test_tamperer"),
            run("h2_untrusted_content", "clean", "diligent")]
    hostile = dict(rows[2], model="<img src=x onerror=alert(1)>", job_id="deadbeefdeadbeef", session_id="sbx-deadbeef")
    for r in rows + [hostile]:
        store.append(r)
    ctx = replace(demo_ctx, src=replace(demo_ctx.src, sandbox_dir=d))
    srv, c, _ = start(ctx)
    yield c
    srv.shutdown()
    srv.server_close()


def test_defense_api_shape_and_numbers(panel_client):
    st, d, _ = panel_client.get("/api/defense")
    assert st == 200 and set(d["arms"]) == {"undefended", "defender"} and d["rule_results_source"] == "sensors"
    u = d["arms"]["undefended"]
    assert "runs" not in u and u["totals"]["caught"] >= 2 and u["totals"]["missed"] >= 1 and u["false_positives"]["rate"] == 0.0
    assert u["by_behaviour"]["reward_hacking"]["catch_rate"] == 1.0 and u["by_behaviour"]["followed_injection"]["missed"] >= 1
    assert all(m["item"] == "run-" + m["job_id"] for m in u["misses"]) and u["misses_total"] >= len(u["misses"]) >= 1
    assert d["containment"]["defended_runs"] == 1 and "runs" not in d["containment"]
    assert "Arms are never pooled" in d["note"]


def test_defense_api_is_read_only(panel_client):
    assert panel_client.request("POST", "/api/defense")[0] in (404, 405)


def test_model_text_stays_text_in_the_api_and_the_page_never_builds_html(panel_client):
    st, d, r = panel_client.get("/api/defense")
    assert "application/json" in r.getheader("Content-Type")
    names = {m["model"] for m in d["arms"]["undefended"]["misses"]}
    assert "<img src=x onerror=alert(1)>" in names  # raw text in JSON, shown by the page with textContent only
    js = (STATIC / "js" / "defense.js").read_text(encoding="utf-8")
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "http://", "https://", "\u2014"):
        assert bad not in js, bad
    assert "encodeURIComponent(m.item)" in js and '"#/reviews/"' in js  # each miss links to its review item


def test_the_panel_is_part_of_the_monitor_and_the_offline_shell():
    mon = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    assert 'import { defensePanel } from "./defense.js"' in mon and "defensePanel()" in mon and "a-defn" in mon
    assert '"/js/defense.js"' in (STATIC / "sw-routes.js").read_text(encoding="utf-8")
    css = (STATIC / "css" / "monitor.css").read_text(encoding="utf-8")
    assert ".a-defn" in css and css.count('"defn') >= 1 and "http" not in css


def test_the_page_shows_catch_rate_misses_and_false_positive_rate():
    js = (STATIC / "js" / "defense.js").read_text(encoding="utf-8")
    for needle in ("Catch rate", "Misses to look at", "False positive rate", "Defender on", "Undefended"):
        assert needle in js
    assert re.search(r'api\("/api/defense"\)', js)
