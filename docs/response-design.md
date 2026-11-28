# Response pipelines: design

How an incident moves from "a rule fired" to "closed, with the lesson fed back
into the rules". Built and tested offline first, so the Sentinel trial is spent
running it, not writing it.

## Pipeline shape

```
 Sentinel incident
        |
        v
 [1] AUTOMATED            enrich, score, safe actions only (tag, comment, snapshot evidence)
        |
        v
 [2] HUMAN ESCALATION     decision request to tier 1; no answer in SLA -> tier 2 -> tier 3
        |                 each tier can approve: contain | monitor | false_positive | benign_true_positive
        |                 final tier silent -> playbook's on_timeout (hold, or auto-contain for P1)
        v
 [3] POST-DECISION        contain:  run approved containment, verify it worked, notify, close as TP
                          monitor:  re-check after a delay, re-escalate if it recurs
                          false_positive:       close, draft a benign sample + tuning note for the rule
                          benign_true_positive: close, draft a time-boxed suppression for review
        |
        v
 [4] CLOSE + FEEDBACK     classification set, audit trail sealed, artefacts written for the detection repo
```

## Principles

1. **Containment needs a human, unless the playbook explicitly says otherwise.**
   Stage 1 only does reversible, low-blast-radius things. Anything that
   isolates a host, disables an account or removes access goes through stage 2,
   except a P1 playbook that sets `on_timeout: contain` and only after every
   tier stayed silent. The audit trail then records "auto: no human response".
2. **Blast-radius guards are enforced by the engine, not trusted to playbooks.**
   Assets tagged `protected` (the SIEM, identity infrastructure, the break-glass
   account) are never contained automatically; a containment decision on one
   escalates to the top tier. Criticality-5 assets need two different approvers.
   A global rate limit caps containment actions per hour.
3. **Everything is dry-run until switched on.** Connectors default to
   `dry_run`, logging the exact API call they would make. `live` needs explicit
   config plus credentials from the environment.
4. **Decisions are authenticated.** A decision is an HMAC-signed token
   (incident id, decision, approver, tier, expiry, nonce). The engine checks the
   signature, expiry, that the approver is allowed at that tier, and that the
   nonce was not used before.
5. **Idempotent and resumable.** Every step has an idempotency key; a crash
   mid-pipeline resumes without repeating an action that already succeeded.
6. **Tamper-evident audit.** Each transition and action is appended to a JSONL
   log where every entry carries the SHA-256 of the previous one.
7. **Analyst verdicts improve the rules.** A false positive produces a sanitised
   draft benign sample in the rule's `samples/` format, so the next CI run
   proves the fix. Nothing is committed or pushed automatically.

## Components (`soar/` package)

| Module | Role |
|---|---|
| `model.py` | `Incident` (normalised from the Sentinel incident shape: id, number, title, severity, status, rule ids, tactics, entities, alerts with rows), `Entity`, `Decision`, `ActionResult` |
| `playbooks.py` | Load and validate `response/playbooks/*.yaml` against `schemas/playbook.schema.json`; pick the playbook for an incident (rule id, then tactic, then severity, then `default`) |
| `engine.py` | State machine: `NEW -> ENRICHED -> AWAITING_DECISION(tier) -> DECIDED -> ACTING -> VERIFYING -> CLOSED`, plus `HELD` and `FAILED`. `handle(incident)`, `decide(token)`, `tick(now)` for timers |
| `guards.py` | Protected assets, two-person rule, rate limit, allowed actions per decision |
| `decisions.py` | Token signing and verification, approver directory per tier, nonce store |
| `store.py` | `StateStore` interface with a JSON-file implementation (Azure Table later) |
| `clock.py` | Real clock and a fake clock for tests |
| `audit.py` | Hash-chained append-only log, plus `verify()` |
| `connectors/` | `sentinel` (comment, tag, severity, status, classification), `defender` (isolate / release machine), `entra` (disable user, revoke sessions, require password reset), `firewall` (block IP on the lab VPS), `notify` (console, generic webhook, Discord, Slack, Teams payloads), `enrich` (asset criticality from the stack file, intel watchlists). All `dry_run` by default |
| `feedback.py` | Draft benign sample + tuning note from a false positive; draft suppression for a benign true positive |
| `cli.py` | `python -m soar simulate`, `decide`, `tick`, `audit verify` |

## Playbook format (sketch)

```yaml
id: credential-access-endpoint
match:
  rule_ids: [4fe7134f-ab7b-4e05-9990-90765803c995, a80d9dc0-1dc4-482b-80d3-93e8f3b419ac]
automated:
  - enrich.asset_context
  - enrich.related_events: { lookback: PT2H }
  - sentinel.comment: { template: triage_summary }
  - sentinel.tag: { tags: [credential-access, auto-triaged] }
escalation:
  tiers:
    - { name: tier1, approvers: [analyst], sla: PT15M, notify: [discord] }
    - { name: tier2, approvers: [lead], sla: PT30M, notify: [discord, email] }
  on_timeout: contain        # hold | contain (P1 only; lint enforces)
decisions:
  contain:
    actions:
      - defender.isolate_machine: { entity: Host }
      - entra.revoke_sessions: { entity: Account }
    verify: { rerun_rule_after: PT30M, expect: no_new_alerts }
    close_as: TruePositive
  monitor:
    recheck_after: P1D
  false_positive:
    close_as: FalsePositive
    feedback: draft_benign_sample
  benign_true_positive:
    close_as: BenignPositive
    feedback: draft_suppression
    suppression_max: P30D
```

## Scenario tests (pytest, fake clock, dry-run connectors)

1. P1 LSASS dump on a critical host: tier 1 silent, tier 2 approves contain, host isolated, sessions revoked, verification passes, closed as TruePositive.
2. Unapproved MCP server: analyst picks benign_true_positive, closed as BenignPositive with a 30-day suppression draft and an "add to ApprovedMcpServers" suggestion.
3. False positive: draft benign sample written in the samples format, passes `dac lint` hygiene, no public IPs or real names.
4. Contain decision on a protected asset: refused by the guard, escalated to the top tier, nothing executed.
5. Criticality-5 asset: one approval is not enough; a second, different approver completes it.
6. Forged, expired, replayed, wrong-tier and unknown-approver tokens are all rejected and audited.
7. Crash after the first containment action: resume completes the rest without repeating the first.
8. Every tier silent on a P1 playbook with `on_timeout: contain`: containment runs and is recorded as automatic; on a P3 playbook the incident goes to HELD.
9. Audit chain: editing any line makes `audit verify` fail.
10. End to end (CI, needs the emulator): a rule's true-positive sample runs on the emulator, the alert rows become an incident with entities from the rule's `entity_mappings`, and the matching playbook runs in simulation.

## Deployment (after the build, during the trial)

A Sentinel automation rule triggers on incident creation and calls a small
Logic App that forwards the incident to an Azure Function running this engine
(Consumption plan, within the monthly free grant). Decisions come back through
the same Function as signed links. The engine code does not change between
simulation and deployment; only the connectors switch from `dry_run` to `live`.
