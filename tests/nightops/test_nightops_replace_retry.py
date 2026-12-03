"""A status write survives Windows refusing the rename for a moment (the controller once stopped on one refusal)."""
import json

import pytest

from nightops import common


def test_a_refused_rename_is_retried_then_succeeds(tmp_path, monkeypatch):
    real = common.os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 4:
            raise PermissionError(5, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(common.os, "replace", flaky)
    monkeypatch.setattr(common.time, "sleep", lambda s: None)
    common.atomic_write_json(tmp_path / "status.json", {"state": "running"})
    assert json.loads((tmp_path / "status.json").read_text())["state"] == "running" and calls["n"] == 4
    assert not list(tmp_path.glob("*.tmp"))


def test_a_rename_that_keeps_failing_still_raises_and_leaves_no_temp_file(tmp_path, monkeypatch):
    def never(src, dst):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(common.os, "replace", never)
    monkeypatch.setattr(common.time, "sleep", lambda s: None)
    with pytest.raises(PermissionError):
        common.atomic_write_json(tmp_path / "status.json", {"state": "running"})
    assert not list(tmp_path.glob("*.tmp"))


def test_other_errors_are_not_retried(tmp_path, monkeypatch):
    calls = {"n": 0}

    def gone(src, dst):
        calls["n"] += 1
        raise FileNotFoundError(2, "missing")

    monkeypatch.setattr(common.os, "replace", gone)
    with pytest.raises(FileNotFoundError):
        common.atomic_write_json(tmp_path / "status.json", {})
    assert calls["n"] == 1
