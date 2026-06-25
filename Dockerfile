# syntax=docker/dockerfile:1.6

# ---------------------------------------------------------------------------
# Builder stage: install dependencies into a venv we can copy verbatim.
# Keeping the build toolchain out of the final image keeps it small.
# ---------------------------------------------------------------------------
FROM python:3.12-alpine AS builder

# Build deps: gcc/musl-dev for any wheels without musl prebuilts (uvloop,
# httptools, etc.). libffi-dev/openssl-dev for cryptography transitive deps.
RUN apk add --no-cache \
        gcc \
        musl-dev \
        libffi-dev \
        openssl-dev \
        make

WORKDIR /build

# Cache the dep install layer: only re-runs when requirements.txt changes.
COPY requirements.txt .

RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt


# ---------------------------------------------------------------------------
# Runtime stage: minimal image, non-root user, just the venv + app code.
# ---------------------------------------------------------------------------
FROM python:3.12-alpine

# Runtime libs only — no compilers in the final image. tini gives us
# clean PID-1 signal handling so SIGTERM/SIGINT propagate correctly.
RUN apk add --no-cache \
        libffi \
        tini \
 && addgroup -S -g 1000 seekr \
 && adduser -S -D -H -u 1000 -G seekr seekr \
 && mkdir -p /data /app \
 && chown -R seekr:seekr /data /app

# Bring in the prebuilt venv from the builder.
COPY --from=builder /opt/venv /opt/venv

# Application code. Only server-side files — the `seekr` CLI is shipped
# separately and runs on the user's host, not inside the container.
WORKDIR /app
COPY --chown=seekr:seekr matching.py dedupe.py migrations.py settings.py db.py sync.py webauth.py web.py main.py art_cache.py art_migrate.py zipstream.py downloader.py ./
COPY --chown=seekr:seekr sources/ ./sources/
COPY --chown=seekr:seekr templates/ ./templates/
COPY --chown=seekr:seekr static/ ./static/

# Environment.
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SEEKR_DB_PATH=/data/seekr.db

# Drop privileges before exposing anything network-facing.
USER seekr

# Data volume — survives container recreation.
VOLUME ["/data"]

EXPOSE 8000

# Healthcheck hits the unauthenticated /health route.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8000/health > /dev/null || exit 1

# tini → uvicorn. Single worker because the in-process write lock and
# APScheduler-less BackgroundTasks both assume one process.
ENTRYPOINT ["/sbin/tini", "--"]
CMD ["uvicorn", "main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--access-log", \
     "--log-level", "info"]
