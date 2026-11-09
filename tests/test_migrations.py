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

    def test_failed_managed_migration_rolls_back_its_executescript(self):
        # executescript used to commit each statement, so a failure partway
        # left the ALTER applied but unrecorded, and the re-run's duplicate
        # ADD COLUMN then failed on every boot.
        state = {"fail": True}

        def fn(conn):
            conn.executescript(
                "ALTER TABLE t ADD COLUMN b TEXT; CREATE TABLE u (x);")
            if state["fail"]:
                raise sqlite3.OperationalError("boom")

        conn = _conn()
        conn.execute("CREATE TABLE t (a)")
        with patch.object(migrations, "MIGRATIONS", [("m_half", fn, False)]):
            with self.assertRaises(sqlite3.OperationalError):
                migrations.run(conn)
            self.assertEqual(
                [r[1] for r in conn.execute("PRAGMA table_info(t)")], ["a"])
            self.assertNotIn("m_half", self._applied(conn))
            state["fail"] = False
            migrations.run(conn)  # the re-run must now succeed
        self.assertIn("m_half", self._applied(conn))
        self.assertEqual(
            [r[1] for r in conn.execute("PRAGMA table_info(t)")], ["a", "b"])

    def test_runner_leaves_connection_in_legacy_mode_with_no_open_tx(self):
        # The DB hands the runner its cached per-thread connection; a
        # transaction left open would pin every later read to a stale snapshot.
        entry = ("m_tx", lambda conn: conn.executescript("CREATE TABLE v (x);"),
                 False)
        conn = _conn()
        prior = conn.autocommit
        with patch.object(migrations, "MIGRATIONS", [entry]):
            migrations.run(conn)
        self.assertEqual(conn.autocommit, prior)
        self.assertFalse(conn.in_transaction)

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

    def test_m025_adds_discogs_release_id(self):
        conn = _conn()
        migrations.run(conn)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(albums)")}
        self.assertIn("discogs_release_id", cols)
        names = {
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        self.assertIn("idx_albums_discogs_release_id", names)

    def test_m025_applies_to_pre_existing_db_with_rows(self):
        # An existing library gains the column as NULL; nothing is back-filled
        # here, the next sync fills it from the Discogs listing.
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:24]):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "added_at) VALUES ('discogs', '1', 'A', 't')"
            )
            conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "release_type, source, source_priority, added_at) "
                "VALUES (1, 'Alb', 'alb', 'Album', 'discogs', 0, 't')"
            )
        migrations.run(conn)
        row = conn.execute("SELECT * FROM albums").fetchone()
        self.assertEqual(row["title"], "Alb")
        self.assertIsNone(row["discogs_release_id"])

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


class M020ReleaseKeyTest(unittest.TestCase):
    """m020's generated release_key — the column the masthead groups on."""

    def setUp(self):
        self.conn = _conn()
        migrations.run(self.conn)
        with self.conn:
            self.conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "added_at) VALUES ('discogs', '1', 'A', 't')"
            )

    def _insert(self, title, **ids):
        cols = ["artist_id", "title", "normalized_title", "release_type",
                "source", "source_priority", "added_at"]
        vals = [1, title, title.lower(), "Album", "discogs", 0, "t"]
        for k, v in ids.items():
            cols.append(k)
            vals.append(v)
        with self.conn:
            self.conn.execute(
                f"INSERT INTO albums ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})", vals
            )
        return self.conn.execute(
            "SELECT release_key FROM albums WHERE title = ?", (title,)
        ).fetchone()["release_key"]

    def test_column_and_indexes_exist(self):
        # table_xinfo, not table_info: the latter omits generated columns.
        cols = {r["name"] for r in self.conn.execute(
            "PRAGMA table_xinfo(albums)")}
        self.assertIn("release_key", cols)
        names = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertLessEqual(
            {"idx_albums_release_key", "idx_albums_owned_release_key"}, names,
        )

    def test_source_id_priority_mb_over_discogs_over_deezer(self):
        self.assertEqual(
            self._insert("all three", mb_release_group_id="rg",
                         discogs_master_id=1, deezer_album_id=2), "mb:rg")
        self.assertEqual(
            self._insert("dg+dz", discogs_master_id=1, deezer_album_id=2),
            "dg:1")
        self.assertEqual(self._insert("dz only", deezer_album_id=2), "dz:2")

    def test_falls_back_to_row_id_when_no_source_id(self):
        key = self._insert("no ids")
        self.assertTrue(key.startswith("row:"), key)

    def test_id_spaces_do_not_collide(self):
        # Discogs master 42 and Deezer album 42 are unrelated releases.
        self.assertNotEqual(
            self._insert("discogs 42", discogs_master_id=42),
            self._insert("deezer 42", deezer_album_id=42),
        )

    def test_applies_to_pre_existing_db_with_rows(self):
        # A DB populated before m020 must gain the column without losing data.
        conn = _conn()
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:19]):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "added_at) VALUES ('discogs', '1', 'A', 't')"
            )
            conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "release_type, source, source_priority, added_at, "
                "mb_release_group_id) "
                "VALUES (1, 'Old', 'old', 'Album', 'discogs', 0, 't', 'rg-9')"
            )
        migrations.run(conn)  # applies m020 — must not raise
        row = conn.execute(
            "SELECT title, release_key FROM albums").fetchone()
        self.assertEqual(row["title"], "Old")
        self.assertEqual(row["release_key"], "mb:rg-9")


class M045SymbolAlbumKeysTest(unittest.TestCase):
    """A symbol-only title was stored under normalized_title "" and upserted
    every other such album of its artist into the same row. m045 re-keys that
    row so the next sync reattaches it instead of duplicating it."""

    def test_empty_key_rekeyed_from_title_and_resync_reattaches(self):
        conn = _conn()
        before = [m for m in migrations.MIGRATIONS
                  if m[0] != "045_symbol_album_keys"]
        with patch.object(migrations, "MIGRATIONS", before):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "added_at) VALUES ('deezer', '1', 'Ed Sheeran', 't')")
            conn.executemany(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "release_type, source, source_priority, added_at) "
                "VALUES (1, ?, ?, 'Album', 'deezer', 0, 't')",
                [("-", ""), ("Dummy", "dummy")])
        migrations.run(conn)
        keys = dict(conn.execute("SELECT title, normalized_title FROM albums"))
        self.assertEqual(keys, {"-": "-", "Dummy": "dummy"})


class M047UnindexedScanSignaturesTest(unittest.TestCase):
    """Indexing is now part of every scan, and an incremental scan skips the
    tag read for any album at its cached signature. A signature cached by a
    scan run WITHOUT the old --index-tracks flag would therefore keep its
    album unindexed forever. m047 forgets exactly those, so the next
    incremental scan reads them once; an album that has an index keeps its
    signature and costs nothing."""

    def test_only_signatures_of_indexed_albums_survive(self):
        conn = _conn()
        before = [m for m in migrations.MIGRATIONS
                  if m[0] != "047_forget_unindexed_scan_signatures"]
        with patch.object(migrations, "MIGRATIONS", before):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO artists (source, source_artist_id, name, "
                "added_at) VALUES ('deezer', '1', 'Radiohead', 't')")
            conn.executemany(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "release_type, source, source_priority, added_at, owned, "
                "path) VALUES (1, ?, ?, 'Album', 'deezer', 0, 't', 1, ?)",
                [("Kid A", "kid a", "Radiohead/Kid A"),
                 ("Amnesiac", "amnesiac", "Radiohead/Amnesiac")])
            # A wanted album: no path. Must not poison the comparison.
            conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "release_type, source, source_priority, added_at) "
                "VALUES (1, 'OK Computer', 'ok computer', 'Album', 'deezer', "
                "0, 't')")
            kid_a = conn.execute(
                "SELECT id FROM albums WHERE title = 'Kid A'").fetchone()[0]
            conn.execute(
                "INSERT INTO album_track_tags (album_id, relpath, title) "
                "VALUES (?, '01.flac', 'Everything')", (kid_a,))
            conn.executemany(
                "INSERT INTO album_scan_signatures (root_key, album_relpath, "
                "file_count, total_size, newest_mtime) VALUES "
                "('default', ?, 1, 1, 1)",
                [("Radiohead/Kid A",), ("Radiohead/Amnesiac",),
                 ("Radiohead/Gone",)])
        migrations.run(conn)
        left = {r[0] for r in conn.execute(
            "SELECT album_relpath FROM album_scan_signatures")}
        self.assertEqual(left, {"Radiohead/Kid A"})


class M052PasswordResetTest(unittest.TestCase):
    def test_052_adds_reset_columns_and_leaves_users_untouched(self):
        conn = _conn()
        before = [m for m in migrations.MIGRATIONS
                  if m[0] != "052_password_reset"]
        with patch.object(migrations, "MIGRATIONS", before):
            migrations.run(conn)
        with conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, name, "
                "created_at) VALUES ('bob', 'h', 'user', 'Bob', 't')")
        migrations.run(conn)
        row = conn.execute("SELECT * FROM users WHERE username='bob'").fetchone()
        self.assertIsNone(row["email"])
        self.assertEqual(row["must_change_password"], 0)
        self.assertIsNone(row["temp_password_set_at"])
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='password_reset_tokens'"
        ).fetchone())


if __name__ == "__main__":
    unittest.main()
