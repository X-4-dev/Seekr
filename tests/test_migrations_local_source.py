"""m033: the artists table admits source='local'.

The rebuild is the risk, not the CHECK: SQLite cannot alter a constraint in
place, so the table is dropped and recreated. These tests assert that nothing
else went with it -- the appended columns, the six indexes, the rename
trigger, the four child foreign keys, and the rows themselves.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import migrations


class LocalSourceMigrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = str(Path(self._tmp.name) / "m033.db")
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        # m033 rebuilds the artists table, so this fixture has to be on disk
        # rather than :memory: like the other migration tests. That means it
        # pays the migration runner's per-migration commit: ~1.8s on the
        # default rollback journal, ~0.10s under WAL with durability off.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=OFF")

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _seed_pre_m033(self):
        """Run every migration and plant one artist + one album."""
        migrations.run(self.conn)
        self.conn.execute(
            "INSERT INTO artists (source, source_artist_id, name, added_at,"
            " normalized_name) VALUES ('discogs', '1', 'Portishead', 'now',"
            " 'portishead')"
        )
        self.conn.execute(
            "INSERT INTO albums (artist_id, title, normalized_title,"
            " release_type, source, source_priority, added_at)"
            " VALUES (1, 'Dummy', 'dummy', 'Album', 'discogs', 0, 'now')"
        )
        self.conn.commit()

    def test_local_source_is_accepted(self):
        self._seed_pre_m033()
        self.conn.execute(
            "INSERT INTO artists (source, source_artist_id, name, added_at,"
            " normalized_name) VALUES ('local', 'various artists',"
            " 'Various Artists', 'now', 'various artists')"
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT source, name FROM artists WHERE source = 'local'"
        ).fetchone()
        self.assertEqual(row["name"], "Various Artists")

    def test_an_unknown_source_is_still_refused(self):
        self._seed_pre_m033()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO artists (source, source_artist_id, name,"
                " added_at, normalized_name) VALUES ('bogus', 'b', 'B',"
                " 'now', 'b')"
            )

    def test_rows_columns_indexes_and_trigger_survive(self):
        self._seed_pre_m033()
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0], 1)
        cols = {r["name"] for r in self.conn.execute(
            "PRAGMA table_info(artists)")}
        for c in ("image", "bio_source", "meta_synced_at", "normalized_name",
                  "priority", "mb_id_origin", "deezer_id_origin",
                  "discogs_id_origin"):
            self.assertIn(c, cols)
        names = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE tbl_name = 'artists'"
            " AND type IN ('index', 'trigger')")}
        for n in ("idx_artists_discogs_id", "idx_artists_mb_id",
                  "idx_artists_deezer_id", "idx_artists_name",
                  "idx_artists_normalized_name", "idx_artists_dead_probe",
                  "album_search_artist_rename"):
            self.assertIn(n, names)

    def test_child_foreign_keys_still_point_at_artists(self):
        self._seed_pre_m033()
        for table in ("albums", "artist_genres", "album_aliases",
                      "artist_similar"):
            sql = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (table,)
            ).fetchone()["sql"]
            with self.subTest(table=table):
                self.assertIn("REFERENCES artists(id)", sql)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check")
                         .fetchall(), [])
        self.assertEqual(self.conn.execute("PRAGMA integrity_check")
                         .fetchone()[0], "ok")

    def test_the_album_rename_trigger_still_fires(self):
        self._seed_pre_m033()
        self.conn.execute("UPDATE artists SET name = 'Portishead X'"
                          " WHERE id = 1")
        self.conn.commit()
        row = self.conn.execute(
            "SELECT artist_name FROM album_search WHERE rowid = 1").fetchone()
        self.assertEqual(row["artist_name"], "Portishead X")

    def test_migration_is_not_reapplied(self):
        self._seed_pre_m033()
        migrations.run(self.conn)  # second pass must be a no-op
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
