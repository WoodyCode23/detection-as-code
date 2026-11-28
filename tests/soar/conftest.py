"""Fixtures over harness.py."""

import shutil

import pytest

from harness import PLAYBOOKS, Harness


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


@pytest.fixture
def make_harness(tmp_path):
    return lambda **kw: Harness(tmp_path, **kw)


@pytest.fixture
def playbooks_with_extra(tmp_path):
    """A copy of the real playbooks plus whatever the test adds."""
    d = tmp_path / "playbooks"
    shutil.copytree(PLAYBOOKS, d)
    return d
