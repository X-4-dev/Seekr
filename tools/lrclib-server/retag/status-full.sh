#!/bin/bash
# Progress report for the lyrics-retag unit (step 8). Read-only. Run as root.
R=/home/debian/beets/retag; F=$R/full; LOG=$F/items.tsv
TOTAL=${TOTAL:-1850402}
echo "unit: $(systemctl is-active lyrics-retag) since $(systemctl show lyrics-retag -p ActiveEnterTimestamp --value)"
grep "===" "$F/run.log" | tail -3
if [[ -s $LOG ]]; then
    awk -F'\t' -v total="$TOTAL" -v now="$(date +%s)" '
    NR == 1 { next }
    {
        n++; st[$2]++
        if ($2 == "failed") { d = $7; sub(/:.*/, "", d); fr[d]++ }
        cmd = ""
        t[n] = $1
    }
    END {
        printf "processed %d of %d (%.1f%%)\n", n, total, 100 * n / total
        for (s in st) printf "  %-12s %d\n", s, st[s]
        for (r in fr) printf "  failed reason %-20s %d\n", r, fr[r]
    }' "$LOG"
    # Rate: items logged in the last 10 and 30 minutes (ISO time in column 1).
    python3 - "$LOG" "$TOTAL" <<'EOF'
import sys, datetime as dt
from collections import deque
path, total = sys.argv[1], int(sys.argv[2])
now = dt.datetime.now(dt.timezone.utc)
n = 0; first = None; last10 = last30 = 0
with open(path, encoding="utf-8", errors="replace") as fh:
    next(fh)
    for line in fh:
        n += 1
        ts = line.split("\t", 1)[0]
        try:
            t = dt.datetime.fromisoformat(ts)
        except ValueError:
            continue
        first = first or t
        age = (now - t).total_seconds()
        if age <= 600: last10 += 1
        if age <= 1800: last30 += 1
rate = last30 / 1800 if last30 else (n / max((now - first).total_seconds(), 1) if first else 0)
print(f"rate: {last10/600:.1f}/s last 10 min, {last30/1800:.1f}/s last 30 min")
if rate > 0 and n:
    left = (total - n) / rate
    print(f"ETA at the 30-min rate: {left/3600:.1f} h -> {(now + dt.timedelta(seconds=left)).strftime('%a %H:%M UTC')}")
EOF
fi
[[ -s $F/error-lyrics.log ]] && echo "tag write errors: $(wc -l < "$F/error-lyrics.log")"
docker logs --since 2m lrclib 2>&1 | sed "s/\[[0-9;]*m//g" | grep -o 'event="http_metrics".*' | tail -1 | grep -oE '(requests_total|responses_5xx|response_latency_p95_ms)=[0-9.]+' | tr '\n' ' '; echo
echo "lrclib: $(docker ps --filter name=lrclib --format '{{.Status}}')  mem $(docker stats --no-stream --format '{{.MemUsage}}' lrclib 2>/dev/null)"
echo "load: $(cut -d' ' -f1-3 /proc/loadavg)  $(free -g | awk '/Mem:/{print "mem avail " $7 " GiB"}')"
iostat -dx md4 5 2 2>/dev/null | awk '/md4/{l=$0} END{print "md4 (5s): " l}'
echo "io caps: retag $(cat /sys/fs/cgroup/system.slice/lyrics-retag.service/io.max 2>/dev/null)  lrclib $(cat /sys/fs/cgroup/lrclib.slice/io.max)"
