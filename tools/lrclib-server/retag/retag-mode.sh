#!/bin/bash
# retag-mode.sh - time-share the music server between the lyrics re-tag run and
# Navidrome (2026-11-23). Run as root. All limits are runtime-only (a reboot
# clears them); none of this stops or restarts anything.
#
#   retag-mode.sh day     Navidrome first: cap the memory lrclib and the run may
#                         hold, so navidrome.db (17 GB, > RAM) keeps its page cache.
#   retag-mode.sh night   Server free: lift the memory caps (the run is faster).
#   retag-mode.sh status  Show the limits now in force and who holds the page cache.
#   retag-mode.sh clear   After the run: remove every lrclib.slice limit (they
#                         outlive the run and would slow autotag's lyrics step).
#
# The I/O caps (cgroup io.max) stay the same day and night; see README.md.
# Memory limits are MemoryMax, never MemoryHigh: MemoryHigh throttles the process
# with penalty sleeps (lrclib searches took 8 s and tracks failed, 2026-11-23).
set -euo pipefail

RUN=lyrics-retag.service
LRCLIB=lrclib.slice
DEV=/dev/md4
DAY_LRCLIB_MEM=5G
DAY_RUN_MEM=1536M

io_caps() {
    systemctl set-property --runtime "$LRCLIB" \
        "IOReadBandwidthMax=$DEV 40M" "IOReadIOPSMax=$DEV 1300"
    if systemctl is-active -q "$RUN"; then
        systemctl set-property --runtime "$RUN" \
            "IOReadBandwidthMax=$DEV 45M" "IOWriteBandwidthMax=$DEV 20M" \
            "IOReadIOPSMax=$DEV 375" "IOWriteIOPSMax=$DEV 100"
    fi
}

cg() { echo "/sys/fs/cgroup/$(systemctl show -p ControlGroup --value "$1")"; }

status() {
    local name dir
    for name in "$LRCLIB" "$RUN"; do
        dir=$(cg "$name")
        if [[ -d $dir ]]; then
            printf '%-22s memory.max %-12s io.max %s\n' "$name" \
                "$(cat "$dir/memory.max")" "$(cat "$dir/io.max" 2>/dev/null | tr '\n' ' ')"
        else
            printf '%-22s (not running)\n' "$name"
        fi
    done
    echo "page cache held (file GiB):"
    for dir in "$(cg "$LRCLIB")" "$(cg "$RUN")" /sys/fs/cgroup/system.slice/docker-*.scope; do
        [[ -f $dir/memory.stat ]] || continue
        local n=${dir##*/}
        [[ $n == docker-* ]] && n="$(docker inspect --format '{{.Name}}' "${n:7:12}" 2>/dev/null || echo "$n")"
        awk -v n="$n" '/^file /{ if ($2 > 2^28) printf "  %-30s %.2f\n", n, $2 / 2^30 }' "$dir/memory.stat"
    done
}

case "${1:-}" in
    day)
        io_caps
        systemctl set-property --runtime "$LRCLIB" MemoryHigh=infinity "MemoryMax=$DAY_LRCLIB_MEM"
        systemctl is-active -q "$RUN" &&
            systemctl set-property --runtime "$RUN" MemoryHigh=infinity "MemoryMax=$DAY_RUN_MEM"
        echo "day mode: lrclib MemoryMax $DAY_LRCLIB_MEM, run MemoryMax $DAY_RUN_MEM"
        status ;;
    night)
        io_caps
        systemctl set-property --runtime "$LRCLIB" MemoryHigh=infinity MemoryMax=infinity
        systemctl is-active -q "$RUN" &&
            systemctl set-property --runtime "$RUN" MemoryHigh=infinity MemoryMax=infinity
        echo "night mode: memory caps lifted (I/O caps unchanged)"
        status ;;
    status)
        status ;;
    clear)
        systemctl set-property --runtime "$LRCLIB" IOReadBandwidthMax= IOReadIOPSMax= \
            MemoryHigh=infinity MemoryMax=infinity
        echo "lrclib.slice limits removed"
        status ;;
    *)
        sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
        exit 2 ;;
esac
