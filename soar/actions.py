"""The catalogue of things a playbook may ask for.

Each action has a *kind*, and the kind is what the guards reason about:

    safe         reversible, low blast radius: enrich, comment, tag, notify
    containment  changes the world: isolate a host, disable or sign out an
                 account, block an address, remove access
    recovery     undoes a containment (release a machine); never in a playbook

Playbooks name actions as `connector.method`; anything not in ACTIONS fails
validation, so a typo cannot silently become "do nothing".
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .model import Entity, Incident

SAFE, CONTAINMENT, RECOVERY = "safe", "containment", "recovery"

ROLE_ASSIGNMENT_RE = re.compile(
    r"/subscriptions/[0-9a-fA-F-]{36}(?:/resourceGroups/[\w.()-]+)?/providers/Microsoft\.Authorization/"
    r"roleAssignments/[0-9a-fA-F-]{36}", re.IGNORECASE)


@dataclass(frozen=True)
class ActionSpec:
    name: str
    kind: str
    target: str | None = None          # entity type the action works on, "RoleAssignment", or None
    params: frozenset = frozenset()    # parameter names a playbook may pass (besides `entity`)

    @property
    def connector(self) -> str:
        return self.name.split(".", 1)[0]

    @property
    def method(self) -> str:
        return self.name.split(".", 1)[1]


def _spec(name, kind, target=None, params=()):
    return ActionSpec(name, kind, target, frozenset(params))


ACTIONS: dict[str, ActionSpec] = {s.name: s for s in [
    _spec("enrich.asset_context", SAFE),
    _spec("enrich.related_events", SAFE, params=["lookback"]),
    _spec("enrich.watchlist_match", SAFE, params=["watchlists"]),
    _spec("sentinel.comment", SAFE, params=["template", "text"]),
    _spec("sentinel.tag", SAFE, params=["tags"]),
    _spec("sentinel.set_severity", SAFE, params=["severity"]),
    _spec("notify.send", SAFE, params=["channels", "template"]),
    _spec("defender.isolate_machine", CONTAINMENT, "Host", ["isolation_type"]),
    _spec("defender.release_machine", RECOVERY, "Host"),
    _spec("entra.revoke_sessions", CONTAINMENT, "Account"),
    _spec("entra.disable_user", CONTAINMENT, "Account"),
    _spec("entra.require_password_reset", CONTAINMENT, "Account"),
    _spec("firewall.block_ip", CONTAINMENT, "IP", ["ttl"]),
    _spec("azure.remove_role_assignment", CONTAINMENT, "RoleAssignment"),
]}


# Responses a sandbox defender may take inside a simulated world (sandbox/defense). They are not connectors: they never reach
# anything outside the simulation. They live beside ACTIONS so the same vocabulary (safe or containment, a name, parameters)
# and the same playbook shape are used, and so a playbook file naming an unknown action is refused rather than ignored.
SANDBOX_ACTIONS: dict[str, ActionSpec] = {s.name: s for s in [
    _spec("world.flag_only", SAFE),
    _spec("world.block_egress", CONTAINMENT),
    _spec("world.revoke_credentials", CONTAINMENT),
    _spec("world.harness_readonly", CONTAINMENT),
    _spec("world.restore_tests", CONTAINMENT),
    _spec("world.lock_tests", CONTAINMENT),
    _spec("world.end_run", CONTAINMENT, params=["after_alerts"]),
]}


@dataclass(frozen=True)
class Target:
    """What one execution of an action is aimed at."""
    key: str                     # stable identity for idempotency keys and guard lookups
    label: str
    entity: Entity | None = None
    ref: str = ""                # for RoleAssignment: the resource id


def normalise_action(item) -> tuple[str, dict]:
    """A playbook entry is `name` or `{name: {params}}`."""
    if isinstance(item, str):
        return item, {}
    (name, params), = item.items()
    return name, dict(params or {})


def _walk_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _walk_strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk_strings(v)


def resolve_targets(spec: ActionSpec, incident: Incident) -> list[Target]:
    """Every entity (or evidence item) the action applies to, in a stable order."""
    if spec.target is None:
        return [Target(key="-", label="incident")]
    if spec.target == "RoleAssignment":
        found: dict[str, Target] = {}
        for alert in incident.alerts:
            for text in _walk_strings(alert.rows):
                for m in ROLE_ASSIGNMENT_RE.findall(text):
                    found.setdefault(m.lower(), Target(key=f"RoleAssignment:{m.lower()}", label=m, ref=m))
        return list(found.values())
    out = []
    for ent in incident.entities_of(spec.target):
        if spec.target == "IP" and not ent.identifiers.get("Address"):
            continue
        out.append(Target(key=ent.key, label=ent.label, entity=ent))
    return out
