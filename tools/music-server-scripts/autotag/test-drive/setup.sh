#!/usr/bin/env bash
# Runs inside a throwaway python:3.14-slim container. Builds a fake music
# server: user debian, fake beets module + library DB, stub beet/docker/rclone.
set -euo pipefail
useradd -m debian
B=/home/debian/beets
mkdir -p $B/venv/bin $B/whatlastgenre /mnt/data/uploaded_music /mnt/data/music \
         /mnt/upload/pnpipeline/uploads /opt/autotag /ctl /usr/local/stubbin
ln -s /usr/local/bin/python $B/venv/bin/python
cp /drive/beet $B/venv/bin/beet
printf 'import sys\nsys.exit(0)\n' > $B/whatlastgenre/whatlastgenre
chmod +x $B/venv/bin/beet $B/whatlastgenre/whatlastgenre
cp /src/*.sh /src/lyrics-gate.py /opt/autotag/
# Fails while /ctl/mode says scrub=fail.
printf 'import sys\nsys.exit("scrub=fail" in open("/ctl/mode").read())\n' > /opt/autotag/scrub-pn-tag.py
chmod +x /opt/autotag/*.sh
SP=$(python -c 'import site; print(site.getsitepackages()[0])')
mkdir -p "$SP/beets"
cp /drive/fake_beets.py "$SP/beets/__init__.py"
cp /drive/docker /drive/rclone /drive/curl /usr/local/bin/
chmod +x /usr/local/bin/docker /usr/local/bin/rclone /usr/local/bin/curl
python - <<'PY'
import sqlite3
con = sqlite3.connect("/home/debian/beets/library.db")
con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, added REAL, lyrics TEXT)")
for i in range(1, 101):
    con.execute("INSERT INTO items VALUES (?,?,?,?)",
                (i, f"/mnt/data/music/Old/A/{i}.mp3", 1000.0, ""))
con.commit()
PY
chown -R debian:debian /home/debian /mnt/data /mnt/upload /ctl
echo "lyrics=ok" > /ctl/mode
touch /ctl/calls /ctl/out; chmod 777 /ctl; chmod 666 /ctl/*
