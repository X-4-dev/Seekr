"""Tests for m021 — the album search index. Covers the backfill and each
trigger that keeps the FTS5 table in step with `albums`/`artists`. These
triggers exist instead of Python-side refresh calls precisely because
`albums` has ~20 write sites; a trigger cannot be forgotten by a new one."""

from __future__ import annotations

import sqlite3
import unittest

import migrations


def _seeded_conn() -> sqlite3.Connection:
    """A DB migrated to m020, holding one artist and two albums, so the m021
    backfill has something to index."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    upto = []
    for entry in migrations.MIGRATIONS:
        upto.append(entry)
        if entry[0] == "020_album_release_key":
            break
    original = migrations.MIGRATIONS
    try:
        migrations.MIGRATIONS = upto
        migrations.run(conn)
    finally:
        migrations.MIGRATIONS = original
    conn.execute(
        "INSERT INTO artists (id, name, normalized_name, source, "
        "source_artist_id, monitor_mode, added_at) VALUES (1, 'Radiohead', "
        "'radiohead', 'discogs', '1', 'all', '2020-01-01')"
    )
    conn.execute(
        "INSERT INTO albums (id, artist_id, title, normalized_title, "
        "release_type, source, source_priority, added_at) VALUES "
        "(10, 1, 'Kid A', 'kid a', 'Album', 'discogs', 0, '2020-01-01')"
    )
    conn.execute(
        "INSERT INTO albums (id, artist_id, title, normalized_title, "
        "release_type, source, source_priority, added_at) VALUES "
        "(11, 1, 'OK Computer', 'ok computer', 'Album', 'discogs', 0, "
        "'2020-01-01')"
    )
    conn.commit()
    return conn


def _search(conn, term):
    return {
        r["rowid"]
        for r in conn.execute(
            "SELECT rowid FROM album_search WHERE album_search MATCH ?", (term,)
        )
    }


class AlbumSearchIndexTest(unittest.TestCase):
    def setUp(self):
        self.conn = _seeded_conn()
        migrations.run(self.conn)  # applies m021 over the seeded rows

    def test_backfill_indexes_existing_rows(self):
        self.assertEqual(_search(self.conn, "kid"), {10})
        self.assertEqual(_search(self.conn, "computer"), {11})

    def test_artist_name_is_searchable(self):
        self.assertEqual(_search(self.conn, "radiohead"), {10, 11})

    def test_word_order_does_not_matter(self):
        self.assertEqual(_search(self.conn, "computer ok"), {11})

    def test_insert_trigger_indexes_new_album(self):
        self.conn.execute(
            "INSERT INTO albums (id, artist_id, title, normalized_title, "
            "release_type, source, source_priority, added_at) VALUES "
            "(12, 1, 'Amnesiac', 'amnesiac', 'Album', 'discogs', 0, "
            "'2020-01-01')"
        )
        self.assertEqual(_search(self.conn, "amnesiac"), {12})

    def test_delete_trigger_removes_row(self):
        self.conn.execute("DELETE FROM albums WHERE id = 10")
        self.assertEqual(_search(self.conn, "kid"), set())

    def test_title_update_trigger_reindexes(self):
        self.conn.execute("UPDATE albums SET title = 'Hail to the Thief' "
                          "WHERE id = 10")
        self.assertEqual(_search(self.conn, "kid"), set())
        self.assertEqual(_search(self.conn, "thief"), {10})

    def test_unrelated_column_update_does_not_disturb_index(self):
        self.conn.execute("UPDATE albums SET wanted = 1 WHERE id = 10")
        self.assertEqual(_search(self.conn, "kid"), {10})

    def test_artist_rename_reindexes_that_artists_albums(self):
        self.conn.execute("UPDATE artists SET name = 'On A Friday' WHERE id = 1")
        self.assertEqual(_search(self.conn, "radiohead"), set())
        self.assertEqual(_search(self.conn, "friday"), {10, 11})

    def test_migration_is_idempotent(self):
        migrations.run(self.conn)
        self.assertEqual(_search(self.conn, "kid"), {10})


if __name__ == "__main__":
    unittest.main()
