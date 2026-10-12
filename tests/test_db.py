"""Smoke tests for db.Database — schema bring-up, artist/album CRUD,
ownership + monitor-mode interaction, and the recent get_artists(q=…)
SQL filter. Uses a temp-file SQLite database (not :memory:) because
the thread-local connection cache opens its own connection per thread
and :memory: instances aren't shared across connections."""

from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

import db as db_module
from matching import normalize_title
import migrations
from db import VALID_RELEASE_TYPES, Database
from matching import normalize_title


def _album_record(
    title: str,
    year: int | None = 2000,
    *,
    release_type: str = "Album",
    source: str = "discogs",
    source_priority: int = 0,
    discogs_master_id: int | None = None,
    discogs_release_id: int | None = None,
    mb_release_group_id: str | None = None,
    deezer_album_id: int | None = None,
    thumb: str | None = None,
) -> dict:
    """Build an upsert_albums payload row with all required keys."""
    return {
        "title": title,
        "year": year,
        "thumb": thumb,
        "release_type": release_type,
        "source": source,
        "source_priority": source_priority,
        "discogs_master_id": discogs_master_id,
        "discogs_release_id": discogs_release_id,
        "mb_release_group_id": mb_release_group_id,
        "deezer_album_id": deezer_album_id,
    }


class _DBFixture(unittest.TestCase):
    """Base class that gives each test a fresh on-disk database."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.db = Database(str(self.db_path))
        self.db.init()

    def tearDown(self):
        # Close the cached connection so Windows can delete the file +
        # WAL sidecars when the TemporaryDirectory cleans up.
        self.db.close()
        self._tmp.cleanup()


@pytest.mark.real_migrations  # init() on an empty file, not the template copy
class InitTest(_DBFixture):
    def test_init_creates_tables(self):
        with self.db._ro() as conn:
            tables = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertIn("artists", tables)
        self.assertIn("albums", tables)
        self.assertIn("tracks", tables)
        self.assertIn("genres", tables)
        self.assertIn("album_genres", tables)
        self.assertIn("artist_genres", tables)
        self.assertIn("schema_migrations", tables)

    def test_m011_backfills_normalized_name(self):
        # Rows inserted before m011 (no normalized_name column yet) must get
        # the folded form on upgrade, and be searchable through it after.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            conn = sqlite3.connect(str(path))
            try:
                # Raw connection, so none of Database.init()'s pragmas apply
                # and every migration's commit fsyncs: ~1.8s for the chain.
                # A temp-directory fixture has no use for durability.
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=OFF")
                migrations._ensure_migrations_table(conn)
                for name, fn, _ in migrations.MIGRATIONS:
                    if name == "011_artists_normalized_name":
                        break
                    with conn:
                        fn(conn)
                        migrations._record(conn, name)
                with conn:
                    conn.execute(
                        "INSERT INTO artists"
                        " (source, source_artist_id, name, monitor_mode, added_at)"
                        " VALUES ('discogs', '1', 'Sinéad O''Connor', 'all',"
                        " '2026-01-01T00:00:00+00:00')"
                    )
                migrations.run(conn)
                row = conn.execute(
                    "SELECT normalized_name FROM artists"
                ).fetchone()
                self.assertEqual(row[0], normalize_title("Sinéad O'Connor"))
            finally:
                conn.close()
            db = Database(str(path))
            try:
                self.assertEqual(
                    [a["name"] for a in db.get_artists(q="sinead")],
                    ["Sinéad O'Connor"],
                )
            finally:
                db.close()

    def test_init_is_idempotent(self):
        # Re-running init() must not re-apply migrations.
        self.db.init()
        with self.db._ro() as conn:
            applied = conn.execute(
                "SELECT COUNT(*) AS n FROM schema_migrations"
            ).fetchone()["n"]
        self.assertGreaterEqual(applied, 2)  # 001 + 002


class AddArtistTest(_DBFixture):
    def test_first_insert_returns_created_true(self):
        aid, created = self.db.add_artist(
            source="discogs", source_artist_id="123", name="Test Artist",
        )
        self.assertTrue(created)
        self.assertIsInstance(aid, int)

    def test_duplicate_source_pair_returns_created_false(self):
        aid1, _ = self.db.add_artist(
            source="discogs", source_artist_id="123", name="Test Artist",
        )
        aid2, created = self.db.add_artist(
            source="discogs", source_artist_id="123", name="Test Artist",
        )
        self.assertEqual(aid1, aid2)
        self.assertFalse(created)

    def test_cross_ref_collision_returns_existing_id(self):
        # First row anchored on Discogs; second tries to anchor on MB
        # but supplies the same discogs_id cross-reference. The UNIQUE
        # partial index on discogs_id triggers the IntegrityError path
        # in add_artist, which falls back to a cross-ref lookup.
        aid1, _ = self.db.add_artist(
            source="discogs", source_artist_id="123",
            name="Test Artist", discogs_id=123,
        )
        aid2, created = self.db.add_artist(
            source="musicbrainz",
            source_artist_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            name="Test Artist (MB)", discogs_id=123,
        )
        self.assertEqual(aid1, aid2)
        self.assertFalse(created)

    def test_invalid_source_rejected(self):
        with self.assertRaises(ValueError):
            self.db.add_artist(
                source="invalid", source_artist_id="1", name="X",
            )

    def test_invalid_monitor_mode_rejected(self):
        with self.assertRaises(ValueError):
            self.db.add_artist(
                source="discogs", source_artist_id="1",
                name="X", monitor_mode="invalid",
            )

    def test_empty_source_artist_id_rejected(self):
        with self.assertRaises(ValueError):
            self.db.add_artist(
                source="discogs", source_artist_id="", name="X",
            )


class FindConflictingArtistTest(_DBFixture):
    """_find_conflicting_artist is add_artist's IntegrityError recovery.
    The exact (source, source_artist_id) pair must be checked before the
    cross-ref probe — it identifies the conflicting row unambiguously
    (the cross-process re-add race that previously re-raised)."""

    def _find(self, **kw):
        defaults = dict(discogs_id=None, mb_id=None, deezer_id=None)
        defaults.update(kw)
        with self.db._ro() as conn:
            return Database._find_conflicting_artist(conn, **defaults)

    def test_exact_pair_found_without_cross_refs(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="7", name="A",
        )
        self.assertEqual(
            self._find(source="discogs", source_artist_id="7"), aid,
        )

    def test_cross_ref_fallback(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="7", name="A", mb_id="uuid-1",
        )
        self.assertEqual(
            self._find(
                source="musicbrainz", source_artist_id="uuid-1",
                mb_id="uuid-1",
            ),
            aid,
        )

    def test_no_match_returns_none(self):
        self.assertIsNone(
            self._find(source="discogs", source_artist_id="9", discogs_id=1),
        )


class FindByCrossRefTest(_DBFixture):
    def test_finds_by_each_cross_ref(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="123", name="Test",
            discogs_id=123,
            mb_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            deezer_id=456,
        )
        for kwargs in (
            {"discogs_id": 123},
            {"mb_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"},
            {"deezer_id": 456},
        ):
            with self.subTest(kwargs=kwargs):
                row = self.db.find_artist_by_any_cross_ref(**kwargs)
                self.assertIsNotNone(row)
                self.assertEqual(row["id"], aid)

    def test_no_cross_refs_returns_none(self):
        self.assertIsNone(self.db.find_artist_by_any_cross_ref())

    def test_unknown_cross_ref_returns_none(self):
        self.assertIsNone(
            self.db.find_artist_by_any_cross_ref(discogs_id=99999)
        )


class SetArtistCrossRefsTest(_DBFixture):
    """Backfilling a cross-ref onto an artist row that lacks one.

    A Discogs-sourced row stores Discogs' disambiguated name ("Dubstar (2)")
    and carries no mb_id, so the scan can reach it by neither name, path fold
    nor MB tag — it re-resolves the artist upstream on every run and the result
    is thrown away. Persisting it makes the next scan bind on the tag, and
    gives _resolve_distinct the mb_id it needs to refuse a same-named fusion.

    The guards mirror set_album_release_group_id: never overwrite, never take
    a value another row claims.
    """

    MB = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    OTHER_MB = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    def _discogs_row(self, sid="6197", name="DJ Tiësto", **kw):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=sid, name=name,
            discogs_id=int(sid), **kw)
        return aid

    def test_fills_a_null_column(self):
        aid = self._discogs_row()
        wrote = self.db.set_artist_cross_refs(aid, mb_id=self.MB)
        self.assertEqual(wrote, {"mb_id": True})
        self.assertEqual(self.db.get_artist(aid)["mb_id"], self.MB)

    def test_fills_several_columns_at_once(self):
        aid = self._discogs_row()
        wrote = self.db.set_artist_cross_refs(aid, mb_id=self.MB, deezer_id=434)
        self.assertEqual(wrote, {"mb_id": True, "deezer_id": True})
        row = self.db.get_artist(aid)
        self.assertEqual(row["mb_id"], self.MB)
        self.assertEqual(row["deezer_id"], 434)

    def test_never_overwrites_a_column_that_is_already_set(self):
        # The stored value came from the row's own anchor and is a fact; ours
        # is inferred from a folder's tags. An inference must not win.
        aid = self._discogs_row(mb_id=self.OTHER_MB)
        wrote = self.db.set_artist_cross_refs(aid, mb_id=self.MB)
        self.assertEqual(wrote, {"mb_id": False})
        self.assertEqual(self.db.get_artist(aid)["mb_id"], self.OTHER_MB)

    def test_refuses_a_value_another_row_claims(self):
        # The cross-ref columns carry unique partial indexes, so writing this
        # would raise; refusing keeps the caller's "ensure monitored" intact.
        other = self._discogs_row(sid="1", name="Someone Else", mb_id=self.MB)
        aid = self._discogs_row()
        with self.assertLogs("db", level="INFO") as caught:
            wrote = self.db.set_artist_cross_refs(aid, mb_id=self.MB)
        self.assertEqual(wrote, {"mb_id": False})
        self.assertIsNone(self.db.get_artist(aid)["mb_id"])
        # Silent refusal here is undebuggable from a log — two rows resolving
        # to one cross-ref is a real anomaly and must name the other row.
        self.assertTrue(any("already claims it" in m and str(other) in m
                            for m in caught.output), caught.output)

    def test_writes_the_accepted_half_of_a_partial_refusal(self):
        self._discogs_row(sid="1", name="Someone Else", mb_id=self.MB)
        aid = self._discogs_row()
        wrote = self.db.set_artist_cross_refs(aid, mb_id=self.MB, deezer_id=434)
        self.assertEqual(wrote, {"mb_id": False, "deezer_id": True})
        row = self.db.get_artist(aid)
        self.assertIsNone(row["mb_id"])
        self.assertEqual(row["deezer_id"], 434)

    def test_a_value_the_row_already_holds_itself_is_a_no_op_not_a_clash(self):
        aid = self._discogs_row(mb_id=self.MB)
        self.assertEqual(self.db.set_artist_cross_refs(aid, mb_id=self.MB),
                         {"mb_id": False})
        self.assertEqual(self.db.get_artist(aid)["mb_id"], self.MB)

    def test_nothing_supplied_writes_nothing(self):
        aid = self._discogs_row()
        self.assertEqual(self.db.set_artist_cross_refs(aid), {})

    def test_unknown_artist_writes_nothing(self):
        self.assertEqual(
            self.db.set_artist_cross_refs(999999, mb_id=self.MB), {})


class AlbumFilesManifestTest(_DBFixture):
    """The per-album file manifest (album_files) that backs remote-collection
    listings: bulk replace semantics, missing-id reporting, ordering, cascade."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test Artist",
        )
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def test_round_trip_sorted_by_relpath(self):
        # Push out of order; get_album_files returns them relpath-sorted so the
        # member index is stable.
        missing = self.db.set_album_files_bulk([(self.album_id, [
            ("cover.jpg", 10, 1.0),
            ("01 track.flac", 2000, 2.0),
            ("CD1/02.flac", 3000, 3.5),
        ])])
        self.assertEqual(missing, [])
        rows = self.db.get_album_files(self.album_id)
        self.assertEqual([r["relpath"] for r in rows],
                         ["01 track.flac", "CD1/02.flac", "cover.jpg"])
        self.assertEqual(rows[0]["size"], 2000)
        self.assertEqual(rows[1]["mtime"], 3.5)

    def test_rewrite_replaces_wholesale(self):
        self.db.set_album_files_bulk([(self.album_id, [
            ("gone.flac", 1, 1.0), ("keep.flac", 2, 2.0)])])
        # A re-scan with the removed file must leave no orphan row.
        self.db.set_album_files_bulk([(self.album_id, [("keep.flac", 2, 2.0)])])
        rows = self.db.get_album_files(self.album_id)
        self.assertEqual([r["relpath"] for r in rows], ["keep.flac"])

    def test_missing_album_reported_not_aborted(self):
        missing = self.db.set_album_files_bulk([
            (self.album_id, [("a.flac", 1, 1.0)]),
            (999999, [("b.flac", 1, 1.0)]),
        ])
        self.assertEqual(missing, [999999])
        # The real album still landed despite the stale id in the batch.
        self.assertEqual(len(self.db.get_album_files(self.album_id)), 1)

    def test_empty_manifest_clears(self):
        self.db.set_album_files_bulk([(self.album_id, [("a.flac", 1, 1.0)])])
        self.db.set_album_files_bulk([(self.album_id, [])])
        self.assertEqual(self.db.get_album_files(self.album_id), [])

    def test_cascade_on_album_delete(self):
        self.db.set_album_files_bulk([(self.album_id, [("a.flac", 1, 1.0)])])
        self.db.remove_artist(self.aid)  # cascades albums -> album_files
        self.assertEqual(self.db.get_album_files(self.album_id), [])


class UpsertAlbumsTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="123", name="Test Artist",
        )

    def test_insert_then_dedup_by_normalized_title(self):
        self.db.upsert_albums(self.aid, [
            _album_record("Dummy", 1994, source="discogs", source_priority=0),
        ])
        # Same album, different title casing/punctuation, lower-priority source.
        self.db.upsert_albums(self.aid, [
            _album_record(
                "DUMMY!", 1994,
                source="musicbrainz", source_priority=1,
                mb_release_group_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            ),
        ])
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual(len(albums), 1)
        # source_priority=0 (discogs) wins over =1 (mb) for the title.
        self.assertEqual(albums[0]["title"], "Dummy")
        # mb_release_group_id is COALESCEd in from the second pass.
        self.assertEqual(
            albums[0]["mb_release_group_id"],
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        )

    def _updated_at(self):
        return self.db.get_albums_for_artist(self.aid)[0]["updated_at"]

    def _backdate(self):
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET updated_at = '2000-01-01T00:00:00+00:00'")

    def test_an_identical_re_upsert_writes_nothing(self):
        # A source re-listing its own row is the commonest sync write; it
        # must not rewrite the row (nor bump updated_at, the stale-wanted
        # diagnostic's clock).
        rec = _album_record("Dummy", 1994, discogs_master_id=5,
                            discogs_release_id=6, thumb="t")
        self.db.upsert_albums(self.aid, [rec])
        self._backdate()
        self.db.upsert_albums(self.aid, [rec])
        self.assertEqual(self._updated_at(), "2000-01-01T00:00:00+00:00")

    def test_a_record_with_fewer_ids_is_still_a_no_op(self):
        # A NULL id is COALESCEd away, so its absence changes nothing.
        self.db.upsert_albums(self.aid, [
            _album_record("Dummy", 1994, discogs_master_id=5)])
        self._backdate()
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        album = self.db.get_albums_for_artist(self.aid)[0]
        self.assertEqual(album["updated_at"], "2000-01-01T00:00:00+00:00")
        self.assertEqual(album["discogs_master_id"], 5)

    def test_any_changed_field_still_updates(self):
        base = dict(title="Dummy", year=1994, discogs_master_id=5)
        for change in ({"year": 1995}, {"thumb": "new"},
                       {"release_type": "EP"}, {"title": "DUMMY"},
                       {"discogs_release_id": 9}):
            with self.subTest(change=change):
                self.db.upsert_albums(self.aid, [_album_record(**base)])
                self._backdate()
                self.db.upsert_albums(self.aid, [_album_record(**{**base, **change})])
                self.assertNotEqual(self._updated_at(), "2000-01-01T00:00:00+00:00")
                self.db.upsert_albums(self.aid, [_album_record(**base)])

    def test_a_lower_priority_source_that_changes_nothing_writes_nothing(self):
        # The commonest multi-source case: MB and Deezer re-list an album
        # Discogs owns, with their own spelling, type, thumb and priority --
        # every one of which loses. Matching only identical records left
        # this rewriting the row (and its updated_at) on every sync.
        self.db.upsert_albums(self.aid, [_album_record(
            "Dummy", 1994, discogs_master_id=5, thumb="dg.jpg")])
        self.db.upsert_albums(self.aid, [_album_record(
            "DUMMY!", 1995, source="deezer", source_priority=2,
            release_type="EP", thumb="dz.jpg", deezer_album_id=9)])
        self._backdate()
        self.db.upsert_albums(self.aid, [_album_record(
            "DUMMY!", 1995, source="deezer", source_priority=2,
            release_type="EP", thumb="dz.jpg", deezer_album_id=9)])
        album = self.db.get_albums_for_artist(self.aid)[0]
        self.assertEqual(album["updated_at"], "2000-01-01T00:00:00+00:00")
        self.assertEqual((album["title"], album["year"], album["thumb"]),
                         ("Dummy", 1994, "dg.jpg"))

    def test_a_lower_priority_source_still_fills_an_empty_thumb(self):
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        self._backdate()
        self.db.upsert_albums(self.aid, [_album_record(
            "Dummy", 1994, source="deezer", source_priority=2, thumb="dz.jpg")])
        album = self.db.get_albums_for_artist(self.aid)[0]
        self.assertEqual(album["thumb"], "dz.jpg")
        self.assertNotEqual(album["updated_at"], "2000-01-01T00:00:00+00:00")

    def test_a_lower_priority_source_still_folds_in_its_id(self):
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        self.db.upsert_albums(self.aid, [_album_record(
            "Dummy", 1994, source="deezer", source_priority=2,
            deezer_album_id=42)])
        album = self.db.get_albums_for_artist(self.aid)[0]
        self.assertEqual(album["deezer_album_id"], 42)
        self.assertEqual(album["source"], "discogs")

    def test_symbol_only_titles_stay_separate_albums(self):
        # Every symbol-only title used to fold to normalized_title "" and
        # upsert into ONE row: Ed Sheeran's five became a single "-".
        titles = ["+", "×", "÷", "=", "-"]
        records = [_album_record(t, 2011 + i) for i, t in enumerate(titles)]
        self.db.upsert_albums(self.aid, records)
        self.db.upsert_albums(self.aid, records)  # a re-sync adds nothing
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual(sorted(a["title"] for a in albums), sorted(titles))

    def test_symbol_title_still_dedups_with_itself(self):
        self.db.upsert_albums(self.aid, [_album_record("÷", 2017)])
        self.db.upsert_albums(self.aid, [
            _album_record("÷", 2017, source="deezer", source_priority=2,
                          deezer_album_id=15478674),
        ])
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["deezer_album_id"], 15478674)

    def test_discogs_release_id_persisted_and_coalesced(self):
        self.db.upsert_albums(self.aid, [
            _album_record("Single", 1984, discogs_release_id=1469870),
        ])
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual(albums[0]["discogs_release_id"], 1469870)
        self.assertIsNone(albums[0]["discogs_master_id"])

        # A later pass that learns the master must not erase the release id.
        self.db.upsert_albums(self.aid, [
            _album_record("Single", 1984, discogs_master_id=100),
        ])
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["discogs_master_id"], 100)
        self.assertEqual(albums[0]["discogs_release_id"], 1469870)

    def test_discogs_known_types_only_reports_typed_rows(self):
        # Only a row carrying a discogs_release_id has been through the
        # collector that types masters; anything else has never been asked,
        # and reusing its default 'Album' would freeze the wrong answer in.
        self.db.upsert_albums(self.aid, [
            _album_record("Typed", 1984, discogs_release_id=424930,
                          release_type="Single"),
            _album_record("Untyped", 1985, release_type="Album"),
        ])
        known = self.db.discogs_known_types(self.aid)
        self.assertEqual(known, {normalize_title("Typed"): "Single"})

    def test_discogs_known_types_scoped_to_the_artist(self):
        other, _ = self.db.add_artist(
            source="discogs", source_artist_id="999", name="Other",
        )
        self.db.upsert_albums(other, [
            _album_record("Theirs", 1990, discogs_release_id=1,
                          release_type="EP"),
        ])
        self.assertEqual(self.db.discogs_known_types(self.aid), {})

    def _alias(self, title, album_id):
        # No public writer: dedupe writes aliases inline.
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases (artist_id, normalized_title, "
                "album_id, created_at) VALUES (?, ?, ?, '2026-01-01')",
                (self.aid, normalize_title(title), album_id))

    def test_discogs_known_types_covers_aliased_titles(self):
        # A master listed under a merged-away title goes through the alias
        # arm, which never writes release_type -- so its type lookup bought
        # nothing and was paid every sync. Any known value suppresses it.
        self.db.upsert_albums(self.aid, [
            _album_record("Splitting The Atom", 2010, release_type="EP")])
        album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]
        self._alias("Splitting The Atom EP", album_id)
        known = self.db.discogs_known_types(self.aid)
        self.assertEqual(known, {normalize_title("Splitting The Atom EP"): "EP"})

    def test_a_stored_row_wins_over_an_alias_of_the_same_key(self):
        self.db.upsert_albums(self.aid, [
            _album_record("Typed", 1984, discogs_release_id=1,
                          release_type="Single"),
            _album_record("Other", 1985, release_type="Live")])
        other = next(a for a in self.db.get_albums_for_artist(self.aid)
                     if a["title"] == "Other")
        # Inconsistent state (a key both stored and aliased) must still
        # answer with the stored row's own type.
        self._alias("Typed", other["id"])
        self.assertEqual(self.db.discogs_known_types(self.aid)[
            normalize_title("Typed")], "Single")

    def test_mb_release_type_survives_a_later_higher_priority_source(self):
        # sync_artist upserts Discogs, MB, Deezer in that order. With Deezer
        # first in SOURCE_PRIORITY, Deezer's later upsert used to overwrite
        # MB's richer label (measured 2026-10-02: 'Live' -> 'Album').
        self.db.upsert_albums(self.aid, [_album_record(
            "Same Record", source="discogs", source_priority=1,
            discogs_master_id=5)])
        self.db.upsert_albums(self.aid, [_album_record(
            "Same Record", source="musicbrainz", source_priority=2,
            release_type="Live", mb_release_group_id="rg")])
        self.db.upsert_albums(self.aid, [_album_record(
            "Same Record", source="deezer", source_priority=0,
            deezer_album_id=9)])
        album = self.db.get_albums_for_artist(self.aid)[0]
        self.assertEqual(album["release_type"], "Live")
        self.assertEqual(album["source"], "deezer")  # still wins the rest

    def test_mb_release_type_survives_a_sync_where_mb_failed(self):
        # Default order: Discogs outranks MB. A later sync whose MB listing
        # failed used to leave Discogs' 'Album' over MB's label until the
        # next good sync.
        for rec in (
            _album_record("Same Record", discogs_master_id=5),
            _album_record("Same Record", source="musicbrainz", source_priority=1,
                          release_type="Compilation", mb_release_group_id="rg"),
            _album_record("Same Record", discogs_master_id=5),  # MB missing
        ):
            self.db.upsert_albums(self.aid, [rec])
        self.assertEqual(
            self.db.get_albums_for_artist(self.aid)[0]["release_type"],
            "Compilation")

    def test_without_mb_the_priority_winner_still_sets_the_type(self):
        self.db.upsert_albums(self.aid, [_album_record(
            "Same Record", source="deezer", source_priority=2, deezer_album_id=9)])
        self.db.upsert_albums(self.aid, [_album_record(
            "Same Record", release_type="EP", discogs_master_id=5)])
        self.assertEqual(
            self.db.get_albums_for_artist(self.aid)[0]["release_type"], "EP")

    def test_an_alias_written_while_the_upsert_waits_is_honoured(self):
        # Twin dedupe (another artist's sync) can merge one of this artist's
        # albums away while this artist's upsert is running. The alias map
        # used to be read BEFORE the write lock, so an alias that landed in
        # between was missed and the insert re-created the merged-away row.
        import threading
        self.db.upsert_albums(self.aid, [_album_record("Canonical", 2000)])
        canonical = self.db.get_albums_for_artist(self.aid)[0]["id"]
        done = threading.Event()

        def _upsert():
            try:
                self.db.upsert_albums(self.aid, [
                    _album_record("Canonical Deluxe", 2000, deezer_album_id=7)])
            finally:
                done.set()

        with db_module._write_lock:
            worker = threading.Thread(target=_upsert)
            worker.start()
            # Long enough for the old code to have read its alias map; the
            # new code is blocked on the lock and has read nothing.
            self.assertFalse(done.wait(0.3))
            conn = self.db._connect()
            conn.execute(
                "INSERT INTO album_aliases (artist_id, normalized_title, "
                "album_id, created_at) VALUES (?, ?, ?, '2026-01-01')",
                (self.aid, normalize_title("Canonical Deluxe"), canonical))
            conn.commit()
        worker.join(5)
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual([a["title"] for a in albums], ["Canonical"])
        self.assertEqual(albums[0]["deezer_album_id"], 7)

    def test_year_validation_drops_non_numeric(self):
        # The hardening from PR1 #7: a non-numeric `year` must drop
        # cleanly rather than abort the whole batch.
        self.db.upsert_albums(self.aid, [
            _album_record("Good", 1994),
            _album_record("Bad", "not-a-year"),  # type: ignore[arg-type]
        ])
        albums = {a["title"]: a for a in self.db.get_albums_for_artist(self.aid)}
        self.assertEqual(albums["Good"]["year"], 1994)
        self.assertIsNone(albums["Bad"]["year"])

    def test_year_validation_drops_out_of_range(self):
        self.db.upsert_albums(self.aid, [
            _album_record("Old", 1800),
            _album_record("Future", 9999),
            _album_record("Normal", 2000),
        ])
        years = {a["title"]: a["year"] for a in self.db.get_albums_for_artist(self.aid)}
        self.assertIsNone(years["Old"])
        self.assertIsNone(years["Future"])
        self.assertEqual(years["Normal"], 2000)

    def test_unknown_release_type_dropped(self):
        # The album with the bogus type is skipped; the valid one lands.
        self.db.upsert_albums(self.aid, [
            _album_record("Bogus", release_type="NotARealType"),
            _album_record("Real", release_type="Album"),
        ])
        titles = {a["title"] for a in self.db.get_albums_for_artist(self.aid)}
        self.assertEqual(titles, {"Real"})

    def test_musicbrainz_wins_release_type_override(self):
        # MB wins on release_type regardless of source_priority.
        self.db.upsert_albums(self.aid, [
            _album_record(
                "X", 2000, release_type="Album",
                source="discogs", source_priority=0,
            ),
        ])
        self.db.upsert_albums(self.aid, [
            _album_record(
                "X", 2000, release_type="Compilation",
                source="musicbrainz", source_priority=1,
            ),
        ])
        albums = self.db.get_albums_for_artist(self.aid)
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["release_type"], "Compilation")


class OwnershipAndMonitorTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1",
            name="Test", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("First", 2000),
            _album_record("Second", 2001),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        self.first_id = next(r["id"] for r in rows if r["title"] == "First")
        self.second_id = next(r["id"] for r in rows if r["title"] == "Second")

    def test_set_owned_true_clears_monitored_and_locks_override(self):
        self.db.set_owned(self.first_id, True)
        row = self.db.get_album(self.first_id)
        self.assertEqual(row["owned"], 1)
        self.assertEqual(row["monitored"], 0)
        self.assertEqual(row["monitor_override"], 1)

    def test_set_owned_false_restores_monitored_for_all_mode(self):
        self.db.set_owned(self.first_id, True)
        self.db.set_owned(self.first_id, False)
        row = self.db.get_album(self.first_id)
        self.assertEqual(row["owned"], 0)
        # monitor_mode='all' on the artist -> monitored restored.
        self.assertEqual(row["monitored"], 1)
        self.assertEqual(row["monitor_override"], 0)

    def test_monitor_mode_flip_skips_overridden_rows(self):
        # Lock the second album as owned, then flip mode to 'none'.
        # The locked row must NOT change; the unlocked row must.
        self.db.set_owned(self.second_id, True)
        ok = self.db.set_monitor_mode(self.aid, "none")
        self.assertTrue(ok)

        first = self.db.get_album(self.first_id)
        second = self.db.get_album(self.second_id)
        self.assertEqual(first["monitored"], 0)         # got flipped
        self.assertEqual(first["monitor_override"], 0)
        self.assertEqual(second["monitored"], 0)        # already off
        self.assertEqual(second["monitor_override"], 1)  # still locked

    def test_monitor_mode_flip_to_all_re_monitors(self):
        # Start mode=all (the setUp default), flip to none, then back to all.
        self.db.set_monitor_mode(self.aid, "none")
        self.db.set_monitor_mode(self.aid, "all")
        for aid in (self.first_id, self.second_id):
            row = self.db.get_album(aid)
            self.assertEqual(row["monitored"], 1)

    def test_set_monitor_mode_missing_artist_returns_false(self):
        self.assertFalse(self.db.set_monitor_mode(999_999, "none"))

    def test_set_owned_with_path_stores_it(self):
        self.db.set_owned(self.first_id, True, path="Test/First (2000)")
        self.assertEqual(self.db.get_album(self.first_id)["path"],
                         "Test/First (2000)")

    def test_set_owned_without_path_preserves_existing(self):
        self.db.set_owned(self.first_id, True, path="Test/First (2000)")
        self.db.set_owned(self.first_id, False)
        # Re-own from the web UI (no filesystem context) — path survives.
        self.db.set_owned(self.first_id, True)
        self.assertEqual(self.db.get_album(self.first_id)["path"],
                         "Test/First (2000)")

    def test_unown_preserves_path(self):
        self.db.set_owned(self.first_id, True, path="Test/First (2000)")
        self.db.set_owned(self.first_id, False)
        self.assertEqual(self.db.get_album(self.first_id)["path"],
                         "Test/First (2000)")

    def test_set_album_path_updates(self):
        self.db.set_owned(self.first_id, True, path="Old/First")
        self.db.set_album_path(self.first_id, "New/First (2000)")
        self.assertEqual(self.db.get_album(self.first_id)["path"],
                         "New/First (2000)")

    def test_albums_have_path_column(self):
        # m007: fresh DBs must expose the scan-reported path column.
        self.assertIsNone(self.db.get_album(self.first_id)["path"])

    def test_set_owned_bulk_marks_owned_with_paths(self):
        missing = self.db.set_owned_bulk([
            (self.first_id, "Test/First (2000)"),
            (self.second_id, None),
        ])
        self.assertEqual(missing, [])
        first = self.db.get_album(self.first_id)
        second = self.db.get_album(self.second_id)
        # Same own semantics as set_owned(.., True): monitored cleared, locked.
        self.assertEqual(first["owned"], 1)
        self.assertEqual(first["monitored"], 0)
        self.assertEqual(first["monitor_override"], 1)
        self.assertEqual(first["path"], "Test/First (2000)")
        self.assertEqual(second["owned"], 1)
        self.assertIsNone(second["path"])

    def test_set_owned_bulk_reports_missing_without_aborting(self):
        missing = self.db.set_owned_bulk([
            (self.first_id, None),
            (999_999, None),
        ])
        self.assertEqual(missing, [999_999])
        # The real album still got owned despite the stale id in the batch.
        self.assertEqual(self.db.get_album(self.first_id)["owned"], 1)

    def test_set_owned_bulk_already_owned_only_updates_changed_path(self):
        self.db.set_owned(self.first_id, True, path="Old/First")
        # No path: an already-owned, web-UI-style own must not clobber the
        # stored location.
        self.db.set_owned_bulk([(self.first_id, None)])
        self.assertEqual(self.db.get_album(self.first_id)["path"], "Old/First")
        # A changed path backfills.
        self.db.set_owned_bulk([(self.first_id, "New/First (2000)")])
        self.assertEqual(self.db.get_album(self.first_id)["path"],
                         "New/First (2000)")


class TrackCandidatesTest(_DBFixture):
    """get_track_candidates selects the album set a track fetch should
    target for each scope: missing (monitored/unowned), owned, and all
    (the union). Owned albums are excluded from 'missing' so the historic
    lazy-loading-avoidance default is preserved."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1",
            name="Test", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Missing", 2000),
            _album_record("Owned", 2001),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        self.missing_id = next(r["id"] for r in rows if r["title"] == "Missing")
        self.owned_id = next(r["id"] for r in rows if r["title"] == "Owned")
        # Owning clears monitored, so "Owned" leaves the missing scope.
        self.db.set_owned(self.owned_id, True)

    def _titles(self, scope):
        return {a["title"] for a in self.db.get_track_candidates(self.aid, scope)}

    def test_missing_scope_excludes_owned(self):
        self.assertEqual(self._titles("missing"), {"Missing"})

    def test_owned_scope_only_owned(self):
        self.assertEqual(self._titles("owned"), {"Owned"})

    def test_all_scope_is_union(self):
        self.assertEqual(self._titles("all"), {"Missing", "Owned"})

    def test_default_scope_is_missing(self):
        self.assertEqual(
            {a["title"] for a in self.db.get_track_candidates(self.aid)},
            {"Missing"},
        )

    def test_missing_albums_raw_matches_missing_scope(self):
        self.assertEqual(
            {a["title"] for a in self.db.get_missing_albums_raw(self.aid)},
            self._titles("missing"),
        )

    def test_unknown_scope_rejected(self):
        with self.assertRaises(ValueError):
            self.db.get_track_candidates(self.aid, "bogus")


class GetArtistsFilterTest(_DBFixture):
    def setUp(self):
        super().setUp()
        for sid, name in (
            ("1", "Portishead"),
            ("2", "Massive Attack"),
            ("3", "Tricky"),
            ("4", "Björk"),
        ):
            self.db.add_artist(source="discogs", source_artist_id=sid, name=name)

    def test_no_filter_returns_all_sorted(self):
        artists = self.db.get_artists()
        self.assertEqual([a["name"] for a in artists],
                         ["Björk", "Massive Attack", "Portishead", "Tricky"])

    def test_filter_case_insensitive_substring(self):
        artists = self.db.get_artists(q="ATTACK")
        self.assertEqual(len(artists), 1)
        self.assertEqual(artists[0]["name"], "Massive Attack")

    def test_filter_no_match(self):
        self.assertEqual(self.db.get_artists(q="nonexistent"), [])

    def test_filter_neutralizes_like_wildcards(self):
        # LIKE metacharacters carry no name signal: normalization folds them
        # away, so a wildcard-only query drops the filter (returns all) rather
        # than acting as a SQL wildcard. A '%' mixed with text matches the text
        # literally, not as a wildcard.
        self.assertEqual(len(self.db.get_artists(q="%")), 4)
        self.assertEqual(len(self.db.get_artists(q="_")), 4)
        # As a live wildcard, "Bj%rk" would match "Björk"; folded to the
        # literal "bjrk" it does not.
        self.assertEqual(self.db.get_artists(q="Bj%rk"), [])
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(q="Tricky")], ["Tricky"]
        )

    def test_filter_folds_accents(self):
        # The whole point: an ASCII query matches an accented stored name.
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(q="bjork")], ["Björk"]
        )

    def test_letter_filter_matches_prefix_case_insensitively(self):
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(letter="t")],
            ["Tricky"],
        )
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(letter="P")],
            ["Portishead"],
        )

    def test_letter_hash_buckets_non_ascii_initial(self):
        # 'Björk' starts with an ASCII letter; add one that doesn't so '#'
        # has something to catch.
        self.db.add_artist(source="discogs", source_artist_id="9", name="13th Floor")
        names = [a["name"] for a in self.db.get_artists(letter="#")]
        self.assertEqual(names, ["13th Floor"])
        # And 'B' still only catches the ASCII-B artist.
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(letter="B")], ["Björk"]
        )

    def test_letter_rail_folds_accented_initial(self):
        # An accented first letter answers its base-letter rail, not '#'.
        self.db.add_artist(
            source="discogs", source_artist_id="10", name="Ágætis"
        )
        self.assertIn("Ágætis", [a["name"] for a in self.db.get_artists(letter="A")])
        self.assertNotIn(
            "Ágætis", [a["name"] for a in self.db.get_artists(letter="#")]
        )

    def test_limit_offset_pages_in_name_order(self):
        first = self.db.get_artists(limit=2, offset=0)
        second = self.db.get_artists(limit=2, offset=2)
        self.assertEqual([a["name"] for a in first], ["Björk", "Massive Attack"])
        self.assertEqual([a["name"] for a in second], ["Portishead", "Tricky"])

    def test_count_artists_matches_filters(self):
        self.assertEqual(self.db.count_artists(), 4)
        self.assertEqual(self.db.count_artists(q="attack"), 1)
        self.assertEqual(self.db.count_artists(letter="t"), 1)
        self.assertEqual(self.db.count_artists(letter="z"), 0)


class SaveTracksTest(_DBFixture):
    """save_tracks replaces an album's tracks, stamps tracks_synced_at, and
    renumbers positions per-medium only when the source emitted duplicate or
    non-positive positions (the safety net against the unique-key collision
    that would otherwise silently drop a track)."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test",
        )
        self.db.upsert_albums(self.aid, [_album_record("Album")])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def _titles_in_order(self):
        media = self.db.get_album_tracks(self.album_id)
        return [t["title"] for m in media for t in m["tracks"]]

    def test_an_album_gone_mid_fetch_is_a_quiet_no_op(self):
        # A twin's cross-artist dedupe can delete the row while its tracks
        # are in flight; inserting them failed the foreign key.
        with self.db._tx() as conn:
            conn.execute("DELETE FROM albums WHERE id = ?", (self.album_id,))
        self.assertFalse(self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "One"}]))
        with self.db._ro() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM tracks WHERE album_id = ?",
                (self.album_id,)).fetchone()[0], 0)

    def test_a_save_reports_success(self):
        self.assertTrue(self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "One"}]))

    def test_clean_positions_preserved(self):
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "One"},
            {"medium_number": 1, "position": 2, "title": "Two"},
        ])
        self.assertEqual(self._titles_in_order(), ["One", "Two"])
        self.assertIsNotNone(self.db.get_album(self.album_id)["tracks_synced_at"])

    def test_duplicate_positions_renumbered_in_order(self):
        # Both position=0 -> renumber 1,2 in input order; neither dropped.
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 0, "title": "First"},
            {"medium_number": 1, "position": 0, "title": "Second"},
        ])
        self.assertEqual(self._titles_in_order(), ["First", "Second"])

    def test_multi_medium_grouped(self):
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "D1T1"},
            {"medium_number": 2, "position": 1, "title": "D2T1"},
        ])
        media = self.db.get_album_tracks(self.album_id)
        self.assertEqual([m["mediumNumber"] for m in media], [1, 2])

    def test_replaces_existing_tracks(self):
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "Old"},
        ])
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "New"},
        ])
        self.assertEqual(self._titles_in_order(), ["New"])

    def test_empty_tracklist_still_stamps(self):
        self.db.save_tracks(self.album_id, [])
        self.assertEqual(self.db.get_album_tracks(self.album_id), [])
        self.assertIsNotNone(self.db.get_album(self.album_id)["tracks_synced_at"])


class WantedAndHydrationTest(_DBFixture):
    """The presentation queries that nest tracks under media and the
    wanted/missing aggregates the API exposes."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1",
            name="Artist A", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Wanted One", 2000),
            _album_record("Plain", 2001),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        self.wanted_id = next(r["id"] for r in rows if r["title"] == "Wanted One")
        self.db.save_tracks(self.wanted_id, [
            {"medium_number": 1, "position": 1, "title": "T1"},
        ])

    def test_get_missing_albums_hydrates_tracks(self):
        missing = self.db.get_missing_albums(self.aid)
        self.assertEqual({a["title"] for a in missing}, {"Wanted One", "Plain"})
        wanted = next(a for a in missing if a["title"] == "Wanted One")
        self.assertEqual(wanted["media"][0]["tracks"][0]["title"], "T1")
        self.assertEqual(wanted["artistName"], "Artist A")
        self.assertEqual(wanted["releaseDate"], "2000-01-01")

    def test_get_tracks_for_albums_bulk(self):
        # One query for many albums; albums without tracks are simply absent.
        rows = self.db.get_albums_for_artist(self.aid)
        plain_id = next(r["id"] for r in rows if r["title"] == "Plain")
        by_album = self.db.get_tracks_for_albums([self.wanted_id, plain_id])
        self.assertEqual(set(by_album), {self.wanted_id})
        self.assertEqual(
            by_album[self.wanted_id],
            self.db.get_album_tracks(self.wanted_id),
        )
        self.assertEqual(self.db.get_tracks_for_albums([]), {})

    def test_set_album_wanted_surfaces_in_aggregate(self):
        self.db.set_album_wanted(self.wanted_id, True)
        all_wanted = self.db.get_all_wanted_missing()
        self.assertEqual([a["title"] for a in all_wanted], ["Wanted One"])

    def test_set_albums_wanted_bulk(self):
        rows = self.db.get_albums_for_artist(self.aid)
        ids = [r["id"] for r in rows]
        # One transaction for the batch; a missing id must not abort it.
        self.db.set_albums_wanted_bulk(ids + [999999], True)
        rows = self.db.get_albums_for_artist(self.aid)
        self.assertTrue(all(r["wanted"] for r in rows))
        self.db.set_albums_wanted_bulk([], True)  # empty batch is a no-op

    def test_set_wanted_for_artist_marks_all_missing(self):
        self.db.set_wanted_for_artist(self.aid, True)
        all_wanted = self.db.get_all_wanted_missing()
        self.assertEqual(
            {a["title"] for a in all_wanted}, {"Wanted One", "Plain"},
        )

    def test_wanted_ordered_by_added_at_not_name(self):
        # Artist A was added in setUp (earliest). Add an alphabetically-earlier
        # artist *later* — it must still sort AFTER Artist A because the queue
        # is FIFO by add date, not alphabetical.
        late_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="2",
            name="AAA Latecomer", monitor_mode="all",
        )
        with patch.object(
            db_module, "_now", return_value="2099-01-01T00:00:00+00:00",
        ):
            self.db.upsert_albums(late_id, [_album_record("Late Album", 1999)])

        self.db.set_wanted_for_artist(self.aid, True)
        self.db.set_wanted_for_artist(late_id, True)

        order = [a["artistName"] for a in self.db.get_all_wanted_missing()]
        self.assertLess(order.index("Artist A"), order.index("AAA Latecomer"))

        artists = [a["name"] for a in self.db.get_wanted_artists()]
        self.assertEqual(artists, ["Artist A", "AAA Latecomer"])

    def test_reorder_wanted_artists_overrides_date_order(self):
        # Artist A (added first) leads by date. A second, later-added artist
        # would normally fall behind it — until a manual reorder flips them.
        late_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="2",
            name="Zed Latecomer", monitor_mode="all",
        )
        self.db.upsert_albums(late_id, [_album_record("Late Album", 1999)])
        self.db.set_wanted_for_artist(self.aid, True)
        self.db.set_wanted_for_artist(late_id, True)

        # Default: date order puts Artist A first.
        names = [a["name"] for a in self.db.get_wanted_artists()]
        self.assertEqual(names, ["Artist A", "Zed Latecomer"])

        # Drag the latecomer to the top.
        self.db.reorder_wanted_artists([late_id, self.aid])
        names = [a["name"] for a in self.db.get_wanted_artists()]
        self.assertEqual(names, ["Zed Latecomer", "Artist A"])
        order = [a["artistName"] for a in self.db.get_all_wanted_missing()]
        self.assertLess(
            order.index("Zed Latecomer"), order.index("Artist A")
        )

    def test_reorder_leaves_new_artist_at_back(self):
        # Manually rank Artist A, then add a brand-new wanted artist that was
        # never part of the reorder. Its NULL priority must sort it behind the
        # ranked one — i.e. at the back of the queue.
        self.db.set_wanted_for_artist(self.aid, True)
        self.db.reorder_wanted_artists([self.aid])

        fresh_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="3",
            name="Newcomer", monitor_mode="all",
        )
        self.db.upsert_albums(fresh_id, [_album_record("Fresh", 2020)])
        self.db.set_wanted_for_artist(fresh_id, True)

        names = [a["name"] for a in self.db.get_wanted_artists()]
        self.assertEqual(names, ["Artist A", "Newcomer"])

    def test_get_wanted_artists_counts(self):
        self.db.set_wanted_for_artist(self.aid, True)
        artists = self.db.get_wanted_artists()
        self.assertEqual(len(artists), 1)
        self.assertEqual(artists[0]["name"], "Artist A")
        self.assertEqual(artists[0]["wanted_albums"], 2)

    def test_owned_album_excluded_from_wanted(self):
        self.db.set_wanted_for_artist(self.aid, True)
        self.db.set_owned(self.wanted_id, True)  # owning clears monitored
        all_wanted = self.db.get_all_wanted_missing()
        self.assertEqual([a["title"] for a in all_wanted], ["Plain"])

    def test_null_year_yields_null_release_date(self):
        self.db.upsert_albums(self.aid, [_album_record("NoYear", None)])
        rows = self.db.get_missing_albums(self.aid)
        no_year = next(a for a in rows if a["title"] == "NoYear")
        self.assertIsNone(no_year["releaseDate"])


class UpdateAlbumSourceIdTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test",
        )
        self.db.upsert_albums(self.aid, [_album_record("Album")])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def test_sets_valid_column(self):
        self.db.update_album_source_id(self.album_id, "deezer_album_id", 999)
        self.assertEqual(self.db.get_album(self.album_id)["deezer_album_id"], 999)

    def test_sets_discogs_release_id(self):
        self.db.update_album_source_id(
            self.album_id, "discogs_release_id", 1469870,
        )
        self.assertEqual(
            self.db.get_album(self.album_id)["discogs_release_id"], 1469870,
        )

    def test_rejects_unknown_column(self):
        with self.assertRaises(ValueError):
            self.db.update_album_source_id(self.album_id, "evil_column", 1)


class FindAlbumsByDiscogsReleaseIdTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Single", 1984, discogs_release_id=424930),
            _album_record("Other", 1985, discogs_release_id=999),
        ])

    def test_finds_by_release_id(self):
        rows = self.db.find_albums_by_source_id(discogs_release_id=424930)
        self.assertEqual([r["title"] for r in rows], ["Single"])

    def test_release_id_is_not_matched_against_the_master_column(self):
        # The two id spaces overlap: master 21070 and release 21070 are
        # unrelated records. Matching across them would bind the wrong row.
        self.db.upsert_albums(self.aid, [
            _album_record("Master-keyed", 1990, discogs_master_id=21070),
        ])
        self.assertEqual(
            self.db.find_albums_by_source_id(discogs_release_id=21070), [])
        self.assertEqual(
            self.db.find_albums_by_source_id(discogs_master_id=424930), [])

    def test_ored_with_the_other_criteria(self):
        rows = self.db.find_albums_by_source_id(
            discogs_release_id=424930, deezer_album_id=None,
        )
        self.assertEqual(len(rows), 1)


class FindAlbumsBySourceIdTest(_DBFixture):
    """Global album lookup by source id, with NO artist binding.

    The scan's per-artist tiers only ever see the bound artist's rows, so a
    release filed under a different contributor -- the normal case for a
    collaboration or a multi-composer compilation -- is invisible to them even
    though the files' tags carry an exact id for it. 31 of the 2026-07-29
    scan's 157 no-match albums were in this state, 27 of them unowned.
    """

    def setUp(self):
        super().setUp()
        self.a1, _ = self.db.add_artist(
            source="deezer", source_artist_id="1", name="Captain Hook")
        self.a2, _ = self.db.add_artist(
            source="deezer", source_artist_id="2", name="Freedom Fighters")
        self.db.upsert_albums(self.a1, [_album_record("Something Else")])
        self.db.upsert_albums(self.a2, [
            _album_record("Marshmallows", deezer_album_id=555),
            _album_record("Other", discogs_master_id=777),
            _album_record("Third", mb_release_group_id="rg-uuid"),
        ])

    def test_finds_an_album_under_a_different_artist(self):
        got = self.db.find_albums_by_source_id(deezer_album_id=555)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["title"], "Marshmallows")
        self.assertEqual(got[0]["artist_id"], self.a2)

    def test_finds_by_discogs_master_and_release_group(self):
        self.assertEqual(
            self.db.find_albums_by_source_id(discogs_master_id=777)[0]["title"],
            "Other")
        self.assertEqual(
            self.db.find_albums_by_source_id(
                mb_release_group_id="rg-uuid")[0]["title"],
            "Third")

    def test_unknown_id_returns_empty(self):
        self.assertEqual(self.db.find_albums_by_source_id(deezer_album_id=1), [])

    def test_no_criteria_returns_empty_rather_than_the_whole_table(self):
        # A caller that forgot its arguments must not be handed 1.4M rows.
        self.assertEqual(self.db.find_albums_by_source_id(), [])

    def test_returns_every_row_carrying_the_id(self):
        # A release duplicated across two contributor rows must return BOTH,
        # so the scan can own it on each. Owning only one leaves the twin
        # unowned and re-wantable -- the §5a duplicate-row class.
        self.db.upsert_albums(self.a1, [
            _album_record("Marshmallows", deezer_album_id=555)])
        got = self.db.find_albums_by_source_id(deezer_album_id=555)
        self.assertEqual(len(got), 2)
        self.assertEqual({r["artist_id"] for r in got}, {self.a1, self.a2})

    def test_criteria_are_ored_not_anded(self):
        # The scan may hold several ids for one album; any hit is a hit.
        got = self.db.find_albums_by_source_id(
            deezer_album_id=555, discogs_master_id=777)
        self.assertEqual({r["title"] for r in got}, {"Marshmallows", "Other"})


class SetOwnedForceMonitorTest(_DBFixture):
    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1",
            name="Test", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [_album_record("Album")])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def test_force_monitor_keeps_monitored_on_own(self):
        # The owned-track-sync use case wants owned albums to stay monitored.
        self.db.set_owned(self.album_id, True, force_monitor=True)
        row = self.db.get_album(self.album_id)
        self.assertEqual(row["owned"], 1)
        self.assertEqual(row["monitored"], 1)
        self.assertEqual(row["monitor_override"], 1)


class RemoveArtistCascadeTest(_DBFixture):
    def test_remove_cascades_to_albums_and_tracks(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test",
        )
        self.db.upsert_albums(aid, [_album_record("Album")])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": 1, "title": "T1"},
        ])
        self.db.remove_artist(aid)
        self.assertIsNone(self.db.get_artist(aid))
        self.assertEqual(self.db.get_albums_for_artist(aid), [])
        # Tracks gone too (FK ON DELETE CASCADE).
        self.assertEqual(self.db.get_album_tracks(album_id), [])


class UpdateSyncedAtTest(_DBFixture):
    def test_stamps_synced_at(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test",
        )
        self.assertIsNone(self.db.get_artist(aid)["synced_at"])
        self.db.update_artist_synced_at(aid)
        self.assertIsNotNone(self.db.get_artist(aid)["synced_at"])


class ReleaseTypeVocabTest(unittest.TestCase):
    """Sanity check that the Python-side vocab matches what the README
    documents — these are referenced from sources/*.py classifiers."""

    def test_expected_types_present(self):
        for t in ("Album", "EP", "Single", "Compilation", "Live",
                  "Soundtrack", "Remix", "Mixtape", "Demo", "Other"):
            self.assertIn(t, VALID_RELEASE_TYPES)


class GenreTest(_DBFixture):
    """m004 genre model: per-album genres deduped on a normalized key,
    aggregated up to artists, and used to filter the artist listing (OR)."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Dummy", 1994),
            _album_record("Portishead", 1997),
        ])
        albums = {a["title"]: a for a in self.db.get_albums_for_artist(self.aid)}
        self.dummy = albums["Dummy"]["id"]
        self.self_titled = albums["Portishead"]["id"]

    def _genre_ids(self):
        return {g["name"]: g["id"] for g in self.db.get_all_genres()}

    def test_set_and_get_album_genres_name_sorted(self):
        self.db.set_album_genres(self.dummy, ["Trip-Hop", "Electronic"])
        names = [g["name"] for g in self.db.get_genres_for_album(self.dummy)]
        self.assertEqual(names, ["Electronic", "Trip-Hop"])

    def test_normalized_variants_collapse_to_one_row(self):
        # Two albums tagged with separator/casing variants of one genre.
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        self.db.set_album_genres(self.self_titled, ["trip hop"])
        rows = [g for g in self.db.get_all_genres()
                if g["name"].lower().replace("-", " ") == "trip hop"]
        self.assertEqual(len(rows), 1)
        # First-seen display casing/spelling is preserved.
        self.assertEqual(rows[0]["name"], "Trip-Hop")
        # One artist owns both albums -> artist_count is 1, not 2.
        self.assertEqual(rows[0]["artist_count"], 1)

    def test_set_replaces_existing(self):
        self.db.set_album_genres(self.dummy, ["Rock"])
        self.db.set_album_genres(self.dummy, ["Jazz", "Funk"])
        names = {g["name"] for g in self.db.get_genres_for_album(self.dummy)}
        self.assertEqual(names, {"Jazz", "Funk"})

    def test_empty_list_clears(self):
        self.db.set_album_genres(self.dummy, ["Rock"])
        self.db.set_album_genres(self.dummy, [])
        self.assertEqual(self.db.get_genres_for_album(self.dummy), [])

    def test_blank_and_punctuation_only_ignored(self):
        self.db.set_album_genres(self.dummy, ["  ", "Rock", "!!!"])
        names = [g["name"] for g in self.db.get_genres_for_album(self.dummy)]
        self.assertEqual(names, ["Rock"])

    def test_get_artists_attaches_distinct_genres(self):
        # Same genre on both of the artist's albums shows once.
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        self.db.set_album_genres(self.self_titled, ["Trip-Hop"])
        artists = {a["name"]: a for a in self.db.get_artists()}
        self.assertEqual(
            [g["name"] for g in artists["Portishead"]["genres"]], ["Trip-Hop"]
        )

    def test_get_artists_genre_filter_is_or(self):
        bid, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Aphex Twin",
        )
        self.db.upsert_albums(bid, [_album_record("SAW", 1992)])
        b_album = {a["title"]: a
                   for a in self.db.get_albums_for_artist(bid)}["SAW"]["id"]
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        self.db.set_album_genres(b_album, ["IDM"])

        gids = self._genre_ids()
        both = self.db.get_artists(genre_ids=[gids["Trip-Hop"], gids["IDM"]])
        self.assertEqual({a["name"] for a in both}, {"Portishead", "Aphex Twin"})
        one = self.db.get_artists(genre_ids=[gids["IDM"]])
        self.assertEqual([a["name"] for a in one], ["Aphex Twin"])

    def test_genre_filter_composes_with_name_query(self):
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        gid = self._genre_ids()["Trip-Hop"]
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(q="port", genre_ids=[gid])],
            ["Portishead"],
        )
        # Name filter excludes the only genre match -> empty.
        self.assertEqual(self.db.get_artists(q="zzz", genre_ids=[gid]), [])

    def test_empty_genre_filter_returns_all(self):
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        self.assertEqual(len(self.db.get_artists(genre_ids=[])), 1)
        self.assertEqual(len(self.db.get_artists(genre_ids=None)), 1)

    def test_removing_artist_cascades_genre_links(self):
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        self.db.remove_artist(self.aid)  # albums -> album_genres cascade
        # The link is gone, so the genre drops out of the in-use listing.
        self.assertEqual(self.db.get_all_genres(), [])


class GenreBulkTest(_DBFixture):
    """set_album_genres_bulk: one transaction for many albums (the scan
    importers batch their per-album pushes through it). Must match
    set_album_genres semantics per item, skip-and-report unknown albums,
    and keep the materialized aggregation + genre cache current."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Dummy", 1994),
            _album_record("Portishead", 1997),
        ])
        albums = {a["title"]: a for a in self.db.get_albums_for_artist(self.aid)}
        self.dummy = albums["Dummy"]["id"]
        self.self_titled = albums["Portishead"]["id"]

    def test_bulk_sets_many_albums_across_artists(self):
        bid, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Aphex Twin",
        )
        self.db.upsert_albums(bid, [_album_record("SAW", 1992)])
        saw = self.db.get_albums_for_artist(bid)[0]["id"]

        missing = self.db.set_album_genres_bulk([
            (self.dummy, ["Trip-Hop", "Electronic"]),
            (self.self_titled, ["Trip-Hop"]),
            (saw, ["IDM"]),
        ])
        self.assertEqual(missing, [])
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_album(self.dummy)],
            ["Electronic", "Trip-Hop"],
        )
        gids = {g["name"]: g["id"] for g in self.db.get_all_genres()}
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(genre_ids=[gids["IDM"]])],
            ["Aphex Twin"],
        )
        self.assertEqual(
            {a["name"]
             for a in self.db.get_artists(genre_ids=[gids["Trip-Hop"]])},
            {"Portishead"},
        )

    def test_bulk_replaces_and_clears_like_per_album(self):
        self.db.set_album_genres(self.dummy, ["Rock"])
        self.db.set_album_genres(self.self_titled, ["Rock"])
        self.db.set_album_genres_bulk([
            (self.dummy, ["Jazz", "Funk"]),
            (self.self_titled, []),
        ])
        self.assertEqual(
            {g["name"] for g in self.db.get_genres_for_album(self.dummy)},
            {"Jazz", "Funk"},
        )
        self.assertEqual(self.db.get_genres_for_album(self.self_titled), [])

    def test_bulk_skips_and_reports_missing_albums(self):
        missing = self.db.set_album_genres_bulk([
            (self.dummy, ["Trip-Hop"]),
            (999999, ["Rock"]),
        ])
        self.assertEqual(missing, [999999])
        # The valid item still landed; the missing one wrote nothing (no
        # stray "Rock" genre row shows up as in-use).
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_album(self.dummy)],
            ["Trip-Hop"],
        )
        self.assertNotIn(
            "Rock", {g["name"] for g in self.db.get_all_genres()}
        )

    def test_bulk_refreshes_built_table_without_full_rebuild(self):
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        gids = {g["name"]: g["id"] for g in self.db.get_all_genres()}
        # Prime the materialized table, then rewrite via bulk: the targeted
        # per-artist refresh (not a stale-marking) must carry the change.
        self.assertEqual(
            len(self.db.get_artists(genre_ids=[gids["Trip-Hop"]])), 1
        )
        self.db.set_album_genres_bulk([(self.dummy, ["Dub"])])
        self.assertEqual(
            self.db.get_artists(genre_ids=[gids["Trip-Hop"]]), []
        )
        dub = {g["name"]: g["id"] for g in self.db.get_all_genres()}["Dub"]
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(genre_ids=[dub])],
            ["Portishead"],
        )
        self.assertEqual(
            self.db._artist_genres_built, self.db._artist_genres_gen
        )

    def test_bulk_invalidates_genre_cache(self):
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])
        self.db.get_all_genres()  # prime the cache
        self.db.set_album_genres_bulk([(self.self_titled, ["Ambient"])])
        self.assertIn(
            "Ambient", {g["name"] for g in self.db.get_all_genres()}
        )


class GenreAggregationTest(_DBFixture):
    """Artist-level genres are aggregated with the 30% share rule, not the raw
    album union: a genre tagged on only a small fraction of a sizeable catalog
    (a one-off collab / concept album) is dropped from the artist's tags, the
    genre filter, and the per-genre counts — consistently across all three."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Massive Attack",
        )
        # Five tagged albums: "Trip-Hop" on 4/5 (80% — kept), "Metal" on 1/5
        # (20% < 30% — a one-off, dropped).
        titles = ["A", "B", "C", "D", "E"]
        self.db.upsert_albums(
            self.aid,
            [_album_record(t, 1990 + i) for i, t in enumerate(titles)],
        )
        self.ids = {a["title"]: a["id"]
                    for a in self.db.get_albums_for_artist(self.aid)}
        for t in ["A", "B", "C", "D"]:
            self.db.set_album_genres(self.ids[t], ["Trip-Hop"])
        self.db.set_album_genres(self.ids["E"], ["Metal"])

    def test_one_off_dropped_from_artist_detail_tags(self):
        names = [g["name"] for g in self.db.get_genres_for_artist(self.aid)]
        self.assertEqual(names, ["Trip-Hop"])

    def test_one_off_dropped_from_library_row_tags(self):
        a = {x["name"]: x for x in self.db.get_artists()}["Massive Attack"]
        self.assertEqual([g["name"] for g in a["genres"]], ["Trip-Hop"])

    def test_one_off_drops_out_of_in_use_genre_list(self):
        rows = {g["name"]: g for g in self.db.get_all_genres()}
        # Trip-Hop qualifies for the artist; its count reflects that.
        self.assertEqual(rows["Trip-Hop"]["artist_count"], 1)
        # Metal qualifies for nobody -> gone from the genres subpage entirely.
        self.assertNotIn("Metal", rows)

    def test_filter_matches_kept_genre(self):
        gid = {g["name"]: g["id"] for g in self.db.get_all_genres()}["Trip-Hop"]
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(genre_ids=[gid])],
            ["Massive Attack"],
        )

    def test_filter_on_one_off_genre_returns_no_artist(self):
        # Metal still exists as an album-level genre; filtering the artist list
        # by it returns nobody, matching the hidden tag / dropped count.
        metal_id = {g["name"]: g["id"]
                    for g in self.db.get_genres_for_album(self.ids["E"])}["Metal"]
        self.assertEqual(self.db.get_artists(genre_ids=[metal_id]), [])

    def test_small_catalog_keeps_all_genres(self):
        # An artist with a single tagged album: too little to aggregate, so
        # the fallback keeps every genre rather than blanking them out.
        bid, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Burial",
        )
        self.db.upsert_albums(bid, [_album_record("Untrue", 2007)])
        album = self.db.get_albums_for_artist(bid)[0]["id"]
        self.db.set_album_genres(album, ["Dubstep", "Ambient"])
        a = {x["name"]: x for x in self.db.get_artists()}["Burial"]
        self.assertEqual(
            [g["name"] for g in a["genres"]], ["Ambient", "Dubstep"]
        )

    def test_caps_to_top_five_by_popularity(self):
        # Six genres all clear the 30% share rule, but only the five most
        # popular (by how many albums carry each) survive the default cap; the
        # least popular is dropped even though it qualifies.
        cid, _ = self.db.add_artist(
            source="discogs", source_artist_id="3", name="Prince",
        )
        self.db.upsert_albums(
            cid, [_album_record("T%d" % i, 1980 + i) for i in range(8)],
        )
        ids = [a["id"] for a in sorted(
            self.db.get_albums_for_artist(cid), key=lambda a: a["title"])]
        # (genre, how many of the 8 albums it appears on) — 3/8 = 0.375 still
        # clears the share rule, so all six qualify before the cap.
        plan = [("Pop", 8), ("Rock", 7), ("Jazz", 6),
                ("Funk", 5), ("Soul", 4), ("Metal", 3)]
        per_album: dict[int, list[str]] = {i: [] for i in range(8)}
        for name, count in plan:
            for i in range(count):
                per_album[i].append(name)
        for i, album_id in enumerate(ids):
            self.db.set_album_genres(album_id, per_album[i])

        got = {g["name"] for g in self.db.get_genres_for_artist(cid)}
        self.assertEqual(got, {"Pop", "Rock", "Jazz", "Funk", "Soul"})
        self.assertNotIn("Metal", got)
        # The cap is consistent: a capped-out genre matches no artist, so it is
        # absent from the in-use list and its filter returns nobody.
        self.assertNotIn("Metal", {g["name"] for g in self.db.get_all_genres()})
        metal_id = {g["name"]: g["id"]
                    for g in self.db.get_genres_for_album(ids[0])}["Metal"]
        self.assertEqual(self.db.get_artists(genre_ids=[metal_id]), [])

    def test_genre_params_react_to_set_setting_without_restart(self):
        # The formula knobs are resolved at query time from the settings
        # table; a UI edit (set_setting) must change the aggregation on the
        # very next query — no restart, no fresh Database instance. Raising
        # the share floor above Trip-Hop's 80% drops it from the tags.
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_artist(self.aid)],
            ["Trip-Hop"],
        )
        self.db.get_all_genres()  # prime both caches
        self.db.set_setting("config.SEEKR_GENRE_MIN_SHARE", "0.9")
        self.assertEqual(self.db.get_genres_for_artist(self.aid), [])
        self.assertEqual(self.db.get_all_genres(), [])
        # And delete_setting reverts it, again live.
        self.db.delete_setting("config.SEEKR_GENRE_MIN_SHARE")
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_artist(self.aid)],
            ["Trip-Hop"],
        )
        self.assertEqual(
            [g["name"] for g in self.db.get_all_genres()], ["Trip-Hop"],
        )


class ArtistGenresMaterializationTest(_DBFixture):
    """The m010 artist_genres table materializes the share-rule aggregation;
    these tests pin the maintenance paths that keep it from serving stale
    data: the per-artist refresh in set_album_genres, the remove_artist
    cascade, the first-read rebuild on a fresh Database instance, and the
    count_artists single-genre shortcut that reads the cached tallies."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead",
        )
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        self.dummy = self.db.get_albums_for_artist(self.aid)[0]["id"]
        self.db.set_album_genres(self.dummy, ["Trip-Hop"])

    def _gid(self, name):
        for g in self.db.get_all_genres():
            if g["name"] == name:
                return g["id"]
        raise AssertionError(f"genre {name!r} not in use")

    def test_set_album_genres_refreshes_built_table(self):
        # Prime the materialized table, then rewrite the album's tags. The
        # rewrite must update the table in place (set_album_genres does a
        # per-artist re-derive, not a stale-marking), so the very next reads
        # see the new aggregation without any full rebuild having run.
        trip_hop = self._gid("Trip-Hop")
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(genre_ids=[trip_hop])],
            ["Portishead"],
        )
        self.db.set_album_genres(self.dummy, ["Dub"])
        self.assertEqual(self.db.get_artists(genre_ids=[trip_hop]), [])
        dub = self._gid("Dub")
        self.assertEqual(
            [a["name"] for a in self.db.get_artists(genre_ids=[dub])],
            ["Portishead"],
        )
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_artist(self.aid)],
            ["Dub"],
        )
        # No full rebuild was pending — the targeted refresh carried it.
        self.assertEqual(
            self.db._artist_genres_built, self.db._artist_genres_gen
        )

    def test_remove_artist_cascades_built_table(self):
        # Prime, then remove: the FK cascade (not a rebuild) must clear the
        # artist's materialized rows, so the filter and the in-use genre
        # list go empty immediately.
        trip_hop = self._gid("Trip-Hop")
        self.db.get_artists(genre_ids=[trip_hop])  # prime
        self.db.remove_artist(self.aid)
        self.assertEqual(self.db.get_artists(genre_ids=[trip_hop]), [])
        self.assertEqual(self.db.get_all_genres(), [])
        with self.db._ro() as conn:
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM artist_genres"
            ).fetchone()["n"]
        self.assertEqual(n, 0)

    def test_fresh_instance_rebuilds_on_first_read(self):
        # A new Database on the same file (process restart) starts with the
        # table marked stale; its first read rebuilds from album_genres, so
        # rows written outside set_album_genres's refresh are repaired.
        trip_hop = self._gid("Trip-Hop")
        with self.db._tx() as conn:
            conn.execute("DELETE FROM artist_genres")  # simulate drift
        db2 = Database(str(self.db_path))
        try:
            self.assertEqual(
                [a["name"] for a in db2.get_artists(genre_ids=[trip_hop])],
                ["Portishead"],
            )
        finally:
            db2.close()

    def test_count_artists_single_genre_matches_filter(self):
        # The single-genre/no-other-filters tally comes from the cached
        # get_all_genres() counts; it must equal what the SQL path returns.
        other, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Massive Attack",
        )
        self.db.upsert_albums(other, [_album_record("Mezzanine", 1998)])
        mezz = self.db.get_albums_for_artist(other)[0]["id"]
        self.db.set_album_genres(mezz, ["Trip-Hop"])

        trip_hop = self._gid("Trip-Hop")
        self.assertEqual(self.db.count_artists(genre_ids=[trip_hop]), 2)
        self.assertEqual(
            self.db.count_artists(genre_ids=[trip_hop]),
            len(self.db.get_artists(genre_ids=[trip_hop])),
        )
        # A genre id that qualifies for no artist counts zero.
        self.assertEqual(self.db.count_artists(genre_ids=[999999]), 0)
        # Composed filters take the SQL path and still agree.
        self.assertEqual(
            self.db.count_artists(q="massive", genre_ids=[trip_hop]), 1
        )
        self.assertEqual(
            self.db.count_artists(letter="P", genre_ids=[trip_hop]), 1
        )


class CollectionStatsTest(_DBFixture):
    """collection_stats() is cached; every test primes the cache with a read
    *before* writing so a missed invalidation shows up as a stale tally."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead",
        )

    def test_empty(self):
        self.assertEqual(self.db.collection_stats(), {"albums": 0, "owned": 0})

    def test_upsert_albums_invalidates(self):
        self.db.collection_stats()  # prime
        self.db.upsert_albums(self.aid, [
            _album_record("Dummy", 1994),
            _album_record("Portishead", 1997),
        ])
        self.assertEqual(self.db.collection_stats(), {"albums": 2, "owned": 0})

    def test_set_owned_invalidates(self):
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        album = self.db.get_albums_for_artist(self.aid)[0]["id"]
        self.db.collection_stats()  # prime
        self.db.set_owned(album, True)
        self.assertEqual(self.db.collection_stats(), {"albums": 1, "owned": 1})
        self.db.set_owned(album, False)
        self.assertEqual(self.db.collection_stats(), {"albums": 1, "owned": 0})

    def test_remove_artist_invalidates(self):
        self.db.upsert_albums(self.aid, [_album_record("Dummy", 1994)])
        self.db.collection_stats()  # prime
        self.db.remove_artist(self.aid)
        self.assertEqual(self.db.collection_stats(), {"albums": 0, "owned": 0})

    def test_caller_mutation_does_not_poison_cache(self):
        stats = self.db.collection_stats()
        stats["albums"] = 999
        self.assertEqual(self.db.collection_stats()["albums"], 0)


class CollectionStatsDedupTest(_DBFixture):
    """The masthead counts releases, not rows. A collaboration album is filed
    once per credited artist, so counting rows double-counts it — the tallies
    collapse rows that carry the same source release id."""

    def setUp(self):
        super().setUp()
        self.a1, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Seven Lions",
        )
        self.a2, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Blastoyz",
        )

    def _own_all(self):
        for aid in (self.a1, self.a2):
            for album in self.db.get_albums_for_artist(aid):
                self.db.set_owned(album["id"], True)

    def test_same_release_group_under_two_artists_counts_once(self):
        for aid in (self.a1, self.a2):
            self.db.upsert_albums(aid, [
                _album_record("Pantheon", mb_release_group_id="rg-1"),
            ])
        self._own_all()
        self.assertEqual(
            self.db.collection_stats(), {"albums": 1, "owned": 1},
        )

    def test_collapses_on_discogs_and_deezer_ids_too(self):
        for aid in (self.a1, self.a2):
            self.db.upsert_albums(aid, [
                _album_record("Discogs Split", discogs_master_id=55),
                _album_record("Deezer Split", deezer_album_id=77),
            ])
        self._own_all()
        self.assertEqual(
            self.db.collection_stats(), {"albums": 2, "owned": 2},
        )

    def test_rows_without_any_source_id_stay_distinct(self):
        # No release id to collapse on: two rows, two releases. Identical
        # titles must NOT merge — same-titled albums by different artists
        # are different releases.
        for aid in (self.a1, self.a2):
            self.db.upsert_albums(aid, [_album_record("Untitled")])
        self._own_all()
        self.assertEqual(
            self.db.collection_stats(), {"albums": 2, "owned": 2},
        )

    def test_partly_owned_collaboration_counts_as_owned_once(self):
        for aid in (self.a1, self.a2):
            self.db.upsert_albums(aid, [
                _album_record("Pantheon", mb_release_group_id="rg-1"),
            ])
        # Only one side's row is flagged owned (the scan binds the folder to
        # one artist), but the release is owned.
        first = self.db.get_albums_for_artist(self.a1)[0]["id"]
        self.db.set_owned(first, True)
        self.assertEqual(
            self.db.collection_stats(), {"albums": 1, "owned": 1},
        )

    def test_unowned_collaboration_is_not_counted_as_owned(self):
        for aid in (self.a1, self.a2):
            self.db.upsert_albums(aid, [
                _album_record("Pantheon", mb_release_group_id="rg-1"),
            ])
        self.assertEqual(
            self.db.collection_stats(), {"albums": 1, "owned": 0},
        )

    def test_distinct_releases_by_one_artist_still_count_separately(self):
        self.db.upsert_albums(self.a1, [
            _album_record("Album One", mb_release_group_id="rg-1"),
            _album_record("Album Two", mb_release_group_id="rg-2"),
            _album_record("Album Three"),
        ])
        self._own_all()
        self.assertEqual(
            self.db.collection_stats(), {"albums": 3, "owned": 3},
        )


class SettingsTest(_DBFixture):
    """The m003 generic key/value settings store."""

    def test_missing_key_returns_none(self):
        self.assertIsNone(self.db.get_setting("nope"))

    def test_set_then_get(self):
        self.db.set_setting("some_key", "abc123")
        self.assertEqual(self.db.get_setting("some_key"), "abc123")

    def test_set_overwrites(self):
        self.db.set_setting("k", "v1")
        self.db.set_setting("k", "v2")
        self.assertEqual(self.db.get_setting("k"), "v2")

    def test_delete(self):
        self.db.set_setting("k", "v")
        self.db.delete_setting("k")
        self.assertIsNone(self.db.get_setting("k"))

    def test_delete_missing_is_noop(self):
        self.db.delete_setting("never-existed")  # must not raise


class WithGenresFlagTest(_DBFixture):
    """get_artists(with_genres=False) skips genre hydration entirely —
    the bulk-sync path uses it to avoid the aggregation query and its
    one-placeholder-per-artist IN list."""

    def test_with_genres_false_skips_hydration(self):
        self.db.add_artist(source="discogs", source_artist_id="1", name="A")
        rows = self.db.get_artists(with_genres=False)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("genres", rows[0])

    def test_default_attaches_genres_key(self):
        self.db.add_artist(source="discogs", source_artist_id="1", name="A")
        self.assertEqual(self.db.get_artists()[0]["genres"], [])

    def test_columns_selects_explicit_shape_only(self):
        self.db.add_artist(source="discogs", source_artist_id="1", name="A",
                           discogs_id=5)
        rows = self.db.get_artists(
            with_genres=False, columns=("id", "name", "synced_at"))
        self.assertEqual(set(rows[0]), {"id", "name", "synced_at"})
        self.assertNotIn("profile", rows[0])  # no bio dragged along

    def test_columns_rejects_unknown_column(self):
        with self.assertRaises(ValueError):
            self.db.get_artists(columns=("id", "name", "bogus"))


class GenreCacheTest(_DBFixture):
    """get_all_genres is cached; the writers that change its inputs
    (set_album_genres, remove_artist's cascade) must invalidate it."""

    def _seed(self):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A",
        )
        self.db.upsert_albums(aid, [_album_record("X")])
        return aid, self.db.get_albums_for_artist(aid)[0]["id"]

    def test_set_album_genres_invalidates_cache(self):
        _, album_id = self._seed()
        self.assertEqual(self.db.get_all_genres(), [])  # primes the cache
        self.db.set_album_genres(album_id, ["Ambient"])
        self.assertEqual(
            [g["name"] for g in self.db.get_all_genres()], ["Ambient"],
        )

    def test_remove_artist_invalidates_cache(self):
        aid, album_id = self._seed()
        self.db.set_album_genres(album_id, ["Ambient"])
        self.assertEqual(len(self.db.get_all_genres()), 1)  # primes the cache
        self.db.remove_artist(aid)
        self.assertEqual(self.db.get_all_genres(), [])

    def test_cached_list_not_aliased_to_caller(self):
        _, album_id = self._seed()
        self.db.set_album_genres(album_id, ["Ambient"])
        first = self.db.get_all_genres()
        first.append({"id": -1, "name": "junk", "artist_count": 0})
        self.assertEqual(len(self.db.get_all_genres()), 1)


class UpdateArtistMetaTest(_DBFixture):
    def _seed(self) -> int:
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Meta",
            thumb="old-thumb",
        )
        return aid

    def test_stores_fields_and_stamps(self):
        aid = self._seed()
        self.db.update_artist_meta(
            aid, thumb="t", image="i", profile="bio text", bio_source="discogs",
        )
        a = self.db.get_artist(aid)
        self.assertEqual(a["thumb"], "t")
        self.assertEqual(a["image"], "i")
        self.assertEqual(a["profile"], "bio text")
        self.assertEqual(a["bio_source"], "discogs")
        self.assertIsNotNone(a["meta_synced_at"])

    def test_none_fields_keep_stored_values(self):
        aid = self._seed()
        self.db.update_artist_meta(aid, image="i", profile="bio")
        # A later fetch that came back empty-handed must not blank out
        # what an earlier one stored — only the stamp moves.
        self.db.update_artist_meta(aid)
        a = self.db.get_artist(aid)
        self.assertEqual(a["thumb"], "old-thumb")  # from add_artist
        self.assertEqual(a["image"], "i")
        self.assertEqual(a["profile"], "bio")
        self.assertIsNotNone(a["meta_synced_at"])

    def test_touch_synced_false_keeps_stamp(self):
        aid = self._seed()
        self.db.update_artist_meta(aid, profile="first")
        stamp = self.db.get_artist(aid)["meta_synced_at"]
        # A bio-only update (SEEKR_BIO_SOURCE switch) replaces the text but
        # must not move the refresh window.
        self.db.update_artist_meta(
            aid, profile="second", bio_source="lastfm", touch_synced=False,
        )
        a = self.db.get_artist(aid)
        self.assertEqual(a["profile"], "second")
        self.assertEqual(a["bio_source"], "lastfm")
        self.assertEqual(a["meta_synced_at"], stamp)


class PingTest(_DBFixture):
    def test_ping_does_not_raise(self):
        self.db.ping()


class UsersDisabledTest(_DBFixture):
    """The disable/enable helpers and the enabled-admin headcount used by the
    delete/demote/disable guards."""

    def test_new_user_is_enabled(self):
        uid = self.db.create_user("bob", "h", "user", "Bob")
        self.assertEqual(self.db.get_user(uid)["disabled"], 0)

    def test_set_disabled_round_trips(self):
        uid = self.db.create_user("bob", "h", "user", "Bob")
        self.db.set_user_disabled(uid, True)
        self.assertEqual(self.db.get_user(uid)["disabled"], 1)
        self.db.set_user_disabled(uid, False)
        self.assertEqual(self.db.get_user(uid)["disabled"], 0)

    def test_count_enabled_admins_ignores_disabled_and_non_admins(self):
        a1 = self.db.create_user("a1", "h", "admin", "A1")
        self.db.create_user("a2", "h", "admin", "A2")
        self.db.create_user("u", "h", "user", "U")
        self.assertEqual(self.db.count_enabled_admins(), 2)
        self.db.set_user_disabled(a1, True)
        # A disabled admin no longer counts as a usable admin, though the raw
        # admin headcount still sees it.
        self.assertEqual(self.db.count_enabled_admins(), 1)
        self.assertEqual(self.db.count_admins(), 2)

    def test_the_last_enabled_admin_cannot_be_removed(self):
        from db import LastAdminError
        admin = self.db.create_user("root", "h", "admin", "Root")
        for write in (lambda: self.db.update_user_role(admin, "user"),
                      lambda: self.db.set_user_disabled(admin, True),
                      lambda: self.db.delete_user(admin)):
            with self.assertRaises(LastAdminError):
                write()
        self.assertEqual(self.db.get_user(admin)["role"], "admin")
        self.assertEqual(self.db.get_user(admin)["disabled"], 0)

    def test_a_disabled_admin_can_go_while_one_enabled_admin_remains(self):
        # The old caller-side guard counted enabled admins but fired for ANY
        # admin target, so this was refused as "the only admin".
        self.db.create_user("root", "h", "admin", "Root")
        ghost = self.db.create_user("ghost", "h", "admin", "Ghost")
        self.db.set_user_disabled(ghost, True)
        self.db.update_user_role(ghost, "user")
        self.db.delete_user(ghost)
        self.assertIsNone(self.db.get_user(ghost))

    def test_two_admins_demoting_each_other_at_once_leave_one(self):
        # Count-then-write in the callers let both demotions pass the count.
        # The guard now runs inside the write transaction, under the lock.
        import threading
        from db import LastAdminError
        a = self.db.create_user("a", "h", "admin", "A")
        b = self.db.create_user("b", "h", "admin", "B")
        barrier = threading.Barrier(2)
        refused = []

        def demote(uid):
            barrier.wait()
            try:
                self.db.update_user_role(uid, "user")
            except LastAdminError:
                refused.append(uid)

        threads = [threading.Thread(target=demote, args=(u,)) for u in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(refused), 1)
        self.assertEqual(self.db.count_enabled_admins(), 1)


class DownloadLogTest(_DBFixture):
    """The download_log helpers: open/close a row, list + filter, the
    account-sharing rollup, and retention pruning."""

    def _start(self, **kw):
        params = dict(
            user_id=None, username="alice", role="user", ip="1.2.3.4",
            user_agent="UA", kind="album", target_id=1, title="A — X",
            file_count=2, planned_bytes=100,
        )
        params.update(kw)
        return self.db.start_download_log(**params)

    def test_start_then_finish_records_actual_bytes(self):
        log_id = self._start(planned_bytes=100)
        rows = self.db.list_download_log()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "started")
        self.assertEqual(rows[0]["bytes_sent"], 0)
        self.assertIsNone(rows[0]["finished_at"])

        self.db.finish_download_log(log_id, 97, "completed")
        row = self.db.list_download_log()[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["bytes_sent"], 97)
        self.assertEqual(row["planned_bytes"], 100)
        self.assertIsNotNone(row["finished_at"])

    def test_list_filters_by_user_and_orders_newest_first(self):
        uid = self.db.create_user("bob", "h", "user", "Bob")
        self._start(user_id=uid, username="Bob", target_id=1)
        self._start(user_id=None, username="alice", target_id=2)
        self.assertEqual(len(self.db.list_download_log()), 2)
        mine = self.db.list_download_log(user_id=uid)
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["username"], "Bob")

    def test_ip_summary_counts_distinct_ips_per_account(self):
        uid = self.db.create_user("carol", "h", "downloader", "Carol")
        for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.2"):
            log_id = self._start(user_id=uid, username="Carol", ip=ip)
            self.db.finish_download_log(log_id, 50, "completed")
        summary = self.db.download_log_ip_summary()
        self.assertEqual(len(summary), 1)
        row = summary[0]
        self.assertEqual(row["distinct_ips"], 2)
        self.assertEqual(row["download_count"], 3)
        self.assertEqual(row["total_bytes"], 150)

    def test_ip_summary_keeps_deleted_users_separate(self):
        # Deleted accounts land with user_id NULL (FK SET NULL); their
        # histories must not fuse into one rollup row — that would combine
        # two users' IP sets into a false account-sharing flag under one
        # arbitrary name.
        u1 = self.db.create_user("erin", "h", "user", "Erin")
        u2 = self.db.create_user("finn", "h", "user", "Finn")
        self._start(user_id=u1, username="Erin", ip="10.0.0.1")
        self._start(user_id=u2, username="Finn", ip="10.0.0.2")
        self.db.delete_user(u1)
        self.db.delete_user(u2)
        summary = self.db.download_log_ip_summary()
        by_name = {s["username"]: s for s in summary}
        self.assertEqual(sorted(by_name), ["Erin", "Finn"])
        self.assertEqual(by_name["Erin"]["distinct_ips"], 1)
        self.assertEqual(by_name["Finn"]["distinct_ips"], 1)

    def test_abort_stale_download_logs_closes_started_rows(self):
        # A crash mid-stream leaves the row 'started' forever; the startup
        # sweep closes it out as aborted. Finished rows are untouched.
        stale = self._start()
        done = self._start()
        self.db.finish_download_log(done, 42, "completed")
        self.assertEqual(self.db.abort_stale_download_logs(), 1)
        rows = {r["id"]: r for r in self.db.list_download_log()}
        self.assertEqual(rows[stale]["status"], "aborted")
        self.assertIsNotNone(rows[stale]["finished_at"])
        self.assertEqual(rows[done]["status"], "completed")
        self.assertEqual(rows[done]["bytes_sent"], 42)
        # Idempotent: nothing left to close.
        self.assertEqual(self.db.abort_stale_download_logs(), 0)

    def test_history_survives_user_deletion(self):
        uid = self.db.create_user("dave", "h", "user", "Dave")
        self._start(user_id=uid, username="Dave")
        self.db.delete_user(uid)
        rows = self.db.list_download_log()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["user_id"])      # FK set null
        self.assertEqual(rows[0]["username"], "Dave")  # snapshot survives

    def test_prune_removes_only_old_rows(self):
        self._start()       # fresh row, started_at = now -> kept
        old_id = self._start()
        # Backdate one row well past any positive retention window. Open the
        # write tx only around the UPDATE (start_download_log takes the same
        # lock, so the id must be obtained before entering the tx).
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE download_log SET started_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00+00:00", old_id),
            )
        self.assertEqual(self.db.prune_download_log(30), 1)
        self.assertEqual(len(self.db.list_download_log()), 1)

    def test_prune_zero_days_is_noop(self):
        self._start()
        self.assertEqual(self.db.prune_download_log(0), 0)
        self.assertEqual(len(self.db.list_download_log()), 1)


class AlbumsNeedingGenresTest(_DBFixture):
    """albums_needing_genres: candidate selection for the LB genre backfill."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Test Artist",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Unowned NoGenre", 2001, mb_release_group_id="rg-a"),
            _album_record("Unowned Genred", 2002, mb_release_group_id="rg-b"),
            _album_record("Unowned NoRG", 2003),
            _album_record("Owned Genred", 2004, mb_release_group_id="rg-c"),
        ])
        self.al = {a["title"]: a for a in self.db.get_albums_for_artist(self.aid)}
        # One unowned album already has genres (Phase 5 can genre unowned rows).
        self.db.set_album_genres(self.al["Unowned Genred"]["id"], ["rock"])
        # One owned album with scanned genres.
        self.db.set_owned(self.al["Owned Genred"]["id"], True)
        self.db.set_album_genres(self.al["Owned Genred"]["id"], ["scanned"])

    def test_default_is_unowned_ungenred_with_rg(self):
        rows = self.db.albums_needing_genres()
        self.assertEqual({r["album_id"] for r in rows},
                         {self.al["Unowned NoGenre"]["id"]})
        self.assertEqual(rows[0]["mb_release_group_id"], "rg-a")
        self.assertEqual(rows[0]["owned"], 0)

    def test_include_owned_adds_owned_regardless_of_genres(self):
        rows = self.db.albums_needing_genres(include_owned=True)
        self.assertEqual({r["album_id"] for r in rows}, {
            self.al["Unowned NoGenre"]["id"],
            self.al["Owned Genred"]["id"],
        })

    def test_limit_windows_by_id(self):
        rows = self.db.albums_needing_genres(include_owned=True, limit=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["album_id"], self.al["Unowned NoGenre"]["id"])


class EmptyArtistsTest(_DBFixture):
    """empty_artists(): buckets artists carrying no useful albums into
    resyncable (no albums, has a cross-ref id), phantom (no albums, no
    cross-ref id), and shells (has albums but owns none)."""

    def _artist(self, name, **ids):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=name,  # unique per test artist
            name=name, **ids,
        )
        return aid

    def _album(self, aid, title, owned=False):
        self.db.upsert_albums(aid, [_album_record(title)])
        if owned:
            alb = self.db.get_albums_for_artist(aid)
            self.db.set_owned(alb[-1]["id"], True)

    def test_buckets(self):
        resync = self._artist("Resync", mb_id="mb-1")      # 0 albums, has an id
        phantom = self._artist("Phantom")                   # 0 albums, no id
        shell = self._artist("Shell")                        # albums, owns none
        self._album(shell, "Unowned")
        normal = self._artist("Normal")                      # owns an album -> excluded
        self._album(normal, "Owned", owned=True)

        out = self.db.empty_artists()
        ids = lambda k: {a["id"] for a in out[k]}
        self.assertEqual(ids("resyncable"), {resync})
        self.assertEqual(ids("phantom"), {phantom})
        self.assertEqual(ids("shells"), {shell})
        self.assertNotIn(
            normal,
            ids("resyncable") | ids("dead") | ids("phantom") | ids("shells"),
        )

    def test_same_named_artists_come_back_in_a_stable_order(self):
        """The tiebreaker used to be a second `ar.name`, which ties again on
        the same column and leaves the pair's order to the query plan. Two
        artists sharing a name is not exotic here — an m033 placeholder and
        an unresolved duplicate both produce one — and the buckets are
        rendered as checkbox lists the operator ticks, so a pair that swaps
        places between renders is a pair they can delete the wrong one of.
        """
        first = self._artist("Twin")
        # add_artist keys on source_artist_id, so this is a second row with
        # the same display name rather than an upsert of the first.
        second, _ = self.db.add_artist(
            source="discogs", source_artist_id="twin-2", name="Twin")
        orders = set()
        for _ in range(5):
            out = self.db.empty_artists()
            orders.add(tuple(a["id"] for a in out["phantom"]))
        self.assertEqual(1, len(orders), f"order varied between runs: {orders}")
        self.assertEqual((min(first, second), max(first, second)),
                         orders.pop())

    def test_shell_with_xref_stays_in_shells(self):
        # A shell (has releases, owns none) that ALSO carries a source id must
        # land in shells, not resyncable: the release_count check takes
        # precedence over the cross-ref check. Guards against a refactor that
        # tests the xref first and misroutes shells into the resync sweep.
        shell = self._artist("ShellWithId", mb_id="mb-9")
        self._album(shell, "Unowned")
        out = self.db.empty_artists()
        ids = lambda k: {a["id"] for a in out[k]}
        self.assertEqual(ids("shells"), {shell})
        self.assertNotIn(shell, ids("resyncable"))

    def test_partial_ownership_excluded(self):
        # Owning even one of several albums makes an artist non-empty; it must
        # appear in no bucket (owned_count > 0 fails the HAVING clause).
        partial = self._artist("Partial")
        self._album(partial, "Unowned")
        self._album(partial, "Owned", owned=True)
        out = self.db.empty_artists()
        all_ids = {a["id"] for k in out for a in out[k]}
        self.assertNotIn(partial, all_ids)

    def test_resyncable_splits_into_dead_on_synced_at(self):
        # Zero-album artists with a cross-ref id split on synced_at: one that
        # has never synced stays resyncable (a sweep may still populate it);
        # one whose sync completed (synced_at set) but produced nothing is
        # dead-at-source — a wrong/empty link that re-syncing can't fix.
        never = self._artist("Never", mb_id="mb-never")   # synced_at NULL
        swept = self._artist("Swept", mb_id="mb-swept")    # synced_at set
        self.db.update_artist_synced_at(swept)
        out = self.db.empty_artists()
        ids = lambda k: {a["id"] for a in out[k]}
        self.assertEqual(ids("resyncable"), {never})
        self.assertEqual(ids("dead"), {swept})
        self.assertNotIn(swept, ids("resyncable"))
        self.assertNotIn(never, ids("dead"))

    def test_remove_artists_batch(self):
        a = self._artist("A")
        b = self._artist("B")
        c = self._artist("C")
        self.db.remove_artists([a, b])
        remaining = {r["id"] for r in self.db.get_artists(limit=None, with_genres=False)}
        self.assertEqual(remaining, {c})

    def test_remove_artists_past_one_chunk(self):
        # Deleted in chunks of bound variables; every chunk must land, not
        # just the first.
        ids = [self._artist("A%d" % n) for n in range(2500)]
        keep = self._artist("Keep")
        self.db.remove_artists(ids)
        remaining = {r["id"] for r in self.db.get_artists(limit=None, with_genres=False)}
        self.assertEqual(remaining, {keep})

    def test_remove_artists_empty_noop(self):
        a = self._artist("A")
        self.db.remove_artists([])   # must not raise, must delete nothing
        remaining = {r["id"] for r in self.db.get_artists(limit=None, with_genres=False)}
        self.assertEqual(remaining, {a})


class CountDeadAtSourceTest(_DBFixture):
    """count_dead_at_source(): the cheap tally behind the library status strip.

    It must agree with empty_artists()['dead'] on which artists qualify, while
    costing an index probe per artist instead of a grouped scan of every album
    — the strip runs on every library page view, empty_artists() does not.
    """

    def _artist(self, name, **ids):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=name, name=name, **ids,
        )
        return aid

    def test_artist_with_albums_is_not_counted(self):
        aid = self._artist("HasReleases", mb_id="mb-1")
        self.db.update_artist_synced_at(aid)
        self.db.upsert_albums(aid, [_album_record("A Record")])
        self.assertEqual(self.db.count_dead_at_source(), 0)

    def test_synced_with_a_source_id_and_no_albums_is_counted(self):
        aid = self._artist("Dead", mb_id="mb-2")
        self.db.update_artist_synced_at(aid)
        self.assertEqual(self.db.count_dead_at_source(), 1)

    def test_never_synced_is_not_counted(self):
        # Zero albums but no sync has completed: a re-sync can still pull a
        # discography, so this is the resyncable bucket, not an alert.
        self._artist("Fresh", mb_id="mb-3")
        self.assertEqual(self.db.count_dead_at_source(), 0)

    def test_artist_without_any_source_id_is_not_counted(self):
        # The phantom bucket. A re-sync cannot help it and it is not an alert,
        # so the strip must not report it.
        aid = self._artist("Phantom")
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE artists SET discogs_id = NULL, mb_id = NULL, "
                "deezer_id = NULL WHERE id = ?", (aid,),
            )
        self.db.update_artist_synced_at(aid)
        self.assertEqual(self.db.count_dead_at_source(), 0)

    def test_the_query_uses_the_partial_index(self):
        """The whole point of m022, and the one thing a unit test can pin.

        SQLite uses a partial index only when the statement's WHERE implies the
        index's WHERE. Reword count_dead_at_source()'s conditions and SQLite
        silently falls back to a full scan of `artists` — which is ~31 MiB of
        bio text on the real catalogue, 65-88 ms instead of 27 ms. That failure
        is invisible to every other test here, because the answers stay correct.
        """
        # db_module.DEAD_AT_SOURCE_SQL, not a copy of it: a copy could keep
        # passing while the query production runs regressed.
        with self.db._ro() as conn:
            plan = "\n".join(
                str(r[-1]) for r in conn.execute(
                    "EXPLAIN QUERY PLAN " + db_module.DEAD_AT_SOURCE_SQL)
            )
        self.assertIn("idx_artists_dead_probe", plan,
                      f"count_dead_at_source() stopped using the partial "
                      f"index; plan was:\n{plan}")
        self.assertNotIn("SCAN artists", plan, f"plan was:\n{plan}")

    def test_the_index_exists_after_migration(self):
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='idx_artists_dead_probe'").fetchone()
        self.assertIsNotNone(row, "m022 did not create idx_artists_dead_probe")

    def test_agrees_with_the_empty_artists_dead_bucket(self):
        # The two queries derive the same condition by different means; if they
        # ever disagree the strip is lying about a page the operator will open.
        dead = self._artist("Dead", mb_id="mb-4")
        self.db.update_artist_synced_at(dead)
        fresh = self._artist("Fresh", mb_id="mb-5")
        has = self._artist("Has", mb_id="mb-6")
        self.db.update_artist_synced_at(has)
        self.db.upsert_albums(has, [_album_record("Something")])

        self.assertEqual(
            self.db.count_dead_at_source(),
            len(self.db.empty_artists()["dead"]),
        )


class SearchCatalogueTest(_DBFixture):
    """db.search_catalogue — the topbar search. Artists come from the
    normalized_name index (15k rows), albums from the m021 FTS5 index."""

    def setUp(self):
        super().setUp()
        self.artist_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Radiohead",
        )
        self.db.upsert_albums(
            self.artist_id,
            [_album_record("Kid A", 2000), _album_record("OK Computer", 1997)],
        )

    def test_finds_album_by_title(self):
        out = self.db.search_catalogue("kid")
        self.assertEqual([a["title"] for a in out["albums"]], ["Kid A"])

    def test_album_rows_carry_their_artist(self):
        album = self.db.search_catalogue("kid")["albums"][0]
        self.assertEqual(album["artist_name"], "Radiohead")
        self.assertEqual(album["artist_id"], self.artist_id)

    def test_finds_artist_by_name(self):
        out = self.db.search_catalogue("radio")
        self.assertEqual([a["name"] for a in out["artists"]], ["Radiohead"])

    def test_artist_match_is_substring_not_just_prefix(self):
        # The library filter already matches mid-name ("head" -> Radiohead);
        # the topbar must not be stricter than the filter it supersedes.
        out = self.db.search_catalogue("diohea")
        self.assertEqual([a["name"] for a in out["artists"]], ["Radiohead"])

    def test_word_order_independent(self):
        out = self.db.search_catalogue("computer ok")
        self.assertEqual([a["title"] for a in out["albums"]], ["OK Computer"])

    def test_blank_query_returns_nothing(self):
        self.assertEqual(
            self.db.search_catalogue("   "), {"artists": [], "albums": []}
        )

    def test_no_match_returns_empty_lists(self):
        self.assertEqual(
            self.db.search_catalogue("zzzznothing"),
            {"artists": [], "albums": []},
        )

    def test_limit_is_respected(self):
        out = self.db.search_catalogue("radiohead", limit=1)
        self.assertEqual(len(out["albums"]), 1)

    def test_fts_punctuation_does_not_raise(self):
        # A bare quote, paren or bare operator word is an FTS5 syntax error
        # unless the term is quoted; a user typing one must get results, not
        # a 500.
        for term in ['kid"', "kid (", "AND", "*", "NEAR", "^", "-kid"]:
            with self.subTest(term=term):
                self.db.search_catalogue(term)  # must not raise

    def test_prefix_artist_matches_rank_before_mid_name_ones(self):
        # Searching "radio" should surface Radiohead before an artist that
        # merely contains the word. The artist half runs the prefix query
        # first (an index range scan) and only fills from the substring query
        # if the prefix under-fills, which is both faster and better ranked
        # than one sorted substring scan.
        self.db.add_artist(
            source="discogs", source_artist_id="3", name="The Radio Dept.",
        )
        names = [a["name"] for a in self.db.search_catalogue("radio")["artists"]]
        self.assertEqual(names[0], "Radiohead")
        self.assertIn("The Radio Dept.", names)

    def test_substring_only_match_still_found(self):
        # Nothing prefix-matches "diohea", so the fill query must supply it.
        names = [a["name"] for a in self.db.search_catalogue("diohea")["artists"]]
        self.assertEqual(names, ["Radiohead"])

    def test_artist_limit_respected_across_both_queries(self):
        for i, name in enumerate(["Radio One", "Radio Two", "Big Radio"]):
            self.db.add_artist(
                source="discogs", source_artist_id=f"1{i}", name=name,
            )
        out = self.db.search_catalogue("radio", limit=2)
        self.assertEqual(len(out["artists"]), 2)

    def test_no_duplicate_artist_across_prefix_and_fill(self):
        # A prefix match also satisfies the substring pattern; it must not be
        # returned twice.
        names = [a["name"] for a in self.db.search_catalogue("radio")["artists"]]
        self.assertEqual(len(names), len(set(names)))

    def test_album_candidate_cap_does_not_break_small_results(self):
        # The album half bounds how many FTS matches it scores. Well under the
        # cap, behaviour must be unchanged.
        out = self.db.search_catalogue("kid")
        self.assertEqual([a["title"] for a in out["albums"]], ["Kid A"])

    def test_owned_albums_rank_before_unowned(self):
        # With a bounded candidate set, a broad term's 8 shown rows are picked
        # from the first N matches — "best of an arbitrary slice". Ranking
        # owned/wanted first makes that slice useful instead of arbitrary:
        # in a personal library, an album you have is the more likely target.
        self.db.upsert_albums(self.artist_id, [
            _album_record("Live At Wembley", 1990),
            _album_record("Live At Reading", 1991),
            _album_record("Live In Paris", 1992),
        ])
        rows = {a["title"]: a["id"]
                for a in self.db.get_albums_for_artist(self.artist_id)}
        self.db.set_owned(rows["Live In Paris"], True)
        titles = [a["title"] for a in self.db.search_catalogue("live")["albums"]]
        self.assertEqual(titles[0], "Live In Paris")

    def test_owned_only_finds_an_owned_album_past_the_candidate_cap(self):
        # The downloader role's scope. The owned filter must apply inside the
        # capped FTS slice: filtering after it returned nothing whenever the
        # first _SEARCH_CANDIDATES matches were all unowned.
        self.db.upsert_albums(self.artist_id, [
            _album_record("Live At Wembley", 1990),
            _album_record("Live At Reading", 1991),
            _album_record("Live In Paris", 1992),
        ])
        rows = {a["title"]: a["id"]
                for a in self.db.get_albums_for_artist(self.artist_id)}
        self.db.set_owned(rows["Live In Paris"], True)
        with patch.object(db_module, "_SEARCH_CANDIDATES", 1):
            out = self.db.search_catalogue("live", owned_only=True)
        self.assertEqual([a["title"] for a in out["albums"]], ["Live In Paris"])

    def test_wanted_albums_rank_before_plain_ones(self):
        self.db.upsert_albums(self.artist_id, [
            _album_record("Tour A", 1990), _album_record("Tour B", 1991),
        ])
        rows = {a["title"]: a["id"]
                for a in self.db.get_albums_for_artist(self.artist_id)}
        self.db.set_album_wanted(rows["Tour B"], True)
        titles = [a["title"] for a in self.db.search_catalogue("tour")["albums"]]
        self.assertEqual(titles[0], "Tour B")

    def test_accent_folded_artist_match(self):
        # normalized_name folds accents, so the topbar must fold its needle
        # the same way the library filter does.
        self.db.add_artist(
            source="discogs", source_artist_id="2", name="Sigur Rós",
        )
        out = self.db.search_catalogue("sigur ros")
        self.assertEqual([a["name"] for a in out["artists"]], ["Sigur Rós"])




class SaveTracksDurationTest(_DBFixture):
    """save_tracks persists the duration the parsers now read.

    The dict key is optional on purpose: three call sites build these dicts
    and a required key would make an older caller raise rather than simply
    store nothing.
    """

    def setUp(self):
        super().setUp()
        self.artist_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A")
        self.db.upsert_albums(self.artist_id, [_album_record("T")])
        self.album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]

    def _tracks(self):
        with self.db._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT title, duration_s FROM tracks WHERE album_id = ? "
                "ORDER BY position", (self.album_id,))]

    def test_it_stores_the_duration(self):
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "One",
             "duration_s": 320},
        ])
        self.assertEqual(self._tracks()[0]["duration_s"], 320)

    def test_a_caller_that_omits_it_stores_NULL(self):
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "One"},
        ])
        self.assertIsNone(self._tracks()[0]["duration_s"])

    def test_an_explicit_None_stores_NULL(self):
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 1, "title": "One",
             "duration_s": None},
        ])
        self.assertIsNone(self._tracks()[0]["duration_s"])

    def test_the_duration_survives_renumbering(self):
        """Renumbering rebuilds the insert tuples. A duration read from the
        wrong index would attach one track's length to another's title —
        which is the pairing hazard `tracks_from_release` documents."""
        self.db.save_tracks(self.album_id, [
            {"medium_number": 1, "position": 0, "title": "One",
             "duration_s": 111},
            {"medium_number": 1, "position": 0, "title": "Two",
             "duration_s": 222},
        ])
        self.assertEqual(
            [(t["title"], t["duration_s"]) for t in self._tracks()],
            [("One", 111), ("Two", 222)])

    def test_the_row_shape_comes_from_RemoteTrack_itself(self):
        """The three call sites built this dict by hand and identically. The
        conversion now lives on the dataclass so a fourth field cannot be
        added to two of them and forgotten in the third."""
        from sources import RemoteTrack
        self.db.save_tracks(self.album_id, [
            RemoteTrack(medium_number=1, position=1, title="One",
                        duration_s=320).as_row(),
        ])
        self.assertEqual(self._tracks(), [{"title": "One", "duration_s": 320}])


class ThreadConnectionLifetimeTest(_DBFixture):
    """A worker thread's cached connection must be closed when the thread
    dies, not left to the cyclic garbage collector.

    Regression test for the crash in the Last.fm tag import. `_connect`
    caches one connection per thread in thread-local storage, and
    `Database.close`'s docstring claimed the others "will be released when
    those threads exit". They are not: the connection is kept alive by a
    reference cycle, so it survives the thread and is reclaimed only by a
    *cyclic* GC pass. Each one holds three OS file descriptors under WAL
    (measured: 3.02 per connection — the database, the -wal and the -shm).

    The import path creates a fresh short-lived pool per artist
    (sync_artist -> _fetch_tracks_for_artist with executor=None), so the
    dead-thread connections pile up in proportion to the number of artists
    imported. Measured on the shape this test reproduces: 225 live
    connections after 100 artists, 696 after 1,000 — roughly 2,100 file
    descriptors, against a default container limit of 1,024. That is why
    the failure surfaced as `unable to open database file` raised by
    `PRAGMA journal_mode=WAL` (the connect itself got the last descriptor;
    the -wal and -shm could not), and why art_cache simultaneously refused
    plainly-public URLs — its getaddrinfo could not get a socket either.

    Deliberately does NOT call gc.collect(): collecting by hand would
    measure the garbage collector rather than the connection lifecycle.
    """

    THREADS = 60

    def _run_workers(self):
        """Touch the DB from THREADS short-lived threads, one pool at a
        time, so every task runs on a brand-new thread that then dies —
        the per-artist pool churn the importer produces."""
        from concurrent.futures import ThreadPoolExecutor

        for _ in range(self.THREADS):
            with ThreadPoolExecutor(max_workers=1) as ex:
                ex.submit(self.db.get_artists).result()

    @staticmethod
    def _is_open(conn) -> bool:
        try:
            conn.execute("SELECT 1")
            return True
        except sqlite3.ProgrammingError:
            return False

    def test_dead_threads_do_not_leave_their_connections_open(self):
        opened = []
        real_connect = sqlite3.connect

        def _tracking_connect(*a, **kw):
            conn = real_connect(*a, **kw)
            opened.append(conn)
            return conn

        with patch.object(db_module.sqlite3, "connect", _tracking_connect):
            self._run_workers()

        # One connection per worker thread, plus the fixture's own.
        self.assertGreaterEqual(len(opened), self.THREADS)

        still_open = [c for c in opened if self._is_open(c)]
        # The current thread's connection legitimately stays open, and the
        # most recently dead thread's may not have been swept yet. Anything
        # beyond that is a leaked descriptor triple.
        self.assertLessEqual(
            len(still_open), 3,
            f"{len(still_open)} of {len(opened)} connections are still open "
            f"after their threads died — each holds ~3 file descriptors",
        )


class ScanSignatureTest(unittest.TestCase):
    """The incremental scan's signature cache (m040).

    It lived in a JSON file under $XDG_CACHE_HOME on whichever host ran the
    CLI, keyed on the ABSOLUTE album path. Two things follow from moving it
    here, and both are asserted below: the key is now the relpath, so the same
    album is one entry under a local mount and under the agent's /music; and a
    DB rebuild drops it, which closes the trap where --incremental skipped
    precisely the folders the rebuild had un-owned.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def test_signatures_round_trip(self):
        self.db.set_scan_signatures(
            "default", [("Artist/Album", (2, 100, 1_600_000_000))])
        self.assertEqual(self.db.get_scan_signatures("default"),
                         {"Artist/Album": (2, 100, 1_600_000_000)})

    def test_a_signature_comes_back_as_a_tuple(self):
        """Compared against collectioninv's signature to decide "unchanged". A
        list would never compare equal and --incremental would silently stop
        skipping anything."""
        self.db.set_scan_signatures("default", [("A/B", (1, 2, 3))])
        self.assertIsInstance(
            self.db.get_scan_signatures("default")["A/B"], tuple)

    def test_re_setting_replaces_rather_than_duplicating(self):
        self.db.set_scan_signatures("default", [("A/B", (1, 2, 3))])
        self.db.set_scan_signatures("default", [("A/B", (9, 9, 9))])
        self.assertEqual(self.db.get_scan_signatures("default"),
                         {"A/B": (9, 9, 9)})

    def test_root_keys_do_not_collide(self):
        self.db.set_scan_signatures("one", [("A/B", (1, 1, 1))])
        self.db.set_scan_signatures("two", [("A/B", (2, 2, 2))])
        self.assertEqual(self.db.get_scan_signatures("one")["A/B"], (1, 1, 1))
        self.assertEqual(self.db.get_scan_signatures("two")["A/B"], (2, 2, 2))

    def test_the_same_album_under_two_mounts_is_one_entry(self):
        """The CLI keyed on str(album_dir) -- the absolute path -- so the same
        album cached under the agent's /music and under a host mount were two
        entries, and switching collection mode silently invalidated the whole
        cache. Relpath is the only key stable across both backends."""
        self.db.set_scan_signatures("default", [("Artist/Album", (1, 2, 3))])
        self.db.set_scan_signatures("default", [("Artist/Album", (1, 2, 3))])
        self.assertEqual(len(self.db.get_scan_signatures("default")), 1)

    def test_clearing_removes_only_that_root(self):
        self.db.set_scan_signatures("one", [("A/B", (1, 1, 1))])
        self.db.set_scan_signatures("two", [("A/B", (2, 2, 2))])
        self.db.clear_scan_signatures("one")
        self.assertEqual(self.db.get_scan_signatures("one"), {})
        self.assertEqual(len(self.db.get_scan_signatures("two")), 1)

    def test_artist_dirs_limits_to_those_folders_exactly(self):
        """A targeted scan loads only its folders. `A` must not pick up its
        neighbours `A B`, `A.x`, `AB` or `A0` (all sort near `A/`), nor
        another root's rows."""
        self.db.set_scan_signatures("default", [
            ("A/one", (1, 1, 1)), ("A/two", (2, 2, 2)),
            ("A B/x", (3, 3, 3)), ("A.x/x", (4, 4, 4)), ("AB/x", (5, 5, 5)),
            ("A0/x", (6, 6, 6)), ("Z/x", (7, 7, 7))])
        self.db.set_scan_signatures("other", [("A/one", (9, 9, 9))])
        self.assertEqual(
            self.db.get_scan_signatures("default", artist_dirs=["A", "Z"]),
            {"A/one": (1, 1, 1), "A/two": (2, 2, 2), "Z/x": (7, 7, 7)})
        self.assertEqual(
            self.db.get_scan_signatures("default", artist_dirs=["Gone"]), {})

    def test_an_empty_write_is_not_an_error(self):
        self.db.set_scan_signatures("default", [])
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    def test_a_large_mtime_survives_the_round_trip(self):
        """The signature carries mtime in NANOSECONDS, which overflows a
        32-bit int. SQLite INTEGER is 64-bit, but a schema that said INT and a
        driver that narrowed would corrupt every signature silently."""
        big = 1_757_000_000_123_456_789
        self.db.set_scan_signatures("default", [("A/B", (1, 2, big))])
        self.assertEqual(self.db.get_scan_signatures("default")["A/B"][2], big)

    def test_a_rebuild_drops_the_cache_with_everything_else(self):
        """This is what closes the scan-incremental trap: after a rebuild the
        operator no longer has to REMEMBER to run a full scan, because there is
        no stale cache left telling the scan to skip."""
        self.db.set_scan_signatures("default", [("A/B", (1, 2, 3))])
        fresh = Database(str(Path(self._tmp.name) / "rebuilt.db"))
        fresh.init()
        self.assertEqual(fresh.get_scan_signatures("default"), {})

    def test_many_signatures_are_written_in_one_transaction(self):
        """A 600k-track scan pays a WAL fsync per commit; per-album commits
        dominate the run. Mirrors set_album_files_bulk's reasoning."""
        entries = [(f"Artist{i}/Album", (i, i * 10, i)) for i in range(500)]
        self.db.set_scan_signatures("default", entries)
        self.assertEqual(len(self.db.get_scan_signatures("default")), 500)


if __name__ == "__main__":
    unittest.main()


class TrackIndexTest(_DBFixture):
    """m041/m042 accessors. The join to album_files is the load-bearing part
    of search_tracks: spec §3.2 makes a tag row whose file has gone invisible
    rather than deleting it eagerly."""

    def setUp(self):
        super().setUp()
        self.artist_id, _ = self.db.add_local_artist("Radiohead")
        rows = self.db.upsert_local_albums(self.artist_id, [
            {"title": "Kid A", "year": 2000, "path": "Radiohead/Kid A",
             "release_type": None},
        ])
        self.album_id = rows[0]["id"]
        self.db.set_owned_bulk([(self.album_id, "Radiohead/Kid A")])
        self.db.set_album_files_bulk([(self.album_id, [
            ("01 Everything In Its Right Place.flac", 100, 1.0),
            ("02 Kid A.flac", 200, 2.0),
        ])])

    def _index(self):
        return self.db.set_album_track_tags_bulk([(self.album_id, [
            ("01 Everything In Its Right Place.flac",
             "Everything In Its Right Place", "Radiohead", 1, 1, 251),
            ("02 Kid A.flac", "Kid A", "Radiohead", 1, 2, 274),
        ])])

    def test_tags_round_trip_by_relpath(self):
        self._index()
        tags = self.db.get_album_track_tags(self.album_id)
        self.assertEqual(set(tags), {
            "01 Everything In Its Right Place.flac", "02 Kid A.flac"})
        self.assertEqual(tags["02 Kid A.flac"]["duration_s"], 274)
        self.assertEqual(tags["02 Kid A.flac"]["track_no"], 2)

    def test_nulls_round_trip_as_none_not_zero(self):
        self.db.set_album_track_tags_bulk([(self.album_id, [
            ("02 Kid A.flac", None, None, None, None, None),
        ])])
        row = self.db.get_album_track_tags(self.album_id)["02 Kid A.flac"]
        self.assertIsNone(row["title"])
        self.assertIsNone(row["duration_s"])

    def test_reindexing_replaces_the_album_set_wholesale(self):
        self._index()
        self.db.set_album_track_tags_bulk([(self.album_id, [
            ("02 Kid A.flac", "Kid A", "Radiohead", 1, 2, 274),
        ])])
        self.assertEqual(
            set(self.db.get_album_track_tags(self.album_id)), {"02 Kid A.flac"})

    def test_a_missing_album_is_reported_not_fatal(self):
        missing = self.db.set_album_track_tags_bulk([
            (999999, [("x.flac", "X", None, None, None, None)]),
            (self.album_id, [("02 Kid A.flac", "Kid A", None, 1, 2, 274)]),
        ])
        self.assertEqual(missing, [999999])
        self.assertEqual(len(self.db.get_album_track_tags(self.album_id)), 1)

    def test_search_finds_a_track_by_title(self):
        self._index()
        self.assertEqual(self.db.search_tracks("idiot"), [])
        hits = self.db.search_tracks("everything")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["relpath"],
                         "01 Everything In Its Right Place.flac")
        self.assertEqual(hits[0]["artist_name"], "Radiohead")
        self.assertEqual(hits[0]["album_id"], self.album_id)

    def test_search_matches_a_prefix_as_you_type(self):
        self._index()
        self.assertEqual(len(self.db.search_tracks("everyth")), 1)

    def test_search_hides_a_tag_row_whose_file_is_gone(self):
        # Spec §3.2: no cascade from album_files, so strays are made
        # invisible by the join rather than deleted eagerly.
        self._index()
        self.db.set_album_files_bulk([(self.album_id, [
            ("02 Kid A.flac", 200, 2.0),
        ])])
        self.assertEqual(self.db.search_tracks("everything"), [])
        self.assertEqual(len(self.db.search_tracks("kid")), 1)

    def test_search_ignores_unowned_albums(self):
        self._index()
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET owned = 0 WHERE id = ?",
                         (self.album_id,))
        self.assertEqual(self.db.search_tracks("everything"), [])

    def test_punctuation_only_search_returns_nothing_rather_than_raising(self):
        self._index()
        self.assertEqual(self.db.search_tracks("!!!"), [])

    def test_search_survives_fts_syntax_in_the_query(self):
        # _fts_query quotes every token; "and" and a stray quote are the two
        # inputs that raise OperationalError unquoted.
        self._index()
        self.assertEqual(self.db.search_tracks("and"), [])
        self.assertEqual(self.db.search_tracks('every"thing'), [])


class DownloadLogAccumulationTest(_DBFixture):
    """add_download_log_bytes — folding one track's many HTTP requests onto
    one row. The account-sharing monitor reads GB-per-user, so the total has
    to stay exact; what it loses is per-Range-request granularity, which
    nothing read."""

    def _open(self):
        # user_id None, not 1: the column is a real FK to users(id), and an
        # API-key session carries no user id either.
        return self.db.start_download_log(
            user_id=None, username="u", role="user", ip="127.0.0.1",
            user_agent="ua", kind="album-stream", target_id=10,
            title="Radiohead — Kid A", file_count=1, planned_bytes=100)

    def test_bytes_accumulate_onto_the_existing_row(self):
        log_id = self._open()
        self.db.finish_download_log(log_id, 40, "completed")
        self.db.add_download_log_bytes(log_id, 60, "completed")
        row = self.db.list_download_log(limit=10)[0]
        self.assertEqual(row["bytes_sent"], 100)

    def test_accumulating_does_not_add_a_row(self):
        log_id = self._open()
        self.db.add_download_log_bytes(log_id, 10, "completed")
        self.db.add_download_log_bytes(log_id, 10, "completed")
        self.assertEqual(len(self.db.list_download_log(limit=10)), 1)

    def test_it_refreshes_the_finished_timestamp_and_status(self):
        log_id = self._open()
        self.db.add_download_log_bytes(log_id, 10, "aborted")
        row = self.db.list_download_log(limit=10)[0]
        self.assertEqual(row["status"], "aborted")
        self.assertIsNotNone(row["finished_at"])

    def test_it_never_touches_another_row(self):
        first = self._open()
        second = self._open()
        self.db.add_download_log_bytes(first, 25, "completed")
        rows = {r["id"]: r for r in self.db.list_download_log(limit=10)}
        self.assertEqual(rows[first]["bytes_sent"], 25)
        self.assertEqual(rows[second]["bytes_sent"], 0)


class QueueTracksTest(_DBFixture):
    """Database.queue_tracks — the one builder behind every player seed.

    album_files is the authority on which files exist; the m041 index only
    says what is known about them. Hence the LEFT JOIN, and hence an
    unindexed album still producing a playable queue.
    """

    def setUp(self):
        super().setUp()
        self.artist_id, _ = self.db.add_local_artist("Radiohead")
        self.album_id = self._owned_album("Kid A", [
            ("01 Everything.flac", 1, 1.0),
            ("02 Kid A.flac", 1, 1.0),
            ("cover.jpg", 1, 1.0),
        ])

    def _owned_album(self, title, files, artist_id=None):
        artist_id = artist_id or self.artist_id
        rows = self.db.upsert_local_albums(artist_id, [
            {"title": title, "year": 2000, "path": "X/" + title,
             "release_type": None}])
        album_id = rows[0]["id"]
        self.db.set_owned_bulk([(album_id, "X/" + title)])
        self.db.set_album_files_bulk([(album_id, files)])
        return album_id

    def _index(self):
        self.db.set_album_track_tags_bulk([(self.album_id, [
            ("01 Everything.flac", "Everything", "Radiohead", 1, 1, 251),
            ("02 Kid A.flac", "Kid A", "Radiohead", 1, 2, 274),
        ])])

    # --- what counts as a queueable track ---------------------------------

    def test_an_album_queue_holds_its_audio_files(self):
        q = self.db.queue_tracks(album_id=self.album_id)
        self.assertEqual([t["relpath"] for t in q],
                         ["01 Everything.flac", "02 Kid A.flac"])

    def test_non_audio_is_excluded(self):
        q = self.db.queue_tracks(album_id=self.album_id)
        self.assertNotIn("cover.jpg", [t["relpath"] for t in q])

    def test_undecodable_audio_is_excluded(self):
        # .ape is audio the collection may hold and no browser can decode.
        # Queuing it would hand the player a file the stream endpoint 404s.
        aid = self._owned_album("Bonus", [("01 a.flac", 1, 1.0),
                                          ("02 b.ape", 1, 1.0)])
        q = self.db.queue_tracks(album_id=aid)
        self.assertEqual([t["relpath"] for t in q], ["01 a.flac"])

    def test_every_playable_extension_is_queueable(self):
        aid = self._owned_album("Formats", [
            ("t" + str(i) + ext, 1, 1.0)
            for i, ext in enumerate(db_module.PLAYABLE_EXTENSIONS)])
        self.assertEqual(len(self.db.queue_tracks(album_id=aid)),
                         len(db_module.PLAYABLE_EXTENSIONS))

    def test_an_uppercase_extension_still_queues(self):
        aid = self._owned_album("Shouty", [("01 LOUD.FLAC", 1, 1.0)])
        self.assertEqual(len(self.db.queue_tracks(album_id=aid)), 1)

    def test_unowned_albums_are_never_queued(self):
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET owned = 0 WHERE id = ?",
                         (self.album_id,))
        self.assertEqual(self.db.queue_tracks(album_id=self.album_id), [])

    def test_no_seed_returns_nothing_rather_than_the_whole_library(self):
        self.assertEqual(self.db.queue_tracks(), [])

    def test_the_limit_is_honoured(self):
        self.assertEqual(
            len(self.db.queue_tracks(album_id=self.album_id, limit=1)), 1)

    # --- metadata and ordering --------------------------------------------

    def test_an_indexed_album_carries_titles_and_durations(self):
        self._index()
        q = self.db.queue_tracks(album_id=self.album_id)
        self.assertEqual(q[0]["title"], "Everything")
        self.assertEqual(q[0]["duration_s"], 251)

    def test_an_unindexed_album_still_queues_with_null_metadata(self):
        # Spec 5.3: the player must work before anyone has paid for an
        # indexing scan. The route fills the title from the relpath stem.
        q = self.db.queue_tracks(album_id=self.album_id)
        self.assertEqual(len(q), 2)
        self.assertIsNone(q[0]["title"])
        self.assertIsNone(q[0]["duration_s"])

    def test_it_orders_by_disc_then_track_then_relpath(self):
        self.db.set_album_track_tags_bulk([(self.album_id, [
            ("01 Everything.flac", "Everything", None, 1, 9, None),
            ("02 Kid A.flac", "Kid A", None, 1, 2, None),
        ])])
        q = self.db.queue_tracks(album_id=self.album_id)
        self.assertEqual([t["relpath"] for t in q],
                         ["02 Kid A.flac", "01 Everything.flac"])

    def test_a_later_disc_sorts_after_an_earlier_one(self):
        aid = self._owned_album("Discs", [("CD1/02 b.flac", 1, 1.0),
                                          ("CD2/01 a.flac", 1, 1.0)])
        self.db.set_album_track_tags_bulk([(aid, [
            ("CD2/01 a.flac", "A", None, 2, 1, None),
            ("CD1/02 b.flac", "B", None, 1, 2, None),
        ])])
        self.assertEqual(
            [t["relpath"] for t in self.db.queue_tracks(album_id=aid)],
            ["CD1/02 b.flac", "CD2/01 a.flac"])

    def test_an_unindexed_album_falls_back_to_relpath_order(self):
        q = self.db.queue_tracks(album_id=self.album_id)
        self.assertEqual([t["relpath"] for t in q],
                         ["01 Everything.flac", "02 Kid A.flac"])

    def test_the_track_artist_wins_over_the_album_artist(self):
        # A compilation's per-file artist is the useful one to show.
        self.db.set_album_track_tags_bulk([(self.album_id, [
            ("01 Everything.flac", "Everything", "Thom Yorke", 1, 1, 10),
        ])])
        by_path = {t["relpath"]: t
                   for t in self.db.queue_tracks(album_id=self.album_id)}
        self.assertEqual(by_path["01 Everything.flac"]["artist"], "Thom Yorke")
        self.assertEqual(by_path["02 Kid A.flac"]["artist"], "Radiohead")

    # --- the seeds ---------------------------------------------------------

    def test_an_artist_queue_spans_their_owned_albums(self):
        self._owned_album("Amnesiac", [("01 Pyramid.flac", 1, 1.0)])
        self.assertEqual(len(self.db.queue_tracks(artist_id=self.artist_id)), 3)

    def test_a_genre_queue_finds_albums_through_their_artist(self):
        # set_album_genres_bulk refreshes the materialized artist_genres
        # itself, once per distinct artist -- no separate call.
        self.db.set_album_genres_bulk([(self.album_id, ["Rock"])])
        self.assertEqual(len(self.db.queue_tracks(genre="Rock")), 2)
        self.assertEqual(self.db.queue_tracks(genre="Jazz"), [])

    def test_a_genre_queue_rebuilds_a_stale_artist_genres(self):
        # artist_genres is materialized and EVERY reader has to rebuild
        # first: the generation counter starts unequal at each startup, and
        # a settings write (the genre-formula knobs) invalidates the whole
        # relation. queue_tracks read it without that guard, so in the
        # stale window a genre whose page is visibly full of artists handed
        # back an empty queue.
        self.db.set_album_genres_bulk([(self.album_id, ["Rock"])])
        # The drift the counter exists to repair: something wrote genres
        # while this process wasn't looking, so the materialized table no
        # longer matches album_genres.
        with self.db._tx() as conn:
            conn.execute("DELETE FROM artist_genres")
        # ...and a settings write marks the relation stale, the public
        # trigger for the same invalidation.
        self.db.set_setting("config.SOME_KNOB", "1")
        self.assertEqual(len(self.db.queue_tracks(genre="Rock")), 2)

    def test_a_similar_queue_reaches_an_owned_neighbour(self):
        other, _ = self.db.add_local_artist("Portishead")
        neighbour_album = self._owned_album(
            "Dummy", [("01 Mysterons.flac", 1, 1.0)], artist_id=other)
        self.db.replace_artist_similar(
            self.artist_id, [{"name": "Portishead", "mbid": None}])
        q = self.db.queue_tracks(similar_to=self.artist_id)
        self.assertEqual([t["album_id"] for t in q], [neighbour_album])

    def test_a_similar_queue_excludes_the_seed_artist_itself(self):
        self.db.replace_artist_similar(
            self.artist_id, [{"name": "Radiohead", "mbid": None}])
        self.assertEqual(self.db.queue_tracks(similar_to=self.artist_id), [])

    def test_a_neighbour_matched_twice_is_queued_once(self):
        # m018 stores neighbours by NAME, and a refresh can leave two rows
        # that both resolve to the same owned artist (one carrying its mbid,
        # one its name). A JOIN onto artist_similar emitted that artist's
        # every track once per matching row, so "Play similar" played each
        # track twice in a row.
        other, _ = self.db.add_local_artist("Portishead")
        self._owned_album("Dummy", [("01 Mysterons.flac", 1, 1.0)],
                          artist_id=other)
        with self.db._tx() as conn:
            conn.execute("UPDATE artists SET mb_id = ? WHERE id = ?",
                         ("mbid-portishead", other))
        self.db.replace_artist_similar(self.artist_id, [
            {"name": "Portishead", "mbid": None},
            {"name": "Portishead", "mbid": "mbid-portishead"},
        ])
        q = self.db.queue_tracks(similar_to=self.artist_id)
        self.assertEqual([t["relpath"] for t in q], ["01 Mysterons.flac"])

    # --- shuffle -----------------------------------------------------------

    def test_shuffle_draws_from_beyond_the_limit(self):
        """Randomising the RESULT can only reorder the rows the LIMIT
        already took, which for an artist or genre bigger than the limit
        means the later albums can never come up at all. Randomising in the
        query makes every album reachable."""
        second = self._owned_album("Amnesiac", [("01 Pyramid.flac", 1, 1.0)])
        # limit=1 over two albums: unshuffled it is always the first album
        # by id; shuffled, the second one has to turn up eventually.
        self.assertEqual(
            {self.db.queue_tracks(artist_id=self.artist_id,
                                  limit=1)[0]["album_id"]
             for _ in range(20)},
            {self.album_id})
        seen = {self.db.queue_tracks(artist_id=self.artist_id, shuffle=True,
                                     limit=1)[0]["album_id"]
                for _ in range(40)}
        self.assertIn(second, seen)

    def test_shuffle_changes_nothing_about_which_tracks_qualify(self):
        plain = self.db.queue_tracks(artist_id=self.artist_id)
        shuffled = self.db.queue_tracks(artist_id=self.artist_id,
                                        shuffle=True)
        self.assertEqual({t["relpath"] for t in plain},
                         {t["relpath"] for t in shuffled})

    def test_a_random_queue_returns_one_albums_worth(self):
        self._owned_album("Amnesiac", [("01 Pyramid.flac", 1, 1.0)])
        q = self.db.queue_tracks(random_albums=1)
        self.assertTrue(q)
        self.assertEqual(len({t["album_id"] for t in q}), 1)


class SimilarSeedPlanTest(_DBFixture):
    """The similar-artist reads -- queue_tracks(similar_to=) and
    next_owned_album's similar step -- read albums by artist id, whatever the
    statistics.

    They used to test every owned album against the seed's neighbour list (an
    EXISTS per album): 4.1 s on the production snapshot under exact
    statistics, scanning all 1.9M albums, and past 30 s under statistics 2x
    out of date, scanning 1.28M files with the ORDER BY defeating the LIMIT.
    """

    _owned_album = QueueTracksTest._owned_album

    # sqlite_stat1 measured on the production snapshot (2026-09-26: 1.92M
    # albums, 25k artists, 1.28M files) for the tables these reads touch.
    PRODUCTION_STATS = [
        ("album_files", "idx_album_files_album", "1278385 10"),
        ("album_files", "sqlite_autoindex_album_files_1", "1278385 10 1"),
        ("album_track_tags", "sqlite_autoindex_album_track_tags_1",
         "225275 9 1"),
        ("albums", "idx_albums_artist_owned_monitored", "1918711 77 40 38"),
        ("albums", "idx_albums_owned_release_key", "1918711 959356 1"),
        ("albums", "idx_albums_release_key", "1918711 1"),
        ("albums", "idx_albums_wanted", "300 300 300 300"),
        ("albums", "sqlite_autoindex_albums_1", "1918711 77 1"),
        ("artist_similar", "idx_artist_similar_mbid", "813827 9"),
        ("artist_similar", "idx_artist_similar_norm", "813827 8"),
        ("artist_similar", "sqlite_autoindex_artist_similar_1", "813827 33 1"),
        ("artists", "idx_artists_mb_id", "24645 1"),
        ("artists", "idx_artists_name", "25213 1"),
        ("artists", "idx_artists_normalized_name", "25213 1 1"),
        ("artists", "sqlite_autoindex_artists_1", "25213 6304 1"),
    ]

    @staticmethod
    def _halved(rows):
        """The same library at half its size: what the statistics say an
        import later, before the refresh catches up."""
        out = []
        for tbl, idx, stat in rows:
            f = [int(x) for x in stat.split()]
            n = max(1, f[0] // 2)
            out.append((tbl, idx, " ".join(str(min(n, x)) for x in [n] + f[1:])))
        return out

    def setUp(self):
        super().setUp()
        self.seed, _ = self.db.add_local_artist("Radiohead")
        self.anchor = self._owned_album(
            "Kid A", [("01 Everything.flac", 1, 1.0)], artist_id=self.seed)
        for name in ("Portishead", "Massive Attack", "Tricky"):
            other, _ = self.db.add_local_artist(name)
            self._owned_album(f"{name} LP", [("01 a.flac", 1, 1.0)],
                              artist_id=other)
        self.db.replace_artist_similar(self.seed, [
            {"name": n, "mbid": None}
            for n in ("Portishead", "Massive Attack", "Tricky")])

    def _install_stats(self, rows) -> None:
        with self.db._tx() as conn:
            conn.execute("ANALYZE")
            conn.execute("DELETE FROM sqlite_stat1")
            conn.executemany("INSERT INTO sqlite_stat1 VALUES (?, ?, ?)", rows)
            conn.execute("ANALYZE sqlite_schema")

    def _plans_of(self, call) -> list[tuple[str, str]]:
        seen = []
        conn = self.db._connect()
        conn.set_trace_callback(seen.append)
        try:
            call()
        finally:
            conn.set_trace_callback(None)
        # The similar step's statements only: the resolution (or, before,
        # the one statement doing both) and the album read it feeds.
        return [(sql, " / ".join(r[3] for r in conn.execute(
                    f"EXPLAIN QUERY PLAN {sql} /* {n} */")))
                for n, sql in enumerate(seen)
                if "artist_similar" in sql or "artist_id IN (" in sql]

    def test_the_reads_go_by_artist_under_any_statistics(self):
        for stats_name, rows in (
                ("production", self.PRODUCTION_STATS),
                ("production at half size", self._halved(
                    self.PRODUCTION_STATS)),
                ("none", [])):
            self._install_stats(rows)
            for name, call in (
                    ("queue_tracks", lambda: self.db.queue_tracks(
                        similar_to=self.seed)),
                    ("next_owned_album", lambda: self.db.next_owned_album(
                        self.anchor))):
                with self.subTest(stats=stats_name, query=name):
                    plans = self._plans_of(call)
                    self.assertTrue(
                        any("artist_similar" in sql for sql, _ in plans))
                    for sql, plan in plans:
                        self.assertNotRegex(plan, r"\bSCAN (al|albums|f)\b",
                                            sql)
                        if "artist_similar" in sql:
                            self.assertNotRegex(plan, r"\bSCAN s\b", sql)
                        if re.search(r"\b(FROM|JOIN)\s+albums\b", sql):
                            # Not merely "no scan": the old auto-continue
                            # step searched every OWNED album (owned=?).
                            self.assertRegex(
                                plan, r"SEARCH (al|albums) USING (COVERING )?"
                                      r"INDEX \w+ \(artist_id=\?", sql)

    def test_both_reach_the_same_similar_artists(self):
        queued = {t["artist_id"]
                  for t in self.db.queue_tracks(similar_to=self.seed)}
        self.assertEqual(len(queued), 3)
        picked = {self.db.get_album(self.db.next_owned_album(self.anchor))
                  ["artist_id"] for _ in range(40)}
        self.assertEqual(picked, queued)


class PlayableExtensionParityTest(unittest.TestCase):
    def test_the_queue_and_the_stream_endpoint_agree_on_what_plays(self):
        # A queue that hands the player a file the stream endpoint 404s is a
        # dead entry the listener has to skip past. Pinned rather than kept
        # in step by hand.
        import web
        self.assertEqual(set(db_module.PLAYABLE_EXTENSIONS),
                         set(web._STREAM_TYPES))


class PlayerStateTest(_DBFixture):
    """m044 player_state: one opaque JSON document per user (spec
    2026-09-24 §4). The queue is client state nothing queries into; the
    table only has to store it, version it, and drop it with the user."""

    def setUp(self):
        super().setUp()
        # A plain user: an admin here would be the ONLY admin, which
        # delete_user refuses (LastAdminError). The role is beside the point.
        self.uid = self.db.create_user("pat", "x", "user", "Pat")

    def _state(self, n=2, index=0):
        return {"v": 1, "index": index, "loop": "off", "closed": False,
                "queue": [{"albumId": 1, "path": f"{i:02d}.flac",
                           "auto": False} for i in range(n)]}

    def test_the_table_exists_with_the_spec_columns(self):
        with self.db._ro() as conn:
            cols = {r["name"] for r in conn.execute(
                "PRAGMA table_info(player_state)").fetchall()}
        self.assertEqual(cols, {"user_id", "state_json", "position_s",
                                "revision", "updated_at"})

    def test_a_user_with_no_row_has_no_state(self):
        self.assertIsNone(self.db.get_player_state(self.uid))

    def test_a_saved_state_round_trips(self):
        rev = self.db.save_player_state(self.uid, self._state(), 12.5)
        self.assertEqual(rev, 1)
        got = self.db.get_player_state(self.uid)
        self.assertEqual(got["state"], self._state())
        self.assertEqual(got["position_s"], 12.5)
        self.assertEqual(got["revision"], 1)

    def test_every_save_bumps_the_revision(self):
        self.db.save_player_state(self.uid, self._state())
        self.assertEqual(self.db.save_player_state(self.uid, self._state()), 2)
        self.assertEqual(self.db.get_player_state(self.uid)["revision"], 2)

    def test_a_position_save_with_the_current_revision_lands(self):
        rev = self.db.save_player_state(self.uid, self._state())
        self.assertTrue(self.db.save_player_position(self.uid, rev, 1, 40.0))
        got = self.db.get_player_state(self.uid)
        self.assertEqual(got["position_s"], 40.0)
        self.assertEqual(got["state"]["index"], 1)
        # A position save is not a queue save: the revision stays.
        self.assertEqual(got["revision"], rev)

    def test_a_stale_revision_position_save_is_ignored(self):
        # Review Focus 1: an old tab still playing its own queue must not
        # write its track index into the queue another tab just saved.
        old = self.db.save_player_state(self.uid, self._state())
        self.db.save_player_state(self.uid, self._state(n=5, index=3))
        self.assertFalse(self.db.save_player_position(self.uid, old, 0, 99.0))
        got = self.db.get_player_state(self.uid)
        self.assertEqual(got["state"]["index"], 3)
        self.assertEqual(got["position_s"], 0.0)

    def test_a_position_save_out_of_range_is_ignored(self):
        rev = self.db.save_player_state(self.uid, self._state(n=2))
        self.assertFalse(self.db.save_player_position(self.uid, rev, 2, 1.0))
        self.assertFalse(self.db.save_player_position(self.uid, rev, -1, 1.0))

    def test_a_position_save_without_a_row_is_ignored(self):
        self.assertFalse(self.db.save_player_position(self.uid, 1, 0, 1.0))

    def test_deleting_the_user_deletes_their_state(self):
        self.db.save_player_state(self.uid, self._state())
        self.db.delete_user(self.uid)
        with self.db._ro() as conn:
            n = conn.execute("SELECT COUNT(*) FROM player_state").fetchone()[0]
        self.assertEqual(n, 0)

    def test_users_do_not_share_state(self):
        other = self.db.create_user("sam", "x", "admin", "Sam")
        self.db.save_player_state(self.uid, self._state())
        self.assertIsNone(self.db.get_player_state(other))


class AlbumYearSortKeyTest(unittest.TestCase):
    """db.album_year_sort_key directly: the artist page's year order and
    auto-continue's. Direct, because next_owned_album's random fallback can
    mask a wrong order (see NextOwnedAlbumTest)."""

    def test_the_full_order(self):
        albums = [
            {"id": 6, "year": 2000, "title": "über"},     # tie with 5, by id
            {"id": 7, "year": None, "title": "Demos"},    # undated: last
            {"id": 5, "year": 2000, "title": "über"},
            {"id": 4, "year": 2000, "title": "Émile"},
            {"id": 3, "year": 2000, "title": "échec"},
            {"id": 1, "year": 1994, "title": "Dummy"},
        ]
        got = [a["id"] for a in sorted(albums, key=db_module.album_year_sort_key)]
        self.assertEqual(got, [1, 3, 4, 5, 6, 7])


class NextOwnedAlbumTest(_DBFixture):
    """Database.next_owned_album -- what auto-continue plays when the queue
    runs out (spec 2026-09-24 §2.1): the same artist's next album in the
    artist page's year order, then a random owned album by a similar
    artist, then any random owned album."""

    def setUp(self):
        super().setUp()
        self.artist_id, _ = self.db.add_local_artist("Portishead")

    def _owned(self, title, year, artist_id=None, owned=True):
        artist_id = artist_id or self.artist_id
        rel = f"X/{artist_id}/{title} ({year})"
        rows = self.db.upsert_local_albums(artist_id, [
            {"title": title, "year": year, "path": rel,
             "release_type": None}])
        album_id = rows[0]["id"]
        # upsert_local_albums always marks a row owned (a local album has
        # files by definition), so an unowned one is un-owned explicitly.
        if owned:
            self.db.set_owned_bulk([(album_id, rel)])
        else:
            self.db.set_owned(album_id, False)
        return album_id

    def test_the_next_album_is_the_next_by_year(self):
        a = self._owned("Dummy", 1994)
        b = self._owned("Portishead", 1997)
        c = self._owned("Third", 2008)
        self.assertEqual(self.db.next_owned_album(a), b)
        self.assertEqual(self.db.next_owned_album(b), c)

    def test_undated_albums_come_last(self):
        a = self._owned("Dummy", 1994)
        undated = self._owned("Demos", None)
        self.assertEqual(self.db.next_owned_album(a), undated)

    # Three albums in each ordering test, and the anchor chosen so a WRONG
    # order still finds a successor in step 1 -- a different one. With two,
    # a wrong order found nothing, fell through to "random owned album", and
    # the only other album was the expected answer: removing .lower() from
    # the key left these green (whole-branch review, 2026-09-24).

    def test_equal_years_order_by_title_case_folded(self):
        # Folded: alpha, Beta, carrot. Unfolded: Beta, alpha, carrot.
        self._owned("alpha", 2000)
        beta = self._owned("Beta", 2000)
        carrot = self._owned("carrot", 2000)
        self.assertEqual(self.db.next_owned_album(beta), carrot)

    def test_non_ascii_titles_follow_python_lower_not_sqlite(self):
        # Review Focus 3. str.lower() folds É to é, so the order is échec,
        # Émile, über. Unfolded (SQLite's ASCII-only lower(), or no fold at
        # all) it is Émile, échec, über -- and Émile's successor is échec.
        echec = self._owned("échec", 2000)
        emile = self._owned("Émile", 2000)
        uber = self._owned("über", 2000)
        self.assertEqual(self.db.next_owned_album(echec), emile)
        self.assertEqual(self.db.next_owned_album(emile), uber)

    def test_unowned_albums_are_never_returned(self):
        a = self._owned("Dummy", 1994)
        self._owned("Portishead", 1997, owned=False)
        c = self._owned("Third", 2008)
        self.assertEqual(self.db.next_owned_album(a), c)

    def test_exclude_is_respected(self):
        a = self._owned("Dummy", 1994)
        b = self._owned("Portishead", 1997)
        c = self._owned("Third", 2008)
        self.assertEqual(self.db.next_owned_album(a, exclude=[b]), c)

    def test_the_end_of_a_discography_moves_to_a_similar_artist(self):
        a = self._owned("Dummy", 1994)
        other, _ = self.db.add_local_artist("Massive Attack")
        m = self._owned("Mezzanine", 1998, artist_id=other)
        self.db.replace_artist_similar(
            self.artist_id, [{"name": "Massive Attack", "mbid": None}])
        self.assertEqual(self.db.next_owned_album(a), m)

    def test_the_similar_step_never_picks_the_anchor_artist(self):
        # The anchor artist lists ITSELF as a neighbour too. Its earlier
        # album is not excluded, so only the `ar.id <> seed` guard keeps the
        # similar step off it.
        self._owned("Early", 1990)
        a = self._owned("Dummy", 1994)
        other, _ = self.db.add_local_artist("Massive Attack")
        m = self._owned("Mezzanine", 1998, artist_id=other)
        self.db.replace_artist_similar(self.artist_id, [
            {"name": "Portishead", "mbid": None},
            {"name": "Massive Attack", "mbid": None}])
        self.assertEqual({self.db.next_owned_album(a) for _ in range(20)}, {m})

    def test_no_similar_artist_falls_back_to_random(self):
        a = self._owned("Dummy", 1994)
        other, _ = self.db.add_local_artist("Unrelated")
        u = self._owned("Else", 2001, artist_id=other)
        self.assertEqual(self.db.next_owned_album(a), u)

    def test_none_when_everything_is_excluded(self):
        a = self._owned("Dummy", 1994)
        b = self._owned("Portishead", 1997)
        self.assertIsNone(self.db.next_owned_album(a, exclude=[b]))

    def test_a_missing_anchor_still_finds_something(self):
        # The anchor album was re-scanned away since the queue was built.
        a = self._owned("Dummy", 1994)
        self.assertEqual(self.db.next_owned_album(999_999), a)


class PlannerStatsTest(_DBFixture):
    """Database.refresh_planner_stats -- ANALYZE, so SQLite knows artist_id
    is selective and `owned` is not.

    Without statistics the planner picks idx_albums_owned_release_key for any
    `artist_id = ? AND owned = ?` query and scans every album with that owned
    value. Measured on the production snapshot (1.27M albums): 14.3 s for one
    artist's unowned albums, 488 ms for its owned ones; with stats, 96 ms and
    1.3 ms. get_albums_for_artist(owned_only=True) -- a blocked artist's page,
    and auto-continue's next_owned_album -- has that shape.
    """

    def setUp(self):
        super().setUp()
        rows = []
        with self.db._tx() as conn:
            for a in range(40):
                conn.execute(
                    "INSERT INTO artists (id, source, source_artist_id, name,"
                    " normalized_name, monitor_mode, added_at)"
                    " VALUES (?, 'discogs', ?, ?, ?, 'all', 'now')",
                    (a + 1, str(a + 1), f"A{a}", f"a{a}"))
                for n in range(60):
                    rows.append((a + 1, f"T{a}-{n}", 2000 + n % 20,
                                 1 if n % 10 == 0 else 0))
            conn.executemany(
                "INSERT INTO albums (artist_id, title, normalized_title, year,"
                " release_type, owned, monitored, wanted, source,"
                " source_priority, added_at)"
                " VALUES (?, ?, lower(?), ?, 'Album', ?, 1, 0, 'discogs', 0,"
                " 'now')",
                [(a, t, t, y, o) for a, t, y, o in rows])

    def _plan_of_owned_only_fetch(self, db: Database | None = None) -> str:
        """The plan of the SQL get_albums_for_artist(owned_only=True) really
        runs -- captured, never copied, so a reworded query is still tested."""
        db = db or self.db
        seen = []
        conn = db._connect()
        conn.set_trace_callback(seen.append)
        try:
            db.get_albums_for_artist(3, owned_only=True)
        finally:
            conn.set_trace_callback(None)
        sql = next(s for s in seen if "FROM albums" in s)
        # A fresh text each time: sqlite3 caches statements by text, and a
        # cached EXPLAIN keeps the plan it was prepared with -- it starts no
        # transaction, so it never notices a schema (and statistics) reload.
        self._explained = getattr(self, "_explained", 0) + 1
        return " / ".join(r[3] for r in conn.execute(
            f"EXPLAIN QUERY PLAN {sql} /* {self._explained} */"))

    def test_without_stats_the_owned_index_is_chosen(self):
        # The trap, pinned: if this starts failing, SQLite's defaults changed
        # and the reason for refresh_planner_stats should be re-checked.
        self.assertIn("idx_albums_owned_release_key",
                      self._plan_of_owned_only_fetch())

    def test_with_stats_the_artist_index_is_chosen(self):
        self.db.refresh_planner_stats()
        plan = self._plan_of_owned_only_fetch()
        self.assertIn("idx_albums_artist_owned_monitored", plan)
        self.assertNotIn("idx_albums_owned_release_key", plan)

    def _stat1_elsewhere(self) -> list:
        """sqlite_stat1 as a fresh connection sees it: what was committed."""
        other = sqlite3.connect(self.db_path)
        try:
            if not other.execute("SELECT 1 FROM sqlite_master"
                                 " WHERE name = 'sqlite_stat1'").fetchone():
                return []
            return sorted(other.execute("SELECT * FROM sqlite_stat1"), key=str)
        finally:
            other.close()

    def _refresh_with_failing_restatement(self) -> None:
        with patch.object(self.db, "_restate_flag_led_index",
                          side_effect=RuntimeError("restatement failed")):
            with self.assertRaises(RuntimeError):
                self.db.refresh_planner_stats()

    def _install_owned_favouring_stats(self) -> None:
        """Statistics under which the owned index looks perfect, so a plan
        shows which set a connection holds."""
        with self.db._tx() as conn:
            conn.execute("ANALYZE")
            conn.execute("DELETE FROM sqlite_stat1")
            conn.executemany("INSERT INTO sqlite_stat1 VALUES (?, ?, ?)", [
                ("albums", "idx_albums_owned_release_key", "2400 1 1"),
                ("albums", "idx_albums_artist_owned_monitored",
                 "2400 2400 2400 2400"),
            ])
            conn.execute("ANALYZE sqlite_schema")

    def test_a_failed_restatement_keeps_the_previous_statistics(self):
        # ANALYZE commits on its own in the legacy transaction mode; a
        # restatement failing after it must not leave the sample -- 600x
        # wrong on `owned` -- as the statistics. The failed ANALYZE loaded
        # its sample into this connection, so the plan must show the old set.
        self._install_owned_favouring_stats()
        before = self._stat1_elsewhere()
        self._refresh_with_failing_restatement()
        self.assertEqual(self._stat1_elsewhere(), before)
        self.assertIn("idx_albums_owned_release_key",
                      self._plan_of_owned_only_fetch())

    def test_connections_already_open_plan_with_the_new_statistics(self):
        # Every thread caches a connection, and SQLite reloads statistics
        # only with the schema: without the refresh's schema change, one
        # opened before it plans on the old statistics until it is closed.
        # Over EXISTING statistics: the first ANALYZE creates sqlite_stat1,
        # a schema change of its own, and would hide the missing one.
        self._install_owned_favouring_stats()
        other = Database(str(self.db_path))
        try:
            self.assertIn("idx_albums_owned_release_key",
                          self._plan_of_owned_only_fetch(other))
            self.db.refresh_planner_stats()
            plan = self._plan_of_owned_only_fetch(other)
            self.assertIn("idx_albums_artist_owned_monitored", plan)
            self.assertNotIn("idx_albums_owned_release_key", plan)
        finally:
            other.close()

    def test_the_refresh_leaves_no_trace_in_the_schema(self):
        self.db.refresh_planner_stats()
        with self.db._ro() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE name = '_planner_stats_reload'").fetchone())

    def test_a_failed_first_refresh_leaves_no_statistics_loaded(self):
        # Nor may the failed ANALYZE's sample stay loaded in this connection.
        self._refresh_with_failing_restatement()
        self.assertEqual(self._stat1_elsewhere(), [])
        self.assertIn("idx_albums_owned_release_key",
                      self._plan_of_owned_only_fetch())


class WantedQueueUnderStartupStatsTest(_DBFixture):
    """The wanted queue under the statistics startup really gathers, on a
    library with more unowned albums than ANALYZE samples.

    The sample reads an index from its first entry, so on
    idx_albums_owned_release_key (owned, release_key) it saw only owned=0
    and recorded ~1,001 rows per value: `1274643 1001 2` on the production
    snapshot, where the truth is 637322. SQLite 3.46 (the image's) then drove
    the claim SELECT and /wanted through that index: 124 s and 93 s, the
    claim holding the write lock, so leases lapsed and nothing imported.
    PlannerStatsTest's 2,400 albums are too few to show it.
    """

    ARTISTS, PER_ARTIST = 120, 100

    def setUp(self):
        super().setUp()
        rows = []
        with self.db._tx() as conn:
            for a in range(1, self.ARTISTS + 1):
                conn.execute(
                    "INSERT INTO artists (id, source, source_artist_id, name,"
                    " normalized_name, monitor_mode, added_at)"
                    " VALUES (?, 'discogs', ?, ?, ?, 'all', 'now')",
                    (a, str(a), f"A{a}", f"a{a}"))
                for n in range(self.PER_ARTIST):
                    # 5% owned; one unowned album wanted per fourth artist.
                    rows.append((a, f"T{a}-{n}", 1 if n % 20 == 0 else 0,
                                 1 if n == 1 and a % 4 == 0 else 0))
            conn.executemany(
                "INSERT INTO albums (artist_id, title, normalized_title, year,"
                " release_type, owned, monitored, wanted, source,"
                " source_priority, added_at)"
                " VALUES (?, ?, lower(?), 2000, 'Album', ?, 1, ?, 'discogs',"
                " 0, 'now')",
                [(a, t, t, o, w) for a, t, o, w in rows])
        self.db.refresh_planner_stats()

    @staticmethod
    def _owned_index_stat(conn) -> str:
        return conn.execute(
            "SELECT stat FROM sqlite_stat1"
            " WHERE idx = 'idx_albums_owned_release_key'").fetchone()[0]

    def test_the_owned_estimate_is_what_an_unsampled_analyze_writes(self):
        with self.db._ro() as conn:
            gathered = self._owned_index_stat(conn)
        with self.db._tx() as conn:
            conn.execute("PRAGMA analysis_limit=0")
            conn.execute("ANALYZE")
            exact = self._owned_index_stat(conn)
        # 12,000 albums over two owned values: 6,000 each, not 1,001.
        self.assertEqual(exact.split()[:2], ["12000", "6000"])
        self.assertEqual(gathered, exact)

    def _statements_of(self, call) -> list[str]:
        """The album statements `call` really runs -- captured, never copied,
        so a reworded query is still tested."""
        seen = []
        conn = self.db._connect()
        conn.set_trace_callback(seen.append)
        try:
            call()
        finally:
            conn.set_trace_callback(None)
        return [s for s in seen if "albums al" in s]

    def _plans_of(self, call) -> list[str]:
        conn = self.db._connect()
        return [" / ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + s))
                for s in self._statements_of(call)]

    # sqlite_stat1 measured on the production snapshot (1,274,643 albums,
    # 16,080 artists, 11.2M tracks) with 300 albums wanted, as in the test
    # env. SQLite plans from these rows, not from the rows in the tables, so
    # installing them here reproduces production's plans on a small fixture.
    _PRODUCTION_STATS_COMMON = [
        ("albums", "idx_albums_deezer_album_id", "658382 1"),
        ("albums", "idx_albums_mb_release_group_id", "653978 2"),
        ("albums", "idx_albums_release_key", "1274643 2"),
        ("albums", "idx_albums_wanted", "300 300 300 300"),
        ("artist_blocks", "idx_artist_blocks_match_key", "9 1"),
        ("artist_blocks", "idx_artist_blocks_mb_id", "1 1"),
        ("artist_blocks", None, "10"),
        ("artists", "idx_artists_dead_probe", "15887 1"),
        ("artists", "idx_artists_deezer_id", "15941 1"),
        ("artists", "idx_artists_discogs_id", "15115 1"),
        ("artists", "idx_artists_mb_id", "16002 1"),
        ("artists", "idx_artists_name", "16080 1"),
        ("artists", "idx_artists_normalized_name", "16080 1 1"),
    ]
    # What 97fd8c7's `analysis_limit=1000; ANALYZE` wrote.
    PRODUCTION_SAMPLED_STATS = _PRODUCTION_STATS_COMMON + [
        ("albums", "idx_albums_artist_owned_monitored", "1274643 44 22 22"),
        ("albums", "idx_albums_discogs_master_id", "426661 1"),
        ("albums", "idx_albums_owned_release_key", "1274643 1001 2"),
        ("albums", "sqlite_autoindex_albums_1", "1274643 44 1"),
        ("artists", "sqlite_autoindex_artists_1", "16080 334 1"),
        ("tracks", "idx_tracks_album_id", "11166462 4"),
        ("tracks", "sqlite_autoindex_tracks_1", "11166462 4 4 1"),
    ]
    # What an unsampled ANALYZE writes. SQLite 3.46 walks every artist even
    # under these (0.4-0.8 s), because the queue's window and GROUP BY
    # reward artist order.
    PRODUCTION_EXACT_STATS = _PRODUCTION_STATS_COMMON + [
        ("albums", "idx_albums_artist_owned_monitored", "1274643 80 42 40"),
        ("albums", "idx_albums_discogs_master_id", "426661 2"),
        ("albums", "idx_albums_owned_release_key", "1274643 637322 2"),
        ("albums", "sqlite_autoindex_albums_1", "1274643 80 1"),
        ("artists", "sqlite_autoindex_artists_1", "16080 5360 1"),
        ("tracks", "idx_tracks_album_id", "11166462 10"),
        ("tracks", "sqlite_autoindex_tracks_1", "11166462 10 8 1"),
    ]

    def _install_stats(self, rows) -> None:
        with self.db._tx() as conn:
            conn.execute("DELETE FROM sqlite_stat1")
            conn.executemany("INSERT INTO sqlite_stat1 VALUES (?, ?, ?)", rows)
            conn.execute("ANALYZE sqlite_schema")

    def test_whole_queue_reads_go_through_the_wanted_index(self):
        """Under ANY statistics: the plan is pinned, not left to them."""
        with self.db._ro() as conn:
            gathered = conn.execute(
                "SELECT tbl, idx, stat FROM sqlite_stat1").fetchall()
        for stats_name, rows in (
                ("gathered at startup", [tuple(r) for r in gathered]),
                ("production, sampled", self.PRODUCTION_SAMPLED_STATS),
                ("production, exact", self.PRODUCTION_EXACT_STATS),
                ("none", [])):
            self._install_stats(rows)
            self._assert_whole_queue_plans(stats_name)

    def _assert_whole_queue_plans(self, stats_name: str) -> None:
        for name, call in (
            ("get_all_wanted_missing",
             lambda: self.db.get_all_wanted_missing(with_tracks=False)),
            ("get_wanted_artists", self.db.get_wanted_artists),
            ("albums_needing_durations",
             lambda: self.db.albums_needing_durations(50)),
            ("claim_wanted_albums",
             lambda: self.db.claim_wanted_albums("w", 5)),
            ("claim_wanted_albums exclude",
             lambda: self.db.claim_wanted_albums("w2", 5, exclude=[1])),
        ):
            with self.subTest(stats=stats_name, query=name):
                plans = self._plans_of(call)
                self.assertTrue(plans)
                for plan in plans:
                    self.assertIn("idx_albums_wanted", plan)
                    self.assertNotIn("idx_albums_owned_release_key", plan)
                    self.assertNotIn("SCAN ar", plan)

    def test_by_id_and_per_artist_reads_are_not_pinned(self):
        # Forcing the wanted index on these would read the whole queue to
        # find a few albums; the planner has a better index for each.
        wanted = self.db.get_all_wanted_missing(with_tracks=False)
        for name, call in (
            ("claim_specific_albums",
             lambda: self.db.claim_specific_albums("w", [wanted[0]["id"]])),
            ("get_all_wanted_missing artist",
             lambda: self.db.get_all_wanted_missing(
                 with_tracks=False, artist_id=wanted[0]["artistId"])),
        ):
            with self.subTest(name):
                statements = self._statements_of(call)
                self.assertTrue(statements)
                for sql in statements:
                    self.assertNotIn("INDEXED BY", sql)


class PlannerStatsGrowthTest(_DBFixture):
    """Database.planner_stats_outgrown / refresh_planner_stats_if_outgrown.

    Statistics are gathered at startup. A restart early in an import leaves
    statistics of an almost empty library in force while it grows: on the
    production snapshot, SQLite 3.46 then put 25k artists on the outside of
    the claim (4-5 s a call, holding the write lock), and 43 statement shapes
    went past seconds. The startup here is one artist with 20 albums, all
    wanted; the import grows it to 120 artists, 12,000 albums.
    """

    _statements_of = WantedQueueUnderStartupStatsTest._statements_of
    _plans_of = WantedQueueUnderStartupStatsTest._plans_of
    _assert_whole_queue_plans = (
        WantedQueueUnderStartupStatsTest._assert_whole_queue_plans)

    def setUp(self):
        super().setUp()
        self._add_artist_albums(1, range(20), wanted=True)
        self.db.refresh_planner_stats()

    def _add_artist_albums(self, artist: int, numbers, *, wanted=False):
        with self.db._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO artists (id, source, source_artist_id,"
                " name, normalized_name, monitor_mode, added_at)"
                " VALUES (?, 'musicbrainz', ?, ?, ?, 'all', 'now')",
                (artist, str(artist), f"A{artist}", f"a{artist}"))
            conn.executemany(
                "INSERT INTO albums (artist_id, title, normalized_title, year,"
                " release_type, owned, monitored, wanted, source,"
                " source_priority, added_at) VALUES (?, ?, ?, 2000, 'Album',"
                " 0, 1, ?, 'musicbrainz', 0, 'now')",
                [(artist, f"T{artist}-{n}", f"t{artist}-{n}",
                  1 if wanted or n == 1 and artist % 4 == 0 else 0)
                 for n in numbers])

    def _import(self):
        for artist in range(2, 121):
            self._add_artist_albums(artist, range(100))

    def _described_rows(self, table: str) -> int:
        # The largest first field: a partial index's counts only its rows.
        with self.db._ro() as conn:
            return max(int(stat.split()[0]) for (stat,) in conn.execute(
                "SELECT stat FROM sqlite_stat1 WHERE tbl = ?", (table,)))

    def test_a_library_that_outgrew_its_statistics_is_regathered(self):
        self._import()
        grown = self.db.refresh_planner_stats_if_outgrown()
        self.assertIn("albums", grown)
        self.assertEqual(self._described_rows("albums"), 20 + 119 * 100)

    def test_only_the_tables_that_grew_are_analyzed(self):
        # A whole-database ANALYZE reads every table (1.6 GB in production),
        # under the write lock; a grown albums table is no reason to.
        # artists (1 -> 120) is under the row floor, but past the factor:
        # left out, the queue plans scan it (the test below this one's).
        self._import()
        seen = []
        conn = self.db._connect()
        conn.set_trace_callback(seen.append)
        try:
            self.assertEqual(self.db.refresh_planner_stats_if_outgrown(),
                             ["albums"])
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(
            [s for s in seen if s.lstrip().upper().startswith("ANALYZE")
             and s.strip() != "ANALYZE sqlite_schema"],
            ['ANALYZE main."albums"', 'ANALYZE main."artists"'])

    def test_a_table_not_analyzed_keeps_its_growth_mark(self):
        # 1,100 artists outgrow their statistics; albums grow 20 -> 35, short
        # of the factor. Re-marking albums as of now would forget those 15.
        with self.db._tx() as conn:
            conn.executemany(
                "INSERT INTO artists (id, source, source_artist_id, name,"
                " normalized_name, monitor_mode, added_at)"
                " VALUES (?, 'musicbrainz', ?, ?, ?, 'all', 'now')",
                [(a, str(a), f"A{a}", f"a{a}") for a in range(2, 1102)])
        self._add_artist_albums(1, range(20, 35))
        before = self.db._planner_stats_marks["albums"]
        self.assertEqual(self.db.refresh_planner_stats_if_outgrown(),
                         ["artists"])
        self.assertEqual(self.db._planner_stats_marks["albums"], before)
        self.assertEqual(self._described_rows("albums"), 20)
        self.assertEqual(self._described_rows("artists"), 1101)

    def test_a_scoped_refresh_still_restates_owned(self):
        self._import()
        self.db.refresh_planner_stats_if_outgrown()
        with self.db._ro() as conn:
            (stat,) = conn.execute(
                "SELECT stat FROM sqlite_stat1"
                " WHERE idx = 'idx_albums_owned_release_key'").fetchone()
        # Every album unowned: one value, so rows per value = all rows, where
        # the sample says ~_ANALYSIS_LIMIT.
        self.assertEqual(stat.split()[:2], [str(20 + 119 * 100)] * 2)

    def test_the_queue_plans_for_the_library_it_grew_into(self):
        self._import()
        self.db.refresh_planner_stats_if_outgrown()
        self._assert_whole_queue_plans("after the import")

    def test_the_rows_described_are_the_tables_not_a_partial_indexes(self):
        # idx_albums_wanted holds only the queue: its sqlite_stat1 row counts
        # 20 albums of 3,000. Taken for the table's, 500 new albums would
        # look like 25x growth.
        self._add_artist_albums(2, range(2980))
        self.db.refresh_planner_stats()
        self.assertEqual(self.db._planner_stats_marks["albums"][2], 3000)
        # ANALYZE happens to write the full autoindex last; nothing promises
        # it. With the partial index's row last:
        with self.db._tx() as conn:
            (stat,) = conn.execute(
                "SELECT stat FROM sqlite_stat1"
                " WHERE idx = 'idx_albums_wanted'").fetchone()
            self.assertEqual(stat.split()[0], "20")
            conn.execute(
                "DELETE FROM sqlite_stat1 WHERE idx = 'idx_albums_wanted'")
            conn.execute("INSERT INTO sqlite_stat1 VALUES"
                         " ('albums', 'idx_albums_wanted', ?)", (stat,))
            self.assertEqual(
                Database._planner_stats_marks_of(conn)["albums"][2], 3000)

    def test_growth_under_the_row_floor_is_not_enough(self):
        # 20 -> 520 albums is 26x, but not _STATS_GROWTH_MIN_ROWS more rows.
        self._add_artist_albums(1, range(20, 520))
        self.assertEqual(self.db.refresh_planner_stats_if_outgrown(), [])
        self.assertEqual(self._described_rows("albums"), 20)

    def test_churn_is_not_growth_and_is_counted_once(self):
        # Rows inserted and deleted again, as claims are, raise the rowid
        # high-water mark without growing the table. The newest survives, so
        # the mark stays up.
        self._add_artist_albums(1, range(1000, 4000))
        with self.db._tx() as conn:
            conn.execute("DELETE FROM albums WHERE title LIKE 'T1-%'"
                         " AND CAST(substr(title, 4) AS INTEGER)"
                         " BETWEEN 1000 AND 3998")
        seen = []
        conn = self.db._connect()
        conn.set_trace_callback(seen.append)
        try:
            self.assertEqual(self.db.refresh_planner_stats_if_outgrown(), [])
        finally:
            conn.set_trace_callback(None)
        self.assertTrue([s for s in seen if 'count(*) FROM "albums"' in s])
        self.assertEqual(self._described_rows("albums"), 20)
        seen = []
        conn = self.db._connect()
        conn.set_trace_callback(seen.append)
        try:
            self.assertEqual(self.db.refresh_planner_stats_if_outgrown(), [])
        finally:
            conn.set_trace_callback(None)
        self.assertFalse([s for s in seen if "count(*)" in s], seen)

    def test_a_process_whose_startup_refresh_failed_gathers_them(self):
        fresh = Database(str(self.db_path))
        try:
            self.assertEqual(fresh.refresh_planner_stats_if_outgrown(),
                             ["(never gathered)"])
            self.assertTrue(fresh._planner_stats_marks)
        finally:
            fresh.close()


class EnsurePlannerStatsTest(_DBFixture):
    """Database.ensure_planner_stats -- startup adopts the statistics stored
    in the file instead of re-gathering them: a full ANALYZE read 1.6 GB and
    took 177 s at boot on the production database with a cold cache."""

    def setUp(self):
        super().setUp()
        PlannerStatsGrowthTest._add_artist_albums(self, 1, range(20))

    def _analyzes(self, db: Database) -> list[str]:
        seen = []
        conn = db._connect()
        conn.set_trace_callback(seen.append)
        try:
            missing = db.ensure_planner_stats()
        finally:
            conn.set_trace_callback(None)
        self._missing = missing
        return [s for s in seen if s.lstrip().upper().startswith("ANALYZE")]

    def test_a_database_never_analyzed_is_gathered(self):
        self.assertTrue(self._analyzes(self.db))
        self.assertEqual(self._missing, ["(never gathered)"])
        self.assertEqual(self.db._planner_stats_marks["albums"][2], 20)

    def test_stored_statistics_are_adopted_without_an_analyze(self):
        self.db.refresh_planner_stats()
        fresh = Database(str(self.db_path))
        try:
            self.assertEqual(self._analyzes(fresh), [])
            self.assertEqual(self._missing, [])
            # The marks the outgrown check measures growth from.
            self.assertEqual(fresh._planner_stats_marks,
                             self.db._planner_stats_marks)
        finally:
            fresh.close()

    def test_adopted_statistics_still_regather_when_outgrown(self):
        self.db.refresh_planner_stats()
        fresh = Database(str(self.db_path))
        try:
            fresh.ensure_planner_stats()
            for artist in range(2, 40):
                PlannerStatsGrowthTest._add_artist_albums(
                    self, artist, range(100))
            self.assertIn("albums", fresh.refresh_planner_stats_if_outgrown())
        finally:
            fresh.close()

    def test_an_index_added_since_on_a_table_with_rows_is_gathered(self):
        self.db.refresh_planner_stats()
        with self.db._tx() as conn:
            conn.execute("CREATE INDEX idx_test_albums_year ON albums (year)")
        self.assertTrue(self._analyzes(self.db))
        self.assertEqual(self._missing, ["idx_test_albums_year"])
        with self.db._ro() as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_stat1"
                " WHERE idx = 'idx_test_albums_year'").fetchone())

    def test_empty_tables_and_an_empty_queue_need_no_rows(self):
        # Nothing wanted: idx_albums_wanted (partial) is empty, and most
        # tables have no rows at all, so ANALYZE wrote nothing for them.
        self.db.refresh_planner_stats()
        self.assertEqual(self._analyzes(self.db), [])
        self.assertEqual(self._missing, [])


class PlannerStatsLoopTest(_DBFixture):
    """main._planner_stats_once: the background check's body."""

    def test_it_refreshes_what_outgrew_its_statistics(self):
        import main
        self.db.refresh_planner_stats()
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO artists (id, source, source_artist_id, name,"
                " normalized_name, monitor_mode, added_at)"
                " VALUES (1, 'musicbrainz', '1', 'A', 'a', 'all', 'now')")
            conn.executemany(
                "INSERT INTO albums (artist_id, title, normalized_title, year,"
                " release_type, owned, monitored, wanted, source,"
                " source_priority, added_at) VALUES (1, ?, ?, 2000, 'Album',"
                " 0, 1, 0, 'musicbrainz', 0, 'now')",
                [(f"T{n}", f"t{n}") for n in range(1500)])
        saved, main.db = main.db, self.db
        try:
            self.assertIn("albums", main._planner_stats_once())
        finally:
            main.db = saved

    def test_it_survives_a_db_error(self):
        # A background thread that raises dies, and the check with it, for
        # the life of the process.
        import main

        class Boom:
            def refresh_planner_stats_if_outgrown(self):
                raise sqlite3.OperationalError("database is locked")

        saved, main.db = main.db, Boom()
        try:
            self.assertEqual(main._planner_stats_once(), [])
        finally:
            main.db = saved

    def test_the_loop_stops_promptly_when_signalled(self):
        import threading

        import main
        main._planner_stats_stop.clear()
        thread = threading.Thread(target=main._planner_stats_loop, daemon=True)
        thread.start()
        main._planner_stats_stop.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
