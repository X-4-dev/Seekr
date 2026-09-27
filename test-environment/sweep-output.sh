#!/usr/bin/env bash
# Delete the finished output of both download stacks, to keep this box's small
# disk from filling during a drive (MP3 albums ~100 MB each, FLAC 300-500 MB;
# two stacks fill the disk in about an hour).
#
#   ./sweep-output.sh              # one sweep
#   ./sweep-output.sh --loop 300   # sweep every 300 s until killed (run it in the background)
#
# Removes entries older than 2 minutes from each stack's completed/, to_review/,
# duplicates/, discarded/ and _orphans/, plus media/music_download/. Nothing
# reads those trees in the test environment unless you are testing PN or review:
# stop the loop first if you are. It NEVER touches slskd_downloads/,
# slskd_incomplete/ or beets_staging/: Soularr imports from them, and deleting
# under a live album fails its import. start-test-env.sh clears those between runs.
# Runs in a Linux container, so long and odd filenames are no problem.
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd -W 2>/dev/null || pwd)"

sweep() {
  local before after
  before=$(df -m . | awk 'NR==2{print $4}')
  MSYS_NO_PATHCONV=1 docker run --rm -v "$HERE/media:/m1" -v "$HERE/media2:/m2" alpine sh -c '
    for d in /m1/completed /m1/to_review /m1/duplicates /m1/discarded /m1/_orphans /m1/music_download \
             /m2/completed /m2/to_review /m2/duplicates /m2/discarded /m2/_orphans; do
      [ -d "$d" ] && find "$d" -mindepth 1 -maxdepth 1 -mmin +2 ! -name .gitkeep -exec rm -rf {} +
    done
    true'
  after=$(df -m . | awk 'NR==2{print $4}')
  echo "$(date +%H:%M:%S) sweep: free ${before} MB -> ${after} MB"
  if [ "$after" -lt 5000 ]; then
    echo "WARNING: under 5 GB free. Stop the stacks (docker compose stop soularr soularr2) or" \
         "restart clean with ./start-test-env.sh, which clears the download trees." >&2
  fi
}

if [ "${1:-}" = "--loop" ]; then
  interval=${2:-300}
  while true; do sweep; sleep "$interval"; done
else
  sweep
fi
