"""Turn sample rows into KQL `datatable` literals and build the test query.

The rule query runs unchanged. Each table it reads is shadowed by a `let`
binding holding the sample rows, so the query sees the sample instead of a
real workspace table:

    let SecurityEvent = datatable(TimeGenerated:datetime, ...)[ ... ];
    <rule query>

That keeps tests stateless (no ingestion, nothing to clean up), lets them run
in parallel, and works the same on the Kusto emulator and on a real ADX cluster.
"""

from __future__ import annotations

import json
import math
from datetime import datetime

KQL_TYPES = {"string", "int", "long", "real", "bool", "datetime", "timespan", "guid", "dynamic"}


class SampleError(ValueError):
    pass


def _string_literal(value: str) -> str:
    # Verbatim string: backslashes are literal (Windows paths stay readable),
    # a double quote is written twice.
    if any(ord(c) < 0x20 for c in value):
        raise SampleError(f"control characters are not allowed in sample strings: {value!r}")
    return '@"' + value.replace('"', '""') + '"'


def literal(value, kql_type: str) -> str:
    """Render one Python value as a KQL scalar literal of the given type."""
    if kql_type not in KQL_TYPES:
        raise SampleError(f"unknown KQL type {kql_type!r}")

    if value is None:
        # KQL strings cannot be null; the empty string is what Log Analytics stores.
        return '""' if kql_type == "string" else f"{kql_type}(null)"

    if kql_type == "string":
        if not isinstance(value, str):
            raise SampleError(f"expected a string, got {value!r}")
        return _string_literal(value)

    if kql_type in ("int", "long"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise SampleError(f"expected an integer, got {value!r}")
        return f"{kql_type}({value})"

    if kql_type == "real":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise SampleError(f"expected a finite number, got {value!r}")
        return f"real({value})"

    if kql_type == "bool":
        if not isinstance(value, bool):
            raise SampleError(f"expected true/false, got {value!r}")
        return "true" if value else "false"

    if kql_type == "datetime":
        if not isinstance(value, str):
            raise SampleError(f"expected an ISO 8601 timestamp, got {value!r}")
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SampleError(f"bad timestamp {value!r}: {exc}") from exc
        return f"datetime({value})"

    if kql_type in ("timespan", "guid"):
        if not isinstance(value, str) or not all(c.isalnum() or c in "-:." for c in value):
            raise SampleError(f"bad {kql_type} {value!r}")
        return f"{kql_type}({value})"

    # dynamic: any JSON value
    return "dynamic(" + json.dumps(value, ensure_ascii=True) + ")"


def datatable(columns: dict[str, str], rows: list[dict], table: str = "?") -> str:
    """Build `datatable(col:type, ...)[v, v, ...]` from row dicts."""
    unknown = sorted({k for r in rows for k in r} - set(columns))
    if unknown:
        raise SampleError(f"{table}: columns not in schemas/tables/{table}.yaml: {', '.join(unknown)}")
    header = ", ".join(f"{name}:{kql_type}" for name, kql_type in columns.items())
    values = []
    for i, row in enumerate(rows):
        try:
            values.append(", ".join(literal(row.get(name), t) for name, t in columns.items()))
        except SampleError as exc:
            raise SampleError(f"{table} row {i}: {exc}") from exc
    body = ",\n    ".join(values)
    return f"datatable({header})[\n    {body}\n]" if values else f"datatable({header})[]"


def build_test_query(query: str, tables: list[str], schemas: dict[str, dict[str, str]], sample: dict) -> str:
    """Prefix the rule query with one `let` per table it reads."""
    sample_tables = sample.get("tables", {})
    extra = sorted(set(sample_tables) - set(tables))
    if extra:
        raise SampleError(f"sample has tables the rule does not declare in data_sources: {', '.join(extra)}")
    lets = []
    for table in tables:
        if table not in schemas:
            raise SampleError(f"no column schema for table {table} (add schemas/tables/{table}.yaml)")
        lets.append(f"let {table} = {datatable(schemas[table], sample_tables.get(table, []), table)};")
    return "\n".join(lets) + "\n" + query.strip()
