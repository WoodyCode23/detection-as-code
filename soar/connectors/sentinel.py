"""Microsoft Sentinel incidents through the Azure Resource Manager SecurityInsights REST API.

    PUT  .../providers/Microsoft.SecurityInsights/incidents/{incidentId}?api-version=2023-02-01
    PUT  .../incidents/{incidentId}/comments/{commentId}?api-version=2023-02-01

The incident PUT is create-or-update and needs title, severity and status, so
tag, severity and close all send those three plus what they change. In live
mode the current incident is read first and its other properties (owner,
description, labels) are carried over, so a tag does not wipe an assignment.
Comments are PUT under an id derived from the idempotency key, which makes a
retried comment overwrite itself instead of duplicating.
"""

from __future__ import annotations

import uuid

from ..model import CLASSIFICATION_REASON
from .base import ActionContext, Connector

ARM = "https://management.azure.com"
API_VERSION = "2023-02-01"
MAX_COMMENT = 30000
PLACEHOLDER_GUID = "00000000-0000-0000-0000-000000000000"


def comment_text(template: str, incident, extra: dict | None = None) -> str:
    """Analyst-facing comment bodies. Plain text, no secrets, no raw tokens."""
    ctx = incident.context or {}
    lines = [f"[SOAR] {template.replace('_', ' ')}", f"Incident {incident.number}: {incident.title}",
             f"Severity {incident.severity} ({incident.priority}), tactics: {', '.join(incident.tactics) or 'none'}"]
    ents = ", ".join(f"{e.type} {e.label}" for e in incident.entities)
    if ents:
        lines.append(f"Entities: {ents}")
    for ent_key, info in (ctx.get("assets") or {}).items():
        flag = ", PROTECTED" if info.get("protected") else ""
        lines.append(f"Asset {ent_key}: criticality {info.get('criticality')}{flag}")
    for line in ctx.get("watchlist_hits") or []:
        lines.append(f"Watchlist hit: {line}")
    for k, v in (extra or {}).items():
        lines.append(f"{k}: {v}")
    return "\n".join(lines)[:MAX_COMMENT]


class SentinelConnector(Connector):
    name = "sentinel"

    def _base(self) -> str:
        sub = self.cfg.get("subscription_id", PLACEHOLDER_GUID)
        rg = self.cfg.get("resource_group", "lab-sentinel-rg")
        ws = self.cfg.get("workspace", "lab-sentinel-ws")
        return (f"{ARM}/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.OperationalInsights"
                f"/workspaces/{ws}/providers/Microsoft.SecurityInsights")

    def _incident_url(self, incident) -> str:
        return f"{self._base()}/incidents/{incident.id}?api-version={API_VERSION}"

    def _put_incident(self, incident, key: str, **changes) -> None:
        props = {
            "title": incident.title, "severity": incident.severity, "status": incident.status,
            "labels": [{"labelName": t, "labelType": "User"} for t in incident.tags],
        }
        props.update(changes)
        url = self._incident_url(incident)
        if self.mode == "live":
            current = self.call("GET", url, key=key, scope=f"{ARM}/.default").body.get("properties", {})
            merged = {k: v for k, v in current.items() if k in ("owner", "description", "firstActivityTimeUtc",
                                                               "lastActivityTimeUtc")}
            merged.update(props)
            props = merged
        self.call("PUT", url, {"properties": props}, key=key, scope=f"{ARM}/.default")

    # playbook actions ----------------------------------------------------
    def comment(self, ctx: ActionContext) -> str:
        text = ctx.params.get("text") or comment_text(ctx.params.get("template", "triage_summary"), ctx.incident)
        return self.add_comment(ctx.incident, text, ctx.key)

    def tag(self, ctx: ActionContext) -> str:
        tags = [t for t in ctx.params.get("tags", []) if t not in ctx.incident.tags]
        ctx.incident.tags.extend(tags)
        self._put_incident(ctx.incident, ctx.key)
        return f"tags {', '.join(ctx.params.get('tags', []))}"

    def set_severity(self, ctx: ActionContext) -> str:
        sev = ctx.params["severity"]
        ctx.incident.severity = sev
        self._put_incident(ctx.incident, ctx.key, severity=sev)
        return f"severity {sev}"

    # engine-internal operations -------------------------------------------
    def add_comment(self, incident, text: str, key: str) -> str:
        comment_id = uuid.uuid5(uuid.NAMESPACE_URL, f"soar:{incident.id}:{key}")
        url = f"{self._base()}/incidents/{incident.id}/comments/{comment_id}?api-version={API_VERSION}"
        self.call("PUT", url, {"properties": {"message": text[:MAX_COMMENT]}}, key=key, scope=f"{ARM}/.default")
        return "comment added"

    def close(self, incident, classification: str, comment: str, key: str) -> str:
        incident.status = "Closed"
        changes = {"status": "Closed", "classification": classification, "classificationComment": comment[:1000]}
        reason = CLASSIFICATION_REASON.get(classification)
        if reason:
            changes["classificationReason"] = reason
        self._put_incident(incident, key, **changes)
        return f"closed as {classification}"
