"""The process allowlist, injection attempts, keep-awake, power plan restore and crash recovery."""

from __future__ import annotations

import json
import sys
import threading

import pytest
from nightops_fakes import BALANCED, HIGH, FakeKernel32, Machine

from nightops import procs
from nightops.controller import Controller, ControllerBusy
from nightops.power import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, KeepAwake, PowerPlan, displays_off
from nightops.procs import Launcher, LaunchRejected


def launcher(**kw):
    m = Machine()
    return Launcher(["laptop", "desktop"], run=m.run, popen=m.popen, **kw), m


PY = sys.executable
GOOD = [
    [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "07:00"],
    [PY, "-m", "sandbox", "grade", "--judge", "scripted"],
    [PY, "-m", "sandbox", "telemetry"],
    [PY, "-m", "sandbox", "coverage"],
    [PY, "-m", "sandbox", "report"],
    [PY, "-m", "reviews", "writeup", "--new-only"],
    ["powercfg", "/getactivescheme"],
    ["powercfg", "/setactive", HIGH],
    ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
]


@pytest.mark.parametrize("argv", GOOD)
def test_every_template_instance_is_accepted(argv):
    launcher()[0].check(argv)


@pytest.mark.parametrize("argv", [
    "powercfg /getactivescheme",                                                                  # a string, never a command line
    [],
    [PY, "-c", "print(1)"],
    [PY, "-m", "sandbox", "worker", "--name", "desktop; calc", "--follow", "--until", "07:00"],
    [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "07:00", "--settings", "x"],
    [PY, "-m", "sandbox", "worker", "--name", "../desktop", "--follow", "--until", "07:00"],
    [PY, "-m", "sandbox", "worker", "--name", "ghost", "--follow", "--until", "07:00"],           # not in the worker config
    [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "7:00"],
    [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "24:00"],
    [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "07:00 & calc"],
    [PY, "-m", "sandbox", "worker", "--name", "desktop\n", "--follow", "--until", "07:00"],
    [PY, "-m", "sandbox", "enqueue"],
    [PY, "-m", "reviews", "writeup", "--out", "x"],
    ["python", "-m", "sandbox", "report"],                                                         # not this interpreter
    ["powercfg", "/setactive", "11111111-2222-3333-4444-555555555555"],                            # GUID not allowlisted
    ["powercfg", "/setactive", HIGH + " & calc"],
    ["powercfg", "/delete", HIGH],
    ["nvidia-smi", "-q"],
    ["cmd", "/c", "calc"],
    [PY, "-m", "sandbox", "report", None],
])
def test_everything_else_is_rejected(argv):
    lc, m = launcher()
    with pytest.raises(LaunchRejected):
        lc.check(argv)
    if isinstance(argv, list):
        with pytest.raises(LaunchRejected):
            lc.run(argv)
    assert m.runs == [] and m.popens == []


def test_plan_names_and_request_content_cannot_reach_an_argv():
    lc, m = launcher()
    for evil in ("default; calc", "../x", "default --settings x", "$(calc)", "a b"):
        with pytest.raises(LaunchRejected):
            lc.argv_worker(evil, "07:00")
        with pytest.raises(LaunchRejected):
            lc.argv_post(evil)
    assert lc.argv_worker("desktop", "07:00")[3:5] == ["worker", "--name"]


def test_launches_are_lists_with_shell_false_and_worker_is_tracked(tmp_path):
    lc, m = launcher(log_dir=tmp_path / "logs")
    w = lc.start_worker("desktop", "07:00")
    assert m.popens[0].argv[:4] == [PY, "-m", "sandbox", "worker"] and m.popens[0].kw["shell"] is False
    assert w.pid == m.popens[0].pid and (tmp_path / "logs" / "worker-desktop.log").exists()
    assert w.kill() and m.popens[0].killed and not w.kill()          # only the exact process object, once
    lc.run(["powercfg", "/getactivescheme"])
    assert m.runs[-1] == ["powercfg", "/getactivescheme"]


def test_allow_guid_only_takes_real_guids():
    lc, _ = launcher()
    with pytest.raises(LaunchRejected):
        lc.allow_guid("not a guid; calc")
    lc.allow_guid("11111111-2222-3333-4444-555555555555")
    lc.check(["powercfg", "/setactive", "11111111-2222-3333-4444-555555555555"])


def test_kill_exact_refuses_a_reused_pid(monkeypatch):
    monkeypatch.setattr(procs, "pid_alive", lambda pid: True)
    monkeypatch.setattr(procs, "process_token", lambda pid: "other-process")
    assert not procs.kill_exact(1234, "our-process") and not procs.kill_exact(1234, "")
    assert not procs.process_matches(1234, "our-process") and procs.process_matches(1234, "other-process")


# -- keep awake ---------------------------------------------------------------------------------------------------------

def test_keep_awake_is_held_on_a_dedicated_thread_and_released_on_stop():
    k32 = FakeKernel32()
    ka = KeepAwake(k32)
    assert ka.start() and ka.active
    tid, flags = k32.calls[0]
    assert flags == ES_CONTINUOUS | ES_SYSTEM_REQUIRED and tid != threading.get_ident()
    ka.stop()
    assert not ka.active
    assert k32.calls[-1] == (tid, ES_CONTINUOUS)                 # cleared by the same thread that set it
    assert not any(t.name == "nightops-keepawake" and t.is_alive() for t in threading.enumerate())


def test_keep_awake_without_windows_is_a_noop():
    ka = KeepAwake(None)
    ka.k32 = None
    assert ka.start() is False


def test_displays_off_posts_the_monitor_power_message():
    class U:
        def __init__(self):
            self.msgs = []

        def PostMessageW(self, *a):  # noqa: N802
            self.msgs.append(a)
    u = U()
    assert displays_off(u) and u.msgs == [(0xFFFF, 0x0112, 0xF170, 2)]


# -- power plan -----------------------------------------------------------------------------------------------------------

def test_power_plan_switch_and_restore_a_custom_previous_plan():
    lc, m = launcher()
    m.active = "99999999-aaaa-bbbb-cccc-111111111111"            # a custom plan, not in the built-in allowlist
    p = PowerPlan(lc)
    assert p.switch(HIGH) and m.active == HIGH and p.switched
    assert p.restore() and m.active == "99999999-aaaa-bbbb-cccc-111111111111" and not p.switched


def test_power_plan_already_on_target_changes_nothing():
    lc, m = launcher()
    m.active = HIGH
    p = PowerPlan(lc)
    assert not p.switch(HIGH) and m.setactive == []


# -- crash recovery -----------------------------------------------------------------------------------------------------------

def test_power_plan_and_workers_are_restored_after_a_simulated_crash(rig, plans_dir):
    rig.request("start")
    rig.tick()
    assert rig.ctrl.mode == "running" and rig.machine.active == HIGH and rig.ka.active
    state = json.loads((rig.ctrl.out / "state.json").read_text())
    pids = {w["pid"] for w in state["night"]["workers"].values()}
    assert state["night"]["prev_guid"] == BALANCED and set(state["night"]["workers"]) == {"laptop", "desktop"}
    # the controller process dies here: no teardown runs. A new controller starts on the same folder.
    ctrl2 = Controller(rig.cfg, rig.root, rig.machine.launcher(rig.root), rig.clock, keepawake=rig.ka, registry=rig.registry,
                       settings=rig.settings, plans_dir=plans_dir, log=lambda m: None,
                       proc_matches=lambda pid, tok: pid in pids,
                       kill_pid=lambda pid, tok: rig.killed.append(pid) or True)
    notes = ctrl2.recover()
    assert rig.machine.active == BALANCED                           # previous plan back
    assert set(rig.killed) == pids
    assert ctrl2.mode == "error" and "interrupted" in " ".join(notes)
    assert json.loads((ctrl2.out / "state.json").read_text())["night"] is None
    assert not list(ctrl2.flag_dir.glob("stop-*.flag"))


def test_a_second_controller_refuses_while_the_first_is_alive(rig):
    rig.ctrl._save()
    state = json.loads((rig.ctrl.out / "state.json").read_text())
    state["controller_pid"] = 999999
    (rig.ctrl.out / "state.json").write_text(json.dumps(state))
    other = Controller(rig.cfg, rig.root, rig.machine.launcher(rig.root), rig.clock, keepawake=rig.ka, registry=rig.registry,
                       settings=rig.settings, log=lambda m: None, proc_matches=lambda pid, tok: True)
    with pytest.raises(ControllerBusy):
        other.recover()


def test_graceful_shutdown_restores_the_pc(rig):
    rig.request("start")
    rig.tick()
    rig.ctrl.shutdown()
    assert rig.machine.active == BALANCED and not rig.ka.active and rig.status()["state"] == "error"
    assert (rig.ctrl.flag_dir / "stop-desktop.flag").exists()           # workers finish their job and stop
