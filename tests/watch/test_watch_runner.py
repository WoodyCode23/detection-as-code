"""End to end through `once`: baseline, a world that changes, idempotency, retries, policy, untrusted input."""

import json

import pytest
from watch_helpers import FIX, NOW, FakeClient, fx, fx_text, make_config, route_all  # noqa: F401
from intel.http import FetchError
from watch import cli
from watch.runner import LockBusy, RunLock, once
from watch.state import State
import datetime as dt

LATER = NOW + dt.timedelta(hours=1)


def baseline(w):
    route_all(w.fake)
    w.fake.set("rest/json/cves/2.0", {"totalResults": 0, "vulnerabilities": []})
    s = once(w.opts())
    assert s["new_events"] == [], s["new_events"]
    return s


def advance(w):
    route_all(w.fake, kev="kev_v2.json", nvd="nvd_v2.json", epss="epss_high.json", osv_batch="osv_batch_v2.json", wa="wa_v2.json", tags="tags_v2.json")
    return once(w.opts(now=LATER))


def test_first_pass_is_a_silent_baseline_and_writes_state(world):
    s = baseline(world)
    assert all(d["ok"] for d in s["detectors"].values()), s["detectors"]
    st = json.loads((world.out / "state.json").read_text(encoding="utf-8"))
    assert st["pending"] == {} and st["detectors"]["kev"]["initialized"]
    assert not (world.root / "nightops-out" / "ci-request.json").exists() and world.ha.sent == []
    assert (world.out / "status.json").is_file()


def test_a_changed_world_fires_the_right_events_and_actions(world):
    baseline(world)
    s = advance(world)
    kinds = sorted(e["kind"] for e in s["new_events"])
    assert kinds == ["cve_stack", "cve_stack", "disclosure_vendor", "epss_jump", "kev_new", "kev_stack", "model_new", "osv_stack"]
    a = s["actions"]
    assert a["failed"] == [] and s["pending_left"] == 0
    assert a["triage"]["outcome"] == "ok" and a["triage"]["items_created"] >= 1
    assert (world.root / "nightops-out" / "ci-request.json").is_file()                    # kev_stack asks for CI
    assert world.pulls == [("http://127.0.0.1:11434", "qwenx:8b")] and "watch_qwenx_8b" in world.registry.read_text(encoding="utf-8")
    assert len(world.ha.sent) == 1 and world.ha.sent[0].startswith("3 stack CVEs (1 in KEV)") and world.ha.sent[0].endswith("triage ready, CI requested, pulled qwenx:8b")
    lines = (world.out / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8 and {json.loads(x)["kind"] for x in lines} == {"watch"}
    assert (world.root / "reviews-out" / "intel-items.json").is_file()
    # hostile tags from the registry never became events, files or pulls
    assert not any("bad tag" in x or ".." in x for x in lines) and all(m == "qwenx:8b" for _, m in world.pulls)


def test_running_twice_creates_no_duplicate_events_or_actions(world):
    baseline(world)
    advance(world)
    sent, pulls, lines = len(world.ha.sent), list(world.pulls), (world.out / "events.jsonl").read_text(encoding="utf-8")
    req = (world.root / "nightops-out" / "ci-request.json").read_text(encoding="utf-8")
    items = (world.root / "reviews-out" / "intel-items.json").read_text(encoding="utf-8")
    q_before = list(world.fake.calls)
    again = once(world.opts(now=LATER + dt.timedelta(minutes=1)))
    assert again["new_events"] == [] and again["pending_left"] == 0
    assert again["actions"] == {"failed": [], "pulled": []}
    assert len(world.ha.sent) == sent and world.pulls == pulls
    assert (world.out / "events.jsonl").read_text(encoding="utf-8") == lines
    assert (world.root / "nightops-out" / "ci-request.json").read_text(encoding="utf-8") == req
    assert (world.root / "reviews-out" / "intel-items.json").read_text(encoding="utf-8") == items
    assert not any("/api/pull" in u for _, u in world.fake.calls[len(q_before):])


def test_policy_minimum_severity_and_action_lists_gate_actions(world, tmp_path):
    import yaml
    doc = yaml.safe_load(world.cfg_path.read_text(encoding="utf-8"))
    doc["policy"]["kev_stack"]["actions"] = ["notify"]                                # no CI for KEV in this config
    doc["policy"]["osv_stack"]["min_severity"] = "critical"                           # the advisory is only high: no actions at all
    world.cfg_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    baseline(world)
    s = advance(world)
    assert not (world.root / "nightops-out" / "ci-request.json").exists()
    assert any(e["kind"] == "osv_stack" for e in s["new_events"])                     # still detected and kept in the log ...
    lines = (world.out / "events.jsonl").read_text(encoding="utf-8")
    assert "osv_stack" not in lines                                                   # ... but notify (its only action) was gated off
    assert "kev_stack" in lines


def test_policy_actions_function():
    from watch.config import load_config
    from watch.events import Event
    from watch.runner import policy_actions
    cfg = load_config()
    e = lambda kind, sev: Event(kind, "k", sev, "t")
    assert policy_actions(cfg, e("kev_stack", "high")) == ["triage", "ci", "notify"]
    assert policy_actions(cfg, e("cve_stack", "medium")) == []                        # below its high minimum
    assert policy_actions(cfg, e("model_new", "info")) == ["models", "notify"]
    assert policy_actions(cfg, e("kev_new", "info")) == ["notify"]


def test_a_failed_pull_stays_pending_and_is_retried_then_dropped(world):
    baseline(world)
    calls = []
    def bad(url, model, timeout):
        calls.append(model)
        return False, "network down"
    overrides = world.opts().env_overrides
    overrides["pull_fn"] = bad
    route_all(world.fake, tags="tags_v2.json")
    s = once(world.opts(now=LATER, env_overrides=overrides))
    assert len(s["actions"]["failed"]) == 1 and s["pending_left"] == 1
    for i in (2, 3):
        s = once(world.opts(now=LATER + dt.timedelta(hours=i), env_overrides=overrides))
    assert len(calls) == 3 and s["pending_left"] == 0                                 # three tries, then it is let go
    s = once(world.opts(now=LATER + dt.timedelta(hours=9), env_overrides=overrides))
    assert len(calls) == 3                                                            # and never re-raised: the tag is known now


def test_one_broken_detector_does_not_stop_the_others(world):
    baseline(world)
    route_all(world.fake, kev="kev_v2.json")
    world.fake.set("rest/json/cves/2.0", FetchError("HTTP 503", 503))
    s = once(world.opts(now=LATER))
    assert s["detectors"]["nvd"]["ok"] is False and "503" in s["detectors"]["nvd"]["error"]
    assert s["detectors"]["kev"]["ok"] and any(e["kind"] == "kev_stack" for e in s["new_events"])


def test_dry_run_saves_nothing_and_acts_on_nothing(world):
    baseline(world)
    before = (world.out / "state.json").read_text(encoding="utf-8")
    route_all(world.fake, kev="kev_v2.json")
    s = once(world.opts(now=LATER, dry_run=True))
    assert s["dry_run"] and any(e["kind"] == "kev_stack" for e in s["new_events"])
    assert (world.out / "state.json").read_text(encoding="utf-8") == before and world.ha.sent == [] and world.pulls == []


def test_only_limits_the_detectors(world):
    route_all(world.fake)
    s = once(world.opts(only=("kev",)))
    assert list(s["detectors"]) == ["kev"]


def test_lock_stops_overlapping_passes(world):
    with RunLock(world.out / "once.lock"):
        with pytest.raises(LockBusy):
            once(world.opts())
    route_all(world.fake)
    once(world.opts())                                                                # released afterwards
    assert not (world.out / "once.lock").exists()


def test_damaged_state_file_starts_clean_instead_of_crashing(world):
    world.out.mkdir(parents=True)
    (world.out / "state.json").write_text("{not json", encoding="utf-8")
    route_all(world.fake)
    kinds = [e["kind"] for e in once(world.opts())["new_events"]]
    assert kinds == ["cve_stack"]                                                     # NVD looks back lookback_hours; KEV and the rest only baseline
    assert isinstance(json.loads((world.out / "state.json").read_text(encoding="utf-8")), dict)


def test_hostile_feed_text_cannot_reach_files_argv_or_the_registry(world):
    baseline(world)
    evil = fx("kev_v2.json")
    evil["vulnerabilities"][2].update({"vendorProject": "Acme\n; rm -rf /", "product": "Widget Server"})
    evil["vulnerabilities"][3].update({"vendorProject": "../../etc/passwd", "product": "x" * 5000})
    route_all(world.fake)
    world.fake.set("known_exploited_vulnerabilities", evil)
    s = once(world.opts(now=LATER))
    for e in s["new_events"]:
        assert "\n" not in e["title"] and len(e["title"]) < 400
    assert not (world.root.parent / "etc").exists()
    assert set(p.name for p in world.root.iterdir()) <= {"sandbox", "watch-out", "intel-out", "reviews-out", "nightops-out"}
    ci = json.loads((world.root / "nightops-out" / "ci-request.json").read_text(encoding="utf-8")) if (world.root / "nightops-out" / "ci-request.json").exists() else {}
    assert "rm -rf" not in json.dumps(ci)


def test_cli_status_and_exit_codes(world, monkeypatch, capsys):
    monkeypatch.setattr(cli, "REPO_ROOT", world.root)
    assert cli.cmd_status(None) == 0
    out = capsys.readouterr().out
    assert "pending events: 0" in out and "no pass has finished yet" in out
    route_all(world.fake)
    once(world.opts())
    cli.cmd_status(None)
    assert "last pass:" in capsys.readouterr().out


def test_serve_loops_with_jitter_and_survives_a_failed_pass(monkeypatch):
    sleeps, calls = [], []
    def fake_once(args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return 0
    monkeypatch.setattr(cli, "cmd_once", fake_once)
    class A:
        config = None
        interval = 30
    assert cli.cmd_serve(A(), sleep=sleeps.append, max_loops=3) == 0
    assert len(calls) == 3 and len(sleeps) == 2
    assert all(1800 <= s <= 1800 + 120 for s in sleeps)                               # the interval plus up to jitter_seconds


def test_main_parses_and_unknown_detector_is_refused():
    with pytest.raises(SystemExit):
        cli.main(["once", "--only", "nope"])
