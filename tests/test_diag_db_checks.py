"""Tests for the seekr-diag db sweep (diagnostics/checks/db.py).

Each fixture DB is built by the real migrations runner and then seeded with
one specific defect; the matching check — and only that check — must trip.
Severity philosophy under test: FAIL for states the server cannot self-heal
(corruption, FK violations, missing migrations), WARN for drift the server
repairs on its own or operational smells (genre drift, stale wanted, admin
lockout risk).
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import migrations
from diagnostics.checks import db as db_checks

NOW = datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class DbSweepBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "seekr.db")
        conn = sqlite3.connect(self.db_path)
        # Migration bookkeeping commits once per migration, so on the default
        # rollback journal a fresh fixture DB costs ~1.8s of fsync -- more than
        # the checks being tested. `Database.init()` never pays this because it
        # opens WAL first; do the same here and drop durability entirely, which
        # a temp-directory fixture has no use for. Measured: 1.77s -> 0.10s.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        migrations.run(conn)
        conn.commit()
        conn.close()

    def conn(self, foreign_keys=True) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path)
        c.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        return c

    def run_sweep(self) -> dict:
        from diagnostics.checks import close_ctx
        ctx = db_checks.build_ctx(self.db_path)
        try:
            results = db_checks.REGISTRY.run(role="server", ctx=ctx)
        finally:
            close_ctx(ctx)
        return {r.name: r for r in results}

    def seed_artist(self, c, name="Artist", source_id="a1") -> int:
        cur = c.execute(
            "INSERT INTO artists (source, source_artist_id, name, "
            "normalized_name, added_at) VALUES ('discogs', ?, ?, ?, ?)",
            (source_id, name, name.lower(), _iso(NOW)))
        return cur.lastrowid

    def seed_album(self, c, artist_id, title="Album One", wanted=0,
                   added_at=None, artist_fk_ok=True) -> int:
        cur = c.execute(
            "INSERT INTO albums (artist_id, title, normalized_title, "
            "release_type, source, source_priority, wanted, added_at) "
            "VALUES (?, ?, ?, 'Album', 'discogs', 1, ?, ?)",
            (artist_id, title, title.lower(), wanted,
             _iso(added_at or NOW)))
        return cur.lastrowid


class CleanDbTest(DbSweepBase):
    def test_fresh_db_has_no_failures(self):
        results = self.run_sweep()
        expected = {"db-open", "integrity", "foreign-keys", "migrations",
                    "genre-drift", "stale-wanted", "admin-account",
                    "alias-shadow"}
        self.assertEqual(set(results), expected)
        failing = {n: r.status for n, r in results.items()
                   if r.status == "FAIL"}
        self.assertEqual(failing, {})

    def test_integrity_and_fk_ok_on_clean_db(self):
        results = self.run_sweep()
        self.assertEqual(results["integrity"].status, "OK")
        self.assertEqual(results["foreign-keys"].status, "OK")


class MissingDbTest(DbSweepBase):
    def test_missing_file_fails_open_and_skips_the_rest(self):
        os.remove(self.db_path)
        results = self.run_sweep()
        self.assertEqual(results["db-open"].status, "FAIL")
        for name, r in results.items():
            if name != "db-open":
                self.assertEqual(r.status, "SKIP", name)


class ForeignKeyTest(DbSweepBase):
    def test_orphan_album_trips_foreign_keys_check(self):
        c = self.conn(foreign_keys=False)
        self.seed_album(c, artist_id=999)
        c.commit(); c.close()
        results = self.run_sweep()
        self.assertEqual(results["foreign-keys"].status, "FAIL")
        self.assertIn("albums", " ".join(results["foreign-keys"].details))


class MigrationsTest(DbSweepBase):
    def test_missing_migration_row_fails_with_its_name(self):
        c = self.conn()
        c.execute("DELETE FROM schema_migrations "
                  "WHERE name = '018_artist_similar'")
        c.commit(); c.close()
        results = self.run_sweep()
        self.assertEqual(results["migrations"].status, "FAIL")
        self.assertIn("018_artist_similar",
                      results["migrations"].summary
                      + " ".join(results["migrations"].details))


class StaleWantedTest(DbSweepBase):
    def test_long_stuck_wanted_album_warns(self):
        c = self.conn()
        artist = self.seed_artist(c)
        self.seed_album(c, artist, wanted=1,
                        added_at=NOW - timedelta(days=90))
        c.commit(); c.close()
        results = self.run_sweep()
        self.assertEqual(results["stale-wanted"].status, "WARN")

    def test_fresh_wanted_album_is_ok(self):
        c = self.conn()
        artist = self.seed_artist(c)
        self.seed_album(c, artist, wanted=1, added_at=NOW)
        c.commit(); c.close()
        results = self.run_sweep()
        self.assertEqual(results["stale-wanted"].status, "OK")


class AdminAccountTest(DbSweepBase):
    def _add_user(self, c, role="admin", disabled=0):
        c.execute(
            "INSERT INTO users (username, password_hash, role, created_at, "
            "disabled) VALUES ('op', 'x', ?, ?, ?)",
            (role, _iso(NOW), disabled))

    def test_enabled_admin_is_ok(self):
        c = self.conn()
        self._add_user(c)
        c.commit(); c.close()
        self.assertEqual(self.run_sweep()["admin-account"].status, "OK")

    def test_all_admins_disabled_warns(self):
        c = self.conn()
        self._add_user(c, disabled=1)
        c.commit(); c.close()
        self.assertEqual(self.run_sweep()["admin-account"].status, "WARN")

    def test_no_users_at_all_warns(self):
        self.assertEqual(self.run_sweep()["admin-account"].status, "WARN")


class GenreDriftTest(DbSweepBase):
    def _seed_genre_data(self):
        c = self.conn()
        artist = self.seed_artist(c)
        album = self.seed_album(c, artist)
        c.execute("INSERT INTO genres (name, normalized_name) "
                  "VALUES ('Rock', 'rock')")
        genre = c.execute("SELECT id FROM genres").fetchone()[0]
        c.execute("INSERT INTO album_genres (album_id, genre_id) "
                  "VALUES (?, ?)", (album, genre))
        c.commit(); c.close()
        return artist, genre

    def test_materialized_table_missing_expected_pair_warns(self):
        self._seed_genre_data()
        self.assertEqual(self.run_sweep()["genre-drift"].status, "WARN")

    def test_materialized_table_in_sync_is_ok(self):
        artist, genre = self._seed_genre_data()
        c = self.conn()
        c.execute("INSERT INTO artist_genres (artist_id, genre_id) "
                  "VALUES (?, ?)", (artist, genre))
        c.commit(); c.close()
        self.assertEqual(self.run_sweep()["genre-drift"].status, "OK")


class AliasShadowTest(DbSweepBase):
    def test_alias_shadowing_a_live_album_row_warns(self):
        c = self.conn()
        artist = self.seed_artist(c)
        keeper = self.seed_album(c, artist, title="Splitting The Atom")
        other = self.seed_album(c, artist, title="Different Album")
        # Alias claims "different album" belongs to `keeper`, but a live
        # albums row with that exact normalized title exists as `other` —
        # the state the dedupe merge is supposed to make impossible.
        c.execute(
            "INSERT INTO album_aliases (artist_id, normalized_title, "
            "album_id, created_at) VALUES (?, 'different album', ?, ?)",
            (artist, keeper, _iso(NOW)))
        c.commit(); c.close()
        self.assertEqual(self.run_sweep()["alias-shadow"].status, "WARN")

    def test_benign_alias_is_ok(self):
        c = self.conn()
        artist = self.seed_artist(c)
        keeper = self.seed_album(c, artist, title="Splitting The Atom")
        c.execute(
            "INSERT INTO album_aliases (artist_id, normalized_title, "
            "album_id, created_at) VALUES (?, 'splitting the atom ep', ?, ?)",
            (artist, keeper, _iso(NOW)))
        c.commit(); c.close()
        self.assertEqual(self.run_sweep()["alias-shadow"].status, "OK")


if __name__ == "__main__":
    unittest.main()
