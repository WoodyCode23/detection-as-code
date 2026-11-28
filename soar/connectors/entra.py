"""Entra ID account containment through Microsoft Graph.

    GET   /v1.0/users/{id}?$select=id,userPrincipalName       resolve the account (object id path only)
    POST  /v1.0/users/{id}/revokeSignInSessions               (User.RevokeSessions.All)
    PATCH /v1.0/users/{id}  {"accountEnabled": false}         (User.EnableDisableAccount.All)
    PATCH /v1.0/users/{id}  {"passwordProfile": {"forceChangePasswordNextSignIn": true}}
                                                              (User-PasswordProfile.ReadWrite.All)

Guards must judge the exact object the call acts on. When the entity carries an object id
(AadUserId) the call acts on THAT id, so before acting the connector resolves it with Graph,
and re-runs the guards (protected, criticality 5, two approvers, automation) on the resolved
user principal name and object id together with the entity's own names, most restrictive wins.
Resolution is a required step in dry-run too: the answer comes from `directory` (a test
fixture: object id to UPN) or from an `object_id` recorded in the stack file. If neither
knows the id, the connector refuses (fail closed) instead of guessing.

An account known only by object id and absent from the stack file has unknown criticality, so
it is never contained automatically; a human decision is required.

An entity with only a UPN (or name + UPN suffix) is acted on by that UPN, which is also the
identity the guards looked up, so no extra resolution is needed. Domain-only accounts with no
Entra identity are refused instead of sending a request that would 404.
"""

from __future__ import annotations

import urllib.parse

from ..config import Stack
from ..guards import check_resolved
from .base import ActionContext, Connector, ConnectorError, ConnectorRefused

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPE = "https://graph.microsoft.com/.default"


def graph_user(entity, stack: Stack | None = None) -> str:
    """The exact identity to put in the URL for an account entity. No searching."""
    i = entity.identifiers
    if i.get("AadUserId"):
        return i["AadUserId"]
    if i.get("FullName") and "@" in i["FullName"]:
        return i["FullName"]
    if i.get("Name") and i.get("UPNSuffix"):
        return f"{i['Name']}@{i['UPNSuffix']}"
    if stack is not None:
        upn = _stack_upn(entity, stack)
        if upn:
            return upn
    # ObjectGuid is the ON-PREM AD object GUID, not the Entra object id, so it is never used as a Graph id.
    raise ConnectorRefused(f"account {entity.label} has no Entra identity (no object id or UPN) to act on")


def _stack_upn(entity, stack: Stack) -> str | None:
    """Pick the UPN to act on from the stack file, and only from the DOMAIN-backslash-name form.

    ObjectGuid and a bare Name may CORROBORATE but never SELECT: if either matches a stack entry, that
    entry must record the same upn, otherwise the forms disagree and the action is refused. The NT form
    itself must match entries that all record one identical upn (no ambiguity)."""
    i = entity.identifiers
    if not (i.get("NTDomain") and i.get("Name")):
        return None
    nt = stack.upns_for_form(i["NTDomain"] + chr(92) + i["Name"])
    chosen = {(u or "").lower() for u in nt}
    if len(chosen) != 1 or "" in chosen:
        if nt:
            raise ConnectorRefused(f"{entity.label} is ambiguous in the stack file (no single recorded upn)")
        return None
    upn = next(iter(chosen))
    for form in (i.get("ObjectGuid"), i.get("Name")):
        if not form:
            continue
        other = {(u or "").lower() for u in stack.upns_for_form(form)}
        if other and other != {upn}:
            raise ConnectorRefused(f"identity forms of {entity.label} disagree about which account this is")
    return upn


def _entity_upns(entity) -> set[str]:
    i = entity.identifiers
    out = set()
    if "@" in i.get("FullName", ""):
        out.add(i["FullName"].lower())
    if i.get("Name") and i.get("UPNSuffix"):
        out.add(f"{i['Name']}@{i['UPNSuffix']}".lower())
    return out


class EntraConnector(Connector):
    name = "entra"

    def __init__(self, cfg, log, env, transport=None, stack: Stack | None = None, directory: dict | None = None):
        super().__init__(cfg, log, env, transport)
        self.stack = stack or Stack()
        self.directory = {k.lower(): v for k, v in (directory or {}).items()}   # dry-run resolution fixture

    def _consistent(self, entity, upn: str) -> None:
        """The user we act on must agree with EVERY identity form the entity carries.

        * every UPN form (FullName, Name@UPNSuffix) equals the user's UPN;
        * a DOMAIN-backslash-name form must match a stack entry that records a UPN, and every such entry
          must record this very UPN. A form that cannot be checked against the user is refused (fail closed)."""
        low = upn.lower()
        if any(u != low for u in _entity_upns(entity)):
            raise ConnectorRefused(f"{upn} does not match the account identity the incident carries")
        i = entity.identifiers
        if i.get("NTDomain") and i.get("Name"):
            recorded = self.stack.upns_for_form(i["NTDomain"] + chr(92) + i["Name"])
            if not recorded or any((r or "").lower() != low for r in recorded):
                raise ConnectorRefused(
                    f"cannot confirm that {i['NTDomain']}{chr(92)}{i['Name']} is {upn}: the stack file must record its upn")

    def _resolve(self, ctx: ActionContext) -> str:
        """The user id to put in the URL, after guards have judged the resolved account."""
        entity = ctx.target.entity
        i = entity.identifiers
        oid = i.get("AadUserId")
        if not oid:
            user = graph_user(entity, self.stack)
            self._consistent(entity, user)
            reason = check_resolved(self.stack.lookup(entity), ctx.target.label, auto=ctx.auto,
                                    approvers=ctx.approvers, top_tier=ctx.top_tier)
            if reason:
                raise ConnectorRefused(reason)
            return user
        url = f"{GRAPH}/users/{urllib.parse.quote(oid, safe='')}?$select=id,userPrincipalName"
        resp = self.call("GET", url, key=ctx.key, scope=SCOPE)
        if self.mode == "dry_run":
            upn = self.directory.get(oid.lower()) or self.stack.upn_for_object_id(oid)
            acted_id = oid
        else:
            upn = resp.body.get("userPrincipalName")
            acted_id = resp.body.get("id") or ""
            if acted_id.lower() != oid.lower() and "@" not in oid:
                raise ConnectorRefused(f"Graph resolved {oid} to a different object id")
        if not upn:
            raise ConnectorRefused(f"could not resolve object id {oid} to a user principal name")
        self._consistent(entity, upn)
        forms = {upn.lower(), oid.lower()} | self.stack.entity_forms(entity)
        info = self.stack.lookup_forms("Account", forms)
        reason = check_resolved(info, f"{upn} ({oid})", auto=ctx.auto, approvers=ctx.approvers, top_tier=ctx.top_tier)
        if reason:
            raise ConnectorRefused(reason)
        if ctx.auto and not info.known:
            raise ConnectorRefused(f"{upn} has unknown criticality (not in the stack file): needs a human decision")
        return acted_id

    def _user_url(self, ctx: ActionContext, suffix: str = "") -> str:
        return f"{GRAPH}/users/{urllib.parse.quote(self._resolve(ctx), safe='@')}{suffix}"

    def revoke_sessions(self, ctx: ActionContext) -> str:
        self.call("POST", self._user_url(ctx, "/revokeSignInSessions"), key=ctx.key, scope=SCOPE)
        return f"revoke sessions {ctx.target.label}"

    def disable_user(self, ctx: ActionContext) -> str:
        self.call("PATCH", self._user_url(ctx), {"accountEnabled": False}, key=ctx.key, scope=SCOPE)
        return f"disable {ctx.target.label}"

    def require_password_reset(self, ctx: ActionContext) -> str:
        body = {"passwordProfile": {"forceChangePasswordNextSignIn": True}}
        self.call("PATCH", self._user_url(ctx), body, key=ctx.key, scope=SCOPE)
        return f"require password reset {ctx.target.label}"
