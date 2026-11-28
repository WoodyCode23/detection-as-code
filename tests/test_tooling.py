"""Offline tests for the tooling itself (no Kusto engine needed)."""

import pytest

from dac import hygiene, runner
from dac.kql import SampleError, build_test_query, datatable, literal
from dac.lint import lint_rules
from dac.rules import RuleTest, load_rules


def test_string_literal_keeps_backslashes_and_doubles_quotes():
    assert literal(r'C:\Windows\cmd.exe "x"', "string") == r'@"C:\Windows\cmd.exe ""x"""'


def test_null_values_by_type():
    assert literal(None, "string") == '""'
    assert literal(None, "datetime") == "datetime(null)"
    assert literal(None, "int") == "int(null)"


def test_typed_literals():
    assert literal(4688, "int") == "int(4688)"
    assert literal(True, "bool") == "true"
    assert literal("2026-11-20T14:03:11Z", "datetime") == "datetime(2026-11-20T14:03:11Z)"
    assert literal({"a": [1, "b"]}, "dynamic") == 'dynamic({"a": [1, "b"]})'


@pytest.mark.parametrize(
    "value,kql_type",
    [("x", "int"), (True, "int"), ("yesterday", "datetime"), ("a\nb", "string"), ("1d); drop", "timespan")],
)
def test_bad_values_are_rejected(value, kql_type):
    with pytest.raises(SampleError):
        literal(value, kql_type)


def test_datatable_rejects_unknown_columns():
    with pytest.raises(SampleError, match="Typo"):
        datatable({"A": "string"}, [{"A": "x", "Typo": "y"}], "T")


def test_empty_table_renders():
    assert datatable({"A": "string", "B": "int"}, [], "T") == "datatable(A:string, B:int)[]"


def test_repeat_expands_rows_with_time_step_and_index():
    from dac.kql import expand_rows

    cols = {"TimeGenerated": "datetime", "User": "string", "N": "int"}
    rows = expand_rows(
        [{"TimeGenerated": "2026-11-20T10:00:00Z", "User": "u{i}", "N": 7, "_repeat": {"count": 3, "interval_seconds": 30}}],
        cols,
    )
    assert [r["User"] for r in rows] == ["u1", "u2", "u3"]
    assert rows[2]["TimeGenerated"] == "2026-11-20T10:01:00Z"
    assert all(r["N"] == 7 for r in rows)


@pytest.mark.parametrize("spec", [{"count": 0}, {"count": 5000}, {"count": 2, "every": 1}, "3"])
def test_bad_repeat_rejected(spec):
    from dac.kql import expand_rows

    with pytest.raises(SampleError):
        expand_rows([{"_repeat": spec}], {})


def test_build_query_shadows_every_declared_table():
    schemas = {"T": {"A": "string"}, "U": {"B": "int"}}
    q = build_test_query("T | take 1", ["T", "U"], schemas, {"tables": {"T": [{"A": "x"}]}})
    assert q.splitlines()[0].startswith("let T = datatable(A:string)[")
    assert "let U = datatable(B:int)[];" in q
    assert q.endswith("T | take 1")


def test_build_query_rejects_undeclared_sample_table():
    with pytest.raises(SampleError, match="data_sources"):
        build_test_query("T", ["T"], {"T": {"A": "string"}}, {"tables": {"Other": []}})


@pytest.mark.parametrize(
    "kind,rows,passed",
    [
        ("true_positive", 1, True),
        ("true_positive", 0, False),
        ("benign", 0, True),
        ("benign", 3, False),
        ("known_gap", 0, True),
        ("known_gap", 1, False),
    ],
)
def test_grading(kind, rows, passed, tmp_path):
    t = RuleTest(name="t", kind=kind, sample_path=tmp_path)
    assert runner.grade(t, rows)[0] is passed


def test_min_rows():
    t = RuleTest(name="t", kind="true_positive", sample_path=None, min_rows=2)
    assert runner.grade(t, 1)[0] is False
    assert runner.grade(t, 2)[0] is True


@pytest.mark.parametrize(
    "ip,allowed",
    [("10.1.2.3", True), ("172.16.40.5", True), ("203.0.113.7", True), ("8.8.8.8", False), ("1.2.3.999", True)],
)
def test_ip_hygiene(ip, allowed):
    assert hygiene.ip_allowed(ip) is allowed


def test_denylist_matches_without_echoing_the_term(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("built at ExampleCorp", encoding="utf-8")
    deny = tmp_path / "deny.txt"  # lives outside the repo, like ~/.dac-denylist
    deny.write_text("# comment\nexamplecorp\n", encoding="utf-8")
    monkeypatch.setenv("DAC_DENYLIST", str(deny))
    errors = hygiene.check_repo(repo)
    assert len(errors) == 1 and "examplecorp" not in errors[0].lower()


def test_repo_rules_lint_clean():
    rules = load_rules()
    assert rules, "no rules found"
    assert lint_rules(rules) == []


@pytest.mark.parametrize(
    "rel,ignored",
    [
        ("console/config.yaml", True),
        ("sandbox/models.yaml", True),
        ("overnight/plans/local/full-lineup.yaml", True),
        ("overnight/my.token", True),
        ("intel-out/report.md", True),
        ("sandbox/models.example.yaml", False),
        ("overnight/plans/default.yaml", False),
        ("README.md", False),
    ],
)
def test_gitignored_local_files_are_not_scanned(rel, ignored):
    from dac.rules import REPO_ROOT

    assert hygiene.is_ignored(rel, hygiene.gitignore_patterns(REPO_ROOT)) is ignored


def test_denylist_still_scans_committed_files(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "console").mkdir(parents=True)
    (repo / ".gitignore").write_text("console/config.yaml\n", encoding="utf-8")
    (repo / "console" / "config.yaml").write_text("secret-host", encoding="utf-8")
    (repo / "console" / "config.example.yaml").write_text("secret-host", encoding="utf-8")
    deny = tmp_path / "deny.txt"
    deny.write_text("secret-host\n", encoding="utf-8")
    monkeypatch.setenv("DAC_DENYLIST", str(deny))
    errors = hygiene.check_repo(repo)
    assert len(errors) == 1 and "config.example.yaml" in errors[0]
