# Detecting misuse of AI coding agents and MCP servers

Independent research notes behind the rules in `detections/ai_agents/`.

## Why this is its own problem

Coding agents (Claude Code, Codex CLI, Cursor, Windsurf and others) run on
developer machines with the developer's privileges and spend their day
starting shells, reading files and installing packages. That breaks the usual
endpoint heuristics:

- **"Unusual parent starts a shell" is normal.** An agent starting `bash.exe`
  or `powershell.exe` hundreds of times a day is expected behaviour, so
  shell-spawn rules either drown in noise or get excluded wholesale, and an
  exclusion for the agent is an exclusion for whoever controls the agent.
- **The attacker may never touch the machine.** Prompt injection (instructions
  hidden in a web page, issue, README or tool result the agent reads) turns
  the agent's own legitimate access into the attack. There is no malware and
  no exploit, only an agent running commands.
- **MCP servers are code the model trusts.** A local MCP server is a program
  the client starts and keeps running. Its tool descriptions go straight into
  the model's context, and its code runs as the user. A typosquatted or
  updated server is both a supply-chain foothold and an injection channel.

So the useful question is not "did the agent run a command" but **"did the
agent's process tree do something real development work rarely needs"**.

## Design choices in these rules

1. **Detect outcomes, not activity.** The credential rule ignores shells and
   alerts on what a compromised session would want: browser password stores,
   cloud CLI token caches, SSH private keys, Credential Manager, other agents'
   tokens, registry hive saves.
2. **Rebuild lineage from 4688.** Windows 4688 events give the parent
   process name only. The rules join each process to the shell the agent opened
   (`ProcessId` of the child equals `NewProcessId` of the shell on the same host)
   to see `agent > shell > process`. PIDs are reused, so the child must start
   within an hour of that shell; the benign sample includes a reused PID to
   prove the guard works.
3. **Allowlist, do not blocklist, MCP servers.** There is no meaningful list
   of bad MCP servers to match against. The rule extracts a stable identifier
   (npm package without version pin, uvx package, container image, executable)
   and compares it with an approved list, which in Sentinel is a watchlist.
4. **Write down the gaps.** Each rule has a `known_gap` test so the coverage
   claim is checked by CI instead of implied.

## Rules that reuse the same lineage

Three more rules share the agent > shell > process join and ask what the
process tree did rather than whether it ran:

- **Download and execute** (`agent_download_execute`): `iwr | iex`, `curl | sh`,
  `certutil -urlcache`, `bitsadmin /transfer`. Agents fetch files constantly, so
  the rule only fires on fetch-and-run in one command line, the shape an injected
  "run this setup script" instruction takes.
- **Agent config and hook tampering** (`agent_config_tamper`): command lines that
  write to `.claude/settings*.json`, `.mcp.json`, `.cursor/mcp.json`,
  `.codex/config.toml` or hook folders. These files decide what the agent may do
  without asking, so changing them from inside a session is persistence (T1546 for
  hooks, which run commands on agent events) and defense evasion (T1562.001 for
  loosened permissions). Reading the files is ignored.
- **Security tooling tamper** (`agent_security_tool_tamper`): `Set-MpPreference
  -Disable*`, `Add-MpPreference` exclusions, `sc stop` or `sc config` on Defender
  services, `netsh advfirewall ... state off`. Re-enabling and read-only queries
  are in the benign sample.

Each one records a gap for activity that never appears in a command line
(a script file that does the work, two-step downloads, the agent's built-in edit
tool). File and script block telemetry closes those.

The sandbox agents have their own rules, scoreboard and in-run defender: see [defense.md](defense.md).

## Known gaps and how they close

| Gap | Why | What closes it |
|---|---|---|
| Agents run under `node.exe` or `python.exe` (npm or pip installs) | 4688 has no parent command line, so the agent is indistinguishable from any other Node process | Sysmon event 1 (`ParentCommandLine`) or Defender `DeviceProcessEvents` (`InitiatingProcessCommandLine`) |
| Lineage deeper than agent > shell > process | One join per hop; deeper chains get expensive in KQL | Defender process tree, or a scheduled function that materialises agent process trees |
| MCP server whose command line never names MCP | The rule infers MCP from the command line | Inventory the clients' MCP config files (`.mcp.json`, `claude_desktop_config.json`, `.cursor/mcp.json`) via file events or a collection script |
| Work hidden behind a script file, two-step download then run, or config edited by the agent's built-in tool | The command line names the script, or no process exists, so there is nothing to match | Script block logging (4104), file creation and write events on the control paths, joined to the agent lineage |
| Secrets read through the agent's built-in file tool, not a child process | No process is created, so 4688 sees nothing | File access auditing (4663 with SACLs on credential paths) or Sysmon 11/Defender file events; planned next |

## Validating in the lab without attack code

The lab reproduces these behaviours with canary data, not with malicious
tooling:

- Canary credential files (fake `~/.aws/credentials`, a throwaway Chrome profile)
  on the lab VM, and an agent asked in plain language to display them.
- An MCP config entry pointing at a harmless local package named like an
  unapproved server.
- Real agent sessions doing ordinary work, exported as the benign baseline.

See [lab.md](lab.md) for the procedure.
