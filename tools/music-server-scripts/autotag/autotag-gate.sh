#!/usr/bin/env bash
#
# autotag-gate.sh - decide whether enough upload is waiting to be worth an
#                   autotag.sh run. Meant for systemd's ExecCondition=.
#
# Usage: autotag-gate.sh [-h]
#
# Exit 0 = run autotag now, 1 = skip this tick, 255 = misconfigured (systemd
# marks the unit failed instead of quietly skipping). Settings come from the
# environment - the unit loads them from /etc/default/autotag:
#
#   AUTOTAG_THRESHOLD_GB   run once this many GiB are waiting, not
#                          counting what the last run left behind   (50)
#   AUTOTAG_MAX_WAIT_H     run anyway once a file has waited this many
#                          hours and no run has started for as long;
#                          0 turns the rule off                       (24)
#   AUTOTAG_UPLOAD_DIR     autotag.sh and autotag-ctl.sh read these from
#   AUTOTAG_LOCK_FILE      /etc/default/autotag as well, so the gate, every
#   AUTOTAG_STAMP_FILE     run and the stop command always agree on them
#   AUTOTAG_HOLD_FILE      while this file exists every tick skips;
#                          autotag-ctl.sh stop / start manage it
#   AUTOTAG_LYRICS_RETRY_MIN  while a failed lyrics step blocks imports,
#                          retry once no run has started for this many
#                          minutes, upload or not                     (60)
#   AUTOTAG_LYRICS_WINDOW_FILE, AUTOTAG_LYRICS_PENDING_FILE
#                          autotag.sh's record of the lyrics it owes

set -uo pipefail

THRESHOLD_GB="${AUTOTAG_THRESHOLD_GB:-50}"
MAX_WAIT_H="${AUTOTAG_MAX_WAIT_H:-24}"
UPLOAD_DIR="${AUTOTAG_UPLOAD_DIR:-/mnt/upload/pnpipeline/uploads}"
LOCK_FILE="${AUTOTAG_LOCK_FILE:-/run/lock/autotag.lock}"
STAMP_FILE="${AUTOTAG_STAMP_FILE:-/var/lib/autotag/last-run}"
HOLD_FILE="${AUTOTAG_HOLD_FILE:-/var/lib/autotag/hold}"
LYRICS_RETRY_MIN="${AUTOTAG_LYRICS_RETRY_MIN:-60}"
LYRICS_WINDOW_FILE="${AUTOTAG_LYRICS_WINDOW_FILE:-/var/lib/autotag/lyrics-window}"
LYRICS_PENDING_FILE="${AUTOTAG_LYRICS_PENDING_FILE:-/var/lib/autotag/lyrics-pending-ids}"

case "${1:-}" in
    -h|--help) sed -n '3,27p' "$0" | sed 's/^# \?//'; exit 0 ;;
    '') ;;
    *) echo "unknown argument: $1" >&2; exit 255 ;;
esac

say()  { printf 'autotag-gate: %s\n' "$*"; }
fail() { say "ERROR $*" >&2; exit 255; }
go()   { say "$* - run"; exit 0; }
skip() { say "$* - skip"; exit 1; }

[[ "$THRESHOLD_GB" =~ ^[0-9]+(\.[0-9]+)?$ ]] ||
    fail "AUTOTAG_THRESHOLD_GB must be a number of GiB, got '$THRESHOLD_GB'"
[[ "$MAX_WAIT_H" =~ ^[0-9]+$ ]] ||
    fail "AUTOTAG_MAX_WAIT_H must be whole hours, got '$MAX_WAIT_H'"
# Base 10: bash reads a leading zero as octal, so 08 is an error and 010 is 8.
MAX_WAIT_H=$(( 10#$MAX_WAIT_H ))
[[ "$LYRICS_RETRY_MIN" =~ ^[0-9]+$ ]] ||
    fail "AUTOTAG_LYRICS_RETRY_MIN must be whole minutes, got '$LYRICS_RETRY_MIN'"
LYRICS_RETRY_MIN=$(( 10#$LYRICS_RETRY_MIN ))
[[ -d "$UPLOAD_DIR" ]] || fail "upload directory does not exist: $UPLOAD_DIR"

# First, so a stop reads as the reason even while a run is still going.
if [[ -e "$HOLD_FILE" ]]; then
    skip "stopped since $(head -n 1 -- "$HOLD_FILE") - resume with autotag-ctl.sh start"
fi

# A run started by hand holds the lock too. Starting the service then would
# only have autotag.sh die on the lock and the unit read as failed. flock(1)
# opens without truncating, so this does not disturb the holder.
if [[ -e "$LOCK_FILE" ]] && ! flock -n "$LOCK_FILE" true 2>/dev/null; then
    skip "a run is already in progress"
fi

# One pass: total bytes, file count and the oldest ctime. ctime, not mtime -
# WinSCP keeps the source mtime, so only ctime says when a file arrived here.
# `.pn-ship+...` folders are uploads still in flight; autotag.sh leaves them
# alone, so they must not count towards the threshold either.
# printf %.0f, not print: mawk (Debian's awk) prints a number above 2^31
# through %.6g, so 50 GiB would arrive as 5.36871e+10.
read -r bytes files oldest < <(
    find "$UPLOAD_DIR" -name '.pn-ship+*' -prune -o -type f -printf '%s %C@\n' |
        awk '{ b += $1; n++; t = int($2); if (!m || t < m) m = t }
             END { printf "%.0f %.0f %.0f\n", b, n, m }')
# A number that is not one would be an arithmetic error below, and bash
# exits 1 on those - a silent skip on every tick instead of a failed unit.
[[ "$bytes $files $oldest" =~ ^[0-9]+\ [0-9]+\ [0-9]+$ ]] ||
    fail "could not measure $UPLOAD_DIR: got '$bytes' '$files' '$oldest'"

# The last run's stamp: its mtime is when it started, its content how many
# bytes it left in the upload directory (autotag.sh writes both).
last=0
left=0
if [[ -e "$STAMP_FILE" ]]; then
    last=$(stat -c %Y -- "$STAMP_FILE")
    read -r left < "$STAMP_FILE" || true
    [[ "$left" =~ ^[0-9]+$ ]] || left=0
fi

now=$(date +%s)
gib() { awk -v b="$1" 'BEGIN { printf "%.2f", b / 1024^3 }'; }
age_h=$(( files ? (now - oldest) / 3600 : 0 ))
state="$(gib "$bytes") GiB in $files file(s) waiting"
(( left )) && state+=" ($(gib "$left") GiB of it left by the last run)"
state+=", oldest ${age_h}h (threshold $THRESHOLD_GB GiB, max wait ${MAX_WAIT_H}h)"

# A failed lyrics step blocks every import until a run gets its items
# through, and only a run can find out whether the source is back. So while
# lyrics are owed, a run starts once none has for LYRICS_RETRY_MIN minutes,
# whatever is waiting; it fetches the owed lyrics first and imports only if
# they pass. Until then no other rule may start one: a run can do nothing but
# retry the lyrics, and the uploads that pile up while imports are blocked
# (with no bytes recorded as left, since a blocked run stops before the move)
# would pass the threshold and retry on every tick.
if [[ -s "$LYRICS_PENDING_FILE" || -e "$LYRICS_WINDOW_FILE" ]]; then
    (( now - last >= LYRICS_RETRY_MIN * 60 )) &&
        go "lyrics owed by an earlier run (imports blocked); $state"
    skip "lyrics owed by an earlier run (imports blocked), retried once no run has started for ${LYRICS_RETRY_MIN} min; $state"
fi

(( files )) || skip "$state"

# Only what arrived since the last run counts towards the threshold. What it
# left - a folder still being uploaded, a batch rclone cannot move (a full
# disk, a permission) - would otherwise keep the total over the threshold and
# start a full run on every tick. It still moves with the next batch.
fresh=$(( bytes > left ? bytes - left : 0 ))
awk -v b="$fresh" -v t="$THRESHOLD_GB" 'BEGIN { exit !(b >= t * 1024^3) }' &&
    go "$state"

# The max-wait rule needs both halves. A file rclone can never move (a name
# too long, a permission) stays old for ever; without the last-run check it
# would start a full run on every tick.
if (( MAX_WAIT_H > 0 )); then
    limit=$(( MAX_WAIT_H * 3600 ))
    if (( now - oldest >= limit && now - last >= limit )); then
        since=never
        (( last )) && since="$(( (now - last) / 3600 ))h ago"
        go "$state; last run $since"
    fi
fi

skip "$state"
