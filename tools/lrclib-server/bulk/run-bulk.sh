#!/bin/bash
# Full `beet lyrics` run over every item without lyrics, against the local LRCLIB
# mirror. Rerun to resume: items that got lyrics are no longer selected, and the
# mirror's misses are in skips-lyrics-mirror.txt.
cd /srv/lrclib/bulk || exit 1
echo "=== bulk start $(date -u +%FT%TZ)"
/home/debian/beets/venv/bin/beet -c /srv/lrclib/bulk/overlay.yaml lyrics --threads 16 \
    --skip-file /home/debian/beets/skips-lyrics-mirror.txt
echo "=== bulk end rc=$? $(date -u +%FT%TZ)"
