"""Shared plumbing for connectors: modes, the request log, credentials, the transport.

The rules every connector follows (docs/response-design.md, principle 3):

* `dry_run` is the default. A dry-run call sends nothing and records the exact
  request it WOULD send: method, URL and JSON body.
* `live` needs two things at once: `mode: live` for that connector in the
  config file, and credentials in environment variables. Missing either is an
  error, never a quiet fallback to dry-run (and never a guess).
* Secrets are never written anywhere: not into config, not into the request
  log, not into the audit log. Authorization headers are added at send time
  and are not part of the recorded request. Webhook URLs are secrets too, so
  they appear in the log as `env:NAME`.
* SOAR_FORCE_DRY_RUN=1 forces every connector to dry-run whatever the config says.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping, Protocol

from ..audit import redact

DRY_RUN, LIVE = "dry_run", "live"
FORCE_DRY_RUN_ENV = "SOAR_FORCE_DRY_RUN"


class ConnectorConfigError(RuntimeError):
    """Live mode was asked for but the configuration or credentials are not there."""


class ConnectorError(RuntimeError):
    """The remote API refused or failed."""


class ConnectorRefused(ConnectorError):
    """The connector declined to act because the target is not what the guards approved
    (ambiguous or mismatched lookup, protected machine). The engine escalates instead of failing."""


@dataclass
class PlannedRequest:
    connector: str
    method: str
    url: str                    # URL template: lookups that only happen at send time stay as {placeholders}
    body: dict | None
    mode: str
    key: str = ""               # idempotency key of the engine step that caused it
    vars: dict = field(default_factory=dict)  # explanation of any {placeholder} left in the URL

    def to_dict(self) -> dict:
        d = {"connector": self.connector, "method": self.method, "url": self.url, "body": self.body,
             "mode": self.mode, "key": self.key}
        if self.vars:
            d["vars"] = self.vars
        return d


class RequestLog:
    """Everything connectors did or would have done. Entries are stored already redacted."""

    def __init__(self):
        self.entries: list[PlannedRequest] = []

    def record(self, req: PlannedRequest) -> PlannedRequest:
        safe = PlannedRequest(req.connector, req.method, redact(req.url), redact(req.body), req.mode,
                              req.key, redact(req.vars))
        self.entries.append(safe)
        return safe

    def record_console(self, connector: str, text: str, mode: str, key: str = "") -> None:
        self.record(PlannedRequest(connector, "PRINT", "console", {"text": text}, mode, key))

    def __len__(self) -> int:
        return len(self.entries)

    def since(self, index: int) -> list[PlannedRequest]:
        return self.entries[index:]


@dataclass
class Response:
    status: int
    body: dict


class Transport(Protocol):
    def send(self, method: str, url: str, headers: dict, data: bytes | None) -> Response: ...


class UrllibTransport:
    def __init__(self, timeout: int = 30):
        self.timeout = timeout

    def send(self, method: str, url: str, headers: dict, data: bytes | None) -> Response:
        if not url.lower().startswith("https://"):
            raise ConnectorConfigError("live calls must use https")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return Response(resp.status, json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raise ConnectorError(f"{method} {urllib.parse.urlsplit(url).netloc}: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise ConnectorError(f"{method} {urllib.parse.urlsplit(url).netloc}: {exc}") from None


class Connector:
    name = ""

    def __init__(self, cfg: dict | None, log: RequestLog, env: Mapping[str, str], transport: Transport | None = None):
        self.cfg = cfg or {}
        self.log = log
        self.env = env
        self._transport = transport
        mode = self.cfg.get("mode", DRY_RUN)
        if mode not in (DRY_RUN, LIVE):
            raise ConnectorConfigError(f"{self.name}: mode must be dry_run or live, got {mode!r}")
        self._mode = mode

    @property
    def mode(self) -> str:
        if self.env.get(FORCE_DRY_RUN_ENV) == "1":
            return DRY_RUN
        return self._mode

    @property
    def transport(self) -> Transport:
        if self._transport is None:
            self._transport = UrllibTransport()
        return self._transport

    # credentials ---------------------------------------------------------
    def bearer(self, scope: str) -> str:
        """A bearer token for `scope`, from the environment only.

        Either SOAR_TOKEN_<CONNECTOR> (a token fetched by `az account get-access-token` or similar),
        or an app registration: AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET (client credentials flow).
        """
        direct = self.env.get(f"SOAR_TOKEN_{self.name.upper()}")
        if direct:
            return direct
        tenant, client, secret = (self.env.get(k) for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET"))
        if not (tenant and client and secret):
            raise ConnectorConfigError(
                f"{self.name}: live mode needs SOAR_TOKEN_{self.name.upper()} or "
                "AZURE_TENANT_ID + AZURE_CLIENT_ID + AZURE_CLIENT_SECRET in the environment")
        form = urllib.parse.urlencode({
            "grant_type": "client_credentials", "client_id": client, "client_secret": secret, "scope": scope,
        }).encode("ascii")
        resp = self.transport.send(
            "POST", f"https://login.microsoftonline.com/{urllib.parse.quote(tenant)}/oauth2/v2.0/token",
            {"Content-Type": "application/x-www-form-urlencoded"}, form)
        token = resp.body.get("access_token")
        if not token:
            raise ConnectorError(f"{self.name}: token endpoint returned no access_token")
        return token

    def require_env(self, name: str) -> str:
        value = self.env.get(name)
        if not value:
            raise ConnectorConfigError(f"{self.name}: live mode needs {name} in the environment")
        return value

    # the one place requests go out --------------------------------------
    def call(self, method: str, url: str, body: dict | None = None, *, key: str = "", scope: str | None = None,
             vars: dict | None = None, live_url: str | None = None, headers: dict | None = None,
             token: str | None = None, log_body: dict | None = None) -> Response:
        """Record the request; send it only in live mode.

        `url` is what gets logged (a template, or `env:NAME` for secret webhook URLs).
        `live_url` is what is actually requested when it differs from `url`.
        `log_body` is logged instead of `body` when the real body holds credentials (decision tokens).
        """
        self.log.record(PlannedRequest(self.name, method, url, body if log_body is None else log_body, self.mode, key, vars or {}))
        if self.mode == DRY_RUN:
            return Response(200, {"dry_run": True})
        hdrs = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
        if token or scope:
            hdrs["Authorization"] = f"Bearer {token or self.bearer(scope)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        return self.transport.send(method, live_url or url, hdrs, data)


@dataclass
class ActionContext:
    """What a connector method gets: the incident, one resolved target, the playbook's params."""
    incident: "object"           # soar.model.Incident
    target: "object"             # soar.actions.Target
    params: dict
    key: str                     # idempotency key of this step
    now: "object"                # datetime
    note: str = ""               # free text the engine wants in the comment/audit field of the API call
    auto: bool = False           # an automatic (no human) containment
    approvers: int = 0           # distinct authenticated approvers behind this containment
    top_tier: bool = False       # approved by the playbook's top tier
