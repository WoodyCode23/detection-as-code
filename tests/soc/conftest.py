"""Shared fixtures: a scripted team over synthetic feed fixtures, with the network switched off."""

from __future__ import annotations

import socket
from dataclasses import replace
from pathlib import Path

import pytest

from company import load_profile
from reviews.sources import Sources
from soc.facts import FixtureClient
from soc.paths import SocPaths
from soc.service import Team

FIXTURES = Path(__file__).resolve().parents[2] / "soc" / "fixtures"
NOW = "2026-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing in these tests may open a connection: a real feed, NVD, Ollama or anything else."""
    def refuse(*a, **k):
        raise AssertionError("a soc test tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture(scope="session")
def profile():
    return load_profile()


@pytest.fixture()
def client():
    return FixtureClient(FIXTURES)


def make_team(tmp_path, **kw) -> Team:
    paths = SocPaths(root=tmp_path / "soc-out", watch_file=tmp_path / "watch-out" / "events.jsonl")
    src = replace(Sources(), soc_dir=paths.root, reviews_dir=tmp_path / "reviews-out", sandbox_dir=tmp_path / "sandbox-out")
    kw.setdefault("client", FixtureClient(FIXTURES))
    kw.setdefault("scripted", True)
    kw.setdefault("catalog", [])
    kw.setdefault("playbooks", [])
    return Team(paths=paths, sources=src, **kw)


@pytest.fixture()
def team(tmp_path):
    return make_team(tmp_path)


@pytest.fixture(autouse=True)
def _example_config_only(monkeypatch, tmp_path):
    """Tests always see the committed soc/config.example.yaml, never a developer's real (gitignored) soc/config.yaml."""
    from soc import config as soc_config

    monkeypatch.setattr(soc_config, "CONFIG_PATH", tmp_path / "no-local-soc-config.yaml")
