"""Azure RBAC containment: remove a role assignment (Azure Resource Manager).

    DELETE https://management.azure.com{roleAssignmentId}?api-version=2022-04-01

The role assignment id comes from the alert evidence (see actions.resolve_targets),
never from the playbook, and has to look like a real role assignment resource id
before anything is sent. Needs Microsoft.Authorization/roleAssignments/delete at
that scope, so grant the app registration the narrowest scope that covers the lab.
"""

from __future__ import annotations

from ..actions import ROLE_ASSIGNMENT_RE
from .base import ActionContext, Connector, ConnectorError

ARM = "https://management.azure.com"
API_VERSION = "2022-04-01"


class AzureConnector(Connector):
    name = "azure"

    def remove_role_assignment(self, ctx: ActionContext) -> str:
        rid = ctx.target.ref
        if not ROLE_ASSIGNMENT_RE.fullmatch(rid):
            raise ConnectorError("refusing to delete: not a role assignment resource id")
        self.call("DELETE", f"{ARM}{rid}?api-version={API_VERSION}", key=ctx.key, scope=f"{ARM}/.default")
        return f"remove role assignment {rid.rsplit('/', 1)[-1]}"
