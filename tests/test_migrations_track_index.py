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


class TrackSearchTriggerTest(unittest.TestCase):
    """m042's triggers. They exist instead of Python-side refresh calls for
    the reason m021 gives about album_search: a trigger cannot be forgotten
    by a writer added later."""

    def _hits(self, conn, match):
        return [r["rowid"] for r in conn.execute(
            "SELECT rowid FROM track_search WHERE track_search MATCH ?",
            (match,))]

    def test_insert_indexes_the_row(self):
        conn = _conn()
        _tag(conn)
        self.assertEqual(len(self._hits(conn, '"Everything"')), 1)

    def test_the_album_and_artist_are_indexed_alongside_the_title(self):
        conn = _conn()
        _tag(conn)
        self.assertEqual(len(self._hits(conn, '"Kid A"')), 1)
        self.assertEqual(len(self._hits(conn, '"Radiohead"')), 1)

    def test_delete_removes_the_row(self):
        conn = _conn()
        _tag(conn)
        conn.execute("DELETE FROM album_track_tags WHERE album_id = 10")
        self.assertEqual(self._hits(conn, '"Everything"'), [])

    def test_the_cascade_from_albums_also_clears_the_index(self):
        # The FK cascade fires the row-level AFTER DELETE trigger, so the FTS
        # must not be left holding rows for a deleted album.
        conn = _conn()
        _tag(conn)
        conn.execute("DELETE FROM albums WHERE id = 10")
        self.assertEqual(self._hits(conn, '"Everything"'), [])

    def test_updating_the_title_reindexes(self):
        conn = _conn()
        _tag(conn)
        conn.execute(
            "UPDATE album_track_tags SET title = 'Idioteque' "
            "WHERE album_id = 10"
        )
        self.assertEqual(self._hits(conn, '"Everything"'), [])
        self.assertEqual(len(self._hits(conn, '"Idioteque"')), 1)

    def test_renaming_the_album_reindexes_its_tracks(self):
        # Denormalised columns go stale on a rename; m021 solves exactly this
        # for album_search and this mirrors it.
        conn = _conn()
        _tag(conn)
        conn.execute("UPDATE albums SET title = 'Amnesiac' WHERE id = 10")
        self.assertEqual(self._hits(conn, '"Kid A"'), [])
        self.assertEqual(len(self._hits(conn, '"Amnesiac"')), 1)

    def test_renaming_the_artist_reindexes_their_tracks(self):
        # track_artist is deliberately something else: it is the FILE's own
        # tag, and renaming the library's artist row must NOT rewrite it —
        # nothing retagged the file. Leaving it as 'Radiohead' would make
        # this assertion pass or fail on the wrong column.
        conn = _conn()
        _tag(conn, track_artist="Thom Yorke")
        conn.execute("UPDATE artists SET name = 'On A Friday' WHERE id = 1")
        self.assertEqual(self._hits(conn, '"Radiohead"'), [])
        self.assertEqual(len(self._hits(conn, '"On A Friday"')), 1)
        # The file's own tag is untouched by the library rename.
        self.assertEqual(len(self._hits(conn, '"Thom Yorke"')), 1)

    def test_a_null_title_indexes_as_empty_rather_than_failing(self):
        conn = _conn()
        _tag(conn, title=None, track_artist=None)
        # Still findable by its album, which is the point of denormalising.
        self.assertEqual(len(self._hits(conn, '"Kid A"')), 1)


class TitleTriggersSkipUnchangedTest(unittest.TestCase):
    """m049: the albums title triggers fire only on a real change.

    SQLite fires `AFTER UPDATE OF title` whenever title is in the SET list,
    and db.upsert_albums' conflict arm always sets it -- so before m049 every
    re-synced album rewrote its album_search row and every track_search row
    of its tags.

    Observed through the statement trace, which reports the FTS5 shadow-table
    statements a write runs. `total_changes` cannot show it: FTS5 buffers
    inserts and flushes them during whatever statement comes NEXT, so the
    count moves on a no-op update too.
    """

    @staticmethod
    def _content_writes(conn, sql):
        seen: list[str] = []
        conn.set_trace_callback(seen.append)
        try:
            conn.execute(sql)
        finally:
            conn.set_trace_callback(None)
        return [s for s in seen if "_search_content" in s]

    def test_an_unchanged_title_rewrites_no_index_row(self):
        conn = _conn()
        _tag(conn)
        self.assertEqual(self._content_writes(
            conn, "UPDATE albums SET title = 'Kid A' WHERE id = 10"), [])

    def test_the_probe_does_see_a_rename(self):
        # Guards the test above against passing because the trace shows
        # nothing at all.
        conn = _conn()
        _tag(conn)
        writes = self._content_writes(
            conn, "UPDATE albums SET title = 'Amnesiac' WHERE id = 10")
        self.assertTrue(any("album_search_content" in w for w in writes))
        self.assertTrue(any("track_search_content" in w for w in writes))

    def test_a_real_rename_still_reindexes_both_tables(self):
        conn = _conn()
        _tag(conn)
        conn.execute("UPDATE albums SET title = 'Amnesiac' WHERE id = 10")
        self.assertEqual(
            conn.execute("SELECT count(*) FROM album_search "
                         "WHERE album_search MATCH '\"Amnesiac\"'").fetchone()[0],
            1)
        self.assertEqual(
            conn.execute("SELECT count(*) FROM track_search "
                         "WHERE track_search MATCH 'album_title:\"Amnesiac\"'"
                         ).fetchone()[0],
            1)

    def test_moving_the_album_to_another_artist_still_reindexes(self):
        conn = _conn()
        _tag(conn)
        conn.execute(
            "INSERT INTO artists (id, name, normalized_name, source, "
            "source_artist_id, monitor_mode, added_at) VALUES (2, 'Atoms', "
            "'atoms', 'discogs', '2', 'all', '2020-01-01')")
        conn.execute("UPDATE albums SET artist_id = 2 WHERE id = 10")
        self.assertEqual(
            conn.execute("SELECT artist_name FROM album_search WHERE rowid = 10"
                         ).fetchone()[0],
            "Atoms")
