"""Convert an OTRF Security-Datasets recording into a SecurityEvent sample.

https://github.com/OTRF/Security-Datasets publishes Windows event logs recorded
while known techniques ran in a lab. Using them as true-positive samples means
a rule is tested against telemetry somebody else captured, not only against
rows written by the rule's author.

The archive is read in memory (nothing is extracted to disk) and only the
fields that exist in schemas/tables/SecurityEvent.yaml are kept.
"""

from __future__ import annotations

import hashlib
import io
import json
import urllib.request
import zipfile
from pathlib import Path

from .rules import load_table_schemas

ACTIVITY = {
    4688: "4688 - A new process has been created.",
    4663: "4663 - An attempt was made to access an object.",
}
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024


def _read_archive(source: str) -> bytes:
    if source.startswith("https://"):
        with urllib.request.urlopen(source, timeout=60) as resp:
            data = resp.read(MAX_ARCHIVE_BYTES + 1)
    else:
        data = Path(source).read_bytes()
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ValueError("archive larger than 50 MB; refusing")
    return data


def _events(archive: bytes):
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for info in zf.infolist():
            if info.is_dir() or not info.filename.endswith(".json"):
                continue
            for line in zf.read(info).decode("utf-8", errors="replace").splitlines():
                line = line.strip()
                if line:
                    yield json.loads(line)


def _timestamp(event: dict) -> str:
    # OTRF uses "YYYY-MM-DD HH:MM:SS.fff" in UTC.
    raw = event.get("TimeCreated") or event.get("@timestamp") or ""
    raw = raw.replace(" ", "T").rstrip("Z")
    return raw + "Z"


def to_security_event(event: dict, columns: dict[str, str]) -> dict:
    row = {k: v for k, v in event.items() if k in columns and columns[k] == "string" and isinstance(v, str)}
    eid = int(event["EventID"])
    row.update(
        TimeGenerated=_timestamp(event),
        Computer=event.get("Hostname", ""),
        EventID=eid,
        Activity=ACTIVITY.get(eid, str(eid)),
        EventSourceName=event.get("SourceName", ""),
        Account=f"{event.get('SubjectDomainName', '')}\\{event.get('SubjectUserName', '')}",
    )
    if "NewProcessName" in event:
        row["Process"] = event["NewProcessName"].rsplit("\\", 1)[-1]
    # Drop the long human-readable Message and anything else the schema lacks.
    return {k: row[k] for k in columns if k in row}


def import_dataset(source: str, event_ids: list[int], contains: str | None, description: str) -> dict:
    archive = _read_archive(source)
    digest = hashlib.sha256(archive).hexdigest()
    columns = load_table_schemas()["SecurityEvent"]
    rows = []
    for ev in _events(archive):
        if ev.get("Channel") != "Security" or int(ev.get("EventID", -1)) not in event_ids:
            continue
        if contains and contains.lower() not in json.dumps(ev).lower():
            continue
        rows.append(to_security_event(ev, columns))
    rows.sort(key=lambda r: r["TimeGenerated"])
    return {
        "description": description,
        "provenance": f"otrf:{source} sha256:{digest}",
        "license": "OTRF Security-Datasets, MIT License",
        "tables": {"SecurityEvent": rows},
    }
