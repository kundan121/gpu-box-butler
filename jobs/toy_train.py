#!/usr/bin/env python3
"""A toy "training run" for demos. No ML libraries needed.

It reserves a small, fixed amount of GPU memory through the CUDA driver
(libcuda, which the NVIDIA container toolkit provides), keeps that memory
busy, and prints a falling loss curve. It saves a checkpoint every few steps
and on SIGTERM, so the butler can pause it to free the GPU and resume it later.

With --diverge-at N the loss explodes near step N and the run crashes with a
NaN error, the classic "learning rate too high" failure.

Without a CUDA driver it falls back to a CPU simulation and says so.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import random
import signal
import sys
import time
from pathlib import Path


class CudaBuffer:
    """Holds `mb` megabytes on the current GPU via the CUDA driver API."""

    def __init__(self, mb: int):
        self.lib = ctypes.CDLL("libcuda.so.1")
        L = self.lib
        L.cuInit.argtypes = [ctypes.c_uint]
        L.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
        L.cuDeviceGetName.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        L.cuDevicePrimaryCtxRetain.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
        L.cuCtxSetCurrent.argtypes = [ctypes.c_void_p]
        L.cuMemAlloc_v2.argtypes = [ctypes.POINTER(ctypes.c_uint64), ctypes.c_size_t]
        L.cuMemsetD8_v2.argtypes = [ctypes.c_uint64, ctypes.c_ubyte, ctypes.c_size_t]
        L.cuMemFree_v2.argtypes = [ctypes.c_uint64]
        self._check(L.cuInit(0), "cuInit")
        dev = ctypes.c_int()
        self._check(L.cuDeviceGet(ctypes.byref(dev), 0), "cuDeviceGet")
        name = ctypes.create_string_buffer(128)
        L.cuDeviceGetName(name, 128, dev)
        self.name = name.value.decode()
        ctx = ctypes.c_void_p()
        self._check(L.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev), "cuDevicePrimaryCtxRetain")
        self._check(L.cuCtxSetCurrent(ctx), "cuCtxSetCurrent")
        self.size = mb * 1024 * 1024
        self.ptr = ctypes.c_uint64()
        self._check(L.cuMemAlloc_v2(ctypes.byref(self.ptr), self.size), "cuMemAlloc")

    @staticmethod
    def _check(rc: int, what: str) -> None:
        if rc != 0:
            raise RuntimeError(f"CUDA driver call {what} failed with error {rc}")

    def work(self, step: int) -> None:
        self._check(self.lib.cuMemsetD8_v2(self.ptr, step % 251, self.size), "cuMemsetD8")
        self._check(self.lib.cuCtxSynchronize(), "cuCtxSynchronize")

    def free(self) -> None:
        self.lib.cuMemFree_v2(self.ptr)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", type=int, default=60)
    ap.add_argument("--vram-mb", type=int, default=1024)
    ap.add_argument("--step-seconds", type=float, default=1.0)
    ap.add_argument("--lr", type=float, default=0.01)
    ap.add_argument("--diverge-at", type=int, default=0)
    ap.add_argument("--checkpoint-every", type=int, default=10)
    args = ap.parse_args()

    job_dir = Path(os.environ.get("BUTLER_JOB_DIR", "."))
    ckpt = job_dir / "checkpoint.json"
    start = 0
    if os.environ.get("BUTLER_RESUME") == "1" and ckpt.exists():
        start = json.loads(ckpt.read_text())["step"]
        print(f"resuming from checkpoint at step {start}")

    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("flag", True))

    try:
        gpu = CudaBuffer(args.vram_mb)
        print(f"toy-train on {gpu.name} (CUDA_VISIBLE_DEVICES={os.environ.get('CUDA_VISIBLE_DEVICES')}), "
              f"holding {args.vram_mb} MB of GPU memory")
    except (OSError, RuntimeError) as exc:
        gpu = None
        print(f"no usable CUDA driver ({exc}); simulating on CPU")

    print(f"config: steps={args.steps} lr={args.lr} vram_mb={args.vram_mb}")
    rng = random.Random(42)

    def save(step: int) -> None:
        tmp = ckpt.with_suffix(".tmp")
        tmp.write_text(json.dumps({"step": step}))
        os.replace(tmp, ckpt)

    step = start
    loss = 2.5
    while step < args.steps:
        if stop["flag"]:
            save(step)
            print(f"SIGTERM received: checkpoint saved at step {step}, releasing GPU memory and pausing")
            if gpu:
                gpu.free()
            return 0
        step += 1
        if gpu:
            gpu.work(step)
        time.sleep(args.step_seconds)
        loss = 0.08 + 2.4 * math.exp(-step / (args.steps / 4)) + rng.uniform(-0.02, 0.02)
        if args.diverge_at and step >= args.diverge_at - 4:
            blow = step - (args.diverge_at - 5)
            loss = loss * (12.0 ** blow)
            grad = 1.3 * (40.0 ** blow)
            print(f"step {step}/{args.steps} loss={loss:.4g} grad_norm={grad:.3g}")
            if step >= args.diverge_at:
                raise FloatingPointError(
                    f"loss is NaN at step {step} (lr={args.lr}, last grad_norm={grad:.3g}). "
                    f"Last good checkpoint: step {step - step % args.checkpoint_every}")
            continue
        print(f"step {step}/{args.steps} loss={loss:.4f}")
        if step % args.checkpoint_every == 0:
            save(step)
    save(step)
    if gpu:
        gpu.free()
    print(f"done: {args.steps} steps, final loss={loss:.4f}, eval accuracy={0.9 + rng.uniform(0, 0.05):.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
