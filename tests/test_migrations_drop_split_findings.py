"""m030: the split-finding table goes, and takes nothing else with it.

m024 created it and m030 drops it, so a fresh database builds the table and
removes it one step later — migrations are replayed, not rewritten. What is
worth asserting is the end state, and that the drop reaches a database that
actually holds findings, which is the only shape the production upgrade has.
"""

import sqlite3
import unittest

import migrations


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _indexes(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}


class M030Test(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")

    def tearDown(self):
        self.conn.close()

    def _at_m029(self):
        """A database exactly at m029, built the way a real one gets there.

        Each migration is applied AND recorded, so migrations.run() below sees
        them as done and applies only the new one. Running fn() without
        _record() would make run() re-apply everything from the start.
        """
        migrations._ensure_migrations_table(self.conn)
        for name, fn, _ in migrations.MIGRATIONS:
            if name == "030_drop_artist_split_findings":
                break
            with self.conn:
                fn(self.conn)
                migrations._record(self.conn, name)

    def test_fresh_database_does_not_have_the_table(self):
        migrations.run(self.conn)
        self.assertNotIn("artist_split_findings", _tables(self.conn))
        self.assertNotIn("idx_split_findings_open", _indexes(self.conn))

    def test_upgrade_drops_a_table_holding_findings(self):
        self._at_m029()
        self.assertIn("artist_split_findings", _tables(self.conn))
        self.conn.execute(
            "INSERT INTO artists (id, source, source_artist_id, name, "
            "normalized_name, monitor_mode, added_at) VALUES "
            "(1, 'deezer', '410770', 'Culture Shock', 'culture shock', "
            "'all', '2026-08-01')"
        )
        self.conn.execute(
            "INSERT INTO artist_split_findings "
            "(artist_id, signature, detected_at, evidence) "
            "VALUES (1, 'deezer:410770|musicbrainz:punk', '2026-08-01', '{}')"
        )
        self.conn.commit()

        migrations.run(self.conn)

        self.assertNotIn("artist_split_findings", _tables(self.conn))
        self.assertNotIn("idx_split_findings_open", _indexes(self.conn))
        # The artist the finding pointed at is untouched: this drops an
        # observation about a row, never the row.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0], 1)

    def test_running_twice_is_a_no_op(self):
        migrations.run(self.conn)
        migrations.run(self.conn)
        self.assertNotIn("artist_split_findings", _tables(self.conn))


if __name__ == "__main__":
    unittest.main()
