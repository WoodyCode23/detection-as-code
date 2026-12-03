"""Small shared helpers: validators, atomic file writes, time parsing."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")          # plan names
WORKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")  # worker names
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")

PKG_ROOT = Path(__file__).resolve().parent.parent
OUT_DIRNAME = "nightops-out"


def out_dir(root: Path | None = None) -> Path:
    return Path(root or Path.cwd()) / OUT_DIRNAME


REPLACE_TRIES = 20


def replace_with_retry(src, dst, tries: int = REPLACE_TRIES, sleep=time.sleep) -> None:
    """os.replace, retried. On Windows the rename fails with "Access is denied" while another program (the console, a
    status poll, an antivirus scan) has the target open for a moment; one such failure once stopped the controller."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            sleep(min(0.05 * (i + 1), 0.5))


def atomic_write_json(path: Path, data) -> None:
    """Write then rename, so a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=1)
            fh.write("\n")
        replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def parse_iso(text: str) -> float:
    """ISO 8601 text to epoch seconds. A time without a zone is local time. Raises ValueError."""
    if not isinstance(text, str) or len(text) > 64:
        raise ValueError("bad timestamp")
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def next_occurrence(ts: float, hhmm: str) -> float:
    """The next local HH:MM strictly after epoch `ts`."""
    from datetime import timedelta
    when = datetime.fromtimestamp(ts)
    h, m = (int(x) for x in hhmm.split(":"))
    target = when.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= when:
        target += timedelta(days=1)
    return target.timestamp()
