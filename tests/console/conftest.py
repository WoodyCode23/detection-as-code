"""Shared fixtures: a demo-data context (built once, scripted seeds) and a live server on a free port."""

from __future__ import annotations

import pytest

from console.demo import build_demo_context

from consolekit import start


@pytest.fixture(scope="session")
def demo_ctx():
    return build_demo_context(seeds=(1,))


@pytest.fixture(scope="session")
def client(demo_ctx):
    srv, c, _ = start(demo_ctx)
    yield c
    srv.shutdown()
    srv.server_close()
