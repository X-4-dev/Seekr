"""The B2′ apply half: the guards, the order, and the undo.

Every test here drives the real `db.Database` against a scratch file, because
the two operations under test — a compare-and-swap on a cross-ref column and
`retract_provenance` — are both defined by what SQLite does with them. A
mocked DB would assert on the mock.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db import Database  # noqa: E402

# The tool lives in tools/ and is not a package module; it is loaded by path
# the way it will be run (copied into a container and executed directly).
_TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "apply_b2prime.py"
os.environ.setdefault("SEEKR_APP_DIR", str(Path(__file__).resolve().parents[1]))
_spec = importlib.util.spec_from_file_location("apply_b2prime", _TOOL_PATH)
apply_b2prime = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(apply_b2prime)


PRIORITIES = {"discogs": 0, "musicbrainz": 1, "deezer": 2}


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _artist(self, name, **ids):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=str(abs(hash(name)) % 10**6),
            name=name, monitor_mode="all", **ids)
        return aid

    def _album(self, artist_id, title, *, provenance, owned=False, wanted=False):
        """One album with explicit provenance rows: (source, source_artist_id)."""
        conn = self.db._connect()
        with conn:
            cur = conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "release_type, source, source_priority, owned, monitored, "
                "wanted, added_at, updated_at) "
                "VALUES (?,?,?,'Album',?,?,?,1,?,'2026-08-12T00:00:00Z',"
                "'2026-08-12T00:00:00Z')",
                (artist_id, title, title.lower(), provenance[0][0], 0,
                 1 if owned else 0, 1 if wanted else 0))
            album_id = cur.lastrowid
            for source, said in provenance:
                conn.execute(
                    "INSERT INTO album_provenance (album_id, source, "
                    "source_artist_id, origin, quarantined, first_seen) "
                    "VALUES (?,?,?,'sync',0,'2026-08-12T00:00:00Z')",
                    (album_id, source, str(said)))
        return album_id

    def _row(self, artist_id, name, column, held, proved, signal="id_is_wrong"):
        return {"artist_id": artist_id, "name": name, "column": column,
                "held": str(held), "proved": str(proved), "signal": signal}


class WorkListTest(unittest.TestCase):
    def _write(self, body: str) -> str:
        fh = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False,
                                         encoding="utf-8")
        fh.write(body)
        fh.close()
        return fh.name

    def test_comment_lines_are_not_taken_as_the_header(self):
        path = self._write(
            "# B2' overturn work list\n"
            "# held = the id the row holds today\n"
            "artist_id\tname\tcolumn\torigin\theld\tproved\tsignal\n"
            "7\tNirvana\tdeezer_id\t\t111\t222\tid_is_wrong\n")
        rows = apply_b2prime.load_work_list(path, ("id_is_wrong",))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Nirvana")
        self.assertEqual(rows[0]["artist_id"], 7)

    def test_only_the_named_signals_are_selected(self):
        path = self._write(
            "artist_id\tname\tcolumn\torigin\theld\tproved\tsignal\n"
            "1\tA\tdeezer_id\t\t1\t2\tid_is_wrong\n"
            "2\tB\tdeezer_id\t\t3\t4\tid_is_right\n"
            "3\tC\tmb_id\t\t5\t6\tn/a\n")
        rows = apply_b2prime.load_work_list(path, ("id_is_wrong",))
        self.assertEqual([r["name"] for r in rows], ["A"])

    def test_mb_id_is_reachable_only_by_asking_for_it(self):
        """`n/a` is not adjudicated; including it must be deliberate."""
        path = self._write(
            "artist_id\tname\tcolumn\torigin\theld\tproved\tsignal\n"
            "3\tC\tmb_id\t\t5\t6\tn/a\n")
        self.assertEqual(apply_b2prime.load_work_list(path, ("id_is_wrong",)), [])
        self.assertEqual(
            len(apply_b2prime.load_work_list(path, ("id_is_wrong", "n/a"))), 1)

    def test_a_row_whose_held_equals_proved_is_not_an_overturn(self):
        path = self._write(
            "artist_id\tname\tcolumn\torigin\theld\tproved\tsignal\n"
            "1\tA\tdeezer_id\t\t99\t99\tid_is_wrong\n")
        self.assertEqual(apply_b2prime.load_work_list(path, ("id_is_wrong",)), [])


class SourcePrioritiesTest(_Fixture):
    def test_a_list_setting_is_not_stringified(self):
        """resolve_typed returns a LIST for SOURCE_PRIORITY.

        str().split(",") on it produced keys like "['discogs'", ranking every
        real source below a nonexistent one — which retract_provenance would
        have used to relabel every surviving album's `source`.
        """
        got = apply_b2prime.source_priorities(self.db)
        self.assertEqual(set(got), {"discogs", "musicbrainz", "deezer"})
        self.assertEqual(sorted(got.values()), [0, 1, 2])
        self.assertLess(got["discogs"], got["deezer"])


class GuardTest(_Fixture):
    def test_refuses_when_the_column_has_moved_since_the_work_list(self):
        aid = self._artist("Held Mover", deezer_id=111)
        row = self._row(aid, "Held Mover", "deezer_id", 999, 222)
        plan = apply_b2prime.plan_row(self.db, row)
        self.assertEqual(plan, {"action": "skip", "reason": "held_moved",
                                "detail": "'999' -> 111"})

    def test_refuses_when_the_name_has_moved(self):
        """A merge or split can move an id out from under the work list."""
        aid = self._artist("New Name", deezer_id=111)
        row = self._row(aid, "Old Name", "deezer_id", 111, 222)
        self.assertEqual(
            apply_b2prime.plan_row(self.db, row)["reason"], "name_moved")

    def test_refuses_when_another_row_already_holds_the_proved_id(self):
        """C125's collaboration cluster: several rows prove one id.

        This is expected to fire in production, not a defensive nicety.
        """
        self._artist("The Main Act", deezer_id=222)
        aid = self._artist("Guest Vocalist", deezer_id=111)
        row = self._row(aid, "Guest Vocalist", "deezer_id", 111, 222)
        plan = apply_b2prime.plan_row(self.db, row)
        self.assertEqual(plan["reason"], "target_claimed")
        self.assertIn("The Main Act", plan["detail"])

    def test_refuses_when_the_artist_is_gone(self):
        row = self._row(999999, "Vanished", "deezer_id", 111, 222)
        self.assertEqual(
            apply_b2prime.plan_row(self.db, row)["reason"], "artist_gone")

    def test_a_clean_row_plans_to_apply(self):
        aid = self._artist("Clean", deezer_id=111)
        row = self._row(aid, "Clean", "deezer_id", 111, 222)
        self.assertEqual(apply_b2prime.plan_row(self.db, row)["action"], "apply")


class CrossRefSwapTest(_Fixture):
    def test_swap_writes_the_id_and_its_origin_together(self):
        aid = self._artist("Swap", deezer_id=111)
        got = self.db.replace_artist_cross_ref(
            aid, "deezer_id", 222, origin="supplied", expected_current=111)
        self.assertTrue(got["ok"])
        row = self.db.get_artist(aid)
        self.assertEqual(row["deezer_id"], 222)
        self.assertEqual(row["deezer_id_origin"], "supplied")

    def test_origin_none_writes_null_rather_than_being_dropped(self):
        """NULL is a real origin — it is the pre-gate guess, 99.7% of the
        library — so an undo must be able to restore it."""
        aid = self._artist("Back", deezer_id=111)
        self.db.replace_artist_cross_ref(
            aid, "deezer_id", 222, origin="supplied", expected_current=111)
        got = self.db.replace_artist_cross_ref(
            aid, "deezer_id", 111, origin=None, expected_current=222)
        self.assertTrue(got["ok"])
        row = self.db.get_artist(aid)
        self.assertEqual(row["deezer_id"], 111)
        self.assertIsNone(row["deezer_id_origin"])

    def test_swap_refuses_a_stale_expectation_and_writes_nothing(self):
        aid = self._artist("Stale", deezer_id=111)
        got = self.db.replace_artist_cross_ref(
            aid, "deezer_id", 222, origin="supplied", expected_current=999)
        self.assertFalse(got["ok"])
        self.assertEqual(got["reason"], "held_moved")
        self.assertEqual(self.db.get_artist(aid)["deezer_id"], 111)

    def test_swap_refuses_a_target_another_row_claims(self):
        self._artist("Owner", deezer_id=222)
        aid = self._artist("Claimant", deezer_id=111)
        got = self.db.replace_artist_cross_ref(
            aid, "deezer_id", 222, origin="supplied", expected_current=111)
        self.assertFalse(got["ok"])
        self.assertEqual(got["reason"], "target_claimed")
        self.assertEqual(self.db.get_artist(aid)["deezer_id"], 111)

    def test_unknown_column_is_rejected_before_any_sql(self):
        aid = self._artist("Injection", deezer_id=111)
        with self.assertRaises(ValueError):
            self.db.replace_artist_cross_ref(
                aid, "name = 'x' --", 1, origin="supplied", expected_current=1)


class ApplyTest(_Fixture):
    def test_dry_run_writes_nothing_but_reports_the_counts(self):
        aid = self._artist("Dry", deezer_id=111)
        self._album(aid, "Wrong One", provenance=[("deezer", 111)])
        row = self._row(aid, "Dry", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=True)

        self.assertEqual(entry["action"], "would_apply")
        self.assertEqual(entry["albums_deleted"], 1)
        self.assertEqual(self.db.get_artist(aid)["deezer_id"], 111)
        self.assertEqual(len(self.db.get_albums_for_artist(aid)), 1)

    def test_apply_retracts_the_catalogue_and_swaps_the_id(self):
        aid = self._artist("Real", deezer_id=111)
        self._album(aid, "Wrong One", provenance=[("deezer", 111)])
        row = self._row(aid, "Real", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)

        self.assertEqual(entry["action"], "applied")
        self.assertEqual(entry["albums_deleted"], 1)
        self.assertEqual(self.db.get_artist(aid)["deezer_id"], 222)
        self.assertEqual(self.db.get_artist(aid)["deezer_id_origin"], "supplied")
        self.assertEqual(self.db.get_albums_for_artist(aid), [])

    def test_an_owned_album_is_never_deleted(self):
        """Owned means audio on disk. The retraction spares it by design."""
        aid = self._artist("Owner", deezer_id=111)
        self._album(aid, "On Disk", provenance=[("deezer", 111)], owned=True)
        row = self._row(aid, "Owner", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)

        self.assertEqual(entry["albums_deleted"], 0)
        self.assertEqual(entry["albums_kept"], 1)
        self.assertEqual(len(self.db.get_albums_for_artist(aid)), 1)

    def test_an_album_another_source_also_attests_is_kept(self):
        """23% of album rows carry two or more sources' ids. Deleting those
        would take out albums still in a proved source's catalogue."""
        aid = self._artist("Shared", deezer_id=111, discogs_id=555)
        self._album(aid, "Both Sources",
                    provenance=[("deezer", 111), ("discogs", 555)])
        row = self._row(aid, "Shared", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)

        self.assertEqual(entry["albums_deleted"], 0)
        self.assertEqual(entry["albums_kept"], 1)
        albums = self.db.get_albums_for_artist(aid)
        self.assertEqual(len(albums), 1)
        # The refuted source's cross-ref is cleared and the label recomputed
        # from what survives, or the next sync re-fetches from the wrong id.
        self.assertIsNone(albums[0]["deezer_album_id"])
        self.assertEqual(albums[0]["source"], "discogs")

    def test_a_refused_row_leaves_both_halves_untouched(self):
        self._artist("Main Act", deezer_id=222)
        aid = self._artist("Guest", deezer_id=111)
        self._album(aid, "Kept", provenance=[("deezer", 111)])
        row = self._row(aid, "Guest", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)

        self.assertEqual(entry["action"], "skip")
        self.assertEqual(entry["reason"], "target_claimed")
        self.assertEqual(self.db.get_artist(aid)["deezer_id"], 111)
        self.assertEqual(len(self.db.get_albums_for_artist(aid)), 1)


class UndoTest(_Fixture):
    def _journal(self, entries) -> str:
        fh = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False,
                                         encoding="utf-8")
        for e in entries:
            fh.write(json.dumps(e) + "\n")
        fh.close()
        return fh.name

    def test_undo_restores_the_id_the_origin_and_the_deleted_albums(self):
        aid = self._artist("Undo Me", deezer_id=111)
        self._album(aid, "Gone", provenance=[("deezer", 111)], wanted=True)
        row = self._row(aid, "Undo Me", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)
        self.assertEqual(entry["albums_deleted"], 1)
        self.assertEqual(self.db.get_albums_for_artist(aid), [])

        stats = apply_b2prime.undo(self.db, self._journal([entry]),
                                   dry_run=False)

        self.assertEqual(stats["ids_restored"], 1)
        self.assertEqual(stats["albums_restored"], 1)
        artist = self.db.get_artist(aid)
        self.assertEqual(artist["deezer_id"], 111)
        self.assertIsNone(artist["deezer_id_origin"])
        albums = self.db.get_albums_for_artist(aid)
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["title"], "Gone")
        # `wanted` is user intent; a re-sync would not bring it back.
        self.assertEqual(albums[0]["wanted"], 1)

    def test_undo_restores_a_KEPT_album_not_only_the_deleted_ones(self):
        """The first real undo came back 17 provenance rows short.

        A kept album is not untouched: it loses the refuted attestation, its
        cross-ref column is NULLed and its source label is recomputed. Undoing
        only the deletions left those albums in their post-retraction state.
        """
        aid = self._artist("Kept", deezer_id=111, discogs_id=555)
        album_id = self._album(
            aid, "Two Sources",
            provenance=[("deezer", 111), ("discogs", 555)])
        conn = self.db._connect()
        with conn:
            conn.execute("UPDATE albums SET deezer_album_id = 77 WHERE id = ?",
                         (album_id,))
        row = self._row(aid, "Kept", "deezer_id", 111, 222)

        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)
        self.assertEqual(entry["albums_kept"], 1)
        self.assertEqual(entry["albums_deleted"], 0)
        # Retracted: the deezer attestation and the deezer album id are gone.
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM album_provenance WHERE album_id = ?",
            (album_id,)).fetchone()[0], 1)

        apply_b2prime.undo(self.db, self._journal([entry]), dry_run=False)

        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM album_provenance WHERE album_id = ?",
            (album_id,)).fetchone()[0], 2)
        restored = conn.execute(
            "SELECT deezer_album_id, source FROM albums WHERE id = ?",
            (album_id,)).fetchone()
        self.assertEqual(restored["deezer_album_id"], 77)
        self.assertEqual(restored["source"], "deezer")

    def test_undo_dry_run_changes_nothing(self):
        aid = self._artist("Untouched", deezer_id=111)
        self._album(aid, "Gone", provenance=[("deezer", 111)])
        row = self._row(aid, "Untouched", "deezer_id", 111, 222)
        entry = apply_b2prime.apply_row(
            self.db, row, priorities=PRIORITIES, origin="supplied",
            dry_run=False)

        stats = apply_b2prime.undo(self.db, self._journal([entry]),
                                   dry_run=True)

        self.assertEqual(stats["albums_restored"], 1)
        self.assertEqual(self.db.get_artist(aid)["deezer_id"], 222)
        self.assertEqual(self.db.get_albums_for_artist(aid), [])

    def test_undo_reverses_two_columns_on_one_artist(self):
        """352 of the 1,205 artists have more than one column overturned."""
        aid = self._artist("Two Columns", deezer_id=111, discogs_id=333)
        self._album(aid, "D", provenance=[("deezer", 111)])
        self._album(aid, "G", provenance=[("discogs", 333)])

        first = apply_b2prime.apply_row(
            self.db, self._row(aid, "Two Columns", "deezer_id", 111, 222),
            priorities=PRIORITIES, origin="supplied", dry_run=False)
        second = apply_b2prime.apply_row(
            self.db, self._row(aid, "Two Columns", "discogs_id", 333, 444),
            priorities=PRIORITIES, origin="supplied", dry_run=False)
        self.assertEqual(first["action"], "applied")
        self.assertEqual(second["action"], "applied")

        apply_b2prime.undo(self.db, self._journal([first, second]),
                           dry_run=False)

        artist = self.db.get_artist(aid)
        self.assertEqual(artist["deezer_id"], 111)
        self.assertEqual(artist["discogs_id"], 333)
        self.assertEqual(len(self.db.get_albums_for_artist(aid)), 2)

    def test_undo_skips_entries_that_were_never_applied(self):
        entry = {"action": "would_apply", "artist_id": 1, "column": "deezer_id",
                 "old_id": "111", "new_id": "222"}
        stats = apply_b2prime.undo(self.db, self._journal([entry]),
                                   dry_run=False)
        self.assertEqual(stats["ids_restored"], 0)
        self.assertEqual(stats["albums_restored"], 0)


if __name__ == "__main__":
    unittest.main()
