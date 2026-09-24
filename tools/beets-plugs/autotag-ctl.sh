#!/usr/bin/env bash
#
# autotag-ctl.sh - pause and resume the autotag timer.
#
# Usage: sudo autotag-ctl.sh hold [reason...]
#             no new timer run starts until released; a run in progress
#             finishes normally, so this is safe to issue mid-run
#        sudo autotag-ctl.sh release
#             lift the hold and run the gate check straight away
#        autotag-ctl.sh status
#             hold, run in progress, last run, next check, last gate decision
#
# The hold is a file (AUTOTAG_HOLD_FILE, default /var/lib/autotag/hold), so it
# survives a reboot. It only stops the timer: a manual autotag.sh still runs.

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
UNIT="autotag"

usage() { sed -n '3,14p' "$0" | sed 's/^# \?//'; }
need_root() { (( EUID == 0 )) || { echo "needs root - run it with sudo" >&2; exit 1; }; }
running() { [[ -e "$LOCK_FILE" ]] && ! flock -n "$LOCK_FILE" true 2>/dev/null; }
when() { date -d "@$(stat -c %Y -- "$1")" '+%F %T'; }

case "${1:-}" in
    hold)
        need_root
        shift
        install -d -m 0755 "$(dirname -- "$HOLD_FILE")"
        printf '%s by %s: %s\n' "$(date '+%F %T')" "${SUDO_USER:-${USER:-root}}" \
            "${*:-no reason given}" > "$HOLD_FILE"
        if running; then
            echo "Held. The run in progress finishes normally; no new run starts until '$0 release'."
        else
            echo "Held. No run starts until '$0 release'."
        fi
        ;;
    release)
        need_root
        if [[ -e "$HOLD_FILE" ]]; then
            rm -f -- "$HOLD_FILE"
            echo "Released."
        else
            echo "Not held."
        fi
        # Still gated: this only runs if the threshold or max-wait rule says so.
        systemctl start --no-block "$UNIT.service"
        echo "Gate check started - see: journalctl -u $UNIT -o cat | grep gate | tail -1"
        ;;
    status)
        if [[ -e "$HOLD_FILE" ]]; then
            echo "hold:      HELD since $(head -n 1 -- "$HOLD_FILE")"
        else
            echo "hold:      not held"
        fi
        if running; then echo "run:       in progress"; else echo "run:       none"; fi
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
