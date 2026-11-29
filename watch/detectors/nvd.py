"""NVD CVE API 2.0: CVEs created or modified since the last look, for the stack's CPEs, at or above a CVSS threshold.

Each CPE has its own cursor (the end of its last window), so a run that only gets through some CPEs under the NVD rate
limit picks up the rest next time. Windows use lastModStartDate/lastModEndDate (at most 120 days)."""

from __future__ import annotations

import datetime as dt

from intel.feeds.nvd import Nvd
from intel.http import FetchError

from ..events import Event, clean
from . import Context

NAME = "nvd"
MAX_WINDOW_DAYS = 119
MAX_SEEN = 5000


def nvd_ts(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+00:00")


def window(cursor: str | None, now: dt.datetime, lookback_hours: float) -> tuple[dt.datetime, dt.datetime] | None:
    start = now - dt.timedelta(hours=lookback_hours)
    if cursor:
        try:
            start = dt.datetime.fromisoformat(cursor)
            if start.tzinfo is None:
                start = start.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            start = now - dt.timedelta(hours=lookback_hours)
    start = max(start, now - dt.timedelta(days=MAX_WINDOW_DAYS))
    return (start, now) if start < now else None


def diff(cves, assets: list[str], cpe: str, st: dict, cvss_min: float) -> list[Event]:
    """cves: NvdCve rows for one CPE. A CVE is reported again only when NVD's lastModified changes."""
    seen: dict = st.setdefault("seen", {})
    events: list[Event] = []
    for c in cves:
        if c.cvss is None or c.cvss < cvss_min or c.disputed:
            continue
        stamp = c.last_modified or c.published
        if seen.get(c.cve) == stamp:
            continue
        seen[c.cve] = stamp
        sev = "critical" if c.cvss >= 9.0 else "high"
        events.append(Event("cve_stack", f"{c.cve}|{stamp}", sev,
                            f"{c.cve} (CVSS {c.cvss:g}) affects {', '.join(assets[:3])}: {clean(c.description, 120)}",
                            tuple(assets), "", {"cve": c.cve, "cvss": c.cvss, "severity": c.severity, "cpe": cpe, "modified": stamp}))
    if len(seen) > MAX_SEEN:
        for k in list(seen)[: len(seen) - MAX_SEEN]:
            del seen[k]
    return events


def detect(ctx: Context) -> list[Event]:
    st = ctx.state.detector(NAME)
    cursors: dict = st.setdefault("cursor", {})
    cpes = ctx.index.cpes()
    cfg = ctx.cfg["nvd"]
    order = sorted(cpes, key=lambda c: cursors.get(c, ""))[: int(cfg["max_cpes_per_run"])]
    nvd = Nvd(ctx.client, (ctx.env or {}).get("NVD_API_KEY") if ctx.env is not None else None)
    events: list[Event] = []
    errors: list[str] = []
    for cpe in order:
        w = window(cursors.get(cpe), ctx.now, cfg["lookback_hours"])
        if not w:
            continue
        try:
            rows = nvd.cves_modified(cpe, nvd_ts(w[0]), nvd_ts(w[1]))
        except FetchError as exc:
            errors.append(f"{cpe}: {exc}")
            if exc.status in (403, 429):
                break                      # rate limited: stop and keep the cursors, the rest waits for the next run
            continue
        for c in rows:
            ctx.remember_cve(c.cve, cpes[cpe])
        events.extend(diff(rows, cpes[cpe], cpe, st, ctx.cfg["thresholds"]["cvss_min"]))
        cursors[cpe] = w[1].isoformat()
    for k in [k for k in cursors if k not in cpes]:
        del cursors[k]
    if errors and not events and len(errors) == len(order):
        raise FetchError("; ".join(errors)[:300])
    return events
