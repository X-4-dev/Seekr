#!/usr/bin/env bash
#
# autotag-ctl.sh - stop and start the autotag timer's runs.
#
# Usage: sudo autotag-ctl.sh stop <reason-optional>
#             no new timer run starts until `start`; a run in progress
#             finishes normally, so this is safe to issue mid-run. The
#             reason is optional free text shown by `status` and the gate
#        sudo autotag-ctl.sh start
#             undo `stop` and run the gate check straight away (still gated)
#        autotag-ctl.sh status
#             stopped, run in progress, lyrics owed, last run, next check,
#             last gate decision
#
# The stop is a file (AUTOTAG_HOLD_FILE, default /var/lib/autotag/hold), so it
# survives a reboot. It only stops the timer: a manual autotag.sh still runs,
# and unlike `systemctl stop autotag` it never kills a run in progress.

set -euo pipefail

# Same settings file as autotag.sh and autotag-gate.sh, so all three agree.
DEFAULTS_FILE="/etc/default/autotag"
if [[ -r "$DEFAULTS_FILE" ]]; then
    # shellcheck source=/dev/null
    . "$DEFAULTS_FILE"
fi
HOLD_FILE="${AUTOTAG_HOLD_FILE:-/var/lib/autotag/hold}"
LOCK_FILE="${AUTOTAG_LOCK_FILE:-/run/lock/autotag.lock}"
STAMP_FILE="${AUTOTAG_STAMP_FILE:-/var/lib/autotag/last-run}"
LYRICS_WINDOW_FILE="${AUTOTAG_LYRICS_WINDOW_FILE:-/var/lib/autotag/lyrics-window}"
LYRICS_PENDING_FILE="${AUTOTAG_LYRICS_PENDING_FILE:-/var/lib/autotag/lyrics-pending-ids}"
NAVIDROME_PENDING_FILE="${AUTOTAG_NAVIDROME_PENDING_FILE:-/var/lib/autotag/navidrome-pending}"
UNIT="autotag"

usage() { sed -n '3,17p' "$0" | sed 's/^# \?//'; }
need_root() { (( EUID == 0 )) || { echo "needs root - run it with sudo" >&2; exit 1; }; }
running() { [[ -e "$LOCK_FILE" ]] && ! flock -n "$LOCK_FILE" true 2>/dev/null; }
when() { date -d "@$(stat -c %Y -- "$1")" '+%F %T'; }

case "${1:-}" in
    stop)
        need_root
        shift
        install -d -m 0755 "$(dirname -- "$HOLD_FILE")"
        printf '%s by %s: %s\n' "$(date '+%F %T')" "${SUDO_USER:-${USER:-root}}" \
            "${*:-no reason given}" > "$HOLD_FILE"
        if running; then
            echo "Stopped. The run in progress finishes normally; no new run starts until '$0 start'."
        else
            echo "Stopped. No run starts until '$0 start'."
        fi
        ;;
    start)
        need_root
        if [[ -e "$HOLD_FILE" ]]; then
            rm -f -- "$HOLD_FILE"
            echo "Started."
        else
            echo "Was not stopped."
        fi
        # Still gated: this only runs if the threshold or max-wait rule says so.
        systemctl start --no-block "$UNIT.service"
        echo "Gate check started - see: journalctl -u $UNIT -o cat | grep gate | tail -1"
        ;;
    status)
        if [[ -e "$HOLD_FILE" ]]; then
            echo "stopped:   yes, since $(head -n 1 -- "$HOLD_FILE")"
        else
            echo "stopped:   no"
        fi
        if running; then echo "run:       in progress"; else echo "run:       none"; fi
        if [[ -s "$LYRICS_PENDING_FILE" || -e "$LYRICS_WINDOW_FILE" ]]; then
            owed=$(grep -c . -- "$LYRICS_PENDING_FILE" 2>/dev/null || true)
            owed="${owed:-0} item(s)"
            [[ -e "$LYRICS_WINDOW_FILE" ]] && owed+=" + what an unfinished import added"
            echo "lyrics:    OWED ($owed) - imports blocked until a run fetches them"
        else
            echo "lyrics:    nothing owed"
        fi
        if [[ -e "$NAVIDROME_PENDING_FILE" ]]; then
            echo "navidrome: scan owed since $(when "$NAVIDROME_PENDING_FILE") - the next run with -s that gets that far scans it"
        fi
        if [[ -e "$STAMP_FILE" ]]; then
            echo "last run:  started $(when "$STAMP_FILE")"
        else
            echo "last run:  none recorded"
        fi
        if systemctl is-active -q "$UNIT.timer"; then
            echo "timer:     next check $(systemctl show "$UNIT.timer" -p NextElapseUSecRealtime --value)"
        else
            echo "timer:     not active"
        fi
        # Newest first, stopping at the first gate line: a run's own output
        # is thousands of lines, so a fixed -n window missed the gate line
        # of the very run that just finished.
        gate=$(journalctl -u "$UNIT" -o cat --no-pager -r 2>/dev/null |
               grep -m 1 '^autotag-gate:' || true)
        echo "last gate: ${gate:-(none in the journal, or no permission to read it)}"
        ;;
    -h|--help)
        usage
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
