"""Shared helpers: fixture loading and a fake HTTP client so no test touches the network."""

import json
import sys
from pathlib import Path

import pytest

# Make `import intel` work even for a bare `pytest` (not `python -m pytest`).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from intel.http import FetchError, build_url

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "intel"


def load_json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeClient:
    """Routes a request to the first (substring, response) pair whose substring is in the URL.

    A response that is an Exception instance is raised. Unrouted requests raise, so a test
    can never silently reach the real network (this class has no socket code at all).
    """

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.intervals = {}

    def set_interval(self, host, seconds):
        self.intervals[host] = seconds

    def _answer(self, kind, url, extra=None):
        self.calls.append((kind, url, extra))
        for needle, response in self.routes:
            if needle in url:
                if isinstance(response, Exception):
                    raise response
                return response(url, extra) if callable(response) else response
        raise FetchError(f"unrouted request in test: {url}", 404)

    def get_json(self, url, params=None, **kw):
        return self._answer("GET", build_url(url, params))

    def get_text(self, url, params=None, **kw):
        return self._answer("GET", build_url(url, params))

    def post_json(self, url, body, **kw):
        return self._answer("POST", url, body)


@pytest.fixture
def fixture_json():
    return load_json


@pytest.fixture
def fixture_text():
    return load_text
