#!/usr/bin/env python3
"""Replace Seekr's wanted list with a curated set of studio albums.

Runs INSIDE the seekr container (has the DB at /db/seekr.db). Takes artist names
as command-line arguments and marks up to PER_ARTIST distinct-title studio albums
(release_type='Album', owned=0) per artist as wanted + monitored, after clearing
the previous wanted flags. Albums with a plausible studio track count are taken
FIRST -- ordering by year took interview discs and one-track promos, which never
match on Soulseek. Streamed in over stdin and invoked by mark-wanted.sh
(`python - "Artist" ... < mark_wanted.py`) — not meant to be run on the host.
"""
import os
import sys
import sqlite3

PER_ARTIST = int(os.environ.get("PER_ARTIST", "15"))
# What a studio album's track count looks like. Below this band are singles,
# promos and interview discs; above it are box sets and anniversary editions.
# Both are poor download targets, and the library types all of them 'Album'.
STUDIO_MIN = int(os.environ.get("STUDIO_MIN", "6"))
STUDIO_MAX = int(os.environ.get("STUDIO_MAX", "24"))
# Within the band, nearest to this wins. Ordering by track count DESCENDING
# instead put the FATTEST first, and on this Discogs-sourced library that
# correlates with anthologies, live sets and bootlegs -- "Best Live Prime Cuts,
# Rolling Thunder Revue" at 24 tracks beat every canonical studio album. A
# canonical LP sits around here.
STUDIO_TYPICAL = int(os.environ.get("STUDIO_TYPICAL", "11"))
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
        # ORDERED BY TRACK COUNT, NOT BY YEAR.
        #
        # `ORDER BY year` took the EARLIEST rows, and for a prolific artist those
        # are the interviews, promo singles and one-track oddities that Discogs
        # types as 'Album'. MEASURED on this library: David Bowie's first eight
        # by year have 0, 2, 2, 2, 1, 2, 5 and 1 tracks. They return nothing on
        # Soulseek, so the stack searched all day and downloaded almost nothing --
        # which is the opposite of what a transfer-load environment is for, and
        # cost real time during the fleet work before anyone noticed why.
        #
        # STUDIO_MIN..STUDIO_MAX first, nearest STUDIO_TYPICAL first, then the rest as a
        # fallback so a thin artist still contributes. The band excludes both the
        # singles below it and the box sets above it: a 60-track anniversary
        # edition is a poor download target for the same reason a 1-track promo
        # is, just in the other direction.
        rows = conn.execute(
            "SELECT id, MAX(ntracks) AS n FROM ("
            "  SELECT al.id AS id, al.normalized_title AS nt, al.year AS year,"
            "         (SELECT count(*) FROM tracks t WHERE t.album_id = al.id) AS ntracks"
            "  FROM albums al"
            "  WHERE al.owned=0 AND al.release_type='Album'"
            "    AND al.artist_id IN " + placeholders +
            ") GROUP BY nt "
            "ORDER BY (n BETWEEN ? AND ?) DESC, abs(n - ?) ASC, year LIMIT ?",
            ids + [STUDIO_MIN, STUDIO_MAX, STUDIO_TYPICAL, PER_ARTIST]).fetchall()
        album_ids = [r[0] for r in rows if r[0] is not None]
        if album_ids:
            qq = "(" + ",".join("?" * len(album_ids)) + ")"
            conn.execute(
                "UPDATE albums SET wanted=1, monitored=1 WHERE id IN " + qq, album_ids)
            marked += len(album_ids)
        band = sum(1 for r in rows if r[1] is not None and STUDIO_MIN <= r[1] <= STUDIO_MAX)
        print(f"  {name:<24} +{len(album_ids):<4} ({band} in the {STUDIO_MIN}-{STUDIO_MAX} track band)")
    conn.commit()
    eligible = conn.execute(
        "SELECT count(*) FROM albums WHERE wanted=1 AND monitored=1 AND owned=0"
    ).fetchone()[0]
    print(f"TOTAL curated eligible-wanted: {eligible} ({marked} marked)")
    conn.close()


if __name__ == "__main__":
    main()
