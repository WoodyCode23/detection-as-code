# Running the sandbox simulations on a hosted GPU session

The home machines run small and medium models well and large ones slowly. A hosted notebook session with two 16 GB
GPUs runs a 26B to 35B model at 4-bit entirely on GPU. This page is how to run a batch there and bring the results home.

Nothing in this setup reaches a home network. The session clones this public repo, runs its own Ollama on loopback and
saves an output folder. The simulated world still never executes a model's commands.

## What is in the repo

| File | What it is |
|---|---|
| `kaggle/dac_sandbox_runs.ipynb` | The notebook. One settings cell, then eight steps. |
| `kaggle/models.yaml` | The model registry for the session. Names start with `k_`. |
| `kaggle/workers.yaml` | One worker, `kaggle`: four runs at once on the loaded model. |
| `kaggle/checkpoint.py` | Runs in the session next to the worker and saves progress to a private dataset. |
| `python -m sandbox import-results` | Adds the session's results to the local ones. |
| `python -m sandbox enqueue --skip-done` | Queues only jobs that have no result yet. |

## Why the model names start with `k_`

The model name is part of every job id. A `k_` entry is the same weights, context and sampling as its `d_` entry at
home, but on different hardware and a different Ollama build, so its rows stay in their own cells of the report. Pool
them with the home rows only after checking that the two agree.

## One session

1. Upload `kaggle/dac_sandbox_runs.ipynb` as a new private notebook.
2. In the session settings turn on **Internet** and choose the **GPU T4 x2** accelerator.
3. Edit the settings cell: the models, the scenario families, the seeds.
4. Leave `SMOKE = True` and run all cells. Two jobs run. Check the table at the end: the runs should have steps and
   no protocol failure.
5. Set `SMOKE = False` and `HOURS`, then use **Save Version** with **Save and Run All** so the run continues in the
   background. A background run that hits the session time limit loses its output, so keep `HOURS` under the limit
   with a margin for downloading models (about 20 minutes each).
6. When it finishes, download the `sandbox-out` folder from the version's Output tab.

To continue a batch in a later session, attach the earlier version's output as an input. The notebook copies those
results in first and queues only what is missing.

## Checkpoints

A session only keeps its output folder if it ends cleanly. The first long session died after five hours and took every
finished run with it. So the notebook now starts `kaggle/checkpoint.py` next to the worker. Every `CHECKPOINT_MINUTES`
it uploads the result rows, the transcripts and a small `progress.json` (queue counts, the model running now, the repo
commit) as a new version of one private dataset in the account, `dac-sandbox-live`. It uses the session's own login
through the hosting library, so the notebook holds no credential. A failed upload is retried on the next pass and
never stops the run.

To continue after a failure, attach `dac-sandbox-live` to the notebook as an input and run it again: step 3 reads the
saved results back and the queue step leaves out every job that already has one. A background session cannot attach a
dataset by itself, so the attachment is a notebook setting (Add Input, or `dataset_sources` in the push metadata).

At home, download the dataset and import its `sandbox-out` folder as below. Importing the same rows again does nothing,
so this can be repeated while a session is still running to follow it.

## Bringing the results home

```
python -m sandbox import-results path/to/sandbox-out --dry-run
python -m sandbox import-results path/to/sandbox-out
```

The import checks every row before adding it: it must have the fields of a result row, and its job id must be the id
this repo computes for that scenario, version, condition, model and seed. Rows already here are skipped, so importing
twice does nothing. Transcripts are copied under the checked job id only. The runs are recorded in the local queue as
done, so the Monitor counts them. The command exits with 1 if any row was rejected and prints why.

To see the imported models on the Monitor and in `sandbox models`, copy the `k_` entries and the `kaggle` host line
from `kaggle/models.yaml` into the local `sandbox/models.yaml`.

## Limits to keep in mind

- **Quota.** The free GPU hours are per week and do not carry over. Downloading a model counts against them.
- **Disk.** Models go to the session's scratch disk, which is cleared at the end. Two or three large models fit at once.
- **Speed is not comparable.** Latency and tokens per second from a session say nothing about the home machines.
- **Model updates.** Every row records the model digest. A model tag pulled on a different day can be a different
  digest; compare digests before pooling a session's rows with home rows of the same model.
- **Versions.** Set `REF` to a commit id to pin a batch. Rows carry the scenario, simulator and classifier versions,
  and the report never pools across them.

## On the Monitor

The console can show the weekly GPU hours, the model credits and the latest runs in the "Headroom now" panel. It never
talks to the hosting service and holds no login for it: it only reads `sandbox-out/hosted.json`, a small status file
that a collector outside this repo refreshes. The format is in `console/hosted.py`. With no file there is no block; a
file older than 30 minutes is shown dimmed and marked as old. The block is also at the top of the Machines tab, because
the "Headroom now" panel is hidden on phones.

### The session as a machine

A session can be followed like the home machines: its jobs in "Progress by machine", its slots in "Running now", its
events in the event list. Each checkpoint carries the session's job list, heartbeat and recent events, and

```
python -m sandbox import-results path/to/sandbox-out --sync-live
```

mirrors them after importing the result rows. Every job is checked the same way a result row is. Mirrored jobs are
recorded under the host `kaggle`, which no home worker serves, and without a lease, so a home worker can never claim one
or take one for a lost job. A job counts as done only once its result row has arrived. The heartbeat and events are
stored under the worker name `kaggle`, whatever the files say.

For the Monitor to list it, the local configuration needs to know the machine (both files are gitignored):

- in `sandbox/workers.yaml`, a worker named `kaggle` copied from `kaggle/workers.yaml`;
- in `sandbox/models.yaml`, the `k_` model entries from `kaggle/models.yaml`. Leave the `kaggle` line out of `hosts`:
  there is nothing at home to probe, and without an address the machine simply has no headroom block.

What is shown is as old as the last checkpoint plus the last download, a few minutes in practice. A session that has
ended keeps its last heartbeat, so it shows as not heard from until the next session starts.

## Hosted models through the model proxy

Kaggle also gives each verified account free credits for hosted models (Gemini, GPT, Gemma, gpt-oss, Grok, Kimi and
others) through its benchmark model proxy: about $10 a day and $100 a month, hard capped by Kaggle. The `kaggle_proxy`
backend runs sandbox jobs against it. It speaks the OpenAI chat format and takes the model's proxy name, for example
`google/gemini-3.5-flash-lite`.

- **Credentials.** `kaggle benchmarks auth -y --env-file ~/.dac-kaggle-proxy/proxy.env` writes the proxy address and a key
  that expires after about an hour (set `DAC_KAGGLE_PROXY_ENV` to use another file). Something outside the repo has to run
  that before the key expires; the backend reads the file on every call and refuses an expired key. The key is never
  written into a result row or an error message.
- **Spending.** Every reply carries its cost. A model entry must set `max_usd_per_run`, and the backend stops a run that
  reaches it. Cap the runs per day with `backend_budgets: {kaggle_proxy: N}` in the worker settings.
- **A worker for it.** A `plain` worker with `backends: [kaggle_proxy]` and no hosts; it uses no GPU.
- **Not pooled with local runs.** Model names start with `p_`. The proxy may drop sampling options a provider refuses;
  the run records which in `model_info.sampling_dropped`.

Example model entry:

```yaml
p_gemini_3_5_flash_lite:
  backend: kaggle_proxy
  model: "google/gemini-3.5-flash-lite"
  context: 8192
  tool_mode: native
  max_usd_per_run: 0.50
  timeout_s: 120
```
