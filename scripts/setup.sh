#!/usr/bin/env bash
# One-time setup: create .env with fresh random tokens, start the stack,
# and pull the local model into the Ollama container.
# Works in Linux, macOS, WSL and Git Bash on Windows.
set -euo pipefail
cd "$(dirname "$0")/.."

rand() { openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }

if [ ! -f .env ]; then
  cp .env.example .env
  for key in OPENCLAW_GATEWAY_TOKEN OPENCLAW_HOOK_TOKEN BUTLER_TOKEN; do
    value="$(rand)"
    sed -i.bak "s|^${key}=.*|${key}=${value}|" .env
  done
  rm -f .env.bak
  echo "Created .env with fresh random tokens."
else
  echo ".env already exists; keeping it."
fi

mkdir -p data/butler

model="$(grep -E '^OPENCLAW_MODEL=' .env | cut -d= -f2-)"
model="${model:-qwen3:8b}"

echo "Starting Ollama and pulling ${model} (first run downloads a few GB)..."
docker compose up -d ollama
docker compose exec -T ollama ollama pull "${model}"

echo "Building the butler and starting everything..."
docker compose up -d --build

echo
echo "Waiting for the OpenClaw gateway..."
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$(grep -E '^OPENCLAW_PORT=' .env | cut -d= -f2- || echo 18789)/healthz" >/dev/null 2>&1; then
    echo "Gateway is up."
    break
  fi
  sleep 2
done

cat <<'EOF'

Done. Try it:
  scripts/chat.sh "what's free on the GPUs?"
  scripts/chat.sh "queue the toy-train job"

Or open the terminal UI:
  docker compose exec openclaw node openclaw.mjs tui
EOF
