#!/usr/bin/env bash
# Live GPU memory view for screen recordings: one line per GPU, refreshed every
# second, and no process list (so no process names or paths end up on screen).
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1
while true; do
  out=$(docker compose exec -T butler nvidia-smi \
    --query-gpu=index,name,memory.used,memory.total,utilization.gpu \
    --format=csv,noheader,nounits 2>/dev/null || true)
  jobs=$(docker compose exec -T butler butlerctl jobs active 2>/dev/null || true)
  clear
  printf '%-4s %-26s %16s %6s\n' GPU NAME "MEMORY USED" UTIL
  echo "$out" | while IFS=',' read -r idx name used total util; do
    printf '%-4s %-26s %7s / %5s MB %5s%%\n' "$idx" "$(echo "$name" | xargs)" \
      "$(echo "$used" | xargs)" "$(echo "$total" | xargs)" "$(echo "$util" | xargs)"
  done
  echo
  echo "butler jobs:"
  echo "${jobs:-  none}" | sed 's/^/  /'
  sleep 1
done
