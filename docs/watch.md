# Event watcher: when something important happens, run the right checks

`python -m watch once` looks at a short list of authoritative sources, works out what is **new since the last
look**, and fires the matching actions: a triage report, a re-run of the detection tests, a model pull plus its
sandbox grid, and one short phone message. It is meant to run every hour on your own PC.

```bash
python -m watch once --dry-run     # show what is new, change nothing (a good first run)
python -m watch once               # one pass: detect, act, record. Running it twice in a row does nothing the second time
python -m watch serve              # the same, in a loop (interval_minutes in config, plus random jitter)
python -m watch status             # pending events and the last pass
```

Nothing here is a news feed. Like `intel/`, every source is structured data from a body that publishes it for this
purpose, and feed text is never searched for names, only compared as exact fields.

## What is watched, and why each source is authoritative

| Detector | Source | Event | Why trust it |
|---|---|---|---|
| `kev` | [CISA KEV](https://www.cisa.gov/known-exploited-vulnerabilities-catalog) | `kev_stack` (high, critical with ransomware use) when the CVE's vendor and product match your stack, else `kev_new` (info) | CISA lists a CVE only on evidence of active exploitation |
| `nvd` | [NVD CVE API 2.0](https://nvd.nist.gov/developers/vulnerabilities), `lastModStartDate`/`lastModEndDate` windows per stack CPE | `cve_stack` (high, critical from CVSS 9) for CVEs created or modified since the last look, CVSS at or above `thresholds.cvss_min` | NIST does the version-range matching; a CVE is reported again only when NVD's `lastModified` changes |
| `epss` | [FIRST EPSS](https://www.first.org/epss/) | `epss_jump` (medium) when a stack CVE's percentile crosses `thresholds.epss_percentile` | Published by FIRST from a public model |
| `osv` | [OSV.dev](https://osv.dev) | `osv_stack` (high from CVSS 7, else medium) for a new advisory on an npm or PyPI package in your stack, MCP servers included | Aggregates the GitHub Advisory Database and PyPA, keyed by package and version |
| `disclosures` | The `intel/` sources (SEC 8-K Item 1.05, state breach datasets, any dataset in `intel/sources.yaml`) | `disclosure_vendor`, carrying the vendor's status (new, current, watched or past inside its monitoring window) | Government filings and open data; the organisation field must equal your vendor's name or an alias |
| `models` | The Ollama library registry (below) | `model_new` for a new tag, `model_updated` when a tag's digest changes | The registry is the source `ollama pull` itself uses |

The detectors reuse the `intel/` adapters (`intel.feeds.*`, `intel.disclosures`, the stack and vendor model, name
matching), so a fix there fixes both. Your stack comes from `intel/stack/stack.yaml` and `vendors.yaml` if they exist,
else the committed examples.

**First look.** A detector that has never run records what already exists and raises nothing (KEV, OSV per package,
disclosures, model tags per family). The exception is NVD, which looks back `nvd.lookback_hours` (24) on its first look
of each CPE, because "modified recently" is the point. After that each CPE has its own cursor, so the NVD rate limit
(5 requests per 30 seconds, 50 with a free `NVD_API_KEY`) only slows a pass down, it never loses a window.

### The Ollama endpoints (read this)

`ollama pull` reads `GET https://registry.ollama.ai/v2/library/<name>/manifests/<tag>`. The watcher uses it for the
digest (the SHA-256 of the manifest bytes) and the download size (sum of the layer sizes). Listing tags uses the standard
OCI call `GET https://registry.ollama.ai/v2/library/<name>/tags/list`, but Ollama does not document that call, and the
session this was built in could not reach the registry, so **its shape was not verified**. The documented alternative is
`models.tag_source: html`: read `https://ollama.com/library/<name>/tags` and collect the `/library/<name>:<tag>` links.
The default `auto` tries the registry first and falls back to the page; either one failing is reported in `status`, never
fatal. Check your setup once with `python -m watch once --only models --dry-run`. Tag and family names are validated
against strict patterns before they go anywhere.

## The action policy

`watch/config.example.yaml` says, per event kind, which actions run and the minimum severity (info, medium, high,
critical). Copy it to `watch/config.yaml` (gitignored) to change it. Unknown keys are refused.

| Action | What it does |
|---|---|
| `triage` | Runs the intel pipeline in-process for the affected assets (KEV, NVD, EPSS, OSV) or vendors (KEV, disclosures). Writes the report to `intel-out/watch/<time>-assets/` or `-vendors/` (the weekly report in `intel-out/` is never overwritten). Raises a review item (through the `reviews` package, type `intel`) for each P1 or P2 finding that belongs to the batch's CVEs and for each vendor disclosure, with a plain-English summary as the first note. Items have content-based ids, so the same finding is never raised twice |
| `ci` | Writes `nightops-out/ci-request.json`. The nightops controller (`python -m nightops serve`) runs the one allowlisted command `gh workflow run detections.yml --ref main` (a fixed template in `nightops/procs.py`, nothing from the event in it), at most once per hour; its answer is in `nightops-out/ci-result.json`. The watcher launches no processes. It needs the `gh` CLI signed in on that PC |
| `models` | For `model_new` and `model_updated` in an `auto_pull` family: checks the size against `budget_gb` in `sandbox/model-lineup.yaml` (counting the lineup plus what the watcher already pulled) and against what `models.target` (VRAM and RAM) can run (tier gpu: fits VRAM; mixed: VRAM plus half the RAM; ram: VRAM plus 75% of the RAM, limited to `models.tiers`). Pulls through the local Ollama API only (`POST /api/pull`, streamed; any non-loopback URL is refused), adds a `watch_*` entry to `sandbox/models.yaml` (gitignored; written to a temp file then renamed; created from the example's entries if absent; comments in an existing file are not preserved), and queues the sandbox grid (`models.scenarios`, `models.seeds`). Other families only notify |
| `notify` | Appends every event to `watch-out/events.jsonl` and sends one short message per batch through the nightops Home Assistant path (the token and `notify_service` from `overnight/config.yaml` and `NIGHTOPS_HA_TOKEN`), for example `2 stack CVEs (1 in KEV): triage ready, CI requested`. Events under `notify.ha_min_severity` are logged without a message. The console Monitor shows the log as `watch` events |

Events are written to `watch-out/state.json` before any action runs. An action that fails leaves its event pending and
is retried on the next pass, three times at most. Running `once` twice therefore creates no duplicate events, reports,
review items, CI requests, pulls or messages.

## Install (Windows, hourly, no admin)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\watch-task.ps1 install     # runs `pythonw -m watch once` every 60 minutes
powershell -ExecutionPolicy Bypass -File scripts\watch-task.ps1 status
powershell -ExecutionPolicy Bypass -File scripts\watch-task.ps1 uninstall
```

For the `ci` action, also run the nightops controller (see [overnight.md](overnight.md) and
`scripts/nightops-task.ps1`). For the phone message, set up the Home Assistant notify service as described there.
Optional: `NVD_API_KEY` (faster NVD), `SEC_USER_AGENT` (federal disclosures, see [intel.md](intel.md)).

## Add a model family

Add it to `models.families` in `watch/config.yaml`:

```yaml
models:
  families:
    - {name: gemma4, auto_pull: false}              # notify only
    - {name: qwen3.5, auto_pull: true, track: ["9b"]}   # pull new tags; also watch the 9b digest
  target: {vram_gb: 8, ram_gb: 32}
```

`name` is the Ollama library name (lowercase letters, digits, dot, dash, underscore). `track` lists tags whose digest is
checked for changes; tags the committed lineup names for the family are tracked too. Start with `auto_pull: false` and
look at the messages first. With `auto_pull: true` the budget and tier gates above decide what is actually pulled.

## Safety

Feed content is untrusted data. It never reaches an argv, a file path or code: file names come from fixed patterns or
validated ids, model names must match a strict regex, text is stripped of control characters and capped, downloads are
size-capped, and every request must be HTTPS to a known host (CISA, NVD, FIRST, OSV, the Ollama registry and library page,
SEC, and the dataset domains in `intel/sources.yaml`). `watch/` imports nothing that can start a process; the repo's
AST guards (`tests/nightops/test_nightops_launch_sites.py`) still allow only `nightops/procs.py` and
`sandbox/backends/claude_code.py`. `python -m pytest tests/watch -q` needs no network.
