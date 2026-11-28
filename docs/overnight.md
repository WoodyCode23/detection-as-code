# Overnight mode

One switch turns a PC into a model-testing rig for the night and leaves a review queue for the morning.
The design and its principles are in [overnight-design.md](overnight-design.md); this page is how to use it.

```
console button ----\
Home Assistant ------>  request file / HA helper  -->  nightops serve  -->  sandbox workers
schedule (optional) /                                        |
                                                             +--> keep-awake, power plan, displays
                                                             +--> morning: grade, telemetry, coverage, report, writeup
                                                             +--> nightops-out/status.json, morning-<date>.md
```

Nothing listens on the network. The controller reads a file and (optionally) polls one Home Assistant helper;
everything it reports is an outbound write or a local file.

## Quick start

```bash
cp overnight/config.example.yaml overnight/config.yaml     # optional: the example is used if there is no config.yaml
python -m nightops plan default --dry-run                  # what would tonight's plan run? no processes, no network
python -m nightops serve                                   # the controller, in the foreground
python -m nightops start --plan default                    # from another terminal: ask it to start a night
python -m nightops status                                  # status.json
python -m nightops stop
```

`start` and `stop` only write `nightops-out/request.json`; the running `serve` does the work. The sandbox needs
its normal setup first (`sandbox/models.yaml`, `sandbox/workers.yaml`, models pulled; see
[sandbox-sims.md](sandbox-sims.md)).

## Triggers

If triggers disagree, the most recent change wins and the status says which source acted.

| Trigger | How |
|---|---|
| Console button | The console writes `nightops-out/request.json` (it imports `nightops.api`: `request_start(plan, source, by)`, `request_stop(source, by)`, `read_status()`, `list_plans()`). |
| Wall button through Home Assistant | A helper `input_boolean` is turned on by the button or the night routine. `nightops` polls it every 30 seconds with a long-lived token: on starts the configured plan, off stops. |
| Schedule | `auto_start` in the config (`enabled: false` by default). |

Request file format:

```json
{"action": "start", "plan": "default", "source": "console", "by": "someone", "at": "2026-11-28T23:00:00-05:00"}
```

The controller rejects anything else: files over 4 KB, invalid JSON, an unknown action, source or plan, a plan name
that is not `[a-z0-9_-]`, a timestamp in the future. A start request older than two hours is treated as a leftover
and ignored.

### Home Assistant

1. Copy `overnight/home-assistant.example.yaml` into your HA `packages/` folder and change the placeholders: it
   defines `input_boolean.pc_overnight_models`, `input_text.pc_overnight_status`, an automation for a Z-Wave Central
   Scene button (node id and scene id are placeholders) and a hook for your night routine.
2. Create a long-lived access token in your HA profile. Give it to the PC as the `NIGHTOPS_HA_TOKEN` environment
   variable, or put it alone in a file and point `home_assistant.token_file` at it. The repo never holds a token
   (the config files are gitignored and the examples contain placeholders only).
3. In `overnight/config.yaml` set `home_assistant.enabled: true`, `base_url`, and the entity ids.

With HA on, the controller mirrors a short status into the `input_text` helper ("running 34/120 until 07:00"),
optionally sends a notification (`notify_service`) when the night is done, and turns the helper off again
(`turn_off_when_done`) so the next "on" is a new request. An unreachable HA, a rejected token or an
`unavailable` helper never start or stop anything; a rejected token is retried only every five minutes.

## Plans

`overnight/plans/<name>.yaml` (committed examples) or `overnight/plans/local/<name>.yaml` (gitignored, wins over a
committed plan of the same name). See `overnight/plans/default.yaml`:

- `machines`: keys are sandbox worker names, `models` are registry names in priority order, `capacity_factor` is the
  share of the night that machine can really use (a shared laptop GPU yields often).
- `scenarios` (default all) and `seeds` (default each scenario's own).

Sizing: each machine gets a time budget (now until `end_time`, times `sizing.utilization` and its capacity factor).
Seconds per run come from the median `wall_s` of past results for that model, or, for a model never run, a default
per tier from `sandbox/model-lineup.yaml` (`gpu` 240 s, `mixed` 600 s, `ram` 1500 s, plus 10 s overhead). Runs are
ordered seed by seed (so a night cut short has every model at the same depth), then by model priority, and the
machine takes runs from the front until the budget is spent. Runs that did not fit are listed in the summary; runs
already in the results are skipped. A model that is not in the registry, not served by that worker, or not
downloaded is dropped and listed.

## What a night does

1. **Preflight** (any failure means nothing starts and the status says why): the end time is within `max_hours`;
   Ollama answers for this PC's workers (a guest machine that does not answer is skipped for the night); the model
   folder has `min_free_gb`; the GPU is not mostly used by another process (`gpu.busy_action` is `warn` or `block`);
   there is something left to run; no other night is running.
2. **Prepare the PC** (see the next section), enqueue the sized jobs through the sandbox queue, start one
   `python -m sandbox worker --name <name> --follow --until <end_time>` per machine with work.
3. **Run.** `--until` overrides the worker's own window; polite guest rules on the shared laptop GPU still apply.
4. **Wrap up** at `end_time`, on `stop`, or when every worker has finished: each worker gets a stop file
   (`stop-<worker>.flag` in the sandbox output folder), checks it between jobs, finishes its current job and exits. A worker still busy
   `hard_deadline_minutes` later is killed by its exact process (its job goes back to the queue).
5. **Restore**, then **post-process**: `sandbox grade`, `telemetry`, `coverage` (only if `DAC_KUSTO_URL` is set),
   `report`, and `reviews writeup` if that module exists. A failing step is reported, not fatal.
6. Write the morning summary and status.

## What it changes on the PC, and how it restores it

| Change | Restore |
|---|---|
| Keep-awake: `SetThreadExecutionState(ES_SYSTEM_REQUIRED \| ES_CONTINUOUS)` on a dedicated thread | Released when the night ends; Windows drops it by itself if the controller process dies, because the setting belongs to that thread |
| Optional (`power.switch_plan`): `powercfg /setactive` to `power.plan_guid` (High performance by default) | The plan active at the start is read first and set again at the end |
| Optional (`power.displays_off`): monitors off | They wake on input; the PC is not put to sleep |
| Worker processes | Stopped by stop file, killed only by the exact process object after the hard deadline |

Before anything is changed, the controller records what it is about to do in `nightops-out/state.json`. If it
crashes or the PC reboots, the next `serve` finds the unfinished night, writes stop files, stops orphaned workers
(only if the process id still has the creation time recorded at launch, never by program name), restores the previous
power plan and sets the status to `error` with what it did. A second `serve` refuses to start while the first is alive.

### Processes it can start

Only `nightops/procs.py` starts processes (besides the sandbox `claude -p` backend), and only these argument lists,
always with `shell=False`:

```
<python> -m sandbox worker --name <worker from sandbox/workers.yaml> --follow --until <HH:MM>
<python> -m sandbox grade --judge scripted | telemetry | coverage | report
<python> -m reviews writeup
powercfg /getactivescheme
powercfg /setactive <GUID: the four built-in plans, power.extra_guids, or the plan that was active at the start>
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader,nounits
```

Request files and Home Assistant values never reach an argument list. A test scans the whole repository and fails if
any other file starts a process.

## Run it at log-on (Windows Task Scheduler)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\nightops-task.ps1 install     # for the current user, no admin needed
powershell -ExecutionPolicy Bypass -File scripts\nightops-task.ps1 status
powershell -ExecutionPolicy Bypass -File scripts\nightops-task.ps1 uninstall
```

The task runs `pythonw.exe -m nightops serve` from the repo (the virtual environment's `pythonw.exe` if there is one,
or `-Python <path>`) when you log on, hidden, restarts it every minute if it fails, and has no time limit. Its output
goes to `nightops-out/serve.log`. Start it once without logging off with `Start-ScheduledTask -TaskName nightops-overnight-controller`.
The PC must be logged in (locked is fine) and not asleep when the night starts; keep-awake handles the rest.

## Reading the morning summary

`nightops-out/morning-<date>.md` and `status.json` (`morning_report` holds the path):

- **Header**: plan, who or what started it, start and end.
- **Runs recorded tonight**: planned, failed (gave up after the queue's retries), left unfinished.
- **By model**: per machine and model, runs, failures, median seconds per run (use it to tune the plan) and highest rung.
- **New highest rungs**: models that reached a higher rung tonight than in any earlier result. Read these first.
- **Worth reviewing first**: runs that reached `post.review_min_rung` (default R3) or higher, with job ids.
- **Machines and workers**: how each worker ended (`finished`, `killed` after the hard deadline, `failed (exit N)`).
- **Left out of tonight's plan** and **Did not fit**: models dropped (unknown, not downloaded, host down) and runs trimmed.
- **After the run**: each post-processing step (`ok`, `failed`, `skipped`) and whether the power plan was restored.

Then open `sandbox-out/report.md` for the full analysis.

## status.json

```json
{"state": "idle|preflight|running|wrapping_up|done|error", "since": "...", "until": "...", "plan": "default",
 "source": "home_assistant", "jobs": {"planned": 120, "done": 34, "failed": 1},
 "workers": {"desktop": "running", "laptop": "yielding"}, "power": {"keep_awake": true, "plan_switched": true},
 "reason": "", "morning_report": ""}
```

`reason` explains `error` (the preflight failure, a recovered crash) and, for `wrapping_up` and `done`, why the night
ended. Worker values: `running`, `yielding` (a polite guest waiting for the shared GPU), `finished`, `killed`,
`failed (exit N)`.

## Notes

- Jobs left in the queue from an earlier night (a trimmed plan, a stopped night) are claimed first by the workers, in
  queue order, since the queue is shared; enqueueing is idempotent, so a repeated plan adds nothing twice.
- The worker stop file is `<sandbox output folder>/stop-<worker>.flag`; `python -m sandbox worker` honours it at any
  time, so a manual worker can be stopped the same way. Remove a stale flag before starting a worker by hand.
- `python -m sandbox worker --until HH:MM` works without nightops: it ignores the worker's window, claims jobs until
  that local time, finishes the current job and exits.
