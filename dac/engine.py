"""Minimal Kusto REST client: the local emulator or a real Azure Data Explorer cluster.

Only the standard library is used so CI has nothing extra to install.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


class KustoError(RuntimeError):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]


class KustoEngine:
    """POSTs to /v1/rest/query.

    Emulator: url=http://localhost:8080, database=NetDefaultDB, no token.
    ADX (including the free cluster): url=https://<cluster>.<region>.kusto.windows.net,
    your database name, and a bearer token, for example from
    `az account get-access-token --resource https://<cluster>... --query accessToken -o tsv`.
    """

    def __init__(self, url: str, database: str = "NetDefaultDB", token: str | None = None, timeout: int = 60):
        self.url = url.rstrip("/")
        self.database = database
        self.token = token
        self.timeout = timeout

    def query(self, csl: str) -> QueryResult:
        body = json.dumps({"db": self.database, "csl": csl}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.url}/v1/rest/query",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"},
        )
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise KustoError(_error_message(exc)) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise KustoError(f"cannot reach {self.url}: {exc}") from None

        tables = payload.get("Tables") or []
        if not tables:
            raise KustoError("response had no result tables")
        primary = tables[0]
        return QueryResult(
            columns=[c["ColumnName"] for c in primary.get("Columns", [])],
            rows=primary.get("Rows", []),
        )

    def wait_ready(self, timeout: int = 300, interval: float = 3.0) -> None:
        """The emulator takes a while to start; poll until a trivial query works."""
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                if self.query("print ready=1").rows == [[1]]:
                    return
            except KustoError as exc:
                last = str(exc)
            time.sleep(interval)
        raise KustoError(f"engine not ready after {timeout}s: {last}")


def _error_message(exc: urllib.error.HTTPError) -> str:
    raw = exc.read().decode("utf-8", errors="replace")
    try:
        err = json.loads(raw).get("error", {})
        msg = err.get("@message") or err.get("message") or raw
    except (ValueError, AttributeError):
        msg = raw
    return f"HTTP {exc.code}: {msg.strip()[:2000]}"
