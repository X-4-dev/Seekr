#!/bin/sh
# Download an LRCLIB database dump, resuming until the file is complete.
#
#   download-dump.sh [KEY] [DIR]     KEY defaults to the newest dump; DIR to /srv/lrclib
#   DRY_RUN=1 download-dump.sh       print the dump it would fetch, and its size, then stop
#
# A stalled transfer (under 100 KB/s for 60 s) is aborted and resumed with `-C -`.
# Do NOT use curl's own --retry for this: on a retry it starts again from byte 0
# (seen 2026-10-06: the file went 2.7 GB -> 0.3 GB), throwing away what it had.
set -eu

LIST=https://lrclib-db-dumps.bu3nnyut4y9jfkdg.workers.dev
FILES=https://db-dumps.lrclib.net
DIR=${2:-/srv/lrclib}

listing=$(curl -fsS "$LIST")
pick() {
    printf '%s' "$listing" | python3 -c '
import json, sys
objs = json.load(sys.stdin)["objects"]
key = sys.argv[1] or max(objs, key=lambda o: o["uploaded"])["key"]
obj = next((o for o in objs if o["key"] == key), None)
if obj is None:
    sys.exit(f"no dump {key!r} in the list: " + ", ".join(o["key"] for o in objs))
print(obj["key"], obj["size"], obj["uploaded"])
' "${1:-}"
}
found=$(pick "${1:-}")   # an assignment, so set -e stops on a bad KEY
set -- $found
KEY=$1 WANT=$2 UPLOADED=$3
OUT=$DIR/$KEY
echo "dump $KEY, uploaded $UPLOADED, $WANT bytes -> $OUT"
[ "${DRY_RUN:-0}" = 1 ] && exit 0

mkdir -p "$DIR"
while [ "$(stat -c%s "$OUT" 2>/dev/null || echo 0)" -lt "$WANT" ]; do
    curl -fsSL -C - --speed-limit 102400 --speed-time 60 -o "$OUT" "$FILES/$KEY" \
        || echo "curl exit $? at $(stat -c%s "$OUT") bytes, resuming"
    sleep 5
done
echo "complete: $(stat -c%s "$OUT") bytes"
