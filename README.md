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

## Where the sample data comes from

| Source | Used for |
|---|---|
| [OTRF Security-Datasets](https://github.com/OTRF/Security-Datasets) (MIT) | True positives recorded by other people in their labs. `python -m dac import-otrf <zip>` converts a recording into a sample and records its URL and SHA-256 |
| [Atomic Red Team](https://github.com/redcanaryco/atomic-red-team) in a home lab | Reproducing techniques against Sentinel. Existing Atomic tests only; this repo contains no attack tooling |
| Hand-written synthetic rows | Benign look-alikes, known gaps, and AI agent behaviour that no public dataset covers yet. Labelled `synthetic` in each sample |

Lint enforces that every sample states its provenance and contains no public IP
addresses outside the documentation ranges.

## Lab

A personal Azure subscription with Sentinel, a Windows 11 VM in a home lab
reporting through Azure Monitor Agent (via Azure Arc), and Linux syslog from a
VPS. Setup steps and the validation procedure for each rule:
[docs/lab.md](docs/lab.md).

## Roadmap

- [x] Rule schema, test runner, CI on the Kusto emulator
- [x] First rules: LSASS comsvcs, agent credential access, unapproved MCP servers
- [ ] More AI agent rules: agent shells making first-seen outbound connections, agents editing their own config or hooks, MCP config files changed outside the client
- [ ] Sysmon and Defender for Endpoint variants (parent command line closes two documented gaps)
- [ ] Export rules to Sentinel ARM/Bicep and deploy from CI to the lab workspace
- [ ] Linux rules on syslog from the VPS
- [x] Response pipelines: simulated end to end, connectors dry-run (live during the Sentinel trial)
- [ ] Claude-powered triage: take a Sentinel incident, pull related events, write an evidence-backed summary that cites the rows it used

## About

A personal project, built on my own time and equipment, with public data and
my own lab. It contains no employer code, data or internal names. MIT licensed.
