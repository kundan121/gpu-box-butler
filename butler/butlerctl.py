#!/usr/bin/env python3
"""Command-line client for the butler API, for humans and scripts.

  butlerctl gpus
  butlerctl recipes
  butlerctl jobs [active|queued|running|paused|succeeded|failed|cancelled]
  butlerctl job j3
  butlerctl logs j3 [lines]
  butlerctl submit toy-train [steps=120] [vram_mb=1024]
  butlerctl pause|resume|cancel j3
  butlerctl hold 1 [minutes] | release 1
  butlerctl events
"""

import json
import os
import sys
import urllib.error
import urllib.request

URL = os.environ.get("BUTLER_URL", "http://127.0.0.1:7070").rstrip("/")


def call(method, path, body=None):
    req = urllib.request.Request(
        URL + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + os.environ.get("BUTLER_TOKEN", ""),
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"error": json.loads(e.read() or b"{}").get("error", f"HTTP {e.code}")}


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    cmd, args = argv[0], argv[1:]
    if cmd == "gpus":
        out = call("GET", "/gpus")
    elif cmd == "recipes":
        out = call("GET", "/recipes")
    elif cmd == "jobs":
        out = call("GET", "/jobs" + (f"?status={args[0]}" if args else ""))
    elif cmd == "job":
        out = call("GET", f"/jobs/{args[0]}")
        if "job" in out:
            out["summary"] += "\n" + "\n".join(out["job"].get("log_tail") or [])
    elif cmd == "logs":
        out = call("GET", f"/jobs/{args[0]}/logs?lines={args[1] if len(args) > 1 else 40}")
        if "lines" in out:
            out["summary"] = "\n".join(out["lines"])
    elif cmd == "submit":
        params = {}
        for kv in args[1:]:
            k, _, v = kv.partition("=")
            params[k] = v
        out = call("POST", "/jobs", {"recipe": args[0], "params": params})
    elif cmd in ("pause", "resume", "cancel"):
        out = call("POST", f"/jobs/{args[0]}/{cmd}")
    elif cmd == "hold":
        body = {"reason": "owner (butlerctl)"}
        if len(args) > 1:
            body["minutes"] = float(args[1])
        out = call("POST", f"/gpus/{args[0]}/hold", body)
    elif cmd == "release":
        out = call("POST", f"/gpus/{args[0]}/release")
    elif cmd == "events":
        out = call("GET", "/events")
    else:
        print(f"unknown command {cmd!r}\n\n{__doc__.strip()}")
        return 2
    if "error" in out:
        print("error:", out["error"])
        return 1
    print(out.get("summary", json.dumps(out, indent=1)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
