# Local HTTP origin serving the committed TS samples + fault admin API.
# Build context is the repository root (see docker-compose.yml).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MEDIA_DIR=/media \
    ORIGIN_HOST=0.0.0.0 \
    ORIGIN_PORT=8081 \
    SEGMENT_COUNT=12

WORKDIR /srv

COPY origin/origin_server.py ./origin_server.py
COPY media /media

EXPOSE 8081

HEALTHCHECK --interval=5s --timeout=4s --start-period=2s --retries=10 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=3).status == 200 else 1)"

# -I: isolated mode, no user site / PYTHONPATH leakage.
CMD ["python", "-I", "/srv/origin_server.py"]
