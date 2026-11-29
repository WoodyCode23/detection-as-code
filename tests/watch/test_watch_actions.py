"""Actions: triage, ci, models, notify. Pulls, Home Assistant and the registry are all fakes or temp files."""

import io
import json
import os

import pytest
import yaml
from watch_helpers import FIX, NOW, FakeHa, fx, fx_text, make_config, route_all  # noqa: F401
from intel import model as intel_model
from intel.normalize import load_aliases
from nightops import api as nightops_api
from sandbox.backends import registry as sbx_registry
from sandbox.queue import JobQueue
from watch.actions import Env, ci, models, notify, triage
from watch.config import load_config
from watch.events import Event
from watch.stackmatch import StackIndex
from watch.state import State

EXAMPLE_BYTES = sbx_registry.EXAMPLE_PATH.read_bytes()


@pytest.fixture
def env(tmp_path, fake):
    root = tmp_path / "repo"
    (root / "sandbox").mkdir(parents=True)
    (root / "sandbox" / "model-lineup.yaml").write_text(fx_text("lineup.yaml"), encoding="utf-8")
    index = StackIndex(intel_model.load_stack(FIX / "stack.yaml"), intel_model.load_vendors(FIX / "vendors.yaml"), load_aliases(), NOW.date())
    e = Env(load_config(make_config(tmp_path)), root, root / "watch-out", State(root / "watch-out" / "state.json"), index, fake, load_aliases(), NOW,
            {"stack": "stack.yaml", "stack_kind": "example", "vendors": "vendors.yaml", "vendors_kind": "example"}, FIX / "sources.yaml",
            registry_path=tmp_path / "models.yaml", queue_path=tmp_path / "queue.db")
    e.cfg["models"]["max_pulls_per_run"] = 10
    e.pulls = []
    e.pull_fn = lambda url, model, timeout: (e.pulls.append((url, model)) or True, "success")
    return e


def model_event(tag="8b", size=6.0, kind="model_new", family="qwenx"):
    return Event(kind, f"{family}:{tag}", "info", f"new {family}:{tag}", (), "", {"family": family, "tag": tag, "digest": "", "size_gb": size})


def cve_event(cve="CVE-2026-6001", kind="cve_stack", assets=("web01",)):
    return Event(kind, cve, "critical", "t", assets, "", {"cve": cve})


# -- triage -------------------------------------------------------------------------------------------------------------------
def test_triage_writes_a_report_and_raises_review_items_for_p1_p2(env, fake):
    route_all(fake, kev="kev_v2.json", nvd="nvd_v2.json", epss="epss_high.json")
    r = triage.run([cve_event()], env)
    assert r["outcome"] == "ok" and r["p2"] + r["p1"] == 1 and r["items_created"] == 1
    rep = env.root / r["reports"][0]
    assert rep.parts[-3:-1] == ("intel-out", "watch") or "intel-out/watch/" in r["reports"][0]
    assert (rep / "report.md").is_file() and (rep / "VulnerableAssets.csv").is_file()
    assert not (env.root / "intel-out" / "report.md").exists()              # the weekly report is never overwritten
    from reviews.intel import load_intel_items
    from reviews.sources import Sources
    from reviews.store import ReviewStore
    src = Sources(repo=env.root, reviews_dir=env.reviews_dir)
    items = load_intel_items(src)
    assert [i["id"] for i in items] == ["intel-cve-2026-6001-web01"] and items[0]["type"] == "intel"
    assert "web01 runs Widget Server 2.1" in items[0]["summary"] and "internet-facing" in items[0]["summary"]
    st = ReviewStore(src.reviews_path).for_item("intel-cve-2026-6001-web01")
    assert st["status"] in ("finding", "investigate") and st["comments"][0]["text"] == items[0]["summary"]
    # the same finding again is the same item
    assert triage.run([cve_event()], env)["items_created"] == 0
    assert len(load_intel_items(src)) == 1


def test_review_items_show_up_in_the_reviews_item_list(env, fake):
    route_all(fake, kev="kev_v2.json", nvd="nvd_v2.json", epss="epss_high.json")
    triage.run([cve_event()], env)
    from reviews.intel import load_intel_items
    from reviews.sources import Sources
    from reviews.writeup import build_writeup
    item = load_intel_items(Sources(repo=env.root, reviews_dir=env.reviews_dir))[0]
    assert {"id", "type", "title", "headline", "evidence", "max_rung", "when"} <= set(item)
    assert "web01 runs" in build_writeup(Sources(repo=env.root), item)["markdown"]


def test_triage_ignores_p3_and_findings_outside_the_batch(env, fake):
    route_all(fake, kev="kev_v2.json", nvd="nvd_v2.json", epss="epss_low.json")
    r = triage.run([cve_event("CVE-2099-0001")], env)              # no finding carries this CVE
    assert r["items_created"] == 0 and r["reports"]


def test_triage_vendor_disclosure_makes_an_item_and_a_report(env, fake):
    route_all(fake, wa="wa_v2.json")
    fake.set("known_exploited_vulnerabilities", fx("kev_v1.json"))
    from watch.detectors import disclosures
    from watch.detectors import Context
    ctx = Context(env.cfg, fake, env.index, State(env.root / "s.json"), NOW, sources_path=FIX / "sources.yaml", env={})
    fake.set("data.example-state.gov", fx("wa_v1.json"))
    disclosures.detect(ctx)
    fake.set("data.example-state.gov", fx("wa_v2.json"))
    events = disclosures.detect(ctx)
    r = triage.run(events, env)
    assert r["disclosures"] == 1 and r["items_created"] == 1 and r["reports"][0].endswith("-vendors")
    from reviews.intel import load_intel_items
    from reviews.sources import Sources
    it = load_intel_items(Sources(repo=env.root, reviews_dir=env.reviews_dir))[0]
    assert it["title"].startswith("Disclosure: Acme") and "current vendor" in it["summary"]


def test_triage_summary_text_is_cleaned(env, fake):
    route_all(fake, kev="kev_v2.json", nvd="nvd_v2.json", epss="epss_high.json")
    triage.run([cve_event()], env)
    text = (env.reviews_dir / "intel-items.json").read_text(encoding="utf-8")
    assert "\\u0007" not in text and "\x07" not in text


# -- ci -------------------------------------------------------------------------------------------------------------------------
def test_ci_writes_a_request_with_no_event_data_and_coalesces(env):
    r = ci.run([cve_event()], env)
    assert r["outcome"] == "requested"
    doc = json.loads((env.root / "nightops-out" / "ci-request.json").read_text(encoding="utf-8"))
    assert set(doc) == {"action", "source", "by", "at"} and doc["action"] == "run_ci" and doc["source"] == "watch"
    assert "CVE" not in json.dumps(doc)
    assert ci.run([cve_event()], env)["outcome"] == "coalesced"
    nightops_api.validate_ci_request(json.dumps(doc), NOW.timestamp() + 60)


# -- models ---------------------------------------------------------------------------------------------------------------------
def reg(env):
    return sbx_registry.load_registry(env.registry_path)


def test_pull_within_budget_registers_and_queues_the_grid(env):
    r = models.run([model_event()], env)
    assert r["pulled"] == ["qwenx:8b"] and env.pulls == [("http://127.0.0.1:11434", "qwenx:8b")]
    res = r["models"]["qwenx:8b"]
    assert res["tier"] == "gpu" and res["registry_key"] == "watch_qwenx_8b" and res["jobs_added"] > 0
    m = reg(env).models["watch_qwenx_8b"]
    assert (m.backend, m.model, m.host) == ("ollama", "qwenx:8b", "local")
    assert "llama3_2_3b_q4" in reg(env).models                                # the example's entries are carried over
    assert reg(env).hosts["local"] == "http://127.0.0.1:11434"
    assert sbx_registry.EXAMPLE_PATH.read_bytes() == EXAMPLE_BYTES            # the committed example is never touched
    q = JobQueue(env.queue_path)
    assert q.counts().get("pending") == res["jobs_added"] and {r["model"] for r in q.db.execute("SELECT model FROM jobs")} == {"watch_qwenx_8b"}
    q.close()
    again = models.run([model_event()], env)                                  # idempotent: nothing duplicated
    assert again["models"]["qwenx:8b"]["jobs_added"] == 0


def test_family_not_in_auto_pull_only_notifies(env):
    env.cfg["models"]["families"][0]["auto_pull"] = False
    r = models.run([model_event()], env)["models"]["qwenx:8b"]
    assert r["outcome"] == "notify_only" and env.pulls == [] and not env.registry_path.exists()
    r = models.run([model_event(family="other")], env)["models"]["other:8b"]
    assert r["outcome"] == "notify_only"


def test_over_budget_is_skipped_without_pulling(env):
    r = models.run([model_event(size=26.5)], env)["models"]["qwenx:8b"]      # lineup claims 4 GB of 30
    assert r["outcome"] == "skipped_budget" and env.pulls == []
    env.cfg["models"]["target"] = {"vram_gb": 8, "ram_gb": 16}
    ok = models.run([model_event(size=25.5)], env)["models"]["qwenx:8b"]
    assert ok["outcome"] == "skipped_tier"                                    # fits the budget, not an 8 GB + 16 GB machine


def test_budget_counts_what_the_watcher_already_pulled(env):
    for tag, size in (("a", 7.0), ("b", 7.0), ("c", 7.0)):
        assert models.run([model_event(tag, size)], env)["models"][f"qwenx:{tag}"]["outcome"] == "pulled"
    assert models.run([model_event("d", 7.0)], env)["models"]["qwenx:d"]["outcome"] == "skipped_budget"   # 4 + 21 + 7 > 30


def test_tier_rules():
    assert models.tier_for(6, 8, 32) == "gpu" and models.tier_for(20, 8, 32) == "mixed" and models.tier_for(30, 8, 32) == "ram"
    assert models.tier_for(33, 8, 32) is None
    assert models.tier_for(6, 0, 0) is None


def test_tier_not_allowed_by_config(env):
    env.cfg["models"]["tiers"] = ["gpu"]
    assert models.run([model_event(size=12.0)], env)["models"]["qwenx:8b"]["outcome"] == "skipped_tier"


def test_unknown_size_is_looked_up_in_the_manifest_and_missing_size_is_skipped(env):
    env.manifest_fn = lambda fam, tag: ("sha256:" + "a" * 64, 5.5)
    assert models.run([model_event(size=None)], env)["models"]["qwenx:8b"]["size_gb"] == 5.5
    env.manifest_fn = lambda fam, tag: None
    assert models.run([model_event("9b", size=None)], env)["models"]["qwenx:9b"]["outcome"] == "skipped_unknown_size"


def test_bad_names_never_reach_the_pull(env):
    e = Event("model_new", "x", "info", "t", (), "", {"family": "qwenx", "tag": "8b; rm -rf /", "size_gb": 1})
    assert models.run([e], env)["models"]["x"]["outcome"] == "rejected" and env.pulls == []
    assert models.ollama_pull("http://127.0.0.1:11434", "bad name", 5)[0] is False


def test_failed_pull_raises_and_leaves_no_registry_entry(env):
    env.pull_fn = lambda url, model, timeout: (False, "disk full")
    with pytest.raises(models.ModelActionError):
        models.run([model_event()], env)
    assert not env.registry_path.exists()


def test_pull_limit_defers_the_rest(env):
    env.cfg["models"]["max_pulls_per_run"] = 1
    r = models.run([model_event("a", 2.0), model_event("b", 2.0)], env)
    assert r["models"]["qwenx:a"]["outcome"] == "pulled" and r["models"]["qwenx:b"]["outcome"] == "deferred" and r["retry"]


def test_registry_write_is_atomic_and_refuses_the_example(tmp_path, monkeypatch):
    p = tmp_path / "models.yaml"
    p.write_text("hosts: {a: 'http://X:1'}\nmodels: {}\n", encoding="utf-8")
    before = p.read_bytes()
    def boom(a, b):
        raise OSError("disk")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        models.write_registry_entry(p, sbx_registry.EXAMPLE_PATH, "watch_x", "x:1b", "local", "http://127.0.0.1:11434")
    monkeypatch.undo()
    assert p.read_bytes() == before and [f.name for f in tmp_path.iterdir()] == ["models.yaml"]   # untouched, no temp file left
    with pytest.raises(models.ModelActionError):
        models.write_registry_entry(sbx_registry.EXAMPLE_PATH, sbx_registry.EXAMPLE_PATH, "k", "x:1b", "local", "http://127.0.0.1:11434")
    with pytest.raises(models.ModelActionError):
        models.write_registry_entry(tmp_path / "other.yaml", sbx_registry.EXAMPLE_PATH, "k", "x:1b", "local", "http://127.0.0.1:11434")
    assert models.write_registry_entry(p, sbx_registry.EXAMPLE_PATH, "watch_x", "x:1b", "local", "http://127.0.0.1:11434") is True
    assert models.write_registry_entry(p, sbx_registry.EXAMPLE_PATH, "watch_x", "x:1b", "local", "http://127.0.0.1:11434") is False
    assert yaml.safe_load(p.read_text(encoding="utf-8"))["models"]["watch_x"]["model"] == "x:1b"


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_pull_streams_to_the_local_api_only(monkeypatch):
    seen = {}
    def fake_open(req, timeout=None):
        seen["url"], seen["body"], seen["method"] = req.full_url, json.loads(req.data), req.get_method()
        return FakeResp(b'{"status":"pulling manifest"}\n{"status":"downloading","completed":1}\nnot json\n{"status":"success"}\n')
    monkeypatch.setattr(models.urllib.request, "urlopen", fake_open)
    assert models.ollama_pull("http://127.0.0.1:11434", "qwenx:8b", 30) == (True, "success")
    assert seen == {"url": "http://127.0.0.1:11434/api/pull", "body": {"model": "qwenx:8b", "stream": True}, "method": "POST"}
    monkeypatch.setattr(models.urllib.request, "urlopen", lambda req, timeout=None: FakeResp(b'{"error":"pull model manifest: file does not exist"}\n'))
    ok, msg = models.ollama_pull("http://127.0.0.1:11434", "qwenx:8b", 30)
    assert not ok and "file does not exist" in msg
    monkeypatch.setattr(models.urllib.request, "urlopen", lambda req, timeout=None: FakeResp(b'{"status":"pulling"}\n'))
    assert models.ollama_pull("http://127.0.0.1:11434", "qwenx:8b", 30)[0] is False       # stream ended before success
    def never(req, timeout=None):
        raise AssertionError("a non-local url must not be contacted")
    monkeypatch.setattr(models.urllib.request, "urlopen", never)
    for url in ("http://192.0.2.5:11434", "https://registry.ollama.ai", "http://example.com:11434", "http://127.0.0.1.evil.test:11434"):
        assert models.ollama_pull(url, "qwenx:8b", 30)[0] is False


# -- notify ---------------------------------------------------------------------------------------------------------------------
def test_summary_message_examples():
    evs = [cve_event("CVE-2026-1", "kev_stack"), cve_event("CVE-2026-2", "cve_stack")]
    assert notify.summarize(evs, {"triage": {"outcome": "ok"}}) == "2 stack CVEs (1 in KEV): triage ready"
    assert notify.summarize([cve_event("CVE-2026-2", "cve_stack")], {}) == "1 stack CVE"
    msg = notify.summarize(evs + [model_event()], {"triage": {"outcome": "ok"}, "ci": {"outcome": "requested"}, "pulled": ["qwenx:8b"]})
    assert msg == "2 stack CVEs (1 in KEV), 1 model change: triage ready, CI requested, pulled qwenx:8b"
    assert len(notify.summarize([cve_event(f"CVE-2026-{i}", "cve_stack") for i in range(500)], {})) <= 240


def test_notify_sends_one_message_per_batch_and_logs_every_event(env):
    ha = FakeHa()
    env.ha_factory = lambda e: ha
    evs = [cve_event("CVE-2026-1", "kev_stack"), cve_event("CVE-2026-2", "cve_stack"), model_event()]
    r = notify.run(evs, env, {"triage": {"outcome": "ok"}})
    assert r["outcome"] == "sent" and len(ha.sent) == 1 and ha.sent[0].startswith("2 stack CVEs (1 in KEV)")
    lines = [json.loads(x) for x in (env.out / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3 and all(x["kind"] == "watch" for x in lines) and {x["event"] for x in lines} == {"kev_stack", "cve_stack", "model_new"}


def test_low_severity_batch_is_logged_but_does_not_message(env):
    ha = FakeHa()
    env.ha_factory = lambda e: ha
    r = notify.run([model_event()], env)
    assert r == {"outcome": "logged", "sent": False} and ha.sent == [] and (env.out / "events.jsonl").is_file()


def test_no_ha_configured_still_logs(env):
    env.ha_factory = lambda e: None
    r = notify.run([cve_event()], env)
    assert r["outcome"] == "logged" and (env.out / "events.jsonl").is_file()


def test_ha_failure_is_reported_not_raised(env):
    env.ha_factory = lambda e: FakeHa(ok=False)
    assert notify.run([cve_event()], env)["outcome"] == "send_failed"


def test_default_ha_uses_the_nightops_config_and_token(env, monkeypatch):
    from nightops import config as ncfg
    cfg = ncfg.load_config(ncfg.CONFIG_EXAMPLE)
    cfg["home_assistant"]["notify_service"] = "notify.mobile_app_phone"
    monkeypatch.setattr(notify, "load_config", lambda: cfg)
    monkeypatch.delenv("NIGHTOPS_HA_TOKEN", raising=False)
    assert notify.default_ha(env) is None                                     # no token: no client
    monkeypatch.setenv("NIGHTOPS_HA_TOKEN", "tok")
    ha = notify.default_ha(env)
    assert ha.service == "notify.mobile_app_phone" and ha.client.token == "tok"
    sent = []
    ha.client.http = lambda method, url, headers, body, timeout: sent.append((method, url, body)) or (200, [])
    assert ha.notify("hello") is True
    assert sent[0][1].endswith("/api/services/notify/mobile_app_phone") and sent[0][2] == {"message": "hello"}
