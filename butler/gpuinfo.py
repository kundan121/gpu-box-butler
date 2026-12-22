"""Read-only GPU telemetry from nvidia-smi.

The butler never changes GPU settings; it only reads memory and utilisation.
Set BUTLER_FAKE_GPUS (for example "2x24576") to try the butler on a machine
without NVIDIA GPUs: memory use is then simulated from the butler's own jobs.
"""

from __future__ import annotations

import os
import subprocess

FIELDS = "index,name,memory.total,memory.used,memory.free,utilization.gpu"


def _fake(state: dict) -> list[dict]:
    spec = os.environ.get("BUTLER_FAKE_GPUS", "")
    count, _, total = spec.partition("x")
    gpus = []
    for i in range(int(count)):
        used = 400 + sum(
            j["vram_mb"] for j in state.get("jobs", {}).values()
            if j.get("status") in ("running", "pausing", "cancelling") and j.get("gpu") == i
        )
        tot = int(total or 24576)
        gpus.append({
            "index": i, "name": "Simulated GPU", "memory_total_mb": tot,
            "memory_used_mb": used, "memory_free_mb": tot - used, "utilization_pct": 0,
        })
    return gpus


def query(state: dict | None = None) -> list[dict]:
    if os.environ.get("BUTLER_FAKE_GPUS"):
        return _fake(state or {})
    out = subprocess.run(
        ["nvidia-smi", f"--query-gpu={FIELDS}", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=15, check=True,
    ).stdout
    gpus = []
    for line in out.strip().splitlines():
        idx, name, total, used, free, util = [p.strip() for p in line.split(",")]

        def num(v: str) -> int:
            try:
                return int(float(v))
            except ValueError:
                return 0

        gpus.append({
            "index": int(idx), "name": name, "memory_total_mb": num(total),
            "memory_used_mb": num(used), "memory_free_mb": num(free), "utilization_pct": num(util),
        })
    return gpus
