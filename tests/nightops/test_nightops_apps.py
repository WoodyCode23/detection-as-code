"""Away mode's app handling with a mocked desktop: the never-close list, polite closing, remembering, relaunch rules.

No real window is ever closed and no real program is ever started: Win32 is replaced by FakeWin or by a fake user32."""

from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

from nightops import api, safety
from nightops.apps import WM_CLOSE, Win32
from nightops.procs import LaunchRejected, Launcher
from nightops_fakes import FakeWin, Machine, make_manager, write_allowlist

APP = "C:\\Apps\\browser.exe"
EDITOR = "C:\\Apps\\editor.exe"
ROOTS = ["C:\\dev\\repo", "C:\\dev\\repo\\.venv"]


def norm(*paths):
    return {safety.norm_exe(p) for p in paths}


# -- the never-close list --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("exe,args", [
    ("C:\\Windows\\explorer.exe", []), ("C:\\Windows\\System32\\dwm.exe", []), ("C:\\Windows\\System32\\csrss.exe", []),
    ("C:\\Windows\\System32\\winlogon.exe", []), ("C:\\Windows\\System32\\services.exe", []), ("C:\\Windows\\System32\\svchost.exe", []),
    ("C:\\Windows\\System32\\lsass.exe", []), ("C:\\ProgramData\\Microsoft\\Windows Defender\\MsMpEng.exe", []),
    ("C:\\Users\\x\\AppData\\Local\\Programs\\Ollama\\ollama.exe", []), ("C:\\Users\\x\\AppData\\Local\\Programs\\Ollama\\ollama app.exe", []),
    ("C:\\Program Files\\Tailscale\\tailscale-ipn.exe", []), ("C:\\Program Files\\Tailscale\\tailscaled.exe", []),
    ("C:\\Program Files\\nodejs\\node.exe", ["claude"]), ("C:\\Users\\x\\.local\\bin\\claude.exe", []),
    ("C:\\Program Files\\WindowsApps\\Microsoft.WindowsTerminal\\WindowsTerminal.exe", []),
    ("C:\\Python\\pythonw.exe", ["-m", "switchboard"]), ("C:\\Python\\python.exe", ["C:\\x\\switchboard\\main.py"]),
    ("C:\\dev\\repo\\tool.exe", []), ("C:\\dev\\repo\\.venv\\Scripts\\python.exe", []),
])
def test_never_close_list_covers(exe, args):
    assert safety.protected_reason(exe, args, ROOTS)


def test_a_browser_showing_switchboard_is_never_closed():
    assert safety.protected_reason("C:\\Program Files\\Chrome\\chrome.exe", ["--app=http://127.0.0.1:8770"], ROOTS)
    win = FakeWin()
    h1 = win.add(1, "C:\\Apps\\other.exe", title="My Switchboard page")
    h2 = win.add(2, APP, title="Browser", args=["--app=http://127.0.0.1:8770"])
    h3 = win.add(3, EDITOR, title="Editor")
    rep = make_manager(win, roots=ROOTS).close_allowed(norm("C:\\Apps\\other.exe", APP, EDITOR))
    assert win.posted == [h3] and {r["name"] for r in rep.refused} == {"other", "browser"} and h1 and h2


def test_ordinary_apps_are_not_protected():
    assert safety.protected_reason(APP, ["--profile", "x"], ROOTS) == ""
    assert safety.protected_reason("C:\\Program Files\\Editor\\editor.exe", [], ROOTS) == ""


def test_the_allowlist_refuses_protected_and_interpreters_and_bad_paths():
    for bad in ("C:\\Windows\\explorer.exe", "C:\\dev\\repo\\x.exe", "C:\\Windows\\System32\\cmd.exe", "C:\\Python\\python.exe",
                "notepad.exe", "C:\\Apps\\x.txt", "..\\x.exe", "C:\\a\\..\\b.exe", 5):
        assert safety.allow_problem(bad, ROOTS), bad
    assert safety.allow_problem(APP, ROOTS) == ""


def test_the_never_close_list_beats_the_allowlist_at_close_time():
    """Every one of these is ticked in the allowlist file and running with a window. None is touched."""
    win = FakeWin()
    ticked = {
        "explorer": win.add(1, "C:\\Windows\\explorer.exe"), "claude": win.add(2, "C:\\Users\\x\\claude.exe"),
        "node": win.add(3, "C:\\Program Files\\nodejs\\node.exe"), "ollama": win.add(4, "C:\\Apps\\ollama app.exe"),
        "tailscale": win.add(5, "C:\\Apps\\tailscale-ipn.exe"), "repo": win.add(6, "C:\\dev\\repo\\thing.exe"),
        "switchboard": win.add(7, "C:\\Python\\pythonw.exe", args=["-m", "switchboard"]),
        "other user": win.add(8, "C:\\Apps\\theirs.exe", user="S-1-5-21-999-999-999-1002"),
        "system": win.add(9, "C:\\Apps\\sys.exe", user="S-1-5-18"), "other session": win.add(10, "C:\\Apps\\remote.exe", session=3),
        "parent": win.add(11, "C:\\Apps\\host.exe"), "ok": win.add(20, APP),
    }
    win.parents = {11}
    allow = norm(*[p.exe for p in win.procs.values()])
    mgr = make_manager(win, roots=ROOTS)
    rep = mgr.close_allowed(allow)
    assert win.posted == [ticked["ok"]]
    assert {r["name"] for r in rep.refused} == {"explorer", "claude", "node", "ollama app", "tailscale-ipn", "thing", "pythonw", "theirs", "sys", "remote", "host"}
    assert [c["name"] for c in rep.closed] == ["browser"]


def test_an_unreadable_owner_is_never_touched():
    win = FakeWin()
    win.add(1, APP, user="")                       # the token could not be read
    rep = make_manager(win, roots=ROOTS).close_allowed(norm(APP))
    assert win.posted == [] and rep.refused and not rep.closed


# -- polite closing ----------------------------------------------------------------------------------------------------------

def test_polite_close_success_remembers_exactly_what_closed():
    win = FakeWin()
    h1 = win.add(10, APP, title="Browser", args=["--profile", "work", "C:\\Docs\\a b.html"], cwd="C:\\Apps\\work")
    win.add(11, EDITOR, title="Editor")            # open but not ticked: untouched
    seen = []
    rep = make_manager(win, roots=ROOTS).close_allowed(norm(APP), on_record=lambda r: seen.append((list(win.posted), list(r.remembered))))
    assert win.posted == [h1] and 11 in win.procs and 10 not in win.procs
    assert [c["name"] for c in rep.closed] == ["browser"] and not rep.still_running
    (e,) = rep.remembered
    assert e["exe"] == APP and e["args"] == ["--profile", "work", "C:\\Docs\\a b.html"] and e["cwd"] == "C:\\Apps\\work" and e["closed_at"]
    assert seen == [([], rep.remembered)]           # recorded BEFORE the first window was asked to close


def test_close_timeout_leaves_the_app_running_and_does_not_remember_it():
    win = FakeWin()
    win.add(10, APP)
    win.ignore.add(10)                              # it asked to save and never exits
    mgr = make_manager(win, roots=ROOTS, close_timeout_s=20)
    rep = mgr.close_allowed(norm(APP))
    assert win.posted == [1010] and 10 in win.procs
    assert rep.still_running == [{"name": "browser", "exe": APP, "reason": "still running (did not close)"}]
    assert rep.closed == [] and rep.remembered == []


def test_one_window_closing_slowly_is_waited_for_within_the_timeout():
    win = FakeWin()
    win.add(10, APP)
    win.ignore.add(10)
    calls = {"n": 0}
    real_alive = win.alive

    def alive(pid, token):
        calls["n"] += 1
        if calls["n"] == 4:
            win.procs.pop(pid, None)                # exits on the fourth look (about two seconds in)
        return real_alive(pid, token)
    win.alive = alive
    rep = make_manager(win, roots=ROOTS, close_timeout_s=20).close_allowed(norm(APP))
    assert [c["name"] for c in rep.closed] == ["browser"] and not rep.still_running


def test_nothing_is_closed_while_the_session_is_locked_or_another_user_is_active():
    for lock, ours in ((True, True), (False, False)):
        win = FakeWin()
        win.add(10, APP)
        win.locked, win.ours_active = lock, ours
        rep = make_manager(win, roots=ROOTS).close_allowed(norm(APP))
        assert win.posted == [] and "not closed" in rep.note
    win.locked, win.ours_active = True, True
    assert make_manager(win, roots=ROOTS, allow_when_locked=True).close_allowed(norm(APP)).closed     # unless configured


def test_running_apps_lists_ram_and_flags_protected_ones():
    win = FakeWin()
    win.add(1, APP, title="Browser", rss=300)
    win.add(2, APP, title="Browser 2", rss=200)
    win.add(3, "C:\\Windows\\explorer.exe", title="Files", rss=90)
    win.add(4, "C:\\Windows\\System32\\cmd.exe", title="Prompt")
    rows = {r["name"]: r for r in make_manager(win, roots=ROOTS).running_apps()}
    assert rows["browser"]["ram_mb"] == 500 and rows["browser"]["windows"] == 2 and rows["browser"]["protected"] == ""
    assert rows["explorer"]["protected"] and rows["cmd"]["protected"]


# -- relaunch -------------------------------------------------------------------------------------------------------------------

def launcher_for(tmp_path, allow, machine=None):
    m = machine or Machine()
    lau = m.launcher(tmp_path)
    lau.exists = lambda p: True
    lau.set_app_policy(allow, ROOTS)
    return lau, m


def recorded(win, tmp_path, args=("--profile", "work")):
    win.add(10, APP, args=list(args), cwd="C:\\Apps")
    lau, m = launcher_for(tmp_path, [APP])
    mgr = make_manager(win, lau, roots=ROOTS)
    return mgr, mgr.close_allowed(norm(APP)).remembered, m


def test_relaunch_uses_the_argv_template_without_a_shell(tmp_path):
    mgr, remembered, m = recorded(FakeWin(), tmp_path)
    rep = mgr.relaunch(remembered, norm(APP))
    assert [r["name"] for r in rep.relaunched] == ["browser"] and not rep.failed and not rep.refused
    (p,) = m.popens
    assert p.argv == [APP, "--profile", "work"] and p.kw["shell"] is False and p.kw["stdin"] is not None
    assert len(m.popens) == 1                           # one attempt


def test_relaunch_refuses_an_app_no_longer_on_the_allowlist(tmp_path):
    mgr, remembered, m = recorded(FakeWin(), tmp_path)
    rep = mgr.relaunch(remembered, norm(EDITOR))
    assert m.popens == [] and rep.refused[0]["reason"] == "no longer on the allowlist"


def test_relaunch_refuses_tampered_entries(tmp_path):
    mgr, remembered, m = recorded(FakeWin(), tmp_path)
    good = remembered[0]
    cases = {
        "other exe": {**good, "exe": "C:\\Evil\\payload.exe"},
        "other args": {**good, "args": ["--profile", "work", "--run", "calc"]},
        "other cwd": {**good, "cwd": "C:\\Elsewhere"},
        "no digest": {k: v for k, v in good.items() if k != "digest"},
        "args not a list": {**good, "args": "--x"},
        "arg too long": {**good, "args": ["x" * 5000]},
        "nul in arg": {**good, "args": ["a\x00b"]},
        "relative exe": {**good, "exe": "browser.exe"},
        "not a dict": "C:\\Apps\\browser.exe",
    }
    for label, entry in cases.items():
        rep = mgr.relaunch([entry], norm(APP, "C:\\Evil\\payload.exe"))
        assert rep.refused and not rep.relaunched, label
    assert m.popens == []


def test_relaunch_refuses_protected_even_if_the_entry_is_genuine(tmp_path):
    mgr, _, m = recorded(FakeWin(), tmp_path)
    exe = "C:\\Windows\\explorer.exe"
    e = {"exe": exe, "name": "explorer", "args": [], "cwd": "", "closed_at": "t", "args_known": True,
         "digest": safety.entry_digest(exe, [], "", "t")}
    rep = mgr.relaunch([e], norm(exe))
    assert rep.refused and m.popens == []


def test_relaunch_records_a_failed_attempt_once(tmp_path):
    win = FakeWin()
    win.add(10, APP)
    m = Machine()

    def boom(argv, **kw):
        m.attempts = getattr(m, "attempts", 0) + 1
        raise OSError("access denied")
    lau, _ = launcher_for(tmp_path, [APP], m)
    lau._popen = boom
    mgr = make_manager(win, lau, roots=ROOTS)
    remembered = mgr.close_allowed(norm(APP)).remembered
    rep = mgr.relaunch(remembered, norm(APP))
    assert m.attempts == 1 and rep.failed[0]["name"] == "browser" and "access denied" in rep.failed[0]["reason"]


def test_relaunch_waits_while_locked_and_launches_nothing(tmp_path):
    win = FakeWin()
    mgr, remembered, m = recorded(win, tmp_path)
    win.locked = True
    rep = mgr.relaunch(remembered, norm(APP))
    assert rep.deferred and m.popens == [] and not rep.relaunched


def test_args_unreadable_falls_back_to_the_exe_with_no_arguments(tmp_path):
    win = FakeWin()
    win.add(10, APP, args_known=False)
    lau, m = launcher_for(tmp_path, [APP])
    mgr = make_manager(win, lau, roots=ROOTS)
    (e,) = mgr.close_allowed(norm(APP)).remembered
    assert e["args"] == [] and e["args_known"] is False
    mgr.relaunch([e], norm(APP))
    assert m.popens[0].argv == [APP]


# -- the launcher template ---------------------------------------------------------------------------------------------------------

def test_launcher_runs_only_allowlisted_app_templates(tmp_path):
    lau = Machine().launcher(tmp_path)
    for argv in ([APP], [APP, "--x"], ["C:\\Windows\\System32\\cmd.exe", "/c", "calc"], ["calc.exe"], [APP + ".bat"]):
        with pytest.raises(LaunchRejected):
            lau.check(argv)                              # nothing allowlisted yet
    lau.set_app_policy([APP, "C:\\Windows\\explorer.exe", "C:\\Windows\\System32\\cmd.exe"], ROOTS)
    lau.check([APP, "--profile", "x"])
    for argv in ([APP, 5], ["C:\\Windows\\explorer.exe"], ["C:\\Windows\\System32\\cmd.exe", "/c", "calc"], [APP, "a\x00b"], [APP] + ["x"] * 100):
        with pytest.raises((LaunchRejected, TypeError)):
            lau.check(argv)
    with pytest.raises(LaunchRejected):
        lau.start_app("C:\\Evil\\x.exe", [])
    assert lau.popens_made if hasattr(lau, "popens_made") else True


def test_worker_templates_still_exact(tmp_path):
    lau = Machine().launcher(tmp_path)
    lau.check([lau.python, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--spare"])
    for bad in ([lau.python, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--spare", "--x"],
                [lau.python, "-m", "sandbox", "worker", "--name", "nope", "--follow", "--spare"],
                [lau.python, "-m", "sandbox", "worker", "--name", "desktop", "--spare"]):
        with pytest.raises(LaunchRejected):
            lau.check(bad)


# -- the real Win32 wrapper, with a fake user32 --------------------------------------------------------------------------------------

class FakeUser32:
    """Only these functions exist. Anything else (TerminateProcess is not a user32 function, but also SendMessage, DestroyWindow...)
    raises, so a call outside the expected set fails the test."""

    def __init__(self, windows):
        self.windows, self.posts = windows, []

    def EnumWindows(self, cb, lparam):  # noqa: N802
        for hwnd in self.windows:
            cb(hwnd, 0)
        return 1

    def IsWindowVisible(self, hwnd):  # noqa: N802
        return self.windows[hwnd]["visible"]

    def GetWindow(self, hwnd, cmd):  # noqa: N802
        return self.windows[hwnd]["owner"]

    def GetWindowLongW(self, hwnd, idx):  # noqa: N802
        return self.windows[hwnd]["style"]

    def GetWindowTextLengthW(self, hwnd):  # noqa: N802
        return len(self.windows[hwnd]["title"])

    def GetWindowTextW(self, hwnd, buf, n):  # noqa: N802
        buf.value = self.windows[hwnd]["title"]
        return len(buf.value)

    def GetWindowThreadProcessId(self, hwnd, ref):  # noqa: N802
        ref._obj.value = self.windows[hwnd]["pid"]
        return 1

    def PostMessageW(self, hwnd, msg, wparam, lparam):  # noqa: N802
        self.posts.append((hwnd, msg, wparam, lparam))
        return 1


def win_row(pid, title, visible=True, owner=0, style=0):
    return {"pid": pid, "title": title, "visible": visible, "owner": owner, "style": style}


def test_win32_enumerates_only_real_top_level_app_windows():
    u = FakeUser32({101: win_row(5, "Main window"), 102: win_row(5, "Hidden", visible=False), 103: win_row(6, "Dialog", owner=101),
                    104: win_row(7, "Tool", style=0x80), 105: win_row(8, ""), 106: win_row(9, "Other app")})
    got = Win32(user32=u).windows()
    assert [(w.hwnd, w.pid, w.title) for w in got] == [(101, 5, "Main window"), (106, 9, "Other app")]


def test_win32_close_posts_wm_close_and_nothing_else():
    u = FakeUser32({101: win_row(5, "Main window")})
    assert Win32(user32=u).post_close(101) is True
    assert u.posts == [(101, WM_CLOSE, 0, 0)] and WM_CLOSE == 0x0010
    assert not hasattr(Win32, "terminate") and not hasattr(Win32, "kill")


def test_win32_session_state_from_input_desktop():
    class U:
        def __init__(self, d):
            self.d, self.closed = d, []

        def OpenInputDesktop(self, *a):  # noqa: N802
            return self.d

        def CloseDesktop(self, d):  # noqa: N802
            self.closed.append(d)

    k = SimpleNamespace(WTSGetActiveConsoleSessionId=lambda: 1, ProcessIdToSessionId=lambda pid, ref: setattr(ref._obj, "value", 1) or 1)
    unlocked = Win32(user32=U(77), kernel32=k).session_state()
    locked = Win32(user32=U(0), kernel32=k).session_state()
    other = Win32(user32=U(77), kernel32=SimpleNamespace(WTSGetActiveConsoleSessionId=lambda: 2, ProcessIdToSessionId=k.ProcessIdToSessionId)).session_state()
    assert unlocked == {"locked": False, "ours_active": True} and locked["locked"] and other["ours_active"] is False
    assert ctypes  # imported for the byref plumbing above


# -- the allowlist file and the console-facing API ----------------------------------------------------------------------------------------

def test_apps_file_roundtrip_and_never_close_refusal(tmp_path):
    path = tmp_path / "apps.yaml"
    assert api.read_apps(path) == [] and api.allowed_exes(path) == set()
    api.save_apps([APP, APP, EDITOR], path)
    assert [a["exe"] for a in api.read_apps(path)] == [APP, EDITOR] and api.allowed_exes(path) == norm(APP, EDITOR)
    for bad in ("C:\\Windows\\explorer.exe", "C:\\Windows\\System32\\cmd.exe", "x.exe", 5):
        with pytest.raises(api.RequestError):
            api.save_apps([APP, bad], path)
    assert [a["exe"] for a in api.read_apps(path)] == [APP, EDITOR]     # a refused save changes nothing
    with pytest.raises(api.RequestError):
        api.save_apps("not a list", path)
    with pytest.raises(api.RequestError):
        api.save_apps([f"C:\\Apps\\a{i}.exe" for i in range(101)], path)


def test_a_hand_edited_apps_file_cannot_put_the_never_close_list_back_in(tmp_path):
    path = write_allowlist(tmp_path / "apps.yaml", ["C:\\Windows\\explorer.exe", "C:\\Windows\\System32\\cmd.exe", APP, "junk"])
    assert api.allowed_exes(path) == norm(APP)


def test_running_apps_file_is_read_with_a_staleness_flag(tmp_path):
    out = tmp_path / "o"
    assert api.running_apps(out=out)["stale"] is True
    api.write_running_apps([{"exe": APP, "name": "browser", "title": "B", "ram_mb": 12.5, "windows": 1, "protected": ""},
                            {"exe": "relative.exe", "name": "bad"}], out=out, now=1000.0)
    r = api.running_apps(out=out, now=1030.0)
    assert [a["name"] for a in r["apps"]] == ["browser"] and r["stale"] is False and r["age_s"] == 30
    assert api.running_apps(out=out, now=1500.0)["stale"] is True
