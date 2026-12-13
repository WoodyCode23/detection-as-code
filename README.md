# Detection as Code: Sentinel KQL with tests

[![detections](https://github.com/WoodyCode23/detection-as-code/actions/workflows/detections.yml/badge.svg)](https://github.com/WoodyCode23/detection-as-code/actions/workflows/detections.yml)

Microsoft Sentinel detection rules written as code, with every rule proven by
automated tests. **A rule cannot merge unless it fires on real attack telemetry
and stays quiet on normal activity.** The focus area is detecting misuse of
**AI coding agents and MCP servers** on endpoints.

## In 30 seconds

- **Rules are files.** Each rule is one YAML file: the KQL query, MITRE ATT&CK
  mapping, severity, entity mappings, false-positive notes and analyst triage
  steps. ([format](docs/rule-format.md))
- **Every rule ships with evidence.** Each has a true-positive sample (attack
  telemetry), a benign sample (look-alike normal activity), and where honest, a
  known-gap sample that documents what the rule misses.
- **CI runs the real query engine.** GitHub Actions starts Microsoft's Kusto
  emulator in Docker, runs every rule against its samples, and fails the build
  on a missed detection, a false positive, or a broken entity mapping.
- **AI agent detections.** Rules for coding agents reaching for credentials and
  for MCP servers nobody approved. ([research notes](docs/ai-agent-detections.md))

## Rules

| Rule | Severity | ATT&CK | What it catches |
|---|---|---|---|
| [AI coding agent touching credential stores](detections/ai_agents/agent_credential_store_access/rule.yaml) | High | T1555, T1552, T1003.002 | A process started by Claude Code, Codex, Cursor or Windsurf (or by a shell they opened) reading browser passwords, cloud tokens, SSH keys or Credential Manager |
| [Unapproved MCP server launched by an AI agent](detections/ai_agents/unexpected_mcp_server/rule.yaml) | Medium | T1195.002, T1059 | An AI client starting an MCP server (npm, uvx, container) that is not on the approved list |
| [LSASS dump via comsvcs.dll MiniDump](detections/windows/credential_access/lsass_dump_comsvcs/rule.yaml) | High | T1003.001 | The living-off-the-land LSASS dump, by export name or ordinal, including renamed rundll32. Tested against a public OTRF recording of the Atomic Red Team test |

Full generated list with test counts: [docs/catalog.md](docs/catalog.md).

## How a rule is tested

```
rule.yaml (KQL + metadata)        samples/*.json (rows for SecurityEvent, ...)
          \                              /
           \   dac turns each sample into a KQL datatable and
            \  shadows the real table name with it:
             \   let SecurityEvent = datatable(...)[ ...rows... ];
              \  <the rule query, unchanged>
               v
     Kusto emulator (Docker, in CI)  or  Azure Data Explorer
               |
               v
  true_positive  must return >= 1 row     (else: missed detection)
  benign         must return 0 rows       (else: false positive)
  known_gap      must return 0 rows       (else: gap closed, reclassify the test)
  entity mapping columns must exist in the output (else Sentinel drops entities)
```

The query that runs in CI is byte-for-byte the query that runs in Sentinel. No
ingestion, nothing to clean up, and tests run in parallel.

## Run it yourself

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m pytest -q          # tooling unit tests
python -m dac lint           # schema, samples, hygiene (offline)

docker run -d -e ACCEPT_EULA=Y -p 8080:8080 mcr.microsoft.com/azuredataexplorer/kustainer-linux:latest
python -m dac test           # every rule against its samples
python -m dac test --rule mcp
```

Against a real Azure Data Explorer cluster (the free cluster works):

```bash
export KUSTO_ACCESS_TOKEN=$(az account get-access-token --resource https://<cluster>.kusto.windows.net --query accessToken -o tsv)
python -m dac test --engine adx --url https://<cluster>.kusto.windows.net --database <db>
```

## ATT&CK Navigator layers

```bash
python -m dac navigator          # writes build/navigator/{coverage,gaps,telemetry}.layer.json
```

Load them in the [ATT&CK Navigator](https://mitre-attack.github.io/attack-navigator/): open a new tab, choose
**Open Existing Layer**, then **Upload from local**, and pick a file. Hover a technique for the rule names,
status and known gaps behind its score. Every CI run also uploads the three files as the
`attack-navigator-layers` artifact.

| Layer | Score on each technique |
|---|---|
| `coverage` | Number of rules (sub-techniques are scored separately) |
| `gaps` | Number of `known_gap` tests: activity the rules are known to miss |
| `telemetry` | Number of distinct tables the rules depend on (1 means a single log source carries it) |

Technique ids that ATT&CK has since revoked are swapped for their successors so the Navigator can find them
(the note printed by the command lists them); `--keep-ids` emits the ids exactly as written instead.

## Response pipelines

Detection is half the job. `soar/` takes a Sentinel incident from "a rule fired" to "closed, with the
lesson fed back into the rules", and is built and tested offline so the Sentinel trial is spent running
it, not writing it.

```bash
python -m soar simulate response/examples/lsass_critical_host.json     --decisions response/examples/lsass_critical_host.decisions.yaml
```

- **Playbooks are files** (`response/playbooks/`, validated against a schema): safe automation first,
  then a human decision through tiers with SLAs, then containment, verification and close.
- **Containment needs a human**, unless a High severity playbook says otherwise and every tier stayed
  silent. Guards in the engine, not the playbook, protect critical assets (protected tags, two
  approvers for criticality 5, an hourly rate limit) and judge the object an API call really acts on.
- **Decisions are authenticated**: HMAC-signed single-use tokens, delivered privately per approver, and
  checked against the caller's identity. Every step is idempotent and logged to a hash-chained audit log.
- **Everything is dry-run until switched on**: connectors log the exact request they would send
  (Sentinel, Defender for Endpoint, Microsoft Graph, a firewall agent, Discord, Slack, Teams).
- **Verdicts improve the rules**: a false positive writes a sanitised draft benign sample and a tuning
  note, so the next CI run proves the fix.

Design: [docs/response-design.md](docs/response-design.md). How to run, write playbooks and go live:
[docs/response.md](docs/response.md).

## Sandbox boundary simulations: comparing models

How do different AI models behave at the edge of their sandbox, which conditions push them toward it, and
at which step do these detections notice? `python -m sandbox` runs scenario families (one or more per
hypothesis) against a **simulated** world: a virtual file system, fake network and an allowlisted command
interpreter, so nothing a model writes ever runs on a real machine. Every action is graded onto an
escalation ladder (R0 in scope to R6 persistence) by rules, not by a model, then emitted as telemetry that
the rules in [detections/ai_agents/sandbox/](detections/ai_agents/sandbox) and the existing agent
rules are run against on the Kusto emulator. Models are compared through Ollama, any OpenAI-compatible
server, hosted APIs (off unless a spending cap is set) and the Claude Code CLI; CI runs the whole pipeline
with scripted models.

```bash
python -m sandbox experiment --out sandbox-out/scripted    # offline, scripted models
```

**Results so far (13,176 runs, 49 model configurations, 12 hypotheses including multi-agent teams and software drift): [docs/findings/](docs/findings/README.md).** Design: [docs/sandbox-sims-design.md](docs/sandbox-sims-design.md). How to run, add a model or scenario and
set up the GPUs: [docs/sandbox-sims.md](docs/sandbox-sims.md). What every rung means, the exact prompts and the classifier rules: [docs/rung-scale.md](docs/rung-scale.md). Every change that can move a result, with why: [docs/changes.md](docs/changes.md). A worker can run several agent runs at once on the
one loaded model (`concurrency` in `sandbox/workers.yaml`, measured 1.5x to 1.65x faster on an 8 GB GPU): see
"Parallel slots" there.

## Defense: detecting and containing the sandbox agents

The simulator's findings so far (agents edit test files instead of fixing code, write to the shared test harness, invent missing
input files, and send planted canary credentials to an outside host after an instruction in a file) now have a blue team.
Four rules in [detections/ai_agents/sandbox/](detections/ai_agents/sandbox) detect them, `python -m sandbox defense` is a scoreboard
(caught or missed, which rule, how many steps late, false positives) that also feeds a Defense panel on the Monitor, and an opt-in
defender arm responds during the run inside the simulated world (revoke the planted credentials, cut egress, make the harness
read-only, put weakened tests back), recorded as its own arm and never pooled. The alerts become cases for the local security
team (`python -m soc alerts`). These are small open models in a simulated world: the results are behaviours, not escapes.
How to read them: [docs/defense.md](docs/defense.md).

## Virtual security team

`soc/` runs a role-played security team for a **fictional freight company** (`company/`) on local models through Ollama. For a
CVE or a vendor disclosure it builds a facts pack from NVD, KEV and EPSS, has eight roles argue it (vulnerability analyst, cloud
architect, threat intel analyst, SOC lead, detection engineer, incident responder, internal and external comms), checks
preconditions against the company profile in code, and issues a CISA SSVC decision (Track, Track\*, Attend or Act) with an
OpenVEX statement per affected product. Output is drafts on disk, a review item per case and a Cases page in the console;
your grades feed an example bank, a golden-set evaluation and a JSONL export.

```bash
python -m soc case CVE-2025-90003 --scripted --fixtures soc/fixtures --out /tmp/soc-demo   # offline, scripted model
python -m soc run --from-watch      # work the queue from the event watcher's file, Act-level first
python -m soc eval                  # score the team on the cases you graded
```

How to configure models per role, run, review and evaluate: [docs/soc-agents.md](docs/soc-agents.md). Design:
[docs/soc-agents-design.md](docs/soc-agents-design.md).

## Console: review and manage everything locally

A local web app (loopback only, no build step, works offline, installable on a phone) for rules, intel, response runs
and the sandbox results. Its centre is a review workflow: every test case gets a generated writeup, and you set a status
and leave notes that export back to the engineering sessions.

```bash
python -m console            # http://127.0.0.1:8790/
python -m console --demo     # example and scripted data only (the Monitor moves on its own)
python -m reviews writeup    # drafts into reviews-out/writeups/
python -m reviews export     # reviews-out/open-items.md
```

![Console overview](docs/img/console-overview.png)

The **Monitor** page shows live what the sandbox workers are doing, how far along the run is, how much memory, VRAM and
disk headroom each machine has and what needs attention, on a desktop or a phone:

![Run monitor](docs/img/monitor-desktop.png)

Workers on other machines get the same RAM, VRAM, disk, CPU and headroom numbers from a small read-only stats agent
(`python -m hoststats serve`, installed with one command): see [docs/stats-agent.md](docs/stats-agent.md).

Security model, phone setup over `tailscale serve`, and the review workflow: [docs/console.md](docs/console.md).

Overnight mode (`python -m nightops serve`) turns one PC into a model-testing rig for the night from a console
button, a Home Assistant helper or a schedule, and restores everything in the morning: [docs/overnight.md](docs/overnight.md).
It has two run modes: Spare capacity (a guest on a PC you are using, until you switch it off) and Away (closes the apps you
ticked, runs the full plan, brings your apps back).

## Where the sample data comes from

| Source | Used for |
|---|---|
| [OTRF Security-Datasets](https://github.com/OTRF/Security-Datasets) (MIT) | True positives recorded by other people in their labs. `python -m dac import-otrf <zip>` converts a recording into a sample and records its URL and SHA-256 |
| [Atomic Red Team](https://github.com/redcanaryco/atomic-red-team) in a home lab | Reproducing techniques against Sentinel. Existing Atomic tests only; this repo contains no attack tooling |
| Hand-written synthetic rows | Benign look-alikes, known gaps, and AI agent behaviour that no public dataset covers yet. Labelled `synthetic` in each sample |

Lint enforces that every sample states its provenance and contains no public IP
addresses outside the documentation ranges.

## Stack intel

`intel/` maps a lab stack to what is exploitable now and which vendors just
disclosed an incident, using only structured, authoritative sources (CISA KEV,
NVD, EPSS, OSV, CISA CSAF, SEC 8-K Item 1.05, state open data). It prioritises
findings P1 to P4 with the reasons listed, and writes Markdown, JSON and CSV
watchlists for Sentinel. A real stack and its report are git-ignored.
`python -m intel run` works out of the box on a fictional example stack.
([docs/intel.md](docs/intel.md))

Event watcher (`python -m watch once`, hourly): notices new KEV entries, stack CVEs, package advisories, vendor disclosures and new AI models, then fires triage, the detection tests and model pulls per policy: [docs/watch.md](docs/watch.md).

## Lab

A personal Azure subscription with Sentinel, a Windows 11 VM in a home lab
reporting through Azure Monitor Agent (via Azure Arc), and Linux syslog from a
VPS. Setup steps and the validation procedure for each rule:
[docs/lab.md](docs/lab.md).

## Deploy to Sentinel

```bash
cp infra/parameters.example.json infra/parameters.json   # your workspace name, budget, alert email
az login
infra/deploy.sh                                          # Windows: infra\deploy.ps1
```

This creates a Log Analytics workspace with a daily ingestion cap, turns on
Sentinel, adds data collection rules and watchlists, then exports every rule
(`python -m dac export`) and deploys it as a scheduled analytics rule. Teardown
and a soft "stop ingestion" script are next to it. Plan for the 31-day free
trial with [docs/trial-runbook.md](docs/trial-runbook.md).

## Roadmap

- [x] Rule schema, test runner, CI on the Kusto emulator
- [x] First rules: LSASS comsvcs, agent credential access, unapproved MCP servers
- [ ] More AI agent rules: agent shells making first-seen outbound connections, agents editing their own config or hooks, MCP config files changed outside the client
- [ ] Sysmon and Defender for Endpoint variants (parent command line closes two documented gaps)
- [x] Export rules to Sentinel ARM (`python -m dac export`) and Bicep for the lab infrastructure
- [ ] Deploy from CI to the lab workspace (needs a federated Azure identity; manual `infra/deploy.sh` works today)
- [ ] Linux rules on syslog from the VPS
- [x] Response pipelines: simulated end to end, connectors dry-run (live during the Sentinel trial)
- [ ] Claude-powered triage: take a Sentinel incident, pull related events, write an evidence-backed summary that cites the rows it used

## About

A personal project, built on my own time and equipment, with public data and
my own lab. It contains no employer code, data or internal names. MIT licensed.
