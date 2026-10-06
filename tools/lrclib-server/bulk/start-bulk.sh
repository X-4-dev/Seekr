#!/bin/sh
# Start (or resume) the bulk lyrics run as the transient systemd unit `lyrics-bulk`,
# as `debian`, so it survives the SSH session. Run as root.
#
# Stop it with `systemctl kill -s INT lyrics-bulk`, NOT `systemctl stop`: SIGINT lets
# `beet lyrics` commit its open batch and finish the tag writes in flight; SIGTERM
# kills it before that (the lost results are refetched next run, but it is waste).
set -eu
if systemctl is-active -q lyrics-bulk; then
    echo "lyrics-bulk is already running"; exit 1
fi
systemctl reset-failed lyrics-bulk 2>/dev/null || true
systemd-run --unit=lyrics-bulk --uid=debian --gid=debian \
    --setenv=HOME=/home/debian --working-directory=/srv/lrclib/bulk \
    -p IOSchedulingClass=best-effort -p IOSchedulingPriority=7 \
    -p StandardOutput=append:/srv/lrclib/bulk/bulk.log \
    -p StandardError=append:/srv/lrclib/bulk/bulk.log \
    /srv/lrclib/bulk/run-bulk.sh
echo "follow with: tail -f /srv/lrclib/bulk/bulk.log | grep -a Progress"
