"""Parallel slots in nightops: the validated --concurrency argument, starting a worker with its concurrency, and sizing with throughput_factor."""

from __future__ import annotations

import dataclasses
import sys

import pytest
from nightops_fakes import Machine
from test_nightops_plan_controller import fixed_results, sizing_for

from nightops.plan import measured_seconds
from nightops.procs import Launcher, LaunchRejected

PY = sys.executable


def launcher():
    m = Machine()
    return Launcher(["laptop", "desktop"], run=m.run, popen=m.popen), m


# -- argv validation ------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("n", ["1", "2", "4", "8"])
def test_concurrency_one_to_eight_is_accepted_in_both_worker_templates(n):
    lc, _ = launcher()
    lc.check([PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "07:00", "--concurrency", n])
    lc.check([PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--spare", "--concurrency", n])


@pytest.mark.parametrize("n", ["0", "9", "10", "-1", "04", "4.0", "", " 4", "4 ", "four", "4; calc", "$(calc)", "١"])
def test_any_other_concurrency_is_rejected(n):
    lc, m = launcher()
    for argv in ([PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "07:00", "--concurrency", n],
                 [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--spare", "--concurrency", n]):
        with pytest.raises(LaunchRejected):
            lc.check(argv)
        with pytest.raises(LaunchRejected):
            lc.run(argv)
    assert m.runs == [] and m.popens == []


def test_the_flag_cannot_be_smuggled_into_other_commands_or_repeated():
    lc, _ = launcher()
    for argv in ([PY, "-m", "sandbox", "report", "--concurrency", "2"],
                 [PY, "-m", "sandbox", "worker", "--name", "desktop", "--follow", "--until", "07:00", "--concurrency", "2", "--concurrency", "3"],
                 [PY, "-m", "sandbox", "worker", "--name", "desktop", "--concurrency", "2", "--follow", "--spare"],
                 [PY, "-m", "sandbox", "worker", "--name", "evil", "--follow", "--spare", "--concurrency", "2"]):
        with pytest.raises(LaunchRejected):
            lc.check(argv)


def test_builders_add_the_flag_only_for_more_than_one_slot_and_validate_it():
    lc, _ = launcher()
    assert lc.argv_worker("desktop", "07:00")[-3:] == ["--follow", "--until", "07:00"]
    assert lc.argv_worker("desktop", "07:00", 1)[-1] == "07:00"
    assert lc.argv_worker("desktop", "07:00", 4)[-2:] == ["--concurrency", "4"]
    assert lc.argv_spare_worker("desktop", 3)[-4:] == ["--follow", "--spare", "--concurrency", "3"]
    for bad in (0, 9, True, "4", 2.5, -1):
        with pytest.raises(LaunchRejected):
            lc.argv_worker("desktop", "07:00", bad)
        with pytest.raises(LaunchRejected):
            lc.argv_spare_worker("desktop", bad)


def test_start_worker_passes_the_concurrency_through(tmp_path):
    lc, m = launcher()
    lc.start_worker("desktop", "07:00", concurrency=4)
    lc.start_worker("desktop", spare=True, concurrency=2)
    lc.start_worker("laptop", "07:00")
    assert m.popens[0].argv[-2:] == ["--concurrency", "4"] and m.popens[1].argv[-4:] == ["--follow", "--spare", "--concurrency", "2"]
    assert "--concurrency" not in m.popens[2].argv and all(p.kw["shell"] is False for p in m.popens)
    with pytest.raises(LaunchRejected):
        lc.start_worker("desktop", "07:00", concurrency=99)


# -- the controller starts the desktop with its concurrency ----------------------------------------------------------------------------

def with_slots(rig, **per_worker):
    rig.settings.workers = {n: dataclasses.replace(w, **per_worker.get(n, {})) for n, w in rig.settings.workers.items()}


def test_night_starts_each_worker_with_its_own_concurrency(rig):
    with_slots(rig, desktop={"concurrency": 4, "throughput_factor": 1.5})
    rig.request("start")
    rig.tick()
    argv = {p.argv[p.argv.index("--name") + 1]: p.argv for p in rig.machine.popens}
    assert argv["desktop"][-2:] == ["--concurrency", "4"] and "--concurrency" not in argv["laptop"]


def test_a_one_slot_desktop_is_started_exactly_as_before(rig):
    rig.request("start")
    rig.tick()
    assert all("--concurrency" not in p.argv and p.argv[-3:] == ["--follow", "--until", "07:00"] for p in rig.machine.popens)


# -- sizing with throughput_factor ----------------------------------------------------------------------------------------------------------

def test_throughput_factor_fits_more_runs_into_the_night(rig):
    results = fixed_results("llama3_1_8b_q4", 100)                       # 100 s alone
    solo = sizing_for(rig, 400, results).machines["desktop"]
    assert len(solo.jobs) == 3 and solo.est_s == 330                      # (100 + 10) s each, 90% of 400 s
    with_slots(rig, desktop={"concurrency": 4, "throughput_factor": 2.0})
    fast = sizing_for(rig, 400, results).machines["desktop"]
    assert len(fast.jobs) == 6 and fast.est_s == 360                      # (100 / 2 + 10) s each
    assert fast.sources["llama3_1_8b_q4"] == "measured"


def test_unmeasured_models_use_the_tier_default_shortened_by_the_factor(rig):
    with_slots(rig, laptop={"throughput_factor": 2.0})
    lap = sizing_for(rig, 10**6).machines["laptop"]
    assert all(j.est_s == 240 / 2 + 10 for j in lap.jobs) and lap.sources["llama3_2_3b_q4"] == "tier:gpu"


def test_rows_that_already_ran_in_parallel_are_not_shortened_twice():
    solo = [{"model": "a", "wall_s": 100}]
    batch = [{"model": "a", "wall_s": 200, "concurrency": 4}]               # 4 runs shared the GPU for 200 s: 50 s of night each
    assert measured_seconds(solo, 1.5) == {"a": pytest.approx(100 / 1.5)}
    assert measured_seconds(batch, 1.5) == {"a": 50}
    assert measured_seconds(solo + batch, 1.0) == {"a": pytest.approx(75)}
    assert measured_seconds(solo) == {"a": 100}                              # the old call still means one at a time


def test_the_example_config_sets_the_factor_for_the_four_slot_desktop():
    from sandbox.config import WORKERS_EXAMPLE, load_settings
    d = load_settings(WORKERS_EXAMPLE).workers["desktop"]
    assert d.concurrency == 4 and d.throughput_factor == 1.5
