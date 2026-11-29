"""Wiring: one object that holds the profile, the config, the feeds, the backends and the output folders, and runs cases.

Used by the CLI, the queue worker and the console. Network access happens only through `client` (the intel feed client, to
the public feeds) and the model backends (to the configured Ollama host). Tests pass a FixtureClient and the scripted
backend, so nothing leaves the process."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from company import Profile, load_profile
from reviews import writeup as review_writeup
from reviews.items import find_item
from reviews.sources import Sources
from reviews.store import ReviewStore
from sandbox import live

from . import facts as facts_mod
from .backends import make_role_backend
from .bank import ExampleBank
from .config import SocConfig, load_config, scripted_config
from .engine import CaseRunner
from .paths import SocPaths
from .queue import SocQueue
from .roles import adopted_versions


class Team:
    def __init__(self, paths: SocPaths | None = None, cfg: SocConfig | None = None, profile: Profile | None = None, client=None,
                 scripted: bool = False, script: dict | None = None, http=None, prompts_dir: Path | None = None,
                 sources: Sources | None = None, catalog: list[dict] | None = None, playbooks: list[str] | None = None):
        self.paths = paths or SocPaths()
        base = cfg or load_config()
        self.cfg = scripted_config(base) if scripted else base
        self.profile = profile or load_profile()
        self._client = client
        self.script, self.http, self.prompts_dir = script, http, prompts_dir
        if sources is not None:
            self.src = sources
        elif self.paths.root != SocPaths().root:  # a custom --out keeps its reviews and events beside it, away from the real ones
            self.src = replace(Sources(), soc_dir=self.paths.root, reviews_dir=self.paths.root / "reviews-out", sandbox_dir=self.paths.root / "sandbox-out")
        else:
            self.src = replace(Sources(), soc_dir=self.paths.root)
        self.store = ReviewStore(self.src.reviews_path)
        self.catalog, self.playbooks = catalog, playbooks
        self._queue: SocQueue | None = None

    # -- parts ------------------------------------------------------------------------------------
    @property
    def client(self):
        if self._client is None:
            from intel.http import Client
            self._client = Client(cache_dir=self.paths.cache_dir)
        return self._client

    @property
    def queue(self) -> SocQueue:
        if self._queue is None:
            self._queue = SocQueue(self.paths.queue_path)
        return self._queue

    def emit(self, kind: str, **fields) -> None:
        live.append_event(self.src.sandbox_dir, kind, **fields)

    def versions(self) -> dict[str, str]:
        return adopted_versions((self.prompts_dir / "adopted.yaml") if self.prompts_dir else None)

    def runner(self, out_root: Path | None = None, versions: dict[str, str] | None = None, exclude: set[str] | None = None, emit: bool = True) -> CaseRunner:
        bank = ExampleBank(self.paths.cases_dir, self.store, exclude) if self.cfg.budget["examples_per_role"] > 0 else None
        return CaseRunner(self.cfg, self.profile, lambda spec: make_role_backend(spec, self.cfg.hosts, self.http, self.script), out_root or self.paths.cases_dir,
                          bank=bank, prompt_versions=versions if versions is not None else self.versions(), emit=self.emit if emit else None,
                          catalog=self.catalog, playbooks=self.playbooks, prompts_dir=self.prompts_dir)

    # -- running ----------------------------------------------------------------------------------
    def run_source(self, source: str | dict) -> dict:
        """A CVE id or a watch event in, a finished case (files written, review item ready) out."""
        facts = facts_mod.build_facts(source, self.profile, self.client)
        result = self.runner().run(facts)
        self.after_case(result)
        return result

    def after_case(self, result: dict) -> None:
        """The review item: a writeup draft under reviews-out/, and Act cases are put on the owner's open list."""
        case_id = result["facts"]["case_id"]
        item = find_item(self.src, case_id)
        if item is not None:
            wu = review_writeup.build_writeup(self.src, item)
            self.src.writeups_dir.mkdir(parents=True, exist_ok=True)
            (self.src.writeups_dir / f"{case_id}.md").write_bytes(wu["markdown"].encode("utf-8"))
        if result["decision"] and result["decision"]["outcome"] == "Act" and not self.store.for_item(case_id)["status"]:
            self.store.set_status(case_id, "finding", "soc")

    def work(self, limit: int = 0, worker: str = "soc-worker", log: Callable[[str], None] = print) -> list[dict]:
        """Drain the queue, highest priority first. limit 0 means until empty."""
        done = []
        self.queue.requeue_stale()
        while not limit or len(done) < limit:
            job = self.queue.claim(worker)
            if job is None:
                break
            t0 = time.monotonic()
            try:
                source = job["payload"]["cve"] if job["kind"] == "cve" else job["payload"]["event"]
                result = self.run_source(source)
            except Exception as exc:  # one bad finding must not stop the queue
                st = self.queue.fail(job["job_id"], f"{type(exc).__name__}: {exc}")
                log(f"[{worker}] {job['label']}: failed ({st}): {exc}")
                done.append({"job": job["job_id"], "label": job["label"], "error": str(exc)})
                continue
            outcome = (result["decision"] or {}).get("outcome", "")
            self.queue.complete(job["job_id"], result["facts"]["case_id"], outcome)
            log(f"[{worker}] {job['label']}: {outcome or result['meta']['status']} in {time.monotonic() - t0:.1f}s (priority {job['priority']})")
            done.append({"job": job["job_id"], "label": job["label"], "case_id": result["facts"]["case_id"], "outcome": outcome})
        return done
