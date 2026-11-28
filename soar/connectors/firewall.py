"""Block a source address on the lab VPS.

The VPS runs a tiny agent in front of its firewall (nftables or ufw); this
connector speaks to it:

    POST {SOAR_FIREWALL_URL}/v1/blocks   {"ip": "203.0.113.50", "ttl_seconds": 86400, "comment": "..."}

The agent's base URL and its bearer token come from SOAR_FIREWALL_URL and
SOAR_FIREWALL_TOKEN, never from a file. Blocks always carry a TTL (default 24h)
so a mistaken block heals itself. The connector refuses addresses that must
never be blocked from here: private, loopback, link-local, multicast and
unspecified ranges.
"""

from __future__ import annotations

import ipaddress

from ..clock import parse_duration
from .base import ActionContext, Connector, ConnectorError

URL_ENV = "SOAR_FIREWALL_URL"
TOKEN_ENV = "SOAR_FIREWALL_TOKEN"


class FirewallConnector(Connector):
    name = "firewall"

    def block_ip(self, ctx: ActionContext) -> str:
        raw = ctx.target.entity.identifiers["Address"]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise ConnectorError(f"not an IP address: {raw!r}") from None
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
            # RFC 5737 documentation ranges are reserved but are what fictional data uses, so they pass.
            if not any(ip in ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")):
                raise ConnectorError(f"refusing to block {raw}: not a public address")
        ttl = int(parse_duration(ctx.params.get("ttl", "PT24H")).total_seconds())
        body = {"ip": str(ip), "ttl_seconds": ttl, "comment": f"SOAR incident {ctx.incident.number} {ctx.key}"}
        shown = f"env:{URL_ENV}/v1/blocks"   # the real URL is never logged
        if self.mode == "live":
            base = self.require_env(URL_ENV).rstrip("/")
            self.call("POST", shown, body, key=ctx.key, token=self.require_env(TOKEN_ENV), live_url=f"{base}/v1/blocks")
        else:
            self.call("POST", shown, body, key=ctx.key)
        return f"block {raw} for {ttl}s"
