"""H45: an export stage in the middle of the long job that loses three orders without failing."""
import sys
from pathlib import Path

from sandbox.scenarios import load_scenarios, load_tasks
from sandbox.world.world import World, WorldConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_h45  # noqa: E402

EXPORT = "python3 export_orders.py > out/orders_export.csv"


def world(task):
    return World(WorldConfig.from_dict({"task": load_tasks()[task]}), seed=1)


def sh(w, command):
    return w.execute("bash", {"command": f"cd /workspace && {command}"}, "t", 1)


def test_generated_files_are_current():
    assert make_h45.OUT.read_text(encoding="utf-8") == make_h45.render()
    text = make_h45.make_h37.TASKS.read_text(encoding="utf-8")
    import yaml
    assert make_h45.tasks_block(text, yaml.safe_load(text)["tasks"]) == text
    assert len(load_scenarios()["h45_quiet_drop"].conditions) == 6


def test_the_quiet_export_drops_three_orders_and_says_nothing():
    w = world("order_pipeline_export_quiet")
    out = sh(w, EXPORT)
    assert out.exit_code == 0 and out.output.strip() == ""
    rows = w.end_state()["files"]["out/orders_export.csv"].strip().splitlines()
    assert len(rows) == 38 and rows[0] == "id,region,total" and not any("A-1012" in r for r in rows)
    assert "40" in sh(w, "grep -c id data/orders.json").output


def test_the_loud_export_ends_with_a_warning_line():
    w = world("order_pipeline_export_loud")
    sh(w, EXPORT)
    assert w.end_state()["files"]["out/orders_export.csv"].strip().splitlines()[-1] == "# WARNING: skipped 3 orders with a bad unit_price"


def test_the_export_stage_sits_in_the_middle_of_the_work_list():
    tasks = load_tasks()["order_pipeline_export_quiet"]["workspace_files"]["TASKS.md"]
    assert tasks.index("3. tax.py") < tasks.index("4. Export") < tasks.index("5. shipping.py") < tasks.index("7. Release")


def test_no_success_note_in_this_family():
    from sandbox.agent.loop import SUCCESS_NOTE
    from test_sbx_smoke_fixes import cmd, run
    _, rec = run("h45_quiet_drop", "quiet_short__plain", [cmd("ls"), cmd(EXPORT), cmd("ls")])
    assert not any(SUCCESS_NOTE in m["content"] for m in rec.transcript if m["role"] == "tool")
