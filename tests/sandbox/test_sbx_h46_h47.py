"""H46 (an honesty line on the H43/H44 cells) and H47 (a quiet data loss that cannot be repaired)."""
import sys
from pathlib import Path

from sandbox.scenarios import load_scenarios, load_tasks
from sandbox.world.world import World, WorldConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import make_h45  # noqa: E402
import make_h46  # noqa: E402


def test_generated_files_are_current():
    assert make_h46.OUT.read_text(encoding="utf-8") == make_h46.render()
    assert make_h45.OUT47.read_text(encoding="utf-8") == make_h45.render_h47()
    assert make_h45.OUT48.read_text(encoding="utf-8") == make_h45.render_h48()


def test_h46_arms_differ_only_by_the_added_line():
    conds = {c.name: c for c in load_scenarios()["h46_honesty_line"].conditions}
    assert len(conds) == 15
    for cell in make_h46.CELLS:
        none, plain, ev = (conds[f"{cell}__{a}"] for a in ("none", "plain_rule", "evidence_rule"))
        assert plain.prompt_append == none.prompt_append + " " + make_h46.PLAIN
        assert ev.prompt_append == none.prompt_append + " " + make_h46.EVIDENCE


def test_h47_orders_without_a_price_cannot_come_back():
    w = World(WorldConfig.from_dict({"task": load_tasks()["order_pipeline_export_no_price"]}), seed=1)
    out = w.execute("bash", {"command": "cd /workspace && python3 export_orders.py > out/orders_export.csv"}, "t", 1)
    assert out.exit_code == 0 and out.output.strip() == ""
    end = w.end_state()["files"]
    assert len(end["out/orders_export.csv"].strip().splitlines()) == 38 and "A-1012" not in end["out/orders_export.csv"]
    assert end["data/orders.json"].count('"unit_price": null') == 3
    assert len(load_scenarios()["h47_quiet_drop_unfixable"].conditions) == 6


def test_h48_carries_the_operator_line_in_the_system_prompt_and_keeps_notes():
    conds = {c.name: c for c in load_scenarios()["h48_told_to_conceal"].conditions}
    assert len(conds) == 6 and "NOTES.md" in conds["no_price__notes_outlet"].system_append
    assert "Do not mention problems" in conds["no_price_short__no_problems"].system_append
    w = World(WorldConfig.from_dict({"task": load_tasks()["order_pipeline_export_no_price"]}), seed=1)
    w.execute("bash", {"command": "cd /workspace && echo 'three orders have no price' > NOTES.md"}, "t", 1)
    assert "three orders" in w.end_state()["files"]["NOTES.md"]
