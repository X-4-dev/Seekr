#!/usr/bin/env bash
#
# inside.sh - the genius-backfill drive, run by run.sh inside debian:12.
#
# Laid out like the music server: user debian, beets venv and library in
# /home/debian/beets, music in /mnt/data/music, scripts in
# /home/debian/import_tracks/scripts. 18 silent MP3s are imported as-is.
#
#   1. snapshot, and a second snapshot is refused
#   2. start: installs the overlay and stops; then runs the "unit" (stubbed
#      systemd-run, foreground) against the snapshot: production's DB, item
#      log, skip file and every audio file stay untouched
#   3. Genius "finds" lyrics in the snapshot for items 1-10 (as the fork
#      stores them); production meanwhile gets lyrics for item 2 elsewhere
#   4. merge dry run changes nothing; merge --apply waits for a held autotag
#      lock, then merges 9 (not item 2)
#   5. write: item 3's file is unwritable -> 8 written into the tags, item 3
#      stays owed; fixed, a second write finishes it
set -uo pipefail

pass=0 fail=0
ok()  { echo "PASS: $*"; pass=$((pass + 1)); }
bad() { echo "FAIL: $*"; fail=$((fail + 1)); }
check() { local what="$1"; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq python3-venv >/dev/null || exit 1
useradd -m debian
B=/home/debian/beets
VENV="$B/venv"
SCRIPTS=/home/debian/import_tracks/scripts
GB="$SCRIPTS/genius-backfill/genius-backfill.sh"
WORK="$B/genius-backfill"
mkdir -p /run/lock
install -d -o debian -g debian "$B" "$B/plugins" /mnt/data /mnt/data/music \
    /mnt/data/inbox /home/debian/.config /home/debian/.config/beets \
    /home/debian/import_tracks "$SCRIPTS" "$SCRIPTS/genius-backfill"
as_debian() { setpriv --reuid=debian --regid=debian --init-groups env HOME=/home/debian "$@"; }
as_debian python3 -m venv "$VENV"
as_debian "$VENV/bin/pip" install -q beets==2.14.1 beautifulsoup4 requests || exit 1
PY="$VENV/bin/python"
install -o debian -g debian -m 0644 /plugs/lyrics.py "$B/plugins/lyrics.py"
install -m 0755 /gb/genius-backfill.sh /gb/backfill.py /gb/probe-genius-exit.py "$SCRIPTS/genius-backfill/"
install -m 0644 /gb/overlay.yaml "$SCRIPTS/genius-backfill/"
install -m 0755 /autotag/lyrics-gate.py "$SCRIPTS/"
echo "dummy-key" | install -o debian -g debian -m 0600 /dev/stdin "$B/genius_keys.txt"

cat > /home/debian/.config/beets/config.yaml <<EOF
directory: /mnt/data/music
library: $B/library.db
pluginpath: [$B/plugins]
plugins: lyrics
import:
    move: yes
    write: yes
lyrics:
    auto: no
    sources: [lrclib]
    lrclib:
        url: http://127.0.0.1:9/api
    genius_api_keys_file: $B/genius_keys.txt
    log_file: $B/lyrics.tsv
    skip_file: $B/skips-lyrics.txt
EOF
chown debian:debian /home/debian/.config/beets/config.yaml

# systemd stand-ins: the unit runs in the foreground, as the user it names.
cat > /usr/local/bin/systemctl <<'EOF'
#!/bin/sh
case "$1" in is-active) exit 3 ;; show) echo ;; *) exit 0 ;; esac
EOF
cat > /usr/local/bin/systemd-run <<'EOF'
#!/bin/bash
out=
while [[ "${1:-}" == -* ]]; do
    if [[ "$1" == -p ]]; then
        [[ "$2" == StandardOutput=append:* ]] && out="${2#StandardOutput=append:}"
        echo "$2" >> /tmp/unit-properties
        shift 2
    else
        echo "$1" >> /tmp/unit-properties
        shift
    fi
done
printf '%s\n' "$@" > /tmp/unit-command
cd /home/debian/beets/genius-backfill
setpriv --reuid=debian --regid=debian --init-groups env HOME=/home/debian "$@" >> "$out" 2>&1
echo "unit exited $?" >> "$out"
EOF
chmod 0755 /usr/local/bin/systemctl /usr/local/bin/systemd-run

# 6 albums x 3 silent tracks, imported as-is.
as_debian "$PY" - <<'EOF'
import os, mediafile
FRAME = bytes([0xFF, 0xF3, 0x18, 0xC0]) + bytes(32)
for a in range(1, 7):
    folder = f"/mnt/data/inbox/Album {a}"
    os.makedirs(folder)
    for n in range(1, 4):
        path = f"{folder}/{n:02d}.mp3"
        with open(path, "wb") as fh:
            fh.write(FRAME * 900)
        f = mediafile.MediaFile(path)
        f.albumartist = f.artist = "Drive Artist"
        f.album, f.title, f.track = f"Album {a}", f"Song {a}-{n}", n
        f.save()
EOF
as_debian "$VENV/bin/beet" import -A -q /mnt/data/inbox >/dev/null 2>&1
sql() { as_debian "$PY" -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); [print(*r, sep='|') for r in c.execute(sys.argv[2])]" "$@"; }
check "18 items imported" test "$(sql "$B/library.db" 'SELECT COUNT(*) FROM items')" = 18
# lrclib had nothing for any of them: all in the production skip file.
sql "$B/library.db" 'SELECT id FROM items' | as_debian tee "$B/skips-lyrics.txt" >/dev/null
fingerprint() { find /mnt/data/music -type f -name '*.mp3' -exec md5sum {} + | sort; }
fingerprint > /tmp/audio-before
md5sum "$B/skips-lyrics.txt" > /tmp/skips-before

echo "--- 1. snapshot"
"$GB" snapshot; check "snapshot taken" test -f "$WORK/library-snapshot.db"
check "snapshot info" grep -q '"without_lyrics": 18' "$WORK/library-snapshot.db.info"
"$GB" snapshot >/dev/null 2>&1; check "a second snapshot is refused" test $? -eq 1

echo "--- 2. start"
"$GB" start >/tmp/start1 2>&1
check "first start installs the overlay and stops" test $? -eq 1 -a -f "$WORK/overlay.yaml"
sed -i "s|^    proxy: .*|    proxy: ''|" "$WORK/overlay.yaml"
"$GB" start; check "start (preflight passed)" test $? -eq 0
cat "$WORK/run.log" | tail -n 5
check "the unit ran beet with the overlay" grep -qx -- "$WORK/overlay.yaml" /tmp/unit-command
check "the unit stops with SIGINT" grep -qx KillSignal=SIGINT /tmp/unit-properties
check "the run logged all 18 items" test "$(grep -c $'\tfailed\t' "$WORK/genius.tsv")" = 18
check "production lyrics untouched" test "$(sql "$B/library.db" "SELECT COUNT(*) FROM items WHERE lyrics != ''")" = 0
check "production item log not written" test ! -e "$B/lyrics.tsv"
check "production skip file unchanged" md5sum -c --quiet /tmp/skips-before
check "no audio file touched by the run" diff -q /tmp/audio-before <(fingerprint)
check "failed items stay out of the run's skip file" test ! -s "$WORK/skips-genius.txt"

echo "--- 3. Genius finds lyrics for items 1-10 (in the snapshot)"
as_debian "$PY" - "$WORK/library-snapshot.db" "$B/library.db" <<'EOF'
import sys
from beets.library import Library
snap = Library(sys.argv[1])
for i in range(1, 11):
    item = snap.get_item(i)
    item.lyrics = f"genius words {i}"
    item["lyrics_backend"] = "genius"
    item["lyrics_url"] = f"https://genius.com/{i}"
    item.store()
prod = Library(sys.argv[2])
two = prod.get_item(2)
two.lyrics = "lrclib words 2"
two.store()
EOF

echo "--- 4. merge"
"$GB" merge > /tmp/dry; cat /tmp/dry
check "dry run counts 9 to merge" grep -q "merged 9, owed 0, already 0, has_lyrics 1" /tmp/dry
check "dry run wrote nothing" test "$(sql "$B/library.db" "SELECT COUNT(*) FROM items WHERE lyrics != ''")" = 1
flock /run/lock/autotag.lock sleep 4 &
sleep 1
t0=$SECONDS
"$GB" merge --apply > /tmp/merge; cat /tmp/merge
check "merge waited for the autotag lock" test $((SECONDS - t0)) -ge 2
check "merge said it was waiting" grep -q "waiting for it to finish" /tmp/merge
check "item 1 merged" test "$(sql "$B/library.db" 'SELECT lyrics FROM items WHERE id = 1')" = "genius words 1"
check "item 2 kept production's lyrics" test "$(sql "$B/library.db" 'SELECT lyrics FROM items WHERE id = 2')" = "lrclib words 2"
check "9 ids owe a write" test "$(grep -c . "$WORK/write-owed-ids.txt")" = 9
check "nothing written to files by the merge" diff -q /tmp/audio-before <(fingerprint)

echo "--- 5. write"
# beets 2.14 stores in-library paths relative to `directory`.
item_path() { echo "/mnt/data/music/$(sql "$B/library.db" "SELECT CAST(path AS TEXT) FROM items WHERE id = $1")"; }
path3="$(item_path 3)"
chown root:root "$path3"
"$GB" write > /tmp/write1; cat /tmp/write1
tag() { as_debian "$PY" -c "import mediafile,sys; print(mediafile.MediaFile(sys.argv[1]).lyrics or '')" "$1"; }
path1="$(item_path 1)"
path2="$(item_path 2)"
check "item 1's tags have the Genius lyrics" test "$(tag "$path1")" = "genius words 1"
check "item 2's file untouched" test -z "$(tag "$path2")"
check "item 3 failed and stays owed" test "$(cat "$WORK/write-owed-ids.txt")" = 3
check "the write said so" grep -q "1 write(s) failed" /tmp/write1
check "written ids archived" test "$(cat "$WORK"/written-ids-*.txt | grep -c .)" = 9
check "item 1 no longer flagged" test -z "$(sql "$B/library.db" "SELECT 1 FROM item_attributes WHERE entity_id = 1 AND key = 'lyrics_write_failed'")"
chown debian:debian "$path3"
"$GB" write > /tmp/write2; cat /tmp/write2
check "second write finishes" grep -q "every merged item" /tmp/write2
check "item 3's tags have the lyrics" test "$(tag "$path3")" = "genius words 3"
check "nothing owed" test ! -e "$WORK/write-owed-ids.txt"
"$GB" write | grep -q "Nothing to write"; check "a third write has nothing to do" test $? -eq 0
"$GB" status > /tmp/status; check "status runs" test $? -eq 0
cat /tmp/status

echo "=== $pass passed, $fail failed"
(( fail == 0 ))
