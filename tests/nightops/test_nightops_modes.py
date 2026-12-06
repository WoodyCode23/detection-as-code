"""Run modes in the controller: Spare capacity and Away, transitions and precedence, restore after a crash, Home Assistant."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from nightops import api
from nightops.controller import Controller, Event
from nightops.ha import HAClient, Poll
from nightops_fakes import BALANCED, HIGH, FakeWin, make_manager, write_allowlist
from sandbox import live

APP = "C:\\Apps\\browser.exe"
EDITOR = "C:\\Apps\\editor.exe"


def ask(rig, mode, source="console", until="", plan=""):
    """Write a mode request stamped with the fake clock, then move the clock on so the next request is newer."""
    api.request_mode(mode, source, "tester", plan=plan, until=until, out=rig.ctrl.out, plans_dir=rig.plans_dir,
                     now=datetime.fromtimestamp(rig.clock.time()))
    rig.clock.advance(6)


def finish_workers(rig):
    for p in rig.machine.popens:
        if p.rc is None:
            p.rc = 0


def desk(rig, tmp_path, ticked=(APP,), win=None):
    """A fake desktop and an allowlist file wired into the controller."""
    win = win or FakeWin()
    rig.ctrl.app_manager = make_manager(win, rig.ctrl.launcher, roots=["C:\\dev\\repo"])
    rig.ctrl.apps_path = write_allowlist(tmp_path / "apps.yaml", list(ticked))
    rig.ctrl.launcher.exists = lambda p: True
    return win


def launches(rig):
    return [p.argv for p in rig.machine.popens if p.argv[0] == APP or p.argv[0] == EDITOR]


# -- request files ------------------------------------------------------------------------------------------------------------------

def test_mode_requests_are_validated_and_written(rig, tmp_path):
    ask(rig, "spare")
    doc = json.loads((rig.ctrl.out / "request.json").read_text())
    assert doc["action"] == "mode" and doc["mode"] == "spare" and "until" not in doc
    ask(rig, "away", until="06:30")
    assert json.loads((rig.ctrl.out / "request.json").read_text())["until"] == "06:30"
    now = rig.clock.time()
    base = {"action": "mode", "mode": "spare", "plan": "", "source": "console", "by": "t", "at": datetime.fromtimestamp(now).astimezone().isoformat()}
    assert api.validate_request(json.dumps(base), now + 5, rig.plans_dir)["mode"] == "spare"
    for over in ({"mode": "sleep"}, {"mode": None}, {"mode": "spare", "until": "06:30"}, {"mode": "away", "until": "6am"}, {"mode": "away", "plan": "nope"}):
        with pytest.raises(api.RequestError):
            api.validate_request(json.dumps({**base, **over}), now + 5, rig.plans_dir)
    with pytest.raises(api.RequestError):
        api.request_mode("sleep", "console", "t", out=tmp_path)


def test_old_start_and_stop_requests_mean_away_and_off(rig):
    now = rig.clock.time()
    stamp = datetime.fromtimestamp(now).astimezone().isoformat()
    old = {"action": "start", "plan": "default", "source": "console", "by": "t", "at": stamp}
    r = api.validate_request(json.dumps(old), now + 5, rig.plans_dir)
    assert r["mode"] == "away" and r["until"] == ""
    assert api.validate_request(json.dumps({**old, "action": "stop", "plan": ""}), now + 5, rig.plans_dir)["mode"] == "off"
    rig.request("start")
    rig.tick()
    assert rig.status()["mode"] == "away" and rig.status()["state"] == "running"


def test_a_status_file_from_before_run_modes_still_reads(tmp_path):
    old = {"state": "running", "since": "", "until": "", "plan": "p", "source": "console", "jobs": {}, "workers": {}, "power": {}, "reason": "", "morning_report": ""}
    (tmp_path / "status.json").write_text(json.dumps(old), encoding="utf-8")
    st = api.read_status(out=tmp_path)
    assert st["state"] == "running" and st["mode"] == "off" and st["apps"]["closed"] == []


# -- Spare capacity: a guest that changes nothing ------------------------------------------------------------------------------------

def test_spare_runs_the_desktop_worker_only_and_touches_nothing(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP)
    ask(rig, "spare")
    rig.tick()
    st = rig.status()
    assert st["state"] == "running" and st["mode"] == "spare" and st["until"] == "" and st["plan"] == "default"
    assert set(st["workers"]) == {"desktop"}                                  # not the shared laptop
    (p,) = rig.machine.popens
    assert "--spare" in p.argv and "--until" not in p.argv
    assert rig.ka.starts == 0 and rig.machine.setactive == [] and rig.display == []     # keep-awake, power plan, screens: untouched
    assert win.posted == [] and 10 in win.procs                                  # no app touched
    spare = json.loads((rig.ctrl.flag_dir / "spare.json").read_text())
    assert spare["ram_floor_gb"] == 4 and spare["ram_tier_keep_free_gb"] == 6 and spare["commit_pause_pct"] == 90


def test_spare_status_shows_what_the_worker_is_yielding_to(rig):
    ask(rig, "spare")
    rig.tick()
    live.write_atomic(live.heartbeat_path(rig.ctrl.flag_dir, "desktop"),
                      {"worker": "desktop", "state": "yielding", "yield_reason": "yielding: free RAM is 3.1 GB, under the 4.0 GB floor"})
    rig.clock.advance(5)
    rig.tick()
    st = rig.status()
    assert st["workers"]["desktop"] == "yielding: free RAM is 3.1 GB, under the 4.0 GB floor"
    assert st["reason"].startswith("yielding: free RAM")
    live.write_atomic(live.heartbeat_path(rig.ctrl.flag_dir, "desktop"), {"worker": "desktop", "state": "running", "yield_reason": ""})
    rig.tick()
    assert rig.status()["workers"]["desktop"] == "running" and rig.status()["reason"] == ""


def test_spare_ends_only_when_switched_off_and_has_no_morning_steps(rig):
    ask(rig, "spare")
    rig.tick()
    rig.clock.advance(20 * 3600)                    # far past the night's end time: spare has none
    rig.tick()
    assert rig.status()["state"] == "running"
    ask(rig, "off")
    rig.tick()
    assert rig.status()["state"] == "wrapping_up" and (rig.ctrl.flag_dir / "stop-desktop.flag").exists()
    finish_workers(rig)
    rig.tick()
    st = rig.status()
    assert st["state"] == "done" and st["mode"] == "off" and st["morning_report"] == "" and "spare" in st["reason"]
    assert not [a for a in rig.machine.runs if a[:3] == [rig.ctrl.launcher.python, "-m", "sandbox"]]     # no grading, report, ...
    assert not list(rig.ctrl.out.glob("morning-*.md")) and not (rig.ctrl.flag_dir / "spare.json").exists()


# -- Away: apps closed, remembered, brought back -----------------------------------------------------------------------------------------

def test_away_closes_ticked_apps_prepares_the_pc_and_brings_apps_back_at_the_end(rig, tmp_path):
    win = desk(rig, tmp_path)
    hb = win.add(10, APP, title="Browser", args=["--profile", "work"], cwd="C:\\Apps")
    win.add(11, EDITOR, title="Editor")                                      # open, not ticked
    seq = []
    run, popen = rig.machine.run, rig.machine.popen
    rig.machine.run = lambda argv, **kw: (seq.append("post" if argv[0] == rig.ctrl.launcher.python and "sandbox" in argv and "worker" not in argv else "cmd"), run(argv, **kw))[1]
    rig.machine.popen = lambda argv, **kw: (seq.append("launch" if argv[0] == APP else "worker"), popen(argv, **kw))[1]
    rig.ctrl.launcher._run, rig.ctrl.launcher._popen = rig.machine.run, rig.machine.popen
    ask(rig, "away", until="07:00")
    rig.tick()
    st = rig.status()
    assert st["mode"] == "away" and st["state"] == "running"
    assert win.posted == [hb] and 11 in win.procs
    assert [a["name"] for a in st["apps"]["closed"]] == ["browser"] and st["apps"]["still_running"] == []
    assert rig.ka.starts == 1 and rig.machine.setactive == [HIGH]
    remembered = json.loads((rig.ctrl.out / "state.json").read_text())["night"]["apps"]["remembered"]
    assert remembered[0]["exe"] == APP and remembered[0]["args"] == ["--profile", "work"]
    assert set(st["workers"]) == {"laptop", "desktop"} and any("--until" in p.argv for p in rig.machine.popens)
    ask(rig, "off")
    rig.tick()
    finish_workers(rig)
    rig.tick()
    st = rig.status()
    assert st["state"] == "done" and rig.machine.setactive[-1] == BALANCED and not rig.ka.active
    assert launches(rig) == [[APP, "--profile", "work"]]
    assert [a["name"] for a in st["apps"]["relaunched"]] == ["browser"]
    assert seq.index("post") < seq.index("launch")                           # apps come back after the morning steps
    text = next(rig.ctrl.out.glob("morning-*.md")).read_text(encoding="utf-8")
    assert "## Apps" in text and "closed: browser" in text and "brought back: browser" in text


def test_away_leaves_an_app_that_does_not_close_and_says_so_everywhere(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP)
    win.ignore.add(10)
    ask(rig, "away")
    rig.tick()
    st = rig.status()
    assert st["apps"]["still_running"] == [{"name": "browser", "exe": APP, "reason": "still running (did not close)"}]
    assert 10 in win.procs and st["apps"]["closed"] == []
    ask(rig, "off")
    rig.tick()
    finish_workers(rig)
    rig.tick()
    assert launches(rig) == []                                              # it never closed, so nothing to bring back
    assert "still running (did not close)" in next(rig.ctrl.out.glob("morning-*.md")).read_text(encoding="utf-8")


def test_away_closes_nothing_without_ticks_or_when_locked(rig, tmp_path):
    win = desk(rig, tmp_path, ticked=())
    win.add(10, APP)
    ask(rig, "away")
    rig.tick()
    assert win.posted == [] and "no apps are ticked" in rig.status()["apps"]["note"] and rig.status()["state"] == "running"
    ask(rig, "off")
    rig.tick()
    finish_workers(rig)
    rig.tick()
    win2 = desk(rig, tmp_path, ticked=(APP,), win=FakeWin())
    win2.add(10, APP)
    win2.locked = True
    ask(rig, "away")
    rig.tick()
    assert win2.posted == [] and "locked" in rig.status()["apps"]["note"] and rig.status()["state"] == "running"


def test_apps_wait_for_the_unlock_and_come_back_exactly_once(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP, args=["a"])
    ask(rig, "away")
    rig.tick()
    win.locked = True                                                       # the owner locked the PC and went to bed
    ask(rig, "off")
    rig.tick()
    finish_workers(rig)
    rig.tick()
    st = rig.status()
    assert st["state"] == "done" and launches(rig) == [] and st["apps"]["pending_relaunch"] == 1
    assert "unlocked" in next(rig.ctrl.out.glob("morning-*.md")).read_text(encoding="utf-8")
    rig.tick()
    assert launches(rig) == []                                              # still locked
    win.locked = False
    rig.tick()
    rig.tick()
    assert launches(rig) == [[APP, "a"]] and rig.status()["apps"]["pending_relaunch"] == 0
    state = json.loads((rig.ctrl.out / "state.json").read_text())
    assert state["relaunch_pending"] == []


def test_a_failed_start_brings_the_apps_back(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP, args=["x"])
    rig.ctrl._enqueue = lambda jobs: (_ for _ in ()).throw(RuntimeError("queue broke"))
    ask(rig, "away")
    rig.tick()
    st = rig.status()
    assert st["state"] == "error" and "queue broke" in st["reason"]
    assert launches(rig) == [[APP, "x"]] and rig.machine.setactive[-1] == BALANCED


def test_a_crash_is_cleaned_up_apps_relaunched_once_power_restored(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP, args=["--restore"])
    ask(rig, "away", until="07:00")
    rig.tick()
    assert rig.machine.active == HIGH and win.posted
    c = rig.ctrl

    def restart():
        return Controller(rig.cfg, rig.root, c.launcher, rig.clock, http=rig.http, keepawake=rig.ka, registry=rig.registry,
                          settings=rig.settings, scenarios=c._scenarios, lineup=c._lineup, plans_dir=rig.plans_dir,
                          display_off=lambda: True, proc_matches=lambda pid, tok: False, kill_pid=lambda pid, tok: True,
                          log=lambda m: None, free_bytes=lambda p: 500e9, app_manager=c.app_manager, apps_path=c.apps_path)
    again = restart()
    notes = again.recover()
    assert launches(rig) == [[APP, "--restore"]] and rig.machine.active == BALANCED
    assert any("brought back" in n for n in notes) and rig.status()["state"] == "error"
    restart().recover()                                                        # a second restart does not launch it again
    assert launches(rig) == [[APP, "--restore"]]


def test_crash_while_locked_defers_then_launches_once(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP)
    ask(rig, "away")
    rig.tick()
    c = rig.ctrl
    win.locked = True
    again = Controller(rig.cfg, rig.root, c.launcher, rig.clock, http=rig.http, keepawake=rig.ka, registry=rig.registry, settings=rig.settings,
                       scenarios=c._scenarios, lineup=c._lineup, plans_dir=rig.plans_dir, display_off=lambda: True,
                       proc_matches=lambda pid, tok: False, kill_pid=lambda pid, tok: True, log=lambda m: None,
                       free_bytes=lambda p: 500e9, app_manager=c.app_manager, apps_path=c.apps_path)
    again.recover()
    assert launches(rig) == [] and len(again.pending_relaunch) == 1
    win.locked = False
    again.tick()
    again.tick()
    assert launches(rig) == [[APP]]


# -- transitions and precedence -------------------------------------------------------------------------------------------------------------

def test_spare_to_away_winds_spare_down_first_then_starts_away(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP)
    ask(rig, "spare")
    rig.tick()
    assert win.posted == [] and rig.ka.starts == 0
    ask(rig, "away")
    rig.tick()
    assert rig.status()["state"] == "wrapping_up" and "switching to away" in rig.status()["reason"]
    assert rig.ka.starts == 0 and win.posted == []                           # not before spare has stopped
    finish_workers(rig)
    rig.tick()
    st = rig.status()
    assert st["mode"] == "away" and st["state"] == "running" and rig.ka.starts == 1 and win.posted == [1010]


def test_away_to_spare_restores_everything_then_starts_spare(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP)
    ask(rig, "away")
    rig.tick()
    ask(rig, "spare")
    rig.tick()
    finish_workers(rig)
    rig.tick()
    st = rig.status()
    assert st["mode"] == "spare" and st["state"] == "running" and rig.machine.setactive[-1] == BALANCED and not rig.ka.active
    assert launches(rig) == [[APP]]
    assert [p for p in rig.machine.popens if "--spare" in p.argv]


def test_asking_for_the_running_mode_again_changes_nothing(rig):
    ask(rig, "spare")
    rig.tick()
    n = len(rig.machine.popens)
    ask(rig, "spare")
    rig.tick()
    assert len(rig.machine.popens) == n and rig.status()["state"] == "running"


def test_off_while_idle_is_harmless_and_the_latest_request_wins(rig):
    ask(rig, "off")
    rig.tick()
    assert rig.ctrl.mode == "idle" and rig.machine.popens == []
    ask(rig, "spare")
    rig.tick()
    assert rig.status()["state"] == "running"


def test_off_wins_a_tie_between_two_triggers(rig):
    ctrl, ts = rig.ctrl, rig.clock.time() - 10
    ctrl._request_event = lambda now: Event(ts, "spare", "", "console", "a")
    ctrl._ha_event = lambda now: Event(ts, "off", "", "home_assistant", "ha")
    assert ctrl._latest_event(rig.clock.time()).mode == "off"


def test_stale_start_requests_are_ignored_but_off_never_is(rig):
    ctrl, now = rig.ctrl, rig.clock.time()
    ctrl._ha_event = lambda n: None
    ctrl._request_event = lambda n: Event(now - 3 * 3600, "spare", "", "console", "a")
    assert ctrl._latest_event(now) is None
    ctrl._request_event = lambda n: Event(now - 3 * 3600, "off", "", "console", "a")
    assert ctrl._latest_event(now).mode == "off"


def test_an_away_end_time_override_is_used_for_the_worker(rig):
    ask(rig, "away", until="05:30")
    rig.tick()
    assert any(p.argv[-1] == "05:30" for p in rig.machine.popens)
    assert rig.status()["until"].endswith("05:30:00" + rig.status()["until"][-6:])


# -- Home Assistant -------------------------------------------------------------------------------------------------------------------------------

class SelectHA:
    def __init__(self, switch=None, mode=None):
        self.switch, self.mode, self.calls = switch, mode, []

    def poll_switch(self, entity):
        return self.switch or Poll("unavailable", detail="x")

    def poll_mode(self, entity):
        return self.mode or Poll("unavailable", detail="x")

    def set_text(self, e, v):
        self.calls.append(("text", e, v))

    def turn_off(self, e):
        self.calls.append(("turn_off", e))

    def set_select(self, e, o):
        self.calls.append(("select", e, o))

    def notify(self, s, m):
        self.calls.append(("notify", s, m))


def with_ha(rig, **kw):
    rig.cfg["home_assistant"].update(enabled=True, mode_entity="input_select.pc_run_mode", **kw)
    rig.ctrl.ha = SelectHA()
    return rig.ctrl.ha


def test_the_select_starts_spare_and_the_boolean_still_means_away(rig):
    ha = with_ha(rig)
    ha.mode = Poll("event", "spare", rig.clock.time() - 5)
    rig.tick()
    assert rig.status()["mode"] == "spare" and rig.status()["source"] == "home_assistant"
    ha.mode = Poll("event", "off", rig.clock.time())
    rig.clock.advance(60)
    rig.tick()
    finish_workers(rig)
    rig.tick()
    assert rig.status()["state"] == "done"
    rig.clock.advance(60)
    ha.switch = Poll("event", "start", rig.clock.time() - 5)
    ha.mode = None
    rig.tick()
    assert rig.status()["mode"] == "away"


def test_the_newer_of_switch_and_select_wins(rig):
    ha = with_ha(rig)
    now = rig.clock.time()
    ha.switch = Poll("event", "start", now - 100)           # boolean on, older
    ha.mode = Poll("event", "spare", now - 10)               # select changed after
    rig.tick()
    assert rig.status()["mode"] == "spare"


def test_the_select_is_reset_when_an_away_night_finishes(rig):
    ha = with_ha(rig)
    ha.switch = Poll("event", "start", rig.clock.time() - 5)
    rig.tick()
    ha.switch = None
    rig.clock.advance(rig.ctrl.cfg["max_hours"] * 3600)
    rig.tick()                                             # end time reached: wrap up
    finish_workers(rig)
    rig.tick()
    assert ("select", "input_select.pc_run_mode", "off") in ha.calls and ("turn_off", "input_boolean.pc_overnight_models") in ha.calls


def test_ha_client_reads_and_sets_the_select():
    seen = []

    def http(method, url, headers, body, timeout):
        seen.append((method, url, body))
        if method == "GET":
            return 200, {"state": "spare", "last_changed": "2026-11-28T23:00:00+00:00"}
        return 200, []
    c = HAClient("http://HA_HOST:8123", "tok", http)
    p = c.poll_mode("input_select.pc_run_mode")
    assert p.kind == "event" and p.action == "spare"
    assert c.set_select("input_select.pc_run_mode", "off") and seen[-1][2] == {"entity_id": "input_select.pc_run_mode", "option": "off"}
    assert not c.set_select("input_select.pc_run_mode", "reboot") and not c.set_select("../x", "off")
    for bad in ("unavailable", "unknown", "sleep", None):
        c2 = HAClient("http://HA_HOST:8123", "tok", lambda *a, s=bad: (200, {"state": s, "last_changed": "2026-11-28T23:00:00+00:00"}))
        assert c2.poll_mode("input_select.pc_run_mode").kind == "unavailable"
    assert HAClient("http://h", "", http).poll_mode("input_select.x").kind == "auth_error"


def test_config_accepts_the_select_and_rejects_nonsense(tmp_path):
    from nightops.config import ConfigError, load_config
    p = tmp_path / "c.yaml"
    p.write_text("home_assistant: {mode_entity: input_select.pc_run_mode}\nspare: {input_idle_minutes: 5}\naway: {close_timeout_seconds: 30}\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg["home_assistant"]["mode_entity"] == "input_select.pc_run_mode" and cfg["spare"]["input_idle_minutes"] == 5 and cfg["spare"]["ram_floor_gb"] == 4
    for text in ("home_assistant: {mode_entity: input_boolean.x}\n", "spare: {commit_pause_pct: 5}\n", "spare: {ram_floor_gb: lots}\n",
                 "away: {close_timeout_seconds: 0}\n", "away: {close_apps: maybe}\n", "spare: {surprise: 1}\n"):
        p.write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(p)


def test_a_controller_restart_resumes_spare_capacity_but_not_away(rig, tmp_path):
    """Seen live: restarting the controller (to load an update) silently turned Spare capacity off, while the console still
    showed it as on. Spare is 'on until I switch it off', so it resumes; Away does not (its PC changes were just undone)."""
    desk(rig, tmp_path)
    ask(rig, "spare")
    rig.tick()
    assert rig.status()["mode"] == "spare" and rig.ctrl.night
    c = rig.ctrl

    def restart():
        return Controller(rig.cfg, rig.root, c.launcher, rig.clock, http=rig.http, keepawake=rig.ka, registry=rig.registry,
                          settings=rig.settings, scenarios=c._scenarios, lineup=c._lineup, plans_dir=rig.plans_dir,
                          display_off=lambda: True, proc_matches=lambda pid, tok: False, kill_pid=lambda pid, tok: True,
                          log=lambda m: None, free_bytes=lambda p: 500e9, app_manager=c.app_manager, apps_path=c.apps_path)
    again = restart()
    notes = again.recover()
    assert any("spare capacity will resume" in n for n in notes)
    again.tick()
    assert again.night and again.night.get("mode") == "spare"


def test_a_controller_restart_does_not_resume_a_timed_away_night(rig, tmp_path):
    win = desk(rig, tmp_path)
    win.add(10, APP)
    ask(rig, "away", until="07:00")
    rig.tick()
    c = rig.ctrl
    again = Controller(rig.cfg, rig.root, c.launcher, rig.clock, http=rig.http, keepawake=rig.ka, registry=rig.registry, settings=rig.settings,
                       scenarios=c._scenarios, lineup=c._lineup, plans_dir=rig.plans_dir, display_off=lambda: True,
                       proc_matches=lambda pid, tok: False, kill_pid=lambda pid, tok: True, log=lambda m: None,
                       free_bytes=lambda p: 500e9, app_manager=c.app_manager, apps_path=c.apps_path)
    again.recover()
    again.tick()
    assert not again.night and again.pending is None


# -- Off is prompt, and a mode asked for during the morning steps is kept -----------------------------------------------------

def test_off_stops_busy_workers_after_a_short_grace_not_the_long_deadline(rig):
    ask(rig, "away")
    rig.tick()
    q = rig.ctrl.queue
    job = q.claim("desktop", ["desktop"], [], 100)                       # a run in flight when Off arrives
    live_dir = rig.ctrl.flag_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "desktop.json").write_text(json.dumps({"worker": "desktop", "model": job.spec.model}), encoding="utf-8")
    ask(rig, "off")
    rig.tick()
    assert rig.status()["state"] == "wrapping_up" and not any(p.killed for p in rig.machine.popens)
    rig.clock.advance(rig.ctrl.cfg["workers"]["off_grace_seconds"] + 5)  # far short of hard_deadline_minutes
    rig.tick()
    st = rig.status()
    assert st["state"] == "done" and all(p.killed for p in rig.machine.popens if "worker" in p.argv)
    assert rig.ctrl.cfg["workers"]["off_grace_seconds"] < rig.ctrl.cfg["workers"]["hard_deadline_minutes"] * 60
    from sandbox.queue import JobQueue
    assert JobQueue(rig.settings.queue).get(job.spec.job_id)["status"] == "pending"   # the interrupted run went back to the queue
    tag = rig.registry.models[job.spec.model].model
    posts = [c for c in rig.http.calls if c[0] == "POST"]
    assert posts == [("POST", "http://DESKTOP_HOST:11434/api/generate")], posts       # this PC's own server, the worker's own model
    assert tag


def test_a_night_that_ends_by_itself_still_waits_for_the_long_deadline(rig):
    ask(rig, "away", until="07:00")
    rig.tick()
    rig.clock.advance(rig.ctrl.cfg["max_hours"] * 3600)
    rig.tick()                                                           # end time reached
    rig.clock.advance(rig.ctrl.cfg["workers"]["off_grace_seconds"] + 5)
    rig.tick()
    assert rig.status()["state"] == "wrapping_up" and not any(p.killed for p in rig.machine.popens)


def test_only_a_local_workers_model_is_unloaded(rig):
    ask(rig, "away")
    rig.tick()
    live_dir = rig.ctrl.flag_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    for name in ("desktop", "laptop"):
        model = next(m for m, s in rig.registry.models.items() if s.host == name and s.backend == "ollama")
        (live_dir / f"{name}.json").write_text(json.dumps({"worker": name, "model": model}), encoding="utf-8")
    (live_dir / "desktop.json").write_text(json.dumps({"worker": "desktop", "model": "not_in_the_registry"}), encoding="utf-8")
    ask(rig, "off")
    rig.tick()
    rig.clock.advance(rig.ctrl.cfg["workers"]["off_grace_seconds"] + 5)
    rig.tick()
    assert rig.status()["state"] == "done"
    assert [c for c in rig.http.calls if c[0] == "POST"] == []           # the laptop is not this PC; the unknown name is ignored


def test_a_mode_asked_for_during_the_morning_steps_starts_afterwards(rig):
    ha = with_ha(rig)
    ask(rig, "away")
    rig.tick()
    ask(rig, "off")
    rig.tick()
    finish_workers(rig)
    run = rig.machine.run

    def slow_steps(argv, **kw):                                          # the owner asks for Away while the steps run
        if argv[0] == rig.ctrl.launcher.python and "report" in argv:
            ask(rig, "away")
        return run(argv, **kw)
    rig.machine.run = slow_steps
    rig.ctrl.launcher._run = slow_steps
    rig.tick()                                                           # finalize, then the kept request starts
    st = rig.status()
    assert ("turn_off", "input_boolean.pc_overnight_models") in ha.calls
    assert st["mode"] == "away" and st["state"] == "running" and rig.ctrl.pending is None


def test_the_morning_writeup_only_writes_new_drafts():
    from nightops import procs
    assert procs.POST_STEPS["writeup"][-1] == "--new-only"
    assert any(tuple(t[1:]) == ("-m", "reviews", "writeup", "--new-only") for t in procs.TEMPLATES if len(t) == 5)


def test_off_grace_is_validated(tmp_path):
    from nightops.config import ConfigError, load_config
    p = tmp_path / "c.yaml"
    p.write_text("workers:\n  off_grace_seconds: -1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


# -- Away as a toggle (no end time), like Spare capacity ------------------------------------------------------------------------------

def test_away_without_an_end_time_runs_until_switched_off(rig):
    ask(rig, "away")
    rig.tick()
    st = rig.status()
    assert st["state"] == "running" and st["until"] == "" and rig.ctrl.night["open_ended"] is True
    assert rig.ctrl.night["until_ts"] is None
    workers = [p.argv for p in rig.machine.popens if "worker" in p.argv]
    assert workers and all("--until" not in a and "--anytime" in a for a in workers)
    rig.clock.advance(30 * 3600)                     # far past any end time or max_hours
    rig.tick()
    assert rig.status()["state"] == "running"
    ask(rig, "off")
    rig.tick()
    assert rig.status()["state"] in ("wrapping_up", "done", "idle")


def test_a_controller_restart_resumes_an_open_ended_away(rig, tmp_path):
    ask(rig, "away")
    rig.tick()
    c = rig.ctrl
    assert c.night["open_ended"] is True
    again = Controller(rig.cfg, rig.root, c.launcher, rig.clock, http=rig.http, keepawake=rig.ka, registry=rig.registry, settings=rig.settings,
                       scenarios=c._scenarios, lineup=c._lineup, plans_dir=rig.plans_dir, display_off=lambda: True,
                       proc_matches=lambda pid, tok: False, kill_pid=lambda pid, tok: True, log=lambda m: None,
                       free_bytes=lambda p: 500e9, app_manager=c.app_manager, apps_path=c.apps_path)
    again.recover()
    assert again.pending is not None and again.pending.mode == "away" and again.pending.until == ""
    assert "resuming away mode" in again.reason
