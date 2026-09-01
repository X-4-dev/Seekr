#!/usr/bin/env python3
"""The cross-stack collision fixture, built inside the seekr container.

Two DUPLICATE ARTIST ROWS for one real artist, each carrying an album of the
same title. That is the shape that actually produces the collision -- sync.py's
unguarded mb_id name resolve produced 73 such overlapping groups in production
-- and it is the only shape that CAN: albums carries
UNIQUE(artist_id, normalized_title), so two albums of one title under ONE artist
row cannot exist, and a guard fixture built on that impossible shape passes
while guarding nothing.

The two artist rows are legitimately distinct because artists is
UNIQUE(source, source_artist_id): one name may exist once per source.

Through db's own helpers rather than raw INSERTs, because artists requires
source/source_artist_id/added_at under a CHECK constraint and albums requires
release_type/source/source_priority under another. These are the same calls
tests/test_album_claims.py uses.

    python /tmp/fleet_fixture.py make   # prints the two album ids
    python /tmp/fleet_fixture.py drop
"""
import os
import sys

from db import Database

NAME = "ZZZ Probe Collision Artist"
TITLE = "ZZZ Probe Collision Album"
SOURCE_IDS = (("discogs", "zzz-probe-1"), ("musicbrainz", "zzz-probe-2"))


def make(d: Database) -> list[int]:
    ids = []
    for source, sid in SOURCE_IDS:
        artist_id, _created = d.add_artist(
            source=source, source_artist_id=sid, name=NAME, monitor_mode="all")
        # HEAD OF THE QUEUE. _WANTED_ORDER_BY sorts
        # `(ar.priority IS NULL) ASC, ar.priority ASC` first, so a non-NULL
        # priority outranks every FIFO row. Without it the fixture is the
        # NEWEST artist and therefore LAST, so a claim would only reach it
        # while the wanted list happened to be shorter than the endpoint's
        # limit cap of 500 -- the probe would pass today and start failing
        # on a bigger queue, for a reason unrelated to the guard.
        with d._tx() as conn:
            conn.execute("UPDATE artists SET priority = 0 WHERE id = ?", (artist_id,))
        d.upsert_albums(artist_id, [{
            "title": TITLE, "year": 2000, "thumb": None,
            "release_type": "Album", "source": source, "source_priority": 0,
            "discogs_master_id": None, "discogs_release_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = next(r["id"] for r in d.get_albums_for_artist(artist_id)
                        if r["title"] == TITLE)
        d.set_album_wanted(album_id, True)
        ids.append(album_id)
    return ids


def drop(d: Database) -> None:
    # albums cascade from artists and album_claims cascade from albums;
    # db._connect sets PRAGMA foreign_keys=ON, so one delete is enough.
    with d._tx() as conn:
        conn.execute(
            "DELETE FROM artists WHERE source_artist_id IN (?, ?)",
            tuple(sid for _src, sid in SOURCE_IDS))


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    d = Database(os.environ["SEEKR_DB_PATH"])
    try:
        if action == "make":
            print(" ".join(str(i) for i in make(d)))
        elif action == "drop":
            drop(d)
        else:
            raise SystemExit("usage: fleet_fixture.py make|drop")
    finally:
        d.close()
