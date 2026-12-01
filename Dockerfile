# syntax=docker/dockerfile:1.6

# ---------------------------------------------------------------------------
# Builder stage: install dependencies into a venv we can copy verbatim.
# Keeping the build toolchain out of the final image keeps it small.
#
# Debian slim (glibc), not alpine: Playwright's Chromium build does not run
# on musl. Every current dependency ships a manylinux wheel, so no compilers
# are needed here — if a future dependency falls back to an sdist, add
# `apt-get install -y --no-install-recommends build-essential` to this stage.
# ---------------------------------------------------------------------------
FROM python:3.14-slim AS builder

WORKDIR /build

# Cache the dep install layer: only re-runs when requirements.txt changes.
COPY requirements.txt .

RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt


# ---------------------------------------------------------------------------
# Runtime stage: minimal image, non-root user, just the venv + app code
# (plus the headless Chromium the Spotify playlist importer captures with).
# ---------------------------------------------------------------------------
FROM python:3.14-slim

# A fixed, world-readable browser location: `playwright install` defaults to
# the invoking user's home cache, which the non-root `seekr` user could not
# see. Set before the install so both the install below and the app at
# runtime agree on the path.
#
# Load-bearing beyond that: unset, Playwright resolves the browser directory
# from $XDG_CACHE_HOME/ms-playwright, and it is now the ONLY consumer of that
# variable in this image -- which is why docker-compose.yaml no longer sets
# it. Dropping this ENV would silently reintroduce that dependency, and the
# failure would surface as the Spotify importer not finding Chromium.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright

# Runtime OS deps only — no compilers in the final image. tini gives us
# clean PID-1 signal handling so SIGTERM/SIGINT propagate correctly; sqlite3
# is the CLI for ad-hoc DB inspection (`docker exec seekr sqlite3 $SEEKR_DB_PATH`),
# which the docs and troubleshooting flows rely on. libatomic1: Playwright's
# bundled Node driver links against it and cannot even start without it, so
# `playwright install --with-deps` below can't install it for itself.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini sqlite3 libatomic1 \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 1000 seekr \
 && useradd -u 1000 -g seekr -M -d /nonexistent -s /usr/sbin/nologin seekr \
 && mkdir -p /data /app \
 && chown -R seekr:seekr /data /app

# Bring in the prebuilt venv from the builder.
COPY --from=builder /opt/venv /opt/venv

# Headless Chromium shell (--only-shell: no full browser UI build) plus its
# shared-library deps, installed as root before the app code so source edits
# don't invalidate this ~heavy layer. The `seekr` user only needs read+exec,
# which the default umask provides.
RUN /opt/venv/bin/playwright install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/* /tmp/* /root/.cache

# Application code, by explicit name so a new module that is not listed is
# silently absent from the image no matter how often it is rebuilt
# (tests/test_dockerfile_copy_lists.py is the guard for that).
#
# collectioninv.py and pathsafe.py are ALSO copied into the collection-agent
# image. That is deliberate: the agent walks the collection and this server
# parses what it sends back, so the two must be one file copied twice rather
# than two files kept in step by hand.
WORKDIR /app
COPY --chown=seekr:seekr matching.py dedupe.py artistmerge.py artistresolve.py artistsplit.py identityproof.py referenceset.py trackbridge.py migrations.py settings.py db.py sync.py webauth.py web.py main.py serve.py art_cache.py art_migrate.py zipstream.py downloader.py fleet.py notify.py mailer.py storage.py pathsafe.py collectioninv.py collectionscan.py sourcelookup.py artistquery.py ./
COPY --chown=seekr:seekr sources/ ./sources/
COPY --chown=seekr:seekr templates/ ./templates/
COPY --chown=seekr:seekr static/ ./static/

# Diagnostics suite (`docker exec seekr seekr-diag …`) plus the operational
# tools that need the DB FILE rather than the HTTP API. Those cannot run
# host-side: opening the container's /db/*.db from the host unlinks its
# -wal/-shm and breaks the database for every other process until restart.
# The remaining tools/ scripts drive the API and stay out of the image.
#
# This list is by explicit name, so a new DB-touching tool that is not added
# here is silently absent from the image no matter how often it is rebuilt.
COPY --chown=seekr:seekr diagnostics/ ./diagnostics/
COPY --chown=seekr:seekr tools/__init__.py tools/dedupe_albums.py \
     tools/export_residue.py ./tools/
COPY diagnostics/seekr-diag /usr/local/bin/seekr-diag
RUN sed -i 's/\r$//' /usr/local/bin/seekr-diag \
 && chmod +x /usr/local/bin/seekr-diag

# Environment. SEEKR_DIAG_ROLE gates which seekr-diag commands this image
# offers (see diagnostics/cli.py).
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SEEKR_DB_PATH=/data/seekr.db \
    SEEKR_DIAG_ROLE=server

# Drop privileges before exposing anything network-facing.
USER seekr

# Data volume — survives container recreation.
VOLUME ["/data"]

EXPOSE 8000

# Healthcheck hits the unauthenticated /health route. python, not wget:
# Debian slim ships neither wget nor curl.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1

# tini → serve.py → uvicorn. Single worker because the in-process write lock
# and APScheduler-less BackgroundTasks both assume one process. serve.py runs
# uvicorn on 8000 and, when SEEKR_PUBLIC_PORT is set, on that port too (the
# restricted public listener -- see serve.py and the Caddyfile).
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "serve.py"]
