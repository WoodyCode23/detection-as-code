"""Enrichment: asset criticality from the stack file, intel watchlists, related events.

`asset_context` and `watchlist_match` read local files and run the same in
dry-run and live. `related_events` calls the Log Analytics query API and so
follows the connector mode like every other network call:

    POST https://api.loganalytics.io/v1/workspaces/{workspaceId}/query   {"query", "timespan"}

What enrichment writes goes into `incident.context`, which the Sentinel comment
templates read. The guards do NOT read it: they look assets up in the stack
file themselves, so an enrichment step that was skipped or failed cannot
weaken a guard.
"""

from __future__ import annotations

from ..config import Stack
from .base import ActionContext, Connector
from .sentinel import PLACEHOLDER_GUID

API = "https://api.loganalytics.io/v1"
SCOPE = "https://api.loganalytics.io/.default"


def _kql_escape(text: str) -> str:
    """Inside a KQL double-quoted string a backslash and a quote must be escaped."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


class EnrichConnector(Connector):
    name = "enrich"

    def __init__(self, cfg, log, env, transport=None, stack: Stack | None = None):
        super().__init__(cfg, log, env, transport)
        self.stack = stack or Stack()

    def asset_context(self, ctx: ActionContext) -> str:
        assets = {}
        for ent in ctx.incident.entities:
            if ent.type in ("Host", "Account", "IP"):
                info = self.stack.lookup(ent)
                assets[ent.key] = {"criticality": info.criticality, "protected": info.protected,
                                   "tags": list(info.tags), "known": info.known}
        ctx.incident.context["assets"] = assets
        top = max((a["criticality"] for a in assets.values()), default=0)
        ctx.incident.context["max_criticality"] = top
        return f"{len(assets)} assets, highest criticality {top}"

    def watchlist_match(self, ctx: ActionContext) -> str:
        wanted = ctx.params.get("watchlists") or list(self.stack.watchlists)
        hits = []
        for ent in ctx.incident.entities:
            values = {v.lower() for v in ent.identifiers.values()}
            for name in wanted:
                if values & set(self.stack.watchlists.get(name, [])):
                    hits.append(f"{ent.label} is on watchlist {name}")
        ctx.incident.context["watchlist_hits"] = hits
        return f"{len(hits)} watchlist hits"

    def related_events(self, ctx: ActionContext) -> str:
        lookback = ctx.params.get("lookback", "PT2H")
        needles = [e.label for e in ctx.incident.entities if e.type in ("Host", "Account", "IP")][:5]
        clause = " or ".join(f'* has "{_kql_escape(n)}"' for n in needles) or "1 == 0"
        ws = self.cfg.get("workspace_id", PLACEHOLDER_GUID)
        body = {"query": f"search ({clause}) | take 100", "timespan": lookback}
        resp = self.call("POST", f"{API}/workspaces/{ws}/query", body, key=ctx.key, scope=SCOPE)
        rows = 0
        if self.mode == "live":
            rows = sum(len(t.get("rows", [])) for t in resp.body.get("tables", []))
        ctx.incident.context["related_events"] = rows
        return f"{rows} related events in {lookback}"
