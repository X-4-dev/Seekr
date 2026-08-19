"""m029 — the track duration, persisted.

The three source parsers now read a duration each source was already sending
(Deezer integer seconds, Discogs "m:ss" text, MusicBrainz milliseconds), and
`RemoteTrack.duration_s` carries it. This is the column it lands in.

Nothing is back-filled. The value is not derivable from what is already
stored, and the next track sync of each album fills it from the payload that
was being fetched anyway — the same rule m025 records for
`discogs_release_id`, and for the same reason.
"""

from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

import migrations


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


class TrackDurationColumnTest(unittest.TestCase):
    def setUp(self):
        self.conn = _conn()
        migrations.run(self.conn)

    def test_the_column_exists(self):
        cols = {r["name"] for r in self.conn.execute(
            "PRAGMA table_xinfo(tracks)")}
        self.assertIn("duration_s", cols)

    def test_it_defaults_to_NULL_rather_than_zero(self):
        """NULL is "the source gave no duration"; 0 is a duration. A column
        defaulting to 0 would make every un-synced track claim to be zero
        seconds long and compare equal to every other one."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, added_at)"
                " VALUES ('discogs', '1', 'A', 't')")
            self.conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title,"
                " release_type, source, source_priority, added_at)"
                " VALUES (1, 'T', 't', 'Album', 'discogs', 0, 't')")
            self.conn.execute(
                "INSERT INTO tracks (album_id, medium_number, position, title)"
                " VALUES (1, 1, 1, 'One')")
        row = self.conn.execute(
            "SELECT duration_s FROM tracks").fetchone()
        self.assertIsNone(row["duration_s"])

    def test_it_applies_to_a_pre_existing_db_with_tracks(self):
        """A database populated before m029 must gain the column without
        losing the tracks already in it."""
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:28]):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, added_at)"
                " VALUES ('discogs', '1', 'A', 't')")
            conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title,"
                " release_type, source, source_priority, added_at)"
                " VALUES (1, 'T', 't', 'Album', 'discogs', 0, 't')")
            conn.execute(
                "INSERT INTO tracks (album_id, medium_number, position, title)"
                " VALUES (1, 1, 1, 'Existing')")
        migrations.run(conn)
        rows = conn.execute(
            "SELECT title, duration_s FROM tracks").fetchall()
        self.assertEqual([r["title"] for r in rows], ["Existing"])
        self.assertIsNone(rows[0]["duration_s"])

    def test_running_twice_is_a_no_op(self):
        migrations.run(self.conn)
        cols = [r["name"] for r in self.conn.execute(
            "PRAGMA table_xinfo(tracks)")]
        self.assertEqual(cols.count("duration_s"), 1)


if __name__ == "__main__":
    unittest.main()
