#!/bin/sh
# (Re)create the `lrclib` container with the settings deployed on the music server.
#
#   run-container.sh [IMAGE]    IMAGE defaults to lrclib-rs:<short hash of /srv/lrclib/src>
#
# Replaces a running `lrclib` container: stop the bulk lyrics run first
# (README, "Bulk lyrics run"), or its requests fail while the server restarts.
set -eu

DATA=/srv/lrclib
IMAGE=${1:-lrclib-rs:$(git -C "$DATA/src" rev-parse --short=7 HEAD)}

docker image inspect "$IMAGE" >/dev/null   # fail before removing anything
docker rm -f lrclib 2>/dev/null || true
# 127.0.0.1 only: the server also takes publish/flag writes, which nobody else
# should reach. LRCLIB_MMAP_SIZE: the README says under 75% of RAM; the box has
# 16 GB, and the rest is page cache for the 243 GB database. lrclib.slice
# (/etc/systemd/system, see lrclib.slice here) keeps it out of swap: --memory-swappiness
# is ignored on cgroup v2.
# Small in-process caches (2026-11-23): beets asks each track once, so cached
# answers almost never hit, and the memory is worth more as page cache for the
# database. LRCLIB_CACHE_SIZE is SQLite's per-connection cache (pages served by
# the mmap anyway; default 256 MB x 16 connections); the *_CAPACITY ones are
# patches/0002 (entries; upstream 1M / 1M / 3M grew to 5.9 GB in 2.5 h).
docker run -d --name lrclib --restart unless-stopped \
    --cgroup-parent lrclib.slice \
    -v "$DATA:/data" -p 127.0.0.1:3300:3300 \
    -e LRCLIB_LOG=info,tantivy=warn \
    -e LRCLIB_MMAP_SIZE=8000000000 \
    -e LRCLIB_CACHE_SIZE=-16384 \
    -e LRCLIB_SEARCH_CACHE_CAPACITY=2000 \
    -e LRCLIB_SEARCH_V2_CACHE_CAPACITY=1000 \
    -e LRCLIB_GET_METADATA_CACHE_CAPACITY=5000 \
    "$IMAGE"
echo "started $IMAGE; follow with: docker logs -f lrclib"
