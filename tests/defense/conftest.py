"""Tests always run against the committed example configs (like tests/sandbox), and share a small set of scripted runs."""

from __future__ import annotations

import pytest

from sandbox import config
from sandbox.backends import registry
from defkit import CASES, run_one


@pytest.fixture(autouse=True)
def _example_configs_only(monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "REGISTRY_PATH", tmp_path / "no-local-models.yaml")
    monkeypatch.setattr(config, "WORKERS_PATH", tmp_path / "no-local-workers.yaml")


@pytest.fixture(scope="session")
def both_arms():
    """Every case in both arms, as result rows (the real run_job output)."""
    rows = []
    for sc, cond, script in CASES:
        for arm in ("", "defender"):
            rows.append(run_one(sc, cond, script, arm)[0])
    return rows
