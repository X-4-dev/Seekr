"""
Build a downloadable wanted set for fleet testing: take albums by household-name
artists, UNOWN them, and flag them wanted.

The seeded Discogs library flags almost everything owned, and the unowned
residue is bootlegs and interview discs that never match on Soulseek (see the
test-env README's curation caveat). Unowning famous studio albums instead gives
a wanted list that produces real transfers, which is the only way to exercise
the download-failure and import paths the claim lifecycle hangs off.

Runs INSIDE the seekr container:
    docker compose exec -T seekr python < unown-popular.py
"""
import os
import sqlite3

# Not Gorillaz: every Gorillaz search returns 0 responses in ~18s (2026-09-27, the
# name looks filtered by the Soulseek server's excluded phrases), so its albums
# could only ever be misses.
ARTISTS = [
    "Pink Floyd", "The Beatles", "Radiohead", "Daft Punk", "Nirvana",
    "Metallica", "Led Zeppelin", "David Bowie", "Fleetwood Mac",
    "Michael Jackson", "Queen", "The Rolling Stones", "Oasis", "Portishead",
    "Massive Attack", "Beastie Boys", "The Prodigy",
]
# docker compose exec -e PER_ARTIST=2 -T seekr python < unown-popular.py
PER_ARTIST = int(os.environ.get("PER_ARTIST", "4"))

# SEEKR_DB_PATH, not /data/seekr.db -- /data holds a stale copy and a
# seed backup, and writing there changes nothing the running Seekr reads.
conn = sqlite3.connect("/db/seekr.db", timeout=60)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA busy_timeout=60000")

# Clear the existing wanted set so the load is exactly what this script picks.
conn.execute("UPDATE albums SET wanted=0 WHERE wanted=1")

picked = []
for name in ARTISTS:
    rows = conn.execute(
        """
        SELECT al.id, ar.name AS artist, al.title
        FROM albums al JOIN artists ar ON ar.id = al.artist_id
        WHERE ar.name = ? COLLATE NOCASE
          AND al.release_type = 'Album'
        GROUP BY al.normalized_title
        ORDER BY al.id
        LIMIT ?
        """,
        (name, PER_ARTIST),
    ).fetchall()
    for r in rows:
        picked.append((r["id"], r["artist"], r["title"]))

ids = [p[0] for p in picked]
if ids:
    marks = ",".join("?" for _ in ids)
    conn.execute(
        f"UPDATE albums SET owned=0, wanted=1, monitored=1 WHERE id IN ({marks})",
        ids,
    )
    # A claim on one of these from an earlier run would hide it from every
    # stack; this set is meant to be claimable the moment the daemons ask.
    conn.execute(f"DELETE FROM album_claims WHERE album_id IN ({marks})", ids)
conn.commit()

total = conn.execute(
    "SELECT COUNT(*) FROM albums WHERE wanted=1 AND monitored=1 AND owned=0"
).fetchone()[0]
print(f"marked {len(picked)} album(s) wanted; queue is now {total}")
for aid, artist, title in picked:
    print(f"  {aid}  {artist} - {title}")
