#!/usr/bin/env bash
# py-spy against the Soularr daemons: where is every thread RIGHT NOW.
#
#   ./pyspy-soularr.sh dump [soularr|soularr2 ...]   # dump each stack's daemon once (default: both)
#   ./pyspy-soularr.sh watch [stale_secs] [max_dumps]
#       every 5 s, read each stack's /api/status heartbeat; while one is older than
#       stale_secs (default 30), dump that stack every 20 s into pyspy-dumps/
#       (gitignored), up to max_dumps in all (default 40). Run it in the background
#       for the length of a drive; `ls pyspy-dumps/` afterwards.
#
# Written for F-16 of the 2026-09-28 config drive (the driver thread froze for
# minutes around beets imports): a frozen heartbeat is the moment the driver's
# stack names what it is blocked on, and it has to be caught while it happens.
#
# Needs `cap_add: [SYS_PTRACE]` on the container (docker-compose.yml gives both
# Soularr services it; without it py-spy fails "Permission denied (os error 13)").
# py-spy is pip-installed into the container on first use, as root; a rebuilt or
# recreated container needs it again, which this does by itself. The dump covers
# the daemon process only ("python -u -m soularr --daemon"), not the API sidecar.
set -euo pipefail
cd "$(dirname "$0")"

port_of() { case "$1" in soularr) echo 8265 ;; soularr2) echo 8266 ;; *) echo "unknown stack $1" >&2; exit 2 ;; esac; }

ensure_pyspy() {
  MSYS_NO_PATHCONV=1 docker exec -u 0 "$1" sh -c \
    'command -v py-spy >/dev/null 2>&1 || pip install -q --no-cache-dir --root-user-action=ignore py-spy'
}

daemon_pid() {
  MSYS_NO_PATHCONV=1 docker exec "$1" python -c '
import os
for p in os.listdir("/proc"):
    if not p.isdigit():
        continue
    try:
        argv = open(f"/proc/{p}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    if b"--daemon" in argv and b"soularr" in argv:
        print(p)
        break'
}

dump() {
  local stack=$1 pid
  ensure_pyspy "$stack"
  pid=$(daemon_pid "$stack")
  [ -n "$pid" ] || { echo "$stack: no daemon process found" >&2; return 1; }
  MSYS_NO_PATHCONV=1 docker exec -u 0 "$stack" py-spy dump --pid "$pid"
}

# Seconds since the stack's last heartbeat, or -1 when /api/status does not answer.
heartbeat_age() {
  curl -s -m 5 "http://127.0.0.1:$(port_of "$1")/api/status" 2>/dev/null | python -c '
import json, sys, time
try:
    print(int(time.time() - float(json.load(sys.stdin)["heartbeat"])))
except Exception:
    print(-1)'
}

cmd=${1:-dump}; shift || true
case "$cmd" in
  dump)
    stacks=("$@"); [ ${#stacks[@]} -gt 0 ] || stacks=(soularr soularr2)
    for s in "${stacks[@]}"; do echo "=== $s ($(date -u +%H:%M:%S)Z)"; dump "$s"; done ;;
  watch)
    # A watch runs for a whole drive: one failed curl or docker exec must not end it.
    set +e
    stale=${1:-30}; max=${2:-40}; n=0
    mkdir -p pyspy-dumps
    declare -A last=([soularr]=0 [soularr2]=0)
    echo "watching both stacks: dump when a heartbeat is older than ${stale}s (max ${max} dumps)"
    while [ "$n" -lt "$max" ]; do
      for s in soularr soularr2; do
        age=$(heartbeat_age "$s"); [ -n "$age" ] || age=-1
        now=$(date +%s)
        if [ "$age" -gt "$stale" ] && [ $((now - last[$s])) -ge 20 ]; then
          f="pyspy-dumps/$s-$(date -u +%Y%m%dT%H%M%SZ)-age${age}.txt"
          { echo "# $s heartbeat age ${age}s"; dump "$s"; } > "$f" 2>&1 || true
          last[$s]=$now; n=$((n + 1))
          echo "$(date -u +%H:%M:%S)Z $s heartbeat ${age}s old -> $f"
        fi
      done
      sleep 5
    done ;;
  -h|--help) sed -n '2,20p' "$0" ;;
  *) echo "unknown command: $cmd (see --help)" >&2; exit 2 ;;
esac
