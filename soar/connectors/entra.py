"""Entra ID account containment through Microsoft Graph.

    POST  /v1.0/users/{id}/revokeSignInSessions    invalidate refresh tokens (User.RevokeSessions.All)
    PATCH /v1.0/users/{id}  {"accountEnabled": false}                         (User.EnableDisableAccount.All)
    PATCH /v1.0/users/{id}  {"passwordProfile": {"forceChangePasswordNextSignIn": true}}
                                                                              (User-PasswordProfile.ReadWrite.All)

`{id}` may be the object id or the user principal name; the entity's AadUserId
is preferred, then its UPN. Domain-only accounts (LAB\\labuser) that have no
Entra identity are refused here instead of sending a request that would 404.
"""

from __future__ import annotations

import urllib.parse

from ..config import Stack
from .base import ActionContext, Connector, ConnectorError

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPE = "https://graph.microsoft.com/.default"


def graph_user(entity, stack: Stack | None = None) -> str:
    """The exact Entra identity for an account entity. No searching: object id, a full UPN,
    a UPN our own stack file records for this account, or name + UPN suffix."""
    i = entity.identifiers
    if i.get("AadUserId"):
        return i["AadUserId"]
    if i.get("FullName") and "@" in i["FullName"]:
        return i["FullName"]
    if stack is not None and stack.lookup(entity).upn:
        return stack.lookup(entity).upn
    if i.get("Name") and i.get("UPNSuffix"):
        return f"{i['Name']}@{i['UPNSuffix']}"
    raise ConnectorError(f"account {entity.label} has no Entra identity (no object id or UPN) to act on")


class EntraConnector(Connector):
    name = "entra"

    def __init__(self, cfg, log, env, transport=None, stack: Stack | None = None):
        super().__init__(cfg, log, env, transport)
        self.stack = stack

    def _user_url(self, ctx: ActionContext, suffix: str = "") -> str:
        user = graph_user(ctx.target.entity, self.stack)
        return f"{GRAPH}/users/{urllib.parse.quote(user, safe='@')}{suffix}"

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
