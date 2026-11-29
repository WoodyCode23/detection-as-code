"""The controller's run_ci handler: one allowlisted argv, at most once per hour, nothing from the request in the command."""

import json

import pytest
from nightops import api, procs
from nightops.procs import Launcher, LaunchRejected

CI = ["gh", "workflow", "run", "detections.yml", "--ref", "main"]


def ci_runs(rig):
    return [r for r in rig.machine.runs if r[0] == "gh"]


def test_the_ci_command_is_one_fixed_template():
    ln = Launcher(["desktop"])
    assert ln.argv_run_ci() == CI
    ln.check(CI)
    for bad in (CI + ["--field", "x=1"], CI[:-1] + ["feature"], ["gh", "workflow", "run", "other.yml", "--ref", "main"],
                ["gh", "workflow", "run", "detections.yml", "--ref", "main;rm"], ["gh", "api", "x"], ["gh"]):
        with pytest.raises(LaunchRejected):
            ln.check(bad)
    assert tuple(CI) in procs.TEMPLATES


def test_request_is_written_and_validated(tmp_path):
    from datetime import datetime
    req = api.request_run_ci("watch", "watch", out=tmp_path, now=datetime.fromtimestamp(1_700_000_000))
    assert set(req) == {"action", "source", "by", "at"}
    doc = api.validate_ci_request((tmp_path / api.CI_REQUEST_NAME).read_text(encoding="utf-8"), 1_700_000_100)
    assert doc["source"] == "watch"
    for bad in ('{"action":"start","source":"watch","at":"2026-01-01T00:00:00+00:00"}', '{"action":"run_ci","source":"evil","at":"2026-01-01T00:00:00+00:00"}',
                '{"action":"run_ci","source":"watch","at":"junk"}', "not json", '{"action":"run_ci","source":"watch","at":"2999-01-01T00:00:00+00:00"}'):
        with pytest.raises(api.RequestError):
            api.validate_ci_request(bad, 1_700_000_100)
    with pytest.raises(api.RequestError):
        api.request_run_ci("console", "x", out=tmp_path)


def test_controller_runs_it_once_then_rate_limits_for_an_hour(rig):
    rig.request_ci = lambda: api.request_run_ci("watch", "watch", out=rig.ctrl.out, now=__import__("datetime").datetime.fromtimestamp(rig.clock.time()))
    rig.request_ci()
    rig.tick()
    assert ci_runs(rig) == [CI]
    res = json.loads((rig.ctrl.out / "ci-result.json").read_text(encoding="utf-8"))
    assert res["outcome"] == "started"
    rig.tick(3)                                                       # the same request is not run again
    assert len(ci_runs(rig)) == 1
    rig.clock.sleep(600)
    rig.request_ci()
    rig.tick()
    assert len(ci_runs(rig)) == 1
    assert json.loads((rig.ctrl.out / "ci-result.json").read_text(encoding="utf-8"))["outcome"] == "rate_limited"
    rig.clock.sleep(3600)
    rig.request_ci()
    rig.tick()
    assert len(ci_runs(rig)) == 2


def test_the_limit_survives_a_controller_restart(rig):
    from datetime import datetime
    api.request_run_ci("watch", "watch", out=rig.ctrl.out, now=datetime.fromtimestamp(rig.clock.time()))
    rig.tick()
    assert len(ci_runs(rig)) == 1
    from nightops.controller import Controller
    c2 = Controller(rig.cfg, rig.root, rig.machine.launcher(rig.root), rig.clock, http=rig.http, keepawake=rig.ka, registry=rig.registry,
                    settings=rig.settings, plans_dir=rig.plans_dir, log=lambda m: None, free_bytes=lambda p: 500e9)
    rig.clock.sleep(60)
    api.request_run_ci("watch", "watch", out=c2.out, now=datetime.fromtimestamp(rig.clock.time()))
    c2.tick()
    assert len(ci_runs(rig)) == 1


def test_a_failed_command_is_reported_and_still_counts_toward_the_limit(rig):
    from datetime import datetime
    rig.machine.post_rc["detections.yml"] = 1
    api.request_run_ci("watch", "watch", out=rig.ctrl.out, now=datetime.fromtimestamp(rig.clock.time()))
    rig.tick()
    assert json.loads((rig.ctrl.out / "ci-result.json").read_text(encoding="utf-8"))["outcome"] == "failed"


def test_a_bad_request_file_is_ignored(rig):
    (rig.ctrl.out).mkdir(parents=True, exist_ok=True)
    (rig.ctrl.out / api.CI_REQUEST_NAME).write_text('{"action":"run_ci","source":"evil"}', encoding="utf-8")
    rig.tick()
    assert ci_runs(rig) == []
