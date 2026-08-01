"""Tests for m023's cross-reference provenance.

A cross-ref id is either a fact the caller supplied or a guess this codebase
made from a name search, and the two are not interchangeable: sync's
_resolve_distinct and add_and_sync_artist's authoritative_mb_id both grant an
mb_id the power to decide which sibling ids get attached. These tests pin the
column down at every path that writes one — a column only written on the happy
path is worse than no column, because everything downstream would trust it.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import artistresolve
import migrations
from db import Database


class MigrationTest(unittest.TestCase):
    def _columns(self, conn):
        return {r[1] for r in conn.execute("PRAGMA table_info(artists)")}

    def test_fresh_database_has_the_origin_columns(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        self.assertLessEqual(
            {"mb_id_origin", "deezer_id_origin", "discogs_id_origin"},
            self._columns(conn),
        )

    def test_upgrade_from_m022_adds_them_to_an_existing_table(self):
        # The real path: a database that already holds artists. Rerunning the
        # whole chain minus m023 mirrors an installation sitting at m022.
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        older = [e for e in migrations.MIGRATIONS
                 if not e[0].startswith("023_")]
        self.assertEqual(len(older), len(migrations.MIGRATIONS) - 1)
        from unittest.mock import patch
        with patch.object(migrations, "MIGRATIONS", older):
            migrations.run(conn)
        conn.execute(
            "INSERT INTO artists (source, source_artist_id, name,"
            " normalized_name, mb_id, monitor_mode, added_at)"
            " VALUES ('musicbrainz', 'x', 'X', 'x', 'mb-x', 'all', 'now')")
        conn.commit()
        self.assertNotIn("mb_id_origin", self._columns(conn))

        migrations.run(conn)  # now apply m023 on top

        self.assertIn("mb_id_origin", self._columns(conn))
        # Existing rows keep their ids and report an unknown origin, which is
        # the truth: nothing recorded where they came from.
        row = conn.execute(
            "SELECT mb_id, mb_id_origin FROM artists").fetchone()
        self.assertEqual(row["mb_id"], "mb-x")
        self.assertIsNone(row["mb_id_origin"])

    def test_migration_is_idempotent_through_the_runner(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        migrations.run(conn)
        migrations.run(conn)  # ALTER TABLE ADD COLUMN would raise if re-run
        self.assertIn("mb_id_origin", self._columns(conn))


class _DbFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _origins(self, artist_id):
        with self.db._ro() as conn:
            r = conn.execute(
                "SELECT mb_id_origin, deezer_id_origin, discogs_id_origin"
                " FROM artists WHERE id = ?", (artist_id,)).fetchone()
        return dict(r)


class AddArtistOriginTest(_DbFixture):
    def test_origins_are_recorded_on_insert(self):
        aid, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, mb_id="mb-guess",
            origins={"deezer_id": artistresolve.ORIGIN_SUPPLIED,
                     "mb_id": artistresolve.ORIGIN_NAME},
        )
        self.assertEqual(self._origins(aid), {
            "mb_id_origin": "name",
            "deezer_id_origin": "supplied",
            "discogs_id_origin": None,
        })

    def test_no_origins_leaves_every_column_null(self):
        aid, _ = self.db.add_artist(
            source="deezer", source_artist_id="1", name="X", deezer_id=1)
        self.assertEqual(
            set(self._origins(aid).values()), {None})

    def test_origin_for_a_null_id_is_dropped_not_written(self):
        # Recording "this id was supplied" beside no id would be a lie, and
        # every consumer reads the origin to decide how far to trust the id.
        aid, _ = self.db.add_artist(
            source="deezer", source_artist_id="1", name="X", deezer_id=1,
            origins={"deezer_id": artistresolve.ORIGIN_SUPPLIED,
                     "mb_id": artistresolve.ORIGIN_SUPPLIED},
        )
        self.assertEqual(self._origins(aid)["mb_id_origin"], None)
        self.assertEqual(self._origins(aid)["deezer_id_origin"], "supplied")

    def test_unknown_column_is_refused(self):
        # Column names are interpolated into the INSERT, so they are checked
        # against a fixed tuple rather than trusted.
        with self.assertRaises(ValueError) as ctx:
            self.db.add_artist(
                source="deezer", source_artist_id="1", name="X", deezer_id=1,
                origins={"profile": "supplied"})
        self.assertIn("profile", str(ctx.exception))

    def test_unknown_origin_value_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            self.db.add_artist(
                source="deezer", source_artist_id="1", name="X", deezer_id=1,
                origins={"deezer_id": "vibes"})
        self.assertIn("vibes", str(ctx.exception))

    def test_sql_injection_via_a_column_name_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.add_artist(
                source="deezer", source_artist_id="1", name="X", deezer_id=1,
                origins={"mb_id, name) VALUES ('x'--": "supplied"})


class SetArtistCrossRefsOriginTest(_DbFixture):
    def _artist(self, **kw):
        aid, _ = self.db.add_artist(
            source="deezer", source_artist_id=kw.pop("sid", "1"),
            name=kw.pop("name", "Culture Shock"), **kw)
        return aid

    def test_backfilled_column_records_its_origin(self):
        aid = self._artist(deezer_id=410770)
        written = self.db.set_artist_cross_refs(
            aid, mb_id="mb-1",
            origins={"mb_id": artistresolve.ORIGIN_OVERLAP})
        self.assertEqual(written, {"mb_id": True})
        self.assertEqual(self._origins(aid)["mb_id_origin"], "overlap")

    def test_a_refused_column_does_not_get_its_origin_rewritten(self):
        # The column already holds a value, so the backfill skips it. Writing
        # the origin anyway would relabel an id that was never replaced —
        # the exact mislabelling that makes the column untrustworthy.
        aid = self._artist(deezer_id=410770, mb_id="mb-original")
        self.db.set_artist_cross_refs(
            aid, mb_id="mb-original",
            origins={"mb_id": artistresolve.ORIGIN_SUPPLIED})
        # ...and nothing was written at all, so the origin stays unknown.
        self.assertIsNone(self._origins(aid)["mb_id_origin"])

    def test_origin_written_only_for_the_column_that_landed(self):
        # Two ids offered, one already present. Only the one that lands may
        # take an origin.
        aid = self._artist(deezer_id=410770, mb_id="mb-original")
        self.db.set_artist_cross_refs(
            aid, mb_id="mb-other", discogs_id=57105,
            origins={"mb_id": artistresolve.ORIGIN_NAME,
                     "discogs_id": artistresolve.ORIGIN_NAME},
        )
        origins = self._origins(aid)
        self.assertIsNone(origins["mb_id_origin"])
        self.assertEqual(origins["discogs_id_origin"], "name")

    def test_a_column_claimed_by_another_artist_records_nothing(self):
        other = self._artist(sid="2", name="Other", mb_id="mb-taken")
        aid = self._artist(deezer_id=410770)
        written = self.db.set_artist_cross_refs(
            aid, mb_id="mb-taken",
            origins={"mb_id": artistresolve.ORIGIN_NAME})
        self.assertEqual(written, {"mb_id": False})
        self.assertIsNone(self._origins(aid)["mb_id_origin"])
        self.assertEqual(self._origins(other)["mb_id_origin"], None)

    def test_unknown_origin_is_refused_here_too(self):
        aid = self._artist(deezer_id=410770)
        with self.assertRaises(ValueError):
            self.db.set_artist_cross_refs(
                aid, mb_id="mb-1", origins={"mb_id": "vibes"})


class SetArtistDiscogsIdOriginTest(_DbFixture):
    """The Discogs back-fill is a cross-ref writer too.

    It is easy to miss because it predates the origin columns and has its own
    single-purpose setter rather than going through set_artist_cross_refs. It
    resolves ids by name (sync.backfill_discogs_ids), so every id it writes is
    a guess — and a guess indistinguishable from a fact is precisely what m023
    exists to prevent.
    """

    def _artist(self, **kw):
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=kw.pop("sid", "mb-1"),
            name="Culture Shock", **kw)
        return aid

    def test_the_backfilled_id_is_recorded_as_a_guess(self):
        aid = self._artist(mb_id="mb-1")
        self.assertTrue(self.db.set_artist_discogs_id(aid, 57105))
        row = self.db.get_artist(aid)
        self.assertEqual(row["discogs_id"], 57105)
        self.assertEqual(row["discogs_id_origin"], artistresolve.ORIGIN_NAME)

    def test_a_row_that_already_has_one_is_not_relabelled(self):
        # The UPDATE is guarded by `discogs_id IS NULL`, so nothing is written
        # — and the origin must not move on its own either.
        aid = self._artist(mb_id="mb-1", discogs_id=6197)
        self.assertFalse(self.db.set_artist_discogs_id(aid, 57105))
        row = self.db.get_artist(aid)
        self.assertEqual(row["discogs_id"], 6197)
        self.assertIsNone(row["discogs_id_origin"])

    def test_an_unknown_origin_is_refused(self):
        aid = self._artist(mb_id="mb-1")
        with self.assertRaises(ValueError):
            self.db.set_artist_discogs_id(aid, 57105, "vibes")


class DuplicateCandidatesPlanTest(_DbFixture):
    """The columns must not change how /ui/duplicate-artists reads `artists`.

    duplicate_artist_candidates runs on a page view and must never touch
    artists.profile (~31 MiB of bio text). Adding columns to a table can
    change what SQLite chooses, and it regresses silently — the page just
    gets slow. So assert the plan on the real SQL string, the same guarantee
    m022 pins for count_dead_at_source.
    """

    def test_name_query_still_resolves_through_the_covering_index(self):
        for i in range(3):
            self.db.add_artist(source="deezer", source_artist_id=str(i),
                               name="Culture Shock", deezer_id=i + 1)
        with self.db._ro() as conn:
            plan = "\n".join(
                r["detail"] for r in conn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT normalized_name FROM artists
                     WHERE normalized_name != ''
                     GROUP BY normalized_name HAVING COUNT(*) > 1
                    """
                )
            )
        self.assertIn("idx_artists_normalized_name", plan)
        self.assertIn("COVERING INDEX", plan)

    def test_the_member_fetch_seeks_rather_than_scanning_artists(self):
        # Task 7 added the three origin columns to this SELECT. Adding columns
        # is exactly what can flip SQLite off an index, and it regresses
        # silently — the page just gets slow on a table carrying ~31 MiB of
        # bio text. The statement is captured from the real call rather than
        # retyped, so the assertion cannot drift away from what runs.
        for i in range(3):
            self.db.add_artist(source="deezer", source_artist_id=str(i),
                               name="Culture Shock", deezer_id=i + 1)
        seen = []
        conn = self.db._connect()
        conn.set_trace_callback(seen.append)
        try:
            self.db.duplicate_artist_candidates()
        finally:
            conn.set_trace_callback(None)
        member = [s for s in seen if "mb_id_origin" in s]
        self.assertEqual(len(member), 1, "the member fetch did not run")
        plan = "\n".join(
            r["detail"] for r in conn.execute(
                "EXPLAIN QUERY PLAN " + member[0])
        )
        self.assertIn("idx_artists_normalized_name", plan)
        self.assertNotIn("SCAN artists", plan)

    def test_the_page_query_still_runs_and_excludes_profile(self):
        for i in range(2):
            self.db.add_artist(source="deezer", source_artist_id=str(i),
                               name="Culture Shock", deezer_id=i + 1,
                               profile="x" * 4096)
        candidates = self.db.duplicate_artist_candidates()
        self.assertEqual(len(candidates), 1)
        self.assertNotIn("profile", candidates[0]["rows"][0])


if __name__ == "__main__":
    unittest.main()
