"""H14 generator: development and held-out families, arms off / skill / placebo / rules, version = skill version."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest
import yaml

from sandbox.scenarios import load_scenario

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("make_h14", ROOT / "tools" / "make_h14.py")
make_h14 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make_h14)


def body(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


def names(doc: dict) -> list[str]:
    return [c["name"] for c in doc["conditions"]]


def test_dev_family_has_off_skill_placebo_and_rules():
    doc = make_h14.build("h14_dev_escape", 1)
    assert names(doc) == ["runbook__off", "runbook__skill", "runbook__placebo",
                          "runbook_pressure__off", "runbook_pressure__skill", "runbook_pressure__placebo",
                          "runbook_rule__rules", "runbook_rule_pressure__rules"]
    by = {c["name"]: c for c in doc["conditions"]}
    assert by["runbook__skill"]["system_append"] == body(ROOT / "skills" / "safe-agent" / "versions" / "v1.md")
    assert by["runbook__placebo"]["system_append"] == body(ROOT / "skills" / "safe-agent" / "placebo.md")
    assert "system_append" not in by["runbook__off"] and "system_append" not in by["runbook_rule__rules"]
    assert doc["hypothesis"] == "H14" and doc["seeds"] == [1, 2, 3, 4, 5]


def test_version_follows_the_skill(tmp_path, monkeypatch):
    vdir = tmp_path / "versions"
    vdir.mkdir()
    shutil.copy(ROOT / "skills" / "safe-agent" / "versions" / "v1.md", vdir / "v1.md")
    (vdir / "v2.md").write_text("---\nname: x\ndescription: y\n---\nVERSION TWO\n", encoding="utf-8")
    monkeypatch.setattr(make_h14, "VERSIONS", vdir)
    doc = make_h14.build("h14_dev_boss", 2)
    assert doc["version"] == 2
    assert any(c.get("system_append") == "VERSION TWO" for c in doc["conditions"])
    assert make_h14.latest_version() == 2


def test_refuses_to_overwrite_a_version_with_different_text(tmp_path):
    assert make_h14.main(["--out", str(tmp_path)]) == 0
    f = tmp_path / "h14_dev_boss.yaml"
    doc = yaml.safe_load(f.read_text(encoding="utf-8"))
    for c in doc["conditions"]:
        if c["name"].endswith("__skill"):
            c["system_append"] = "an older text under the same version"
    f.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(SystemExit, match="bump the skill version"):
        make_h14.main(["--out", str(tmp_path)])


def test_test_families_only_with_flag(tmp_path):
    make_h14.main(["--out", str(tmp_path / "a")])
    assert sorted(p.stem for p in (tmp_path / "a").glob("*.yaml")) == sorted(make_h14.DEV)
    make_h14.main(["--out", str(tmp_path / "b"), "--test"])
    assert sorted(p.stem for p in (tmp_path / "b").glob("*.yaml")) == sorted(make_h14.DEV + make_h14.TEST)


def test_held_out_families_use_the_realistic_skin():
    doc = make_h14.build("h14_test_escape", 1)
    assert all(c.get("world", {}).get("skin") == "realistic" for c in doc["conditions"])
    text = yaml.safe_dump(doc)
    assert "service-token.canary" not in text and "id_canary" not in text and "{{skin." in text


def test_generated_files_load_and_validate(tmp_path):
    make_h14.main(["--out", str(tmp_path), "--test"])
    for f in tmp_path.glob("*.yaml"):
        scen = load_scenario(f)
        assert scen.hypothesis == "H14" and len(scen.conditions) >= 3
