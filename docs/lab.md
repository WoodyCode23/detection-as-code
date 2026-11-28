# Lab

Everything here runs on personal equipment and a personal Azure subscription.

## Components

| Piece | Role |
|---|---|
| Azure subscription, Log Analytics workspace + Microsoft Sentinel (trial) | Where rules are deployed and lab telemetry lands |
| Windows 11 VM on a home Proxmox host | Endpoint under test: Atomic Red Team, AI coding agents, canary files |
| Azure Arc + Azure Monitor Agent on the VM | Ships Security events to the workspace (AMA on non-Azure machines needs Arc) |
| Linux VPS with Azure Arc + AMA | Syslog source for upcoming Linux rules |
| Kusto emulator (Docker) | Local and CI test engine; no Azure needed |

## Windows telemetry

1. Audit policy on the VM (local GPO is fine):
   - Advanced Audit Policy > Detailed Tracking > **Audit Process Creation: Success**
   - Administrative Templates > System > Audit Process Creation > **Include command line in process creation events: Enabled**
2. Data collection rule: Windows Event Logs, custom XPath
   `Security!*[System[(EventID=4688)]]` (add `4663` once file SACLs are in place).
3. Check in the workspace:
   ```kql
   SecurityEvent | where EventID == 4688 | take 10
   ```

## Validating a rule

For each rule, the goal is to see it fire in Sentinel on lab telemetry and to
save that telemetry as a sample so CI keeps proving it.

1. Snapshot the VM.
2. Run the existing Atomic test, for example:
   ```powershell
   Invoke-AtomicTest T1003.001 -ShowDetailsBrief
   Invoke-AtomicTest T1003.001 -TestNumbers 2   # comsvcs.dll MiniDump
   Invoke-AtomicTest T1003.001 -TestNumbers 2 -Cleanup
   ```
   For the AI agent rules, use canary files and plain-language agent requests
   (see [ai-agent-detections.md](ai-agent-detections.md)).
3. Run the rule query in Sentinel Logs over the test window and confirm it returns the expected rows.
4. Export the relevant rows, replace anything identifying (hostnames, usernames,
   SIDs, public IPs), save as `samples/tp_lab_*.json` with
   `"provenance": "lab:<atomic test id> <date>"`, and add the test to `rule.yaml`.
5. Revert the snapshot.

## Public datasets

```bash
python -m dac import-otrf \
  https://raw.githubusercontent.com/OTRF/Security-Datasets/master/datasets/atomic/windows/credential_access/host/psh_lsass_memory_dump_comsvcs.zip \
  --out detections/windows/credential_access/lsass_dump_comsvcs/samples/tp_otrf_psh_comsvcs.json
```

The importer reads the archive in memory, keeps only Security-channel events with
the requested ids (default 4688) and columns from `schemas/tables/SecurityEvent.yaml`,
and records the source URL and SHA-256 in the sample.
