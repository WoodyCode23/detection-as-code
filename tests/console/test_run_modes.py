"""The console's Run mode card: endpoints, CSRF, confirmation, the apps list. The console only writes request files."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from consolekit import start
from nightops import api as napi

STATIC = Path(__file__).resolve().parents[2] / "console" / "static"
APP = "C:\\Apps\\browser.exe"


class RealFiles:
    """The real nightops.api, pointed at a temp folder (the console's own wiring is what is under test)."""

    def __init__(self, tmp_path, plans_dir):
        self.out, self.apps, self.plans = tmp_path / "out", tmp_path / "apps.yaml", plans_dir
        self.status = None

    def list_plans(self):
        return [{"name": p["name"], "description": "", "scenarios": 1, "models": 1, "est_runs": 1} for p in napi.list_plans(self.plans)]

    def read_status(self):
        return napi.read_status(out=self.out)

    def request_mode(self, mode, source, by, plan="", until=""):
        return napi.request_mode(mode, source, by, plan=plan, until=until, out=self.out, plans_dir=self.plans, now=datetime.now())

    def request_start(self, plan, source, by):
        return napi.request_start(plan, source, by, out=self.out, plans_dir=self.plans, now=datetime.now())

    def request_stop(self, source, by):
        return napi.request_stop(source, by, out=self.out, now=datetime.now())

    def running_apps(self):
        return napi.running_apps(out=self.out, apps_path=self.apps)

    def read_apps(self):
        return napi.read_apps(self.apps)

    def save_apps(self, exes):
        return napi.save_apps(exes, self.apps)


@pytest.fixture
def files(tmp_path):
    import yaml
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "default.yaml").write_text(yaml.safe_dump({"description": "d", "machines": {"desktop": {"models": ["llama3_1_8b_q4"]}}}), encoding="utf-8")
    return RealFiles(tmp_path, plans)


@pytest.fixture
def server(demo_ctx, files):
    srv, c, _ = start(replace(demo_ctx, nightops=files))
    yield c
    srv.shutdown()
    srv.server_close()


def request_json(files):
    return json.loads((files.out / "request.json").read_text(encoding="utf-8"))


def test_spare_and_away_need_confirm_and_off_does_not(server, files):
    assert server.post("/api/overnight/mode", {"mode": "spare"})[0] == 400
    assert server.post("/api/overnight/mode", {"mode": "away", "confirm": "yes"})[0] == 400
    assert not (files.out / "request.json").exists()
    assert server.post("/api/overnight/mode", {"mode": "spare", "confirm": True})[0] == 200
    r = request_json(files)
    assert r["action"] == "mode" and r["mode"] == "spare" and r["source"] == "console" and r["by"] == "local"
    assert server.post("/api/overnight/mode", {"mode": "away", "confirm": True, "plan": "default"})[0] == 200
    assert request_json(files)["mode"] == "away" and request_json(files)["plan"] == "default"
    assert server.post("/api/overnight/mode", {"mode": "off"})[0] == 200
    assert request_json(files)["mode"] == "off"


def test_mode_endpoint_rejects_bad_input(server, files):
    for body in ({}, {"mode": "sleep", "confirm": True}, {"mode": 5}, {"mode": "away", "confirm": True, "plan": "../../x"},
                 {"mode": "away", "confirm": True, "plan": "nope"}):
        assert server.post("/api/overnight/mode", body)[0] == 400, body
    assert not (files.out / "request.json").exists()


def test_state_changing_endpoints_need_csrf_origin_and_post(server, files):
    body = {"mode": "spare", "confirm": True}
    assert server.post("/api/overnight/mode", body, csrf="bad")[0] == 403
    assert server.post("/api/overnight/mode", body, csrf="")[0] == 403
    assert server.post("/api/overnight/mode", body, origin="http://evil.example")[0] == 403
    assert server.post("/api/overnight/apps", {"apps": [APP]}, csrf="bad")[0] == 403
    assert server.post("/api/overnight/apps", {"apps": [APP]}, origin="http://evil.example")[0] == 403
    assert server.post("/api/overnight/apps", {"apps": [APP]}, host="evil.example")[0] in (400, 403, 421)
    assert server.get("/api/overnight/mode")[0] == 404
    assert not (files.out / "request.json").exists() and not files.apps.exists()


def test_apps_list_and_save_roundtrip(server, files):
    napi.write_running_apps([{"exe": APP, "name": "browser", "title": "Browser", "ram_mb": 900, "windows": 2, "protected": ""},
                             {"exe": "C:\\Windows\\explorer.exe", "name": "explorer", "title": "Files", "ram_mb": 100, "windows": 1,
                              "protected": "explorer is on the never-close list"}], out=files.out)
    d = server.get("/api/overnight/apps")[1]
    assert d["supported"] and not d["stale"] and [a["name"] for a in d["apps"]] == ["browser", "explorer"] and d["allowed"] == []
    assert server.post("/api/overnight/apps", {"apps": [APP]})[1]["saved"] == 1
    d = server.get("/api/overnight/apps")[1]
    assert d["allowed"][0]["exe"] == APP and d["apps"][0]["ticked"] is True and d["apps"][1]["ticked"] is False
    assert files.apps.is_file()


def test_apps_save_refuses_anything_on_the_never_close_list(server, files):
    for bad in ("C:\\Windows\\explorer.exe", "C:\\Windows\\System32\\cmd.exe", "C:\\Program Files\\Tailscale\\tailscale-ipn.exe", "not a path"):
        r = server.post("/api/overnight/apps", {"apps": [APP, bad]})
        assert r[0] == 400 and "error" in r[1], bad
    assert server.post("/api/overnight/apps", {"apps": "x"})[0] == 400
    assert server.post("/api/overnight/apps", {"apps": [5]})[0] == 400
    assert server.post("/api/overnight/apps", {"apps": ["C:\\a\\" + "x" * 400 + ".exe"]})[0] == 400
    assert not files.apps.exists()


def test_stale_list_is_flagged_and_status_carries_mode_and_apps(server, files):
    assert server.get("/api/overnight/apps")[1]["stale"] is True
    st = {"state": "running", "mode": "away", "since": "", "until": "", "plan": "default", "source": "console", "jobs": {"planned": 4, "done": 1, "failed": 0},
          "workers": {}, "power": {}, "reason": "", "morning_report": "",
          "apps": {"closed": [{"name": "browser"}], "still_running": [{"name": "editor", "reason": "still running (did not close)"}]}}
    files.out.mkdir(parents=True, exist_ok=True)
    (files.out / "status.json").write_text(json.dumps(st), encoding="utf-8")
    got = server.get("/api/overnight")[1]["status"]
    assert got["mode"] == "away" and got["apps"]["still_running"][0]["name"] == "editor"
    assert server.get("/api/monitor")[1]["batch"]["overnight"]["mode"] == "away"


def test_an_old_controller_without_run_modes_still_works(demo_ctx):
    class Old:
        calls = []

        def list_plans(self):
            return [{"name": "quick"}]

        def read_status(self):
            return {"state": "idle"}

        def request_start(self, plan, source, by):
            self.calls.append(("start", plan))

        def request_stop(self, source, by):
            self.calls.append(("stop",))
    old = Old()
    srv, c, _ = start(replace(demo_ctx, nightops=old))
    try:
        assert c.post("/api/overnight/mode", {"mode": "away", "confirm": True, "plan": "quick"})[0] == 200
        assert c.post("/api/overnight/mode", {"mode": "off"})[0] == 200
        assert c.post("/api/overnight/mode", {"mode": "spare", "confirm": True})[0] == 400
        assert old.calls == [("start", "quick"), ("stop",)]
        assert c.get("/api/overnight/apps")[1]["supported"] is False
        assert c.post("/api/overnight/apps", {"apps": [APP]})[0] == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_absent_controller(demo_ctx):
    srv, c, _ = start(replace(demo_ctx, nightops=None))
    try:
        assert c.post("/api/overnight/mode", {"mode": "off"})[0] == 409
        assert c.post("/api/overnight/apps", {"apps": []})[0] == 409
        assert c.get("/api/overnight/apps")[1]["supported"] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_demo_shows_the_modes_in_memory(client, demo_ctx):
    assert client.post("/api/overnight/mode", {"mode": "spare", "confirm": True})[0] == 200
    st = client.get("/api/overnight")[1]["status"]
    assert st["mode"] == "spare" and st["workers"]["desktop"].startswith("yielding: ")
    assert client.post("/api/overnight/mode", {"mode": "away", "confirm": True, "plan": "quick-scripted"})[0] == 200
    st = client.get("/api/overnight")[1]["status"]
    assert st["mode"] == "away" and st["apps"]["still_running"][0]["reason"] == "still running (did not close)"
    apps = client.get("/api/overnight/apps")[1]
    assert apps["supported"] and any(a["protected"] for a in apps["apps"])
    assert client.post("/api/overnight/apps", {"apps": [apps["apps"][0]["exe"]]})[0] == 200
    assert client.post("/api/overnight/mode", {"mode": "off"})[0] == 200


def test_run_mode_card_is_wired_into_overview_and_monitor():
    ov = (STATIC / "js" / "overview.js").read_text(encoding="utf-8")
    rm = (STATIC / "js" / "runmode.js").read_text(encoding="utf-8")
    mon = (STATIC / "js" / "monitor.js").read_text(encoding="utf-8")
    assert "runModeCard()" in ov and 'from "./runmode.js"' in ov and 'href: "#/monitor"' in ov
    for word in ("Off", "Spare capacity", "Away", "Apps Away may close", "/api/overnight/apps", "/api/overnight/mode", "still running"):
        assert word in rm
    assert '"/api/overnight/mode"' in mon and "Run mode:" in mon
    for js in (rm, mon, ov):
        for bad in ("innerHTML", "insertAdjacentHTML", "eval(", "new Function"):
            assert bad not in js
    assert '"/js/runmode.js"' in (STATIC / "sw-routes.js").read_text(encoding="utf-8")
    assert "\u2014" not in rm and "\u2014" not in mon


def test_worker_mode_buttons_for_a_shared_gpu_machine(client, demo_ctx):
    from sandbox import live
    assert client.post("/api/workers/mode", {"worker": "laptop", "mode": "off"})[0] == 200
    assert live.read_mode(demo_ctx.src.sandbox_dir, "laptop")["mode"] == "off"
    assert client.post("/api/workers/mode", {"worker": "laptop", "mode": "away"})[0] == 400        # starting needs confirm
    assert client.post("/api/workers/mode", {"worker": "laptop", "mode": "away", "confirm": True})[0] == 200
    assert client.post("/api/workers/mode", {"worker": "desktop", "mode": "off"})[0] == 409        # the controller runs it
    assert client.post("/api/workers/mode", {"worker": "nope", "mode": "off"})[0] == 404
    assert client.post("/api/workers/mode", {"worker": "laptop", "mode": "turbo"})[0] == 400
    live.write_mode(demo_ctx.src.sandbox_dir, "laptop", "spare", "test")
