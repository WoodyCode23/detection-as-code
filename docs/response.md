# Response pipelines

How to run, extend and (during the Sentinel trial) switch on the response engine in `soar/`.
The design and its scenario list are in [response-design.md](response-design.md); this page
is the practical side. Everything below runs offline in dry-run first.

## Run a simulation

```bash
python -m soar simulate response/examples/lsass_critical_host.json \
    --decisions response/examples/lsass_critical_host.decisions.yaml
```

The incident goes through the real engine on a fake clock, with every connector in
dry-run, and prints a timeline: each state change, each decision, and for every action the
exact request it would have sent (method, URL, body, never a secret). No key is needed;
a throwaway signing key is generated for the run. Useful flags:

| Flag | Meaning |
|---|---|
| `--decisions FILE` | who decides what, when (format below). Without it nobody answers. |
| `--playbooks DIR` | use another playbook folder (default `response/playbooks`) |
| `--out DIR` | where feedback drafts go (default `soar-out/`, gitignored) |
| `--state-dir DIR` | keep the state files and `audit.jsonl` (default: temporary) |
| `--quiet` | hide the dry-run request lines |
| `--expect-state S` | exit 1 unless the run ends in state `S` (for CI) |

Examples shipped in `response/examples/` (each `X.json` has an `X.decisions.yaml`):

| Incident | What it shows |
|---|---|
| `lsass_critical_host` | tier 1 silent, tier 2 contains, verification passes. With `.no_response.decisions.yaml`: nobody answers and the P1 playbook contains automatically |
| `lsass_protected_dc` | protected asset: a tier 1 approval is refused and escalated; two top-tier approvers needed (criticality 5) |
| `lsass_critical5_host` | criticality 5: one approval is not enough, the same person twice is rejected |
| `mcp_unapproved_server` | benign true positive with a 14 day suppression draft and an "add to the approved list" suggestion |
| `lsass_authorised_test` | false positive: sanitised draft benign sample plus tuning note |
| `agent_credential_access` | monitor, the rule fires again, re-escalation, then containment |
| `ssh_bruteforce`, `cloud_role_assignment`, `identity_signin_anomaly` | the other playbooks. Their rules are not in the repo yet, so these incidents are illustrative |

The first four incidents are built from the existing rules' true-positive samples (the alert rows
are the rule's output columns; the entities come from the rule's `entity_mappings`). CI does the
same thing live: `tests/e2e` runs the sample on the Kusto emulator and feeds the result rows in.

### The decisions script

```yaml
start: "2026-11-27T10:00:00Z"      # fake clock when the incident arrives
signals: ["+45m"]                  # moments the rule fires AGAIN (what verification and monitoring see)
events:
  - { at: "+20m", approver: bob, decision: contain }
  - { at: "+25m", approver: carol, decision: benign_true_positive, params: { suppress_for: P14D } }
until: "+2d"                       # optional
```

`at` is an offset (`+30s`, `+15m`, `+2h`, `+1d`, or combined like `+1d30m`) or an absolute UTC time.
An event exactly at a tier's deadline arrives in time. `tier:` forces the tier name the token claims
(to test wrong-tier tokens); `authenticated_as:` forces the caller identity.

## Playbooks

One YAML file per playbook in `response/playbooks/`, validated against
[`schemas/playbook.schema.json`](../schemas/playbook.schema.json) plus semantic checks
(`python -m soar playbooks` runs them; the tests do too).

```yaml
id: credential-access-endpoint
match:                       # all keys must match; any value within a key
  rule_ids: [4fe7134f-ab7b-4e05-9990-90765803c995]
  severity: [High]           # also: priority [P1..P4], tactics, entity_types, tables
automated:                   # stage 1: SAFE actions only
  - enrich.asset_context
  - sentinel.tag: { tags: [credential-access] }
escalation:
  tiers:
    - { name: tier1, approvers: [analyst], sla: PT15M, notify: [discord] }
    - { name: tier2, approvers: [lead],    sla: PT30M, notify: [discord, teams] }
  on_timeout: contain        # hold (default) | contain
decisions:
  contain:
    actions:
      - defender.isolate_machine: { entity: Host }
      - entra.revoke_sessions: { entity: Account }
    verify: { rerun_rule_after: PT30M, expect: no_new_alerts }
  monitor:               { recheck_after: P1D }
  false_positive:        { feedback: draft_benign_sample }
  benign_true_positive:  { feedback: draft_suppression, suppression_max: P30D }
```

Selection order: rule id, then tactic, then severity or priority, then `default`; among equals the
playbook with more match keys wins. Validation rules worth knowing:

* `on_timeout: contain` is only valid when the match is restricted to High severity (`severity: [High]`
  or `priority: [P1]`).
* Each decision may only name actions it is allowed to run: `contain` may run containment actions,
  the other three and stage 1 only safe ones.
* `default` must exist and must have an empty match. It offers no containment.

Actions (`soar/actions.py`): `enrich.asset_context|related_events|watchlist_match`,
`sentinel.comment|tag|set_severity`, `notify.send` (safe); `defender.isolate_machine`,
`entra.revoke_sessions|disable_user|require_password_reset`, `firewall.block_ip`,
`azure.remove_role_assignment` (containment). An action applies to every matching entity of its type
(role assignments are read from the alert evidence).

## The decision flow

1. **Stage 1** runs the playbook's `automated` actions and records each as a step.
2. **Tier 1** is asked. The shared channel gets a notice with no credentials. Each approver receives
   their own decision links over a private route (`notify_env` in `response/approvers.yaml`, the NAME of
   an environment variable holding their own webhook). In dry-run the log shows
   `would deliver 4 decision links privately to alice` and nothing else.
3. A silent tier escalates to the next after its SLA. After the last tier: `hold` (state `HELD`, a human
   can still decide) or, on a High playbook, automatic containment recorded as `auto: no human response`.
4. A **decision** is a signed token plus the caller's authenticated identity. The engine checks the
   signature, expiry, incident, that the approver exists and holds a role the tier accepts, that the
   tier has been reached, that the playbook offers that decision, that `authenticated_as` equals the
   token's approver (mandatory), and that the nonce was never used (an atomic gate).
5. **Guards** (engine-enforced) apply to a contain decision: protected assets need the top tier,
   criticality 5 needs two different authenticated approvers, an hourly cap on containment actions, and
   automatic containment is refused for protected, criticality 5 and unknown-criticality targets.
6. After containment the run waits to **verify** (the rule must not fire again), then closes as
   TruePositive. `monitor` waits and re-escalates on recurrence. The two verdicts that are not
   containment close the Sentinel incident and write feedback drafts (below).

Guards judge the exact object an API call will act on. Entity names are matched in every form (host
name, FQDN, first label; UPN, `DOMAIN\name`, object id); the most restrictive stack entry wins. Before
acting, Defender is looked up by exact `computerDnsName eq '...'` (quotes doubled, never a prefix) and
the Entra object id is resolved with Graph, then the guards run again on the resolved machine or user.
A mismatch, an ambiguous result or an unresolvable id refuses the action: a human decision goes to the
top tier, an automatic one goes to `HELD`.

### State, crashes and concurrency

State is one JSON file per incident (`soar-state/runs/`), plus one marker file per used nonce.
Every step has an idempotency key and a `succeeded` step is never run again, so `resume` (or the next
`tick`) continues a crashed run without repeating an action. Decisions, ticks and resumes for one
incident are serialised with a lock, and `save` fails on a stale copy (optimistic version). The same
interface maps onto Azure Table (ETag for the version, a conditional insert for the nonce).

### Audit log

`audit.jsonl` is hash chained. `python -m soar audit verify [--expect-head HASH]` walks it and names the
first line that was edited, removed or reordered. Record the head hash somewhere else (the closing
Sentinel comment includes the chain head before close) to also detect a truncated tail. Tokens and
secrets are redacted before anything is written.

## Feedback drafts

`false_positive` writes `soar-out/incident-N/samples/benign_fp_incident_N.json` (the rule samples
format, provenance `lab:incident N (draft from analyst verdict)`) and `tuning-note.md`. The sample
is sanitised: hostnames, accounts and UPNs become lab values, public IPv4 and IPv6 become documentation
addresses, credential-looking flags and values, URL query strings, GUIDs, SIDs, user profile paths,
other host names and UNC hosts are replaced. A final validator then checks the result and the draft is
REFUSED, with the reason and nothing written, if anything public, secret-looking or high-entropy
survives. The sample is expected to fail `dac test` until the rule is tuned: that is the proof the fix
works. Nothing is committed for you.

`benign_true_positive` writes `suppression-draft.yaml` whose expiry can never be later than the
playbook's `suppression_max` (a shorter `suppress_for` is honoured). It contains real identifiers and
is marked do-not-commit.

## Going live during the Sentinel trial

Nothing changes in the engine; connectors switch from dry-run to live one at a time.

1. Copy `response/config.example.yaml` to `response/config.yaml` (gitignored). Fill the Sentinel
   subscription, resource group and workspace. Keep everything `dry_run` and run `simulate` with
   `--config` until the requests look right.
2. Create an app registration for the engine. Grant only what each connector needs: Sentinel Responder
   (or a custom role limited to incident write) on the workspace; the Defender `Machine.Isolate` and
   `Machine.Read.All` permissions; Graph `User.RevokeSessions.All`, `User.EnableDisableAccount.All`,
   `User-PasswordProfile.ReadWrite.All`, `User.Read.All`; a role-assignment delete permission scoped
   to the lab subscription for `azure.remove_role_assignment`.
3. Put credentials in the environment, never in a file: `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`,
   `AZURE_CLIENT_SECRET` (or a per-connector `SOAR_TOKEN_SENTINEL`, `SOAR_TOKEN_DEFENDER`,
   `SOAR_TOKEN_ENTRA`, `SOAR_TOKEN_AZURE`); `SOAR_FIREWALL_URL` and `SOAR_FIREWALL_TOKEN` for the VPS
   agent; `SOAR_NOTIFY_<CHANNEL>_URL` for webhooks; one `SOAR_APPROVER_<NAME>_URL` per approver for
   private delivery; and `SOAR_SIGNING_KEY` (at least 32 random characters).
4. Set one connector at a time to `mode: live` in the config. Start with `sentinel` and `notify`
   (comments, tags, closing), then `entra` revoke-only, and only then the containment connectors. A live
   connector with missing credentials is an error, not a silent dry-run. `SOAR_FORCE_DRY_RUN=1` forces
   everything back to dry-run.
5. Add every asset the lab cares about to `response/stack.yaml` (criticality, `protected`, `upn` and
   `object_id` for accounts). Assets missing from the file get criticality 2 and are never contained
   automatically: a human must decide, so an incomplete stack file cannot let automation isolate an
   unrecorded critical machine. Set `policy.auto_contain_unknown_assets: true` only once the file is
   complete (accounts known only by object id stay human-only either way).
6. Wire Sentinel to the engine: an automation rule on incident creation calls a Logic App that posts the
   incident to the Function running `python -m soar handle`. The decision endpoint must authenticate the
   caller and pass that identity as `authenticated_as`; use `python -m soar token` for manual lab use.
   The deployment notes are at the end of [response-design.md](response-design.md).

Live HTTP calls are not covered by the automated tests; the dry-run output is. Check the first live
action of each connector by hand.

## Tests

```bash
python -m pytest -q tests/soar      # scenarios 1 to 9 and the security tests, offline, fake clock
DAC_KUSTO_URL=http://localhost:8080 python -m pytest -q tests/e2e    # scenario 10, needs the emulator
```
