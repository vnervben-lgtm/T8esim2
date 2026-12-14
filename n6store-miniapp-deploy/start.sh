#!/bin/bash
# Start processes in one container (used by the Dockerfile):
#   1. FastAPI backend on $PORT (default 8000)
#   2. Telegram store bot (polling), calling the backend over 127.0.0.1:$PORT
#   3. Optional dedicated TRX/energy bot (polling), only if TRX_BOT_TOKEN is set
# Railway 推荐做法：只建一个服务，用 railway.json + 本脚本同时跑，
# 这样免费版 $5/月额度只算一个服务；BACKEND_URL 在同容器内为 127.0.0.1。
# If any process exits, the container exits so the platform restarts it.
set -e
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
export BACKEND_URL="http://127.0.0.1:${PORT}"

uvicorn backend.app:app --host 0.0.0.0 --port "${PORT}" &
WEB_PID=$!

python -m backend.bot &
BOT_PID=$!

PIDS=("$WEB_PID" "$BOT_PID")

# 独立 TRX/能量专用机器人：配了 TRX_BOT_TOKEN 才启动，没配行为与之前完全一致
if [ -n "${TRX_BOT_TOKEN:-}" ]; then
  python -m backend.bot_trx &
  TRX_BOT_PID=$!
  PIDS+=("$TRX_BOT_PID")
  echo "TRX_BOT_TOKEN set — starting dedicated TRX/energy bot (pid $TRX_BOT_PID)"
fi

_term() {
  kill "${PIDS[@]}" 2>/dev/null || true
  wait "${PIDS[@]}" 2>/dev/null || true
}
trap _term TERM INT

wait -n "${PIDS[@]}"
EXIT_CODE=$?
kill "${PIDS[@]}" 2>/dev/null || true
exit "$EXIT_CODE"
