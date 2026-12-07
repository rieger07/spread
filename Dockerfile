FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ="UTC" \
    UV_LINK_MODE=copy

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock* README.md ./
COPY src ./src

RUN uv venv /app/.venv && \
    uv pip install --python /app/.venv/bin/python --no-cache .

RUN useradd --system --create-home --home-dir /app spread && \
    mkdir -p /data /data/backups && \
    chown -R spread:spread /app /data

USER spread

ENV PATH="/app/.venv/bin:$PATH" \
    SPREAD_HOST="0.0.0.0" \
    SPREAD_PORT="8000" \
    SPREAD_DB_PATH="/data/spread.db" \
    SPREAD_BACKUP_DIR="/data/backups"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

# Single-worker uvicorn required by SQLite WAL + in-process stream/watcher tasks.
CMD ["uvicorn", "spread.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers"]
