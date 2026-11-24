#!/usr/bin/env bash
#
# genius-backfill.sh - the lyrics backfill (lrcmux, then Genius) for the tracks
#                      the import's LRCLIB mirror had nothing for (README.md).
#
# Usage: sudo genius-backfill.sh snapshot [--replace]
#             copy library.db to the snapshot the run works on
#        sudo genius-backfill.sh partition N [--since DATETIME|previous]
#             split the snapshot's tracks without lyrics into N id ranges
#             (beets queries), one per run host; --since: only tracks
#             imported since then (a periodic update)
#        sudo genius-backfill.sh start [QUERY...]
#             start (or resume) the run as the systemd unit genius-backfill;
#             QUERY (from `partition`) limits this host to its part, and is
#             saved with the snapshot it was given for: later starts reuse it
#        sudo genius-backfill.sh stop
#             stop it; it commits what it found first (SIGINT)
#             genius-backfill.sh status
#        sudo genius-backfill.sh export
#             a consistent copy of the snapshot, safe while the run goes on,
#             to take to the music server (README "Running on another server")
#        sudo genius-backfill.sh merge [--snapshot FILE] [--apply]
#             copy what the run found into library.db (dry run without --apply)
#        sudo genius-backfill.sh write
#             write the merged lyrics from library.db to the files' tags
#
# Only `merge --apply` and `write` touch production. Both take the autotag lock,
# so they never run beside an autotag run and no autotag run starts beside
# them: merge holds it for the whole merge (minutes), write for one batch of
# items at a time, so a waiting import gets in between batches.
#
# Settings: /etc/default/genius-backfill, when present, may set GB_USER,
# GB_GROUP, GB_HOME, GB_BEETS_DIR, GB_VENV, GB_PROD_DB and GENIUS_BACKFILL_DIR;
# the defaults are the music server's.

set -euo pipefail

if [[ -r /etc/default/genius-backfill ]]; then
    # shellcheck source=/dev/null
    . /etc/default/genius-backfill
fi
MUSIC_USER="${GB_USER:-debian}"
MUSIC_GROUP="${GB_GROUP:-$MUSIC_USER}"
MUSIC_HOME="${GB_HOME:-/home/$MUSIC_USER}"
BEETS_DIR="${GB_BEETS_DIR:-$MUSIC_HOME/beets}"
VENV="${GB_VENV:-$BEETS_DIR/venv}"
PYTHON="$VENV/bin/python"
BEET="$VENV/bin/beet"
PROD_DB="${GB_PROD_DB:-$BEETS_DIR/library.db}"

WORK="${GENIUS_BACKFILL_DIR:-$BEETS_DIR/genius-backfill}"
SNAPSHOT="$WORK/library-snapshot.db"
OVERLAY="$WORK/overlay.yaml"
RUN_LOG="$WORK/run.log"            # the run's console output
FOUND_LOG="$WORK/genius.tsv"       # the run's item log: one row per track
SKIP_FILE="$WORK/skips-genius.txt" # tracks no source of the run has lyrics for
ERROR_LOG="$WORK/error-lyrics.log"
OWED_FILE="$WORK/write-owed-ids.txt"
WRITE_LOG="$WORK/write.tsv"        # the write step's item log
QUERY_FILE="$WORK/partition"       # this host's beets query, one arg per line
QUERY_SNAPSHOT="$WORK/partition.snapshot"  # which snapshot it was given for
UNIT="genius-backfill"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BACKFILL="$SCRIPT_DIR/backfill.py"

# The autotag settings, for its lock file and its scripts' directory.
if [[ -r /etc/default/autotag ]]; then
    # shellcheck source=/dev/null
    . /etc/default/autotag
fi
AUTOTAG_LOCK="${AUTOTAG_LOCK_FILE:-/run/lock/autotag.lock}"
LYRICS_GATE="${LYRICS_GATE:-/home/debian/import_tracks/scripts/lyrics-gate.py}"

usage() { sed -n '3,34p' "$0" | sed 's/^# \?//'; }
die() { echo "genius-backfill: $*" >&2; exit 1; }
need_root() { (( EUID == 0 )) || die "needs root - run it with sudo"; }
# running - the unit is up, or waiting out RestartSec after a crash
# ("activating", auto-restart): is-active -q is false then, and the unit
# would come back up under a replaced snapshot or after "Not running.".
running() {
    local state
    state="$(systemctl is-active "$UNIT" 2>/dev/null || true)"
    case "$state" in
        active|activating|deactivating|reloading) return 0 ;;
        *) return 1 ;;
    esac
}
# tally LOG - the count of each outcome in an item log (column 2).
tally() {
    awk -F'\t' '$2 != "status" { n[$2]++ } END { for (s in n) printf "  %-12s %d\n", s, n[s] }' \
        "$1" | sort
}
as_music_user() {
    setpriv --reuid="$MUSIC_USER" --regid="$MUSIC_GROUP" --init-groups \
        env HOME="$MUSIC_HOME" "$@"
}
# snapshot_id - which snapshot this is: its .info's checksum (each snapshot
# writes a new one, with the time it was taken), or "none" without one.
snapshot_id() {
    if [[ -f "$SNAPSHOT.info" ]]; then
        md5sum < "$SNAPSHOT.info" | cut -d' ' -f1
    else
        echo none
    fi
}
make_work_dir() {
    install -d -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0755 "$WORK"
}
# take_autotag_lock - hold the autotag lock on fd 8 until it is closed,
# waiting for an autotag run in progress to finish.
take_autotag_lock() {
    exec 8>>"$AUTOTAG_LOCK"
    if ! flock -n 8; then
        echo "An autotag run is in progress - waiting for it to finish ..."
        flock 8
    fi
}
release_autotag_lock() { exec 8>&-; }

cmd_snapshot() {
    need_root
    running && die "the run is active - stop it first"
    make_work_dir
    as_music_user "$PYTHON" "$BACKFILL" snapshot --library "$PROD_DB" \
        --out "$SNAPSHOT" "$@"
}

cmd_start() {
    need_root
    running && die "already running - see: $0 status"
    [[ -f "$SNAPSHOT" ]] || die "no snapshot yet - run: $0 snapshot"
    # This host's partition: given once per snapshot, saved, and reused by
    # every later start, so a resume never widens or shifts it. A new
    # snapshot (a periodic update) takes a new query.
    local query=() saved=() snap saved_snap=""
    snap="$(snapshot_id)"
    [[ -s "$QUERY_FILE" ]] && mapfile -t saved < "$QUERY_FILE"
    [[ -s "$QUERY_SNAPSHOT" ]] && saved_snap="$(cat "$QUERY_SNAPSHOT")"
    if (( $# )); then
        query=("$@")
        if (( ${#saved[@]} )) && [[ "${saved[*]}" != "${query[*]}" ]]; then
            if [[ "$saved_snap" == "$snap" && "$snap" != none ]] ||
                    [[ -z "$saved_snap" ]]; then
                die "this host's partition is '${saved[*]}' ($QUERY_FILE) for this snapshot - delete that file to change it"
            fi
            echo "New snapshot: partition '${saved[*]}' replaced"
        fi
    elif (( ${#saved[@]} )); then
        if [[ "$saved_snap" != "$snap" ]]; then
            die "the snapshot changed since partition '${saved[*]}' was saved - pass this host's query for the new snapshot (from \`partition\`), or delete $QUERY_FILE to ask the whole snapshot"
        fi
        query=("${saved[@]}")
    fi
    if [[ ! -f "$OVERLAY" ]]; then
        # The shipped overlay names the music server's snapshot path; point it
        # at this host's.
        sed "s|^library: .*|library: $SNAPSHOT|" "$SCRIPT_DIR/overlay.yaml" |
            install -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0644 /dev/stdin "$OVERLAY"
        # The query is not saved yet: say it again, or a plain `start` asks
        # the whole snapshot, every other host's part too.
        local again="$0 start"
        (( ${#query[@]} )) && again+="$(printf ' %q' "${query[@]}")"
        die "installed $OVERLAY - choose the exit (README \"Choosing the exit\"), then run: $again"
    fi
    as_music_user "$PYTHON" "$BACKFILL" preflight --overlay "$OVERLAY" \
        --library "$PROD_DB" || die "preflight refused - nothing started"
    local partition=()
    if (( ${#query[@]} )); then
        # Before the run: a query beets cannot parse fails here, not in a
        # unit that restarts every 15 minutes. One SQL count, seconds: `beet
        # ls` held every match in memory (4.2 GB for a 240k-track partition,
        # OOM-killed on the run hosts, 2026-11-24).
        echo "Checking the partition query with beets ..."
        # TZ=UTC as the run: `partition --since` writes added:<UTC time>.
        as_music_user env TZ=UTC "$PYTHON" "$BACKFILL" checkquery \
            --overlay "$OVERLAY" -- "${query[@]}" ||
            die "the query '${query[*]}' was refused - nothing started"
        printf '%s\n' "${query[@]}" |
            install -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0644 /dev/stdin "$QUERY_FILE"
        echo "$snap" |
            install -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0644 /dev/stdin "$QUERY_SNAPSHOT"
        partition=(--missing-only "${query[@]}")
        echo "partition: ${query[*]}"
    fi
    systemctl reset-failed "$UNIT" 2>/dev/null || true
    # Low CPU and idle-class I/O, so imports and players go first. SIGINT as
    # the stop signal: beet lyrics commits its open batch on it. A crash
    # (a source error that escapes, the box rebooting does not count) is
    # restarted after 15 minutes; a finished run exits 0 and stays down.
    # TZ=UTC: beets reads a date query (`added:...`) in local time, and
    # `partition --since` writes it in UTC, whatever this host's zone.
    systemd-run --unit="$UNIT" --uid="$MUSIC_USER" --gid="$MUSIC_GROUP" \
        --setenv=HOME="$MUSIC_HOME" --setenv=TZ=UTC --working-directory="$WORK" \
        -p Nice=10 -p CPUWeight=20 -p IOSchedulingClass=idle \
        -p KillSignal=SIGINT -p TimeoutStopSec=5min \
        -p Restart=on-failure -p RestartSec=15min \
        -p StandardOutput=append:"$RUN_LOG" -p StandardError=append:"$RUN_LOG" \
        "$BEET" -c "$OVERLAY" lyrics \
            --skip-file "$SKIP_FILE" --log-file "$FOUND_LOG" \
            --error-log "$ERROR_LOG" "${partition[@]}"
    echo "Started. Progress: $0 status  (or: tail -f $RUN_LOG | grep -a Progress)"
}

cmd_stop() {
    need_root
    running || { echo "Not running."; return 0; }
    echo "Stopping (it commits what it found first) ..."
    systemctl stop "$UNIT"
    echo "Stopped. '$0 start' resumes where it left off."
}

cmd_status() {
    if running; then
        echo "run:      $(systemctl show -p SubState --value "$UNIT") (active since $(systemctl show -p ActiveEnterTimestamp --value "$UNIT"))"
    else
        local result
        result="$(systemctl show -p Result --value "$UNIT" 2>/dev/null || true)"
        echo "run:      not running${result:+ (last result: $result)}"
    fi
    if [[ -s "$QUERY_FILE" ]]; then
        echo "partition: $(paste -sd ' ' "$QUERY_FILE")"
    fi
    if [[ -f "$SNAPSHOT.info" ]]; then
        echo "snapshot: $(tr -d '\n' < "$SNAPSHOT.info")"
    fi
    if [[ -f "$RUN_LOG" ]]; then
        local progress
        progress="$(grep -a 'Progress:' "$RUN_LOG" | tail -n 1 || true)"
        echo "progress: ${progress:-none logged yet}"
    fi
    if [[ -f "$FOUND_LOG" ]]; then
        echo "outcomes (all runs):"
        tally "$FOUND_LOG"
        # A failed row's detail names each source's problem "<source>: why".
        tail -n 2000 "$FOUND_LOG" | awk -F'\t' '
            $2 == "failed" { n++; if ($7 ~ /(^|; )genius: /) g++; if ($7 ~ /(^|; )lrcmux: /) l++ }
            END { printf "  (last 2000 rows: %d failed; a Genius problem on %d, an lrcmux problem on %d)\n", n, g, l }'

    fi
    if [[ -s "$OWED_FILE" ]]; then
        echo "merged:   $(sort -u "$OWED_FILE" | grep -c .) id(s) owe a tag write - run: $0 write"
    fi
}

cmd_partition() {
    [[ "${1:-}" =~ ^[1-9][0-9]*$ ]] || die "usage: $0 partition N [--since DATETIME|previous]"
    local parts="$1"; shift
    local since=()
    case "${1:-}" in
        "") ;;
        --since) since=(--since "${2:?--since needs a time or 'previous'}") ;;
        *) die "unknown option $1" ;;
    esac
    [[ -f "$SNAPSHOT" ]] || die "no snapshot - run: $0 snapshot"
    local skips=()
    # Tracks a run already found nothing for are not work: leave them out.
    for f in "$SKIP_FILE" "$WORK"/skips-genius-*.txt; do
        [[ -s "$f" ]] && skips+=(--skip-file "$f")
    done
    as_music_user "$PYTHON" "$BACKFILL" partition --snapshot "$SNAPSHOT" \
        --parts "$parts" "${since[@]}" "${skips[@]}"
    echo "On run host n, with this snapshot: sudo genius-backfill.sh start <query n, as printed>"
}

cmd_export() {
    need_root
    [[ -f "$SNAPSHOT" ]] || die "no snapshot here"
    local out
    out="$WORK/export-$(date +%Y%m%d-%H%M%S).db"
    # Only what merge reads (the tracks found, a few MB), in one read
    # transaction: consistent even while the run commits. A single file (no
    # -wal/-shm) to copy.
    as_music_user "$PYTHON" "$BACKFILL" export --snapshot "$SNAPSHOT" \
        --out "$out"
    echo "Copy $out to the music server and run there:"
    echo "  sudo genius-backfill.sh merge --snapshot <copied file> [--apply]"
}

cmd_merge() {
    need_root
    local apply=() report from="$SNAPSHOT"
    while (( $# )); do
        case "$1" in
            --apply) apply=(--apply --ids-out "$OWED_FILE") ;;
            --snapshot) from="${2:?--snapshot needs a file}"; shift ;;
            *) die "unknown option $1" ;;
        esac
        shift
    done
    [[ -f "$from" ]] || die "no snapshot at $from - nothing to merge"
    make_work_dir
    if (( ${#apply[@]} )); then
        take_autotag_lock
        # Committed batches are readable while the run goes on, so a merge
        # does not need it stopped: what it has not committed yet is merged
        # next time.
    fi
    report="$WORK/merge-$(date +%Y%m%d-%H%M%S).tsv"
    as_music_user "$PYTHON" "$BACKFILL" merge --snapshot "$from" \
        --library "$PROD_DB" --report "$report" "${apply[@]}"
    echo "Per-item report: $report"
    [[ ${#apply[@]} -gt 0 ]] && echo "Next: $0 write"
    return 0
}

cmd_write() {
    need_root
    [[ -s "$OWED_FILE" ]] || { echo "Nothing to write: no merged ids."; return 0; }
    [[ -f "$LYRICS_GATE" ]] || die "lyrics-gate.py not found at $LYRICS_GATE (set LYRICS_GATE)"
    local batches batch terms query=() rc=0
    batches="$("$PYTHON" "$LYRICS_GATE" batches "$OWED_FILE")"
    [[ "$batches" =~ ^[1-9][0-9]*$ ]] || die "could not split $OWED_FILE into batches"
    echo "Writing stored lyrics to tags: $(sort -u "$OWED_FILE" | grep -c .) item(s), $batches batch(es), log $WRITE_LOG"
    for (( batch = 0; batch < batches; batch++ )); do
        terms="$("$PYTHON" "$LYRICS_GATE" query --batch "$batch" "$OWED_FILE")"
        mapfile -t query <<< "$terms"
        take_autotag_lock
        # The production config. Every selected item has stored lyrics and the
        # lyrics_write_failed flag, so beet lyrics -w writes them and asks no
        # source. --skip-file '': most of these items are in the production
        # skip file (lrclib had no lyrics for them), which would drop them.
        as_music_user "$BEET" lyrics -w --skip-file '' \
            --log-file "$WRITE_LOG" --error-log "$ERROR_LOG" "${query[@]}" \
            < /dev/null || rc=$?
        release_autotag_lock
        (( rc == 0 )) || die "beet lyrics exited $rc on batch $((batch + 1))/$batches - run '$0 write' again to retry (written items are skipped)"
        echo "  batch $((batch + 1))/$batches done"
    done
    # Ids whose write failed are still flagged: they stay owed for the next
    # `write`; the rest are archived. Under the lock: a `merge --apply`
    # appends to $OWED_FILE while it holds it, and ids appended between the
    # read and the archive would be archived unwritten.
    local left
    left="$(mktemp "$WORK/owed.XXXXXX")"
    take_autotag_lock
    as_music_user "$PYTHON" "$BACKFILL" owed --library "$PROD_DB" "$OWED_FILE" > "$left" ||
        { rm -f -- "$left"; die "could not read which writes are still owed - $OWED_FILE kept"; }
    mv -- "$OWED_FILE" "$WORK/written-ids-$(date +%Y%m%d-%H%M%S).txt"
    if [[ -s "$left" ]]; then
        chown "$MUSIC_USER:$MUSIC_GROUP" "$left"
        mv -- "$left" "$OWED_FILE"
        release_autotag_lock
        echo "Done, but $(grep -c . "$OWED_FILE") write(s) failed (see $ERROR_LOG) - they stay owed; '$0 write' retries them."
    else
        rm -f -- "$left"
        release_autotag_lock
        echo "Done: every merged item's lyrics are in its file's tags."
    fi
    echo "Write outcomes, all write runs (rewritten = written, present = already done):"
    tally "$WRITE_LOG"
}

case "${1:-}" in
    snapshot) shift; cmd_snapshot "$@" ;;
    start)    shift; cmd_start "$@" ;;
    partition) shift; cmd_partition "$@" ;;
    stop)     cmd_stop ;;
    status)   cmd_status ;;
    export)   cmd_export ;;
    merge)    shift; cmd_merge "$@" ;;
    write)    cmd_write ;;
    *)        usage; exit 2 ;;
esac
