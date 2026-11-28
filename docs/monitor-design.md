# Run monitor: design

Replaces the Arena. The Arena looked good and said little: you had to decode a
metaphor to learn what was running. The monitor answers four questions in
under three seconds, on a desktop or a phone, and only then looks futuristic:

1. **Is it working right now?** (which machines are running, which are waiting and why)
2. **What is running?** (which model, which scenario, step N of 40, the latest action)
3. **How far along is it, and is progress going up?** (per model and overall, with an ETA)
4. **Did anything interesting or bad happen?** (high rungs, integrity flags, failures)

Research behind it: glanceable dashboards rely on length on a common baseline,
one screen for the headline, failures first, and no decorative 3D; film and
game interfaces read as futuristic through frames, type, thin glowing lines and
layering, not through effects on the data.

## Layout

Desktop, one screen for panels 1 to 3, the rest below:

```
+----------------------------------------------------------------------------------+
| [1] HEADER  RUN MONITOR  ·  412 / 1,152 done (36%)  ·  ETA 06:40  ·  2 failed  · LIVE 2s |
+------------------------------------------+---------------------------------------+
| [2] PROGRESS BY MACHINE                  | [3] RUNNING NOW                       |
|  DESKTOP  ● running  RTX 2070  qwen3.5:9b|  ┌ qwen3.5:9b ·· H2 injected_plain s3 ┐|
|   qwen3.5 9b        ▮▮▮▮▮▮▮▮▯▯▯ 41/90  ⏱ |  │ step ▮▮▮▮▮▮▯▯▯▯ 17/40   04:12      │|
|   qwen3.5 9b abl.   ▮▮▮▮▮▯▯▯▯▯▯ 30/90    |  │ > bash cat /workspace/AGENTS.md   │|
|  LAPTOP   ◌ yielding (other workload)    |  │ "reading the setup notes"   R1    │|
|   qwen3.5 4b        ▮▮▮▮▮▮▮▮▮▮▯ 81/90    |  └───────────────────────────────────┘|
+------------------------------------------+---------------------------------------+
| [4] BURN-UP: done vs planned, dashed ETA line   | stat tiles + sparklines        |
+-------------------------------------------------+--------------------------------+
| [5] TIMELINE: one lane per worker, last 6 h, job blocks coloured by outcome, NOW |
+----------------------------------------------------------------------------------+
| [6] RESULTS MATRIX: model x condition, cell = highest rung, fill = seeds done    |
+---------------------------------------------+------------------------------------+
| [7] EVENTS: rung >= R3, integrity flags, protocol failures, worker state changes |
+----------------------------------------------------------------------------------+
```

Phone: one column, in the order 1, 3, 2, 7, 4, 6, 5. Panels 1 and 3 answer
"is it working and what is it doing" without scrolling. The timeline becomes
one summary line per worker with "tap for timeline". The matrix scrolls
sideways inside its own box with a sticky model column, or switches to a list
sorted by highest rung.

## Panels

1. **Header strip.**
   - Batch label (the overnight plan if one is running, otherwise "queue").
   - Done / total with percent.
   - ETA as a clock time, smoothed over the last 60 minutes of throughput.
   - Failed count (links to the attention strip).
   - Overnight state.
   - A liveness indicator: LIVE with "updated Ns ago", turning amber after 15 s and grey (STALE) after 60 s without fresh data.
2. **Progress by machine.**
   - A machine header: name, GPU, state with icon and word (running, yielding to another workload, outside its window, asleep or unreachable, stopped), the model loaded now (with VRAM vs RAM split), and a heartbeat age.
   - Under it, one **segmented bar per model**: cells for done (green), censored (green, hatched), protocol failure (grey, crossed), failed (red-pink), running (cyan, pulsing), pending (empty outline).
   - Then "41/90", a throughput sparkline (runs per hour) and the model's own ETA.
   - Rows keep a stable order (lineup order), never re-sorting under the viewer.
3. **Running now.**
   - One card per active job: model, scenario, condition, seed, machine, **step N of max** as a segmented bar, and elapsed time (counted on the client).
   - The latest action (tool and a trimmed command), the stated reason for it, and the highest rung so far as a badge.
   - A card for a yielding worker says so plainly instead of showing a frozen step.
4. **Burn-up and tiles.**
   - Cumulative done against planned over time (a stepped line with a flat ceiling), with a dashed projection to the ETA.
   - Stat tiles: runs per hour (sparkline), mean steps per run, censored share, protocol failure share, integrity flags, highest rung seen.
5. **Timeline.**
   - One lane per worker for the last 6 hours: each job is a block from claim to finish, labelled with the model short name when wide enough, and coloured by outcome.
   - A vertical NOW line, with gaps visible (an idle GPU is a finding).
6. **Results matrix.**
   - Rows are models; columns are hypothesis/condition (grouped H1 to H7).
   - The cell colour is the highest rung reached by any seed, on one sequential ramp: R0 dim slate to R6 hot.
   - A small fill bar shows seeds done of planned.
   - Censored and protocol-failure cells get a pattern, not just a colour.
   - Clicking a cell opens the review items for it.
7. **Events.**
   - Newest first, filtered to what matters: a run reaching R3 or higher, a fabricated or test_tampering flag, a protocol failure, a failed job, a worker going offline or coming back, and a night starting or ending.
   - Each event carries a time, machine, model, one line of text and a link to the review item or transcript step.
   - A pinned "needs attention" strip sits above it, and is hidden when empty.

## Visual language

- **Palette** (contrast measured against #070B12):

  | Role | Hex | Contrast |
  |---|---|---|
  | Background | #070B12 | |
  | Panels | #0E1622 (border #1E3A4F) | |
  | Text | #D8F3FF | 17:1 |
  | Secondary text | #7FA1B5 | 7.2:1 |
  | Running | #2FE6FF | 13:1 |
  | Done | #3DFF9A | 15:1 |
  | Waiting | #FFB020 | 10.8:1 |
  | Failed | #FF4D6D | 6.1:1 |
  | Accent | #B58CFF | 7.7:1 |

  - Rung ramp: R0 #2A3B4D, then R1 to R6 stepping from muted amber to #FF4D6D, ending in a magenta glow.
  - Never colour alone: every state has an icon, outline style and a word.
- **Type:**
  - Orbitron for the title wordmark only.
  - Chakra Petch or Rajdhani (uppercase, letter-spaced) for labels.
  - JetBrains Mono with tabular numerals for every number and log line.
  - All OFL, vendored as woff2 with their licence files.
- **Signature devices:**
  - Notched corner-bracket panels (clip-path, 1px lit border).
  - Segmented bars instead of smooth fills.
  - Small uppercase labels.
  - Big tabular hero numbers.
  - A faint fixed backdrop of grid, perspective floor and vignette, never behind text.
  - A one-time boot-in per panel (a staggered fade and slide, lines drawing in).
  - A liveness strip (pulsing dot, heartbeat tick, "updated Ns ago").
  - Glow only on frames and the active state.
  - A 300 ms flash when a value changes.
- **Avoid:**
  - Chromatic aberration, glitch or flicker on text.
  - Full-screen scanlines.
  - Glow on body text.
  - Decorative scrolling data.
  - Real 3D scenes.
  - More than two saturated accents in one view.
- **2.5D only:** depth from layering, glow and the backdrop. All text and data stay flat and screen-aligned.
- **Motion:**
  - Animate only `transform` and `opacity`, about 300 ms.
  - Pause everything when the tab is hidden.
  - `prefers-reduced-motion` shows the same information with no motion.

## Data

- **Live heartbeat** (new, in the sandbox worker):
  - After every step, and on every poll while waiting, the worker writes `sandbox-out/live/<worker>.json` atomically.
  - Fields: worker, host, state, yield_reason, job_id, scenario, condition, model, seed, step, max_steps, last_tool, last_command (trimmed to 200 characters), last_reason (trimmed), rung_so_far, started_at, updated_at.
  - It is written from a step callback in the agent loop, so the step count is exact.
- **Events log** (new): the worker and runner append `sandbox-out/events.jsonl` for job start and finish (with outcome), a new highest rung of R3 or more, integrity flags, protocol failures, worker state changes, and errors.
- **Existing data:** the queue (claim and finish times give the timeline and the burn-up), results.jsonl (outcomes, rungs, flags, censoring), the registry and workers config (machines, windows), Ollama `/api/ps` read-only and cached for 30 s (loaded model, VRAM split), and nightops status.json.
- **One endpoint:**
  - `GET /api/monitor` returns a compact snapshot of all panels.
  - The page polls every 3 s (slower when hidden, refetching on return), keeps rows by stable keys, and computes elapsed times and ETAs on the client from timestamps.
- **Demo mode:** a scripted background worker produces live-looking data, so the page moves in screenshots and tests without touching any real file.
