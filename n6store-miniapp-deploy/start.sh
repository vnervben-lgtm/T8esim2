#!/bin/bash
# Start both processes in one container (used by the Dockerfile):
#   1. FastAPI backend on $PORT (default 8000)
#   2. Telegram bot (polling), calling the backend over 127.0.0.1:$PORT
# Railway 推荐做法：只建一个服务，用 railway.json + 本脚本同时跑两者，
# 这样免费版 $5/月额度只算一个服务；BACKEND_URL 在同容器内为 127.0.0.1。
# If either process exits, the container exits so the platform restarts it.
set -e
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
export BACKEND_URL="http://127.0.0.1:${PORT}"

uvicorn backend.app:app --host 0.0.0.0 --port "${PORT}" &
WEB_PID=$!

python -m backend.bot &
BOT_PID=$!

_term() {
  kill "$WEB_PID" "$BOT_PID" 2>/dev/null || true
  wait "$WEB_PID" "$BOT_PID" 2>/dev/null || true
}
trap _term TERM INT

wait -n "$WEB_PID" "$BOT_PID"
EXIT_CODE=$?
kill "$WEB_PID" "$BOT_PID" 2>/dev/null || true
exit "$EXIT_CODE"
