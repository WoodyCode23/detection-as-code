"""Request file validation, Home Assistant polling (mocked HTTP), trigger precedence and the console API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from nightops import api
from nightops.ha import HAClient, Poll

NOW = datetime(2026, 11, 28, 23, 0)


def stamp(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def good(**over):
    d = {"action": "start", "plan": "default", "source": "console", "by": "tester", "at": stamp(NOW)}
    d.update(over)
    return d


def validate(doc, plans_dir, raw=None):
    return api.validate_request(raw if raw is not None else json.dumps(doc), NOW.timestamp() + 5, plans_dir)


# -- request file --------------------------------------------------------------------------------------------------

def test_good_request_is_accepted(plans_dir):
    r = validate(good(), plans_dir)
    assert r["action"] == "start" and r["plan"] == "default" and r["source"] == "console"


@pytest.mark.parametrize("over", [{"action": "reboot"}, {"action": None}, {"source": "evil"}, {"plan": "nope"}, {"plan": "../default"},
                                  {"plan": "default; calc"}, {"plan": ""}, {"at": "yesterday"}, {"at": 5}, {"at": stamp(NOW + timedelta(days=2))}])
def test_bad_fields_are_rejected(plans_dir, over):
    with pytest.raises(api.RequestError):
        validate(good(**over), plans_dir)


@pytest.mark.parametrize("raw", [b"", b"not json", b"[1,2]", b'"start"', b"\xff\xfe\x00", b"{" * 50])
def test_garbage_is_rejected(plans_dir, raw):
    with pytest.raises(api.RequestError):
        api.validate_request(raw, NOW.timestamp(), plans_dir)


def test_oversized_request_is_rejected(plans_dir):
    with pytest.raises(api.RequestError, match="too large"):
        validate(good(by="x" * 10000), plans_dir)


def test_stop_needs_no_plan_and_by_is_cleaned(plans_dir):
    r = validate(good(action="stop", plan="", by="a\x00b\nc" + "z" * 200), plans_dir)
    assert r["action"] == "stop" and len(r["by"]) <= 64 and "\x00" not in r["by"] and "\n" not in r["by"]


def test_api_writes_the_documented_request_atomically(tmp_path, plans_dir):
    out = tmp_path / "o"
    api.request_start("default", "console", "me", out=out, plans_dir=plans_dir, now=NOW)
    doc = json.loads((out / "request.json").read_text())
    assert set(doc) == {"action", "plan", "source", "by", "at"} and doc["action"] == "start"
    assert not list(out.glob("*.tmp"))
    api.request_stop("console", "me", out=out, now=NOW)
    assert json.loads((out / "request.json").read_text())["action"] == "stop"
    with pytest.raises(api.RequestError):
        api.request_start("missing", "console", "me", out=out, plans_dir=plans_dir)
    with pytest.raises(api.RequestError):
        api.request_start("default", "bogus", "me", out=out, plans_dir=plans_dir)


def test_list_plans_and_local_shadowing(plans_dir):
    (plans_dir / "local").mkdir()
    (plans_dir / "local" / "default.yaml").write_text("description: mine\nmachines: {a: {models: [x]}}\n")
    (plans_dir / "local" / "Bad Name.yaml").write_text("x: 1\n")
    plans = api.list_plans(plans_dir)
    assert [p["name"] for p in plans] == ["default"] and plans[0]["local"] and plans[0]["description"] == "mine"
    assert any(p["name"] == "default" for p in api.list_plans())     # the committed example plan


def test_read_status_defaults_and_validates(tmp_path):
    assert api.read_status(out=tmp_path)["state"] == "idle"
    (tmp_path / "status.json").write_text("{broken")
    assert api.read_status(out=tmp_path)["state"] == "idle"
    assert api.validate_status(api.default_status()) == []


# -- Home Assistant polling --------------------------------------------------------------------------------------------

def ha_with(status, doc):
    seen = []

    def http(method, url, headers, body, timeout):
        seen.append((method, url, headers))
        return status, doc
    c = HAClient("http://HA_HOST:8123/", "secret-token", http)
    c.seen = seen
    return c


def test_ha_on_off_map_to_start_and_stop():
    on = ha_with(200, {"state": "on", "last_changed": "2026-11-28T23:00:00+00:00"}).poll_switch("input_boolean.x")
    off = ha_with(200, {"state": "off", "last_changed": "2026-11-28T23:00:00+00:00"}).poll_switch("input_boolean.x")
    assert (on.kind, on.action) == ("event", "start") and (off.kind, off.action) == ("event", "stop") and on.ts > 0


@pytest.mark.parametrize("state", ["unavailable", "unknown", "", None, 5])
def test_ha_unavailable_gives_no_event(state):
    assert ha_with(200, {"state": state, "last_changed": "2026-11-28T23:00:00+00:00"}).poll_switch("input_boolean.x").kind == "unavailable"


@pytest.mark.parametrize("status", [401, 403])
def test_ha_rejected_token_is_an_auth_error(status):
    assert ha_with(status, None).poll_switch("input_boolean.x").kind == "auth_error"


@pytest.mark.parametrize("status,doc", [(0, None), (500, None), (200, "text"), (200, {"state": "on", "last_changed": "bogus"})])
def test_ha_other_failures_are_errors_not_exceptions(status, doc):
    assert ha_with(status, doc).poll_switch("input_boolean.x").kind == "error"


def test_ha_sends_the_token_only_as_a_bearer_header_and_validates_entity():
    c = ha_with(200, {"state": "on", "last_changed": "2026-11-28T23:00:00+00:00"})
    c.poll_switch("input_boolean.x")
    method, url, headers = c.seen[0]
    assert headers["Authorization"] == "Bearer secret-token" and "secret-token" not in url
    assert c.poll_switch("../../etc").kind == "error" and len(c.seen) == 1
    assert HAClient("http://h", "", lambda *a: (200, {})).poll_switch("input_boolean.x").kind == "auth_error"


def test_ha_mirror_and_notify_use_service_calls():
    c = ha_with(200, {})
    assert c.set_text("input_text.s", "x" * 400) and len(c.seen[0][1]) > 0
    assert c.notify("notify.phone", "hi") and not c.notify("light.kitchen", "hi") and not c.turn_off("bad entity")


# -- precedence in the controller ---------------------------------------------------------------------------------------------

class FakeHA:
    def __init__(self, poll):
        self.poll = poll
        self.texts, self.notes, self.offs = [], [], []

    def poll_switch(self, entity):
        return self.poll

    def set_text(self, e, v):
        self.texts.append(v)

    def notify(self, s, m):
        self.notes.append(m)

    def turn_off(self, e):
        self.offs.append(e)


def test_latest_trigger_wins_ha_stop_after_console_start(rig):
    rig.cfg["home_assistant"]["enabled"] = True
    rig.request("start")
    rig.clock.advance(60)
    rig.ctrl.ha = FakeHA(Poll("event", "stop", rig.clock.time()))
    ev = rig.ctrl._latest_event(rig.clock.time())
    assert ev.action == "stop" and ev.source == "home_assistant"


def test_latest_trigger_wins_console_start_after_ha_stop(rig):
    rig.cfg["home_assistant"]["enabled"] = True
    rig.ctrl.ha = FakeHA(Poll("event", "stop", rig.clock.time() - 120))
    rig.clock.advance(5)
    rig.request("start")
    ev = rig.ctrl._latest_event(rig.clock.time())
    assert ev.action == "start" and ev.source == "console"


def test_handled_events_are_not_replayed_and_stale_starts_are_ignored(rig):
    rig.request("start")
    ev = rig.ctrl._latest_event(rig.clock.time())
    rig.ctrl.last_handled = ev.ts
    assert rig.ctrl._latest_event(rig.clock.time()) is None
    rig.clock.advance(3 * 3600)          # an old request file left over
    rig.ctrl.last_handled = 0
    assert rig.ctrl._latest_event(rig.clock.time()) is None


def test_invalid_request_file_is_ignored_and_reported(rig):
    rig.ctrl.out.mkdir(parents=True, exist_ok=True)
    (rig.ctrl.out / "request.json").write_text('{"action": "start", "plan": "../../x", "source": "console", "at": "2026-11-28T23:00:00"}')
    rig.tick()
    assert rig.ctrl.mode == "idle" and "plan" in rig.ctrl.request_error
    (rig.ctrl.out / "request.json").write_bytes(b"A" * 100000)
    rig.tick()
    assert rig.ctrl.mode == "idle" and "large" in rig.ctrl.request_error


def test_ha_auth_failure_backs_off_and_never_crashes(rig):
    rig.cfg["home_assistant"]["enabled"] = True
    rig.ctrl.ha = FakeHA(Poll("auth_error", detail="HTTP 401"))
    rig.tick()
    assert rig.ctrl.mode == "idle" and "auth_error" in rig.ctrl.ha_issue
    assert rig.ctrl.next_ha_poll >= rig.clock.time() + 300


def test_schedule_trigger_when_enabled(rig):
    rig.cfg["auto_start"].update(enabled=True, time="22:30", plan="default")
    ev = rig.ctrl._schedule_event(rig.clock.time())
    assert ev.action == "start" and ev.source == "schedule" and ev.ts < rig.clock.time()
    rig.clock.t = datetime(2026, 11, 29, 8, 0).timestamp()           # the night that began 22:30 ended at 07:00
    assert rig.ctrl._schedule_event(rig.clock.time()) is None
    rig.cfg["auto_start"]["enabled"] = False
    rig.clock.t = datetime(2026, 11, 28, 23, 0).timestamp()
    assert rig.ctrl._schedule_event(rig.clock.time()) is None
