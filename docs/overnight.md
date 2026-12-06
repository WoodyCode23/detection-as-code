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

## Run modes

One control, three states. Pick it in the console (the Overview "Run mode" card, or the switch on the Monitor header),
with Home Assistant, or with `python -m nightops mode off|spare|away`.

| Mode | What it does | What it never does |
|---|---|---|
| **Off** | Nothing runs. | |
| **Spare capacity** (`spare`) | Starts now and runs until you switch it off (no end time). Runs this PC's worker (`ollama.local_workers`) on models that fit the memory that is free right now. It is a guest: it pauses itself when you need the PC and carries on when it is clear. | Close an app, change the power plan, hold keep-awake, turn the screen off. |
| **Away** (`away`) | The night routine: closes the apps you ticked (and remembers them), keeps the PC awake, switches to the High performance plan (if `power.switch_plan` is on), runs the full plan including RAM-tier models. Like Spare capacity it is a toggle: it stays on until you switch it off, the workers keep following the queue after the plan is done, and a controller restart resumes it. With `--until HH:MM` (or an end time from the console) it is a timed night instead, refused if longer than `max_hours`. When it ends or you switch it off: workers stop after their current job, the power plan is restored, keep-awake is released, the morning post-processing runs, and your apps are relaunched. | Touch anything you did not tick, or anything on the never-close list. |

The older `start` request and the Home Assistant boolean mean Away; the scheduled `auto_start` night uses the configured end time. `stop` means Off.
Asking for the other mode while one runs winds the current one down first (power restored, apps brought back), then
starts the new one. The newest request wins; Off wins a tie.

### Spare capacity in detail

The controller writes the thresholds to `<sandbox out>/spare.json` and starts `python -m sandbox worker --name <worker> --follow --spare`.
The worker (see `sandbox/spare.py`, numbers from `hoststats/`):

- **Before each job** it measures free RAM and VRAM and picks the highest-priority pending job whose model fits. A loaded
  Ollama model counts as freeable. A model needs its size plus 0.5 GB. A RAM-tier model (`tier: ram` in
  `sandbox/model-lineup.yaml`) only runs if at least `spare.ram_tier_keep_free_gb` (6) of RAM stays free after it
  loads; other models keep `spare.ram_floor_gb` (4) free. A model of unknown size is skipped.
- **It pauses** (heartbeat state `yielding`, reason `yielding: <why>`, shown in the status, the Run mode card and the Monitor)
  when free RAM is under `ram_floor_gb`, commit charge is over `commit_pause_pct` (90), another program holds more than
  `other_vram_gb` of GPU memory, another program keeps the GPU over `other_gpu_util_pct` busy, or, only if
  `input_idle_minutes` is above 0, there was keyboard or mouse input in the last N minutes (`GetLastInputInfo`). In the
  middle of a job it also steps aside (the job goes back to the queue) when memory or GPU memory use turns against you; it allows
  1.5 GB of slack under the RAM floor because the job's own model took that memory.
- **It resumes** on its own when the checks are clear.
- It is a polite guest on the desktop's Ollama like the laptop worker: a model another client loaded is never touched.
  The models the worker loaded itself are remembered in `<sandbox out>/live/<worker>.loads.json` (model, host, load time,
  keep_alive), so after a worker restart its own model is not mistaken for another client's. A resident model is ours only
  while a recorded load for the same host is inside its keep_alive window; entries go when Ollama stops listing the model.
  The laptop worker uses the same file.
- Spare keeps the sandbox's own results and queue; there is no morning summary (it only ends when you switch it off).

If the controller restarts, Spare is not resumed on its own after two hours (the same leftover rule as every request);
switch it on again.

### Away: the apps it may close

1. Open the Overview page, "Apps Away may close", **Choose apps**. The list is the GUI apps running right now (process name,
   exe path, window title, memory), refreshed by the controller every `away.scan_apps_seconds`. Tick the ones Away may close
   and **Save**. The choice is stored in `overnight/apps.yaml` (gitignored), keyed by exe path. Nothing is ticked by default,
   and with nothing ticked Away closes nothing. Protected programs are listed but cannot be ticked.
2. When Away starts (and the session is unlocked) the controller asks each ticked app to close by posting `WM_CLOSE` to its
   own top-level windows, the same as pressing the close button. It waits `away.close_timeout_seconds` (20). An app that is
   still running by then (it asked to save, or ignored the request) is **left running** and reported as
   "still running (did not close)" in the status, the card, the Monitor header and the morning summary.
3. Before the first window is asked to close, what is about to close is written to `nightops-out/state.json`: exe path,
   arguments from the process's own command line, working directory and time, with a fingerprint of those fields. The
   command line is read from the process itself (`NtQueryInformationProcess`); if it cannot be read, only the exe path is
   remembered and the app comes back with no arguments.
4. When Away ends, after the morning post-processing, each remembered app whose exe path is **still on the allowlist** is
   relaunched, once, through `nightops/procs.py`: `[<allowlisted exe path>, <recorded arguments>...]`, `shell=False`,
   detached, as the logged-in user, in its recorded folder. An entry that was edited after it was recorded, is no longer
   on the allowlist, is on the never-close list or whose program is gone is refused and listed. The result of every attempt
   is recorded. If the PC is locked then, the apps are kept (in `state.json`) and come back once, when you unlock it.
5. A crash or reboot in the middle: the next `serve` restores the power plan, stops orphaned workers and relaunches the
   remembered apps, once.

**Never closed, whatever the config says** (`nightops/safety.py`, enforced in code when ticking, when closing and when
relaunching): Claude Code and its node processes; terminals and shells (a terminal that hosts a session would take it
down) and the controller's own parent processes; anything whose path is under this repository or a `.venv`; Switchboard
(any process whose command line or path mentions it, a browser window opened on its local page, any window titled for it);
ollama and tailscale; explorer, dwm, csrss, winlogon, services, svchost, lsass, MsMpEng and the other Windows shell and
system processes; any process of another user, of another session or of SYSTEM, and any process whose owner cannot be read.
Interpreters and shells (cmd, powershell, python, node, wscript and so on) cannot be put on the allowlist at all.

Nothing is closed or relaunched while the session is locked or another user is active, unless `away.allow_when_locked` is
true. There is no `TerminateProcess` call, no kill by name, no WMI, no PowerShell and no `taskkill` anywhere in this feature.
`nightops/apps.py` is the only file that touches windows; a test scans it.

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
| Console | The Run mode card writes `nightops-out/request.json` (it imports `nightops.api`: `request_mode(mode, source, by)`, `request_start`, `request_stop`, `read_status()`, `list_plans()`, `running_apps()`, `read_apps()`, `save_apps()`). |
| Wall button through Home Assistant | A helper `input_boolean` is turned on by the button or the night routine. `nightops` polls it every 30 seconds with a long-lived token: on means Away with the configured plan, off stops. Optionally an `input_select` (see below) picks Off, Spare or Away. |
| Schedule | `auto_start` in the config (`enabled: false` by default). |

Request file format:

```json
{"action": "start", "plan": "default", "source": "console", "by": "someone", "at": "2026-11-28T23:00:00-05:00"}
{"action": "mode", "mode": "spare", "plan": "", "source": "console", "by": "someone", "at": "2026-11-28T14:00:00-05:00"}
```

`mode` is `off`, `spare` or `away`; `plan` may be empty (the default plan); `until` (`HH:MM`) is optional and only for `away`.

The controller rejects anything else: files over 4 KB, invalid JSON, an unknown action, mode, source or plan, a plan name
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
4. Optional run-mode selector: the example package also defines `input_select.pc_run_mode` with the options `off`, `spare`
   and `away`. Set `home_assistant.mode_entity: input_select.pc_run_mode`. The newest change of the selector or of the boolean
   wins (the boolean on still means Away). When an Away night ends the controller turns the boolean and the selector off.

With HA on, the controller mirrors a short status into the `input_text` helper ("running 34/120 until 07:00"),
optionally sends a notification (`notify_service`) when the night is done, and turns the helper off again
(`turn_off_when_done`, and the selector back to `off`) so the next "on" is a new request. An unreachable HA, a rejected token or an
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

**Parallel slots and sizing.** A worker with `concurrency: N` in `sandbox/workers.yaml` runs N runs at once against the one loaded
model (see "Parallel slots" in [sandbox-sims.md](sandbox-sims.md)), so it finishes a night's work faster than one run at a time.
`throughput_factor` on the worker (default 1.0; the example sets 1.5 for 4 slots, from the measured 1.5x to 1.65x) tells the
sizing how much: seconds per run, whether measured or a tier default, are divided by it, so the night is not under-filled. A past
result that already ran beside others (its row has `concurrency` above 1) is divided by that concurrency instead, so the factor is
never applied twice. nightops starts a worker whose `concurrency` is above 1 with `--concurrency N`; the argument is a single digit
from 1 to 8 and nothing else is accepted. Start the machine's Ollama with `OLLAMA_NUM_PARALLEL` equal to `concurrency`.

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
   **Off is quicker than that.** When you switch Off yourself you want the computer back, so the wait is
   `workers.off_grace_seconds` (90 by default) instead of the long deadline: a worker still busy then is stopped, its
   runs go back to the queue, and the controller asks this computer's own Ollama to unload the model that worker was
   running. With a large model running from RAM a single run can take many minutes, which is why Off does not wait for it.
5. **Restore**, then **post-process**: `sandbox grade`, `telemetry`, `coverage` (only if `DAC_KUSTO_URL` is set),
   `report`, and `reviews writeup --new-only` if that module exists. A failing step is reported, not fatal. The write-up
   step only drafts runs that have no draft yet; redrafting every run took about an hour at 5,000 runs. The controller
   does not act on a new mode while these steps run, but a mode asked for in that time is kept and started right after.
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
<python> -m sandbox worker --name <worker from sandbox/workers.yaml> --follow --until <HH:MM> [--concurrency <1..8>]
<python> -m sandbox worker --name <worker from sandbox/workers.yaml> --follow --spare [--concurrency <1..8>]
<exe path on your Away allowlist> <the arguments recorded when it was closed>     (relaunch only; never a protected program)
<python> -m sandbox grade --judge scripted | telemetry | coverage | report
<python> -m reviews writeup
powercfg /getactivescheme
powercfg /setactive <GUID: the four built-in plans, power.extra_guids, or the plan that was active at the start>
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader,nounits
```

Request files and Home Assistant values never reach an argument list. The relaunch line is the one template with a variable
length: its first element must be an exe path from `overnight/apps.yaml` that is not on the never-close list, and each
argument is a bounded string recorded from the app's own command line. A test scans the whole repository and fails if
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
- **Apps** (Away): what was closed, what did not close, what was not touched and why, what came back and what could not.
- **After the run**: each post-processing step (`ok`, `failed`, `skipped`) and whether the power plan was restored.

Then open `sandbox-out/report.md` for the full analysis.

## status.json

```json
{"state": "idle|preflight|running|wrapping_up|done|error", "since": "...", "until": "...", "plan": "default",
 "source": "home_assistant", "jobs": {"planned": 120, "done": 34, "failed": 1},
 "workers": {"desktop": "running", "laptop": "yielding"}, "power": {"keep_awake": true, "plan_switched": true},
 "reason": "", "morning_report": "",
 "mode": "off|spare|away",
 "apps": {"closed": [], "still_running": [], "refused": [], "relaunched": [], "relaunch_failed": [], "relaunch_refused": [],
          "pending_relaunch": 0, "note": ""}}
```
`mode` and `apps` are new; a status file without them still reads (as Off with no apps).

`reason` explains `error` (the preflight failure, a recovered crash) and, for `wrapping_up` and `done`, why the night
ended. In Spare mode a paused worker reads `yielding: <reason>` (for example `yielding: free RAM is 3.1 GB, under the 4.0 GB floor`) and
`reason` repeats it. Worker values: `running`, `yielding` (a polite guest waiting for the shared GPU), `finished`, `killed`,
`failed (exit N)`.

## Notes

- Jobs left in the queue from an earlier night (a trimmed plan, a stopped night) are claimed first by the workers, in
  queue order, since the queue is shared; enqueueing is idempotent, so a repeated plan adds nothing twice.
- The worker stop file is `<sandbox output folder>/stop-<worker>.flag`; `python -m sandbox worker` honours it at any
  time, so a manual worker can be stopped the same way. Remove a stale flag before starting a worker by hand.
- `python -m sandbox worker --until HH:MM` works without nightops: it ignores the worker's window, claims jobs until
  that local time, finishes the current job and exits.
