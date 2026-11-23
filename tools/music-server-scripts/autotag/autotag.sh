#!/usr/bin/env bash
#
# autotag.sh - move new music in from the upload directory, genre-tag it,
#              import it into beets, fetch the new tracks' lyrics, then
#              refresh Seekr (and Navidrome, with -s).
#
# Usage: sudo ./autotag.sh [-n] [-q] [-s] [-w N] [-h]
#
#   -n   dry run: write nothing, skip the container scans
#   -q   quiet: print warnings and errors only
#   -s   scan Navidrome at the end of the run (default: skip it)
#   -w N tag scrubber worker count (default: SCRUB_WORKERS in the config)
#   -h   show this help

set -Eeuo pipefail

# --- Configuration --------------------------------------------------------
MUSIC_USER="debian"
MUSIC_HOME="/home/debian"

BEETS_DIR="$MUSIC_HOME/beets"
PYTHON="$BEETS_DIR/venv/bin/python"
BEET="$BEETS_DIR/venv/bin/beet"
WLG="$BEETS_DIR/whatlastgenre/whatlastgenre"

INBOX="/mnt/data/uploaded_music"

# The timer's settings file (systemd/autotag.default next to this script).
# UPLOAD_DIR, LOCK_FILE and STAMP_FILE come from it when it sets them, so a
# manual run, a timer run and autotag-gate.sh can never disagree on them.
DEFAULTS_FILE="/etc/default/autotag"
if [[ -r "$DEFAULTS_FILE" ]]; then
    # shellcheck source=/dev/null
    . "$DEFAULTS_FILE"
fi

# --- Memory cap -----------------------------------------------------------
# A run reads and rewrites every file it imports once. Left alone, those
# pages fill the page cache and push out what Navidrome and the other
# services keep reusing, which then comes back from the HDDs for hours after
# the run. On cgroup v2 page cache is charged to the cgroup that read it, so
# the run re-execs itself in its own scope with MemoryHigh: past it, the
# kernel reclaims the run's own pages first. Everything this script starts
# (setpriv, runuser, timeout, beets) stays in the scope; containers it starts
# or execs into (lrclib, the scans) run in their own cgroups and are not
# capped. Whatever cache the run leaves behind is at most this much.
#
# AUTOTAG_MEMORY_HIGH: a systemd size (8G, 6500M); "" or "infinity" = no cap.
# The scope needs only the box to be booted with systemd, no autotag unit;
# without it the run goes on uncapped (warned). AUTOTAG_IN_SCOPE marks the
# re-exec'd copy, so it does not re-exec again.
MEMORY_HIGH="${AUTOTAG_MEMORY_HIGH-8G}"
SCOPE_NOTE=""
if [[ -z "${AUTOTAG_IN_SCOPE:-}" && -n "$MEMORY_HIGH" && "$MEMORY_HIGH" != infinity ]]; then
    if (( EUID != 0 )); then
        :   # the preflight below refuses the run anyway
    elif [[ ! -d /run/systemd/system ]] || ! command -v systemd-run >/dev/null; then
        SCOPE_NOTE="not booted with systemd - running without the MemoryHigh=$MEMORY_HIGH cap"
    # A probe first: once exec'd, a scope systemd refuses (a bad size, no
    # memory controller) would fail the run instead of falling back.
    elif ! probe_err="$(systemd-run --scope --quiet --collect \
                -p MemoryHigh="$MEMORY_HIGH" -- true 2>&1)"; then
        SCOPE_NOTE="systemd-run refused the MemoryHigh=$MEMORY_HIGH scope (${probe_err//$'\n'/ }) - running without the cap"
    else
        # exec keeps the PID, so `kill <pid>` and Ctrl-C still reach the run.
        # The unit name holds that PID: two starts cannot collide.
        AUTOTAG_IN_SCOPE=1 exec systemd-run --scope --quiet --collect \
            --unit="autotag-run-$$" --description="autotag.sh (manual run)" \
            -p MemoryHigh="$MEMORY_HIGH" \
            -- "$(readlink -f -- "${BASH_SOURCE[0]}")" "$@"
    fi
fi

# memory_report - one summary line on the run's cgroup: its peak, and how long
# its processes stalled waiting for memory (PSI). A cap set too low for beets'
# own memory shows up as a large stall, not as a peak above the cap.
memory_report() {
    local cg dir peak high stall
    cg="$(sed -n 's/^0:://p' /proc/self/cgroup 2>/dev/null)" || return 0
    dir="/sys/fs/cgroup$cg"
    [[ -n "$cg" && -r "$dir/memory.peak" && -r "$dir/memory.high" ]] || return 0
    peak="$(< "$dir/memory.peak")"
    high="$(< "$dir/memory.high")"
    [[ "$high" == max ]] || high="$(hbytes "$high")"
    stall="$(sed -n 's/^some .*total=\([0-9]*\).*/\1/p' "$dir/memory.pressure" 2>/dev/null)"
    say "Memory: peak $(hbytes "$peak"), cap $high, stalled on memory $(( ${stall:-0} / 1000000 ))s (${cg##*/})"
}

LOCK_FILE="${AUTOTAG_LOCK_FILE:-/run/lock/autotag.lock}"

# Rewritten each time a real run gets the lock. autotag-gate.sh reads its
# mtime so the max-wait rule fires at most once per window instead of every
# timer tick, and its content - the bytes this run left in the upload
# directory - so those do not count towards the threshold again.
STAMP_FILE="${AUTOTAG_STAMP_FILE:-/var/lib/autotag/last-run}"

# Set by `autotag-ctl.sh stop`: the timer starts no run while it exists. This
# script only reports it at the end, so a stop issued mid-run shows in the log.
HOLD_FILE="${AUTOTAG_HOLD_FILE:-/var/lib/autotag/hold}"

# Artist folders (top level of the beets library) that this or an earlier run
# imported into and Seekr has not scanned yet, one per line. Seekr scans only
# these instead of walking the whole collection. A run whose scan fails (a
# scan already running, Seekr down) leaves them here for the next run.
SEEKR_PENDING_FILE="${AUTOTAG_SEEKR_PENDING_FILE:-/var/lib/autotag/seekr-pending-dirs}"

# The post-import lyrics step's state (see "Lyrics" below). The window is the
# highest item id and the time, taken just before the import; once the import
# is over, the ids of every item it added are read through it and appended to
# the pending list, and the window goes. The pending list empties only when a
# lyrics step passes. While either file exists, lyrics are owed: the next run
# fetches them first and imports nothing new until they pass.
LYRICS_WINDOW_FILE="${AUTOTAG_LYRICS_WINDOW_FILE:-/var/lib/autotag/lyrics-window}"
LYRICS_PENDING_FILE="${AUTOTAG_LYRICS_PENDING_FILE:-/var/lib/autotag/lyrics-pending-ids}"

# Exists while Navidrome owes a scan: set when an import adds tracks or a
# lyrics catch-up writes to files, removed once a Navidrome scan succeeds. A
# run that stops before its scan (a failed lyrics step, a failed scrub or
# whatlastgenre after a catch-up) leaves it for the next run.
NAVIDROME_PENDING_FILE="${AUTOTAG_NAVIDROME_PENDING_FILE:-/var/lib/autotag/navidrome-pending}"

# 1 = scan Navidrome at the end of the run when it owes one; 0 (the default)
# skips the scan and leaves the debt above for a later run with -s. -s sets it
# for one run.
NAVIDROME_SCAN="${AUTOTAG_NAVIDROME_SCAN:-0}"

# Local upload directory to pull new music from before tagging. Set
# UPLOAD_DIR to "" to skip the move and only process whatever is already
# sitting in $INBOX. rclone deletes each source file only after verifying
# its copy.
#
# --min-age does NOT protect an album mid-upload: WinSCP keeps the source
# mtime, so a file is as old as it was on the PN box. What does protect it is
# the PN ship uploading each album into a hidden `.pn-ship+...` sibling and
# renaming it into place once verified - so that temp must be excluded, or
# rclone moves the finished half of an album out from under the upload.
UPLOAD_DIR="${AUTOTAG_UPLOAD_DIR:-/mnt/upload/pnpipeline/uploads/}"
RCLONE_OPTS=(--transfers 8 --checkers 16 --delete-empty-src-dirs --min-age 5m
             --exclude '.pn-ship+*/**')

# A ship that cannot use that temp (no remote shell, a failed capability
# probe) writes straight into the album's final folder. So an Artist/Album
# folder is also left for the next run while it holds a WinSCP `.filepart`
# (a track in transfer) or any file whose ctime is under this many minutes
# old. ctime, not mtime: it moves on every write and rename, and WinSCP
# cannot preserve it.
SETTLE_MIN="${AUTOTAG_SETTLE_MIN:-10}"

# The directory this script lives in, which stays put no matter what working
# directory cron or systemd hands you.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# Run logs (run-*.log) go next to this script too, not into the caller's
# directory: with $PWD, a `sudo ./autotag.sh` started from /root or a home
# directory chowned that directory to $MUSIC_USER, made it 0775 and pruned
# run-*.log files there.
LOG_DIR="$SCRIPT_DIR"

# Where beets writes its skip log - one file per run, owned by $MUSIC_USER.
# Set it to "$PWD" instead if you really want the caller's current directory.
SKIP_LOG_DIR="$SCRIPT_DIR"

# Tag scrubber that runs between the rclone move and whatlastgenre. Lives
# next to this script by default; set SCRUB_SCRIPT="" to skip the step.
SCRUB_PYTHON="$PYTHON"
SCRUB_SCRIPT="$SCRIPT_DIR/scrub-pn-tag.py"
SCRUB_ARGS=("$INBOX")
SCRUB_WORKERS="${AUTOTAG_SCRUB_WORKERS:-4}"   # files scrubbed in parallel; -w overrides
SCRUB_TIMEOUT=2h
ABORT_ON_SCRUB_FAILURE=1    # 0 = tag and import anyway if the scrub errors

SEEKR_CONTAINER="collection-agent"
NAVIDROME_CONTAINER="navidrome"

# The local lrclib mirror (tools/lrclib-server) stays stopped between runs, so
# its 243 GB database is not read while nobody needs it. The lyrics step
# starts it, waits until search answers 200, and stops it again afterwards.
# A container that was already running (a bulk run, a manual start) is left
# running. The marker file records that autotag started it, so a run that
# was killed before it could stop it gets stopped by the next run. Set
# LRCLIB_CONTAINER="" when beets does not use the mirror.
LRCLIB_CONTAINER="lrclib"
LRCLIB_URL="http://127.0.0.1:3300"     # must match lyrics.lrclib.url in the beets config
LRCLIB_READY_SEC="${AUTOTAG_LRCLIB_READY_SEC:-300}"
LRCLIB_STARTED_FILE="${AUTOTAG_LRCLIB_STARTED_FILE:-/var/lib/autotag/lrclib-started}"

GENRE_LIMIT=5

# Hard ceilings, as a backstop to the socket timeout in the venv's
# sitecustomize.py. A run that blows through these is stuck, not slow.
WLG_TIMEOUT=12h
IMPORT_TIMEOUT=36h
# A stop (`systemctl stop autotag`, or the ceiling above) does not kill the
# import: importguard (tools/beets-plugs/importguard.py) drains it - beets
# stops taking new albums and finishes the ones it already added to the
# library (art, moves, tags), then exits. This is how long it gets before
# SIGKILL. autotag.service's TimeoutStopSec must be longer.
IMPORT_STOP_GRACE=15m
# `beet importcheck --repair` (importguard) before every run, and after an
# import that did not finish: an album a killed import left half-done (rows in
# the library, files still in the inbox) is moved into place, tagged and given
# art before beets resumes over it. What it cannot repair blocks imports.
IMPORTCHECK=1
IMPORTCHECK_TIMEOUT=2h
# Album art. After every import (finished or not, unless a stop is pending),
# `importcheck --repair --since-item` gives the import's albums that ended up
# without a cover a second try with every source: one a source could not serve
# during the import (an outage, a host fastart was skipping) is fetched now.
# 0 = only after an import that did not finish, as before.
ART_PASS="${AUTOTAG_ART_PASS:-1}"
# Also, in that same pass, fetch art for up to this many albums anywhere in the
# library that have none, newest first. An album no source had art for is
# left out for ART_RETRY_DAYS, so each run reaches others. 0 = off.
ART_BACKFILL="${AUTOTAG_ART_BACKFILL:-0}"
ART_RETRY_DAYS="${AUTOTAG_ART_RETRY_DAYS:-7}"

# Lyrics. The import itself fetches none (lyrics.auto: no in the beets
# config): `beet lyrics` fetches them afterwards on LYRICS_THREADS threads,
# for exactly the items the import added. A failed step stops the run before
# Seekr and Navidrome are refreshed, and blocks every later import until a
# run gets the owed items through (lyrics-gate.py says what counts as failed).
# LYRICS_STEP=0 turns all of it off; set lyrics.auto back to yes then.
LYRICS_STEP=1
LYRICS_THREADS=16
LYRICS_TIMEOUT=6h
LYRICS_GATE="$SCRIPT_DIR/lyrics-gate.py"
# Its own skip file, so the items no source had at import stay eligible for
# later passes (an lrcmux or Genius run) that use lyrics.skip_file.
LYRICS_SKIP_FILE="$BEETS_DIR/skips-lyrics-import.txt"
LYRICS_MAX_FAILED_PCT=20    # fail when more than this % of fetched items fail...
LYRICS_MIN_ITEMS=10         # ...judged once at least this many were fetched
LYRICS_MAX_SOURCE_STREAK=5  # fail when one source fails this many items in a row


# The discard_weak beets plugin (tools/beets-plugs/README.md, "Deploying
# discard_weak") moves albums it gives up on out of the inbox, which the inbox
# survey alone would count as imported. Nothing to set here: its `log` and `dest` are read from
# the beets config, so the two can never disagree.

KEEP_LOGS_DAYS=30           # run logs older than this get deleted
FIX_OWNERSHIP=1             # chown the inbox to $MUSIC_USER before tagging
ABORT_ON_TAG_FAILURE=1      # 0 = import anyway if whatlastgenre errors out
PRUNE_EMPTY_DIRS=1          # delete empty folders left behind in the inbox
REMOVE_EMPTY_SKIP_LOG=0     # 0 = keep a skip log per run even when nothing skipped
AUDIO_EXT=(mp3 flac m4a aac ogg opus wma wav aiff aif ape wv mpc)
# --------------------------------------------------------------------------

DRY_RUN=0
QUIET=0

usage() { sed -n '3,14p' "$0" | sed 's/^# \?//'; }

while getopts ':nqsw:h' opt; do
    case "$opt" in
        n) DRY_RUN=1 ;;
        q) QUIET=1 ;;
        s) NAVIDROME_SCAN=1 ;;
        w) SCRUB_WORKERS="$OPTARG" ;;
        h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
shift $((OPTIND - 1))

ts()   { date '+%F %T'; }
say()  { printf '%s  %s\n' "$(ts)" "$*"; }          # prints even under -q
log()  { (( QUIET )) || say "$*"; }
warn() { printf '%s  WARN   %s\n' "$(ts)" "$*" >&2; }
die()  { printf '%s  ERROR  %s\n' "$(ts)" "$*" >&2; exit 1; }

# --- Timing ---------------------------------------------------------------
# $SECONDS is bash's own counter for how long this shell has been alive, so
# the total covers everything from interpreter start to exit.
START_TIME="$(ts)"
TIMINGS=()
METRICS=()

hms() { printf '%02d:%02d:%02d' $(( $1 / 3600 )) $(( $1 % 3600 / 60 )) $(( $1 % 60 )); }

# took <label> <start> - log one step's duration and keep it for the summary.
took() {
    local label="$1" elapsed=$(( SECONDS - $2 ))
    TIMINGS+=("$(printf '%-22s %s' "$label" "$(hms "$elapsed")")")
    log "$label took $(hms "$elapsed")"
}

# --- Metrics --------------------------------------------------------------
# One find pass over the inbox yields all three numbers we care about:
# audio files (tracks), distinct directories holding them (albums) and the
# bytes they occupy. Every figure in the summary is a delta between two of
# these snapshots, so nothing has to be parsed out of rclone or beets output.
# survey [dir] - the inbox unless told otherwise; a missing dir is all zeros.
survey() {
    local dir="${1-$INBOX}" pattern=() ext
    if [[ ! -d "$dir" ]]; then
        echo "0 0 0"
        return 0
    fi
    for ext in "${AUDIO_EXT[@]}"; do
        pattern+=(-iname "*.$ext" -o)
    done
    unset 'pattern[-1]'
    find "$dir" -type f \( "${pattern[@]}" \) -printf '%s\t%h\n' |
        awk -F'\t' '
            { tracks++; bytes += $1; if (!($2 in seen)) { seen[$2]; albums++ } }
            END { printf "%.0f %.0f %.0f\n", tracks, albums, bytes }'
}
# printf %.0f, not print: Debian 12's mawk prints a number above 2^31 through
# %.6g, and "5.36871e+10" bytes is a syntax error in the $(( )) deltas below.

hbytes() { numfmt --to=iec-i --suffix=B --format='%.2f' -- "$1"; }

# metric <label> <tracks> <albums> <bytes>
metric() {
    METRICS+=("$(printf '%-22s %6d track(s)  %5d album(s)  %10s' \
        "$1" "$2" "$3" "$(hbytes "$4")")")
    log "$1: $2 track(s), $3 album(s), $(hbytes "$4")"
}

# Runs on every exit path, including die and the ERR trap, so even an aborted
# run tells you where the time went. Uses say() so -q still gets the summary.
summarise() {
    local row
    if (( ${#METRICS[@]} )); then
        say "Metrics:"
        for row in "${METRICS[@]}"; do say "  $row"; done
    fi
    if (( ${#TIMINGS[@]} )); then
        say "Timings:"
        for row in "${TIMINGS[@]}"; do say "  $row"; done
    fi
    # Only a run that started lrclib stops it here: a run refused by the
    # lock must not stop the mirror under the run that holds it.
    if (( LRCLIB_TOUCHED )); then lrclib_down; fi
    memory_report
    say "Started $START_TIME, finished $(ts), total $(hms "$SECONDS")"
    if [[ -e "$HOLD_FILE" ]]; then
        say "Timer STOPPED since $(head -n 1 -- "$HOLD_FILE" 2>/dev/null) - no new run starts until autotag-ctl.sh start"
    fi
    # Give tee the last lines before we go. Under systemd the unit stops the
    # moment this script exits and SIGTERMs what is left in its cgroup, tee
    # included, which could cut this summary from both the run log and the
    # journal. Bounded, in case a stray child still holds the pipe open.
    if [[ -n "$TEE_PID" ]]; then
        exec >&- 2>&-
        local _
        for _ in {1..50}; do
            kill -0 "$TEE_PID" 2>/dev/null || break
            sleep 0.1
        done
    fi
}
TEE_PID=""
LRCLIB_TOUCHED=0
trap summarise EXIT

on_error() {
    local rc=$? line=${BASH_LINENO[0]}
    warn "aborted at line $line (exit $rc)"
    exit "$rc"
}
trap on_error ERR

# `systemctl stop` SIGTERMs every process of the unit at once. Bash runs this
# only when the step in progress has ended, so a draining import (see
# IMPORT_STOP_GRACE) finishes the albums it added before the run exits.
# During the import (which runs in the background, see IMPORT_PID) it passes
# the stop on to the import - a stop sent to this script alone (Ctrl-C on a
# manual run, `kill <pid>`) reaches beets too - and only takes note: the
# import block logs how beets ended and then calls stop_point.
IN_IMPORT=0
IMPORT_PID=""
STOP_REQUESTED=0
on_stop() {
    STOP_REQUESTED=1
    if (( IN_IMPORT )); then
        [[ -n "$IMPORT_PID" ]] && kill -TERM "$IMPORT_PID" 2>/dev/null
        return 0
    fi
    stop_point
}
stop_point() {
    (( STOP_REQUESTED )) || return 0
    trap - TERM INT
    warn "stop requested - exiting after the step in progress"
    exit 143
}
trap on_stop TERM INT

# --- Preflight ------------------------------------------------------------
(( EUID == 0 )) || die "needs root for runuser and docker - run it with sudo"
id -u "$MUSIC_USER" >/dev/null 2>&1 || die "no such user: $MUSIC_USER"
MUSIC_GROUP="$(id -gn "$MUSIC_USER")"
# For the import: setpriv execs the command as $MUSIC_USER with no process of
# its own in between. runuser stays a parent and, on SIGTERM, SIGKILLs its
# child 2s later ("Session terminated, killing shell... killed", debian:12),
# which would cut the import's drain short.
MUSIC_USER_EXEC=(setpriv --reuid="$MUSIC_USER" --regid="$MUSIC_GROUP" --init-groups
                 env HOME="$MUSIC_HOME" USER="$MUSIC_USER" LOGNAME="$MUSIC_USER")

for exe in "$PYTHON" "$BEET" "$WLG"; do
    [[ -x "$exe" ]] || die "missing or not executable: $exe"
done
if [[ -n "$SCRUB_SCRIPT" ]]; then
    [[ -x "$SCRUB_PYTHON" ]] || die "missing or not executable: $SCRUB_PYTHON"
    [[ -r "$SCRUB_SCRIPT" ]] || die "missing or not readable: $SCRUB_SCRIPT"
fi
[[ -d "$INBOX" ]] || die "inbox does not exist: $INBOX"
command -v docker  >/dev/null || die "docker is not in PATH"
command -v flock   >/dev/null || die "flock is not installed (util-linux)"
command -v numfmt  >/dev/null || die "numfmt is not in PATH (coreutils)"
command -v timeout >/dev/null || die "timeout is not in PATH (coreutils)"
command -v setpriv >/dev/null || die "setpriv is not in PATH (util-linux)"
[[ -z "$UPLOAD_DIR" ]] || command -v rclone >/dev/null ||
    die "rclone is not in PATH"

[[ -d "$SKIP_LOG_DIR" ]] || die "skip log directory does not exist: $SKIP_LOG_DIR"
[[ "$SETTLE_MIN" =~ ^[0-9]+$ ]] ||
    die "AUTOTAG_SETTLE_MIN must be whole minutes, got '$SETTLE_MIN'"
[[ "$NAVIDROME_SCAN" == [01] ]] ||
    die "AUTOTAG_NAVIDROME_SCAN must be 0 or 1, got '$NAVIDROME_SCAN'"
[[ "$SCRUB_WORKERS" =~ ^[1-9][0-9]*$ ]] ||
    die "scrub workers (-w / AUTOTAG_SCRUB_WORKERS) must be at least 1, got '$SCRUB_WORKERS'"
if (( LYRICS_STEP )); then
    [[ -r "$LYRICS_GATE" ]] || die "missing or not readable: $LYRICS_GATE"
    [[ "$LYRICS_THREADS" =~ ^[1-9][0-9]*$ ]] ||
        die "LYRICS_THREADS must be at least 1, got '$LYRICS_THREADS'"
    if [[ -n "$LRCLIB_CONTAINER" ]]; then
        command -v curl >/dev/null || die "curl is not in PATH"
        [[ "$LRCLIB_READY_SEC" =~ ^[1-9][0-9]*$ ]] ||
            die "AUTOTAG_LRCLIB_READY_SEC must be whole seconds, at least 1, got '$LRCLIB_READY_SEC'"
    fi
fi

# One run at a time - two concurrent beets imports will fight over the db.
# Taken before anything below touches a file: a second start used to create
# its own run log and truncate the running job's skipped.log before it died.
exec 9>"$LOCK_FILE"
flock -n 9 || die "another run is already in progress"

# Emptied here; fetch_uploads writes what this run left in the upload
# directory into it. The mtime is when the run started.
if (( ! DRY_RUN )); then
    install -d -m 0755 "$(dirname -- "$STAMP_FILE")"
    : > "$STAMP_FILE"
    STAMP_EPOCH="$(stat -c %Y -- "$STAMP_FILE")"
fi

RUN_STAMP="$(date +%Y%m%d-%H%M%S)"

# Only a missing directory is created: install -d also chowns and chmods one
# that already exists.
[[ -d "$LOG_DIR" ]] || install -d -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0775 "$LOG_DIR"
RUN_LOG="$LOG_DIR/run-$RUN_STAMP.log"
# 9>&-: tee must not inherit the lock fd, or it holds the lock past our exit.
# tee ignores SIGTERM/SIGINT (an ignored signal stays ignored across exec):
# `systemctl stop` signals the whole unit at once, and a tee that died then
# would kill this script with SIGPIPE on its next line, losing the drained
# import's outcome and the summary. tee ends when this script closes the pipe.
exec > >(trap '' TERM INT; exec tee -a "$RUN_LOG" 9>&-) 2>&1
TEE_PID=$!
[[ -z "$SCOPE_NOTE" ]] || warn "$SCOPE_NOTE"

# One skip log per run, created just before the import (below) so a run that
# stops earlier leaves the last import's skips readable.
SKIPPED_LOG="$SKIP_LOG_DIR/skipped.log"

# Run a command as the music user with a sane HOME, so beets, whatlastgenre
# and rclone find their config instead of looking in /root.
as_music_user() { runuser -u "$MUSIC_USER" -- env HOME="$MUSIC_HOME" "$@"; }

# ceiling_warning <rc> <name> <ceiling> - warn, and succeed, when the exit
# code says `timeout -k 30` stopped the step: 124 is its SIGTERM at the
# ceiling, 137 (128 + SIGKILL) the SIGKILL it sends when SIGTERM did not end
# the step within 30s. Any other SIGKILL, the OOM killer's, also reads 137,
# hence the hedge. Fails for every other exit code.
ceiling_warning() {
    case "$1" in
        124) warn "$2 hit the $3 ceiling and was killed" ;;
        137) warn "$2 was SIGKILLed - it ignored SIGTERM at the $3 ceiling, or the OOM killer took it" ;;
        *)   return 1 ;;
    esac
}

fetch_uploads() {
    if [[ -z "$UPLOAD_DIR" ]]; then
        log "No upload directory configured - processing $INBOX as-is"
        return 0
    fi
    local t0=$SECONDS unit
    local args=(move "$UPLOAD_DIR" "$INBOX/" "${RCLONE_OPTS[@]}")
    (( DRY_RUN )) && args+=(--dry-run)

    # rclone reads this as $MUSIC_USER, so it cannot stay mktemp's 0600.
    local held
    held="$(mktemp)"
    chmod 0644 "$held"
    local -a units=()
    while IFS= read -r -d '' unit; do units+=("$unit"); done < <(unsettled_units)
    if (( ${#units[@]} )); then
        log "Leaving ${#units[@]} folder(s) that are still being uploaded for the next run:"
        for unit in "${units[@]}"; do
            log "  $unit"
            rclone_exclude "$unit" >> "$held"
        done
        args+=(--exclude-from "$held")
    fi

    log "Moving uploads from $UPLOAD_DIR ..."
    # An empty upload dir is a no-op and exits 0; a genuine failure only
    # warns, so the run still processes anything already in the inbox.
    as_music_user rclone "${args[@]}" ||
        warn "rclone failed - carrying on with whatever is in $INBOX"
    rm -f -- "$held"
    took "rclone move" "$t0"

    # What this run leaves in the upload directory - folders held back above,
    # files rclone could not move - does not count towards autotag-gate.sh's
    # threshold. Without it, a batch rclone can never move (a full disk, a
    # permission) kept the total over the threshold and started a full run
    # on every tick.
    if (( ! DRY_RUN )); then
        upload_bytes > "$STAMP_FILE"
        touch -d "@$STAMP_EPOCH" -- "$STAMP_FILE"
    fi
}

# upload_bytes - bytes in $UPLOAD_DIR outside `.pn-ship+` temps, counted the
# way autotag-gate.sh counts them.
upload_bytes() {
    find "$UPLOAD_DIR" -name '.pn-ship+*' -prune -o -type f -printf '%s\n' |
        awk '{ b += $1 } END { printf "%.0f\n", b }'
}

# unsettled_units - print, NUL-terminated and relative to $UPLOAD_DIR, each
# Artist/Album folder that still has a `.filepart` or a file changed in the
# last $SETTLE_MIN minutes. Two levels, not the file's own folder, so a
# multi-disc album waits whole instead of moving CD1 without CD2. A file only
# one level down (Artist/track) holds back its Artist folder, one at the top
# level just itself; it ends in / when it names a folder.
unsettled_units() {
    local rel top rest
    find "$UPLOAD_DIR" -mindepth 1 -name '.pn-ship+*' -prune -o -type f \
        \( -name '*.filepart' -o -cmin "-$SETTLE_MIN" \) -printf '%P\0' |
    while IFS= read -r -d '' rel; do
        if [[ "$rel" != */* ]]; then
            printf '%s\0' "$rel"
            continue
        fi
        top="${rel%%/*}"
        rest="${rel#*/}"
        if [[ "$rest" == */* ]]; then
            printf '%s\0' "$top/${rest%%/*}/"
        else
            printf '%s\0' "$top/"
        fi
    done | sort -zu
}

# rclone_exclude <unit> - the rclone filter line for one unsettled_units entry:
# anchored at the transfer root, glob characters escaped, a whole folder when
# it ends in /.
rclone_exclude() {
    local pat
    pat="$(printf '%s' "$1" | sed 's/[][\*?{}]/\\&/g')"
    if [[ "$pat" == */ ]]; then
        printf '/%s**\n' "$pat"
    else
        printf '/%s\n' "$pat"
    fi
}

# Runs after the inbox has been filled and chowned, so the scrubber can
# rewrite tags in place as $MUSIC_USER, and before whatlastgenre touches
# anything. Same timeout / stdin discipline as the other long steps.
scrub_tags() {
    if [[ -z "$SCRUB_SCRIPT" ]]; then
        log "No scrub script configured - skipping"
        return 0
    fi
    local t0=$SECONDS rc=0 args=(--workers "$SCRUB_WORKERS" "${SCRUB_ARGS[@]}")
    (( DRY_RUN )) && args=(--dry-run "${args[@]}")
    log "Scrubbing PN tags ($SCRUB_WORKERS workers) ..."
    as_music_user timeout -k 30 "$SCRUB_TIMEOUT" \
        "$SCRUB_PYTHON" "$SCRUB_SCRIPT" "${args[@]}" < /dev/null || rc=$?
    took "tag scrub" "$t0"
    if (( rc )); then
        ceiling_warning "$rc" scrub-pn-tag "$SCRUB_TIMEOUT" || true
        (( ABORT_ON_SCRUB_FAILURE )) &&
            die "tag scrub failed - nothing tagged or imported, files left in the inbox"
        warn "tag scrub failed - carrying on anyway"
    fi
}

# discard_settings - print "<log>\t<dest>" when the beets config loads and
# enables discard_weak, and nothing when it does not. The defaults are the
# plugin's own: an unset `log` is <beets config dir>/discarded.log, an unset
# `dest` means albums are deleted outright.
discard_settings() {
    as_music_user "$PYTHON" - <<'PY'
import os
import beets

c = beets.config
d = c["discard_weak"]

def get(key, default):
    return d[key].get() if d[key].exists() else default

plugins = c["plugins"].as_str_seq() if c["plugins"].exists() else []
if "discard_weak" in plugins and get("enabled", False):
    log = get("log", "") or os.path.join(c.config_dir(), "discarded.log")
    print("%s\t%s" % (os.path.expanduser(log),
                      os.path.expanduser(get("dest", "") or "")))
PY
}

# beets_max_item_id - the highest item id in the beets library (0 when it is
# empty). Read straight from the database, read-only.
beets_max_item_id() {
    as_music_user "$PYTHON" - <<'PY'
import pathlib
import sqlite3
import beets

db = beets.config["library"].as_filename()
con = sqlite3.connect(pathlib.Path(db).as_uri() + "?mode=ro", uri=True)
print(con.execute("SELECT COALESCE(MAX(id), 0) FROM items").fetchone()[0])
PY
}

# beets_library_dir - the beets `directory`: the root Seekr's agent scans.
beets_library_dir() {
    as_music_user "$PYTHON" - <<'PY'
import os
import beets

print(os.path.abspath(beets.config["directory"].as_filename()))
PY
}

# beets_new_artist_dirs <max id before> <epoch before> - the top-level library
# folder of every item beets added since, one per line, sorted. Read back from
# beets rather than rebuilt from $albumartist, because beets sanitises names
# (`/` -> `_` and so on). Each new or re-imported track gets a new item row,
# so this sees new albums, tracks added to an existing one and replaced
# duplicates. `added` covers the one gap in the id window: items has no
# AUTOINCREMENT, so a replace that deletes the newest row frees its id for
# reuse.
beets_new_artist_dirs() {
    as_music_user "$PYTHON" - "$1" "$2" <<'PY'
import os
import pathlib
import sqlite3
import sys
import beets

since_id, since = int(sys.argv[1]), float(sys.argv[2])
c = beets.config
root = os.path.abspath(c["directory"].as_filename())
con = sqlite3.connect(
    pathlib.Path(c["library"].as_filename()).as_uri() + "?mode=ro", uri=True)
dirs = set()
for (path,) in con.execute(
        "SELECT path FROM items WHERE id > ? OR added >= ?", (since_id, since)):
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    # beets 2.x stores a path inside `directory` relative to it; join leaves
    # an absolute one (an item outside the library) as it is.
    rel = os.path.relpath(os.path.join(root, path), root)
    top = rel.split(os.sep, 1)[0]
    if top in ("", os.curdir, os.pardir) or os.path.isabs(rel) or "\n" in top:
        print("not under %s, not scanned: %s" % (root, path), file=sys.stderr)
        continue
    dirs.add(top)
for d in sorted(dirs):
    print(d)
PY
}

# beets_new_item_ids <max id before> <epoch before> - the id of every item
# beets added since, one per line: the same window as beets_new_artist_dirs.
beets_new_item_ids() {
    as_music_user "$PYTHON" - "$1" "$2" <<'PY'
import pathlib
import sqlite3
import sys
import beets

since_id, since = int(sys.argv[1]), float(sys.argv[2])
con = sqlite3.connect(
    pathlib.Path(beets.config["library"].as_filename()).as_uri() + "?mode=ro",
    uri=True)
for (item_id,) in con.execute(
        "SELECT id FROM items WHERE id > ? OR added >= ? ORDER BY id",
        (since_id, since)):
    print(item_id)
PY
}

# merge_lines <file> <sort option> <lines> - add <lines> to <file>, one per
# line, sorted and deduplicated by `sort <option>`, through a temp file and a
# rename, so a run killed mid-write cannot truncate it.
merge_lines() {
    install -d -m 0755 "$(dirname -- "$1")"
    { [[ -f "$1" ]] && cat -- "$1"
      printf '%s\n' "$3"; } | sed '/^$/d' | sort "$2" > "$1.new"
    mv -f -- "$1.new" "$1"
}

# --- Lyrics ---------------------------------------------------------------
lyrics_owed() { [[ -s "$LYRICS_PENDING_FILE" || -e "$LYRICS_WINDOW_FILE" ]]; }

# lyrics_collect_window [seekr] - turn a window left by an import into item
# ids on the pending list, then drop the window. Dies when beets cannot be
# read, so the window stays for the next run and no item is lost. With
# `seekr`, also queue the artist folders the window's items landed in for
# Seekr: a run killed during its import never got as far as queueing them.
lyrics_collect_window() {
    [[ -e "$LYRICS_WINDOW_FILE" ]] || return 0
    local since_id since ids dirs
    read -r since_id since < "$LYRICS_WINDOW_FILE" || true
    [[ "$since_id" =~ ^[0-9]+$ && "$since" =~ ^[0-9]+$ ]] ||
        die "unreadable lyrics window in $LYRICS_WINDOW_FILE ('$since_id' '$since') - fix or delete it by hand; imports are blocked until then"
    ids="$(beets_new_item_ids "$since_id" "$since")" ||
        die "could not read what beets imported - the lyrics window stays in $LYRICS_WINDOW_FILE and imports are blocked until a run can read it"
    if [[ "${1:-}" == seekr ]]; then
        if dirs="$(beets_new_artist_dirs "$since_id" "$since")"; then
            [[ -z "$dirs" ]] || merge_lines "$SEEKR_PENDING_FILE" -u "$dirs"
        else
            warn "could not read which artist folders that import wrote - run a full Seekr scan by hand"
        fi
    fi
    merge_lines "$LYRICS_PENDING_FILE" -nu "$ids"
    rm -f -- "$LYRICS_WINDOW_FILE"
}

# lyrics_fetch <label> - fetch lyrics for every item on the pending list and
# write them to the files' tags. Returns 1 when the step failed: beet lyrics
# exited non-zero or hit its ceiling, or lyrics-gate.py judged its log a
# failure (too many failed items, or a source failing items in a row). The
# list is emptied only on success. <label> names the step's log,
# $LOG_DIR/lyrics-<run>-<label>.tsv.
lyrics_fetch() {
    [[ -s "$LYRICS_PENDING_FILE" ]] || return 0
    local count rc=0
    count="$(grep -c . -- "$LYRICS_PENDING_FILE" || true)"
    if (( DRY_RUN )); then
        log "[dry run] would fetch lyrics for $count item(s) in $LYRICS_PENDING_FILE"
        return 0
    fi
    # Decided here, not from the helper's output: a helper that crashed
    # prints nothing too, and must not cost the owed ids.
    if ! grep -Eq '^[[:space:]]*[0-9]+[[:space:]]*$' -- "$LYRICS_PENDING_FILE"; then
        warn "no item ids in $LYRICS_PENDING_FILE - nothing to fetch"
        rm -f -- "$LYRICS_PENDING_FILE"
        return 0
    fi
    lrclib_up || return 1
    lyrics_fetch_batches "$1" || rc=$?
    lrclib_down
    return "$rc"
}

# lrclib_up - make sure the lrclib mirror is running and answering search.
# Starts it (and writes the marker) when it is stopped; leaves one that was
# already running alone. Returns 1 when it cannot be started or does not
# answer within LRCLIB_READY_SEC (search answers 500 while its index builds).
lrclib_up() {
    [[ -n "$LRCLIB_CONTAINER" ]] || return 0
    local t0=$SECONDS code deadline
    if [[ "$(docker inspect -f '{{.State.Running}}' "$LRCLIB_CONTAINER" 2>/dev/null || true)" == "true" ]]; then
        [[ -e "$LRCLIB_STARTED_FILE" ]] ||
            log "$LRCLIB_CONTAINER is already running - it stays running after the lyrics step"
    else
        # Marker first: a run killed right after the start still gets its
        # container stopped by the next run.
        install -d -m 0755 "$(dirname -- "$LRCLIB_STARTED_FILE")"
        : > "$LRCLIB_STARTED_FILE"
        LRCLIB_TOUCHED=1
        log "Starting $LRCLIB_CONTAINER for the lyrics step ..."
        if ! docker start "$LRCLIB_CONTAINER" > /dev/null; then
            warn "could not start $LRCLIB_CONTAINER - the ids stay owed"
            return 1
        fi
    fi
    deadline=$(( SECONDS + LRCLIB_READY_SEC ))
    while :; do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
            "$LRCLIB_URL/api/search?q=autotag" || true)"
        [[ "$code" == 200 ]] && break
        if (( SECONDS >= deadline )); then
            warn "$LRCLIB_CONTAINER search did not answer 200 within ${LRCLIB_READY_SEC}s (last: HTTP $code) - the ids stay owed"
            return 1
        fi
        sleep 2
    done
    took "$LRCLIB_CONTAINER start" "$t0"
}

# lrclib_down - stop the lrclib mirror if autotag started it (the marker
# exists). A failed stop keeps the marker, so the next run tries again.
lrclib_down() {
    [[ -n "$LRCLIB_CONTAINER" && -e "$LRCLIB_STARTED_FILE" ]] || return 0
    log "Stopping $LRCLIB_CONTAINER ..."
    if docker stop -t 30 "$LRCLIB_CONTAINER" > /dev/null; then
        rm -f -- "$LRCLIB_STARTED_FILE"
    else
        warn "could not stop $LRCLIB_CONTAINER - the next run tries again"
    fi
}

# lyrics_fetch_batches <label> - the beet lyrics calls and the gate check of
# lyrics_fetch, with lrclib already up. Same return codes.
lyrics_fetch_batches() {
    local count rc=0 t0=$SECONDS query=() terms item_log batches batch
    count="$(grep -c . -- "$LYRICS_PENDING_FILE" || true)"
    # One `beet lyrics` per batch of id ranges (lyrics-gate.py MAX_RANGES):
    # beets turns the query's ORs into one SQL expression, and SQLite
    # refuses one nested deeper than 1000. Usually a single batch.
    if ! batches="$("$PYTHON" "$LYRICS_GATE" batches "$LYRICS_PENDING_FILE")" ||
            ! [[ "$batches" =~ ^[1-9][0-9]*$ ]]; then
        warn "lyrics-gate.py could not read $LYRICS_PENDING_FILE - the ids stay owed"
        return 1
    fi
    item_log="$LOG_DIR/lyrics-$RUN_STAMP-$1.tsv"
    install -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0644 /dev/null "$item_log"
    log "Fetching lyrics for $count item(s) ($LYRICS_THREADS threads, $batches call(s)), log $item_log ..."
    for (( batch = 0; batch < batches; batch++ )); do
        if ! terms="$("$PYTHON" "$LYRICS_GATE" query --batch "$batch" "$LYRICS_PENDING_FILE")" ||
                [[ -z "$terms" ]]; then
            warn "lyrics-gate.py could not build the query from $LYRICS_PENDING_FILE - the ids stay owed"
            return 1
        fi
        mapfile -t query <<< "$terms"
        # -f: lyrics already in an uploaded file are not trusted (stock
        # beets / other taggers put another mix's lyrics on remixes), so the
        # mirror's answer replaces them, and a miss blanks them
        # (lyrics.fallback '') for the lrcmux/Genius backfill to fill.
        # Decided 2026-11-23, docs/superpowers/handoffs/2026-11-23-lyrics-lrclib-retag-plan.md.
        as_music_user timeout -k 30 "$LYRICS_TIMEOUT" "$BEET" lyrics -f -w \
            -t "$LYRICS_THREADS" --skip-file "$LYRICS_SKIP_FILE" \
            --log-file "$item_log" "${query[@]}" < /dev/null || rc=$?
        if (( rc )); then
            took "lyrics ($1)" "$t0"
            ceiling_warning "$rc" "beet lyrics" "$LYRICS_TIMEOUT" ||
                warn "beet lyrics exited $rc"
            return 1
        fi
    done
    took "lyrics ($1)" "$t0"
    rc=0
    "$PYTHON" "$LYRICS_GATE" check \
        --max-failed-pct "$LYRICS_MAX_FAILED_PCT" \
        --min-items "$LYRICS_MIN_ITEMS" \
        --max-source-streak "$LYRICS_MAX_SOURCE_STREAK" \
        "$item_log" || rc=$?
    (( rc == 0 )) || return 1
    rm -f -- "$LYRICS_PENDING_FILE"
}

# lyrics_blocked <what> - die: the lyrics step failed, so <what> did not
# happen, and the owed items block every import until a run gets them through.
lyrics_blocked() {
    die "lyrics step failed - $1. $(grep -c . -- "$LYRICS_PENDING_FILE" 2>/dev/null || true) item(s) stay in $LYRICS_PENDING_FILE and imports are BLOCKED until a run fetches them; fix the source and rerun, or delete that file to give up on them"
}

# pending_after_scan <scan output> - the pending folders to keep after a scan
# that exited 0: the ones it could not read. All of them when the output is
# not a summary, the run stopped early, or the summary's lists were cut short.
pending_after_scan() {
    "$PYTHON" - "$1" "$SEEKR_PENDING_FILE" <<'PY'
import json
import sys

with open(sys.argv[2], encoding="utf-8") as fh:
    pending = [line for line in fh.read().splitlines() if line]
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        summary = json.load(fh)
except (OSError, ValueError):
    summary = None
keep = None
if (isinstance(summary, dict) and not summary.get("cancelled")
        and not summary.get("agent_lost") and not summary.get("dry_run")):
    keep = set()
    degraded = summary.get("degraded") or {}
    counts = summary.get("degraded_counts") or {}
    # stub_refused lists ALBUM folders whose cached signature the scan
    # dropped; their artist folder has to be read again to re-record it.
    for key in ("inventory_failed", "agent_unreachable", "stub_refused"):
        listed = degraded.get(key) or []
        if counts.get(key, len(listed)) > len(listed):
            keep = None
            break
        keep.update(rel.split("/", 1)[0] for rel in listed)
for d in pending:
    if keep is None or d in keep:
        print(d)
PY
}

# write_pending <lines> - replace $SEEKR_PENDING_FILE whole, through a temp
# file and a rename, so a run killed mid-write cannot truncate the queue.
write_pending() {
    printf '%s\n' "$@" > "$SEEKR_PENDING_FILE.new"
    mv -f -- "$SEEKR_PENDING_FILE.new" "$SEEKR_PENDING_FILE"
}

# Seekr's ceiling on one targeted scan's list (main.MAX_SCAN_ARTIST_DIRS).
# A queue past it would be refused on every run and never drain, so it is
# replaced by one full walk instead.
SEEKR_MAX_TARGETED_DIRS=10000

# seekr_scan_pending - scan the artist folders in $SEEKR_PENDING_FILE, and
# only those. Cleared on success apart from folders the scan could not read;
# kept whole on any failure, so the next run retries them.
seekr_scan_pending() {
    [[ -s "$SEEKR_PENDING_FILE" ]] || return 0
    local name lib_dir kept=() gone=0
    # A folder renamed or deleted since it was queued would fail on every
    # run; one the server would refuse (a dotfile, a separator) would fail the
    # whole scan. An EMPTY library directory is an unmounted volume, not a
    # library whose every folder was deleted: checking against it would drop
    # the whole queue.
    if lib_dir="$(beets_library_dir)" && [[ -d "$lib_dir" ]] &&
            [[ -n "$(find "$lib_dir" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]]; then
        while IFS= read -r name; do
            [[ -n "$name" ]] || continue
            if [[ "$name" == .* || "$name" == */* || "$name" == *\\* ||
                  ! -d "$lib_dir/$name" ]]; then
                warn "dropping '$name' from the Seekr scan list - no such folder in $lib_dir"
                gone=$(( gone + 1 ))
                continue
            fi
            kept+=("$name")
        done < "$SEEKR_PENDING_FILE"
        if (( gone )) && (( ! DRY_RUN )); then
            if (( ${#kept[@]} )); then
                write_pending "${kept[@]}"
            else
                rm -f -- "$SEEKR_PENDING_FILE"
                return 0
            fi
        fi
    else
        warn "could not read the beets library directory - not checking the Seekr scan list"
        mapfile -t kept < <(sed '/^$/d' "$SEEKR_PENDING_FILE")
    fi
    if (( DRY_RUN )); then
        log "[dry run] would have Seekr scan ${#kept[@]} artist folder(s): ${kept[*]}"
        return 0
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' "$SEEKR_CONTAINER" 2>/dev/null || true)" != "true" ]]; then
        warn "container '$SEEKR_CONTAINER' is not running - ${#kept[@]} folder(s) left for the next run's Seekr scan"
        return 0
    fi
    local t0=$SECONDS rc=0 out targeted=(--dirs-from -)
    out="$(mktemp)"
    if (( ${#kept[@]} > SEEKR_MAX_TARGETED_DIRS )); then
        warn "${#kept[@]} folders queued, over Seekr's $SEEKR_MAX_TARGETED_DIRS per targeted scan - walking the whole collection instead"
        targeted=()
    else
        log "Scanning ${#kept[@]} artist folder(s) in Seekr:"
        for name in "${kept[@]}"; do log "  $name"; done
    fi
    docker exec -i "$SEEKR_CONTAINER" seekr-agent scan --incremental --workers 8 \
        "${targeted[@]}" < "$SEEKR_PENDING_FILE" > "$out" || rc=$?
    cat -- "$out"
    took "$SEEKR_CONTAINER scan" "$t0"
    if (( rc )); then
        warn "$SEEKR_CONTAINER scan failed (exit $rc) - its folders stay in $SEEKR_PENDING_FILE for the next run"
    else
        local left
        left="$(pending_after_scan "$out")" || left="$(cat -- "$SEEKR_PENDING_FILE")"
        if [[ -n "$left" ]]; then
            write_pending "$left"
            warn "Seekr could not read $(wc -l <<< "$left") folder(s) - kept in $SEEKR_PENDING_FILE for the next run"
        else
            rm -f -- "$SEEKR_PENDING_FILE"
        fi
    fi
    rm -f -- "$out"
}

# navidrome_owe - record that Navidrome owes a scan (not in a dry run).
navidrome_owe() {
    (( DRY_RUN )) && return 0
    install -d -m 0755 "$(dirname -- "$NAVIDROME_PENDING_FILE")"
    : > "$NAVIDROME_PENDING_FILE"
}

# navidrome_scan_pending - scan Navidrome if it owes a scan and -s asked for
# one, and clear the debt only when the scan succeeds.
navidrome_scan_pending() {
    if (( ! NAVIDROME_SCAN )); then
        if [[ -e "$NAVIDROME_PENDING_FILE" ]]; then
            log "Skipping the Navidrome scan (pass -s to run it) - it stays owed in $NAVIDROME_PENDING_FILE"
        else
            log "Skipping the Navidrome scan (pass -s to run it)"
        fi
        return 0
    fi
    if (( DRY_RUN )); then
        log "[dry run] would run: docker exec $NAVIDROME_CONTAINER navidrome scan"
        return 0
    fi
    if [[ ! -e "$NAVIDROME_PENDING_FILE" ]]; then
        log "Nothing new landed in the library - skipping the Navidrome scan"
        return 0
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' "$NAVIDROME_CONTAINER" 2>/dev/null || true)" != "true" ]]; then
        warn "container '$NAVIDROME_CONTAINER' is not running - its scan is left for the next run"
        return 0
    fi
    local t0=$SECONDS
    log "Scanning $NAVIDROME_CONTAINER ..."
    if docker exec "$NAVIDROME_CONTAINER" navidrome scan; then
        rm -f -- "$NAVIDROME_PENDING_FILE"
    else
        warn "$NAVIDROME_CONTAINER scan failed - left for the next run"
    fi
    took "$NAVIDROME_CONTAINER scan" "$t0"
}

scan() {
    local container="$1"; shift
    if (( DRY_RUN )); then
        log "[dry run] would run: docker exec $container $*"
        return 0
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null || true)" != "true" ]]; then
        warn "container '$container' is not running - skipping its scan"
        return 0
    fi
    local t0=$SECONDS
    log "Scanning $container ..."
    docker exec "$container" "$@" || warn "$container scan failed"
    took "$container scan" "$t0"
}

# --- Half-imported albums -------------------------------------------------
# importcheck <when> [since-item] [art|art-pass] - `beet importcheck`
# (importguard): albums a killed import left half-done (rows in the library,
# files still in the inbox) are moved into place, tagged and given art before
# beets resumes over them; with since-item, the files and art of every item
# above it are checked too; with `art` or `art-pass`, ART_BACKFILL more albums
# without art are tried.
# Dies when something cannot be repaired (a file is gone): imports stay
# blocked until a human has looked (`beet importcheck` lists it). `art-pass`
# (after a FINISHED import, nothing half-done to repair) only warns when
# importcheck itself fails or hits its ceiling: art is best-effort, and dying
# there would skip the lyrics step and the Navidrome scan of a good import.
importcheck() {
    (( IMPORTCHECK )) || return 0
    local args=(importcheck) rc=0
    (( DRY_RUN )) || args+=(--repair)
    [[ -n "${2:-}" ]] && args+=(--since-item "$2")
    if [[ "${3:-}" == art* ]] && (( ART_BACKFILL > 0 && ! DRY_RUN )); then
        args+=(--art-backfill "$ART_BACKFILL" --art-retry-days "$ART_RETRY_DAYS")
    fi
    args+=(--inbox "$INBOX")
    log "Checking for albums a stopped import left half-done ($1) ..."
    # setpriv, not runuser (see MUSIC_USER_EXEC): importcheck holds a stop
    # between a file's move and its row's update; runuser would SIGKILL it 2s in.
    timeout -k 30 "$IMPORTCHECK_TIMEOUT" "${MUSIC_USER_EXEC[@]}" "$BEET" "${args[@]}" \
        < /dev/null || rc=$?
    case "$rc" in
        0) ;;
        2)  if (( DRY_RUN )); then
                warn "beet importcheck found problems (dry run: nothing repaired)"
                return 0
            fi
            die "beet importcheck found albums it could not repair (see above) - imports are BLOCKED until they are fixed by hand" ;;
        *)  ceiling_warning "$rc" "beet importcheck" "$IMPORTCHECK_TIMEOUT" || true
            if [[ "${3:-}" == art-pass ]]; then
                warn "beet importcheck's art pass failed (exit $rc); the import itself finished, carrying on"
                return 0
            fi
            die "beet importcheck failed (exit $rc) - is importguard in the beets config's plugins? Imports are BLOCKED until it runs" ;;
    esac
}

# --- Work -----------------------------------------------------------------
(( DRY_RUN )) && log "DRY RUN - no files or libraries will be modified"
log "Run started at $START_TIME"

# A run killed during its lyrics step left lrclib running: stop it now. The
# lyrics step below starts it again if this run fetches any.
if (( ! DRY_RUN )) && [[ -n "$LRCLIB_CONTAINER" && -e "$LRCLIB_STARTED_FILE" ]]; then
    LRCLIB_TOUCHED=1
    lrclib_down
fi

# Albums a killed import left half-done come before anything reads or resumes
# over them. A window left behind names the first item that import could add.
window_since=""
if [[ -e "$LYRICS_WINDOW_FILE" ]]; then
    read -r window_since _ < "$LYRICS_WINDOW_FILE" || true
    [[ "$window_since" =~ ^[0-9]+$ ]] || window_since=""
fi
importcheck "before this run" "$window_since"

# Lyrics an earlier run still owes come first: until they pass, nothing new
# is imported. Their tracks were imported and never shown to Navidrome (the
# run that imported them stopped before its scan), so Navidrome owes a scan.
if (( LYRICS_STEP )) && lyrics_owed; then
    log "Lyrics are owed from an earlier run - fetching them before anything new is imported"
    navidrome_owe
    (( DRY_RUN )) || lyrics_collect_window seekr
    lyrics_fetch catchup ||
        lyrics_blocked "nothing new was imported, Seekr and Navidrome were not refreshed"
fi

# Snapshot 1: what was already sitting in the inbox before we moved anything.
read -r pre_tracks pre_albums pre_bytes < <(survey)

fetch_uploads

# Snapshot 2: post-move. The delta is what rclone actually brought in.
read -r before before_albums before_bytes < <(survey)
metric "moved in" \
    "$(( before - pre_tracks ))" \
    "$(( before_albums - pre_albums ))" \
    "$(( before_bytes - pre_bytes ))"

if (( before == 0 )); then
    log "Nothing to do - no audio files in $INBOX"
    # Folders an earlier run could not get scanned still are.
    seekr_scan_pending
    navidrome_scan_pending
    exit 0
fi
metric "processed" "$before" "$before_albums" "$before_bytes"

if (( FIX_OWNERSHIP && !DRY_RUN )); then
    t0=$SECONDS
    chown -R "$MUSIC_USER":"$MUSIC_GROUP" "$INBOX"
    took "chown inbox" "$t0"
fi

scrub_tags

# timeout runs inside as_music_user so it is the direct parent of the
# process: runuser goes through PAM and does not reliably forward signals.
# -k 30 sends SIGTERM, then SIGKILL 30s later, so beets gets a chance to
# close its database cleanly. stdin is /dev/null so a hidden prompt fails
# immediately instead of waiting out the full ceiling.
log "Tagging genres (max $GENRE_LIMIT tags per album) ..."
t0=$SECONDS
wlg_args=(-v -l "$GENRE_LIMIT")
(( DRY_RUN )) && wlg_args+=(-n)
wlg_ok=1
wlg_rc=0
as_music_user timeout -k 30 "$WLG_TIMEOUT" "$PYTHON" "$WLG" \
    "${wlg_args[@]}" "$INBOX" < /dev/null || { wlg_rc=$?; wlg_ok=0; }
took "genre tagging" "$t0"
if (( ! wlg_ok )); then
    ceiling_warning "$wlg_rc" whatlastgenre "$WLG_TIMEOUT" || true
    (( ABORT_ON_TAG_FAILURE )) &&
        die "whatlastgenre failed - nothing imported, files left in the inbox"
    warn "whatlastgenre failed - importing anyway, genres may be missing"
fi

# What discard_weak does during the import is measured the way the inbox is:
# its log's size and its dest's contents now, compared with after the import.
discard_log=""
discard_dest=""
if discard_conf="$(discard_settings)"; then
    IFS=$'\t' read -r discard_log discard_dest <<< "$discard_conf" || true
else
    warn "could not read discard_weak's settings from the beets config -" \
         "its discards will be counted as imported"
fi
if [[ -n "$discard_log" ]]; then
    discard_offset="$(stat -c %s -- "$discard_log" 2>/dev/null || echo 0)"
    read -r dest_tracks _ dest_bytes < <(survey "$discard_dest")
    log "discard_weak is on - log $discard_log, dest ${discard_dest:-(none: deletes outright)}"
fi

# Where the import's new items start, so Seekr is told exactly which artist
# folders they landed in. Empty when beets cannot be read: then the scan
# falls back to walking the whole collection, as it always used to.
import_epoch="$(date +%s)"
beets_max_id="$(beets_max_item_id)" || beets_max_id=""
[[ "$beets_max_id" =~ ^[0-9]+$ ]] || {
    (( LYRICS_STEP )) &&
        die "could not read the beets library's item ids - nothing imported, since the new items' lyrics could not be tracked"
    warn "could not read the beets library's item ids - Seekr will scan the whole collection"
    beets_max_id=""
}
# Recorded before the import starts, so an import that is killed, or a run
# that dies before its lyrics step, still leaves the items it added owed.
if (( LYRICS_STEP && ! DRY_RUN )); then
    install -d -m 0755 "$(dirname -- "$LYRICS_WINDOW_FILE")"
    printf '%s %s\n' "$beets_max_id" "$import_epoch" > "$LYRICS_WINDOW_FILE.new"
    mv -f -- "$LYRICS_WINDOW_FILE.new" "$LYRICS_WINDOW_FILE"
fi

log "Importing into beets ..."
t0=$SECONDS
# Pre-created and chowned so beets can append to it as $MUSIC_USER even when
# $SKIP_LOG_DIR itself belongs to root.
install -o "$MUSIC_USER" -g "$MUSIC_GROUP" -m 0644 /dev/null "$SKIPPED_LOG"
beet_args=(import --quiet --log "$SKIPPED_LOG")
(( DRY_RUN )) && beet_args+=(--pretend)
# timeout -> setpriv -> beet, nothing else in between: a stop reaches beets
# and beets alone decides how it ends (importguard drains, exit 130), with
# IMPORT_STOP_GRACE before SIGKILL. See MUSIC_USER_EXEC on why not runuser.
beet_rc=0
IN_IMPORT=1
# In the background, waited for below: bash cannot run a trap while a
# foreground child runs, so this is what lets on_stop pass a stop on.
timeout -k "$IMPORT_STOP_GRACE" "$IMPORT_TIMEOUT" "${MUSIC_USER_EXEC[@]}" \
    "$BEET" "${beet_args[@]}" "$INBOX" < /dev/null &
IMPORT_PID=$!
# `wait` also returns (>128) when a trapped signal arrives; the import is
# still running then, so wait again until it has really ended.
while :; do
    wait "$IMPORT_PID" && beet_rc=0 || beet_rc=$?
    kill -0 "$IMPORT_PID" 2>/dev/null || break
done
IMPORT_PID=""
if (( beet_rc == 0 )); then
    import_ok=1
else
    import_ok=0
    case "$beet_rc" in
        130) warn "beets stopped early on request: the albums it had added are complete, the rest stay in the inbox for the next run" ;;
        124) warn "beets hit the $IMPORT_TIMEOUT ceiling and was stopped: what it had not added stays in the inbox" ;;
        137) warn "beets was SIGKILLed - it did not finish within $IMPORT_STOP_GRACE of a stop, or the OOM killer took it" ;;
        *)   warn "beets exited $beet_rc - see $SKIPPED_LOG" ;;
    esac
fi
took "beets import" "$t0"
# Anything but a finished or drained import may have left an album half-done.
# 124 is not proof of a drain: `timeout` reports 124 however beets ended after
# the ceiling (a beets without importguard dies on the SIGTERM), so check.
# Not while a stop is pending: systemd's SIGKILL may be minutes away, and the
# next run starts with the same check (from this import's window) anyway.
# After a finished import it is the art pass (ART_PASS): its albums without a
# cover get every source again, and ART_BACKFILL more from the library.
case "$beet_rc" in
    0|130) (( STOP_REQUESTED || ! ART_PASS )) ||
               importcheck "after the import: art for its albums without any" \
                   "$beets_max_id" art-pass ;;
    *) (( STOP_REQUESTED )) ||
           importcheck "after an import that did not finish" "$beets_max_id" art ;;
esac
IN_IMPORT=0
stop_point

if [[ -s "$SKIPPED_LOG" ]]; then
    log "Skipped entries written to $SKIPPED_LOG"
elif (( REMOVE_EMPTY_SKIP_LOG )); then
    rm -f "$SKIPPED_LOG"
fi

# Snapshot 3: post-import, taken before the empty-dir prune so the album
# count still reflects what beets consumed.
read -r after after_albums after_bytes < <(survey)
imported=$(( before - after ))
imported_albums=$(( before_albums - after_albums ))
imported_bytes=$(( before_bytes - after_bytes ))

# Everything discard_weak moved out also left the inbox, so it comes off the
# imported figures. Albums from its log (one line per album); tracks and
# bytes from what arrived in its dest, which a deletion never reaches.
if [[ -n "$discard_log" && -f "$discard_log" ]]; then
    discard_lines="$(tail -c "+$(( discard_offset + 1 ))" -- "$discard_log")"
    # `spare` / `would-spare` are the path check KEEPING an album: it parks,
    # so it is neither a discard nor a would-discard.
    discarded_albums="$(grep -c -v -E '^(would-|spare )' <<< "$discard_lines" || true)"
    would_albums="$(grep -E '^would-' <<< "$discard_lines" | grep -c -v '^would-spare ' || true)"
    [[ -n "$discard_lines" ]] || discarded_albums=0
    if (( discarded_albums )); then
        read -r dest_tracks_after _ dest_bytes_after < <(survey "$discard_dest")
        discarded=$(( dest_tracks_after - dest_tracks ))
        discarded_bytes=$(( dest_bytes_after - dest_bytes ))
        # Clamped: a dest pruned by hand during the run would go negative.
        (( discarded > 0 )) || discarded=0
        (( discarded_bytes > 0 )) || discarded_bytes=0
        metric "discarded" "$discarded" "$discarded_albums" "$discarded_bytes"
        [[ -n "$discard_dest" ]] ||
            log "  (deleted outright - their tracks are still counted as imported)"
        imported=$(( imported - discarded ))
        imported_albums=$(( imported_albums - discarded_albums ))
        imported_bytes=$(( imported_bytes - discarded_bytes ))
    fi
    spared_albums="$(grep -c -E '^(would-)?spare ' <<< "$discard_lines" || true)"
    if (( discarded_albums || would_albums || spared_albums )); then
        log "discard_weak this run, by verdict (see $discard_log):"
        while read -r count tag; do
            log "  $count  $tag"
        done < <(awk '{ print $1 }' <<< "$discard_lines" | sort | uniq -c)
    fi
    if (( would_albums )); then
        say "discard_weak dry run: would have discarded $would_albums album(s); they are still in $INBOX"
    fi
fi

metric "imported" "$imported" "$imported_albums" "$imported_bytes"
metric "left in inbox" "$after" "$after_albums" "$after_bytes"

if (( PRUNE_EMPTY_DIRS && !DRY_RUN )); then
    find "$INBOX" -mindepth 1 -type d -empty -delete
fi

# Recorded now, before the lyrics step can stop the run, so a later run
# still scans Navidrome for this import.
if (( imported > 0 )); then
    navidrome_owe
fi

# Seekr scans only the artist folders this import wrote, plus any an earlier
# run could not get scanned. It cannot see edits made outside autotag
# (retags, beet modify/move, deletions): run a full
# `seekr-agent scan --incremental` by hand after those.
full_seekr_scan=0
if [[ -n "$beets_max_id" ]]; then
    if new_dirs="$(beets_new_artist_dirs "$beets_max_id" "$import_epoch")"; then
        if [[ -n "$new_dirs" ]] && (( ! DRY_RUN )); then
            merge_lines "$SEEKR_PENDING_FILE" -u "$new_dirs"
        fi
    else
        warn "could not read what beets imported - Seekr will scan the whole collection"
        full_seekr_scan=1
    fi
else
    full_seekr_scan=1
fi

# Lyrics for what this import added, before Seekr and Navidrome read the
# files: they then see the lyrics tags on their first read. A failure stops
# the run here; the Seekr folders above stay queued for the run that passes.
if (( LYRICS_STEP )); then
    (( DRY_RUN )) && log "[dry run] would fetch lyrics for the items this import added"
    (( DRY_RUN )) || lyrics_collect_window
    lyrics_fetch import ||
        lyrics_blocked "Seekr and Navidrome were not refreshed"
fi

if (( full_seekr_scan && (imported > 0 || DRY_RUN) )); then
    scan "$SEEKR_CONTAINER" seekr-agent scan --incremental --workers 8
else
    seekr_scan_pending
fi

navidrome_scan_pending

find "$LOG_DIR" -maxdepth 1 -type f \( -name 'run-*.log' -o -name 'lyrics-*.tsv' \) \
    -mtime "+$KEEP_LOGS_DAYS" -delete

if (( import_ok )); then
    log "Done."
    exit 0
fi
warn "Finished with errors - full output in $RUN_LOG"
exit 1