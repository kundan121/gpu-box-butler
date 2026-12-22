# GPU box butler

![The butler pauses its own job to free GPU 1, then resumes it from the checkpoint](docs/demo.gif)

*Holding a GPU and giving it back (1.5x speed). [Watch the full demo video](docs/demo.mp4), about 2 minutes.*

An [OpenClaw](https://github.com/openclaw/openclaw) agent that looks after long
GPU jobs on a home machine with one or more NVIDIA GPUs. You talk to it in the
local OpenClaw chat (the terminal UI or the web Control UI):

- **"Queue toy-train with 150 steps"**: the butler starts the job on the GPU
  with the most free memory, or queues it until one frees up.
- **"How's j5 doing?"**: status, percent done and the latest loss line.
- **A job fails**: a three-line report appears in the reporter's session with what failed, the
  likely cause and one next step, written by the agent from the job's log.
- **"I need GPU 1 for ComfyUI"**: the butler pauses *its own*
  jobs on that GPU (they save a checkpoint and free their memory) and keeps it
  free. **"done, you can have it back"** resumes them from the checkpoint.
- **The butler restarts in the middle of a job**: the job is re-queued and
  resumes from its last checkpoint.

The model runs locally in Ollama (qwen3:8b by default, about 6 GB of VRAM), so
no API key or paid service is needed.

## How it works

```
 you (local OpenClaw chat: TUI / web)
        |
        v
 +-------------------- openclaw container --------------------+
 |  OpenClaw gateway                                          |
 |   agent "main"      <- you talk to this one; may act       |
 |   agent "reporter"  <- gets butler events; read-only tools |
 |   plugin gpu-butler: 7 typed tools + a skill               |
 +-------------|----------------------------^-----------------+
               | HTTP (tools)               | POST /hooks/agent
               v                            | (job finished / failed)
 +-------------------- butler container (GPU) ----------------+
 |  butlerd.py: queue, GPU picker, watcher, pause/resume      |
 |  state.json (survives restarts)   nvidia-smi (read-only)   |
 |  runs ONLY jobs from recipes.json, each under own runner   |
 +------------------------------------------------------------+
 +-------------------- ollama container (GPU) ----------------+
 |  qwen3:8b, native Ollama API (tool calling)                |
 +------------------------------------------------------------+
```

**OpenClaw does the conversation and the judgement.** The `gpu-butler`
plugin gives the agent seven tools: `gpu_status`, `gpu_recipes`,
`gpu_job_submit`, `gpu_jobs`, `gpu_job_logs`, `gpu_job_control`
(pause/resume/cancel) and `gpu_hold` (hold/release a GPU for you). When a job
ends, the butler calls OpenClaw's webhook (`/hooks/agent`) with the log tail.
OpenClaw runs a turn on the **reporter** agent, which reads the log, works out
the cause and writes the summary in its own session.

**The butler does the bookkeeping.** `butler/butlerd.py` is a small Python
daemon (standard library only). It keeps job state in `data/butler/state.json`,
reads GPU memory with `nvidia-smi`, starts each job with `CUDA_VISIBLE_DEVICES`
set to the chosen GPU, parses progress from the log, and talks to OpenClaw.

### Safety model

The butler is built to share a machine with work it does not own.

- **It only touches its own jobs.** Every job runs under a small runner whose
  environment carries `BUTLER_JOB_ID`. Before sending any signal, the butler
  reads `/proc/<pid>/environ` and checks that marker. It runs in its own
  container, so it cannot see other processes on the host anyway. Holding a GPU
  for you pauses butler jobs only; ComfyUI, notebooks and anything else you
  started yourself are never stopped or re-prioritised.
- **It only runs whitelisted commands.** The agent picks a recipe from
  `recipes/recipes.json` and may only set the parameters each recipe declares
  (typed and range-checked). There is no "run this shell command" tool.
- **Events can't make it act.** Job reports go to a separate `reporter`
  agent whose tool policy denies `gpu_job_submit`, `gpu_job_control` and
  `gpu_hold`. Text in a job log can't talk the agent into starting or stopping
  anything. (This was added after a small model, given an "interrupted" event in
  testing, paused a job on its own.)
- **Nothing runs on a schedule.** OpenClaw's scheduler is off
  (`cron.enabled: false`), so the agents act only on your messages and the
  butler's events. (This was added after OpenClaw's daily memory job, left over
  from before memory was turned off, made the main agent pause a job in testing.)
- **It leaves headroom.** A job starts only if the GPU has its declared memory
  plus a margin free (`BUTLER_VRAM_MARGIN_MB`, default 2 GB). By default it runs
  at most one butler job per GPU (`BUTLER_MAX_JOBS_PER_GPU`), and you can limit
  it to some GPUs with `BUTLER_GPUS`.
- **The optional Telegram config (not tested) is set to you only.** It uses
  `dmPolicy: "allowlist"` with your numeric user id.
- **Nothing listens on your network.** Only the OpenClaw gateway is published,
  on `127.0.0.1`. The butler API is reachable only inside the compose network
  and needs a token.

## Requirements

- Docker with Compose v2 and GPU support: Linux with the NVIDIA Container
  Toolkit, or Windows with Docker Desktop (WSL2 backend) and a recent NVIDIA
  driver.
- About 7 GB of free VRAM on one GPU for the model, plus about 1.5 GB for each
  demo job. (No NVIDIA GPU? See "Trying it without a GPU" below.)
- About 12 GB of disk for the images and the model.
- `bash` and `curl` (Linux, macOS, WSL or Git Bash on Windows).

## Quick start

```bash
git clone <this repo> gpu-box-butler && cd gpu-box-butler
scripts/setup.sh
```

`setup.sh` creates `.env` with three fresh random tokens, starts Ollama, pulls
the model, builds the two small images and starts everything. The first run
downloads about 10 GB. When it finishes:

```bash
scripts/chat.sh "What's free on the GPUs?"
scripts/chat.sh "Queue toy-train with 120 steps"
scripts/chat.sh "How are my jobs doing?"
scripts/chat.sh "Queue toy-diverge"          # this one fails on purpose
scripts/chat.sh "I need GPU 0 for a while"
scripts/chat.sh "Done, you can have it back"
```

Check the whole stack in about a minute (it does not depend on the model's
mood for the job steps):

```bash
scripts/smoke-test.sh
```

### Watching it work

```bash
# chat in the OpenClaw terminal UI (the agent you give orders to)
docker compose exec openclaw node openclaw.mjs tui

# the reporter's session: failure and completion reports land here
docker compose exec openclaw node openclaw.mjs tui agent:reporter:main

# live GPU memory and butler jobs (no process names, safe for recordings)
scripts/gpu-watch.sh

# the butler's view, without the model
docker compose exec butler butlerctl jobs
docker compose exec butler butlerctl logs j2
docker compose exec butler butlerctl events
```

The web Control UI is at <http://127.0.0.1:18789/>. Paste
`OPENCLAW_GATEWAY_TOKEN` from `.env` under Settings, then approve the browser
once with `docker compose exec openclaw node openclaw.mjs devices list` and
`... devices approve <requestId>`.

## Telegram (optional, not tested)

A Telegram config is included, but it has not been tested with a real bot. The
demo and all testing used the local OpenClaw chat. To try it:

1. In Telegram, talk to **@BotFather**, send `/newbot`, and copy the token.
2. Find your numeric user id, for example by messaging **@userinfobot**.
3. In `.env` set:
   ```
   OPENCLAW_CONFIG_FILE=openclaw.telegram.json5
   TELEGRAM_BOT_TOKEN=<token from BotFather>
   BUTLER_NOTIFY_CHANNEL=telegram
   BUTLER_NOTIFY_TO=<your numeric user id>
   ```
4. `docker compose up -d` and send your bot a message ("what's free on the GPUs?").
   Job reports should then arrive in the same Telegram chat.

The config is meant to let only the user id in `BUTLER_NOTIFY_TO` talk to the bot.

## Add your own jobs

Jobs are recipes in `recipes/recipes.json`:

```json
"sdxl-lora": {
  "description": "Train a LoRA on the images in /jobs/data/<dataset>.",
  "cmd": ["python3", "/jobs/train_lora.py", "--dataset", "{dataset}", "--steps", "{steps}"],
  "params": {
    "dataset": {"type": "str", "default": "cats"},
    "steps":   {"type": "int", "default": 2000, "min": 100, "max": 20000}
  },
  "vram_mb": 14000,
  "resumable": true
}
```

- Put scripts and data under `jobs/` (mounted read-only at `/jobs`), and add
  your Python dependencies to `butler/Dockerfile` (for example
  `RUN pip install torch`).
- `vram_mb` is what the butler reserves when it picks a GPU. It can depend on a
  parameter: `"vram_mb": "{vram_mb}"` plus `"vram_overhead_mb": 400`.
- String parameters may only contain letters, digits and `_ . , : / = + -`.
  The command is run without a shell.

The job contract is small:

| The butler gives the job | The job should |
| --- | --- |
| `CUDA_VISIBLE_DEVICES` set to the chosen GPU | use device 0 |
| `BUTLER_JOB_DIR`, a private folder | keep checkpoints there |
| `BUTLER_RESUME=1` when resuming | load the checkpoint if one exists |
| `SIGTERM` when paused or cancelled | save a checkpoint and exit 0 within 45 s |

Print progress lines like `step 120/2000 loss=0.31` (also `epoch 3/10`,
`PROGRESS 5/9` or tqdm bars) and the butler shows the percent done.
`jobs/toy_train.py` is a complete example that needs no ML libraries: it holds
real GPU memory through the CUDA driver API with `ctypes`.

## Configuration (`.env`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENCLAW_MODEL` | `qwen3:8b` | Ollama model for both agents. Run `docker compose exec ollama ollama pull <model>` after changing it. |
| `BUTLER_GPUS` | all | Comma list of GPU indices the butler may use for jobs. |
| `BUTLER_VRAM_MARGIN_MB` | `2048` | Free memory always left on a GPU on top of a job's needs. |
| `BUTLER_FAKE_GPUS` | empty | For example `2x24576` to simulate two 24 GB GPUs. |
| `OPENCLAW_CONFIG_FILE` | `openclaw.json5` | `openclaw.telegram.json5` turns on Telegram (optional, not tested). |
| `TELEGRAM_BOT_TOKEN` | empty | From @BotFather. Only for the optional, untested Telegram config. |
| `BUTLER_NOTIFY_CHANNEL`, `BUTLER_NOTIFY_TO` | empty | Where job reports go. Empty (the default) means the reporter's session in OpenClaw. For the optional, untested Telegram config: `telegram` and your user id. |
| `OPENCLAW_PORT` | `18789` | Gateway port on 127.0.0.1. |

The three tokens (`OPENCLAW_GATEWAY_TOKEN`, `OPENCLAW_HOOK_TOKEN`,
`BUTLER_TOKEN`) are random strings that `setup.sh` generates. Keep `.env` out
of git (it is in `.gitignore`).

OpenClaw's config lives in `openclaw/config/openclaw.json5` and is mounted
read-only. **After changing it, run `docker compose restart openclaw`.**

## Trying it without a GPU

Set `BUTLER_FAKE_GPUS=2x24576` in `.env` and remove the two `gpus: all` lines
from `docker-compose.yml`. The butler then simulates GPU memory from its own
jobs, and the toy job runs on the CPU. Ollama also runs on the CPU, which works
but is slow (a minute or more per reply).

## Troubleshooting

- **Replies take minutes.** Ollama is probably on the CPU. Check that
  `docker compose logs ollama | grep "inference compute"` lists your GPUs.
- **`plugin present but blocked: world-writable path`.** OpenClaw refuses to
  load plugins from world-writable folders, and Windows bind mounts look that
  way. That's why the plugin is copied into the image
  (`openclaw/Dockerfile`). Rebuild with `docker compose build openclaw` after
  editing it.
- **The gateway restarts in a loop after a config edit.** Run
  `docker compose exec openclaw node openclaw.mjs config validate` (or
  `docker compose logs openclaw`). The config is read-only, so OpenClaw can't
  repair it for you.
- **The agent calls `dispatch_action` or guesses argument names.** Keep
  `tools.toolSearch: false` in the config. OpenClaw turns on Tool Search for
  local models by default, which hides the tool schemas from small models.
- **A job stays `queued`.** `butlerctl jobs` shows the reason, for example
  "GPU 1 has 3100 MB free, job needs 1424 MB + 2048 MB margin".

## Repository layout

```
butler/            butlerd.py (daemon), runjob.py (per-job runner),
                   gpuinfo.py (nvidia-smi), butlerctl.py (CLI), Dockerfile
openclaw/plugin/   OpenClaw plugin: index.ts (7 tools), openclaw.plugin.json,
                   skills/gpu-butler/SKILL.md
openclaw/config/   openclaw.json5 (+ optional, untested Telegram variant)
openclaw/workspace main/AGENTS.md and reporter/AGENTS.md (agent instructions)
recipes/           recipes.json: the only jobs the butler will run
jobs/              toy_train.py: demo job that succeeds or diverges
scripts/           setup.sh, chat.sh, smoke-test.sh, gpu-watch.sh
```

## Credits and licences

- [OpenClaw](https://github.com/openclaw/openclaw) (MIT): used as the
  unmodified official Docker image `ghcr.io/openclaw/openclaw:2026.12.16`.
- [Ollama](https://github.com/ollama/ollama) (MIT): official Docker image.
- [Qwen3 8B](https://ollama.com/library/qwen3) (Apache 2.0): the default model.
- Everything in this repository is new code, released under the MIT licence
  (see `LICENSE`).
