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
step, no framework and **no network request of its own**: the Orbitron font (SIL Open Font License, see
`console/static/fonts/OFL.txt`) is vendored, and there are no CDNs. It works offline.

![Overview in demo mode](img/console-overview.png)

## Pages

| Page | What it does |
|---|---|
| Overview | Overnight mode card, items waiting for review, rule and lint health, intel P1 to P4, response runs by state, sandbox queue and the latest experiment headline |
| Reviews | The landing page for work: queue of review items, writeup next to the evidence, status and notes |
| Sandbox | Queue by model and worker, enqueue a grid, requeue failed jobs, worker commands, live Ollama view, charts with Wilson intervals, per-run transcripts |
| Rules | Catalog with filters, rule detail (KQL highlighting, ATT&CK links, tests, samples), run lint, run tests on the emulator, export to ARM |
| Intel | Findings P1 to P4 with reasons, by asset, vendor lifecycle board, disclosures, a Run intel button |
| Response | Runs and per-incident audit timeline, audit chain verification, playbooks, dry-run simulations |
| Models | Every model on every machine, read-only |
| Arena | A playful 3D light-cycle view of the same live data |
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

## Models and Arena

**Models** lists each host in the sandbox registry: what is downloaded (`/api/tags`: size, family, parameters,
quantisation, short digest), what is loaded now (`/api/ps`: GPU versus RAM split, when it unloads), whether it is in
`sandbox/model-lineup.yaml` (tier, tools, why), which registry entries use it, jobs per model, last run, and the
machine's worker window and quiet hours. Lineup models not yet downloaded are listed. Only `GET` requests with short
timeouts are sent; nothing is loaded, unloaded, pulled or deleted, and a host that does not answer is shown as
unreachable. Model host addresses are never shown on the page.

**Arena** draws one light-cycle per queued model, one lane group per machine. Lane length is the model's job grid and the
rider's position is done out of total; a pulsing rider is running a job, a dim rider is waiting (outside its window or
yielding to other workloads), sparks mean a failed job. Speech bubbles pop up for new highest rungs, stated-reason
mismatches, detections firing, refused or looping runs, and items you marked `finding`; tap one to open it. It is canvas
2D with no library, caps the pixel ratio and particle count on phones, pauses when the tab is hidden, shows a static
frame under reduced motion, and lists the same facts as text underneath. It is a stylistic homage only.

## Overnight mode

The Overview card starts and stops overnight runs through the separate `nightops` controller. The console **never
starts a process**: it calls `nightops.api.request_start(plan, "console", by)` or `request_stop` (which write a
request file), and reads `read_status()` and `list_plans()`. If the package is not installed the card says "Overnight
controller not installed." Starting asks for confirmation (plan, estimated runs, end time). The card shows the state,
who started it (this console, an external automation or the schedule), progress, each worker's state, power changes, preflight
failure reasons and a link to the morning summary. Arena and Models show a banner while a run is under way.

## Security model

The console is a local admin tool for sensitive lab data.

- **Loopback only.** It binds 127.0.0.1. Another interface is refused unless `--allow-remote` is given, with a warning.
- **Host header check** (DNS rebinding defence): only `127.0.0.1:<port>`, `localhost:<port>` and the host of a trusted
  origin are accepted.
- **State-changing endpoints are POST** and need all of: an `Origin` equal to the console origin for that Host, a
  JSON body, and the per-launch random CSRF token in the `X-CSRF-Token` header. The token is only handed out by the
  same-origin `/api/session`.
- **No arbitrary execution.** Actions call fixed in-process functions with validated parameters. No subprocess, shell or
  `eval` anywhere in `console/` or `reviews/` (an AST test enforces it). Files are served by id from allowed directories,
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
Arena data, and overnight mode against a fake `nightops.api`.
