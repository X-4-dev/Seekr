FROM python:3.14-slim

WORKDIR /app

# Dependencies first so source changes don't invalidate the install layers.
COPY requirements.txt .

# flac + mp3val: decode checks for downloaded audio before import
# (soularr/audio_check.py). ~1 MB together; ffmpeg was measured at +434 MB and
# 35 s per MP3 album, and is deliberately not used.
# rclone + openssh-client: overflow offload (soularr/offload.py) copies units to a
# storage box with rclone and runs offload_helper.sh there over plain ssh.
# libnss-wrapper: ssh exits for a uid with no passwd entry, which is how compose
# runs this image (user: 1000:1000); offload serves one entry through it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini flac mp3val rclone openssh-client libnss-wrapper \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt

COPY soularr/ ./soularr/
# Beets config for the optional import backend ([Import] use_beets). Baked into
# the image here; run.sh seeds it into BEETSDIR (/data/beets) on first boot so it
# persists on the mounted volume and stays operator-editable.
COPY beets/ ./beets/
# The beets plugins config.yaml loads from `pluginpath: [/app/beets/pluginpath]`.
# They live in the seekr repo's tools/beets-plugs/ (shared with the music server's
# beets install), outside this build context, so the build must be given that
# directory as the named context `beets-plugs`:
#   docker build --build-context beets-plugs=../tools/beets-plugs .
# (build_soularr.sh and test-environment/docker-compose.yml both do). Without it
# the COPY fails trying to pull an image called beets-plugs. Listed by name: a
# plugin config.yaml enables must be added here, or beets fails at startup.
COPY --from=beets-plugs \
    discard_weak.py filenametracks.py indexedpaths.py lyrics.py soularr_verdict.py \
    ./beets/pluginpath/
COPY run.sh ./
# `import-missing` is a PATH alias for `python -m soularr.review` — the manual
# needs-review importer — so operators can run `docker exec -it soularr import-missing`.
# `force-import` is the same idea for `python -m soularr.force_import`, which asks
# the DAEMON to import (it must not run beets itself — see soularr/tasks.py).
COPY import-missing /usr/local/bin/import-missing
COPY force-import /usr/local/bin/force-import

RUN sed -i 's/\r$//' run.sh /usr/local/bin/import-missing /usr/local/bin/force-import \
    && chmod +x run.sh /usr/local/bin/import-missing /usr/local/bin/force-import

# API server (metrics + control for Seekr). Served by soularr.api when API_ENABLED
# is true (the default).
EXPOSE 8265

ENV PYTHONUNBUFFERED=1
ENV IN_DOCKER=Yes
# Beets config dir (only used when [Import] use_beets is true). run.sh seeds the
# baked-in /app/beets/config.yaml here on first boot; keep it on the /data mount so
# operator edits and the beets library db persist across container restarts.
ENV BEETSDIR=/data/beets
# Cap glibc per-thread malloc arenas: the import/search threads otherwise
# multiply arenas and the freed-but-retained heap inflates container RSS.
ENV MALLOC_ARENA_MAX=2

# Optional daemon health check (Phase 4.3). In daemon mode Soularr writes
# /data/status.json with a `heartbeat` epoch each poll; this marks the container
# unhealthy if the heartbeat goes stale. Commented out by default because a
# run-once (non-daemon) container never writes status.json and would always read
# as unhealthy. Uncomment when running with DAEMON_MODE=true, and set the staleness
# threshold to ~2x your daemon_poll_interval (default 300s -> 600s here).
# HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
#   CMD python -c "import json,time,sys; d=json.load(open('/data/status.json')); sys.exit(0 if time.time()-d.get('heartbeat',0) < 600 else 1)"

# The version /api/status and Seekr's panel show (status._resolve_version). The
# image has no .git, so without a stamp every container reported "unknown".
# build_soularr.sh and the test environment pass `git describe --always --dirty`.
# Declared last so a new commit only rebuilds this one layer.
ARG SOULARR_VERSION=
ENV SOULARR_VERSION=${SOULARR_VERSION}

ENTRYPOINT ["tini", "-g", "--"]
CMD ["/app/run.sh"]
