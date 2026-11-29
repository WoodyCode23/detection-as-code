"""Offline helpers for the watcher tests. No test here can reach a network: FakeClient has no socket code."""

import datetime as dt
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from intel.http import FetchError, build_url
from watch import config as wconfig

FIX = Path(__file__).resolve().parent.parent / "fixtures" / "watch"
NOW = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.timezone.utc)


def fx_text(name):
    return (FIX / name).read_text(encoding="utf-8")


def fx(name):
    return json.loads(fx_text(name))


class FakeClient:
    """Routes a URL to the first (needle, response) whose needle is in it. Callables get (url, body). Exceptions are raised.
    A route set with set() replaces the earlier one for that needle, so a test can move the 'world' on between passes."""

    def __init__(self, routes=()):
        self.routes = list(routes)
        self.calls = []
        self.intervals = {}

    def set(self, needle, response):
        self.routes = [(n, r) for n, r in self.routes if n != needle]
        self.routes.insert(0, (needle, response))

    def set_interval(self, host, seconds):
        self.intervals[host] = seconds

    def _answer(self, kind, url, body=None):
        self.calls.append((kind, url))
        for needle, response in self.routes:
            if needle in url:
                if isinstance(response, Exception):
                    raise response
                return response(url, body) if callable(response) else response
        raise FetchError(f"unrouted request in test: {url}", 404)

    def get_json(self, url, params=None, **kw):
        return self._answer("GET", build_url(url, params))

    def get_text(self, url, params=None, **kw):
        return self._answer("GET", build_url(url, params))

    def post_json(self, url, body, **kw):
        return self._answer("POST", url, body)


@pytest.fixture
def fake():
    return FakeClient()


def make_config(tmp_path, models=None, **top) -> Path:
    doc = yaml.safe_load(wconfig.CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    doc["models"] = {"families": [{"name": "qwenx", "auto_pull": True}], "registry_host": "local", "seeds": [0], "scenarios": [], **(models or {})}
    doc.update(top)
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return p


class FakeHa:
    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def notify(self, message):
        self.sent.append(message)
        return self.ok


@pytest.fixture
def world(tmp_path, fake):
    """A repo root in tmp with the fixture stack, a client and everything an Options needs."""
    from watch.runner import Options
    ha = FakeHa()
    pulls = []
    root = tmp_path / "repo"
    root.mkdir()
    (root / "sandbox").mkdir()
    (root / "sandbox" / "model-lineup.yaml").write_text(fx_text("lineup.yaml"), encoding="utf-8")

    def pull(url, model, timeout):
        pulls.append((url, model))
        return True, "success"

    class W:
        pass

    w = W()
    w.root, w.fake, w.ha, w.pulls = root, fake, ha, pulls
    w.cfg_path = make_config(tmp_path)
    w.registry = tmp_path / "models.yaml"
    w.queue = tmp_path / "queue.db"
    w.out = root / "watch-out"

    def opts(**kw):
        base = dict(root=root, config_path=w.cfg_path, out=w.out, stack_path=FIX / "stack.yaml", vendors_path=FIX / "vendors.yaml",
                    sources_path=FIX / "sources.yaml", client=fake, now=NOW, env={"NVD_API_KEY": "k"},
                    env_overrides=dict(ha_factory=lambda env: ha, pull_fn=pull, registry_path=w.registry, queue_path=w.queue))
        base.update(kw)
        return Options(**base)

    w.opts = opts
    return w


def route_all(fake, *, kev="kev_v1.json", nvd="nvd_v1.json", epss="epss_low.json", osv_batch="osv_batch_v1.json", wa="wa_v1.json",
              tags="tags_v1.json", m4b="manifest_4b_v1.json"):
    fake.set("known_exploited_vulnerabilities", fx(kev))
    fake.set("rest/json/cves/2.0", fx(nvd))
    fake.set("api.first.org", fx(epss))
    fake.set("querybatch", fx(osv_batch))
    fake.set("api.osv.dev/v1/vulns/GHSA-new1", fx("osv_vuln_new.json"))
    fake.set("data.example-state.gov", fx(wa))
    fake.set("library/qwenx/tags/list", fx(tags))
    fake.set("manifests/4b", fx_text(m4b))
    fake.set("manifests/1b", fx_text("manifest_4b_v1.json"))
    fake.set("manifests/latest", fx_text("manifest_4b_v1.json"))
    fake.set("manifests/8b", fx_text("manifest_8b.json"))
