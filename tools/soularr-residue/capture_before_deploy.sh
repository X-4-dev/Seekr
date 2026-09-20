#!/bin/sh
# Kept in the repo by docs/handoff-2026-09-19-soularr-double-downloads.md.
#
# Capture every perishable piece of evidence on a downloader stack BEFORE
# rebuilding soularr or restarting slskd. Read-only: deletes nothing, writes
# only into its own output directory.
#
#   sudo sh capture_before_deploy.sh
#   sudo sh capture_before_deploy.sh /mnt/data/captures     # custom output dir
#
# Ordered strictly by what dies first, because the three tiers have very
# different lifetimes and two of them are gone the moment you deploy:
#
#   Tier 1  docker logs           destroyed when a container is REPLACED
#                                 (`compose up -d --build` makes a new one).
#                                 The only place slskd's side of the story
#                                 exists -- trace_doubles.sh cannot see it,
#                                 every one of its sections reads soularr's
#                                 own log instead.
#   Tier 2  on-disk residue       destroyed by the FIRST REAPER PASS after
#                                 soularr restarts. Handoff §0: "on this
#                                 stack, on-disk evidence has a lifetime of
#                                 one reaper pass."
#   Tier 3  /data/soularr.log*    volume-backed, survives a rebuild. Captured
#                                 anyway so one directory holds everything.
#
# Run it on EVERY stack before deploying to any of them.

set -u

OUT="${1:-./soularr-capture-$(hostname)-$(date +%Y%m%d-%H%M%S)}"
SOULARR="${SOULARR_CONTAINER:-soularr}"
SLSKD="${SLSKD_CONTAINER:-slskd}"
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
LOGS='cat /data/soularr.log.3 /data/soularr.log.2 /data/soularr.log.1 /data/soularr.log 2>/dev/null'

mkdir -p "$OUT" || exit 1
SUMMARY="$OUT/00-summary.txt"

# Everything the operator reads goes to the summary AND the terminal; the bulk
# captures go to their own files.
say() { echo "$@" | tee -a "$SUMMARY"; }

# A count read out of the running container, or "(unreadable)". NOT a bare
# empty string: every count here is read as "0 means the fix is not deployed",
# and a container name that does not resolve would otherwise print blank and be
# taken for 0 -- reporting a stack as un-patched when it simply was not looked at.
count_in() {
    _c=$(docker exec "$1" grep -c "$2" "$3" 2>/dev/null) || _c=""
    case "$_c" in
        ''|*[!0-9]*) echo "(unreadable)" ;;
        *)           echo "$_c" ;;
    esac
}

# PREFLIGHT. Every section below is a docker exec or docker logs, and each one
# fails SILENTLY into an empty file. A wrong container name would therefore
# produce a full set of zeroes -- a clean bill of health for a stack nobody
# actually read. Refuse to run instead.
missing=""
for c in "$SOULARR" "$SLSKD"; do
    docker inspect "$c" >/dev/null 2>&1 || missing="$missing $c"
done
if [ -n "$missing" ]; then
    echo "ERROR: container(s) not found:$missing" >&2
    echo "Running containers:" >&2
    docker ps --format '  {{.Names}}' >&2
    echo "Set SOULARR_CONTAINER / SLSKD_CONTAINER and re-run, e.g." >&2
    echo "  sudo SLSKD_CONTAINER=slskd-1 sh $0" >&2
    rmdir "$OUT" 2>/dev/null
    exit 1
fi

say "capture_before_deploy.sh"
say "host:    $(hostname)"
say "when:    $(date -u '+%Y-%m-%dT%H:%M:%SZ') (UTC)"
say "out:     $OUT"
say ""

# --------------------------------------------------------------------------- #
say "=== 0. what is actually deployed right now ==="
# Which fixes the RUNNING image carries. A failed `--build` leaves the OLD image
# running (notes: slskd-reenqueue-new-ids), so never assume a commit is live
# because it was merged -- grep the deployed file.
say "soularr container created: $(docker inspect "$SOULARR" --format '{{.Created}}' 2>/dev/null || echo '(not found)')"
say "slskd   container created: $(docker inspect "$SLSKD"   --format '{{.Created}}' 2>/dev/null || echo '(not found)')"
say "startup adoption (0831996):   $(count_in "$SOULARR" _reenqueued_copy       /app/soularr/slskd_ops.py)"
say "mid-run adoption (341a7c7):   $(count_in "$SOULARR" adopt_reenqueued       /app/soularr/slskd_ops.py)"
say "settle fix       (6ce0779):   $(count_in "$SOULARR" files_settle_grace     /app/soularr/monitor.py)"
say "ghost peer charge(8015a10):   $(count_in "$SOULARR" _charge_unaccepted_peer /app/soularr/slskd_ops.py)"
say ""
say "  0 for the settle fix means handoff §11.1 ('Waited Xs for slskd') CANNOT"
say "  return anything yet -- it is a post-deploy check, not a pre-deploy one."
say ""

# --------------------------------------------------------------------------- #
say "=== TIER 1: docker logs -- destroyed by a container replacement ==="
# Both ghost signatures live ONLY here. So does slskd's account of every
# transfer state change, which is what separates "slskd never delivered" from
# "we staged too early" (handoff §10).
for c in "$SLSKD" "$SOULARR"; do
    f="$OUT/10-dockerlog-$c.log"
    if docker logs --timestamps "$c" > "$f" 2>&1; then
        say "captured $c docker log: $(wc -l < "$f") lines, $(du -h "$f" | cut -f1)"
    else
        say "WARNING: could not read docker log for $c"
    fi
done
say ""

SL="$OUT/10-dockerlog-$SLSKD.log"
if [ -s "$SL" ]; then
    say "--- 1a. ghost transfers BITING (the unambiguous tell) ---"
    # A transfer slskd still holds in its Soulseek client but not in its own
    # store. It has no slskd id, never appears in transfers.get_downloads(), and
    # so can be neither seen nor cancelled from Soularr. Every later enqueue of
    # that file is refused, which makes the "whole requested set registered"
    # test permanently unreachable and kills the album. Clears on slskd restart.
    n=$(grep -c "tracked by the Soulseek client but not slskd" "$SL")
    say "count: $n"
    grep "tracked by the Soulseek client but not slskd" "$SL" \
        | cut -c1-260 | tail -40 > "$OUT/11-ghosts-biting.txt"
    grep "tracked by the Soulseek client but not slskd" "$SL" \
        | sed 's/.*transfer for //; s/ is tracked by.*//' \
        | sort | uniq -c | sort -rn | head -20 | tee -a "$SUMMARY"
    say ""

    say "--- 1b. ghost transfers BEING BORN ---"
    # A file cancelled while its slskd ENQUEUE task was still running, so it never
    # left 'Queued, Locally' and slskd's own store never recorded it.
    #
    # IT TAKES BOTH SIGNALS, AND NEITHER ALONE WILL DO.
    #
    #  * "A task was canceled." on its own is badly overloaded: it also appears in
    #    ordinary retry-exhaustion AggregateExceptions ("Read error: Remote
    #    connection closed ... (A task was canceled.)") and in the
    #    Completed, Cancelled marker slskd_ops' REENQUEUE_GRACE handles on a
    #    restart.
    #  * An EnqueueAsync frame on its own is just as bad -- slskd prints it in the
    #    stack trace of ANY failed enqueue. Measured live on a healthy test stack:
    #    115 EnqueueAsync frames against ZERO cancellations. An earlier version of
    #    this script counted the frame alone and would have reported 115 ghosts on
    #    a stack that created none.
    #
    # A ghost is the CONJUNCTION: a TaskCanceledException whose stack reaches
    # EnqueueAsync, i.e. the cancel landed in the enqueue path. Matched by
    # proximity rather than by the exact frame, because the compiler-generated
    # name (DisplayClass44_4 / b__11 on the production stacks, DisplayClass35_4 /
    # b__10 on the test stack) changes between slskd builds.
    #
    # Validated both ways: 0 on a live healthy stack, and 2 / 10 / 24 on the three
    # 2026-09-20 production captures, matching the counts derived by hand.
    say "ghost births (a cancel that landed inside EnqueueAsync): $(awk '
        /A task was canceled\./ { since = 0; armed = 1; next }
        armed { since++; if (since > 4) armed = 0 }
        armed && /EnqueueAsync/ { n++; armed = 0 }
        END { print n + 0 }' "$SL")"
    say "  (bare EnqueueAsync frames, NOT ghosts on their own): $(grep -c 'EnqueueAsync' "$SL")"
    say "  for scale, the overloaded message:"
    say "    'A task was canceled.'      $(grep -c 'A task was canceled\.' "$SL")"
    say "    'The operation was canceled.' $(grep -c 'The operation was canceled\.' "$SL")"
    # The ERR line just above each frame names the file and peer. Ghosts arrive in
    # BATCHES -- up to 12 files of one album at once -- because a mass-cancel races
    # the whole enqueue batch, so an album can be left permanently ungrabbable from
    # that peer, not merely one track short.
    # Same conjunction, keeping the ERR line that names the file and peer. Note
    # the TWO arming rules: the "Download of ... failed:" line is the only one
    # that may set `buf`, because the TaskCanceledException line immediately below
    # it ALSO says "A task was canceled." and a single rule would overwrite the
    # ERR line with it -- leaving every birth correctly counted but unattributable
    # to a file or a peer.
    awk '/Download of .* failed: A task was canceled\./ { buf = $0; since = 0; armed = 1; next }
         /A task was canceled\./                        { since = 0; armed = 1; next }
         armed { since++; if (since > 4) armed = 0 }
         armed && /EnqueueAsync/ { if (buf != "") { print buf; print "    " $0 }; armed = 0 }' \
        "$SL" | cut -c1-260 > "$OUT/12-ghosts-born.txt"
    # Ghosts arrive in BATCHES -- 12 files of one album from one peer on
    # downloader3 -- because a mass cancel races a whole enqueue, so an album can
    # be left permanently ungrabbable from that peer rather than one track short.
    sed -n 's/.*Download of .* from \(user \)\?\([^ ]*\) failed: A task was canceled.*/\2/p' \
        "$OUT/12-ghosts-born.txt" | sort | uniq -c | sort -rn | head -20 | tee -a "$SUMMARY"
    say ""

    say "--- 1c. transfers left without a terminal state ---"
    # Last-seen state per file. Anything ending 'Queued, Locally' or
    # 'Initializing' with no later transition is a candidate stuck transfer.
    # Expect some noise at the tail of the log (a cancel sweep in progress when
    # the capture ran); judge by the TIMESTAMP, not by presence alone.
    grep -oE "\[DOWNLOAD\] \[[^]]+\] [^=]+=> .*" "$SL" \
        | sed 's/\[DOWNLOAD\] \[//; s/\] /\t/' \
        > "$OUT/13-transfer-states.txt"
    say "wrote per-transition list: $(wc -l < "$OUT/13-transfer-states.txt") lines"
    say ""
fi

# --------------------------------------------------------------------------- #
say "=== TIER 2: on-disk residue -- destroyed by the first reaper pass ==="
# The single most likely payoff. Handoff §11.3 calls H4 (two albums sharing one
# local folder) the most valuable remaining work, and it is the only hypothesis
# that explains PARTLY-suffixed folders -- but the original sample was two
# folders whose timestamps are long gone. Fresh traffic means fresh partly-
# suffixed folders, which is the evidence H4 has never had.
if [ -f "$HERE/residue_survey.py" ]; then
    if docker exec -i "$SOULARR" python3 - < "$HERE/residue_survey.py" \
        > "$OUT/20-residue-survey.txt" 2>&1; then
        say "wrote residue survey: $OUT/20-residue-survey.txt"
        sed -n '1,40p' "$OUT/20-residue-survey.txt" | tee -a "$SUMMARY"
    else
        say "WARNING: residue_survey.py failed -- see $OUT/20-residue-survey.txt"
    fi
else
    say "WARNING: residue_survey.py not found beside this script ($HERE)"
fi
say ""

# --------------------------------------------------------------------------- #
say "=== TIER 3: soularr's own log -- volume-backed, survives a rebuild ==="
docker exec "$SOULARR" sh -c "$LOGS" > "$OUT/30-soularr.log" 2>/dev/null
say "captured /data/soularr.log*: $(wc -l < "$OUT/30-soularr.log") lines"
say "first line: $(head -1 "$OUT/30-soularr.log" | cut -c1-160)"
say "last  line: $(tail -1 "$OUT/30-soularr.log" | cut -c1-160)"
say ""

say "--- 3a. enqueue stalls, grouped by peer and shortfall ---"
# The DURABLE ghost indicator: unlike the slskd-side signatures above, this one
# is volume-backed and survives a rebuild. Repeats with the SAME peer and the
# SAME shortfall are albums dying the way the Benny Golson box set did -- the
# registration target is unreachable, so every retry stalls identically.
grep -o "Only [0-9]* of [0-9]* enqueued file(s) for [^ ]*" "$OUT/30-soularr.log" \
    | sort | uniq -c | sort -rn | head -20 | tee -a "$SUMMARY"
say "total stalls: $(grep -c 'registered in slskd before registration stalled' "$OUT/30-soularr.log")"
say ""

say "--- 3b. staging rollbacks (H2 baseline for handoff §11.2) ---"
# Capture the PRE-fix count. After the settle fix is deployed this should go
# quiet; whatever remains is the OTHER cause (slskd reported a transfer it never
# finished moving), which §10 says only the incomplete-dir clause distinguishes.
say "Rolling back / Completeness check failed: $(grep -cE 'Rolling back|Completeness check failed' "$OUT/30-soularr.log")"
grep -E "Rolling back|Completeness check failed|Source file missing at import" \
    "$OUT/30-soularr.log" | cut -c1-260 > "$OUT/31-rollbacks.txt"
say ""

say "--- 3c. cancels that did not take (H3) ---"
# Was 0 on both stacks across the whole available window, which is why §11.4
# says not to spend time here until it fires. More traffic is the only thing
# that could ever move it. ANY hit means an album was abandoned while its
# transfer was still live.
say "Failed to cancel download: $(grep -c 'Failed to cancel download' "$OUT/30-soularr.log")"
grep -E "Failed to cancel download" "$OUT/30-soularr.log" | cut -c1-260 > "$OUT/32-failed-cancels.txt"
say ""

say "--- 3d. what had residue before the reaper took it ---"
# The grep that is easiest to get wrong (handoff §10): the download-dir salvage
# logs through the FORCE-IMPORT vocabulary. "Reaper: offering the unowned staged
# album" covers .staging ONLY, and using it reports zero on a stack that cleared
# plenty.
grep -E "stripped slskd's ticks suffix|Force import: (imported|quarantined)" \
    "$OUT/30-soularr.log" | cut -c1-260 > "$OUT/33-reaper-salvage.txt"
say "reaper salvage lines: $(wc -l < "$OUT/33-reaper-salvage.txt")"
say ""

say "--- 3e. albums given up on ---"
# An album denylisted after repeated enqueue stalls was given up on for a fault
# that was NOT the peer's. These are the ones worth re-adding to the wanted list
# after the deploy.
grep -E "Adding album to denylist|gave up after|All candidates exhausted" \
    "$OUT/30-soularr.log" | cut -c1-260 > "$OUT/34-given-up.txt"
say "give-up lines: $(wc -l < "$OUT/34-given-up.txt")"
say ""

# --------------------------------------------------------------------------- #
say "=== done ==="
say "Everything is in: $OUT"
say ""
say "It is now safe to rebuild soularr and restart slskd."
say ""
say "Read these first:"
say "  00-summary.txt           this run"
say "  11-ghosts-biting.txt     any hit = an album that can never be grabbed"
say "                           from that peer until slskd restarts"
say "  20-residue-survey.txt    PARTLY-suffixed folders are H4 evidence"
say "  34-given-up.txt          albums to re-add to the wanted list"
say ""
say "Caveats when reading the results:"
say "  * No ticks-suffixed files does NOT prove no collisions -- the reaper"
say "    strips suffixes, so 'created and stripped' looks like 'never created'."
say "  * completeness_audit.py cannot tell the settle race from 'slskd never"
say "    delivered'; only the incomplete-dir check does, and it is not deployed"
say "    until the settle fix is (see section 0)."
