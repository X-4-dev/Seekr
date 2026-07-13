"""Tests for migrations.run() — the migration runner's bookkeeping:
idempotency, the legacy 2-tuple entry form, and the self-managed
(manages_own_tx) branch including the "forgot to record" safety net."""

from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

import migrations


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    return c


class RunTest(unittest.TestCase):
    def _applied(self, conn):
        return {
            r["name"] for r in conn.execute("SELECT name FROM schema_migrations")
        }

    def test_managed_migration_recorded(self):
        calls = []
        entry = ("m_test", lambda conn: calls.append("ran"), False)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertEqual(calls, ["ran"])
        self.assertIn("m_test", self._applied(conn))

    def test_idempotent_skips_already_applied(self):
        calls = []
        entry = ("m_once", lambda conn: calls.append(1), False)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
            migrations.run(conn)  # second pass must not re-run
        self.assertEqual(calls, [1])

    def test_legacy_two_tuple_form(self):
        entry = ("m_legacy", lambda conn: None)  # 2-tuple, no manages_own_tx
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertIn("m_legacy", self._applied(conn))

    def test_self_managed_records_itself(self):
        def fn(conn):
            with conn:
                migrations._record(conn, "m_self")

        entry = ("m_self", fn, True)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertIn("m_self", self._applied(conn))

    def test_self_managed_safety_net_records_when_forgotten(self):
        # manages_own_tx=True but the fn neglects to _record itself — the
        # runner's safety net must still mark it applied.
        entry = ("m_forgot", lambda conn: None, True)
        with patch.object(migrations, "MIGRATIONS", [entry]):
            conn = _conn()
            migrations.run(conn)
        self.assertIn("m_forgot", self._applied(conn))


class SchemaTest(unittest.TestCase):
    """Spot checks against the real MIGRATIONS list on a fresh DB."""

    def test_artists_name_index_created(self):
        conn = _conn()
        migrations.run(conn)
        names = {
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        self.assertIn("idx_artists_name", names)

    def test_m006_adds_artist_meta_columns(self):
        conn = _conn()
        migrations.run(conn)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(artists)")}
        self.assertLessEqual({"image", "bio_source", "meta_synced_at"}, cols)

    def test_m006_applies_to_pre_existing_db(self):
        # A DB created before m006 (migrations 001-005 applied) must gain
        # the new columns on the next run without disturbing data.
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:5]):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "added_at) VALUES ('discogs', '1', 'A', 't')"
            )
        migrations.run(conn)
        row = conn.execute("SELECT * FROM artists").fetchone()
        self.assertEqual(row["name"], "A")
        self.assertIsNone(row["image"])
        self.assertIsNone(row["meta_synced_at"])

    def test_m009_renames_users_role_to_user(self):
        # A DB from the build that shipped the middle role as "users" must
        # have those rows renamed, or the auth middleware (which logs out
        # unknown roles) would lock the accounts out.
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:8]):
            migrations.run(conn)  # through 008_users, before the rename
        with conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, created_at) "
                "VALUES ('m', 'h', 'users', 't'), ('d', 'h', 'downloader', 't')"
            )
        migrations.run(conn)
        roles = dict(conn.execute("SELECT username, role FROM users"))
        self.assertEqual(roles, {"m": "user", "d": "downloader"})

    def test_m012_backfills_name_from_username(self):
        # A DB created before m012 has users without a display name. The
        # migration adds a NOT NULL `name` column (DEFAULT '' so the ALTER
        # succeeds on existing rows) and must backfill each account's name
        # from its username, since every account now requires a non-empty
        # display name.
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:11]):
            migrations.run(conn)  # through 011, before the name column
        with conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, created_at) "
                "VALUES ('alice', 'h', 'admin', 't'), ('bob', 'h', 'user', 't')"
            )
        migrations.run(conn)
        names = dict(conn.execute("SELECT username, name FROM users"))
        self.assertEqual(names, {"alice": "alice", "bob": "bob"})

    def test_m016_adds_disabled_column_defaulting_active(self):
        # A DB created before m016 has users with no `disabled` column. The
        # migration must add it and leave every existing account active
        # (disabled = 0) so a rollout doesn't lock anyone out.
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:15]):
            migrations.run(conn)  # through 015, before the disabled column
        with conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, name, "
                "created_at) VALUES ('alice', 'h', 'admin', 'Alice', 't')"
            )
        migrations.run(conn)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        self.assertIn("disabled", cols)
        row = conn.execute("SELECT disabled FROM users").fetchone()
        self.assertEqual(row["disabled"], 0)

    def test_m002_tolerates_pre_existing_duplicate_cross_refs(self):
        """A DB that lived through the pre-m002 race holds the very
        duplicates m002 guards against; the migration must clear the
        newer rows' cross-refs (keeping the oldest claim) instead of
        letting CREATE UNIQUE INDEX fail and brick startup."""
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:1]):
            migrations.run(conn)  # schema only — no unique cross-ref indexes
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "mb_id, added_at) VALUES ('discogs', '1', 'A', 'uuid-1', 't')"
            )
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "mb_id, added_at) "
                "VALUES ('musicbrainz', 'uuid-1', 'A', 'uuid-1', 't')"
            )
        migrations.run(conn)  # applies 002+ — must not raise
        rows = conn.execute(
            "SELECT mb_id FROM artists ORDER BY id"
        ).fetchall()
        self.assertEqual(rows[0]["mb_id"], "uuid-1")  # oldest keeps the ref
        self.assertIsNone(rows[1]["mb_id"])           # duplicate cleared
        # And the unique index is in place afterwards.
        names = {
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        self.assertIn("idx_artists_mb_id", names)


if __name__ == "__main__":
    unittest.main()
