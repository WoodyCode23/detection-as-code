"""Remote agent numbers in the headroom decisions (spare gate and polite guard), the `stats:` config, and the client feed.
Off unless a worker sets use_for_headroom; whenever the agent is unavailable the old behaviour is unchanged. Offline."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
import yaml

from hoststats.probe import HostSample
from sandbox import cli
from sandbox.backends.base import BackendError
from sandbox.clock import FakeClock
from sandbox.config import WORKERS_EXAMPLE, load_settings
from sandbox.polite import PoliteConfig, PoliteGuest
from sandbox.spare import SpareConfig, SpareGate
from sandbox.stats_client import FallbackProbe, RemoteProbe, StatsFeed, fetch, probe_for, read_token

GB = 1024**3
URL = "http://100.64.0.10:11500"
TOKEN = "tok-0123456789abcdef"


def payload(vram_used=0.5, util=3.0, ram_free=20.0, commit=50.0):
    return {"schema": 1, "ram": {"available": True, "total_gb": 32.0, "used_gb": 32 - ram_free, "free_gb": ram_free, "percent": 40.0, "commit_used_gb": commit / 2, "commit_limit_gb": 50.0,
                                 "commit_percent": commit},
            "gpu": {"available": True, "util_percent": util, "vram_total_gb": 8.0, "vram_used_gb": vram_used, "vram_free_gb": 8.0 - vram_used},
            "input_idle_s": 999.0}


class Net:
    def __init__(self, data=None, error=None):
        self.data, self.error, self.calls = payload() if data is None else data, error, []

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        self.calls.append((method, url, headers, timeout))
        if self.error:
            raise self.error
        return self.data


@pytest.fixture
def tokfile(tmp_path):
    p = tmp_path / "tok"
    p.write_text(TOKEN + "\n", encoding="utf-8")
    return str(p)


# ----------------------------------------------------------------------------------------------- config
def cfg_with(tmp_path, stats):
    doc = yaml.safe_load(WORKERS_EXAMPLE.read_text(encoding="utf-8"))
    doc["workers"]["laptop"]["stats"] = stats
    f = tmp_path / "w.yaml"
    f.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return load_settings(f).workers["laptop"]


def test_stats_entry_is_validated(tmp_path, tokfile):
    ok = cfg_with(tmp_path, {"url": URL, "token_file": tokfile})
    assert ok.stats == {"url": URL, "token_file": tokfile}
    assert cfg_with(tmp_path, {"url": URL + "/v1/stats", "token_file": tokfile, "use_for_headroom": True}).stats["use_for_headroom"] is True
    for bad in ({"url": URL}, {"token_file": tokfile}, {"url": "ftp://h", "token_file": tokfile}, {"url": "http://u:p@h:1", "token_file": tokfile},
                {"url": URL + "/other", "token_file": tokfile}, {"url": URL + "?x=1", "token_file": tokfile}, {"url": URL, "token_file": ""},
                {"url": URL, "token_file": tokfile, "extra": 1}, {"url": URL, "token_file": tokfile, "use_for_headroom": "yes"}, "http://h", ["x"]):
        with pytest.raises(ValueError, match="stats"):
            cfg_with(tmp_path, bad)


# ----------------------------------------------------------------------------------------------- the client
def test_fetch_sends_one_get_with_the_bearer_token(tokfile):
    net = Net()
    data, kind = fetch(net, URL, tokfile)
    assert kind == "ok" and data["ram"]["free_gb"] == 20.0
    assert net.calls == [("GET", URL + "/v1/stats", {"Authorization": f"Bearer {TOKEN}"}, 2.0)]


@pytest.mark.parametrize("error,kind", [(BackendError("HTTP 401 from x: no"), "unauthorized"), (BackendError("HTTP 403 from x"), "unauthorized"),
                                        (BackendError("cannot reach x: timed out"), "unreachable"), (BackendError("HTTP 500 from x"), "unreachable"),
                                        (BackendError("x returned invalid JSON: nope"), "bad_response"), (RuntimeError("boom"), "unreachable")])
def test_fetch_failures_become_words(tokfile, error, kind):
    data, k = fetch(Net(error=error), URL, tokfile)
    assert data is None and k == kind


def test_fetch_rejects_a_missing_token_or_a_junk_reply(tmp_path, tokfile):
    net = Net()
    assert fetch(net, URL, str(tmp_path / "none")) == (None, "no_token") and not net.calls
    (tmp_path / "empty").write_text("  \n", encoding="utf-8")
    assert read_token(str(tmp_path / "empty")) is None
    for junk in ([], "x", {}, {"ram": 5}):
        assert fetch(Net(data=junk), URL, tokfile) == (None, "bad_response")
    assert fetch(Net(data={"a": 1}), URL, tokfile) == (None, "bad_response")


def test_feed_states_over_time(tokfile):
    now = [1000.0]
    net = Net()
    feed = StatsFeed(URL, tokfile, net, clock=lambda: now[0])
    assert feed.view()["state"] == "pending"
    v = feed.get(wait=2)
    assert v["state"] == "live" and v["age_s"] == 0.0 and len(net.calls) == 1
    now[0] += 5
    feed.get(wait=2)
    assert len(net.calls) == 1                                  # cached for 10 s
    net.error = BackendError("cannot reach x")
    now[0] += 6
    v = feed.get(wait=2)
    assert len(net.calls) == 2 and v["state"] == "stale" and v["data"] is not None and v["error"] == "unreachable"
    now[0] += 700
    feed.get(wait=2)
    assert feed.view()["state"] == "unreachable" and feed.view()["data"] is None
    net.error = None
    now[0] += 11
    assert feed.get(wait=2)["state"] == "live"


def test_feed_does_not_start_a_second_fetch_while_one_is_running(tokfile):
    import threading

    gate, net = threading.Event(), Net()
    inner = net.__call__
    net.__class__ = type("Slow", (Net,), {"__call__": lambda self, *a, **k: (gate.wait(3), inner(*a, **k))[1]})
    feed = StatsFeed(URL, tokfile, net)
    t0 = time.monotonic()
    feed.get(wait=0.05); feed.get(wait=0.05); feed.get(wait=0.05)
    assert time.monotonic() - t0 < 1.0 and feed.view()["state"] == "pending"
    gate.set()
    feed._thread.join(3)
    assert feed.fetches == 1 and feed.view()["state"] == "live"


# ----------------------------------------------------------------------------------------------- spare gate
class Local:
    def __init__(self, **kw):
        self.s = HostSample(**{"ram_free_gb": 20.0, "ram_total_gb": 32.0, "commit_pct": 50.0, "vram_total_gb": 8.0, "vram_used_gb": 0.5, "gpu_util": 3.0, "idle_s": 9999.0, **kw})

    def sample(self):
        return self.s


def test_probe_is_off_unless_configured(tokfile):
    assert probe_for(None) is None and probe_for({"url": URL, "token_file": tokfile}) is None
    assert probe_for({"url": URL, "token_file": tokfile, "use_for_headroom": False}) is None
    assert isinstance(probe_for({"url": URL, "token_file": tokfile, "use_for_headroom": True}, Net()), RemoteProbe)


def test_remote_numbers_replace_local_ones_in_the_spare_gate(tokfile):
    net = Net(payload(vram_used=5.0))
    probe = FallbackProbe(RemoteProbe(StatsFeed(URL, tokfile, net), wait=2), Local())
    gate = SpareGate(SpareConfig(), probe)
    assert "another program is using" in gate.blocker()          # the REMOTE GPU is busy, the local one is not
    assert SpareGate(SpareConfig(), Local()).blocker() == ""
    net2 = Net(payload(ram_free=1.0))
    assert "free RAM is 1.0 GB" in SpareGate(SpareConfig(), FallbackProbe(RemoteProbe(StatsFeed(URL, tokfile, net2), wait=2), Local())).blocker()
    busy = SpareGate(SpareConfig(), FallbackProbe(RemoteProbe(StatsFeed(URL, tokfile, Net(payload(util=90.0))), wait=2), Local()))
    assert "busy with another program" in busy.blocker()


@pytest.mark.parametrize("error", [BackendError("cannot reach x"), BackendError("HTTP 401 from x"), RuntimeError("x")])
def test_an_unavailable_agent_falls_back_to_the_local_numbers(tokfile, error):
    local = Local(vram_used_gb=0.5)
    gate = SpareGate(SpareConfig(), FallbackProbe(RemoteProbe(StatsFeed(URL, tokfile, Net(error=error)), wait=2), local))
    assert gate.blocker() == "" and gate.sample() is local.s
    local.s.ram_free_gb = 1.0
    assert "free RAM" in SpareGate(SpareConfig(), FallbackProbe(RemoteProbe(StatsFeed(URL, tokfile, Net(error=error)), wait=2), local)).blocker()


def test_a_stale_reading_is_not_used_for_decisions(tokfile):
    now = [0.0]
    net = Net(payload(vram_used=5.0))
    feed = StatsFeed(URL, tokfile, net, clock=lambda: now[0])
    rp = RemoteProbe(feed, wait=2)
    assert rp.sample() is not None
    net.error, now[0] = BackendError("cannot reach x"), 20.0
    assert rp.sample() is None                                   # stale: decisions never rest on old numbers


def test_make_spare_gate_uses_the_agent_only_when_asked(tmp_path, tokfile):
    from sandbox.backends.registry import EXAMPLE_PATH, load_registry
    from hoststats.probe import HostProbe

    settings = SimpleNamespace(results=tmp_path / "out" / "results.jsonl")
    reg = load_registry(EXAMPLE_PATH)
    plain = cli.make_spare_gate(settings, reg, SimpleNamespace(stats=None))
    assert isinstance(plain.probe, HostProbe)
    off = cli.make_spare_gate(settings, reg, SimpleNamespace(stats={"url": URL, "token_file": tokfile}))
    assert isinstance(off.probe, HostProbe)
    on = cli.make_spare_gate(settings, reg, SimpleNamespace(stats={"url": URL, "token_file": tokfile, "use_for_headroom": True}))
    assert isinstance(on.probe, FallbackProbe) and isinstance(on.probe.local, HostProbe)
    assert isinstance(cli.make_spare_gate(settings, reg).probe, HostProbe)


# ----------------------------------------------------------------------------------------------- polite guard
GIB = 1024**3


class Ollama:
    def __init__(self, ps=()):
        self.ps = list(ps)

    def __call__(self, method, url, body=None, headers=None, timeout=None):
        return {"models": self.ps}


def guard(stats, ps=(), **cfg):
    base = dict(poll_seconds=30, settle_seconds=5, jitter=0.0, **cfg)
    return PoliteGuest("http://h", PoliteConfig(**base), Ollama(ps), FakeClock(datetime_start()), stats=stats)


def datetime_start():
    from datetime import datetime

    return datetime(2026, 1, 5, 12, 0)


def ours(g, name="llama3.2:3b"):
    g.loaded_by_us.add(name)


def test_without_an_agent_the_polite_guard_is_unchanged():
    g = guard(None, ps=[{"name": "llama3.2:3b", "size": 3 * GIB, "size_vram": 2 * GIB}])
    ours(g)
    assert g.blocker("llama3.2:3b") == "" and PoliteConfig().other_vram_gb == 2.0


def test_other_programs_on_the_gpu_make_the_guard_yield():
    ps = [{"name": "llama3.2:3b", "size": 3 * GIB, "size_vram": 2 * GIB}]
    # 8 GB used on the GPU, Ollama's loaded models hold 2: another program holds 6
    g = guard(lambda: HostSample(vram_used_gb=8.0, gpu_util=10.0), ps)
    ours(g)
    assert "another program is using 6.0 GB" in g.blocker("llama3.2:3b")
    ok = guard(lambda: HostSample(vram_used_gb=3.5, gpu_util=10.0), ps)       # 1.5 GB of someone else: under the 2 GB line
    ours(ok)
    assert ok.blocker("llama3.2:3b") == ""
    strict = guard(lambda: HostSample(vram_used_gb=3.5), ps, other_vram_gb=1.0)
    ours(strict)
    assert "another program" in strict.blocker("llama3.2:3b")


def test_gpu_load_from_another_program_blocks_only_when_we_are_not_running():
    ps = [{"name": "llama3.2:3b", "size": 3 * GIB, "size_vram": 2 * GIB}]
    g = guard(lambda: HostSample(vram_used_gb=2.0, gpu_util=95.0), ps)
    ours(g)
    assert "95% busy with another program" in g.blocker("llama3.2:3b")
    g.begin_use("llama3.2:3b")                                                # our own job is what makes the GPU busy
    assert g.blocker("llama3.2:3b") == ""


@pytest.mark.parametrize("stats", [lambda: None, lambda: HostSample(), lambda: (_ for _ in ()).throw(RuntimeError("down"))])
def test_an_agent_that_does_not_answer_changes_nothing(stats):
    g = guard(stats, [{"name": "llama3.2:3b", "size": 3 * GIB, "size_vram": 2 * GIB}])
    ours(g)
    assert g.blocker("llama3.2:3b") == ""


def test_the_agent_check_never_runs_before_the_existing_ones():
    g = guard(lambda: HostSample(vram_used_gb=8.0), [{"name": "other:7b", "size": 5 * GIB, "size_vram": 5 * GIB}])
    assert "another client's model is loaded" in g.blocker("llama3.2:3b")


def test_the_worker_builds_the_probe_only_with_use_for_headroom(tmp_path, tokfile):
    from sandbox.worker import Worker

    def worker(stats):
        cfg = SimpleNamespace(stats=stats)
        w = Worker.__new__(Worker)
        w.cfg, w.http = cfg, Net()
        return w

    assert worker(None)._agent_probe() is None
    assert worker({"url": URL, "token_file": tokfile})._agent_probe() is None
    assert isinstance(worker({"url": URL, "token_file": tokfile, "use_for_headroom": True})._agent_probe(), RemoteProbe)
