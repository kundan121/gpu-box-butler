#!/usr/bin/env bash
# Send one message to the butler agent and print its reply (OpenClaw local chat).
# Usage: scripts/chat.sh "what's free on the GPUs?"
set -euo pipefail
cd "$(dirname "$0")/.."
MSYS_NO_PATHCONV=1 docker compose exec -T openclaw node openclaw.mjs agent --agent main --message "$*"
