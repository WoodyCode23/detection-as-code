"""Notifications: console, a generic webhook, Discord, Slack and Microsoft Teams.

Payload shapes:

* generic webhook: our own JSON ({event, incident, text, fields, links})
* Discord: {"content", "embeds": [{"title", "description", "color", "fields"}]}
* Slack incoming webhook: {"text", "blocks": [header, section, ...]}
* Teams (Workflows webhook): {"type": "message", "attachments": [Adaptive Card]}

The webhook URL is a secret (anyone holding it can post), so it is read from an
environment variable named in the config (default SOAR_NOTIFY_<CHANNEL>_URL)
and is logged only as `env:NAME`.

A decision request carries one link per approver and decision. Each link holds
a signed token for THAT approver: post these to a private channel, and have the
decision endpoint check `authenticated_as` (see docs/response.md).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Callable

from .base import ActionContext, Connector, ConnectorConfigError

CHANNELS = ("console", "webhook", "discord", "slack", "teams")
COLOURS = {"Informational": 0x95A5A6, "Low": 0x3498DB, "Medium": 0xF1C40F, "High": 0xE74C3C}


@dataclass
class NotifyEvent:
    kind: str                       # triage | decision_request | escalated | auto_contain | contained | closed | held | info
    title: str
    text: str
    severity: str = "Medium"
    incident_number: int = 0
    fields: dict = field(default_factory=dict)
    links: list = field(default_factory=list)   # [{"label": ..., "url": ...}]


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "..."


def payload_webhook(ev: NotifyEvent) -> dict:
    return {"event": ev.kind, "incident": ev.incident_number, "severity": ev.severity, "title": ev.title,
            "text": ev.text, "fields": ev.fields, "links": ev.links}


def payload_discord(ev: NotifyEvent) -> dict:
    desc = ev.text + "".join(f"\n[{l['label']}]({l['url']})" for l in ev.links)
    return {
        "content": _clip(f"SOAR: {ev.title}", 200),
        "embeds": [{
            "title": _clip(ev.title, 256), "description": _clip(desc, 4000), "color": COLOURS.get(ev.severity, 0x95A5A6),
            "fields": [{"name": _clip(str(k), 256), "value": _clip(str(v), 1024) or "-", "inline": True}
                       for k, v in list(ev.fields.items())[:20]],
        }],
    }


def payload_slack(ev: NotifyEvent) -> dict:
    body = ev.text + "".join(f"\n<{l['url']}|{l['label']}>" for l in ev.links)
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": _clip(ev.title, 150)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": _clip(body, 2900)}},
    ]
    if ev.fields:
        blocks.append({"type": "section", "fields": [
            {"type": "mrkdwn", "text": _clip(f"*{k}*\n{v}", 2000)} for k, v in list(ev.fields.items())[:10]]})
    return {"text": _clip(f"SOAR: {ev.title}", 300), "blocks": blocks}


def payload_teams(ev: NotifyEvent) -> dict:
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
        "body": [
            {"type": "TextBlock", "size": "Medium", "weight": "Bolder", "text": _clip(ev.title, 200), "wrap": True},
            {"type": "TextBlock", "text": _clip(ev.text, 3000), "wrap": True},
            {"type": "FactSet", "facts": [{"title": str(k), "value": _clip(str(v), 500)}
                                          for k, v in list(ev.fields.items())[:20]]},
        ],
        "actions": [{"type": "Action.OpenUrl", "title": l["label"], "url": l["url"]} for l in ev.links[:6]],
    }
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}


PAYLOADS: dict[str, Callable[[NotifyEvent], dict]] = {
    "webhook": payload_webhook, "discord": payload_discord, "slack": payload_slack, "teams": payload_teams,
}


def render_console(ev: NotifyEvent) -> str:
    lines = [f"[{ev.kind}] {ev.title}", ev.text]
    lines += [f"  {k}: {v}" for k, v in ev.fields.items()]
    lines += [f"  -> {l['label']}: {l['url']}" for l in ev.links]
    return "\n".join(lines)


class NotifyConnector(Connector):
    name = "notify"

    def __init__(self, cfg, log, env, transport=None, console_out: Callable[[str], None] | None = None):
        super().__init__(cfg, log, env, transport)
        self.console_out = console_out or (lambda s: print(s, file=sys.stdout))

    def env_name(self, channel: str) -> str:
        spec = (self.cfg.get("channels") or {}).get(channel) or {}
        return spec.get("env") or f"SOAR_NOTIFY_{channel.upper()}_URL"

    def deliver(self, channels: list[str], ev: NotifyEvent, key: str = "") -> list[str]:
        sent = []
        for channel in channels:
            if channel not in CHANNELS:
                raise ConnectorConfigError(f"unknown notification channel {channel!r}")
            if channel == "console":
                self.console_out(render_console(ev))
                self.log.record_console(self.name, render_console(ev), self.mode, key)
            else:
                env_name = self.env_name(channel)
                body = PAYLOADS[channel](ev)
                live_url = self.require_env(env_name) if self.mode == "live" else None
                self.call("POST", f"env:{env_name}", body, key=f"{key}:{channel}", live_url=live_url)
            sent.append(channel)
        return sent

    def deliver_private(self, approver: str, env_name: str | None, make_links: Callable[[], list], count: int,
                        ev: NotifyEvent, key: str = "") -> bool:
        """Send one approver their own decision links over a private route (the approver's own
        webhook or mailbox, named by an environment variable).

        The shared channel never gets tokens: a token is a bearer credential for ONE approver,
        and posting it where others can read it would let them approve as that person. In
        dry-run nothing is minted or sent and the log says only how many links would go where.
        """
        if not env_name:
            return False
        note = {"to": approver, "note": f"would deliver {count} decision links privately to {approver}"}
        if self.mode != "live":
            self.call("POST", f"env:{env_name}", note, key=f"{key}:{approver}")
            return True
        ev.links = make_links()
        url = self.require_env(env_name)
        self.call("POST", f"env:{env_name}", payload_webhook(ev), key=f"{key}:{approver}", live_url=url,
                  log_body={"to": approver, "note": f"delivered {count} decision links privately to {approver}"})
        ev.links = []
        return True

    def send(self, ctx: ActionContext) -> str:
        ev = NotifyEvent("info", f"Incident {ctx.incident.number}: {ctx.incident.title}", ctx.params.get("text", ""),
                         ctx.incident.severity, ctx.incident.number)
        sent = self.deliver(ctx.params.get("channels") or ["console"], ev, ctx.key)
        return f"notified {', '.join(sent)}"
