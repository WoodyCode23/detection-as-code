# Rule format

One folder per rule:

```
detections/<area>/<rule_name>/
  rule.yaml
  samples/
    tp_*.json       true positives
    benign_*.json   normal activity that looks similar
    gap_*.json      known misses (optional, encouraged)
```

The machine-readable schema is [schemas/rule.schema.json](../schemas/rule.schema.json);
`python -m dac lint` enforces it.

## rule.yaml

| Field | Notes |
|---|---|
| `id` | GUID. Becomes the Sentinel alert rule id; never change it. |
| `name`, `description` | What it detects and why that matters. |
| `version`, `status` | Semver; `experimental`, `test`, `stable` or `deprecated`. |
| `severity` | `Informational`, `Low`, `Medium`, `High` (Sentinel values). |
| `mitre.tactics`, `mitre.techniques` | Tactic names without spaces and ATT&CK ids (`T1003.001`). Tactics are the Sentinel names (`DefenseEvasion`) or, from ATT&CK 20, the new names (`Stealth`, `DefenseImpairment`). |
| `mitre.attack_version` | The ATT&CK release the ids and tactics were chosen against (`20.1`). Lint warns when it is missing. See [ATT&CK version tracking](#attck-version-tracking). |
| `mitre.sentinel` | Optional. `{tactics, techniques}` with the legacy mapping Sentinel accepts. See [Sentinel mapping](#sentinel-mapping). |
| `atlas` | Optional. MITRE ATLAS technique ids (`AML.T0081`) for rules about AI systems and agents. Lint rejects ids that are not in the vendored ATLAS list (`schemas/vocab/atlas.json`). Explain each mapping in the `description`. |
| `data_sources` | Each table the query reads, the event ids, and what has to be configured for the data to exist. Each table needs a column schema in `schemas/tables/`. Optional `data_components` lists ATT&CK data component names (`Process Creation`), checked against `schemas/vocab/attack.json`. |
| `schedule` | `query_frequency`, `query_period` (ISO 8601), `trigger_operator`, `trigger_threshold`. |
| `query` | KQL. **No `ago()` or `now()`**: Sentinel applies `query_period` itself, and fixed timestamps in samples stay valid forever. |
| `entity_mappings` | Sentinel entities. CI checks every mapped column exists in the query output. |
| `false_positives` | Required. Known benign causes and how to tune them. |
| `triage` | First questions for the analyst. |
| `references` | Links. |
| `tests` | See below. |

## Vendored MITRE lists

`schemas/vocab/attack.json` (ATT&CK Enterprise techniques, revoked ids and their successors, data components)
and `schemas/vocab/atlas.json` (ATLAS techniques) record their source URL, release and licence. Lint checks
technique, ATLAS and data component ids against them, offline. Refresh them with
`python scripts/refresh_vocab.py` when MITRE publishes a release.

## Rule lock file

`rules/lock.json` maps each rule id to `{version, content_hash}`. It is modelled on `version.lock.json` in
Elastic detection-rules, which stores a hash per rule so a content change without a version bump is caught.
The hash is the SHA-256 of the canonical content: `query` (whitespace collapsed), `mitre`, `data_sources`,
`schedule`, `entity_mappings` and `severity`, as sorted-key JSON. Prose fields (description, triage, tests)
are not hashed.

`python -m dac lint` fails when:

- a rule is not in the lock,
- a rule's content changed but its `version` did not increase (semver comparison),
- a rule's `version` is lower than the locked one,
- the lock has an entry for a rule that no longer exists.

Workflow: change the rule, bump `version`, run `python -m dac lock`, commit `rules/lock.json` with the rule.

## ATT&CK version tracking

`mitre.attack_version` records the ATT&CK release a rule's technique ids were chosen against. Lint:

- **warns** (does not fail) when it is missing,
- **fails** when a technique in `mitre.techniques` is revoked in `schemas/vocab/attack.json` and the rule's
  `attack_version` is that vocab release or later. A rule that declares an older version is not failed,
- **fails** at that release or later when `mitre.tactics` holds a tactic name the release does not have
  (for example `DefenseEvasion` at 20.1, which was split into `Stealth` and `DefenseImpairment`).

`mitre.sentinel` is not checked for revoked ids (it holds the legacy mapping on purpose), but its technique
ids must still exist in the vocab. The vocab also records each technique's tactics (`technique_tactics`), so
the tactics for a successor id can be read from it.

`python -m dac attack-status` prints a table of every rule technique id that is revoked or deprecated in the
vendored release, with its successors. Lint never renames technique ids; moving a rule to the successor ids
is a decision for the rule owner.

## Sentinel mapping

Sentinel's `tactics` property still only accepts the pre-20 names and its technique list follows the old ids,
so a rule written against ATT&CK 20.1 can carry the mapping Sentinel understands:

```yaml
mitre:
  attack_version: "20.1"
  tactics: [DefenseImpairment]
  techniques: [T1685.005]
  sentinel:
    tactics: [DefenseEvasion]
    techniques: [T1070.001]
```

`python -m dac export` sends `mitre.sentinel` when it is present and `mitre.tactics` and `mitre.techniques`
otherwise. Export fails for a rule whose tactics are not Sentinel names and that has no `mitre.sentinel`.
The Navigator layers and the catalog use `mitre.techniques`, so they need no translation. Both blocks are
part of the lock hash. Remove `mitre.sentinel` once Sentinel accepts the new tactics.

## Tests

```yaml
tests:
  - name: OTRF recording of the Atomic comsvcs MiniDump test
    kind: true_positive        # must return at least min_rows rows (default 1)
    sample: samples/tp_otrf_psh_comsvcs.json
  - name: comsvcs.dll registration and ordinary rundll32 use
    kind: benign               # must return 0 rows
    sample: samples/benign_comsvcs_register_and_rundll32.json
  - name: Ordinal passed as a negative number
    kind: known_gap            # must return 0 rows; CI flags it when a change closes the gap
    sample: samples/gap_ordinal_wraparound.json
    notes: why it is missed and what would close it
```

Every rule needs at least one `true_positive` and one `benign` test.

A `known_gap` test is a false negative recorded on purpose: malicious activity
the rule is known to miss. Writing it down keeps coverage claims honest, and if a
later change starts catching it, CI fails with a message to promote it to
`true_positive`.

## Samples

```json
{
  "description": "what this sample represents",
  "provenance": "synthetic: ... | otrf:<url> sha256:<hash> | lab:<atomic test id> <date>",
  "tables": {
    "SecurityEvent": [ { "TimeGenerated": "2026-11-20T14:03:11Z", "EventID": 4688, "...": "..." } ]
  }
}
```

- Columns must exist in `schemas/tables/<Table>.yaml` (typos fail lint). Missing columns become empty.
- Threshold rules (brute force, spray) can repeat a row instead of copying it:
  `"_repeat": {"count": 30, "interval_seconds": 2}` adds 30 rows, each 2 s later,
  with `{i}` in string values replaced by 1..30 (for example `"user{i}@lab.test"`).
- Every table in `data_sources` is defined for every test, empty if the sample does not list it.
- IPv4 addresses must be private or from the documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24).
- No real hostnames, usernames or logs from any environment other than the lab and public datasets.

## Private denylist

`python -m dac lint` also scans every text file for terms in a private list
(`~/.dac-denylist` or the file named by `DAC_DENYLIST`, one term per line). The
list is never committed and matches are reported without printing the term, so
it can hold names that must never appear in a public repo.
