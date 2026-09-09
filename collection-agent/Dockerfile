# syntax=docker/dockerfile:1.6
#
# Collection-host image: runs the byte-serving agent AND bundles the `seekr`
# CLI so a scan runs against the mounted collection via
# `docker exec collection-agent seekr scan`. Both point at the same read-only
# /music mount. Build from the REPO ROOT so it can copy the shared root
# pathsafe.py + collection_agent.py + the seekr CLI without duplicating them:
#
#   docker build -f collection-agent/Dockerfile -t seekr-collection-agent .
#
# Debian slim (glibc) to match the Seekr server image and the CLI's tested
# interpreter; every dep ships a manylinux wheel so no compilers are needed.
FROM python:3.12-slim

WORKDIR /app

# Dependencies first so source changes don't invalidate the install layer.
COPY collection-agent/requirements.txt .

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt

# The agent service + the shared modules that MUST be identical on both sides:
# traversal defence, and the collection observer whose output the server parses.
# Copied from the repo root, never hand-copied — the same discipline that keeps
# matching.py honest a few lines below, and the reason the server can trust an
# /inventory payload it did not build itself.
COPY collection_agent.py pathsafe.py collectioninv.py ./
# The seekr CLI is a self-contained single file; put it on PATH so operators can
# `docker exec -it collection-agent seekr scan` (and sync/own/etc.).
#
# BEING REPLACED by seekr-agent below. It stays only until the differential
# (P6) has run: it is the only thing that can produce the reference answer that
# run compares against, so deleting it first destroys the oracle.
COPY seekr /usr/local/bin/seekr
# Its replacement: one HTTP call per command, no matcher, no tag reading, and
# no import from the project it talks to. `docker exec collection-agent
# seekr-agent scan` drives the SERVER-side scan rather than running one here.
COPY collection-agent/seekr-agent /usr/local/bin/seekr-agent
COPY collection-agent/run.sh ./

# Diagnostics suite (`docker exec collection-agent seekr-diag …`) with the
# real matching.py it imports — copied from the repo root, not hand-copied,
# so it can't drift the way the CLI's embedded matcher can.
COPY matching.py ./
COPY diagnostics/ ./diagnostics/
COPY diagnostics/seekr-diag /usr/local/bin/seekr-diag

RUN sed -i 's/\r$//' run.sh /usr/local/bin/seekr /usr/local/bin/seekr-agent /usr/local/bin/seekr-diag \
    && chmod +x run.sh /usr/local/bin/seekr /usr/local/bin/seekr-agent /usr/local/bin/seekr-diag

# Byte-serving agent (proxied by the Seekr server over the tailnet).
EXPOSE 8266

ENV PYTHONUNBUFFERED=1
ENV IN_DOCKER=Yes
# Gates which seekr-diag commands this image offers (see diagnostics/cli.py).
ENV SEEKR_DIAG_ROLE=agent
# The collection mount the agent serves and the CLI scans. Both default here so
# `seekr scan` needs no path argument inside the container.
ENV SEEKR_COLLECTION_ROOT=/music
ENV SEEKR_MUSIC_ROOT=/music
# Bind address for the agent (run.sh reads these; keep the healthcheck in sync).
ENV SEEKR_AGENT_HOST=0.0.0.0
ENV SEEKR_AGENT_PORT=8266
# The incremental-scan signature cache lives under XDG_CACHE_HOME; point it at
# the /data mount so a re-scan stays incremental across container restarts.
ENV XDG_CACHE_HOME=/data

# Readiness = the agent answers /health (which also reports whether /music is
# mounted). Reads the port from the env so a remapped port stays covered.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,sys,urllib.request; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('SEEKR_AGENT_PORT','8266')+'/health').status==200 else 1)"

ENTRYPOINT ["tini", "-g", "--"]
CMD ["/app/run.sh"]
