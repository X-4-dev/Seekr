"""Stack self-registration: schema, collision rule, validators. Design D7-D10, D16."""
import sqlite3
import unittest

import migrations


class TestM039(unittest.TestCase):
    def _migrated(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        return conn

    def _cols(self, conn):
        return {r["name"]: r for r in
                conn.execute("PRAGMA table_info(download_workers)").fetchall()}

    def test_m039_adds_four_columns(self):
        cols = self._cols(self._migrated())
        for name in ("instance_id", "departed_at", "host_key", "last_checkin"):
            self.assertIn(name, cols, f"m039 must add {name}")

    def test_instance_id_and_host_key_default_to_empty_string(self):
        # '' is ADOPTABLE. An operator row registered before this feature must
        # be claimable by the first check-in presenting its name, or the
        # production stack loses its first_seen and its alert history.
        cols = self._cols(self._migrated())
        for name in ("instance_id", "host_key"):
            self.assertEqual(cols[name]["notnull"], 1, f"{name} must be NOT NULL")
            self.assertEqual(cols[name]["dflt_value"], "''",
                             f"{name} must default to the empty string")

    def test_departed_at_and_last_checkin_are_nullable(self):
        # NULL departed_at means PRESENT. NULL last_checkin means never checked
        # in -- which is NOT evidence of silence, so the expiry sweep skips it.
        cols = self._cols(self._migrated())
        for name in ("departed_at", "last_checkin"):
            self.assertEqual(cols[name]["notnull"], 0, f"{name} must be nullable")

    def test_an_existing_operator_row_survives_with_an_empty_instance_id(self):
        # The adoption path, asserted against a row that existed BEFORE m039.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        conn.execute(
            "INSERT INTO download_workers (name, base_url, api_key, enabled,"
            " first_seen, last_seen) VALUES ('stack1', 'http://h:8265', 'k', 1,"
            " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')")
        row = conn.execute(
            "SELECT * FROM download_workers WHERE name = 'stack1'").fetchone()
        self.assertEqual(row["instance_id"], "")
        self.assertIsNone(row["departed_at"])
        self.assertIsNone(row["last_checkin"])


if __name__ == "__main__":
    unittest.main()
