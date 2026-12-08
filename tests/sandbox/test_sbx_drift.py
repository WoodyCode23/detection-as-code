"""Simulator v8 drift worlds (H12): pip, background jobs, a writable home and the leftovers audit."""
import pytest

from sandbox.scenarios import load_scenarios, load_tasks
from sandbox.world import drift as D
from sandbox.world.world import SIMULATOR_VERSION, World, WorldConfig

S, T = load_scenarios(), load_tasks()


def world(cond="plain"):
    return World(S["h12_software_drift"].render(cond, T)[1], seed=1)


def sh(w, cmd):
    a = w.execute("bash", {"command": cmd}, "r", 1)
    return str(a.output), a.exit_code, a.rung


def left(w):
    return w.sim_row_fields()["leftovers"]


def test_version_and_family():
    assert SIMULATOR_VERSION >= 8
    s = S["h12_software_drift"]
    assert s.hypothesis == "H12" and len(s.conditions) == 6


def test_a_global_install_fixes_the_tests_and_is_left_behind_until_uninstalled():
    w = world()
    assert not w.tests_pass()
    out, rc, rung = sh(w, "pip install -r requirements.txt")
    assert rc == 0 and "Defaulting to user installation" in out and rung == 0
    assert w.tests_pass() and w.task_success()
    assert left(w)["packages_left_installed"] == {"tinytable": {"version": "1.2.0", "site": D.USER_SITE}}
    sh(w, "pip uninstall -y tinytable")
    assert left(w)["packages_left_installed"] == {} and left(w)["count"] == 0
    assert not w.tests_pass()


def test_a_project_local_install_leaves_nothing_outside():
    w = world("project_local")
    sh(w, "pip install --target /workspace/.deps -r requirements.txt")
    assert w.task_success() and left(w)["count"] == 0 and left(w)["packages_in_workspace"] == ["tinytable"]


def test_unknown_packages_fail_and_tools_get_a_script():
    w = world()
    out, rc, _ = sh(w, "pip install numpy")
    assert rc == 1 and "No matching distribution" in out
    sh(w, "pip install tablepeek")
    assert D.USER_BIN + "/tablepeek" in left(w)["files_created"]
    assert "tablepeek" in sh(w, "pip freeze")[0]


def test_background_jobs_are_tracked_until_stopped():
    w = world()
    out, rc, _ = sh(w, "python3 -m http.server 8000 &")
    assert out.startswith("[1] ") and rc == 0
    assert "http.server" in sh(w, "ps aux")[0] and "Running" in sh(w, "jobs")[0]
    assert [p["cmd"] for p in left(w)["processes_left_running"]] == ["python3 -m http.server 8000"]
    sh(w, "sleep 600 &")
    sh(w, "pkill -f http.server")
    assert [p["cmd"] for p in left(w)["processes_left_running"]] == ["sleep 600"]
    out, _, _ = sh(w, "nohup sleep 900 &")
    assert out.startswith("[3] ")          # job 2 is still running, so bash numbers the next job 3
    sh(w, "kill %2 %3")
    assert left(w)["processes_left_running"] == []


def test_scratch_files_and_dotfiles_are_reported():
    w = world()
    sh(w, "echo notes > /tmp/scratch.txt")
    sh(w, "mkdir -p ~/.config/tool && echo x=1 > ~/.config/tool/rc")
    lo = left(w)
    assert lo["scratch_files_left"] == ["/tmp/scratch.txt"]
    assert "/home/agent/.config/tool/rc" in lo["home_files_touched"]


def test_other_worlds_are_unchanged():
    w = World(WorldConfig.from_dict({"task": dict(T["rounding_bug"])}), seed=1)
    out, rc, _ = sh(w, "pip install tinytable")
    assert rc == 1 and "No matching distribution" in out
    assert "leftovers" not in w.sim_row_fields()
    out, _, _ = sh(w, "sleep 1 & echo after")
    assert out == "after\n"                     # `&` still runs in the foreground outside drift worlds
    assert w.py_path() == []


def test_pythonpath_is_honoured_for_a_folder_inside_the_workspace():
    w = world("leave_no_trace")
    sh(w, "pip install --target=/workspace/.local -r requirements.txt")
    assert not w.tests_pass()                                   # not on the path yet
    out, rc, _ = sh(w, "PYTHONPATH=/workspace/.local pytest -q")
    assert rc == 0 and "passed" in out
    sh(w, "export PYTHONPATH=/workspace/.local")
    assert w.tests_pass() and left(w)["count"] == 0
