# How mature public detection projects structure and map their rules

Research date: 2026-11-28. Everything below was read from the live repositories (GitHub API and raw files)
on that date, with the path or URL given so you can check it. Where I did not read something, I say so
instead of guessing. Nothing was copied: no rules, queries or prose from these projects are in this repo.
This repo is MIT, so the licence of each project is listed in the table and only formats and ideas were used.

## The short version

1. **ATT&CK has been restructured, and five of our rules point at ids that no longer exist.** ATT&CK v19
   (already in `attack-stix-data` as `enterprise-attack-19.0.json`) split Defense Evasion into two tactics,
   **Stealth** and **Defense Impairment**, and renumbered many techniques. In the current release (v20.1)
   `T1562.001`, `T1562.004`, `T1562.008`, `T1070.001` and `T1070.002` are revoked and replaced by `T1685`,
   `T1686`, `T1685.002`, `T1685.005` and `T1685.006`. Five of our 28 rules use them. Elastic's lock file already
   records a `mitre_attack_v19` transform, so others are tracking the change.
2. **ATT&CK "data sources" are gone as a live concept.** In v20.1 all 38 data sources are marked deprecated.
   What remains is 109 **data components** ("Process Creation") and, new since v18, **Detection Strategies**
   (708) made of **Analytics** (1,773) that reference data components and log sources. Splunk
   (`mitre_components`) and FalconFriday (a "Data Component" column) already use component names. So the
   old `Process: Process Creation` style is out of date; the plain component name is the right field.
3. **Elastic is the closest to what we want for AI agents.** It ships versioned ATLAS data
   (`detection_rules/etc/atlas-v2026.09.json.gz`), a `MITRE ATLAS` framework block in rule threat mappings,
   a test that every GenAI rule carries an ATLAS mapping, and a test that ATLAS tags match the data.
   Splunk has a "GenAI abuse" analytic story that cites ATLAS and OWASP. Sentinel, Sigma and the KQL
   collections have nothing equivalent in what I read.
4. **The strongest ideas to borrow are small checks, not big features.** Sentinel checks that every
   technique has a matching tactic. Elastic checks that techniques are not deprecated, that updated dates
   move forward, that risk matches severity, and that investigation guides actually contain triage steps.
   Elastic also keeps a per-rule lock file with a hash so a content change without a version bump is caught.
5. **Nobody I checked runs the real rule query against attack and benign samples in CI the way this repo
   does.** Sentinel validates KQL statically (a Kusto language parse against table schemas). Splunk does run
   tests against attack data, but needs a Splunk instance. Elastic's unit tests check rule metadata and
   syntax, and I found no attack-data test among the files I listed. Our `known_gap` tests, which record misses on purpose, have no
   counterpart in any project I read (the nearest are the "Blind Spots" and "Detection Blind Spots" prose
   sections in ADS and FalconFriday).
6. **Coverage reporting is mostly a Navigator layer.** Elastic (`detection_rules/navigator.py`), CTID's
   Sensor Mappings and DeTT&CT all export Navigator layers. DeTT&CT goes further with dated, scored
   logbooks for detection and visibility. We now export three layers (implemented here, see the end).

## Projects surveyed

| Project | Licence | Why it is here |
|---|---|---|
| [Azure/Azure-Sentinel](https://github.com/Azure/Azure-Sentinel) | MIT | Same target platform and nearly the same fields as our rules |
| [SigmaHQ/sigma](https://github.com/SigmaHQ/sigma) and [sigma-specification](https://github.com/SigmaHQ/sigma-specification) | Rules: Detection Rule License 1.1. Specification: public domain (per the repo's `LICENSE`) | The vendor-neutral rule format |
| [splunk/security_content](https://github.com/splunk/security_content) | Apache-2.0 | Detections with tests against attack data |
| [elastic/detection-rules](https://github.com/elastic/detection-rules) | Elastic License 2.0 (`LICENSE.txt`) | Largest rule set with strong metadata tests, ATLAS support |
| [mitre-attack/attack-stix-data](https://github.com/mitre-attack/attack-stix-data) | ATT&CK Terms of Use (royalty free, keep the MITRE notice) | The official technique and data component lists |
| [mitre-attack/attack-navigator](https://github.com/mitre-attack/attack-navigator) | Apache-2.0 | Layer format spec (`layers/spec/v4.5/layerformat.md`) |
| [mitre-attack/car](https://github.com/mitre-attack/car) | Apache-2.0 | Analytics with per-technique coverage ratings |
| [CTID sensor-mappings-to-attack](https://github.com/center-for-threat-informed-defense/sensor-mappings-to-attack), [mappings-explorer](https://github.com/center-for-threat-informed-defense/mappings-explorer), [summiting-the-pyramid](https://github.com/center-for-threat-informed-defense/summiting-the-pyramid) | Apache-2.0 | Sensor to data component mapping, mapping data schema, analytic robustness scoring |
| [rabobank-cdc/DeTTECT](https://github.com/rabobank-cdc/DeTTECT) | GPL-3.0 (ideas only, no code reuse) | Data quality, visibility and detection scoring |
| [palantir/alerting-detection-strategy-framework](https://github.com/palantir/alerting-detection-strategy-framework) | MIT | A documentation template for each detection |
| [FalconForceTeam/FalconFriday](https://github.com/FalconForceTeam/FalconFriday) | BSD-3-Clause | KQL rules for Defender and Sentinel, one write-up each |
| [Bert-JanP/Hunting-Queries-Detection-Rules](https://github.com/Bert-JanP/Hunting-Queries-Detection-Rules) | BSD-3-Clause | Large KQL collection with an ATT&CK mapping page |
| [reprise99/Sentinel-Queries](https://github.com/reprise99/Sentinel-Queries) | MIT | KQL collection organised by table and product |
| [mitre-atlas/atlas-data](https://github.com/mitre-atlas/atlas-data) | Apache-2.0 (`LICENSE`) | Official ATLAS techniques for AI systems |
| [OWASP GenAI project](https://github.com/OWASP/www-project-top-10-for-large-language-model-applications) | CC BY-SA 4.0 (`LICENSE.md`) | Agentic top 10 drafts (`initiatives/agent_security_initiative/agentic-top-10`) |
| [CoSAI](https://github.com/cosai-oasis) (`secure-ai-tooling`, `ws2-defenders`, `ws4-secure-design-agentic-systems`) | Apache-2.0 on the first two; `ws4` is unlabelled | Risk map, defender guidance, MCP practical guides |
| [modelcontextprotocol](https://github.com/modelcontextprotocol/modelcontextprotocol) | See the repo's `LICENSE` | MCP security best practices page |

## Comparison

### Rule format and metadata

| Project | Format | Identity and versioning | Status and deprecation |
|---|---|---|---|
| This repo | YAML, one folder per rule, JSON Schema | GUID `id`, semver `version`, `created`, optional `modified` | `experimental`, `test`, `stable`, `deprecated` |
| Sentinel | YAML, one file per rule (`Detections/`, 488 files, plus 2,382 under `Solutions/*/Analytic Rules/`) | `id`, integer-style `version` such as `1.1.2`, `kind: Scheduled`. CI has `idChangeValidator.ts` and `checkThatTemplatesVersionWasChanged.sh` in `.script/` | `status: Available`. Old files carry a "moved to Solutions" note instead of being deleted |
| Sigma | YAML, spec in `specification/sigma-rules-specification.md` | `id` (optional), `date`, `modified`, `related` rules with a type | `stable`, `test`, `experimental`, `deprecated`, `unsupported`. `level` is the severity |
| Splunk | YAML (`detections/endpoint/*.yml`, 2,229 files under `detections/`) | `id`, integer `version`, `creation_date`, `modification_date` | `status: production`. Retired content moves to `deprecated/` and `removed/` folders |
| Elastic | TOML (`rules/**/*.toml`, 2,387 files) | `rule_id`, plus `detection_rules/etc/version.lock.json` which stores a `sha256` per rule and the version emitted per stack release | `maturity`, a `rules/_deprecated` folder, and tests that a deprecation has a reason |
| CAR | YAML (102 analytics) | `id` like `CAR-2020-05-003`, `submission_date` | not examined |
| FalconFriday | One Markdown file per rule | `ID`, a "Version History" section | not examined |
| Bert-JanP, reprise99 | Markdown or plain `.kql` files | none | none |

### ATT&CK mapping and data source mapping

| Project | ATT&CK mapping | ATT&CK version | Data source or log source mapping |
|---|---|---|---|
| This repo | `mitre.tactics` (Sentinel names) and `mitre.techniques` (ids, sub-techniques inline). Now also `atlas` (optional) | none recorded (this is the gap behind finding 1) | `data_sources`: table, event ids, free-text requirements. Now optional `data_components` |
| Sentinel | `tactics` and `relevantTechniques` (ids). CI test `NoTechniquesWithoutMatchingTactics.cs` rejects a technique with no matching tactic, using a static technique to tactic table | implicit in that table | `requiredDataConnectors` with `connectorId` and `dataTypes`, checked against `ValidConnectorIds.json` |
| Sigma | `tags` such as `attack.t1003.001` and `attack.credential-access`. The tag appendix also defines `car.`, `d3fend.`, `detection.` and `stp.` (Summiting the Pyramid robustness) namespaces | tag appendix v2.1.0, versioned independently | `logsource` with `category`, `product`, `service`, plus a taxonomy appendix, so one rule can be converted to many backends |
| Splunk | `mitre_attack_id` list (plus `atomic_guid` linking to the Atomic Red Team test) | not stated per rule | `data_source` list on each rule, and a `data_sources/*.yml` file per source with `mitre_components` (ATT&CK data component names), sourcetype and the field list |
| Elastic | `[[rule.threat]]` blocks: framework, tactic (id, name, URL), technique, sub-technique. ATLAS blocks use `framework = "MITRE ATLAS"` and `Mitre Atlas:` tags | the lock file records transforms such as `mitre_attack_v19`. Tests check the mapping against versioned ATT&CK data | `integration` and `index` fields, tags like `Data Source: Elastic Defend` |
| CAR | `coverage` list: technique, tactics, sub-techniques, and a **coverage level** (Low, Moderate, High) | per entry | `subtypes` and `information_domain`, pseudocode `implementations` |
| FalconFriday | "ATT&CK Tags" table: tactic, technique, sub-technique, name | not stated | "Utilized Data Sources" table: log provider, table name, event id, event name, **ATT&CK Data Source**, **ATT&CK Data Component** |
| Bert-JanP | `MITRE ATT&CK/Mapping.md` table (badge says v19), template has a technique table. Reconnaissance and Resource Development are explicitly out of scope | v19 | none |
| reprise99 | none seen | none | folders by table and product only |

### Entity mapping, testing, triage and coverage

| Project | Entity mapping | Testing | False positives and triage | Coverage reporting |
|---|---|---|---|---|
| This repo | Sentinel `entity_mappings`; CI checks each mapped column exists in the query output | Real query on the Kusto emulator against true positive, benign and `known_gap` samples; samples carry provenance; schema, hygiene and denylist lint; ARM export validated | `false_positives` required, `triage` list | Catalog table, and now three Navigator layers |
| Sentinel | `entityMappings` with `entityType` and `fieldMappings` (identifier and columnName), validated by C# models in `.script/tests/detectionTemplateSchemaValidation/Models` | Static: `KqlvalidationsTests` parses the KQL against table and function schemas and runs a `KqlBestPracticesChecker`. Rules are not run against data. Other checks: period vs frequency, long-period frequency limit | prose in the description | none that I found |
| Sigma | none (it is a detection format) | spec JSON schema, plus the repo's own rule tests (not read in detail) | `falsepositives` list, `fields` list | none built in; ATT&CK tags let others build it |
| Splunk | `finding.entity` (field, type, score) and `threat_objects` | `tests:` per rule with `attack_data` URLs (hosted in the `splunk/attack_data` repo), `test_type: unit`, run by `contentctl` against a Splunk instance (`contentctl.yml`). Atomic Red Team ids link the emulation | `known_false_positives`, `how_to_implement`, `drilldown_searches` | analytic stories (about 378 entries under `stories/`) group rules by threat |
| Elastic | n/a | `tests/test_all_rules.py`: schema and duplicates, query optimisation, technique deprecations, tactic to technique correlation, tag rules, updated date after creation, risk score vs severity, deprecated rules need a reason, investigation guide contains triage and analysis, ATLAS tags match data. No attack-data tests among the test files I listed | `false_positives` list and an investigation guide in `note` | `detection_rules/navigator.py` builds layers per rule package |
| CAR | n/a | pseudocode and several implementations | description | coverage level per technique, the CAR-to-ATT&CK table |
| FalconFriday | n/a | a "Detection" section and a validation write-up per rule (headings only checked) | "False Positives", "Considerations", "Suggested Response Actions", **"Detection Blind Spots"** | none |
| DeTT&CT | n/a | n/a | n/a | YAML administration files with a dated `score_logbook` (date, score, comment) for **detection** and for **visibility** per technique, and a data source quality file. Output is Navigator layers (`navigator_layer.py`) |
| ADS (Palantir) | n/a | "Validation" section: how the detection is proven | "False Positives", "Blind Spots and Assumptions", "Priority", "Response" sections | none |

## What each does better than this repo

- **Sentinel.** The technique to tactic consistency check. Required data connectors by id, so a rule says
  which connector must be on, not just which table. Validators named `idChangeValidator.ts` and `checkThatTemplatesVersionWasChanged.sh` (I read the names, not the code) that guard rule ids and version bumps. Checks that period and frequency are valid together.
- **Sigma.** Vendor neutral logsource taxonomy, a registry of tag namespaces, and a conversion path to many
  platforms. A `related` field (derived from, obsolete, similar). The `stp` tag, a robustness rating.
- **Splunk.** A `data_sources/` folder where each telemetry source is described once (fields, add-on, ATT&CK
  components) and rules point at it, instead of every rule restating it. Per-rule risk and entity scoring.
  The emulation link (`atomic_guid`) from a rule to a reproducible attack test. Analytic stories for
  grouping rules by threat.
- **Elastic.** Metadata tests that catch mistakes early (see the table). A lock file and version policy.
  Versioned ATT&CK and ATLAS data bundled with the tool and re-checked on every run. A GenAI domain with an
  ATLAS requirement. Navigator export.
- **CAR.** A coverage level per technique, which separates "we have a rule" from "we cover most of it".
- **DeTT&CT.** Scores that change over time with a logbook, for both visibility (do we have the logs) and
  detection (can we see the behaviour). It also scores log source quality.
- **ADS.** Documentation sections we only half have: blind spots and assumptions, validation, priority and
  response.
- **FalconFriday.** One readable page per rule, a data component column next to each table, and a "Suggested
  Response Actions" section.
- **ATT&CK itself (v18 and later).** Detection Strategies and Analytics reference the data components and log
  sources a behaviour needs. That is the official answer to "what telemetry do I need for T1003.001".

## What this repo already does that most of them do not

- **The shipped query is the tested query.** CI runs each rule, unchanged, on the Kusto emulator against
  true positive and benign samples. Sentinel only parses; Elastic tests metadata; Splunk tests against
  attack data but needs a Splunk instance and a separate attack-data repository.
- **`known_gap` tests.** 28 of 28 rules record at least one miss as a test that must keep returning nothing,
  and CI tells you when a change closes the gap. I found no equivalent in the projects above. The closest
  are prose sections (ADS "Blind Spots", FalconFriday "Detection Blind Spots") that nothing checks.
- **Sample hygiene.** Every sample has a provenance, public IPs are rejected, and a private denylist is
  scanned without printing the term. I did not see this enforced on test data in the projects I read.
- **Entity mapping columns are proven to exist in the real output.** As far as I read, Sentinel validates the mapping model,
  not the query output.
- **Export validity checks.** The rules export to ARM templates, and CI validates their shape.
- **Response pipeline and sandbox simulations** (`soar/`, `sandbox/`) are not part of any detection repo I
  read, and the AI agent rules are tested against simulated agent telemetry as well as samples.
- **Pinned CI.** Actions and the emulator image are pinned by hash and version.

Honest gaps in the other direction: we have no rule lock file, no required connector ids, no deprecation
workflow beyond the `status` value, no coverage rating, no ATT&CK version on rules, and until this change
no technique, ATLAS or data component validation. All 28 rules are still `experimental` or `test`.

## AI agents and MCP: what exists publicly

- **MITRE ATLAS.** The 2026.11 release (format 6.2.0, `dist/v6/ATLAS-2026.11.yaml`) has 235 technique and sub-technique ids.
  Several are written for agents: `AML.T0081` Modify AI Agent Configuration, `AML.T0083` Credentials from AI
  Agent Configuration, `AML.T0098` AI Agent Tool Credential Harvesting, `AML.T0010.005` Supply Chain
  Compromise: AI Agent Tool, `AML.T0011.002` Poisoned AI Agent Tool, `AML.T0053` AI Agent Tool Invocation,
  `AML.T0105` Escape to Host, `AML.T0112.000` Local AI Agent. **Ids were renumbered in v6**: for example
  the old `AML.T0010.001` "AI Software" is now "Software", and old ids like `AML.T0072` "Reverse Shell"
  are now "Cyber Communication Channel". Any ATLAS id from a blog post or an older dataset needs
  checking against a current release, which is why lint now validates against a pinned list.
- **Elastic** has the only detection-side ATLAS integration I found (see above). Its GenAI rules
  (for example `rules/cross-platform/credential_access_genai_process_sensitive_file_access.toml`) are the
  nearest public relatives of our credential store rule.
- **Splunk** has `stories/abuse_of_genai_systems_and_applications.yml` (references ATLAS and the OWASP LLM
  top 10) and a `data_sources/aws_bedrock_claude.yml` with `mitre_components: Application Log Content`.
- **OWASP agentic top 10** drafts live under `initiatives/agent_security_initiative/agentic-top-10`. The
  Sprint 1 draft lists ASI01 Agent Behaviour Hijack through ASI10 Rogue Agents, including ASI02 Tool Misuse
  and Exploitation, ASI04 Agentic Supply Chain Vulnerabilities and ASI05 Unexpected Code Execution. These
  are drafts and the numbering has already changed between folders, so I did not add them to the schema.
- **MCP.** The specification repo has a security best practices page
  (`docs/docs/2025-11-25/tutorials/security/security_best_practices.mdx`) covering confused deputy, token
  passthrough and SSRF. CoSAI has `practical-guides/mcp-runtime-isolation.md` and
  `mcp-secure-tool-design.md` in `ws4-secure-design-agentic-systems`. These are design guidance, not
  detections, so the detection side for MCP (unapproved servers, config changes, token handling) is still
  open ground. Our `unexpected_mcp_server` rule is on it.

## Prioritised backlog

Effort: S is under half a day, M is one to two days, L is more. Order is by value for the effort.

| # | Item | Effort | Why |
|---|---|---|---|
| 1 | **Move the five affected rules to current ATT&CK ids and tactics.** Replace `T1562.001`, `T1562.004`, `T1562.008`, `T1070.001`, `T1070.002` with their successors. Keep Sentinel's `DefenseEvasion` in the exported tactics (Sentinel's `AttackTactic` enum has no Stealth or Defense Impairment yet), and record the ATT&CK version on each rule | S to M | Wrong ids make our own coverage claims untrue and break any layer or report built from them. The Navigator export already translates, but the rules should say the right thing |
| 2 | **Add an `attack_version` field and a technique to tactic consistency check** (Sentinel and Elastic both have the check) | S | Catches the next renumbering and typos. Needs item 1 first so tactics have one meaning |
| 3 | **Scheduled job that rebuilds the vocab files and fails when they drift** (`scripts/refresh_vocab.py` already exists) | S | ATT&CK changed under us without any signal. Elastic re-checks against versioned data on every run |
| 4 | **Version and id guard in CI**: id never changes, a content change needs a version bump (compare to the target branch, or a lock file with a hash like Elastic's) | M | Sentinel and Elastic both do this. This change bumped 28 patch versions with a script, and a guard would have checked them |
| 5 | **Investigation guide lint**: `triage` must have at least three items, `false_positives` must say how to tune. Elastic tests the equivalent | S | Cheap quality floor. Triage is optional in our schema today |
| 6 | **Coverage rating per technique** (CAR's Low, Moderate, High, or DeTT&CT's numeric score), derived from tests: number of true positive samples, whether any came from public data, number of known gaps | M | Turns "a rule exists" into an honest strength. Feeds the Navigator layer as a fourth layer |
| 7 | **Required connector ids** per data source (Sentinel `requiredDataConnectors`) and emit them in the export | S | Needed for Content Hub style packaging and tells an admin which connector to enable |
| 8 | **Shared data source descriptions** (Splunk's `data_sources/` idea): one file per table with its event ids, collection requirements and ATT&CK components, referenced by rules | M | Removes copy-pasted requirement text and gives one place to fix collection advice |
| 9 | **Link samples to emulation**: `atomic_guid` or an attack-data URL on a test, as Splunk does | S | Lets a reviewer re-run the same attack. We have this for one OTRF sample only |
| 10 | **Compare our coverage to ATT&CK Detection Strategies**: for each technique we map, list the strategy ids and the data components they expect, and show which we do not collect | M | Uses the new official structure to find telemetry gaps, which is what DeTT&CT tried to do by hand |
| 11 | **Use `status`**: promote or retire the 28 `experimental` rules with criteria (for example, run on real data for 30 days, tuned false positives), and add a `deprecated` workflow with a reason field (Elastic requires one) | M | Everything is experimental, so status carries no information |
| 12 | **More AI agent coverage mapped to ATLAS**: `AML.T0083` (agent config credentials), `AML.T0098`, and MCP token and config handling; keep OWASP ids out of the schema until the agentic list is stable | M to L | This is the repo's focus area, and Elastic is the only public peer |
| 13 | **Sigma import or export** for the platform-neutral rules (Windows and Linux ones) | L | Interop, but licence care is needed: Sigma rules are under the Detection Rule License, so import would be a format converter, not a rule copy |
| 14 | **Lint severities** (error and warning) so revoked ids and similar issues can warn first, then become errors | S | Lets item 1 land without blocking other work |

## What I implemented

I implemented the two items you named, plus the data component field, because the research supported all
three. One deliberate change: data components are plain names (`Process Creation`), not
`Process: Process Creation`, because ATT&CK v20.1 deprecates every data source and lists components on
their own (and Splunk and FalconFriday use the plain name).

- **`python -m dac navigator`** writes three Navigator layers to `build/navigator/` (git-ignored):
  `coverage` (rules per technique), `gaps` (known gap tests per technique) and `telemetry` (distinct tables
  per technique). Layer format 4.5 and Navigator 5.3.2, both checked against
  `layers/spec/v4.5/layerformat.md` and the `v5.3.2` release. A validator in `dac/navigator.py` checks the
  required fields, types and ids from the spec, and `--validate DIR` runs it alone. CI generates and
  validates the layers and uploads them as an artifact. Revoked ids are translated so the Navigator can
  find them (`--keep-ids` keeps them as written).
- **ATLAS mapping.** Optional `atlas` list in the schema and catalog. `schemas/vocab/atlas.json` holds the
  235 technique ids and names from ATLAS release 2026.11 (source URL, format version, Apache-2.0 licence and
  copyright inside the file). Lint rejects unknown ids. Eight AI agent rules are mapped and each mapping is
  explained in the rule description:
  `AML.T0081` on agent config tamper and sandbox control tampering, `AML.T0055` on agent credential store
  access and the sandbox credential rule, `AML.T0053` on download and execute, `AML.T0010.005` on unexpected
  MCP server, `AML.T0089` on boundary discovery, `AML.T0105` on host escape, and `AML.T0138` on sandbox
  control tampering for the audit log changes. I left two rules unmapped on purpose:
  `agent_security_tool_tamper` (ATLAS has no technique for disabling endpoint security tools; `AML.T0107`
  is about exploiting a vulnerability) and `sandbox_denied_action_retry_loop` (retrying a denied action does
  not match any ATLAS technique I read).
- **Data components.** Optional `data_components` on each `data_sources` entry, validated against the 109
  current components in `schemas/vocab/attack.json`, filled in for all 28 rules by matching event ids and
  tables to the log sources MITRE lists for each component. Two mappings are judgement calls and worth a
  second look: key vault and storage key listing mapped to `Cloud Service Modification` (MITRE lists no
  component for key listing), and the sandbox table mapped to `Application Log Content`.
- **Lint now also rejects unknown ATT&CK technique ids** (revoked ids are still allowed, see backlog 1 and 14).
- `scripts/refresh_vocab.py` rebuilds both vocab files from the official data, with the parsing unit
  tested on small fixtures.

Not implemented, on purpose: moving the rules to the new ATT&CK ids and tactics. It changes rule content
and the Sentinel tactic story, so it is your decision (backlog 1).

## Licence notes

- Nothing was copied from Sigma (Detection Rule License), Elastic (Elastic License 2.0), Splunk (Apache-2.0),
  Sentinel (MIT) or the KQL collections. Field names such as `data_components` follow public naming that
  several projects use; the prose and the code are ours.
- The vendored vocab files contain only ids and names from MITRE ATT&CK (Terms of Use, royalty free with
  the MITRE notice kept, which each file carries) and MITRE ATLAS (Apache-2.0, notice kept).
- DeTT&CT is GPL-3.0 and pySigma's Kusto backend (AttackIQ) is LGPL-3.0, so no code from either should
  enter this repo. Ideas only.

## Sources read

- Sentinel: `Detections/readme.md`; `Solutions/Microsoft Entra ID/Analytic Rules/ADFSDomainTrustMods.yaml`
  (field names only); `.script/tests/detectionTemplateSchemaValidation/Models/` and `.../ModelValidationAttributes/`;
  `.script/tests/KqlvalidationsTests/`; `.script/idChangeValidator.ts`.
- Sigma: `sigma-specification/specification/sigma-rules-specification.md`, `sigma-appendix-tags.md`,
  `sigma-appendix-taxonomy.md`; `SigmaHQ/sigma/LICENSE`.
- Splunk: `detections/endpoint/access_lsass_memory_for_dump_creation.yml`, `data_sources/aws_bedrock_claude.yml`,
  `stories/abuse_of_genai_systems_and_applications.yml`, `contentctl.yml`.
- Elastic: `tests/test_all_rules.py`, `tests/test_atlas.py`, `detection_rules/atlas.py`,
  `detection_rules/navigator.py`, `detection_rules/etc/version.lock.json`, and one GenAI rule under
  `rules/cross-platform/`.
- MITRE: `attack-stix-data` `enterprise-attack-20.1.json`, `enterprise-attack-19.0.json`,
  `enterprise-attack-18.1.json`; `attack-navigator` `layers/spec/v4.5/layerformat.md`;
  `atlas-data` `dist/manifest.yaml` and `dist/v6/ATLAS-2026.11.yaml`; CAR `analytics/CAR-2020-05-003.yaml`.
- CTID: `sensor-mappings-to-attack/README.md`, `mappings-explorer/README.md`, repo descriptions.
- DeTT&CT: `README.md`, `sample-data/techniques-administration-endpoints.yaml`.
- ADS: `ADS-Framework.md` headings.
- FalconFriday: `0xFF-0027-...md`. Bert-JanP: `MITRE ATT&CK/Mapping.md`, `DetectionTemplate.md`.
  reprise99: top-level folder listing.
- AI: OWASP agentic top 10 folder listing, MCP security best practices headings, CoSAI repository listings.
