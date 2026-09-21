"""Tests for m041/m042 — the on-disk track index and its FTS5 mirror.

The index is keyed exactly as `album_files` is, (album_id, relpath), but it
deliberately has NO foreign key to that table: `set_album_files_bulk` deletes
an album's manifest rows wholesale on every scan that touches it, and a
cascade from there would destroy an index built by an earlier run. The test
that matters most here is `test_a_manifest_rewrite_leaves_the_index_alone`.
"""

from __future__ import annotations

import sqlite3
import unittest

import migrations


def _conn() -> sqlite3.Connection:
    """A fully migrated in-memory DB holding one artist and one owned album.

    Foreign keys are ON: the cascade from `albums` is part of what these
    tests assert, and SQLite leaves FK enforcement off by default.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    migrations.run(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO artists (id, name, normalized_name, source, "
        "source_artist_id, monitor_mode, added_at) VALUES (1, 'Radiohead', "
        "'radiohead', 'discogs', '1', 'all', '2020-01-01')"
    )
    conn.execute(
        "INSERT INTO albums (id, artist_id, title, normalized_title, "
        "release_type, source, source_priority, owned, added_at) VALUES "
        "(10, 1, 'Kid A', 'kid a', 'Album', 'discogs', 0, 1, '2020-01-01')"
    )
    return conn


def _tag(conn, album_id=10, relpath="01 Everything In Its Right Place.flac",
         title="Everything In Its Right Place", track_artist="Radiohead",
         disc_no=1, track_no=1, duration_s=251):
    conn.execute(
        "INSERT INTO album_track_tags (album_id, relpath, title, "
        "track_artist, disc_no, track_no, duration_s) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (album_id, relpath, title, track_artist, disc_no, track_no, duration_s),
    )


class AlbumTrackTagsSchemaTest(unittest.TestCase):
    def test_the_table_exists_after_migration(self):
        conn = _conn()
        cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(album_track_tags)")}
        self.assertEqual(
            cols,
            {"album_id", "relpath", "title", "track_artist",
             "disc_no", "track_no", "duration_s"},
        )

    def test_every_tag_column_is_nullable_and_undefaulted(self):
        # m029's rule: a DEFAULT 0 would make an unindexed track a
        # zero-second one, and zero compares equal to zero.
        conn = _conn()
        for row in conn.execute("PRAGMA table_info(album_track_tags)"):
            if row["name"] in ("album_id", "relpath"):
                continue
            self.assertEqual(row["notnull"], 0, row["name"])
            self.assertIsNone(row["dflt_value"], row["name"])

    def test_album_id_and_relpath_are_the_primary_key(self):
        conn = _conn()
        _tag(conn)
        with self.assertRaises(sqlite3.IntegrityError):
            _tag(conn)

    def test_deleting_the_album_cascades_to_its_tags(self):
        conn = _conn()
        _tag(conn)
        conn.execute("DELETE FROM albums WHERE id = 10")
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM album_track_tags").fetchone()[0],
            0,
        )

    def test_a_manifest_rewrite_leaves_the_index_alone(self):
        # The whole reason there is no FK to album_files: this DELETE runs on
        # every scan that writes a manifest, including scans with the index
        # flag off.
        conn = _conn()
        conn.execute(
            "INSERT INTO album_files (album_id, relpath, size, mtime) "
            "VALUES (10, '01 Everything In Its Right Place.flac', 1, 1.0)"
        )
        _tag(conn)
        conn.execute("DELETE FROM album_files WHERE album_id = 10")
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM album_track_tags").fetchone()[0],
            1,
        )
