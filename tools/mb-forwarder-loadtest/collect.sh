#!/bin/bash
# Heavy-load collection for the MB forwarder. Samples every 30s for DURATION
# seconds into $OUT, then saves the forwarder log for the whole window.
DURATION=${1:-2700}
OUT=/root/mbf-loadtest
mkdir -p "$OUT"
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "$START" > "$OUT/start"
END=$(( $(date +%s) + DURATION ))
while [ "$(date +%s)" -lt "$END" ]; do
  TS=$(date -u +%H:%M:%S)
  PID=$(docker inspect -f '{{.State.Pid}}' mb-forwarder 2>/dev/null)
  {
    echo "=== $TS"
    echo "threads $(ls /proc/$PID/task 2>/dev/null | wc -l)"
    echo "fds $(ls /proc/$PID/fd 2>/dev/null | wc -l)"
    docker stats --no-stream --format 'stats {{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}' \
      mb-forwarder musicbrainz-docker-musicbrainz-1 musicbrainz-docker-db-1 2>/dev/null
    echo "client_conns $(nsenter -t $PID -n ss -Htn state established '( sport = :5001 )' 2>/dev/null | wc -l)"
    echo "proxy_conns $(nsenter -t $PID -n ss -Htn state established '( dport = :3128 )' 2>/dev/null | wc -l)"
    echo "proxy_nonempty_sendq $(nsenter -t $PID -n ss -Htn state established '( dport = :3128 )' 2>/dev/null | awk '$2>0' | wc -l)"
    echo "closewait $(nsenter -t $PID -n ss -Htn state close-wait 2>/dev/null | wc -l)"
    curl -s -m 5 http://100.64.10.3:5001/metrics | grep -v '^#' | sed 's/^/m /'
    echo "health $(curl -s -m 5 -o /dev/null -w '%{http_code} %{time_total}' http://100.64.10.3:5001/health)"
  } >> "$OUT/samples.txt" 2>&1
  sleep 30
done
docker logs --since "$START" mb-forwarder > "$OUT/forwarder.log" 2>&1
date -u +%Y-%m-%dT%H:%M:%SZ > "$OUT/done"
