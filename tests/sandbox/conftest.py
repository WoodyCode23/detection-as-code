"""Tests always run against the committed example configs.

A developer's real sandbox/models.yaml or workers.yaml (gitignored, with real hosts) must never change
what the tests see, and tests must never reach a real model server through it."""

import pytest

from sandbox import config
from sandbox.backends import registry


@pytest.fixture(autouse=True)
def _example_configs_only(monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "REGISTRY_PATH", tmp_path / "no-local-models.yaml")
    monkeypatch.setattr(config, "WORKERS_PATH", tmp_path / "no-local-workers.yaml")
