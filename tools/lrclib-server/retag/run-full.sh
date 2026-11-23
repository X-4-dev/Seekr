#!/bin/bash
# Lyrics re-tag 2026-11-23, step 8: the forced LRCLIB pass over the whole library
# (docs/superpowers/handoffs/2026-11-23-lyrics-lrclib-retag-plan.md). Run as root,
# via start-full.sh (a transient systemd unit). Holds the autotag lock for the
# whole run, so no import overlaps it. Stop with `systemctl kill -s INT lyrics-retag`:
# beet commits its open batch and finishes the tag writes in flight.
set -u
R=/home/debian/beets/retag
F=$R/full
BEET=/home/debian/beets/venv/bin/beet
# A handler (not ''): an ignored SIGINT would be inherited by beet.
trap 'echo "=== SIGINT $(date -u +%FT%TZ)"' INT
docker start lrclib >/dev/null
for i in $(seq 90); do
    curl -sf -o /dev/null "http://127.0.0.1:3300/api/search?track_name=test" && break
    sleep 2
done
echo "=== start $(date -u +%FT%TZ) (lrclib ready after ~$((i * 2))s)"
flock -n /run/lock/autotag.lock runuser -u debian -- "$BEET" -c "$R/retag-overlay.yaml" \
    lyrics -f -w -t 16 \
    --skip-file "$R/skips-lyrics-retag.txt" \
    --log-file "$F/items.tsv" \
    --error-log "$F/error-lyrics.log"
rc=$?
echo "=== end rc=$rc $(date -u +%FT%TZ)"
docker stop lrclib >/dev/null
exit $rc
