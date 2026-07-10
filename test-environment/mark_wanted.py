#!/usr/bin/env python3
"""Replace Seekr's wanted list with a curated set of studio albums.

Runs INSIDE the seekr container (has the DB at /db/seekr.db). Takes artist names
as command-line arguments and marks up to PER_ARTIST distinct-title studio albums
(release_type='Album', owned=0) per artist as wanted + monitored, after clearing
the previous wanted flags. Streamed in over stdin and invoked by mark-wanted.sh
(`python - "Artist" ... < mark_wanted.py`) — not meant to be run on the host.
"""
import os
import sys
import sqlite3

PER_ARTIST = int(os.environ.get("PER_ARTIST", "15"))
DB_PATH = os.environ.get("SEEKR_DB_PATH", "/db/seekr.db")


def main():
    names = [a for a in sys.argv[1:] if a.strip()]
    if not names:
        print("no artists given", file=sys.stderr)
        sys.exit(2)
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.execute("PRAGMA busy_timeout=60000")
    # Clear the previous wanted set so the curated list is exactly what we profile.
    conn.execute("UPDATE albums SET wanted=0 WHERE wanted=1")
    marked = 0
    for name in names:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM artists WHERE lower(name)=?", (name.lower(),))]
        if not ids:
            print(f"  MISSING: {name}")
            continue
        placeholders = "(" + ",".join("?" * len(ids)) + ")"
        rows = conn.execute(
            "SELECT MIN(id) FROM albums "
            "WHERE owned=0 AND release_type='Album' AND artist_id IN " + placeholders + " "
            "GROUP BY normalized_title ORDER BY year LIMIT ?",
            ids + [PER_ARTIST]).fetchall()
        album_ids = [r[0] for r in rows if r[0] is not None]
        if album_ids:
            qq = "(" + ",".join("?" * len(album_ids)) + ")"
            conn.execute(
                "UPDATE albums SET wanted=1, monitored=1 WHERE id IN " + qq, album_ids)
            marked += len(album_ids)
        print(f"  {name:<24} +{len(album_ids)}")
    conn.commit()
    eligible = conn.execute(
        "SELECT count(*) FROM albums WHERE wanted=1 AND monitored=1 AND owned=0"
    ).fetchone()[0]
    print(f"TOTAL curated eligible-wanted: {eligible} ({marked} marked)")
    conn.close()


if __name__ == "__main__":
    main()
