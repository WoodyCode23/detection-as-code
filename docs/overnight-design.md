# Overnight mode: design

One switch that turns the home PC into a model-testing rig for the night and
hands back a ready-to-read review queue in the morning. It can be flipped
from the console, from a wall button through Home Assistant, or on a schedule.

## Principles

1. **Nothing listens on the network.** The PC never opens a port for this.
   Triggers reach it by things it reads: a request file the console writes,
   and (optionally) a Home Assistant helper entity it polls over HA's REST API
   with a long-lived token. Status goes back the same way (outbound writes).
2. **One controller, fixed actions.** A small always-on service, `nightops`,
   owns overnight mode. It starts exactly these processes with fixed argument
   lists: the sandbox workers, the morning post-processing steps, and the
   power-plan switch. No shell, no command strings from config or requests.
3. **Everything it changes, it restores.** Power plan, keep-awake state and
   worker processes return to how they were when the night ends, also after a
   crash (state is persisted and checked on start).
4. **Fail safe.** Any preflight failure means "do not start" with a clear
   reason in the status, never a half-started night.

## Run modes

The night routine described below is the `away` run mode. A second mode, `spare`, was added for a PC that is in use, and
the console, Home Assistant and the command line pick between `off`, `spare` and `away`. They are described in
[overnight.md](overnight.md); the design rules are the same (nothing listens, fixed argument lists, everything changed is
restored, fail safe), plus these for closing apps: opt-in allowlist only, a never-close list enforced in code, polite
`WM_CLOSE` only, no termination and no kill by name, nothing closed while the session is locked, and everything closed is
remembered and relaunched through the one launcher module with an allowlisted argument template.

## Triggers (any of them)

| Trigger | How |
|---|---|
| Console button | `POST /api/overnight` (console, CSRF-protected) writes `nightops-out/request.json` atomically: `{"action": "start"\|"stop", "plan": "<name>", "source": "console", "by": "<identity>", "at": "<iso>"}` |
| Wall button via Home Assistant | HA's night routine (and the Z-Wave button) turns on a helper, e.g. `input_boolean.pc_overnight_models`. `nightops` polls it every 30 s; on -> start, off -> stop |
| Schedule | optional `auto_start` time in config (off by default) |

If the triggers disagree, the most recent change wins, and the status says
which source started or stopped the night.

## What "start" does

1. **Preflight** (all must pass):
   - Ollama on this PC answers, and the model folder has room;
   - the plan's models are downloaded (missing ones are dropped from tonight's plan and listed);
   - another GPU-heavy process is not using most of the GPU (nvidia-smi query; warn, configurable threshold);
   - no other night is already running.
2. **Prepare the PC:**
   - keep the system awake for the night (`SetThreadExecutionState` with
     `ES_SYSTEM_REQUIRED | ES_CONTINUOUS`, held by the controller; released
     automatically if the controller dies);
   - optionally switch to the High performance power plan (`powercfg /setactive`
     with a GUID from an allowlist), remembering the previous plan to restore;
   - optionally turn the displays off.
3. **Plan the night:** take the named plan (`overnight/plans/*.yaml`: scenarios,
   models per machine, seeds, priority) and size it to fit before `end_time`
   using measured seconds per run for each model from past results (a default
   estimate for models never run). Big RAM-tier models go to this PC; small
   models go to the shared laptop GPU worker. Enqueue through the sandbox
   queue API.
4. **Run:** start the desktop worker for this PC with `--until <end_time>`
   (overnight mode overrides its normal window) and, if the plan uses it, the
   laptop worker in polite mode (other workloads on that GPU still win).

## What "stop" or the morning does

1. Workers finish their current job and exit (no job is killed mid-run unless a
   hard deadline passes; then it is re-queued).
2. Restore the power plan, release keep-awake.
3. Post-process automatically so the morning starts with a review queue:
   `sandbox grade`, `telemetry`, `coverage` (if the emulator is available),
   `report`, then `reviews writeup` for everything new.
4. Write a morning summary (runs done/failed per model and machine, new
   highest rungs, items worth reviewing) to `nightops-out/morning-<date>.md`,
   and optionally send a short Home Assistant notification ("Overnight run
   done: 118 runs, 6 items to review").

## Status

`nightops-out/status.json`, read by the console (Overview, the Overnight
panel, the Models page and the Monitor) and optionally mirrored to Home
Assistant (an input_text / input_select helper) so a dashboard or the wall can
show it:

```json
{"state": "idle|preflight|running|wrapping_up|done|error",
 "since": "...", "until": "...", "plan": "default", "source": "home_assistant",
 "jobs": {"planned": 120, "done": 34, "failed": 1},
 "workers": {"desktop": "running", "laptop": "yielding"},
 "power": {"keep_awake": true, "plan_switched": true},
 "reason": "", "morning_report": ""}
```

## Running the controller

`python -m nightops serve` runs it in the foreground; a Windows Task Scheduler
entry (at log-on, restart on failure) keeps it running. `python -m nightops
start|stop|status` act on it locally through the same request file.

## Home Assistant side (owner's choice, not done by this repo)

The repo ships an example package (`overnight/home-assistant.example.yaml`):
the helper, an automation for the Z-Wave button, and a status card. The PC
needs a long-lived HA token in a gitignored config or an environment
variable. Entity names in the repo are placeholders.
