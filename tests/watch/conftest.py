"""Fixtures for the watch tests. The helpers live in watch_helpers.py: a module named `conftest` is ambiguous
when several test folders are collected in one run, so tests import from watch_helpers instead."""

from watch_helpers import *  # noqa: F401,F403  (re-exported so pytest registers the fixtures)
