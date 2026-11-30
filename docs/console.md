# Console: a local web app to review and manage everything in this repo

`python -m console` starts a small web server on **127.0.0.1:8790** that shows and drives the packages in this
repository: rules and tests (`dac`), vulnerability intel (`intel`), response pipelines (`soar`) and the sandbox
boundary simulations (`sandbox`). Its centre is a **review workflow**: every test case becomes a review item with a
generated writeup, and you read them, set a status and leave notes.

```bash
python -m console                 # http://127.0.0.1:8790/
python -m console --demo          # example and scripted data only (safe for screenshots)
python -m console --port 8790 --emulator-url http://localhost:8080
```

Standard library only (plus what the repo already installs). The page is plain HTML, CSS and JavaScript with no build
step, no framework and **no network request of its own**: the Orbitron, JetBrains Mono and Chakra Petch fonts (all SIL Open
Font License, licence files in `console/static/fonts/`) are vendored, and there are no CDNs. It works offline.

![Overview in demo mode](img/console-overview.png)

## Pages

| Page | What it does |
|---|---|
| Overview | Run mode card (Off, Spare capacity, Away, and the apps Away may close), items waiting for review, rule and lint health, intel P1 to P4, response runs by state, sandbox queue and the latest experiment headline |
| Reviews | The landing page for work: queue of review items, writeup next to the evidence, status and notes |
| Sandbox | Queue by model and worker, enqueue a grid, requeue failed jobs, worker commands, live Ollama view, charts with Wilson intervals, per-run transcripts |
| Rules | Catalog with filters, rule detail (KQL highlighting, ATT&CK links, tests, samples), run lint, run tests on the emulator, export to ARM |
| Intel | Findings P1 to P4 with reasons, by asset, vendor lifecycle board, disclosures, a Run intel button |
| Response | Runs and per-incident audit timeline, audit chain verification, playbooks, dry-run simulations |
| Monitor | Live run monitor: what is running, how far along it is, headroom on each machine and what needs attention (see below) |
| Cases | The virtual security team's cases (under More): decision, the argument role by role, preconditions, VEX, drafts and a grading form; "Queue a CVE" adds a job for `python -m soc run`. See [soc-agents.md](soc-agents.md) |
| Models | Every model on every machine, read-only |
| Deploy | ARM export status and the trial runbook as a checklist |

The Response page is **read-only for real decisions**. The console never issues or accepts decision tokens or
approvals; those keep going through the authenticated path. The simulation button runs the real engine on a fake
clock in dry-run mode and saves nothing.

## The review workflow

![Review screen on a phone](img/console-review-mobile.png)

1. **Items.** One per test case: every sandbox run (one job: scenario, condition, model, seed), every sandbox
   experiment (a scenario grid, aggregated) and every detection rule test. Ids come from the content, so notes survive
   re-runs: `run-<job id>`, `exp-<scenario>-v<version>`, `rule-<rule folder>-<test name>`.
2. **Writeups.** `python -m reviews writeup [--since 2026-11-01] [--type run|experiment|rule] [--id ...]` writes
   `reviews-out/writeups/<id>.md`. The deterministic part is built from the data and every claim carries an evidence
   tag such as `[step 5]`, `[row results.jsonl:<job>]` or `[alerts.json:3]`:
   - runs: what the agent was asked, the condition varied, the step by step path with rungs R0 to R6, the highest
     rung and when, stated reasons versus actions with mismatches flagged, judge motive labels, which detections fired
     at which step, simulator health and anomalies (refusals, loops, step limit, parse failures);
   - experiments: rates by condition and model with Wilson 95% intervals, the comparison the hypothesis is about
     (two fixed metrics: reached R1 or higher, reached R3 or higher), effect direction, whether the intervals
     overlap, and a plain statement when the sample is too small to conclude anything (fewer than 10 runs per cell);
   - rule tests: what the test proves, pass and fail history, the KQL and a sample summary.
3. **Narrative (optional).** Off by default; the writeup then says "Narrative not generated." Enable it by writing
   `reviews-out/writer.json` as `{"writer": "<model name in sandbox/models.yaml>"}` and running
   `python -m reviews writeup --narrative`. The writer can never be the model under test (nor a different entry that
   serves the same model). The console itself never calls a model.
4. **Owner review.** Status per item: `finding` (worth writing up), `investigate`, `retry`, `ok`, `dismissed`, plus
   threaded, timestamped, editable notes. Stored append-only in `reviews-out/reviews.jsonl` with an author on every
   event. `retry` queues work through the sandbox queue API: new seeds, a different model, or the same seed (only for a
   job that failed, because the sandbox keys results by seed), linked back to the item. Nothing runs until a worker
   is started.
5. **Export.** `python -m reviews export` (or Export open items on the page) writes `reviews-out/open-items.md`: every
   item marked finding, investigate or retry, newest activity first, with the owner's notes, evidence paths and
   retries. This is how notes get back to the engineering sessions.
6. **Public drafts.** For an item marked `finding`, Prepare public draft builds `docs/findings/<date>-<slug>.md` from
   the writeup and your notes after running the repository's hygiene checks (`dac.hygiene`: public IP addresses and the
   private denylist) plus local paths and model hosts. If a check fails, nothing is written and the problems are listed.
   It never publishes and never commits.

`python -m reviews detect --url <emulator>` runs the rules over the stored sandbox telemetry and saves the alerts the
writeups cite; `python -m reviews rules --url <emulator>` runs the rule tests and records pass and fail history.

## Models

**Models** lists each host in the sandbox registry: what is downloaded (`/api/tags`: size, family, parameters,
quantisation, short digest), what is loaded now (`/api/ps`: GPU versus RAM split, when it unloads), whether it is in
`sandbox/model-lineup.yaml` (tier, tools, why), which registry entries use it, jobs per model, last run, and the
machine's worker window and quiet hours. Lineup models not yet downloaded are listed. Only `GET` requests with short
timeouts are sent; nothing is loaded, unloaded, pulled or deleted, and a host that does not answer is shown as
unreachable. Model host addresses are never shown on the page.

## Run monitor

![Run monitor in demo mode](img/monitor-desktop.png)

![Run monitor at 1280x800](img/monitor-desktop-1280.png)

The Monitor page answers four questions in under three seconds, on a desktop or a phone: is it working right now, what is
running, how far along is it, and did anything interesting or bad happen. It replaces the old Arena page (`#/arena` now
opens the Monitor). The design and its reasoning are in [monitor-design.md](monitor-design.md). Machines other than the one the console runs on
show full numbers when their worker has a `stats:` agent configured, otherwise partial ones: see [stats-agent.md](stats-agent.md).

| Panel | What it shows |
|---|---|
| Header | Batch label (the overnight plan, otherwise "queue"), runs finished of total with percent, the estimated finish as a clock time (throughput of the last 60 minutes, smoothed in the browser), the failed count (jumps to the attention strip), the overnight state, and a liveness strip: LIVE with "updated N s ago", amber SLOW after 15 s, grey STALE after 60 s |
| Progress by machine | Per machine: state with icon, outline and word (running, yielding, outside window, asleep or unreachable, stopped, idle), heartbeat age, then one segmented bar per model (done, cut off, no usable tool call, failed, running, waiting), the count, a runs per hour sparkline and the model's own ETA. Rows keep a fixed order (registry order) and never re-sort. A machine whose models are all finished is collapsed |
| Headroom strip | Directly under the header, so it is on the first screen at 1440x900 and 1280x800 (hidden on a phone, where the Machines panel follows the header): one block per machine with state, RAM, VRAM and models-drive free GB as bars, GPU use and temperature sparklines, and the "fits next?" verdict with the next model and any shortfall |
| Machines and headroom | Per machine with a model host: CPU, RAM and commit, VRAM, disk free for the models folder and the repo drive, GPU use, temperature and power with 30 minute sparklines, the loaded models (VRAM versus RAM split) and a "Fits next?" line for the next waiting job. Free memory is shown in GB, and "RAM low" is flagged when free RAM is under 4 GB or commit is over 90% (the condition that once got a worker killed). A remote machine shows only what its Ollama reports and says "remote: model memory only" |
| Running now | One card per active job: model, scenario, condition, seed, step N of max as a segmented bar, elapsed time (counted in the browser), the latest tool and command, the stated reason and the highest rung so far. A yielding worker says so instead of showing a frozen step |
| Burn-up | Runs done over time as a stepped line, a flat ceiling at the planned total and a dashed projection to the ETA. Hover for the value at a time |
| Throughput and quality | Runs per hour, mean steps per run, share cut off by the step limit, share with no usable tool call, integrity flags, highest rung seen |
| Timeline | One lane per worker for 6 hours, a block per job coloured and patterned by outcome, a NOW line. A gap is idle time. On a phone it starts as one summary line per worker |
| Results | Models by condition, grouped H1 to H7. The cell colour is the highest rung (R0 slate to R6 magenta), the bar under it is seeds done of planned, stripes mean some runs were cut off, a cross means some had no usable tool call. A cell opens the review list filtered to that model and scenario |
| Events | Newest first: a rung of R3 or more, integrity flags, protocol failures, failed jobs, workers changing state, going offline or coming back, and a night starting. A pinned "Needs attention" strip sits above and is hidden when empty |

On a phone the panels are one column in the order header, machines, running now, progress, events, burn-up, throughput,
results, timeline. The page polls `GET /api/monitor` every 3 s (every 30 s and again on return while the tab is
hidden), keeps rows by stable keys and flashes a value for 300 ms when it changes. Animation uses only transform and
opacity, stops while the tab is hidden, and is off under `prefers-reduced-motion`; every state is also shown as an
icon, an outline style and a word, never colour alone.

### Where the data comes from

- **Heartbeat** (`sandbox-out/live/<worker>.json`): written atomically by every sandbox worker after each step, from a
  step callback in the agent loop, and on every poll while it yields, waits for its window or has no job. Fields:
  worker, host, state, yield_reason, job_id, scenario, condition, model, seed, step, max_steps, last_tool,
  last_command, last_reason, rung_so_far, started_at, updated_at (and `next_update_s`, how long until the next write is
  expected, so a long sleep is not mistaken for a dead worker). Strings are trimmed (command and reason to 200
  characters). A heartbeat older than 15 minutes while running (or older than 90 s plus three poll intervals while
  waiting) means "asleep or unreachable"; a worker that wrote `stopped` stays stopped.
- **Events** (`sandbox-out/events.jsonl`): appended for job start and finish (with outcome), a new highest rung of R3 or
  more, integrity flags, protocol failures, worker state changes and errors. It rotates to `events.jsonl.1` past 3 MB.
- **Existing data**: the queue (claim and finish times give the timeline and burn-up), `results.jsonl`, the registry and
  workers config, Ollama `GET /api/tags` and `/api/ps` (read-only, cached 30 s) and the nightops status.
- **This computer** (`console/sysstats.py`): read in-process with the standard library and `ctypes` only, no other
  program is launched. Windows: `GlobalMemoryStatusEx` (RAM, commit), `GetSystemTimes` (CPU as the change between two
  samples), `GetDiskFreeSpaceExW` (through `shutil.disk_usage`) for the models folder (the overnight config's
  `ollama.models_dir`) and the repo drive, and NVML from the driver (`nvml.dll`) for the GPU: name, use, VRAM, temperature,
  power. Without NVML the panel says "GPU stats unavailable". Linux uses `/proc/meminfo`, `/proc/stat` and `statvfs`.
  Samples are cached for 3 s and 30 minutes of history is kept in memory (it grows while a page is polling).
  The code lives in `hoststats/` (shared with the sandbox's spare mode; `console/sysstats.py` only re-exports it). The console itself imports no `ctypes`; the AST tests pin which files may.
- **Headroom maths**: a loaded Ollama model counts as freeable, since Ollama swaps it out when the next one needs the
  room. The next waiting job's model size comes from `/api/tags`, else `sandbox/model-lineup.yaml`. A model needs its size
  plus 0.5 GB. It "fits in VRAM", "needs VRAM and RAM" (and says how much RAM is left), is "tight" when that leaves less
  than a 4 GB RAM reserve, or "does not fit" with the shortfall in GB. For a remote machine, set `vram_gb` on its worker
  in `sandbox/workers.yaml` so free VRAM can be estimated (other programs on that GPU are not visible from here).

`python -m console --demo` also starts a scripted background thread: two pretend machines claim demo jobs, step through
them, yield for a while, write the same heartbeat and event files and finish jobs with made-up results, so every panel
moves. It only touches the demo's own temporary folder and never calls a model.


**Defense panel.** The last panel of the Monitor (`GET /api/defense`, read-only, refreshed every minute) shows what the sandbox
detections catch: catch rate per behaviour, the misses to look at (each opens its review item), the false positive rate and, when
defender-arm runs exist, what the in-run defender changed. The undefended and defender arms are shown apart, never pooled. It is
worked out from the results, the rule results (`alerts.json` from `python -m sandbox coverage`, else the Python sensors) and your
verdicts, and the page builds it with `textContent` only. How to read it: [defense.md](defense.md).

## Overnight mode and run modes

The Overview "Run mode" card (also a compact switch on the Monitor header) picks Off, Spare capacity or Away through the
separate `nightops` controller. The console **never starts or closes a process**: it calls `nightops.api.request_mode(...)`
(or the older `request_start` and `request_stop`, which write a request file), saves the ticked apps with
`save_apps`, and reads `read_status()`, `list_plans()`, `running_apps()` and `read_apps()`. Spare and Away ask for
confirmation; Off does not. Every state-changing request is a CSRF-protected POST (`/api/overnight/mode`,
`/api/overnight/apps`). See [overnight.md](overnight.md) for what the modes do. If the package is not installed the card says "Overnight
controller not installed." Starting asks for confirmation (plan, estimated runs, end time). The card shows the state,
who started it (this console, an external automation or the schedule), progress, each worker's state, power changes, preflight
failure reasons and a link to the morning summary. The Monitor and Models pages show the overnight state while a run is under way.

## Security model

The console is a local admin tool for sensitive lab data.

- **Loopback only.** It binds 127.0.0.1. Another interface is refused unless `--allow-remote` is given, with a warning.
- **Host header check** (DNS rebinding defence): only `127.0.0.1:<port>`, `localhost:<port>` and the host of a trusted
  origin are accepted.
- **State-changing endpoints are POST** and need all of: an `Origin` equal to the console origin for that Host, a
  JSON body, and the per-launch random CSRF token in the `X-CSRF-Token` header. The token is only handed out by the
  same-origin `/api/session`.
- **No arbitrary execution.** Actions call fixed in-process functions with validated parameters. No subprocess, shell or
  `eval` anywhere in `console/` or `reviews/` (an AST test enforces it; `ctypes` is allowed only in `console/sysstats.py`, for read-only system information). Files are served by id from allowed directories,
  after resolving the path inside them.
- **Strict CSP:** `default-src 'self'`, no inline script, `style-src 'self'`. Everything rendered uses `textContent`.
- **No outbound traffic** other than what the underlying packages do when you press a button: intel feeds, the emulator,
  Ollama `/api/ps` and `/api/tags`.
- **Demo mode** reads only example and scripted data and never `sandbox/models.yaml`, `intel/stack/stack.yaml`,
  `sandbox-out/` or `soar-out/`.

Local data lives in git-ignored places: `reviews-out/`, `console-out/` (runbook ticks), `console/config.yaml`.

## Using it from a phone (installable app)

The server keeps listening on 127.0.0.1 only. Your phone reaches it through `tailscale serve`, which publishes
HTTPS on **your tailnet only** (never Funnel) and proxies to loopback.

1. On the PC, start the console: `python -m console`.
2. Publish it on your tailnet (pick any free HTTPS port):
   ```bash
   tailscale serve --bg --https=8443 http://127.0.0.1:8790
   tailscale serve status        # shows https://pc-name.your-tailnet.ts.net:8443
   ```
3. Tell the console to trust that origin. Either pass it on the command line or put it in `console/config.yaml`
   (git-ignored; never commit your real tailnet name):
   ```bash
   python -m console --trusted-origin https://pc-name.your-tailnet.ts.net:8443 --require-tailscale-user you@example.com
   ```
   ```yaml
   # console/config.yaml
   trusted_origins: [https://pc-name.your-tailnet.ts.net:8443]
   require_tailscale_user: you@example.com
   emulator_url: http://localhost:8080
   ```
4. On the phone (signed in to the same tailnet), open `https://pc-name.your-tailnet.ts.net:8443`.
   - **iOS Safari:** Share, then Add to Home Screen.
   - **Android Chrome:** menu, then Install app (or Add to Home screen).
5. The app opens full screen as "DAC". Its service worker caches only the static app shell (HTML, CSS, JavaScript, the
   font, icons) so it opens offline and shows "Console unreachable" when the PC is off. It never caches `/api/` or any lab data.

To turn it off: `tailscale serve --https=8443 off` (just this one), or `tailscale serve reset` (everything).

How identity works. `tailscale serve` adds `Tailscale-User-Login` to requests it proxies. With
`--require-tailscale-user`, a request that arrives through a trusted origin must carry exactly that login or gets 403;
requests from 127.0.0.1 with a localhost Host stay allowed. The login is recorded as the author of every note, status
change and retry. **These headers are trustworthy only because the server listens on loopback and `serve` sets them.**
The console ignores them for a localhost Host (a header sent from the PC itself cannot claim an identity) and ignores
them completely on a non-loopback bind.

Do not use `tailscale funnel` and do not forward the port elsewhere.

## Tests

`pytest -q` runs `tests/console/` offline: API shapes over demo data, Host, Origin, CSRF and Tailscale identity checks,
path confinement, demo mode never reading real files, no process or `eval` use, no external URLs in the static files,
manifest and service worker rules, the review package, Models over mocked `/api/tags` and `/api/ps` (only GETs),
the Monitor snapshot (offline, yielding and stale workers, an empty queue, headroom maths, mocked ctypes, NVML and /proc), the sandbox heartbeat and events writers, the retired Arena route, and overnight mode against a fake `nightops.api`.
