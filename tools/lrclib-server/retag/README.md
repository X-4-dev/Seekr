# Lyrics re-tag (2026-11-23)

The forced LRCLIB pass over the whole music-server library: synced lyrics where
LRCLIB has them, plain where not, lyrics stripped where it has nothing (the
genius-backfill fills those later). Plan, decisions and results:
`docs/superpowers/handoffs/2026-11-23-lyrics-lrclib-retag-plan.md`.

On the server these live in `/home/debian/beets/retag/` (run and status scripts
root-owned, 0755).

| File | What it is |
|---|---|
| `retag-overlay.yaml` | The pass's lyrics settings, layered with `beet -c` |
| `sample_select.py` | Read-only stratified sample + the "before" snapshot (`sample/before.jsonl`) |
| `sample_check.py` | Library vs file tags after a sample run (USLT/SYLT/source fields) |
| `run-full.sh` | The full run: starts lrclib, holds the autotag lock, `beet lyrics -f -w -t 16`, stops lrclib |
| `status-full.sh` | Read-only progress report (counts, rate, ETA, lrclib metrics, I/O caps) |

Start (as root):

    systemctl reset-failed lyrics-retag 2>/dev/null
    systemd-run --unit=lyrics-retag -p KillSignal=SIGINT -p TimeoutStopSec=900 \
        -p IOSchedulingClass=best-effort -p IOSchedulingPriority=7 \
        -p StandardOutput=append:/home/debian/beets/retag/full/run.log \
        -p StandardError=append:/home/debian/beets/retag/full/run.log \
        --working-directory=/home/debian/beets/retag /home/debian/beets/retag/run-full.sh

Stop with `systemctl kill -s INT lyrics-retag` (or `systemctl stop`: KillSignal is
SIGINT). Items run in album order, not id order: to resume, select the ids not yet
in `full/items.tsv` (plus its `failed` rows) and pass them as id ranges
(`lyrics-gate.py query`).

**I/O caps** (2026-11-23, user: half speed is fine, Navidrome needs the disks). The
mq-deadline scheduler ignores weights and priorities; cgroup `io.max` works:

    systemctl set-property --runtime lyrics-retag.service \
        "IOReadBandwidthMax=/dev/md4 45M" "IOWriteBandwidthMax=/dev/md4 20M" \
        "IOReadIOPSMax=/dev/md4 375" "IOWriteIOPSMax=/dev/md4 100"
    systemctl set-property --runtime lrclib.slice \
        "IOReadBandwidthMax=/dev/md4 21M" "IOReadIOPSMax=/dev/md4 700"

**Memory** (2026-11-23): the box has 16 GB and navidrome.db is 17 GB, so lrclib's DB
pages and the run's file pages pushed Navidrome out of the page cache (requests
timed out). Cap them with **MemoryMax**, never MemoryHigh (that throttles the
process: lrclib searches took 8 s and tracks failed):

    systemctl set-property --runtime lrclib.slice MemoryMax=5G
    systemctl set-property --runtime lyrics-retag.service MemoryMax=1536M

With those, lrclib needed its read cap raised to 40 MB/s / 1300 IOPS for ~13/s.

The lrclib.slice limits outlive the run (until a reboot): clear them afterwards with
`systemctl set-property --runtime lrclib.slice IOReadBandwidthMax= IOReadIOPSMax= MemoryMax=infinity`.
