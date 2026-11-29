# Stats agent

The console's Monitor page shows RAM, VRAM, disk, CPU and headroom for the machine it runs on. A worker for another
machine (a laptop whose Ollama is reached over a private network, say) runs on the console machine and only talks to
that Ollama's API, so that machine used to show almost nothing. The stats agent is a small read-only program you run on
the other machine. The console asks it for the same numbers it shows for itself.

## What it exposes

One endpoint: `GET /v1/stats`. The reply is the existing host snapshot from `hoststats/`, the one place in the repo that
measures a host:

| Field | Meaning |
| --- | --- |
| `ram` | total, used and free GB, commit charge |
| `gpu` | name, VRAM total, used and free GB, GPU utilisation, temperature, power (NVIDIA through NVML; all null or "unavailable" without an NVIDIA GPU) |
| `cpu` | percent busy |
| `disks` | free space of the Ollama models folder and of the repo drive |
| `history` | the last 30 minutes, thinned, for the sparklines |
| `uptime_s`, `input_idle_s` | seconds since boot, seconds since keyboard or mouse input (Windows only) |
| `label` | the name you configured; the host name is never sent |

Nothing else: no process list, no file names, no paths, no addresses.

## Why it is safe to leave running

- **Read-only, one route.** Any other path is 404, any other method is 405 (`Allow: GET`). The query string and any
  request body are never read, and no request value changes what is measured. It starts no process and evaluates
  nothing. Tests pin this with the same AST guards the rest of the repo uses.
- **A bearer token on every request**, read from a file, compared in constant time. Without it the answer is 401. The
  agent refuses to start with a missing, empty or short (under 16 characters) token. The token file is created readable
  only by you.
- **Bound to one address.** It listens on the address in its config, `127.0.0.1` by default, and the installer picks the
  machine's private-network address (100.64.0.0/10) if it has one. Do not bind it to a public interface.
- **Limits.** 60 requests a minute per client (10 failed tokens a minute), at most 8 connections at once, 5 second socket
  timeouts, one request per connection, replies capped at 64 KB.
- **Standard library only**, Windows and Linux.

The console makes outbound requests only to the stats URLs you put in `workers.yaml`, from the server side, so the page's
content security policy (`connect-src 'self'`) is unchanged.

## Set it up

On the remote Windows machine (needs git and Python 3.11 or newer), one command:

```powershell
powershell -ExecutionPolicy Bypass -Command "iwr -UseBasicParsing https://raw.githubusercontent.com/WoodyCode23/detection-as-code/main/scripts/setup-stats-agent.ps1 -OutFile setup-stats-agent.ps1; .\setup-stats-agent.ps1 -Bind 100.64.0.10 -Label laptop; Remove-Item setup-stats-agent.ps1"
```

It clones the repo to `%USERPROFILE%\detection-as-code` (or updates it), creates the venv, installs the requirements and
runs `scripts\stats-agent-task.ps1`, which registers the scheduled task `dac-stats-agent` (at log-on and at start-up,
restarted if it stops, hidden, using the repo venv's Python). Run it again any time to update. Use an elevated PowerShell
if you want the start-up trigger; without one the task starts at log-on only and says so.

From a clone you can also run the task script alone: `scripts\stats-agent-task.ps1 -Bind 100.64.0.10 -Label laptop`.
Remove it with `scripts\stats-agent-task.ps1 -Remove`. Options: `-Port` (11500), `-ModelsDir` (the Ollama models
folder, default `OLLAMA_MODELS` or `%USERPROFILE%\.ollama\models`).

Windows may ask to allow Python through the firewall: allow it on private networks only.

Check it from the console machine (the token is the content of the file named in the output):

```powershell
curl.exe -H "Authorization: Bearer <token>" http://100.64.0.10:11500/v1/stats
```

### Linux

```ini
# /etc/systemd/system/dac-stats-agent.service   (or ~/.config/systemd/user/ with --user)
[Unit]
Description=dac read-only stats agent
After=network-online.target

[Service]
WorkingDirectory=/opt/detection-as-code
ExecStart=/opt/detection-as-code/.venv/bin/python -m hoststats serve --config /etc/dac-stats-agent/config.json
Restart=on-failure
RestartSec=10
DynamicUser=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

`/etc/dac-stats-agent/config.json`: `{"bind": "100.64.0.10", "port": 11500, "token_file": "/etc/dac-stats-agent/token", "label": "box", "models_dir": "/usr/share/ollama/.ollama/models"}`.
Make the token with `head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > /etc/dac-stats-agent/token` and
`chmod 640` it so the service can read it. With `DynamicUser` give the file to a group the unit has (`SupplementaryGroups=`)
or use a fixed `User=`. Then `systemctl enable --now dac-stats-agent`.

## Add it to workers.yaml

Copy the token file's contents to a file on the console machine (outside the repo), then in `sandbox/workers.yaml`:

```yaml
workers:
  laptop:
    kind: shared_ollama
    hosts: [laptop]
    stats:
      url: http://100.64.0.10:11500           # the agent's address; the route is added for you
      token_file: ~/.dac-stats-agent/laptop-token
      use_for_headroom: false                  # optional, see below
```

The Monitor page then shows a card for that machine like the local one: RAM, VRAM, disk, CPU, GPU use and temperature,
the headroom strip and whether the next model fits. The console reads the agent at most every 10 seconds with a 2 second
timeout, in the background, so a slow or dead agent never slows the page. States, each shown with an icon and a word:

| State | What you see |
| --- | --- |
| live | the full card |
| stale | the last reading for up to 10 minutes, dimmed, with its age |
| unreachable, unauthorized (wrong token), unreadable reply, token file missing | the partial fallback below, and the reason |

### No agent: partial numbers

A remote worker without a `stats:` entry still shows what its Ollama API reveals (`GET /api/ps`): the loaded models and how
much GPU memory they hold, labelled **partial**. Other programs using that GPU are not visible this way.

## Using the numbers for decisions (off by default)

With `use_for_headroom: true` on a worker:

- `python -m sandbox worker --spare` reads that machine's free RAM, commit, free VRAM and GPU use from the agent instead of
  this computer's.
- the polite guard for that worker also yields while a program other than Ollama holds more than `other_vram_gb` (2) of GPU
  memory, or the GPU is more than `other_gpu_util_pct` (60) busy while the worker has no job running (set both under
  `polite:`).

Whenever the agent does not answer within a moment, both fall back to exactly what they did before.

## Rotating the token

Delete `%USERPROFILE%\.dac-stats-agent\token`, run `stats-agent-task.ps1` again (it creates a new one and restarts the
task), and copy the new file to the console machine.
