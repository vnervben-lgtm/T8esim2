#!/bin/bash
# 本地启动后端（首次：cp .env.example .env 并填好）
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/uvicorn backend.app:app --host 0.0.0.0 --port "${PORT:-8000}"
