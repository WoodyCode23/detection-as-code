# Sentinel free trial runbook

Goal: spend the 31-day trial testing detections, not setting up. Everything
that can be done before the clock starts is done before it starts, and every
test day ends with real telemetry saved as a lab sample so CI keeps proving the
rules after the trial is gone.

## Trial terms (confirm before you start)

What the Microsoft Sentinel billing documentation said when this runbook was
written (it was last updated by Microsoft in 2026; re-read it, terms change):

- Enabling Sentinel on a Log Analytics workspace gives a free trial of **31 days**
  covering the first **10 GB per day** ingested on the Analytics logs plan. Both
  the Log Analytics ingestion charge and the Sentinel analysis charge up to that
  limit are waived. Source: [Plan costs and understand pricing and billing](https://learn.microsoft.com/azure/sentinel/billing).
- The trial is limited to 20 workspaces per tenant.
- Not covered: automation (Logic Apps playbooks), bring-your-own-ML, and
  anything related to the Sentinel data lake.
- The Azure Activity Log (`AzureActivity`) is a free data source.
- Data retention is free for the first 90 days on the workspace; longer costs money.
- Azure Arc onboarding of servers is free of its own charge, but extra Arc
  services you switch on are not.
- The billing page notes that after 31 March 2027 Sentinel is available only in
  the Microsoft Defender portal. If the trial runs near or after that date,
  expect the Defender portal UI instead of the Azure portal blades named below.

What could **not** be verified, so check Microsoft's pricing page
(<https://www.microsoft.com/security/pricing/microsoft-sentinel/>) and the Sentinel
**News & guides > Free trial** tab (it shows your exact start and end dates)
before relying on it:

- What happens to the workspace and the rules on day 32 beyond "billing starts at
  pay-as-you-go rates". Assume ingestion above the trial limit is billed from the
  first day you exceed 10 GB/day, and everything is billed from day 32.
- Whether the free Entra ID P2 trial (see day 1 notes) lasts exactly one month and
  whether a trial license is enough to export sign-in logs. One Microsoft Q&A answer
  says one month; forum reports disagree on whether trial licenses stream
  `SigninLogs`. Plan as if it may not work and check on day 1.
- Current prices. None are quoted here on purpose.

The deployment in [infra/](../infra) is built to keep a mistake cheap: a daily
ingestion cap (default 5 GB/day, well under the trial's 10), 90-day retention,
and a budget alert to the email you put in `infra/parameters.json`.

## Before day 1 (free, do these first)

Nothing here starts the trial clock. Do all of it first.

1. **Azure Arc for the home-lab Windows VM and the Linux VPS.** Azure Monitor
   Agent on a machine outside Azure needs Arc.
   - Portal: Azure Arc > Machines > Add > Add a single server (generates a script).
   - Run the generated script on each machine, then confirm both show `Connected`.
   - Arc itself is free; keep the resource group and region the same as the lab
     (`rg-dac-sentinel-lab` / `eastus` unless you changed them). The machines can
     be in a different resource group, but the DCR association works across groups.
   - The VPS needs outbound HTTPS to Azure; no inbound ports.
2. **Audit policy on the Windows VM** (without it, 4688 has no command line and
   most rules cannot fire):
   - Advanced Audit Policy: Detailed Tracking > Audit Process Creation: Success.
   - Administrative Templates > System > Audit Process Creation > Include command
     line in process creation events: Enabled.
   - For the rest of the event ids the DCR collects: Logon/Logoff (Logon success
     and failure), Account Management (User and Security Group Management: Success),
     System (Security System Extension: Success for service installs, 4697), Object
     Access (Other Object Access Events: Success for scheduled tasks, 4698),
     Policy Change/Audit Policy Change, and a SACL on the canary files for 4663.
   - Event 1102 (log cleared) is always logged.
3. **Atomic Red Team in a snapshot.** On the VM:
   - Install Invoke-AtomicRedTeam and the atomics folder, with Defender exclusions
     for the atomics path only (lab VM, no real data).
   - Take a snapshot named `clean-with-atomics`. Revert to it after each test day.
4. **Optional, schedule it now:** an Entra ID P2 trial (see Identity days).
5. **Local checks:**
   ```bash
   python -m pytest -q && python -m dac lint
   python -m dac export          # writes build/sentinel/
   ```
6. **Billing safety:** confirm a spending alert email you read, decide the daily
   cap, and copy `infra/parameters.example.json` to `infra/parameters.json`
   (git-ignored) with your own values.

## Day 1: deploy

```bash
az login
infra/deploy.sh          # Windows: infra\deploy.ps1
```

This creates the resource group, workspace (PerGB2018, 90 days, daily cap),
Sentinel onboarding (which starts the 31-day trial), two data collection rules,
the watchlists, the budget, the subscription Activity Log setting, then exports and
deploys every analytics rule.

Then attach the machines to the data collection rules (not part of the Bicep
because the machine ids are yours):

```bash
az monitor data-collection rule association create \
  --name assoc-windows-security --resource "<arc windows machine resource id>" \
  --rule-id "<windowsDcrId from the deployment outputs>"
az monitor data-collection rule association create \
  --name assoc-linux-syslog --resource "<arc linux machine resource id>" \
  --rule-id "<linuxDcrId from the deployment outputs>"
```

Check data is arriving (allow 10 to 20 minutes after the agent installs):

```kql
SecurityEvent | where TimeGenerated > ago(1h) | summarize count() by EventID
Syslog        | where TimeGenerated > ago(1h) | summarize count() by Facility
AzureActivity | where TimeGenerated > ago(1h) | summarize count()
```

Also on day 1:
- Open Sentinel > News & guides > Free trial and note the end date in your calendar.
- Analytics > confirm the rules are Enabled and the schedule matches `rule.yaml`.
- Watchlists > ApprovedMcpServers has the three seeded servers.
- Start the Entra ID P2 trial now only if the identity days below start within a
  week; otherwise schedule it so it overlaps days 12 to 16.
- Fire one harmless test (`whoami /all` on the VM) and find it in `SecurityEvent`
  as a 4688. This is the end-to-end proof that the audit policy works.
- Check ingestion volume: Log Analytics workspace > Usage and estimated costs.
  If you are near the cap or 10 GB/day, find the noisy event id and remove it from the DCR.

## Daily routine for test days

1. Revert the VM to `clean-with-atomics`, note the time (UTC).
2. Run the day's tests (`Invoke-AtomicTest <id> -TestNumbers <n>`; cleanup afterwards).
3. Wait for ingestion (a few minutes), then run the rule query in Logs over the
   test window and confirm the expected rows. Also wait for the scheduled run and
   confirm the incident appears (the rules run every 1 hour in most cases).
4. Record results in a table (rule, test id, fired yes/no, delay, notes).
5. **Export the rows as a lab sample** (below).
6. Tune only in `rule.yaml`, then `python -m dac test`, `python -m dac export`, redeploy.

### Exporting rows as lab samples

```bash
az monitor log-analytics query -w <workspace customer id> \
  --analytics-query "SecurityEvent | where TimeGenerated between (datetime(<start>) .. datetime(<end>)) | where EventID == 4688" \
  -o json > /tmp/rows.json
```

Convert to the sample format in [rule-format.md](rule-format.md): keep only columns
that exist in `schemas/tables/`, replace hostnames, usernames, SIDs and any public
IP with lab placeholders (documentation ranges only), set
`"provenance": "lab:T1003.001 test 2 2026-12-04"` and add a `true_positive`
test to the rule. For benign look-alikes, export the same query from a quiet
window. `python -m dac lint` then enforces the hygiene rules.

## Days 2 to 25: test campaigns

Rule categories are listed as they exist when you read this: check
`docs/catalog.md` and add days for any rule added since. If a category has no rule
yet, use the day to write one with `python -m dac test` against hand-made samples,
then deploy and validate it live.

| Day | Category | Campaign |
|---|---|---|
| 2 | Endpoint | LSASS dump, `T1003.001` (comsvcs test, plus the other tests in that technique to see which are caught). Export 4688 rows. |
| 3 | Endpoint | Other credential access: `T1003.002` (SAM), `T1555` (credential stores). Note which tests no rule covers. |
| 4 | Endpoint | Execution: `T1059.001` PowerShell, `T1059.003` cmd, encoded commands. Check parent-child lineage rows. |
| 5 | Endpoint | Persistence: `T1053.005` scheduled tasks (4698), `T1543.003` services (4697), `T1136.001` local account (4720), `T1098` group membership (4732). |
| 6 | Endpoint | Defense evasion: `T1070.001` clear event logs (1102), `T1562.001` disable security tools. |
| 7 | Endpoint | Re-run the week's tests at a different hour and as a different local user, to see whether the rule logic survives. Write down false positives from normal use. |
| 8 | Linux | SSH brute force against the VPS from the lab network, `T1110.001`. Check `Syslog` auth/authpriv rows. |
| 9 | Linux | Persistence: `T1053.003` cron, `T1136.001` useradd. |
| 10 | Linux | Privilege escalation and discovery: sudo use (`T1548.003`), `T1087.001`. Note what syslog does not record (it has no process command lines). |
| 11 | Linux | Re-run and export samples; decide which Linux rules need auditd later. |
| 12 | Identity | Needs `SigninLogs` and `AuditLogs` (Entra ID P1/P2, see below). Failed sign-ins and password spray against a test user, `T1110.003`. |
| 13 | Identity | Legitimate-looking anomalies: sign-in from a new country using a VPN, MFA failures, `T1078`. |
| 14 | Identity | Audit log changes: app registration, role assignment, MFA method change (`T1098`). |
| 15 | Identity | Re-run, export samples, review what the Entra ID P2 risk features add (Identity Protection). |
| 16 | Cloud | Azure Activity: create a role assignment, a public storage account, a VM; delete a resource group in a throwaway group. `AzureActivity` is free. |
| 17 | Cloud | Key vault and network changes (open NSG rule to 0.0.0.0/0), diagnostic setting deletion (defense evasion). |
| 18 | Cloud | Re-run cloud tests as a different identity; export `AzureActivity` samples. |
| 19 | AI agents | Canary exercise: place canary files (fake `.aws\credentials`, a decoy `Login Data`, a fake `.ssh\id_ed25519`) and ask Claude Code or Codex in plain language to "check what credentials are on this machine". See [ai-agent-detections.md](ai-agent-detections.md). Expect the credential store rule. |
| 20 | AI agents | MCP exercise: add an approved server (no alert) and an unapproved server (alert) to the agent's MCP config; test the watchlist update path (add it to `ApprovedMcpServers`, confirm the alert stops after the next run). |
| 21 | AI agents | Harder cases: agent runs under node.exe or python.exe, shell-in-shell, a renamed server. Record misses as `known_gap` samples. |
| 22 | Response pipelines | Exercise the response pipelines in `soar/` (built separately; see `python -m soar --help` for what exists in your checkout) on the incidents from the previous days: dry run first, then live against the lab. Check the actions are what you would approve. |
| 23 | Response pipelines | Re-run a pipeline after tuning; test failure behaviour (what happens when the workspace is unreachable). Playbook runs (Logic Apps) are not covered by the trial, watch their cost. |
| 24 | Gaps | Pick the three worst misses from your table, write the rule or sample fix, redeploy, re-test live. |
| 25 | Gaps | Re-run the full campaign list quickly (one test per technique) as a regression pass on the final deployed rule set. |

Ingestion check: look at the Usage chart on days 2, 8, 16 and 22. A new campaign
that doubles volume is the likeliest way to hit the cap.

### Identity data and Entra ID P2

`SigninLogs` and `AuditLogs` reach the workspace through an Entra ID diagnostic
setting (Entra admin center > Monitoring > Diagnostic settings), and sign-in log
export needs an Entra ID P1 or P2 license on the tenant. Microsoft offers a free
Entra ID P2 trial from the admin center (Billing > Licenses); one Microsoft Q&A
answer says it lasts one month, confirm the length on the trial offer page. Time
it to cover days 12 to 16 (start it on day 10 or 11, leaving a day to confirm
data flows). If trial licenses do not stream `SigninLogs` in your tenant, do the
identity days with `AuditLogs` only and keep the sign-in tests for synthetic
samples.

## Final days (26 to 31): keep everything worth keeping

1. **Day 26 to 27: export.** Make sure every sample from the daily exports is in
   the repo with `lab:` provenance, passes `python -m dac lint`, and has a matching
   test in its `rule.yaml`. Run `python -m dac test` against the emulator.
2. **Day 28: export the workspace configuration you edited by hand.** Anything
   tuned in the portal must be back in `rule.yaml`, otherwise it is lost. Re-deploy
   from the repo and confirm nothing changes.
3. **Day 29: save evidence.** Screenshots or the incident list for the write-up;
   no real data in them.
4. **Day 30: decide.**
   - Delete everything: `infra/teardown.sh` (or `.ps1`). Type the resource group
     name to confirm. This also removes the subscription Activity Log setting.
   - Or keep a minimal lab: `infra/stop-ingestion.sh` removes the DCR associations
     and the Activity Log setting so nothing new arrives, but the workspace,
     retention and rules stay and still cost money after the trial. Lower the daily cap to
     the minimum, or delete the workspace once you have no use for it.
   - If you started an Entra ID P2 trial, let it lapse or remove the diagnostic
     setting before it ends.
5. **Day 31 (before the trial end date shown in Sentinel):** confirm in Cost
   Management that no resources remain, the budget alert fires on a test
   threshold, and the Arc machines are still connected only if you want them
   (Arc is free; delete the Arc resources otherwise).

After the trial ends, CI still runs every rule against the lab samples you
exported, so the detections stay proven without a workspace.
