# syntax=docker/dockerfile:1.6
#
# Collection-host image: runs the byte-serving agent, which serves both file
# BYTES and the collection INVENTORY the server's scan walks. The scan itself
# runs server-side; `seekr-agent` here just drives it. Build from the REPO ROOT
# so it can copy the shared root modules -- pathsafe.py, collectioninv.py and
# matching.py -- without duplicating them:
#
#   docker build -f collection-agent/Dockerfile -t seekr-collection-agent .
#
# Debian slim (glibc) to match the Seekr server image, which matters because
# collectioninv.py and matching.py are the SAME files on both sides; every dep
# ships a manylinux wheel so no compilers are needed.
FROM python:3.14-slim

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
# The operator CLI: one HTTP call per command, no matcher, no tag reading, and
# no import from the project it talks to. `docker exec collection-agent
# seekr-agent scan` drives the SERVER-side scan rather than running one here.
#
# It replaced a 7,314-line `seekr` CLI that shipped in this image and carried
# its own copy of matching.py. Nothing enforced that the copy agreed with the
# server's; it happened to, and one edit either side would have broken it in
# silence. Keep this file a passthrough -- tests/test_seekr_agent.py holds it
# to that, including a line ceiling, because the CLI it replaced reached 7,314
# one reasonable addition at a time.
COPY collection-agent/seekr-agent /usr/local/bin/seekr-agent
COPY collection-agent/run.sh ./

# Diagnostics suite (`docker exec collection-agent seekr-diag …`) with the
# real matching.py it imports — copied from the repo root, not hand-copied,
# so it can't drift the way the CLI's embedded matcher can.
COPY matching.py ./
COPY diagnostics/ ./diagnostics/
COPY diagnostics/seekr-diag /usr/local/bin/seekr-diag

RUN sed -i 's/\r$//' run.sh /usr/local/bin/seekr-agent /usr/local/bin/seekr-diag \
    && chmod +x run.sh /usr/local/bin/seekr-agent /usr/local/bin/seekr-diag

# Byte-serving agent (proxied by the Seekr server over the tailnet).
EXPOSE 8266

ENV PYTHONUNBUFFERED=1
ENV IN_DOCKER=Yes
# Gates which seekr-diag commands this image offers (see diagnostics/cli.py).
ENV SEEKR_DIAG_ROLE=agent
# The collection mount the agent serves. Both spellings default here because
# the diagnostics read either one (diagnostics/checks/doctor.py:_music_root).
ENV SEEKR_COLLECTION_ROOT=/music
ENV SEEKR_MUSIC_ROOT=/music
# Bind address for the agent (run.sh reads these; keep the healthcheck in sync).
ENV SEEKR_AGENT_HOST=0.0.0.0
ENV SEEKR_AGENT_PORT=8266
# No XDG_CACHE_HOME, and no /data volume. This image used to set both for the
# deleted CLI's incremental-scan signature cache; m040 moved that cache into
# the SERVER's database, and the scan runs there now. This container is
# stateless -- its only open() is "rb" -- so there is nothing to persist
# across a restart.

# Readiness = the agent answers /health (which also reports whether /music is
# mounted). Reads the port from the env so a remapped port stays covered.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,sys,urllib.request; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('SEEKR_AGENT_PORT','8266')+'/health').status==200 else 1)"

ENTRYPOINT ["tini", "-g", "--"]
CMD ["/app/run.sh"]
