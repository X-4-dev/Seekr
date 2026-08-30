#!/usr/bin/env bash
#
# Snapshot the IP-rotator's state file so a production run can be reviewed later.
#
# rotator-state.json is this stack's only real telemetry. success_count and
# fail_count are monotonic (they are only ever incremented, in
# manager/state.py:record_probe), so diffing two snapshots yields the exact
# per-endpoint failure rate over the interval between them. The manager's own
# log carries lifecycle, swaps and warnings but NO probe results, so without
# these snapshots a multi-day run leaves almost nothing to review after the
# fact -- you can see that a lane was replaced, never what led up to it.
#
# Reading the file needs no coordination with the manager: save() writes a
# .tmp, fsyncs it and os.replace()s it into position, so a reader sees either
# the whole old file or the whole new one, never a torn one.
#
# Usage:  ./snapshot-state.sh
# Cron:   0 * * * * /opt/seekr/tools/ip-rotator/snapshot-state.sh
#
# Environment:
#   ROTATOR_DIR   compose directory             (default: this script's directory)
#   SNAPSHOT_DIR  where snapshots are written   (default: $ROTATOR_DIR/state/snapshots)
#   RETAIN_DAYS   prune snapshots older than N  (default: 30; 0 disables pruning)

set -euo pipefail

here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
ROTATOR_DIR="${ROTATOR_DIR:-$here}"
SNAPSHOT_DIR="${SNAPSHOT_DIR:-$ROTATOR_DIR/state/snapshots}"
RETAIN_DAYS="${RETAIN_DAYS:-30}"

state_file="$ROTATOR_DIR/state/rotator-state.json"

if [ ! -f "$state_file" ]; then
    echo "snapshot-state: no state file at $state_file" >&2
    exit 1
fi

# The manager writes this as root through a bind mount. A snapshot job running
# as another user would otherwise fail every hour with nothing but a redirected
# cron mail to show for it, so say plainly what is wrong.
if [ ! -r "$state_file" ]; then
    echo "snapshot-state: cannot read $state_file (run as a user that can)" >&2
    exit 1
fi

mkdir -p "$SNAPSHOT_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="$SNAPSHOT_DIR/rotator-state-$stamp.json.gz"

# Write beside the target and move into place, so an interrupted or out-of-disk
# run never leaves a half-written snapshot that later reads as a real one.
gzip -c "$state_file" >"$out.tmp"
mv "$out.tmp" "$out"

# Container health is not in the state file, and "lane ready in state but the
# container is unhealthy" is a real divergence worth being able to see. This is
# best effort: cron's PATH frequently lacks docker, and the job must still
# produce its state snapshot when it does.
if command -v docker >/dev/null 2>&1; then
    containers="$SNAPSHOT_DIR/containers-$stamp.txt"
    if docker ps --filter 'name=ip_rotator-' \
        --format '{{.Names}}\t{{.Status}}' >"$containers.tmp" 2>/dev/null; then
        mv "$containers.tmp" "$containers"
    else
        rm -f "$containers.tmp"
    fi
fi

if [ "$RETAIN_DAYS" -gt 0 ]; then
    find "$SNAPSHOT_DIR" -maxdepth 1 -type f \
        \( -name 'rotator-state-*.json.gz' -o -name 'containers-*.txt' \) \
        -mtime "+$RETAIN_DAYS" -delete
fi

# Silent under cron, informative by hand. Guarded with if/then because a bare
# `[ -t 1 ] && echo` returns non-zero when stdout is not a TTY, which under
# `set -e` would fail the whole run.
if [ -t 1 ]; then
    echo "snapshot-state: wrote $out"
fi
