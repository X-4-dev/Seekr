"""Force a real transfer test.

The production library already owns every famous studio album, and the unowned
residual for those artists is promos/interviews/EPKs that Soulseek cannot find.
So: take a handful of very findable albums, flip them unowned + wanted, and let
the pipeline re-acquire them. Records the ids so ownership can be restored.
"""
import json
import os
import sqlite3

DB = os.environ.get("SEEKR_DB_PATH", "/db/seekr.db")

WANT = [
    ("Daft Punk", "Discovery"),
    ("Nirvana", "Nevermind"),
    ("Radiohead", "OK Computer"),
    ("Pink Floyd", "The Dark Side of the Moon"),
    ("Queen", "A Night at the Opera"),
    ("Michael Jackson", "Thriller"),
    ("Fleetwood Mac", "Rumours"),
    ("Depeche Mode", "Violator"),
]

conn = sqlite3.connect(DB, timeout=60)
conn.execute("PRAGMA busy_timeout=60000")
conn.execute("UPDATE albums SET wanted=0 WHERE wanted=1")

flipped = []
for artist, title in WANT:
    row = conn.execute(
        """
        SELECT al.id, al.title, al.year, al.owned, ar.name
          FROM albums al JOIN artists ar ON ar.id = al.artist_id
         WHERE lower(ar.name) = lower(?) AND lower(al.title) = lower(?)
           AND al.release_type = 'Album'
         ORDER BY al.owned DESC, al.year
         LIMIT 1
        """,
        (artist, title),
    ).fetchone()
    if not row:
        print(f"  MISS  {artist} - {title}")
        continue
    aid, t, y, owned, an = row
    conn.execute(
        "UPDATE albums SET owned=0, wanted=1, monitored=1 WHERE id=?", (aid,))
    flipped.append({"id": aid, "artist": an, "title": t, "was_owned": owned})
    print(f"  WANT  [{aid}] {an} - {t} ({y})  was_owned={owned}")

conn.commit()
n = conn.execute(
    "SELECT count(*) FROM albums WHERE wanted=1 AND monitored=1 AND owned=0"
).fetchone()[0]
print(f"\neligible-wanted={n}")
with open("/data/pipeline_test_albums.json", "w") as fh:
    json.dump(flipped, fh, indent=2)
print("recorded -> /data/pipeline_test_albums.json")
conn.close()
