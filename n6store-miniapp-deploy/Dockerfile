# N6Store Mini App + Bot + Backend
# Python 3.12 slim. Runs the FastAPI web service (uvicorn) and the
# Telegram bot (polling) in the same container via start.sh, so the
# bot can call the backend over http://127.0.0.1:$PORT.
# No secrets are baked into this image: all config comes from
# environment variables (see .env.example / render.yaml).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend/
COPY start.sh .
RUN chmod +x start.sh

# Render / Railway / Fly set $PORT automatically; default 8000 locally.
# Railway: railway.json 指定用本 Dockerfile 构建，startCommand 为 ./start.sh。
ENV PORT=8000
EXPOSE 8000

CMD ["./start.sh"]
