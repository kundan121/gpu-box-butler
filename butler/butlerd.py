#!/usr/bin/env python3
"""GPU box butler daemon.

Queues GPU jobs from a whitelist of recipes, starts each one on a GPU that has
enough free memory, watches its progress and logs, and pauses or resumes it when
the owner needs a GPU back. When a job finishes or fails it asks the OpenClaw
agent (through the gateway's webhook) to tell the owner what happened.

Safety rule: the butler only ever signals processes it started itself. Every
job runs under a small runner whose environment carries BUTLER_JOB_ID, and the
butler checks that marker in /proc before it sends any signal.

Standard library only. State lives in one JSON file so it survives restarts.
"""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import gpuinfo

# ---------------------------------------------------------------- settings

STATE_DIR = Path(os.environ.get("BUTLER_STATE_DIR", "/data"))
JOBS_DIR = STATE_DIR / "jobs"
STATE_FILE = STATE_DIR / "state.json"
RECIPES_FILE = Path(os.environ.get("BUTLER_RECIPES", "/recipes/recipes.json"))
RUNNER = Path(__file__).with_name("runjob.py")

TOKEN = os.environ.get("BUTLER_TOKEN", "")
PORT = int(os.environ.get("BUTLER_PORT", "7070"))
MARGIN_MB = int(os.environ.get("BUTLER_VRAM_MARGIN_MB", "2048"))
MAX_JOBS_PER_GPU = int(os.environ.get("BUTLER_MAX_JOBS_PER_GPU", "1"))
PAUSE_TIMEOUT_S = int(os.environ.get("BUTLER_PAUSE_TIMEOUT_S", "45"))
POLL_S = float(os.environ.get("BUTLER_POLL_S", "2"))
ALLOWED_GPUS = {
    int(x) for x in os.environ.get("BUTLER_GPUS", "").replace(" ", "").split(",") if x != ""
}

HOOK_URL = os.environ.get("OPENCLAW_HOOK_URL", "")  # e.g. http://openclaw:18789/hooks/agent
HOOK_TOKEN = os.environ.get("OPENCLAW_HOOK_TOKEN", "")
HOOK_AGENT = os.environ.get("OPENCLAW_HOOK_AGENT", "reporter")  # read-only agent
NOTIFY_CHANNEL = os.environ.get("BUTLER_NOTIFY_CHANNEL", "")  # e.g. telegram
NOTIFY_TO = os.environ.get("BUTLER_NOTIFY_TO", "")  # e.g. your Telegram user id

# Environment variables a job must never see.
SECRET_ENV = {"BUTLER_TOKEN", "OPENCLAW_HOOK_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENCLAW_GATEWAY_TOKEN"}

ACTIVE = {"starting", "running", "pausing", "cancelling"}
FINAL = {"succeeded", "failed", "cancelled"}
SAFE_STR = re.compile(r"^[A-Za-z0-9_.,:/=+\-]{1,200}$")
PROGRESS_RE = re.compile(
    r"(?:PROGRESS|step|epoch|iter(?:ation)?)\s+(\d+)\s*/\s*(\d+)(.*)$", re.IGNORECASE
)
TQDM_RE = re.compile(r"(\d{1,3})%\|")

LOCK = threading.RLock()
NOTIFY_QUEUE: "queue.Queue[tuple[str, str]]" = queue.Queue()
STATE: dict = {"next_id": 1, "jobs": {}, "holds": {}, "events": []}
PROCS: dict[str, subprocess.Popen] = {}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def now() -> float:
    return time.time()


def fmt_secs(s: float | None) -> str:
    if s is None:
        return "?"
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


# ---------------------------------------------------------------- state

def save_state() -> None:
    with LOCK:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, indent=1, sort_keys=True))
        os.replace(tmp, STATE_FILE)


def load_state() -> None:
    global STATE
    if STATE_FILE.exists():
        STATE = json.loads(STATE_FILE.read_text())
        STATE.setdefault("holds", {})
        STATE.setdefault("events", [])
    JOBS_DIR.mkdir(parents=True, exist_ok=True)


def event(text: str) -> None:
    with LOCK:
        STATE["events"].append({"t": now(), "text": text})
        STATE["events"] = STATE["events"][-200:]
    log(text)


def load_recipes() -> dict:
    return json.loads(RECIPES_FILE.read_text())


# ---------------------------------------------------------------- job helpers

def job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def tail(job_id: str, lines: int = 20) -> list[str]:
    path = job_dir(job_id) / "output.log"
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 64 * 1024))
        data = f.read().decode("utf-8", "replace")
    return [ln.rstrip("\r") for ln in data.splitlines()][-lines:]


def update_progress(job: dict) -> None:
    for line in reversed(tail(job["id"], 40)):
        m = PROGRESS_RE.search(line)
        if m:
            done, total = int(m.group(1)), int(m.group(2))
            if total > 0:
                job["progress"] = {
                    "done": done,
                    "total": total,
                    "pct": round(100.0 * done / total, 1),
                    "text": line.strip()[-160:],
                }
            return
        m = TQDM_RE.search(line)
        if m:
            job["progress"] = {"pct": float(m.group(1)), "text": line.strip()[-160:]}
            return


def is_ours(pid: int | None, job_id: str) -> bool:
    """True only if pid is alive and carries our BUTLER_JOB_ID marker."""
    if not pid:
        return False
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False
    return f"BUTLER_JOB_ID={job_id}".encode() in env


def signal_job(job: dict, sig: int, whole_group: bool = False) -> bool:
    pid = job.get("pid")
    if not is_ours(pid, job["id"]):
        return False
    try:
        if whole_group:
            os.killpg(pid, sig)  # runner is a session leader, so pgid == pid
        else:
            os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return False


def job_view(job: dict, with_tail: int = 0) -> dict:
    v = {k: job.get(k) for k in (
        "id", "recipe", "params", "status", "gpu", "vram_mb", "note", "exit_code",
        "progress", "resumable", "attempts", "hold_paused", "reason")}
    started = job.get("started_at")
    ended = job.get("ended_at")
    if started:
        v["runtime"] = fmt_secs((ended or now()) - started + job.get("prior_runtime", 0))
    v["queued_for"] = fmt_secs(now() - job["created_at"]) if job["status"] == "queued" else None
    if with_tail:
        v["log_tail"] = tail(job["id"], with_tail)
    return v


def job_line(job: dict) -> str:
    p = job.get("progress") or {}
    prog = f" {p.get('pct')}%" if p.get("pct") is not None else ""
    where = f" on GPU {job['gpu']}" if job.get("gpu") is not None and job["status"] in ACTIVE else ""
    extra = f" ({job['reason']})" if job.get("reason") and job["status"] in ("queued", "paused") else ""
    return f"{job['id']} {job['recipe']}: {job['status']}{prog}{where}{extra}"


# ---------------------------------------------------------------- GPUs

def gpu_snapshot() -> list[dict]:
    gpus = gpuinfo.query(STATE)
    with LOCK:
        for g in gpus:
            idx = g["index"]
            g["allowed"] = not ALLOWED_GPUS or idx in ALLOWED_GPUS
            g["held_by_owner"] = STATE["holds"].get(str(idx))
            g["butler_jobs"] = [
                j["id"] for j in STATE["jobs"].values() if j["status"] in ACTIVE and j.get("gpu") == idx
            ]
    return gpus


def pick_gpu(job: dict, gpus: list[dict]) -> tuple[int | None, str]:
    """Choose the allowed, unheld GPU with the most free memory that fits the job."""
    need = job["vram_mb"] + MARGIN_MB
    best, why = None, []
    t = now()
    for g in gpus:
        idx = g["index"]
        if job.get("requested_gpu") is not None and job["requested_gpu"] != idx:
            continue
        if not g["allowed"]:
            why.append(f"GPU {idx} is not on the butler's allowed list")
            continue
        if g["held_by_owner"]:
            why.append(f"GPU {idx} is held for the owner")
            continue
        if len(g["butler_jobs"]) >= MAX_JOBS_PER_GPU:
            why.append(f"GPU {idx} already runs {len(g['butler_jobs'])} butler job(s)")
            continue
        # A job that started seconds ago may not have allocated yet: count it anyway.
        pending = sum(
            j["vram_mb"] for j in STATE["jobs"].values()
            if j["status"] in ACTIVE and j.get("gpu") == idx and t - (j.get("started_at") or 0) < 20
        )
        free = g["memory_free_mb"] - pending
        if free < need:
            why.append(f"GPU {idx} has {free} MB free, job needs {job['vram_mb']} MB + {MARGIN_MB} MB margin")
            continue
        prefer_prev = 1 if job.get("gpu") == idx else 0
        score = (prefer_prev, free)
        if best is None or score > best[0]:
            best = (score, idx)
    if best is None:
        return None, "; ".join(why) or "no GPU matches"
    return best[1], ""


# ---------------------------------------------------------------- lifecycle

def build_command(recipe_name: str, params: dict) -> tuple[list[str], int, bool, dict]:
    recipes = load_recipes()
    if recipe_name not in recipes:
        raise ValueError(f"unknown recipe '{recipe_name}'. Known: {', '.join(recipes)}")
    r = recipes[recipe_name]
    spec = r.get("params", {})
    values = {}
    for key in params:
        if key not in spec:
            raise ValueError(f"recipe '{recipe_name}' has no parameter '{key}'")
    for key, p in spec.items():
        val = params.get(key, p.get("default"))
        if val is None:
            raise ValueError(f"parameter '{key}' is required")
        if p.get("type") == "int":
            val = int(val)
            if "min" in p and val < p["min"] or "max" in p and val > p["max"]:
                raise ValueError(f"parameter '{key}' must be between {p.get('min')} and {p.get('max')}")
        elif p.get("type") == "float":
            val = float(val)
            if "min" in p and val < p["min"] or "max" in p and val > p["max"]:
                raise ValueError(f"parameter '{key}' must be between {p.get('min')} and {p.get('max')}")
        else:
            val = str(val)
            if not SAFE_STR.match(val):
                raise ValueError(f"parameter '{key}' has characters the butler does not accept")
        values[key] = val
    cmd = [str(part).format(**values) for part in r["cmd"]]
    vram = r.get("vram_mb", 1024)
    if isinstance(vram, str):
        vram = int(float(vram.format(**values)))
    vram += int(r.get("vram_overhead_mb", 0))
    return cmd, int(vram), bool(r.get("resumable", False)), values


def submit(recipe: str, params: dict, gpu: int | None, note: str) -> dict:
    cmd, vram, resumable, values = build_command(recipe, params or {})
    with LOCK:
        job_id = f"j{STATE['next_id']}"
        STATE["next_id"] += 1
        job = {
            "id": job_id, "recipe": recipe, "params": values, "cmd": cmd, "vram_mb": vram,
            "resumable": resumable, "status": "queued", "gpu": None, "requested_gpu": gpu,
            "pid": None, "created_at": now(), "started_at": None, "ended_at": None,
            "exit_code": None, "progress": None, "note": note or "", "attempts": 0,
            "resume": False, "hold_paused": False, "reason": "waiting for the scheduler",
            "prior_runtime": 0,
        }
        STATE["jobs"][job_id] = job
        event(f"queued {job_id} ({recipe}, needs {vram} MB)")
        save_state()
    schedule()
    with LOCK:
        return job


def start(job: dict, gpu: int) -> None:
    d = job_dir(job["id"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "exitcode").unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env.update({
        "CUDA_VISIBLE_DEVICES": str(gpu),
        "BUTLER_JOB_ID": job["id"],
        "BUTLER_JOB_DIR": str(d),
        "BUTLER_RESUME": "1" if job.get("resume") else "0",
        "PYTHONUNBUFFERED": "1",
    })
    with open(d / "output.log", "ab") as out:
        banner = f"\n===== butler: start {job['id']} attempt {job['attempts'] + 1} on GPU {gpu}" \
                 f"{' (resume from checkpoint)' if job.get('resume') else ''} =====\n"
        out.write(banner.encode())
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(d), "--", *job["cmd"]],
        env=env, cwd=str(d), start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    PROCS[job["id"]] = proc
    job.update({
        "status": "running", "gpu": gpu, "pid": proc.pid, "started_at": now(), "ended_at": None,
        "exit_code": None, "attempts": job["attempts"] + 1, "reason": None,
    })
    event(f"started {job['id']} ({job['recipe']}) on GPU {gpu}, pid {proc.pid}")


def schedule() -> None:
    with LOCK:
        queued = sorted(
            (j for j in STATE["jobs"].values() if j["status"] == "queued"), key=lambda j: j["created_at"]
        )
        if not queued:
            return
    gpus = gpu_snapshot()
    with LOCK:
        for job in queued:
            if job["status"] != "queued":
                continue
            gpu, why = pick_gpu(job, gpus)
            if gpu is None:
                job["reason"] = why
                continue
            try:
                start(job, gpu)
            except Exception as exc:  # noqa: BLE001
                job.update({"status": "failed", "reason": f"could not start: {exc}", "ended_at": now()})
                event(f"{job['id']} failed to start: {exc}")
                notify(job, "failed")
            for g in gpus:  # count the new job before placing the next one
                if g["index"] == gpu:
                    g["butler_jobs"].append(job["id"])
                    g["memory_free_mb"] -= job["vram_mb"]
        save_state()


def read_exitcode(job: dict) -> int | None:
    proc = PROCS.get(job["id"])
    if proc is not None:
        rc = proc.poll()
        if rc is None:
            return None
    elif is_ours(job.get("pid"), job["id"]):
        return None  # re-attached after a butler restart, still running
    f = job_dir(job["id"]) / "exitcode"
    if f.exists():
        try:
            return int(f.read_text().strip())
        except ValueError:
            pass
    if proc is not None:
        return proc.returncode
    return -999  # process vanished without a recorded exit code


def finish(job: dict, rc: int) -> None:
    PROCS.pop(job["id"], None)
    ran = now() - (job.get("started_at") or now())
    job["ended_at"] = now()
    job["exit_code"] = rc
    job["pid"] = None
    update_progress(job)
    st = job["status"]
    if st == "pausing":
        job["prior_runtime"] = job.get("prior_runtime", 0) + ran
        job["started_at"] = None
        job["status"] = "paused"
        job["reason"] = job.get("reason") or "paused by request"
        event(f"paused {job['id']} (exit {rc})")
        return
    if st == "cancelling":
        job["status"] = "cancelled"
        event(f"cancelled {job['id']}")
        return
    if rc == 0:
        job["status"] = "succeeded"
        event(f"{job['id']} succeeded after {fmt_secs(ran + job.get('prior_runtime', 0))}")
        notify(job, "succeeded")
    elif rc == -999:
        interrupted(job, "the job process disappeared without an exit code")
    else:
        job["status"] = "failed"
        event(f"{job['id']} failed with exit code {rc}")
        notify(job, "failed")


def interrupted(job: dict, why: str) -> None:
    job["pid"] = None
    if job.get("started_at"):
        job["prior_runtime"] = job.get("prior_runtime", 0) + (now() - job["started_at"])
    job["started_at"] = None
    if job.get("resumable"):
        job.update({"status": "queued", "resume": True, "reason": f"interrupted ({why}); will resume from checkpoint"})
        event(f"{job['id']} interrupted ({why}); re-queued to resume from its checkpoint")
        notify(job, "interrupted")
    else:
        job.update({"status": "failed", "ended_at": now(), "reason": f"interrupted ({why})"})
        event(f"{job['id']} interrupted ({why}); not resumable, marked failed")
        notify(job, "failed")


def watch_once() -> None:
    with LOCK:
        for job in list(STATE["jobs"].values()):
            if job["status"] not in ACTIVE:
                continue
            update_progress(job)
            rc = read_exitcode(job)
            if rc is not None:
                finish(job, rc)
                continue
            if job["status"] in ("pausing", "cancelling"):
                if now() - job.get("signalled_at", now()) > PAUSE_TIMEOUT_S:
                    signal_job(job, signal.SIGKILL, whole_group=True)
                    event(f"{job['id']} did not stop within {PAUSE_TIMEOUT_S}s; killed its own process group")
        # expire GPU holds
        for idx, hold in list(STATE["holds"].items()):
            if hold.get("until") and now() > hold["until"]:
                release_gpu(int(idx), expired=True)
        save_state()
    schedule()


def watcher() -> None:
    while True:
        try:
            watch_once()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(POLL_S)


def recover_after_restart() -> None:
    """Called once at start-up: reconcile jobs that were active when we stopped."""
    with LOCK:
        for job in STATE["jobs"].values():
            if job["status"] not in ACTIVE:
                continue
            if is_ours(job.get("pid"), job["id"]):
                event(f"re-attached to {job['id']} (pid {job['pid']} still running)")
                continue
            f = job_dir(job["id"]) / "exitcode"
            if f.exists():
                finish(job, int(f.read_text().strip() or -1))
            elif job["status"] == "pausing":
                finish(job, -1)
            elif job["status"] == "cancelling":
                finish(job, -1)
            else:
                interrupted(job, "the butler restarted while it was running")
        save_state()


# ---------------------------------------------------------------- actions

def get_job(job_id: str) -> dict:
    job = STATE["jobs"].get(job_id) or STATE["jobs"].get(f"j{job_id}")
    if not job:
        raise KeyError(f"no job '{job_id}'")
    return job


def pause(job_id: str, reason: str = "paused by request", by_hold: bool = False) -> str:
    with LOCK:
        job = get_job(job_id)
        if job["status"] == "queued":
            job.update({"status": "paused", "reason": reason, "hold_paused": by_hold})
            event(f"paused {job['id']} before it started")
            save_state()
            return f"{job['id']} was still queued; it is now paused and will not start until resumed."
        if job["status"] != "running":
            return f"{job['id']} is {job['status']}; only running or queued jobs can be paused."
        if not signal_job(job, signal.SIGTERM):
            return f"{job['id']} had already stopped (it may have just finished), so there was nothing to pause."
        job.update({"status": "pausing", "signalled_at": now(), "reason": reason, "hold_paused": by_hold})
        event(f"pausing {job['id']} on GPU {job['gpu']}: {reason}")
        save_state()
        note = "It saves a checkpoint and frees its GPU memory." if job["resumable"] else \
            "This recipe has no checkpoints, so a resume starts it from the beginning."
        return f"Pausing {job['id']} on GPU {job['gpu']}. {note}"


def resume(job_id: str) -> str:
    with LOCK:
        job = get_job(job_id)
        if job["status"] != "paused":
            return f"{job['id']} is {job['status']}; only paused jobs can be resumed."
        job.update({"status": "queued", "resume": job["resumable"], "hold_paused": False,
                    "reason": "waiting for the scheduler (resume)"})
        event(f"resume requested for {job['id']}")
        save_state()
    schedule()
    with LOCK:
        return f"{job['id']} is {job['status']}" + (f" on GPU {job['gpu']}" if job["status"] == "running" else
                                                     f" ({job.get('reason')})")


def cancel(job_id: str) -> str:
    with LOCK:
        job = get_job(job_id)
        if job["status"] in ("queued", "paused"):
            job.update({"status": "cancelled", "ended_at": now()})
            event(f"cancelled {job['id']}")
            save_state()
            return f"Cancelled {job['id']}."
        if job["status"] != "running":
            return f"{job['id']} is {job['status']}; nothing to cancel."
        if not signal_job(job, signal.SIGTERM):
            return f"{job['id']} had already stopped, so there was nothing to cancel."
        job.update({"status": "cancelling", "signalled_at": now()})
        save_state()
        return f"Stopping {job['id']}."


def hold_gpu(idx: int, reason: str, minutes: float | None) -> str:
    with LOCK:
        STATE["holds"][str(idx)] = {
            "reason": reason or "owner needs it", "since": now(),
            "until": now() + minutes * 60 if minutes else None,
        }
        event(f"GPU {idx} held for the owner: {reason}")
        msgs = []
        for job in STATE["jobs"].values():
            if job.get("gpu") == idx and job["status"] == "running":
                msgs.append(pause(job["id"], reason=f"GPU {idx} held for the owner", by_hold=True))
        save_state()
    until = f" for {minutes:g} min" if minutes else " until released"
    body = " ".join(msgs) if msgs else "No butler jobs were running there."
    return (f"GPU {idx} is now held for you{until}. The butler will not start anything on it. {body} "
            f"Processes the butler did not start are never touched.")


def release_gpu(idx: int, expired: bool = False) -> str:
    with LOCK:
        STATE["holds"].pop(str(idx), None)
        resumed = []
        for job in STATE["jobs"].values():
            if job["status"] == "paused" and job.get("hold_paused"):
                job.update({"status": "queued", "resume": job["resumable"], "hold_paused": False,
                            "reason": "waiting for the scheduler (resume after hold)"})
                resumed.append(job["id"])
        event(f"GPU {idx} released{' (hold expired)' if expired else ''}; resuming {resumed or 'nothing'}")
        save_state()
    if expired:
        notify_text(f"The hold on GPU {idx} expired. Resuming butler jobs: {', '.join(resumed) or 'none'}.")
    schedule()
    return f"GPU {idx} released. " + (f"Resuming {', '.join(resumed)}." if resumed else "No paused jobs to resume.")


# ---------------------------------------------------------------- notifications

def notify(job: dict, kind: str) -> None:
    lines = "\n".join(tail(job["id"], 25))
    runtime = fmt_secs((job.get("ended_at") or now()) - (job.get("started_at") or now()) + job.get("prior_runtime", 0))
    if kind == "failed":
        ask = ("Read the log and tell the owner in at most three short lines: what failed, the most likely "
               "cause, and one concrete next step (for example a parameter to change). Do not start, pause "
               "or cancel any job yourself.")
    elif kind == "interrupted":
        ask = ("The butler has already re-queued it and it resumes automatically from its last checkpoint. "
               "Tell the owner that in one line; no action is needed.")
    else:
        ask = "Tell the owner in one or two lines that it finished, with the final metric from the log if there is one."
    msg = (
        f"[gpu-butler event] Job {job['id']} (recipe {job['recipe']}, params {json.dumps(job['params'])}) "
        f"{kind.upper()} with exit code {job.get('exit_code')} after {runtime} on GPU {job.get('gpu')}.\n"
        f"Last log lines:\n```\n{lines}\n```\n{ask}"
    )
    NOTIFY_QUEUE.put((msg, f"gpu-butler {job['id']} {kind}"))


def notify_text(text: str) -> None:
    msg = f"[gpu-butler event] {text}\nPass this on to the owner in one line."
    NOTIFY_QUEUE.put((msg, "gpu-butler notice"))


def notifier() -> None:
    """Send events to OpenClaw one at a time, waiting for each agent run to finish.

    Sending them one by one keeps reports in order and avoids two runs racing
    to create the reporter's session on a fresh install.
    """
    while True:
        msg, name = NOTIFY_QUEUE.get()
        try:
            _post_hook(msg, name)
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def _post_hook(message: str, name: str) -> None:
    if not HOOK_URL or not HOOK_TOKEN:
        log(f"(no OpenClaw hook configured) would notify: {message[:200]}")
        return
    payload = {"message": message, "name": name, "agentId": HOOK_AGENT, "deliver": True,
               "waitForCompletion": True}
    if NOTIFY_CHANNEL and NOTIFY_TO:
        payload.update({"channel": NOTIFY_CHANNEL, "to": NOTIFY_TO})
    req = urllib.request.Request(
        HOOK_URL, data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {HOOK_TOKEN}", "Content-Type": "application/json",
                 "Idempotency-Key": f"{name}-{int(now())}".replace(" ", "-")},
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                body = json.loads(resp.read() or b"{}")
                done = body.get("completion") or {}
                log(f"notified OpenClaw ({name}): HTTP {resp.status}, run {done.get('status', '?')}, "
                    f"delivered={done.get('delivered', '?')}")
                return
        except urllib.error.HTTPError as exc:
            log(f"hook HTTP {exc.code}: {exc.read()[:300]!r}")
            if exc.code < 500:
                return
        except Exception as exc:  # noqa: BLE001
            log(f"hook error: {exc}")
        time.sleep(3 * (attempt + 1))


# ---------------------------------------------------------------- summaries for the agent

def gpus_summary(gpus: list[dict]) -> str:
    out = []
    for g in gpus:
        s = (f"GPU {g['index']} {g['name']}: {g['memory_free_mb'] / 1024:.1f} GB free of "
             f"{g['memory_total_mb'] / 1024:.1f} GB, {g['utilization_pct']}% busy")
        if g["held_by_owner"]:
            s += f", HELD for owner ({g['held_by_owner']['reason']})"
        if not g["allowed"]:
            s += ", not used by the butler"
        if g["butler_jobs"]:
            s += f", butler jobs: {', '.join(g['butler_jobs'])}"
        out.append(s)
    return "\n".join(out)


# ---------------------------------------------------------------- HTTP API

class Handler(BaseHTTPRequestHandler):
    server_version = "gpu-butler/1.0"

    def log_message(self, fmt, *args):  # quieter access log
        pass

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self) -> bool:
        if not TOKEN:
            return True
        if self.headers.get("Authorization", "") == f"Bearer {TOKEN}":
            return True
        self._send(401, {"error": "missing or wrong butler token"})
        return False

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if parts == ["health"]:
            return self._send(200, {"ok": True})
        if not self._auth():
            return
        try:
            if parts == ["gpus"]:
                gpus = gpu_snapshot()
                return self._send(200, {"summary": gpus_summary(gpus), "gpus": gpus})
            if parts == ["recipes"]:
                rec = load_recipes()
                summary = "\n".join(
                    f"{name}: {r.get('description', '')} (params: "
                    f"{', '.join(f'{k}={v.get('default')}' for k, v in r.get('params', {}).items()) or 'none'})"
                    for name, r in rec.items())
                return self._send(200, {"summary": summary, "recipes": rec})
            if parts == ["jobs"]:
                with LOCK:
                    jobs = sorted(STATE["jobs"].values(), key=lambda j: j["created_at"])
                    status = q.get("status")
                    if status == "active":
                        jobs = [j for j in jobs if j["status"] not in FINAL]
                    elif status:
                        jobs = [j for j in jobs if j["status"] == status]
                    jobs = jobs[-int(q.get("limit", 20)):]
                    summary = "\n".join(job_line(j) for j in jobs) or "No butler jobs."
                    return self._send(200, {"summary": summary, "jobs": [job_view(j) for j in jobs]})
            if len(parts) == 2 and parts[0] == "jobs":
                with LOCK:
                    job = get_job(parts[1])
                    return self._send(200, {"summary": job_line(job), "job": job_view(job, with_tail=8)})
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "logs":
                n = max(1, min(400, int(q.get("lines", 40))))
                with LOCK:
                    job = get_job(parts[1])
                lines = tail(job["id"], n)
                return self._send(200, {"summary": f"last {len(lines)} log lines of {job['id']} ({job['status']})",
                                        "lines": lines})
            if parts == ["events"]:
                with LOCK:
                    ev = STATE["events"][-int(q.get("limit", 20)):]
                return self._send(200, {"summary": "\n".join(
                    time.strftime("%H:%M:%S", time.localtime(e["t"])) + " " + e["text"] for e in ev), "events": ev})
            return self._send(404, {"error": "not found"})
        except KeyError as exc:
            return self._send(404, {"error": str(exc).strip("'\"")})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._send(500, {"error": str(exc)})

    def do_POST(self):  # noqa: N802
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if not self._auth():
            return
        try:
            body = self._body()
            if parts == ["jobs"]:
                gpu = body.get("gpu")
                job = submit(body.get("recipe", ""), body.get("params") or {},
                             None if gpu in (None, "", "auto") else int(gpu), body.get("note", ""))
                if job["status"] == "running":
                    s = f"Started {job['id']} ({job['recipe']}) on GPU {job['gpu']} (needs ~{job['vram_mb']} MB)."
                else:
                    s = f"Queued {job['id']} ({job['recipe']}); not started yet: {job.get('reason')}."
                return self._send(200, {"summary": s, "job": job_view(job)})
            if len(parts) == 3 and parts[0] == "jobs":
                action = parts[2]
                fn = {"pause": pause, "resume": resume, "cancel": cancel}.get(action)
                if not fn:
                    return self._send(404, {"error": f"unknown action {action}"})
                return self._send(200, {"summary": fn(parts[1])})
            if len(parts) == 3 and parts[0] == "gpus" and parts[2] in ("hold", "release"):
                idx = int(parts[1])
                if idx not in {g["index"] for g in gpu_snapshot()}:
                    return self._send(404, {"error": f"there is no GPU {idx}"})
                if parts[2] == "hold":
                    minutes = body.get("minutes")
                    return self._send(200, {"summary": hold_gpu(idx, body.get("reason", ""),
                                                                 float(minutes) if minutes else None)})
                return self._send(200, {"summary": release_gpu(idx)})
            return self._send(404, {"error": "not found"})
        except (KeyError, ValueError) as exc:
            return self._send(400, {"error": str(exc).strip("'\"")})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return self._send(500, {"error": str(exc)})


def main() -> None:
    if not TOKEN:
        log("WARNING: BUTLER_TOKEN is empty; the API is unauthenticated")
    load_state()
    recover_after_restart()
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=notifier, daemon=True).start()
    log(f"gpu-butler listening on :{PORT}; GPUs: {gpus_summary(gpu_snapshot())}")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
