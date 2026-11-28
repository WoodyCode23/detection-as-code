import re
import subprocess
from pathlib import Path

import pytest
import yaml

from intel import model
from intel.cli import main

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "intel" / "stack"


def test_example_files_load_and_are_generic():
    assets = model.load_stack(STACK / "stack.example.yaml")
    vendors = model.load_vendors(STACK / "vendors.example.yaml")
    assert len(assets) >= 3 and {v.status for v in vendors} == {"new", "current", "watched", "past"}
    kinds = {sw.ecosystem for a in assets for sw in a.software}
    assert "npm" in kinds
    past = next(v for v in vendors if v.status == "past")
    assert past.until is not None


def test_examples_name_none_of_the_excluded_vendors():
    # built from fragments so this file does not itself contain the words
    banned = re.compile("|".join(["cis" + "co", "vee" + "am", "microsoft " + "365", "m3" + "65", "office " + "365"]), re.I)
    for f in list(STACK.glob("*.example.yaml")) + [REPO / "docs" / "intel.md"]:
        if f.exists():
            assert not banned.search(f.read_text(encoding="utf-8")), f.name


def test_validation_reports_every_problem_at_once():
    bad = {"assets": [
        {"name": "a", "exposure": "cloud", "criticality": 9, "software": [{"product": "x", "cpe": "nope"}, {"vendor": "v"}]},
        {"name": "a"},
        {"software": []},
    ]}
    with pytest.raises(model.ModelError) as exc:
        model.parse_stack(bad)
    msg = " | ".join(exc.value.problems)
    for needle in ("exposure must be one of", "criticality must be", "not a CPE 2.3", "needs a product", "duplicate asset", "needs a name"):
        assert needle in msg


def test_vendor_validation():
    with pytest.raises(model.ModelError) as exc:
        model.parse_vendors({"vendors": [{"name": "X", "status": "past"}, {"name": "Y", "status": "retired"}, {"name": "Z", "since": "yesterday"}]})
    msg = " | ".join(exc.value.problems)
    assert "needs an until date" in msg and "status must be one of" in msg and "bad date" in msg


def test_ecosystem_and_package_go_together():
    with pytest.raises(model.ModelError):
        model.parse_stack({"assets": [{"name": "a", "software": [{"product": "p", "ecosystem": "npm"}]}]})


def test_yaml_is_loaded_safely(tmp_path):
    f = tmp_path / "s.yaml"
    f.write_text("assets: !!python/object/apply:os.system ['echo hi']\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        model.load_stack(f)


def test_resolve_prefers_real_then_example(tmp_path, monkeypatch):
    monkeypatch.setattr(model, "STACK_DIR", tmp_path)
    (tmp_path / "stack.example.yaml").write_text("assets: []", encoding="utf-8")
    p, real = model.resolve(None, "stack.yaml", "stack.example.yaml")
    assert p.name == "stack.example.yaml" and real is False
    (tmp_path / "stack.yaml").write_text("assets: []", encoding="utf-8")
    p, real = model.resolve(None, "stack.yaml", "stack.example.yaml")
    assert p.name == "stack.yaml" and real is True
    p, real = model.resolve(str(tmp_path / "x.yaml"), "stack.yaml", "stack.example.yaml")
    assert p.name == "x.yaml" and real is True


def test_cli_prints_which_file_it_used(capsys):
    assert main(["check", "--stack", str(STACK / "stack.example.yaml"), "--vendors", str(STACK / "vendors.example.yaml")]) == 0
    out = capsys.readouterr().out
    assert "stack.example.yaml" in out and "(example)" in out and "ok:" in out


def test_cli_defaults_to_example_when_no_real_file(capsys, monkeypatch, tmp_path):
    import shutil

    for n in ("stack.example.yaml", "vendors.example.yaml"):
        shutil.copy(STACK / n, tmp_path / n)
    monkeypatch.setattr(model, "STACK_DIR", tmp_path)
    assert main(["check"]) == 0
    assert capsys.readouterr().out.count("(example)") == 2
    (tmp_path / "stack.yaml").write_text("assets: []\n", encoding="utf-8")
    assert main(["check"]) == 0
    assert "REAL, private" in capsys.readouterr().out


# ---- the real stack must never be committed -------------------------------

PROTECTED = [
    "intel/stack/stack.yaml",
    "intel/stack/vendors.yaml",
    "intel/stack/inventory/lab-web01.json",
    "intel-out/report.md",
    "intel-out/VulnerableAssets.csv",
    "intel-out/cache/abc.json",
]
SHIPPED = ["intel/stack/stack.example.yaml", "intel/stack/vendors.example.yaml", "intel/aliases.yaml", "intel/sources.yaml"]


@pytest.mark.parametrize("path", PROTECTED)
def test_gitignore_protects_real_stack_and_output(path):
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    r = subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO)
    assert r.returncode == 0, f"{path} is not git-ignored"


@pytest.mark.parametrize("path", SHIPPED)
def test_gitignore_does_not_hide_shipped_files(path):
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    r = subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO)
    assert r.returncode == 1, f"{path} must be committed"


def test_gitignore_lists_the_protected_paths_textually():
    text = (REPO / ".gitignore").read_text(encoding="utf-8")
    for line in ("intel/stack/stack.yaml", "intel/stack/vendors.yaml", "intel/stack/inventory/", "intel-out/"):
        assert line in text.splitlines()
