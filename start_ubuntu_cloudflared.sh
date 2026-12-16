#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
cd "$(dirname "$0")"

PORT="${PORT:-8765}"
HOST="${HOST:-0.0.0.0}"

echo "Starting CoClip on http://127.0.0.1:${PORT} ..."
HOST="$HOST" PORT="$PORT" python3 coclip.py &
APP_PID=$!

cleanup() {
  echo "Stopping CoClip (PID ${APP_PID})..."
  kill "$APP_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

sleep 2

if ! command -v cloudflared >/dev/null 2>&1; then
  echo ""
  echo "cloudflared is not installed yet in Ubuntu. Install it once with:"
  echo "  mkdir -p ~/.local/bin && curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o ~/.local/bin/cloudflared && chmod +x ~/.local/bin/cloudflared"
  echo ""
  echo "CoClip is still running locally on http://127.0.0.1:${PORT} (Press Ctrl+C to stop)."
  wait "$APP_PID"
  exit 0
fi

echo "Launching Cloudflare Quick Tunnel for public access..."
cloudflared tunnel --url "http://127.0.0.1:${PORT}" --no-autoupdate
