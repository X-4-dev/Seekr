#!/bin/sh
# Kept in the repo by docs/handoff-2026-09-19-soularr-double-downloads.md.
# Read-only. Run on a downloader host BEFORE rebuilding Soularr -- the new reaper
# salvages (and so removes) the very folders this looks at.
#   sudo sh trace_doubles.sh > doubles.txt 2>&1
DL=/mnt/data/soularr_downloads/slskd_downloads
LOGS='cat /data/soularr.log.3 /data/soularr.log.2 /data/soularr.log.1 /data/soularr.log 2>/dev/null'

echo "=== 0. does the running image carry the restart fixes? (both counts > 0) ==="
docker inspect soularr --format 'container created {{.Created}}'
echo "startup adoption (0831996): $(docker exec soularr grep -c _reenqueued_copy /app/soularr/slskd_ops.py)"
echo "mid-run adoption (341a7c7): $(docker exec soularr grep -c adopt_reenqueued /app/soularr/slskd_ops.py)"

echo; echo "=== 1. log coverage (first/last line) ==="
docker exec soularr sh -c "$LOGS" | head -1
docker exec soularr sh -c "$LOGS" | tail -1

echo; echo "=== 2. Soularr / slskd restarts ==="
docker exec soularr sh -c "$LOGS" | grep -E "Starting Soularr in daemon mode|slskd is not (available|answering)|slskd is answering again"

echo; echo "=== 3. restart drops and re-enqueue adoptions ==="
docker exec soularr sh -c "$LOGS" | grep -E "Resume: dropping album|under a new id" | tail -60

echo; echo "=== 4. suffixed files written AFTER the 2026-09-18 21:50Z rebuild (a live bug if any) ==="
find "$DL" -type f -newermt '2026-09-18 21:51:00Z' -regextype posix-extended \
     -regex '.*_[0-9]{17,19}\.[^./]+$' -printf '%TY-%Tm-%Td %TH:%TM  %P\n' | sort | head -40

echo; echo "=== 5. file timelines of the recent all-suffix folders ==="
for d in "$DL"/"New Edition"* "$DL"/"Gil Evans - Gil Evans & Ten"* "$DL"/"Lyn Collins"*; do
  [ -d "$d" ] || continue
  echo "--- $d"
  find "$d" -type f -printf '%TY-%Tm-%TdT%TH:%TM:%TS %s %f\n' | cut -c1-120 | sort | head -8
done

echo; echo "=== 6. every log line naming those albums ==="
docker exec soularr sh -c "$LOGS" | grep -iE "heart break|gil evans & ten|mama feelgood|ibiza mon amour" | cut -c1-260 | head -120

echo; echo "=== 7. staging rollbacks (files go BACK to the download dir, album re-searched) ==="
docker exec soularr sh -c "$LOGS" | grep -E "Rolling back|Completeness check failed|Two tracked files stage to the same path" | cut -c1-260 | tail -40

echo; echo "=== 8. cancels that did not take (H3) ==="
# slskd_ops._cancel_one swallows every exception from cancel_download and
# cancel_and_delete then deletes the local files anyway -- so a cancel that failed
# leaves slskd still transferring, and it re-creates the deleted file under its
# CLEAN name with nothing tracking it (copy A). The re-search's copy B then
# collides with it and is the one left suffixed. This is the only log signature
# H3 has, and nothing else in this script looks for it: ANY hit here means an
# album was abandoned while its transfer was still live.
docker exec soularr sh -c "$LOGS" | grep -E "Failed to cancel download" | cut -c1-260 | tail -40
echo "--- count: $(docker exec soularr sh -c "$LOGS" | grep -c 'Failed to cancel download')"
# The cancel paths themselves, for correlating a hit above with what triggered it
# (stall / not-started reclaim / operator stop / resume drop).
docker exec soularr sh -c "$LOGS" | grep -E "Stalled \(no transfer progress\)|not started|Stopping|Resume: dropping album" | cut -c1-260 | tail -30
