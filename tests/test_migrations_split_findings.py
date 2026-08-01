"""m024: the split-finding table, and the dismissal rule baked into its key."""

import sqlite3
import unittest

import migrations


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


class M024Test(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")

    def tearDown(self):
        self.conn.close()

    def _artist(self):
        self.conn.execute(
            "INSERT INTO artists (id, source, source_artist_id, name, "
            "normalized_name, monitor_mode, added_at) VALUES "
            "(1, 'deezer', '410770', 'Culture Shock', 'culture shock', "
            "'all', '2026-08-01')"
        )

    def test_fresh_database_has_the_table(self):
        migrations.run(self.conn)
        self.assertEqual(
            _columns(self.conn, "artist_split_findings"),
            {"artist_id", "signature", "detected_at", "evidence",
             "dismissed_at"},
        )

    def test_upgrade_from_m023_adds_it(self):
        # Build a database at m023 exactly the way a real one gets there:
        # apply each migration AND record it, so migrations.run() below sees
        # them as done and applies only the new one. Running fn() without
        # _record() would make run() re-apply everything and fail on a
        # duplicate column long before it reached m024.
        migrations._ensure_migrations_table(self.conn)
        for name, fn, _ in migrations.MIGRATIONS:
            if name == "024_artist_split_findings":
                break
            with self.conn:
                fn(self.conn)
                migrations._record(self.conn, name)
        self.assertNotIn("artist_split_findings", _tables(self.conn))

        migrations.run(self.conn)
        self.assertIn("artist_split_findings", _tables(self.conn))

    def test_finding_cascades_when_the_artist_goes(self):
        migrations.run(self.conn)
        self._artist()
        self.conn.execute(
            "INSERT INTO artist_split_findings "
            "(artist_id, signature, detected_at, evidence) "
            "VALUES (1, 'deezer:410770|musicbrainz:punk', '2026-08-01', '{}')"
        )
        self.conn.execute("DELETE FROM artists WHERE id = 1")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM artist_split_findings").fetchone()[0],
            0,
        )

    def test_one_finding_per_artist(self):
        migrations.run(self.conn)
        self._artist()
        self.conn.execute(
            "INSERT INTO artist_split_findings "
            "(artist_id, signature, detected_at, evidence) "
            "VALUES (1, 'a', '2026-08-01', '{}')"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO artist_split_findings "
                "(artist_id, signature, detected_at, evidence) "
                "VALUES (1, 'b', '2026-08-01', '{}')"
            )


if __name__ == "__main__":
    unittest.main()
