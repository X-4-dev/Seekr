#!/bin/sh
# Runs INSIDE the one-shot `fake-share` compose service (alpine), which both slskd
# depend on: fills /shares (named volume slskd-fake-share) with the fake share, or
# does nothing if it is already complete. See make-fake-share.sh for the why.
#
# The same tree as fake-soulseek-share.sh on the operator's desktop: a folder chain
# DEPTH levels deep (tmp_001/.../tmp_100), then FILE_COUNT folders at the bottom
# holding one empty .txt each -- 2100 folders and 2000 files at the defaults.
set -eu

DEPTH=${DEPTH:-100}
FILE_COUNT=${FILE_COUNT:-2000}

deep=/shares
i=1
while [ "$i" -le "$DEPTH" ]; do
  deep="$deep/$(printf "tmp_%03d" "$i")"
  i=$((i + 1))
done
last="$deep/$(printf "tmp_%04d" "$FILE_COUNT")/file_$(printf "%04d" "$FILE_COUNT").txt"

if [ -f "$last" ]; then
  echo "fake share already built"
else
  mkdir -p "$deep"
  n=1
  while [ "$n" -le "$FILE_COUNT" ]; do
    sub="$deep/$(printf "tmp_%04d" "$n")"
    mkdir -p "$sub"
    : > "$sub/file_$(printf "%04d" "$n").txt"
    n=$((n + 1))
  done
  echo "fake share built"
fi
# slskd runs as 1000:1000 and mounts this read-only; it only needs to read it.
chmod -R a+rX /shares
echo "$(find /shares -mindepth 1 -type d | wc -l) folders, $(find /shares -type f | wc -l) files shared"
