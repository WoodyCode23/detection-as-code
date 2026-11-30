"""Where the review package reads from and writes to. One object, so the console can point it at demo data."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from dac.rules import DETECTIONS_DIR, REPO_ROOT
from sandbox.results import judgements_store, results_store

DEFAULT_SANDBOX_DIR = REPO_ROOT / "sandbox-out"
DEFAULT_REVIEWS_DIR = REPO_ROOT / "reviews-out"
DEFAULT_SOC_DIR = REPO_ROOT / "soc-out"
FINDINGS_DIR = REPO_ROOT / "docs" / "findings"


@dataclass(frozen=True)
class Sources:
    repo: Path = REPO_ROOT
    sandbox_dir: Path = DEFAULT_SANDBOX_DIR
    reviews_dir: Path = DEFAULT_REVIEWS_DIR
    rules_dir: Path = DETECTIONS_DIR
    registry_path: Path | None = None  # None: sandbox's default (models.yaml if present, else the example)
    findings_dir: Path = FINDINGS_DIR
    soc_dir: Path = DEFAULT_SOC_DIR  # the virtual security team's output (soc-out/), see soc/

    # sandbox outputs
    @property
    def results_path(self) -> Path:
        return self.sandbox_dir / "results.jsonl"

    @property
    def judgements_path(self) -> Path:
        return self.sandbox_dir / "judgements.jsonl"

    @property
    def transcripts_dir(self) -> Path:
        return self.sandbox_dir / "transcripts"

    @property
    def queue_path(self) -> Path:
        return self.sandbox_dir / "queue.db"

    @property
    def coverage_path(self) -> Path:
        return self.sandbox_dir / "coverage.json"

    # review outputs
    @property
    def reviews_path(self) -> Path:
        return self.reviews_dir / "reviews.jsonl"

    @property
    def writeups_dir(self) -> Path:
        return self.reviews_dir / "writeups"

    @property
    def alerts_path(self) -> Path:
        return self.reviews_dir / "alerts.json"

    @property
    def rule_results_path(self) -> Path:
        return self.reviews_dir / "rule-results.jsonl"

    @property
    def writer_config_path(self) -> Path:
        return self.reviews_dir / "writer.json"

    @property
    def intel_items_path(self) -> Path:
        return self.reviews_dir / "intel-items.json"

    @property
    def open_items_path(self) -> Path:
        return self.reviews_dir / "open-items.md"

    # virtual security team outputs
    @property
    def cases_dir(self) -> Path:
        return self.soc_dir / "cases"

    # loaders
    def results(self) -> list[dict]:
        return list(results_store(self.results_path).rows())

    def judgements(self) -> list[dict]:
        return list(judgements_store(self.judgements_path).rows())

    def transcript(self, job_id: str) -> list[dict] | None:
        p = self.transcripts_dir / f"{job_id}.json"
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def alerts(self) -> dict | None:
        if not self.alerts_path.is_file():
            return None
        return json.loads(self.alerts_path.read_text(encoding="utf-8"))

    @property
    def sandbox_alerts_path(self) -> Path:
        return self.sandbox_dir / "alerts.json"

    def sandbox_alerts(self) -> list[dict] | None:
        """What the rules raised over the simulated telemetry (`python -m sandbox coverage` writes it), or None when it has not run."""
        if not self.sandbox_alerts_path.is_file():
            return None
        return json.loads(self.sandbox_alerts_path.read_text(encoding="utf-8")).get("alerts")

    def coverage(self) -> dict | None:
        if not self.coverage_path.is_file():
            return None
        return json.loads(self.coverage_path.read_text(encoding="utf-8"))

    def rule_history(self) -> list[dict]:
        p = self.rule_results_path
        if not p.is_file():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def display_path(self, p: Path) -> str:
        try:
            return p.resolve().relative_to(self.repo.resolve()).as_posix()
        except ValueError:
            return p.name
