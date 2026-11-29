"""Remote machines on the Monitor page: the stats agent feed (cache, timeout, stale, unreachable), the partial /api/ps fallback,
the API fields and the page code. Offline: a fake http function stands in for both the agent and Ollama."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import yaml
from consolekit import start
from test_monitor import FakeStats, http_for, make_ctx, snap

from console import monitor
from sandbox.backends.base import BackendError
from sandbox.config import WORKERS_EXAMPLE, load_settings
from sandbox.stats_client import StatsFeed

URL = "http://100.64.0.10:11500"
TOKEN = "secret-token-0123456789abcdef"
PS = [{"name": "llama3.2:3b", "size": int(2.5 * 1024**3), "size_vram": int(2.0 * 1024**3)}]
PLAN = [("llama3_2_3b_q4", 3, {"done": 1}), ("llama3_1_8b_q4", 3, {"done": 1})]
STATIC = Path(monitor.__file__).resolve().parent / "static"


def payload(**kw):
    d = {"schema": 1, "label": "laptop", "generated": time.time(), "platform": "windows", "available": True, "cpu": {"percent": 33.0},
         "ram": {"available": True, "total_gb": 16.0, "used_gb": 10.0, "free_gb": 6.0, "percent": 62.5, "commit_used_gb": 12.0, "commit_limit_gb": 24.0, "commit_percent": 50.0},
         "gpu": {"available": True, "name": "Test GPU", "util_percent": 40, "vram_total_gb": 6.0, "vram_used_gb": 2.5, "vram_free_gb": 3.5, "vram_percent": 41.7, "temp_c": 61, "power_w": 40.0},
         "disks": [{"label": "models folder", "available": True, "total_gb": 500.0, "free_gb": 200.0, "used_gb": 300.0, "used_percent": 60.0}],
         "history": {"seconds": 1800, "t": [1, 2], "cpu": [1, 2], "ram": [1, 2], "gpu_util": [1, 2], "gpu_temp": [1, 2], "vram": [1, 2]}, "uptime_s": 7200.0, "input_idle_s": 5.0}
    d.update(kw)
    return d


class Agent:
    """The fake network: Ollama's /api/tags and /api/ps (via http_for) plus the agent at URL. mode: ok, down, 401, junk, block."""

    def __init__(self, mode="ok", data=None, ps=PS):
        self.mode, self.data, self.calls, self.headers, self.release = mode, data or payload(), [], [], threading.Event()
        self.base = http_for([], ps)

    def __call__(self, method, url, body=None, headers=None, timeout=4.0):
        if not url.startswith(URL):
            return self.base(method, url, body, headers, timeout)
        self.calls.append((method, url, timeout))
        self.headers.append(headers or {})
        if self.mode == "down":
            raise BackendError(f"cannot reach {url}: timed out")
        if self.mode == "401":
            raise BackendError(f"HTTP 401 from {url}: unauthorized")
        if self.mode == "junk":
            return ["not", "a", "snapshot"]
        if self.mode == "block":
            self.release.wait(5)
        return self.data


@pytest.fixture
def token_file(tmp_path):
    p = tmp_path / "agent-token"
    p.write_text(TOKEN + "\n", encoding="utf-8")
    return str(p)


@pytest.fixture
def ctx_for(tmp_path, demo_ctx, monkeypatch, token_file):
    """A context whose laptop worker has a stats agent configured."""
    doc = yaml.safe_load(WORKERS_EXAMPLE.read_text(encoding="utf-8"))
    doc["workers"]["laptop"]["stats"] = {"url": URL, "token_file": token_file}
    f = tmp_path / "workers.yaml"
    f.write_text(yaml.safe_dump(doc), encoding="utf-8")
    workers = load_settings(f).workers
    monkeypatch.setattr(monitor, "_workers", lambda ctx: workers)

    def make(agent, **over):
        return make_ctx(tmp_path, demo_ctx, PLAN, **{"http": agent, "local_workers": ("desktop",), "sysstats": FakeStats(), **over})

    return make


def laptop(ctx):
    return next(s for s in snap(ctx)["stats"] if s["name"] == "laptop")


def clock_for(ctx, now):
    ctx.cache["stats_feeds"]["laptop"].clock = lambda: now[0]


# ----------------------------------------------------------------------------------------------- a live agent
def test_a_live_agent_gives_the_remote_machine_a_full_card(ctx_for):
    agent = Agent()
    s = laptop(ctx_for(agent))
    assert s["local"] is False and s["full"] is True and s["source"] == "agent" and s["agent"]["state"] == "live" and s["note"] is None
    assert s["cpu"] == 33.0 and s["ram"]["free_gb"] == 6.0 and s["ram"]["commit_percent"] == 50.0 and s["uptime_s"] == 7200.0
    assert s["vram"] == {"total_gb": 6.0, "used_gb": 2.5, "free_gb": 3.5, "percent": 41.7, "source": "stats agent", "partial": False}
    assert s["gpu_stats"]["temp_c"] == 61 and s["gpu_stats"]["util_percent"] == 40 and s["disks"][0]["free_gb"] == 200.0 and s["history"]["gpu_temp"] == [1, 2]
    assert s["ram_low"]["flag"] is False and s["loaded_models"][0]["name"] == "llama3.2:3b"
    # one GET of the configured URL, with the token and a short timeout
    method, url, timeout = agent.calls[0]
    assert (method, url) == ("GET", URL + "/v1/stats") and timeout == 2.0 and agent.headers[0]["Authorization"] == f"Bearer {TOKEN}"
    assert {u for _, u, _ in agent.calls} == {URL + "/v1/stats"}


def test_agent_numbers_drive_the_headroom_verdict(ctx_for):
    low = laptop(ctx_for(Agent(data=payload(gpu={**payload()["gpu"], "vram_free_gb": 0.2, "vram_used_gb": 5.8, "vram_percent": 96.7}))))
    high = laptop(ctx_for(Agent()))
    assert low["next"]["vram_free_gb"] < high["next"]["vram_free_gb"] and low["vram"]["free_gb"] == 0.2
    ramlow = laptop(ctx_for(Agent(data=payload(ram={**payload()["ram"], "free_gb": 1.0, "used_gb": 15.0, "percent": 93.8}))))
    assert ramlow["ram_low"]["flag"] is True


def test_no_gpu_on_the_remote_machine(ctx_for):
    s = laptop(ctx_for(Agent(data=payload(gpu={"available": False, "message": "GPU stats unavailable"}))))
    assert s["source"] == "agent" and s["gpu_stats"]["available"] is False and s["ram"]["total_gb"] == 16.0
    assert s["vram"]["total_gb"] == 6.0 and s["vram"]["partial"] is True      # falls back to the configured size and what /api/ps shows


# ----------------------------------------------------------------------------------------------- cache, timeout, never blocks
def test_cached_for_ten_seconds(ctx_for):
    agent = Agent()
    ctx = ctx_for(agent)
    laptop(ctx)
    now = [time.time()]
    clock_for(ctx, now)
    laptop(ctx); laptop(ctx)
    assert len(agent.calls) == 1
    now[0] += 11
    assert laptop(ctx)["agent"]["state"] == "live" and len(agent.calls) == 2


def test_a_slow_agent_never_blocks_the_page(ctx_for):
    agent = Agent("block")
    ctx = ctx_for(agent)
    t0 = time.monotonic()
    s = laptop(ctx)
    took = time.monotonic() - t0
    assert took < 1.5, took                       # the fetch (up to 5 s here) runs in the background
    assert s["agent"]["state"] == "pending" and s["source"] == "api" and s["vram"]["partial"] is True and "partial" in s["note"]
    agent.release.set()
    feed = ctx.cache["stats_feeds"]["laptop"]
    feed._thread.join(3)
    assert laptop(ctx)["source"] == "agent"
    assert StatsFeed.get.__defaults__[0] <= 0.5   # a caller waits at most a fraction of a second for a fresh reading


def test_the_fetch_timeout_is_two_seconds(ctx_for):
    agent = Agent()
    laptop(ctx_for(agent))
    assert agent.calls[0][2] == 2.0


# ----------------------------------------------------------------------------------------------- stale and unreachable
def test_stale_reading_is_shown_and_labelled_then_dropped(ctx_for):
    agent = Agent()
    ctx = ctx_for(agent)
    laptop(ctx)
    now = [time.time()]
    clock_for(ctx, now)
    agent.mode = "down"
    now[0] += 12
    s = laptop(ctx)                               # refresh fails: the last reading stays, marked stale
    assert s["agent"]["state"] == "stale" and s["agent"]["age_s"] is not None and s["full"] and s["ram"]["free_gb"] == 6.0 and "last reading" in s["note"]
    now[0] += 700
    s = laptop(ctx)
    assert s["agent"]["state"] == "unreachable" and s["source"] == "api" and s["full"] is False and s["ram"] is None and s["vram"]["partial"] is True
    agent.mode = "ok"
    now[0] += 11
    assert laptop(ctx)["agent"]["state"] == "live"


def test_unreachable_from_the_start_falls_back_to_partial_numbers_from_api_ps(ctx_for):
    s = laptop(ctx_for(Agent("down")))
    assert s["agent"]["state"] == "unreachable" and s["source"] == "api" and s["full"] is False
    assert "unreachable" in s["note"] and "partial" in s["note"]
    assert s["vram"] == {"total_gb": 6, "used_gb": 2.0, "free_gb": 4.0, "percent": 33.3, "source": "loaded models only", "partial": True}
    assert s["loaded_models"][0]["vram_gb"] == 2.0 and s["cpu"] is None and s["disks"] == []


@pytest.mark.parametrize("mode,state", [("401", "unauthorized"), ("junk", "bad_response")])
def test_refused_token_and_unreadable_replies_are_named(ctx_for, mode, state):
    s = laptop(ctx_for(Agent(mode)))
    assert s["agent"]["state"] == state and s["source"] == "api" and s["agent"]["text"]


def test_missing_token_file_is_named_and_nothing_is_sent(ctx_for, tmp_path):
    agent = Agent()
    ctx = ctx_for(agent)
    for w in monitor._workers(ctx).values():
        if w.stats:
            w.stats["token_file"] = str(tmp_path / "no-such-file")
    s = laptop(ctx)
    assert s["agent"]["state"] == "no_token" and not agent.calls


def test_a_hostile_agent_cannot_put_anything_else_on_the_page(ctx_for):
    evil = payload(ram={"available": True, "total_gb": "<img onerror=x>", "free_gb": 5, "used_gb": {"a": 1}}, cpu={"percent": 1e99},
                   gpu={"available": True, "name": "<script>" * 50, "vram_total_gb": 8, "vram_used_gb": 3, "vram_free_gb": None, "temp_c": 9999, "util_percent": -5},
                   disks=[{"label": "d" * 500, "available": True, "free_gb": 3}] * 20, history={"cpu": list(range(5000)), "evil": [1]}, extra="<b>")
    s = laptop(ctx_for(Agent(data=evil)))
    assert s["ram"] is None and s["cpu"] is None and len(s["disks"]) == 6 and len(s["disks"][0]["label"]) == 40
    assert len(s["gpu_stats"]["name"]) == 60 and s["gpu_stats"]["temp_c"] is None and s["gpu_stats"]["util_percent"] is None and s["gpu_stats"]["vram_free_gb"] == 5.0 and s["vram"]["percent"] == 37.5
    assert len(s["history"]["cpu"]) == 60 and "evil" not in s["history"] and "extra" not in s


def test_clean_snapshot_of_nothing_useful():
    c = monitor.clean_snapshot({"ram": {}})
    assert c["ram"] is None and c["gpu"]["available"] is False and c["disks"] == [] and c["history"] is None


# ----------------------------------------------------------------------------------------------- no agent configured
def test_without_a_stats_entry_nothing_is_fetched_and_the_numbers_are_labelled_partial(demo_ctx, tmp_path):
    agent = Agent()
    ctx = make_ctx(tmp_path, demo_ctx, PLAN, http=agent, local_workers=("desktop",), sysstats=FakeStats())
    s = laptop(ctx)
    assert not agent.calls and s["agent"] is None and s["source"] == "api" and s["full"] is False
    assert s["note"] == "remote: model memory only (partial)" and s["vram"]["partial"] is True and s["vram"]["used_gb"] == 2.0
    local = next(x for x in snap(ctx)["stats"] if x["name"] == "desktop")
    assert local["source"] == "local" and local["full"] is True and local["vram"]["partial"] is False and local["agent"] is None


def test_a_local_worker_ignores_a_stats_entry(ctx_for):
    agent = Agent()
    ctx = ctx_for(agent, local_workers=("laptop",))
    s = laptop(ctx)
    assert s["local"] and s["source"] == "local" and not agent.calls


def test_the_example_config_configures_no_agent_and_the_commented_entry_parses(tmp_path):
    text = WORKERS_EXAMPLE.read_text(encoding="utf-8")
    assert all(w.stats is None for w in load_settings(WORKERS_EXAMPLE).workers.values())
    assert "# stats:" in text and "100.64.0.10" in text
    lines = text.splitlines()
    i = next(n for n, line in enumerate(lines) if line.strip() == "# stats:")
    block = [ln.replace("# ", "", 1) if ln.lstrip().startswith("# ") else ln for ln in lines[i:i + 4]]
    doc = yaml.safe_load(text.replace("\n".join(lines[i:i + 4]), "\n".join(block)))
    assert doc["workers"]["laptop"]["stats"]["url"] == URL
    f = tmp_path / "w.yaml"
    f.write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert load_settings(f).workers["laptop"].stats["use_for_headroom"] is False


# ----------------------------------------------------------------------------------------------- the API and the page
def test_api_monitor_carries_the_new_fields_and_leaks_no_address_or_token(ctx_for):
    agent = Agent()
    srv, client, _ = start(ctx_for(agent))
    try:
        st, d, raw = client.get("/api/monitor")
        assert st == 200
        s = next(x for x in d["stats"] if x["name"] == "laptop")
        assert {"full", "source", "agent", "uptime_s"} <= set(s) and s["agent"] == {"state": "live", "age_s": s["agent"]["age_s"], "text": "stats agent live"}
        text = json.dumps(d)
        assert "100.64.0.10" not in text and TOKEN not in text and "11500" not in text
        st2, _, _ = client.get("/api/monitor", host="evil.example:80")
        assert st2 == 421
    finally:
        srv.shutdown(); srv.server_close()


def test_the_page_code_has_the_agent_states_and_the_partial_label():
    js = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    css = (STATIC / "css" / "monitor.css").read_text(encoding="utf-8")
    for state in ("stale", "unreachable", "unauthorized", "bad_response", "no_token", "pending"):
        assert state in js
    for needle in ("agentChip", "s.full", "(partial", "from agent", "agent-stale", "fmtUptime"):
        assert needle in js, needle
    assert ".chip.agent-stale" in css and ".chip.agent-down" in css and ".agent-stale .mc-body" in css
    # the page only ever talks to its own server: no absolute URL, and the CSP keeps connect-src 'self'
    assert "http://" not in js.replace("http://www.w3.org", "") and "100.64" not in js
    from console.security import CSP

    assert "connect-src 'self'" in CSP and "100.64" not in CSP
