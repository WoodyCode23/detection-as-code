"""Detectors. Each module has fetch(...) for the network, parse(...) as a pure function, diff(...) against state, and detect(ctx)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

MAX_EVENTS_PER_DETECTOR = 200


@dataclass
class Context:
    cfg: dict
    client: object                      # a GuardedClient (or a test fake with get_json/get_text/post_json)
    index: object                       # StackIndex
    state: object                       # State
    now: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    sources_path: object = None         # intel/sources.yaml override (tests)
    lineup_path: object = None          # sandbox/model-lineup.yaml, for the digests of models you use
    intel_out: object = None            # the weekly intel report, a source of known stack CVEs for EPSS
    env: dict | None = None

    def stack_cves(self) -> dict:
        """CVE id -> asset names the watcher has linked to this stack (written by the kev, nvd and osv detectors)."""
        return self.state.meta.setdefault("stack_cves", {})

    def remember_cve(self, cve: str, assets) -> None:
        reg = self.stack_cves()
        cur = reg.get(cve, [])
        reg[cve] = sorted(set(cur) | set(assets))[:20]
        if len(reg) > 3000:
            for k in list(reg)[: len(reg) - 3000]:
                del reg[k]
