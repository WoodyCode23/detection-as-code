"""Analyst verdicts back into the detection repo.

false_positive        -> a DRAFT benign sample in the rule samples format, plus a short
                         tuning note. Sanitised: hostnames, accounts and UPNs become
                         fictional lab values, public IPv4 addresses become RFC 5737
                         documentation addresses. The draft is checked with
                         dac.hygiene.public_ips (and the private denylist, if any)
                         and refused if anything survives.
benign_true_positive  -> a DRAFT suppression with an expiry that can never exceed the
                         playbook's suppression_max, plus a suggestion to fix the cause
                         (for example add the server to the approved list) instead.

Nothing here commits, pushes or edits a rule. Output goes to an output directory
(default soar-out/, gitignored) for a human to review and copy into the repo.
The benign sample is expected to FAIL `dac test` until the rule is tuned: it is
real telemetry the rule currently fires on, and making it quiet is the fix.
The suppression draft keeps real identifiers (it has to name what to suppress),
so it is marked do-not-commit.
"""

from __future__ import annotations

import ipaddress
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from dac import hygiene
from dac.kql import SampleError, build_test_query
from dac.rules import Rule, load_rules, load_table_schemas

from .clock import iso
from .model import Incident

DEFAULT_OUT = Path("soar-out")

HOST_COLUMNS = {"Computer", "HostName", "DeviceName", "ShellComputer", "Hostname"}
USER_COLUMNS = {"SubjectUserName", "TargetUserName", "AccountName", "InitiatingProcessAccountName", "UserName"}
DOMAIN_COLUMNS = {"SubjectDomainName", "TargetDomainName", "AccountDomain", "NTDomain"}
UPN_COLUMNS = {"UserPrincipalName", "Caller", "UserId", "InitiatingProcessAccountUpn", "AccountUpn"}
GENERIC_USER_DIRS = {"public", "default", "default user", "all users", "defaultuser0"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
SID_RE = re.compile(r"S-1-5-21-\d+-\d+-\d+(?:-\d+)?")
USERS_DIR_RE = re.compile(r"(?i)(\\Users\\)([^\\\s\"'<>|]+)")
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
SUPPRESSION_HINTS = {"ApprovedMcpServers": "ServerId"}   # watchlist/list name -> alert column holding the entry


class SanitiseError(RuntimeError):
    pass


class Sanitiser:
    """Consistent replacement: the same real value always maps to the same fictional one."""

    def __init__(self, incident: Incident):
        self.hosts: dict[str, str] = {}
        self.users: dict[str, str] = {}
        self.domains: dict[str, str] = {}
        self.emails: dict[str, str] = {}
        self.sids: dict[str, str] = {}
        self.ips: dict[str, str] = {}
        self._learn(incident)

    # fictional name generators --------------------------------------------
    def _host(self, real: str) -> str:
        key = real.lower()
        short = key.split(".")[0]
        if key not in self.hosts:
            if short.startswith("lab-"):
                self.hosts[key] = real
            else:
                taken = {v.lower() for v in self.hosts.values()}
                n = 11
                while f"lab-win{n}" in taken:
                    n += 1
                self.hosts[key] = f"LAB-WIN{n}"
        return self.hosts[key]

    def _user(self, real: str) -> str:
        key = real.lower()
        if key not in self.users:
            if re.fullmatch(r"labuser\d*|labadmin", key):
                self.users[key] = real
            else:
                taken = {v.lower() for v in self.users.values()}
                n = 1
                while (f"labuser{n}" if n > 1 else "labuser") in taken:
                    n += 1
                self.users[key] = f"labuser{n}" if n > 1 else "labuser"
        return self.users[key]

    def _domain(self, real: str) -> str:
        key = real.lower()
        if key not in self.domains:
            if re.fullmatch(r"lab\d*", key):
                self.domains[key] = real
            else:
                taken = {v.lower() for v in self.domains.values()}
                n = 1
                while (f"lab{n}" if n > 1 else "lab") in taken:
                    n += 1
                self.domains[key] = f"LAB{n}" if n > 1 else "LAB"
        return self.domains[key]

    def _email(self, real: str) -> str:
        key = real.lower()
        if key not in self.emails:
            local, _, domain = key.partition("@")
            if domain == "lab.test" and re.fullmatch(r"labuser\d*|labadmin", local):
                self.emails[key] = real
            else:
                self.emails[key] = f"{self._user(local)}@lab.test"
        return self.emails[key]

    def _sid(self, real: str) -> str:
        if real not in self.sids:
            self.sids[real] = f"S-1-5-21-1111111111-2222222222-3333333333-{1001 + len(self.sids)}"
        return self.sids[real]

    def _ip(self, real: str) -> str:
        if real not in self.ips:
            n = len(self.ips)
            net = DOC_NETS[n % 3]
            self.ips[real] = str(net.network_address + 1 + (n // 3) % 250)
        return self.ips[real]

    # learning the names that appear -----------------------------------------
    def _learn(self, incident: Incident) -> None:
        for e in incident.entities:
            i = e.identifiers
            if e.type == "Host":
                self._host(i.get("HostName", "")) if i.get("HostName") else None
            if e.type == "Account":
                if i.get("Name"):
                    self._user(i["Name"])
                if i.get("NTDomain"):
                    self._domain(i["NTDomain"])
                if "@" in i.get("FullName", ""):
                    self._email(i["FullName"])
        for alert in incident.alerts:
            for row in alert.rows:
                self.learn_row(row)

    def learn_row(self, row: dict) -> None:
        for col, val in row.items():
            if not isinstance(val, str) or not val:
                continue
            if col in HOST_COLUMNS:
                self._host(val)
            elif col in USER_COLUMNS:
                self._user(val)
            elif col in DOMAIN_COLUMNS:
                self._domain(val)
            elif col in UPN_COLUMNS and "@" in val:
                self._email(val)
            elif col == "Account" and "\\" in val:
                dom, _, user = val.partition("\\")
                self._domain(dom)
                self._user(user)
            for m in EMAIL_RE.findall(val):
                self._email(m)

    # applying ------------------------------------------------------------
    def _names_regex(self):
        pairs = {}
        for table in (self.emails, self.hosts, self.users, self.domains):
            for real in table:
                pairs[real.lower()] = table[real]
        # host short names too: "LAB-DC01.corp" and "lab-dc01" are the same machine
        for real, fake in list(self.hosts.items()):
            pairs.setdefault(real.split(".")[0], fake.split(".")[0])
        if not pairs:
            return None, pairs
        alt = "|".join(re.escape(k) for k in sorted(pairs, key=len, reverse=True))
        return re.compile(rf"(?<![A-Za-z0-9_])(?:{alt})(?![A-Za-z0-9_])", re.IGNORECASE), pairs

    def text(self, s: str) -> str:
        for m in EMAIL_RE.findall(s):
            self._email(m)
        s = SID_RE.sub(lambda m: self._sid(m.group(0)), s)
        s = USERS_DIR_RE.sub(
            lambda m: m.group(0) if m.group(2).lower() in GENERIC_USER_DIRS else m.group(1) + self._user(m.group(2)), s)
        regex, pairs = self._names_regex()
        if regex:
            s = regex.sub(lambda m: pairs[m.group(0).lower()], s)
        return hygiene.IPV4.sub(lambda m: m.group(0) if hygiene.ip_allowed(m.group(1)) else self._ip(m.group(1)), s)

    def value(self, v):
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, dict):
            return {k: self.value(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.value(x) for x in v]
        return v


def _rules_by_id(rules) -> dict[str, Rule]:
    return {r.id: r for r in (rules if rules is not None else load_rules())}


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))   # UTF-8, no BOM, LF


def build_benign_sample(incident: Incident, rules=None) -> tuple[dict, list[str], Rule | None]:
    """Sanitised sample dict, the columns dropped because the table schema lacks them, and the rule."""
    by_id = _rules_by_id(rules)
    schemas = load_table_schemas()
    san = Sanitiser(incident)
    tables: dict[str, list] = {}
    dropped: set[str] = set()
    rule = None
    for alert in incident.alerts:
        rule = rule or by_id.get(alert.rule_id)
        r = by_id.get(alert.rule_id)
        table = alert.table or (r.tables[0] if r else "")
        if not table:
            raise SanitiseError("alert has no table and the rule is unknown: cannot place its rows in a sample")
        cols = schemas.get(table)
        if cols is None:
            raise SanitiseError(f"no column schema for {table}")
        event_ids = (r.data["data_sources"][0].get("event_ids") if r else None) or []
        for row in alert.rows:
            kept = {k: v for k, v in row.items() if k in cols}
            dropped |= set(row) - set(cols)
            if "EventID" in cols and "EventID" not in kept and len(event_ids) == 1:
                kept["EventID"] = event_ids[0]   # rules filter on it; the projected alert row no longer carries it
            tables.setdefault(table, []).append(san.value(kept))
    if not tables:
        raise SanitiseError("incident has no alert rows to build a sample from")
    sample = {
        "description": (f"Benign activity that fired '{rule.name if rule else 'a rule'}' (incident {incident.number}, "
                        "analyst verdict: false positive). Hostnames, accounts and public addresses are replaced with lab values."),
        "provenance": f"lab:incident {incident.number} (draft from analyst verdict)",
        "tables": tables,
    }
    text = json.dumps(sample, indent=2)
    leaked = hygiene.public_ips(text)
    if leaked:
        raise SanitiseError(f"public IP address survived sanitising: {', '.join(leaked)}")
    low = text.lower()
    if any(term in low for term in hygiene.load_denylist()):
        raise SanitiseError("sanitised sample still contains a term from the private denylist")
    if rule is not None:
        try:
            build_test_query(rule.query, rule.tables, schemas, sample)
        except SampleError as exc:
            raise SanitiseError(f"draft sample does not fit the rule's tables: {exc}") from None
    return sample, sorted(dropped), rule


def _common_values(rows: list[dict]) -> list[str]:
    if not rows:
        return []
    out = []
    for col in rows[0]:
        vals = {json.dumps(r.get(col), sort_keys=True) for r in rows}
        if len(vals) == 1 and col not in ("TimeGenerated", "EventID") and len(vals.pop()) < 120:
            out.append(col)
    return out


def draft_benign_sample(incident: Incident, out_dir: Path | str = DEFAULT_OUT, rules=None,
                        analyst: str = "") -> list[Path]:
    sample, dropped, rule = build_benign_sample(incident, rules)
    base = Path(out_dir) / f"incident-{incident.number}"
    sample_path = base / "samples" / f"benign_fp_incident_{incident.number}.json"
    _write_text(sample_path, json.dumps(sample, indent=2) + "\n")

    rows = [r for rs in sample["tables"].values() for r in rs]
    lines = [f"# Tuning note: incident {incident.number}", ""]
    if rule:
        lines += [f"Rule: {rule.name} (`{rule.id}`), `{rule.rel_path}/rule.yaml`"]
    lines += [f"Verdict: false positive{(' by ' + analyst) if analyst else ''}. "
              f"Draft sample: `samples/{sample_path.name}` ({len(rows)} row(s), sanitised).", "",
              "## What to do", "",
              "1. Review the draft sample for anything still identifying, then copy it into the rule's `samples/` folder.",
              "2. Add it to the rule's `tests:` as a `benign` test, for example:", "",
              "   ```yaml", f"   - name: Benign look-alike from incident {incident.number}", "     kind: benign",
              f"     sample: samples/{sample_path.name}", "   ```", "",
              "3. `python -m dac test` now FAILS on it: the rule fires on this activity. Tune the query until it is quiet,",
              "   and keep every true-positive sample firing. Tune by narrowing the condition, never by excluding a whole host or account.", ""]
    common = _common_values(rows)
    if common and len(rows) > 1:
        lines += ["Columns with one value across all rows (candidate narrowing dimensions): " + ", ".join(f"`{c}`" for c in common), ""]
    if rule and rule.data.get("false_positives"):
        lines += ["The rule already documents these causes; check whether this is a new one:"]
        lines += [f"- {' '.join(str(fp).split())}" for fp in rule.data["false_positives"]] + [""]
    if dropped:
        lines += ["Alert columns not in the table schema, left out of the sample: " + ", ".join(f"`{c}`" for c in dropped), ""]
    note_path = base / "tuning-note.md"
    _write_text(note_path, "\n".join(lines))
    return [sample_path, note_path]


def clamp_suppression(requested: timedelta | None, maximum: timedelta) -> timedelta:
    """The suppression period: what was asked for, never more than the playbook allows, never zero."""
    if maximum <= timedelta(0):
        raise ValueError("suppression_max must be positive")
    if requested is None:
        return maximum
    if requested <= timedelta(0):
        raise ValueError("suppression period must be positive")
    return min(requested, maximum)


def suppression_suggestions(rule: Rule | None, incident: Incident) -> list[str]:
    out = []
    if rule is None:
        return out
    for name, column in SUPPRESSION_HINTS.items():
        if name in rule.query:
            values = sorted({str(r[column]) for a in incident.alerts for r in a.rows if r.get(column)})
            for v in values:
                out.append(f"Better than a suppression: add `{v}` to the {name} list the rule reads, "
                           "if it really is approved. Then the rule stays quiet for it without a time limit to forget.")
    return out


def draft_suppression(incident: Incident, now: datetime, suppression_max: timedelta, out_dir: Path | str = DEFAULT_OUT,
                      requested: timedelta | None = None, rules=None, approver: str = "") -> tuple[Path, dict]:
    period = clamp_suppression(requested, suppression_max)
    expires = now + period
    assert expires <= now + suppression_max   # the invariant the whole feature exists for
    by_id = _rules_by_id(rules)
    rule = next((by_id[a.rule_id] for a in incident.alerts if a.rule_id in by_id), None)
    doc = {
        "status": "DRAFT: review before use. Contains real identifiers, do not commit.",
        "incident": incident.number,
        "rule_id": rule.id if rule else (incident.rule_ids[0] if incident.rule_ids else None),
        "rule_name": rule.name if rule else None,
        "reason": "benign true positive (analyst verdict)",
        "approved_by": approver or None,
        "created": iso(now),
        "expires": iso(expires),
        "max_allowed_period": f"{int(suppression_max.total_seconds() // 86400)} days",
        "scope": [{"type": e.type, **e.identifiers} for e in incident.entities if e.type in ("Host", "Account", "IP")],
        "suggestions": suppression_suggestions(rule, incident),
    }
    path = Path(out_dir) / f"incident-{incident.number}" / "suppression-draft.yaml"
    _write_text(path, yaml.safe_dump(doc, sort_keys=False, allow_unicode=False))
    return path, doc
