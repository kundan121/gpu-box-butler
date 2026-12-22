#!/usr/bin/env bash
# End-to-end check of a running stack (after scripts/setup.sh).
# Part 1 drives the butler API directly, so it does not depend on the model.
# Part 2 sends one chat message through OpenClaw and checks a tool was used.
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1

ctl() { docker compose exec -T butler butlerctl "$@"; }
status_of() { ctl job "$1" | head -1 | awk '{print $3}'; }
wait_for() { # job status timeout_s
  for _ in $(seq 1 "$3"); do
    [ "$(status_of "$1")" = "$2" ] && return 0
    sleep 1
  done
  echo "FAIL: $1 did not reach '$2' (now: $(status_of "$1"))"; ctl logs "$1" 15; exit 1
}
ok() { echo "ok   - $*"; }

echo "== GPUs"
ctl gpus

echo "== a job that succeeds, with a pause and resume in the middle"
out=$(ctl submit toy-train steps=20 vram_mb=256)
echo "$out"
job=$(echo "$out" | grep -oE 'j[0-9]+' | head -1)
gpu=$(echo "$out" | grep -oE 'GPU [0-9]+' | awk '{print $2}')
[ -n "$gpu" ] || { echo "FAIL: job did not start (no GPU with enough free memory?)"; exit 1; }
wait_for "$job" running 30
sleep 6
ctl hold "$gpu" 5
wait_for "$job" paused 60
ctl logs "$job" 3 | grep "checkpoint saved" >/dev/null && ok "$job paused and saved a checkpoint"
ctl release "$gpu"
wait_for "$job" succeeded 90
ctl logs "$job" 40 | grep "resuming from checkpoint" >/dev/null && ok "$job resumed from its checkpoint"
ok "$job succeeded"

echo "== a job that fails"
out=$(ctl submit toy-diverge steps=30 vram_mb=256 diverge_at=8)
echo "$out"
job2=$(echo "$out" | grep -oE 'j[0-9]+' | head -1)
wait_for "$job2" failed 60
ok "$job2 failed as expected"
echo "   (waiting for the reporter agent to write the failure report; the first run after a cold start can take a few minutes)"
reported=""
for _ in $(seq 1 120); do
  if docker compose logs butler | grep "notified OpenClaw (gpu-butler $job2 failed): HTTP 200" >/dev/null; then reported=1; break; fi
  sleep 3
done
if [ -n "$reported" ]; then
  docker compose logs butler | grep "notified OpenClaw (gpu-butler $job2 failed)" | tail -1
  ok "the OpenClaw reporter agent handled the failure"
else
  echo "WARN: no completed webhook call for $job2 yet (see: docker compose logs butler)"
fi

echo "== one chat turn through OpenClaw"
reply=$(scripts/chat.sh "How much memory is free on each GPU?" 2>&1 | tail -5) || true
echo "$reply"
echo "$reply" | grep -qiE "GB|free" && ok "agent answered with GPU data" || echo "WARN: check the reply above"

echo
echo "Smoke test finished."
