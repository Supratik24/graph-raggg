# Build context is the repository root:  docker build -f backend/Dockerfile .
FROM python:3.12.8-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY backend/app /app/app

# Non-root user. The data directories are created and chowned here so that
# named volumes mounted over them inherit the right ownership on first use.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /uploads /vector_store /data \
    && chown -R app:app /app /uploads /vector_store /data
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# ONE worker on purpose: Chroma's PersistentClient and the in-process upload
# ThreadPoolExecutor are not designed for several OS processes writing the same
# store. Sync endpoints already run in a thread pool, which is plenty for ~10
# concurrent users. Caddy is the only client, hence --forwarded-allow-ips.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*", \
     "--timeout-keep-alive", "30"]
