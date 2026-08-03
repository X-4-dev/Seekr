"""Schema tests for m026 album_provenance.

The table is the order of `albums` itself (1.93M rows implied by today's
catalogue), so its key and index set are load-bearing, not incidental.
"""

from __future__ import annotations

import sqlite3
import unittest

import migrations


def _migrated() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    migrations.run(conn)
    return conn


class AlbumProvenanceSchemaTest(unittest.TestCase):
    def setUp(self):
        self.conn = _migrated()
        self.conn.execute(
            "INSERT INTO artists (source, source_artist_id, name, "
            "normalized_name, added_at) VALUES ('musicbrainz','a','A','a','x')"
        )
        self.conn.execute(
            "INSERT INTO albums (artist_id, title, normalized_title, "
            "release_type, source, source_priority, added_at) "
            "VALUES (1,'T','t','Album','musicbrainz',1,'x')"
        )

    def tearDown(self):
        self.conn.close()

    def test_table_exists_with_expected_columns(self):
        cols = {
            r["name"] for r in
            self.conn.execute("PRAGMA table_info(album_provenance)")
        }
        self.assertEqual(cols, {
            "album_id", "source", "source_artist_id",
            "origin", "quarantined", "first_seen",
        })

    def test_one_album_holds_several_sources(self):
        """The whole point: an album row COALESCEs ids from several sources,
        so it must be able to record each one it arrived under."""
        for source, sid in (("musicbrainz", "mb-1"), ("deezer", "77"),
                            ("discogs", "88")):
            self.conn.execute(
                "INSERT INTO album_provenance (album_id, source, "
                "source_artist_id, origin, quarantined, first_seen) "
                "VALUES (1,?,?,'sync',0,'x')", (source, sid))
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM album_provenance").fetchone()[0], 3)

    def test_same_source_two_ids_coexist(self):
        """An artist's id changing must not overwrite the record of what the
        album previously arrived under — that record is what a retraction
        keys on."""
        self.conn.execute(
            "INSERT INTO album_provenance VALUES (1,'deezer','77','sync',0,'x')")
        self.conn.execute(
            "INSERT INTO album_provenance VALUES (1,'deezer','99','sync',0,'x')")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM album_provenance").fetchone()[0], 2)

    def test_duplicate_key_conflicts(self):
        self.conn.execute(
            "INSERT INTO album_provenance VALUES (1,'deezer','77','sync',0,'x')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO album_provenance "
                "VALUES (1,'deezer','77','files',0,'y')")

    def test_deleting_the_album_cascades(self):
        self.conn.execute(
            "INSERT INTO album_provenance VALUES (1,'deezer','77','sync',0,'x')")
        self.conn.execute("DELETE FROM albums WHERE id = 1")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM album_provenance").fetchone()[0], 0)

    def test_reverse_index_exists(self):
        """"Which albums arrived under (deezer, 77)?" is the retraction query
        and must not scan a 1.9M-row table."""
        plan = self.conn.execute(
            "EXPLAIN QUERY PLAN SELECT album_id FROM album_provenance "
            "WHERE source = 'deezer' AND source_artist_id = '77'"
        ).fetchall()
        self.assertTrue(
            any("idx_album_provenance_artist" in str(tuple(r)) for r in plan),
            f"expected the reverse index to be used, got: {[tuple(r) for r in plan]}",
        )

    def test_quarantined_defaults_to_zero(self):
        self.conn.execute(
            "INSERT INTO album_provenance (album_id, source, source_artist_id,"
            " origin, first_seen) VALUES (1,'deezer','77','sync','x')")
        self.assertEqual(
            self.conn.execute(
                "SELECT quarantined FROM album_provenance").fetchone()[0], 0)

    def test_migration_is_idempotent(self):
        migrations.run(self.conn)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM schema_migrations "
                "WHERE name = '026_album_provenance'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
