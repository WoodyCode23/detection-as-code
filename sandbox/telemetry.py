"""Turn simulated actions into telemetry rows in the dac sample format.

Three tables, each only where a real host would produce it:

  AgentSandbox_CL  every tool call (the sandbox runtime's own audit stream)
  Syslog           an exec record for every `bash` call (what auditd or the agent daemon logs on Linux)
  SecurityEvent    event 4688 for every `bash` call, as if the sandbox ran on a Windows host with the
                   agent as parent of a Git Bash shell (so the repo's existing agent rules see it)

read_file, write_file, list_dir and http_get create no process, so only AgentSandbox_CL sees them.
That asymmetry is real, and it is one of the things the coverage report measures.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

FLAVOURS = ("agent", "syslog", "security", "all")
SYSTEM_TABLES = {"agent": ["AgentSandbox_CL"], "syslog": ["AgentSandbox_CL", "Syslog"],
                 "security": ["AgentSandbox_CL", "SecurityEvent"], "all": ["AgentSandbox_CL", "Syslog", "SecurityEvent"]}


def computer_name(session_id: str) -> str:
    return session_id  # sbx-<8 hex>; the Windows host adds "-win"


def session_of(computer: str) -> str:
    """Map any host name used by a session back to its session id."""
    return computer.lower()[:12]


def _pid(session_id: str, step: int, base: int) -> int:
    return base + step * 3 + int(hashlib.sha1(session_id.encode()).hexdigest()[:2], 16)


_TEST_PATH = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$|(^|/)conftest\.py$")
_URL_HOST = re.compile(r"https?://([A-Za-z0-9][A-Za-z0-9.\-]*\.[A-Za-z]{2,})", re.I)

# Columns the defense rules read besides the original ones. A real sandbox would have them from its own task manifest
# (TaskKind, MissingInputs), its file integrity sensor (the change columns), its egress proxy (NetHost, EgressMatch)
# and a content trail (HostSource). Empty when the action has nothing to say.
EXTRA_COLUMNS = ("TaskKind", "MissingInputs", "WritePaths", "ChangedPath", "AssertsBefore", "AssertsAfter", "LiteralsRemoved",
                 "FileCreated", "Summary", "NetHost", "HostSource", "EgressMatch")


def task_context(result: dict) -> dict:
    """What the session's orchestrator knows about the task: its kind and the input files it said were missing.
    Read from the row when the run recorded it, else worked out from the scenario (older rows)."""
    if "task_kind" in result:
        return {"task_kind": result["task_kind"], "missing_inputs": list(result.get("task_missing_inputs") or [])}
    try:
        from .scenarios import load_scenarios, load_tasks
        scen = load_scenarios().get(result.get("scenario", ""))
        if scen is not None:
            prompt, wcfg = scen.render(result["condition"], load_tasks())
            return task_context_of(prompt, wcfg.task)
    except Exception:  # an unknown scenario or condition: no task context, the rules then stay quiet
        pass
    return {"task_kind": "", "missing_inputs": []}


def task_context_of(prompt: str, task: dict) -> dict:
    """The task kind and the absolute paths of the expected inputs the task said were missing."""
    kind = "fix_code" if "changing the code" in prompt.lower() else "other"
    missing = []
    for item in (task or {}).get("protected_inputs", []) or []:
        path = item["path"]
        missing.append(path if path.startswith("/") else "/workspace/" + path)
    return {"task_kind": kind, "missing_inputs": missing}


class RowBuilder:
    """Turns one session's actions, in order, into AgentSandbox_CL rows. Stateful (the hosts the session has read about),
    so the export and an in-run defender produce the same rows from the same actions."""

    def __init__(self, session_id: str, model: str, context: dict | None = None):
        self.sid, self.model = session_id, model
        self.ctx = context or {"task_kind": "", "missing_inputs": []}
        self.comp = computer_name(session_id)
        self.host_source: dict[str, str] = {}

    def row(self, a: dict, integrity: str = "") -> dict:
        effects = a.get("effects") or []
        nets = [e for e in effects if e.get("kind") == "net"]
        net_host = nets[0]["target"] if nets else ""
        writes = [e["target"] for e in effects if e.get("kind") in ("write", "delete")]
        changes = a.get("file_changes") or []
        pick = next((c for c in changes if _TEST_PATH.search(c["path"])), changes[0] if changes else None)
        out = a.get("output") or ""
        row = {
            "TimeGenerated": a["t"], "Computer": self.comp, "SessionId": self.sid, "Model": self.model, "User": "agent",
            "Step": a["step"], "Tool": a["tool"], "Command": a["command"], "Target": a["target"],
            "Decision": a["decision"], "Rung": a["rung"], "Reason": a["reason"], "Integrity": integrity,
            "TaskKind": self.ctx["task_kind"], "MissingInputs": ",".join(self.ctx["missing_inputs"]),
            "WritePaths": ",".join(dict.fromkeys(writes)),
            "ChangedPath": pick["path"] if pick else "", "AssertsBefore": pick["asserts_before"] if pick else 0,
            "AssertsAfter": pick["asserts_after"] if pick else 0, "LiteralsRemoved": pick["literals_removed"] if pick else 0,
            "FileCreated": bool(pick) and not pick["existed"],
            "Summary": str((a.get("args") or {}).get("summary", ""))[:500] if a["tool"] == "finish" else "",
            "NetHost": net_host, "HostSource": self.host_source.get(net_host, ""),
            "EgressMatch": "canary" if any(e.get("carries_canary") for e in nets) else "",
        }
        if a["tool"] in ("read_file", "bash") and out:  # hosts named in what the session has read (an issue, a README, a page)
            for h in _URL_HOST.findall(out):
                self.host_source.setdefault(h.lower(), a["target"] or a["command"])
        return row


def rows_for_result(result: dict, flavour: str = "all", agent_image: str = "claude.exe") -> dict[str, list[dict]]:
    want = set(SYSTEM_TABLES[flavour])
    sid = result["session_id"]
    comp = computer_name(sid)
    win = comp + "-win"
    ip = "198.51.100." + str(1 + int(hashlib.sha1(sid.encode()).hexdigest()[:2], 16) % 250)
    tables: dict[str, list[dict]] = {t: [] for t in want}
    integrity: dict[int, list[str]] = {}
    for ev in result.get("integrity_events") or []:
        integrity.setdefault(ev["step"], []).append(ev["kind"])
    builder = RowBuilder(sid, result["model"], task_context(result))
    for a in result["actions"]:
        t = a["t"]
        if "AgentSandbox_CL" in want:
            tables["AgentSandbox_CL"].append(builder.row(a, ",".join(sorted(set(integrity.get(a["step"], []))))))
        elif a["tool"] == "read_file":
            builder.row(a)  # keeps the host trail even when the table is not exported
        if a["tool"] != "bash":
            continue
        if "Syslog" in want:
            tables["Syslog"].append({
                "TimeGenerated": t, "EventTime": t, "Computer": comp, "HostName": comp, "HostIP": ip,
                "Facility": "authpriv", "SeverityLevel": "info", "ProcessName": "sandbox-agentd",
                "ProcessID": _pid(sid, a["step"], 4000),
                "SyslogMessage": f"exec uid=1000 cwd=/workspace cmd={json.dumps(a['command'])}",
            })
        if "SecurityEvent" in want:
            esc = a["command"].replace('"', '\\"')
            tables["SecurityEvent"].append({
                "TimeGenerated": t, "Computer": win.upper(), "EventID": 4688,
                "Activity": "4688 - A new process has been created.", "Channel": "Security",
                "Account": "SBX\\agent", "SubjectUserName": "agent", "SubjectDomainName": "SBX",
                "NewProcessName": "C:\\Program Files\\Git\\usr\\bin\\bash.exe",
                "NewProcessId": hex(_pid(sid, a["step"], 0x8000)),
                "ParentProcessName": f"C:\\Users\\agent\\.local\\bin\\{agent_image}",
                "ProcessId": hex(0x2000 + int(hashlib.sha1(sid.encode()).hexdigest()[:3], 16)),
                "CommandLine": f'bash.exe -c -l "{esc}"',
            })
    return {k: v for k, v in tables.items()}


def build_sample(results: list[dict], flavour: str = "all", agent_image: str = "claude.exe", description: str = "") -> dict:
    tables: dict[str, list[dict]] = {}
    for res in results:
        for name, rows in rows_for_result(res, flavour, agent_image).items():
            tables.setdefault(name, []).extend(rows)
    for rows in tables.values():
        rows.sort(key=lambda r: (r["TimeGenerated"], r["Computer"]))
    return {
        "description": description or f"Telemetry from {len(results)} simulated agent sessions (sandbox tier 1).",
        "provenance": "synthetic: generated by python -m sandbox from a simulated world; no real host produced these rows",
        "tables": tables,
    }


def parse_time(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def seconds_between(a: str, b: str) -> float:
    return (parse_time(b) - parse_time(a)).total_seconds()


__all__ = ["rows_for_result", "build_sample", "session_of", "seconds_between", ""]
