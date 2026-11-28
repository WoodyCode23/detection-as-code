"""Connectors and the dispatcher that maps a playbook action name onto one.

`ConnectorSet.execute` is the single door through which the engine touches the
outside world, which is also why tests and the crash-resume scenario can wrap
it with one object.
"""

from __future__ import annotations

import os
from typing import Callable, Mapping

from ..actions import ActionSpec
from ..config import Config, Stack
from .azure import AzureConnector
from .base import ActionContext, ConnectorConfigError, ConnectorError, ConnectorRefused, RequestLog, Transport
from .defender import DefenderConnector
from .enrich import EnrichConnector
from .entra import EntraConnector
from .firewall import FirewallConnector
from .notify import NotifyConnector
from .sentinel import SentinelConnector

__all__ = ["ConnectorSet", "ActionContext", "ConnectorError", "ConnectorRefused", "ConnectorConfigError", "RequestLog"]


class ConnectorSet:
    def __init__(self, config: Config | None = None, *, log: RequestLog | None = None,
                 env: Mapping[str, str] | None = None, transport: Transport | None = None,
                 stack: Stack | None = None, console_out: Callable[[str], None] | None = None,
                 directory: dict | None = None):
        config = config or Config()
        self.config = config
        self.log = log or RequestLog()
        env = os.environ if env is None else env
        cc = config.connectors
        self.stack = stack or Stack.load(config.stack_path, config.policy.default_criticality)
        self.sentinel = SentinelConnector(cc.get("sentinel"), self.log, env, transport)
        self.defender = DefenderConnector(cc.get("defender"), self.log, env, transport, self.stack)
        self.entra = EntraConnector(cc.get("entra"), self.log, env, transport, self.stack, directory)
        self.azure = AzureConnector(cc.get("azure"), self.log, env, transport)
        self.firewall = FirewallConnector(cc.get("firewall"), self.log, env, transport)
        self.notify = NotifyConnector(cc.get("notify"), self.log, env, transport, console_out)
        self.enrich = EnrichConnector(cc.get("enrich"), self.log, env, transport, self.stack)

    def execute(self, spec: ActionSpec, ctx: ActionContext) -> str:
        """Run one action against one target. Returns a short detail string; raises ConnectorError on failure."""
        return getattr(getattr(self, spec.connector), spec.method)(ctx)
