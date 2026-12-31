"""Everything the console reads from and writes to, in one object. Demo mode points all of it at a temp dir."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from dac.rules import REPO_ROOT
from reviews.sources import Sources
from reviews.store import ReviewStore
from sandbox.backends.http import request_json

PKG = Path(__file__).resolve().parent
STATIC = PKG / "static"
DEFAULT_PORT = 8790
CONFIG_PATH = PKG / "config.yaml"  # gitignored; trusted origins, emulator URL, allowed Tailscale user
DEFAULT_EMULATOR = "http://localhost:8080"


@dataclass
class Settings:
    emulator_url: str = DEFAULT_EMULATOR
    trusted_origins: list[str] = field(default_factory=list)
    require_tailscale_user: str | None = None
    frame_origins: list[str] = field(default_factory=list)  # pages allowed to show the console in a frame; default none
    office_dirs: list[str] = field(default_factory=list)    # extra sandbox output folders for GET /api/office


def load_settings(path: Path | None = None) -> Settings:
    p = path or CONFIG_PATH
    if not p.is_file():
        return Settings()
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return Settings(
        emulator_url=str(doc.get("emulator_url") or DEFAULT_EMULATOR),
        trusted_origins=[str(o) for o in doc.get("trusted_origins") or []],
        require_tailscale_user=doc.get("require_tailscale_user") or None,
        frame_origins=[str(o) for o in doc.get("frame_origins") or []],
        office_dirs=[str(o) for o in doc.get("office_dirs") or []],
    )


@dataclass
class Context:
    repo: Path
    demo: bool
    src: Sources
    intel_out: Path
    soar_dirs: list[Path]
    build_dir: Path
    runbook_progress: Path
    runbook_doc: Path
    emulator_url: str = DEFAULT_EMULATOR
    demo_ollama: bool = False
    lineup_path: Path | None = None
    nightops: object = "auto"  # "auto": import nightops.api if present; None: absent; or a fake with the API functions
    http: Callable = request_json  # (method, url, body, headers, timeout) -> dict; tests and demo mode replace it
    jobs: dict = field(default_factory=dict)
    jobs_lock: threading.Lock = field(default_factory=threading.Lock)
    # The run monitor: this computer's stats sampler (None: made on first use), which workers run on this computer
    # (None: read from the overnight config), small caches (results file, Ollama probes) and their lock.
    sysstats: object = None
    local_workers: tuple | None = None
    models_dir: str | None = None
    office_dirs: list = field(default_factory=list)  # extra sandbox output folders read by GET /api/office
    cache: dict = field(default_factory=dict)
    cache_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def store(self) -> ReviewStore:
        return ReviewStore(self.src.reviews_path)


def real_context(emulator_url: str = DEFAULT_EMULATOR) -> Context:
    root = REPO_ROOT
    return Context(
        repo=root, demo=False, src=Sources(), intel_out=root / "intel-out",
        soar_dirs=[root / "soar-out" / "state", root / "soar-state", root / "soar-out"],
        build_dir=root / "build" / "sentinel", runbook_progress=root / "console-out" / "runbook.json",
        runbook_doc=root / "docs" / "trial-runbook.md", emulator_url=emulator_url, lineup_path=root / "sandbox" / "model-lineup.yaml",
    )
