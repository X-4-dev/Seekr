#!/usr/bin/env bash
#
# inside.sh - the genius-backfill drive, run by run.sh inside debian:12.
#
# Three "hosts" in one container, as the backfill is deployed:
#   music server  user debian, beets venv + library in /home/debian/beets, music
#                 in /mnt/data/music, scripts in /home/debian/import_tracks/scripts
#   run hosts A/B users lyrics/lyrics2, each its own venv in /srv/<user>/beets,
#                 the music server's beets config copied over with its paths
#                 changed, the settings in env vars (what
#                 /etc/default/genius-backfill holds)
# 18 silent MP3s are imported as-is on the music server.
#
#   1. music server: snapshot (a second is refused); partition 2 -> id:0..9 and
#      id:10..; the snapshot carried to both hosts
#   2. host A: start installs the overlay (pointed at ITS snapshot) and stops;
#      preflight refuses without lyricsgenius; a query beets refuses starts
#      nothing; then the "unit" (stubbed systemd-run, foreground) asks only
#      its 9 tracks; a plain start resumes the saved partition, a different
#      one is refused
#      (lrcmux, a local stand-in that answers 404, is asked first)
#   3. host B: the other 9
#   4. Genius "finds" 1-9 on A and lrcmux 10-12 on B; production meanwhile
#      gets lyrics for item 2 elsewhere
#   5. both export (one self-contained file each), carried back
#   6. music server: merge each export: dry run changes nothing; --apply waits
#      for a held autotag lock; 8 + 3 merged (not item 2)
#   7. music server: write: item 3's file is unwritable -> 10 written into the
#      tags, item 3 stays owed; fixed, a second write finishes it
#   8. a periodic update: 3 new tracks imported; snapshot --replace;
#      partition 1 --since previous counts only them; on host A a plain start
#      is refused (new snapshot), the update's query replaces the old
#      partition and asks only the 3 new tracks
set -uo pipefail

pass=0 fail=0
ok()  { echo "PASS: $*"; pass=$((pass + 1)); }
bad() { echo "FAIL: $*"; fail=$((fail + 1)); }
check() { local what="$1"; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq python3-venv >/dev/null || exit 1
mkdir -p /run/lock

# --- music server ------------------------------------------------------------
useradd -m debian
B=/home/debian/beets
VENV="$B/venv"
SCRIPTS=/home/debian/import_tracks/scripts
GB="$SCRIPTS/genius-backfill/genius-backfill.sh"
WORK="$B/genius-backfill"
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
    lrcmux:
        url: http://127.0.0.1:8099
    proxy: http://100.64.10.14:3128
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
out= user= home= dir=
while [[ "${1:-}" == -* ]]; do
    case "$1" in
        -p) [[ "$2" == StandardOutput=append:* ]] && out="${2#StandardOutput=append:}"
            echo "$2" >> /tmp/unit-properties; shift 2; continue ;;
        --uid=*) user="${1#--uid=}" ;;
        --setenv=HOME=*) home="${1#--setenv=HOME=}" ;;
        --working-directory=*) dir="${1#--working-directory=}" ;;
    esac
    echo "$1" >> /tmp/unit-properties
    shift
done
printf '%s\n' "$@" > /tmp/unit-command
cd "$dir"
setpriv --reuid="$user" --regid="$user" --init-groups env HOME="$home" "$@" >> "$out" 2>&1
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
sql() { "$PY" -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); [print(*r, sep='|') for r in c.execute(sys.argv[2])]" "$@"; }
check "18 items imported" test "$(sql "$B/library.db" 'SELECT COUNT(*) FROM items')" = 18
# lrclib had nothing for any of them: all in the production skip file.
sql "$B/library.db" 'SELECT id FROM items' | as_debian tee "$B/skips-lyrics.txt" >/dev/null
fingerprint() { find /mnt/data/music -type f -name '*.mp3' -exec md5sum {} + | sort; }
fingerprint > /tmp/audio-before

# --- run hosts ---------------------------------------------------------------
# Two of them, each with its own user, venv, config and partition: host A runs
# as `lyrics` in /srv/lyrics, host B as `lyrics2` in /srv/lyrics2.
site_of() { setpriv --reuid="$1" --regid="$1" --init-groups env HOME="/srv/$1" \
    "/srv/$1/beets/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])'; }
setup_host() {
    local user="$1" home="/srv/$1"
    useradd -m -d "$home" "$user"
    install -d -o "$user" -g "$user" "$home/beets" "$home/beets/plugins" \
        "$home/.config" "$home/.config/beets"
    install -d "$home/scripts" "$home/scripts/genius-backfill"
    cp "$SCRIPTS"/genius-backfill/* "$home/scripts/genius-backfill/"
    setpriv --reuid="$user" --regid="$user" --init-groups env HOME="$home" \
        python3 -m venv "$home/beets/venv"
    setpriv --reuid="$user" --regid="$user" --init-groups env HOME="$home" \
        "$home/beets/venv/bin/pip" install -q beets==2.14.1 beautifulsoup4 requests || exit 1
    install -o "$user" -g "$user" -m 0644 /plugs/lyrics.py "$home/beets/plugins/lyrics.py"
    install -o "$user" -g "$user" -m 0600 "$B/genius_keys.txt" "$home/beets/genius_keys.txt"
    # The music server's config, copied, its paths changed (README).
    sed "s|$B|$home/beets|g" /home/debian/.config/beets/config.yaml |
        install -o "$user" -g "$user" -m 0644 /dev/stdin "$home/.config/beets/config.yaml"
}
stand_in_lyricsgenius() {
    # Importable, but every client fails to start, so Genius is unavailable
    # and no request leaves the container.
    local site
    site="$(site_of "$1")"
    install -d "$site/lyricsgenius"
    printf 'class Genius:\n    def __init__(self, *a, **k):\n        raise RuntimeError("drive stand-in")\n' > "$site/lyricsgenius/__init__.py"
}
host_a() { env GB_USER=lyrics GB_HOME=/srv/lyrics /srv/lyrics/scripts/genius-backfill/genius-backfill.sh "$@"; }
host_b() { env GB_USER=lyrics2 GB_HOME=/srv/lyrics2 /srv/lyrics2/scripts/genius-backfill/genius-backfill.sh "$@"; }
AWORK=/srv/lyrics/beets/genius-backfill
BWORK=/srv/lyrics2/beets/genius-backfill
setup_host lyrics
setup_host lyrics2
logged_ids() { awk -F'\t' 'NR > 1 { print $4 }' "$1" | sort -n | uniq | tr '\n' ' '; }
found_in() {  # found_in <user> <snapshot> <first id> <last id> <source>
    setpriv --reuid="$1" --regid="$1" --init-groups env HOME="/srv/$1" \
        "/srv/$1/beets/venv/bin/python" - "$2" "$3" "$4" "$5" <<'EOF'
import sys
from beets.library import Library
snap = Library(sys.argv[1])
source = sys.argv[4]
for i in range(int(sys.argv[2]), int(sys.argv[3]) + 1):
    item = snap.get_item(i)
    item.lyrics = f"{source} words {i}"
    item["lyrics_backend"] = source
    item["lyrics_url"] = f"https://{source}.example/{i}"
    item.store()
EOF
}
# lrcmux stand-in: 404 for every track (lrcmux's "no lyrics"), so the run
# asks it and no request leaves the container.
install -d /tmp/lrcmux-empty
python3 -m http.server 8099 --bind 127.0.0.1 --directory /tmp/lrcmux-empty >/dev/null 2>/tmp/lrcmux.log &
lrcmux_asked() { grep -c '"GET /get?' /tmp/lrcmux.log || true; }

echo "--- 1. snapshot and partition on the music server, carried to both hosts"
"$GB" snapshot; check "snapshot taken" test -f "$WORK/library-snapshot.db"
check "snapshot info" grep -q '"without_lyrics": 18' "$WORK/library-snapshot.db.info"
"$GB" snapshot >/dev/null 2>&1; check "a second snapshot is refused" test $? -eq 1
"$GB" partition 2 > /tmp/partition; cat /tmp/partition
Q1="$(awk -F'\t' '$1 == "1/2" { print $2 }' /tmp/partition)"
Q2="$(awk -F'\t' '$1 == "2/2" { print $2 }' /tmp/partition)"
check "partition: two halves of 9" test "$Q1|$Q2|$(grep -c '	9 tracks' /tmp/partition)" = "id:0..9|id:10..|2"
for w in "$AWORK:lyrics" "$BWORK:lyrics2"; do
    install -d -o "${w#*:}" -g "${w#*:}" "${w%%:*}"
    install -o "${w#*:}" -g "${w#*:}" -m 0644 "$WORK/library-snapshot.db" \
        "$WORK/library-snapshot.db.info" "${w%%:*}/"
done

echo "--- 2. host A: start its partition"
host_a start "$Q1" >/tmp/start1 2>&1
check "first start installs the overlay and stops" test $? -eq 1 -a -f "$AWORK/overlay.yaml"
check "the overlay names THIS host's snapshot" grep -qx "library: $AWORK/library-snapshot.db" "$AWORK/overlay.yaml"
check "no partition saved by a start that stopped" test ! -e "$AWORK/partition"
sed -i "s|^    proxy: .*|    proxy: ''|; s|^    threads: .*|    threads: 1|" "$AWORK/overlay.yaml"
host_a start "$Q1" >/tmp/start2 2>&1
check "preflight refuses without lyricsgenius" grep -q "lyricsgenius is not installed" /tmp/start2
stand_in_lyricsgenius lyrics
host_a start "id:abc" >/tmp/start-bad 2>&1
check "a query beets refuses starts nothing" test $? -eq 1 -a ! -e "$AWORK/partition"
check "and says why" grep -q "beets cannot parse the query 'id:abc'" /tmp/start-bad
host_a start "$Q1" > /tmp/start3 2>&1; check "start (preflight passed)" test $? -eq 0
check "the query check counted the partition" grep -q "query:    $Q1: 9 tracks, 9 without lyrics" /tmp/start3
check "preflight showed a direct route" grep -q "DIRECT" /tmp/start3
tail -n 3 "$AWORK/run.log"
check "the unit ran beet with the overlay" grep -qx -- "$AWORK/overlay.yaml" /tmp/unit-command
check "the unit asked for the partition, missing only" \
    test "$(tail -n 2 /tmp/unit-command | tr '\n' ' ')" = "--missing-only $Q1 "
check "the unit ran as the run host's user" grep -qx -- "--uid=lyrics" /tmp/unit-properties
check "the unit stops with SIGINT" grep -qx KillSignal=SIGINT /tmp/unit-properties
check "host A asked only its 9 tracks" test "$(logged_ids "$AWORK/genius.tsv")" = "1 2 3 4 5 6 7 8 9 "
check "lrcmux was asked for each of them" test "$(lrcmux_asked)" -ge 9
check "the unit runs in UTC (for added: queries)" grep -qx -- "--setenv=TZ=UTC" /tmp/unit-properties
check "preflight listed both sources" grep -q "sources:  lrcmux, genius" /tmp/start3
check "the partition is saved" test "$(cat "$AWORK/partition")" = "$Q1"
host_a start > /tmp/start4 2>&1; check "a start without a query resumes the saved partition" test $? -eq 0
check "  ... the same 9 again (all failed)" test "$(grep -c $'\tfailed\t' "$AWORK/genius.tsv")" = 18
host_a start "id:0..5" > /tmp/start5 2>&1
check "a different partition is refused" grep -q "this host's partition is 'id:0..9'" /tmp/start5
host_a status > /tmp/status-a
check "status shows the partition" grep -qx "partition: id:0..9" /tmp/status-a
check "failed items stay out of the run's skip file" test ! -s "$AWORK/skips-genius.txt"

echo "--- 3. host B: start the other partition"
install -o lyrics2 -g lyrics2 -m 0644 "$AWORK/overlay.yaml" "$BWORK/overlay.yaml"
sed -i "s|^library: .*|library: $BWORK/library-snapshot.db|" "$BWORK/overlay.yaml"
stand_in_lyricsgenius lyrics2
host_b start "$Q2" > /tmp/startb 2>&1; check "host B started" test $? -eq 0
check "host B asked only its 9 tracks" test "$(logged_ids "$BWORK/genius.tsv")" = "10 11 12 13 14 15 16 17 18 "
check "production lyrics untouched" test "$(sql "$B/library.db" "SELECT COUNT(*) FROM items WHERE lyrics != ''")" = 0

echo "--- 4. Genius finds 1-9 on host A, lrcmux finds 10-12 on host B"
found_in lyrics "$AWORK/library-snapshot.db" 1 9 genius
found_in lyrics2 "$BWORK/library-snapshot.db" 10 12 lrcmux
as_debian "$PY" - "$B/library.db" <<'EOF'
import sys
from beets.library import Library
two = Library(sys.argv[1]).get_item(2)
two.lyrics = "lrclib words 2"
two.store()
EOF

echo "--- 5. exports from both hosts, carried back"
host_a export > /tmp/export; cat /tmp/export
export_a="$(ls "$AWORK"/export-*.db)"
check "one export" test -f "$export_a"
check "the export is one self-contained file" test "$(sql "$export_a" 'PRAGMA journal_mode')" = delete
check "the export holds only the found tracks" test "$(sql "$export_a" 'SELECT COUNT(*) FROM items')" = 9
host_b export > /dev/null
install -o debian -g debian -m 0644 "$export_a" /tmp/carried-a.db
install -o debian -g debian -m 0644 "$(ls "$BWORK"/export-*.db)" /tmp/carried-b.db

echo "--- 6. merge both on the music server"
"$GB" merge --snapshot /tmp/carried-a.db > /tmp/dry; cat /tmp/dry
check "dry run counts 8 to merge" grep -q "merged 8, owed 0, already 0, has_lyrics 1" /tmp/dry
check "dry run wrote nothing" test "$(sql "$B/library.db" "SELECT COUNT(*) FROM items WHERE lyrics != ''")" = 1
flock /run/lock/autotag.lock sleep 4 &
sleep 1
t0=$SECONDS
"$GB" merge --apply --snapshot /tmp/carried-a.db > /tmp/merge; cat /tmp/merge
check "merge waited for the autotag lock" test $((SECONDS - t0)) -ge 2
check "merge said it was waiting" grep -q "waiting for it to finish" /tmp/merge
"$GB" merge --apply --snapshot /tmp/carried-b.db > /tmp/merge-b; cat /tmp/merge-b
check "host B's 3 merged" grep -q "merged 3, owed 0" /tmp/merge-b
check "item 1 merged" test "$(sql "$B/library.db" 'SELECT lyrics FROM items WHERE id = 1')" = "genius words 1"
check "item 12 merged (lrcmux)" test "$(sql "$B/library.db" 'SELECT lyrics FROM items WHERE id = 12')" = "lrcmux words 12"
check "item 2 kept production's lyrics" test "$(sql "$B/library.db" 'SELECT lyrics FROM items WHERE id = 2')" = "lrclib words 2"
check "11 ids owe a write" test "$(grep -c . "$WORK/write-owed-ids.txt")" = 11
check "nothing written to files by the merges" diff -q /tmp/audio-before <(fingerprint)

echo "--- 7. write on the music server"
# beets 2.14 stores in-library paths relative to `directory`.
item_path() { echo "/mnt/data/music/$(sql "$B/library.db" "SELECT CAST(path AS TEXT) FROM items WHERE id = $1")"; }
path1="$(item_path 1)"
path2="$(item_path 2)"
path3="$(item_path 3)"
path12="$(item_path 12)"
chown root:root "$path3"
"$GB" write > /tmp/write1; cat /tmp/write1
tag() { "$PY" -c "import mediafile,sys; print(mediafile.MediaFile(sys.argv[1]).lyrics or '')" "$1"; }
check "item 1's tags have the Genius lyrics" test "$(tag "$path1")" = "genius words 1"
check "item 12's tags (host B) have the lrcmux lyrics" test "$(tag "$path12")" = "lrcmux words 12"
check "item 2's file untouched" test -z "$(tag "$path2")"
check "item 3 failed and stays owed" test "$(cat "$WORK/write-owed-ids.txt")" = 3
check "the write said so" grep -q "1 write(s) failed" /tmp/write1
check "written ids archived" test "$(cat "$WORK"/written-ids-*.txt | grep -c .)" = 11
check "item 1 no longer flagged" test -z "$(sql "$B/library.db" "SELECT 1 FROM item_attributes WHERE entity_id = 1 AND key = 'lyrics_write_failed'")"
chown debian:debian "$path3"
"$GB" write > /tmp/write2; cat /tmp/write2
check "second write finishes" grep -q "every merged item" /tmp/write2
check "item 3's tags have the lyrics" test "$(tag "$path3")" = "genius words 3"
check "nothing owed" test ! -e "$WORK/write-owed-ids.txt"
"$GB" write | grep -q "Nothing to write"; check "a third write has nothing to do" test $? -eq 0
host_a status > /tmp/status; check "status runs on a run host" test $? -eq 0
cat /tmp/status

echo "--- 8. a periodic update: only what was imported since the last snapshot"
sleep 2  # the new imports' `added` after the first snapshot's second
as_debian "$PY" - <<'EOF'
import os, mediafile
FRAME = bytes([0xFF, 0xF3, 0x18, 0xC0]) + bytes(32)
folder = "/mnt/data/inbox/Album 7"
os.makedirs(folder)
for n in range(1, 4):
    path = f"{folder}/{n:02d}.mp3"
    with open(path, "wb") as fh:
        fh.write(FRAME * 900)
    f = mediafile.MediaFile(path)
    f.albumartist = f.artist = "Drive Artist"
    f.album, f.title, f.track = "Album 7", f"Song 7-{n}", n
    f.save()
EOF
as_debian "$VENV/bin/beet" import -A -q /mnt/data/inbox >/dev/null 2>&1
check "3 new tracks imported (ids 19-21)" test "$(sql "$B/library.db" 'SELECT group_concat(id) FROM items WHERE id > 18')" = "19,20,21"
"$GB" snapshot --replace > /dev/null
check "the replaced snapshot's info is kept" test -f "$WORK/library-snapshot.db.prev.info"
"$GB" partition 1 --since previous > /tmp/partition-update; cat /tmp/partition-update
check "only the 3 new tracks count" grep -q $'^1/1\t.*\t3 tracks$' /tmp/partition-update
QU="$(awk -F'\t' '$1 == "1/1" { print $2 }' /tmp/partition-update)"
check "the update's query adds an added: bound" grep -q "^id:0\.\. added:[0-9T:-]*\.\.$" <<< "$QU"
install -o lyrics -g lyrics -m 0644 "$WORK/library-snapshot.db" "$WORK/library-snapshot.db.info" "$AWORK/"
host_a start > /tmp/start-old 2>&1
check "a plain start on the new snapshot is refused" grep -q "the snapshot changed since partition" /tmp/start-old
rows_before="$(wc -l < "$AWORK/genius.tsv")"
eval "host_a start $QU" > /tmp/start-update 2>&1
check "the update starts with its query" test $? -eq 0
check "  ... replacing the old partition" grep -q "New snapshot: partition 'id:0..9' replaced" /tmp/start-update
check "  ... and asks only the new tracks" \
    test "$(tail -n +"$((rows_before + 1))" "$AWORK/genius.tsv" | awk -F'\t' '{ print $4 }' | sort -n | tr '\n' ' ')" = "19 20 21 "
check "  ... with that query, missing only" \
    test "$(tail -n 3 /tmp/unit-command | tr '\n' ' ')" = "--missing-only $QU "
host_a start "$Q1" > /tmp/start-back 2>&1
check "the new snapshot's partition is now the one kept" grep -q "this host's partition is 'id:0.. added:" /tmp/start-back

echo "=== $pass passed, $fail failed"
(( fail == 0 ))
