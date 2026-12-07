# Cold-to-Hot Video Retrieval API
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    COLD_DIR=/data/cold \
    HOT_DIR=/data/hot \
    HOT_CAPACITY_BYTES=12582912 \
    TTL_MIN_SECONDS=1 \
    TTL_MAX_SECONDS=604800 \
    REAP_INTERVAL_SECONDS=0.5 \
    LOG_LEVEL=INFO

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Application code and the bundled local cold-storage samples + manifest.
COPY app /app/app
COPY scripts /app/scripts
COPY examples /app/examples
COPY cold /data/cold

# Hot cache lives on a named volume so reclaimed space is accounted per run.
RUN mkdir -p /data/hot /data/cold
VOLUME ["/data/hot"]

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=5s --start-period=5s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# The cold directory is normally bind-mounted read-only over /data/cold by
# docker-compose.yml; the COPY above guarantees the image also works standalone.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
