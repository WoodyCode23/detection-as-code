"""Microsoft Defender for Endpoint machine actions.

    GET  https://api.securitycenter.microsoft.com/api/machines?$filter=computerDnsName eq '...'
    POST https://api.securitycenter.microsoft.com/api/machines/{id}/isolate     {"Comment", "IsolationType"}
    POST https://api.securitycenter.microsoft.com/api/machines/{id}/unisolate   {"Comment"}

Needs the Machine.Isolate application permission.

Resolving a host name to a machine is a containment decision in disguise: pick
the wrong machine and the guards (which evaluated the entity from the incident)
never saw the machine that actually gets isolated. So the lookup is EXACT:

* `computerDnsName eq '<name>'`, single quotes doubled per OData rules, never
  startswith or contains;
* an entity with a DnsDomain is looked up by its FQDN; a short name is looked
  up as itself and as `<short>.<suffix>` for each suffix in the connector's
  `dns_suffixes` config (all exact, joined with `or`);
* after the lookup, exactly one machine must come back, its first DNS label
  must equal the entity's host name (case-insensitive), and the RESOLVED name
  is checked against the stack file again. Any failure raises ConnectorRefused,
  which the engine turns into "escalate to the top tier, nothing executed".

In dry-run nothing is sent, so the machine id stays a `{machineId}` placeholder.
"""

from __future__ import annotations

import urllib.parse

from ..config import Stack
from ..guards import check_resolved
from ..model import Entity
from .base import ActionContext, Connector, ConnectorRefused

API = "https://api.securitycenter.microsoft.com"
SCOPE = f"{API}/.default"


def odata_quote(value: str) -> str:
    """OData string literal: wrap in single quotes, double any single quote inside."""
    return "'" + value.replace("'", "''") + "'"


def first_label(name: str) -> str:
    return name.split(".", 1)[0].lower()


class DefenderConnector(Connector):
    name = "defender"

    def __init__(self, cfg, log, env, transport=None, stack: Stack | None = None):
        super().__init__(cfg, log, env, transport)
        self.stack = stack or Stack()

    def candidate_names(self, entity: Entity) -> list[str]:
        host = entity.identifiers["HostName"]
        domain = entity.identifiers.get("DnsDomain")
        if "." in host:
            return [host]
        if domain:
            return [f"{host}.{domain}"]
        return [host] + [f"{host}.{s.lstrip('.')}" for s in self.cfg.get("dns_suffixes") or []]

    def filter_for(self, entity: Entity) -> str:
        return " or ".join(f"computerDnsName eq {odata_quote(n)}" for n in self.candidate_names(entity))

    def _machine_id(self, entity: Entity, key: str, ctx: ActionContext | None = None) -> tuple[str, dict]:
        flt = self.filter_for(entity)
        url = f"{API}/api/machines?$filter={flt}&$select=id,computerDnsName"
        live_url = f"{API}/api/machines?" + urllib.parse.urlencode({"$filter": flt, "$select": "id,computerDnsName"})
        resp = self.call("GET", url, key=key, scope=SCOPE, live_url=live_url)
        host = entity.identifiers["HostName"]
        if self.mode == "dry_run":
            return "{machineId}", {"machineId": f"id of the single machine the lookup above returns for {host}"}
        found = resp.body.get("value") or []
        if len(found) != 1:
            raise ConnectorRefused(f"lookup for {host} returned {len(found)} machines, need exactly one")
        resolved = str(found[0].get("computerDnsName", ""))
        if first_label(resolved) != first_label(host):
            raise ConnectorRefused(f"lookup for {host} resolved to a different machine ({resolved})")
        # Guards must judge the machine the API will act on: its names AND the entity's names, most restrictive wins.
        forms = Stack.host_forms(resolved) | self.stack.entity_forms(entity)
        info = self.stack.lookup_forms("Host", forms)
        reason = check_resolved(info, f"resolved machine {resolved}", auto=bool(ctx and ctx.auto),
                                approvers=ctx.approvers if ctx else 0, top_tier=bool(ctx and ctx.top_tier))
        if reason:
            raise ConnectorRefused(reason)
        return found[0]["id"], {}

    def isolate_machine(self, ctx: ActionContext) -> str:
        entity = ctx.target.entity
        machine, vars_ = self._machine_id(entity, ctx.key, ctx)
        body = {"Comment": f"SOAR incident {ctx.incident.number}: {ctx.key}",
                "IsolationType": ctx.params.get("isolation_type", "Full")}
        self.call("POST", f"{API}/api/machines/{machine}/isolate", body, key=ctx.key, scope=SCOPE, vars=vars_)
        return f"isolate {entity.identifiers['HostName']}"

    def release_machine(self, ctx: ActionContext) -> str:
        entity = ctx.target.entity
        machine, vars_ = self._machine_id(entity, ctx.key, ctx)
        body = {"Comment": f"SOAR incident {ctx.incident.number}: release {ctx.key}"}
        self.call("POST", f"{API}/api/machines/{machine}/unisolate", body, key=ctx.key, scope=SCOPE, vars=vars_)
        return f"release {entity.identifiers['HostName']}"
