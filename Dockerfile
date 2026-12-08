# HLS drill control plane (FastAPI). Build context is the repository root:
#   docker compose build drill
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Application code (console.html lives next to main.py).
COPY app ./app

# Defaults; docker-compose overrides ORIGIN_BASE_URL with the compose service.
ENV ORIGIN_BASE_URL=http://origin:8081 \
    DRILL_POLL_INTERVAL=0.1 \
    DRILL_PREFETCH_AHEAD=2 \
    DRILL_MAX_ATTEMPTS=3 \
    DRILL_FETCH_TIMEOUT=20 \
    DRILL_HIGH_CACHE_MEMORY_BYTES=700000 \
    DRILL_SPOOL_DIR=/tmp/hls-drill-spool

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=4s --start-period=3s --retries=10 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
