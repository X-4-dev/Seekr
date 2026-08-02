"""Splitting one row into two, without deleting either artist."""

import tempfile
import unittest
from pathlib import Path

from db import Database

PUNK = "11111111-1111-4111-8111-111111111111"
DNB = "22222222-2222-4222-8222-222222222222"


def _rec(title, *, mb=None, dz=None, dg=None, source="musicbrainz"):
    return {
        "title": title, "year": 2010, "thumb": None, "release_type": "Album",
        "source": source, "source_priority": 0,
        "discogs_master_id": dg, "mb_release_group_id": mb,
        "deezer_album_id": dz,
    }


class SplitArtistTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        self.src, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, mb_id=PUNK, monitor_mode="all",
        )
        self.db.upsert_albums(self.src, [
            _rec("Time Flies", mb="rg1"),
            _rec("Go Wild", mb="rg2"),
            _rec("Sequence", mb="rg3", dz=88123),
            _rec("Whatever", dz=5001, source="deezer"),
        ])
        self.ids = {a["title"]: a["id"]
                    for a in self.db.get_albums_for_artist(self.src)}

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _new_target(self):
        return {"source": "musicbrainz", "source_artist_id": PUNK,
                "name": "Culture Shock"}

    def _split_to_new(self, album_titles=("Time Flies", "Go Wild")):
        return self.db.split_artist(
            self.src,
            move_xrefs=["mb_id"],
            move_album_ids=[self.ids[t] for t in album_titles],
            target=self._new_target(),
        )

    def test_creates_the_target_and_moves_the_albums(self):
        plan = self._split_to_new()
        self.assertTrue(plan["created"])
        target = plan["target"]["id"]
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(target)),
            ["Go Wild", "Time Flies"])
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(self.src)),
            ["Sequence", "Whatever"])

    def test_a_new_target_is_anchored_by_its_own_cross_ref_column(self):
        # The new row records source='musicbrainz' + source_artist_id=<mbid>,
        # but the INSERT only ever wrote those two, so mb_id stayed NULL unless
        # the operator happened to be moving mb_id as well. Everything keyed on
        # mb_id then cannot see the row — the merge page's identity display and
        # disambiguation fetch, and cross-source resolution — and it becomes a
        # prime candidate to have an mb_id GUESSED onto it by name later, which
        # is the exact hazard fix/mb-resolution-guard exists to prevent.
        #
        # This is the shape that produced artist 18799 in production: the split
        # moved discogs_id onto a MusicBrainz-anchored target, so nothing ever
        # set mb_id. It was the only MB-sourced row of 17,430 with a NULL mb_id.
        plan = self.db.split_artist(
            self.src,
            move_xrefs=["deezer_id"],
            move_album_ids=[self.ids["Whatever"]],
            target={"source": "musicbrainz", "source_artist_id": DNB,
                    "name": "Culture Shock"},
        )
        target = self.db.get_artist(plan["target"]["id"])
        self.assertEqual(target["source"], "musicbrainz")
        self.assertEqual(target["source_artist_id"], DNB)
        self.assertEqual(target["mb_id"], DNB)

    def test_a_deezer_anchored_target_gets_its_deezer_id(self):
        # Same rule, other source: the anchor column is whichever one names the
        # target's source, not mb_id specifically.
        plan = self.db.split_artist(
            self.src,
            move_xrefs=["mb_id"],
            move_album_ids=[self.ids["Time Flies"]],
            target={"source": "deezer", "source_artist_id": "99001",
                    "name": "Culture Shock"},
        )
        target = self.db.get_artist(plan["target"]["id"])
        self.assertEqual(target["deezer_id"], 99001)

    def test_neither_artist_is_deleted(self):
        plan = self._split_to_new()
        self.assertIsNotNone(self.db.get_artist(self.src))
        self.assertIsNotNone(self.db.get_artist(plan["target"]["id"]))

    def test_the_moved_id_leaves_the_source_and_lands_on_the_target(self):
        # Load-bearing ordering: idx_artists_mb_id is a UNIQUE partial index,
        # so the source must release mb_id before the target can take it.
        plan = self._split_to_new()
        self.assertIsNone(self.db.get_artist(self.src)["mb_id"])
        self.assertEqual(self.db.get_artist(plan["target"]["id"])["mb_id"], PUNK)
        self.assertEqual(self.db.get_artist(self.src)["deezer_id"], 410770)

    def test_album_ids_are_preserved_so_search_and_files_survive(self):
        before = self.ids["Time Flies"]
        plan = self._split_to_new()
        moved = [a for a in self.db.get_albums_for_artist(plan["target"]["id"])
                 if a["title"] == "Time Flies"][0]
        self.assertEqual(moved["id"], before)

    def test_moved_albums_are_searchable_under_the_new_artist(self):
        plan = self._split_to_new()
        with self.db._ro() as conn:
            rows = conn.execute(
                "SELECT rowid FROM album_search WHERE album_search MATCH ?",
                ("time",),
            ).fetchall()
        self.assertIn(self.ids["Time Flies"], {r["rowid"] for r in rows})
        self.assertEqual(
            self.db.get_album(self.ids["Time Flies"])["artist_id"],
            plan["target"]["id"])

    def test_a_title_the_target_already_has_collapses(self):
        other, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="other-anchor",
            name="Culture Shock", mb_id=None, monitor_mode="all")
        self.db.upsert_albums(other, [_rec("Time Flies", mb="rg1")])
        plan = self.db.split_artist(
            self.src, move_xrefs=["mb_id"],
            move_album_ids=[self.ids["Time Flies"], self.ids["Go Wild"]],
            target={"artist_id": other})
        self.assertEqual(len(plan["collisions"]), 1)
        titles = [a["title"] for a in self.db.get_albums_for_artist(other)]
        self.assertEqual(sorted(titles), ["Go Wild", "Time Flies"])

    def test_dry_run_writes_nothing(self):
        plan = self.db.split_artist(
            self.src, move_xrefs=["mb_id"],
            move_album_ids=[self.ids["Time Flies"]],
            target=self._new_target(), dry_run=True)
        self.assertEqual(len(plan["moves"]), 1)
        self.assertEqual(len(self.db.get_albums_for_artist(self.src)), 4)
        self.assertEqual(self.db.get_artist(self.src)["mb_id"], PUNK)

    def test_moving_everything_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            self.db.split_artist(
                self.src,
                move_xrefs=["mb_id", "deezer_id"],
                move_album_ids=list(self.ids.values()),
                target=self._new_target())
        self.assertIn("nothing behind", str(ctx.exception))

    def test_an_album_of_another_artist_is_refused(self):
        other, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=DNB, name="Someone",
            mb_id=DNB, monitor_mode="all")
        self.db.upsert_albums(other, [_rec("Foreign", mb="rg9")])
        foreign = self.db.get_albums_for_artist(other)[0]["id"]
        with self.assertRaises(ValueError) as ctx:
            self.db.split_artist(
                self.src, move_xrefs=["mb_id"], move_album_ids=[foreign],
                target=self._new_target())
        self.assertIn("does not belong", str(ctx.exception))

    def test_an_xref_the_source_does_not_hold_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            self.db.split_artist(
                self.src, move_xrefs=["discogs_id"],
                move_album_ids=[self.ids["Time Flies"]],
                target=self._new_target())
        self.assertIn("discogs_id", str(ctx.exception))

    def test_an_unknown_column_is_refused_before_any_sql(self):
        # The column name is interpolated into SQL, so it is validated rather
        # than trusted.
        with self.assertRaises(ValueError) as ctx:
            self.db.split_artist(
                self.src, move_xrefs=["name; DROP TABLE artists"],
                move_album_ids=[self.ids["Time Flies"]],
                target=self._new_target())
        self.assertIn("unknown cross-reference", str(ctx.exception))

    def test_an_xref_the_target_already_holds_is_refused(self):
        other, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=DNB, name="Culture Shock",
            mb_id=DNB, monitor_mode="all")
        with self.assertRaises(ValueError) as ctx:
            self.db.split_artist(
                self.src, move_xrefs=["mb_id"],
                move_album_ids=[self.ids["Time Flies"]],
                target={"artist_id": other})
        self.assertIn("already holds", str(ctx.exception))
        # Nothing was written.
        self.assertEqual(self.db.get_artist(self.src)["mb_id"], PUNK)

    def test_splitting_into_itself_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.split_artist(
                self.src, move_xrefs=["mb_id"],
                move_album_ids=[self.ids["Time Flies"]],
                target={"artist_id": self.src})

    def test_the_finding_is_cleared_by_a_split(self):
        self.db.record_split_finding(self.src, {
            "sources": ("deezer", "musicbrainz"),
            "xrefs": {"deezer": 410770, "musicbrainz": PUNK},
            "counts": {"deezer": 2, "musicbrainz": 3}, "shared": 0})
        self._split_to_new()
        self.assertEqual(self.db.split_findings(), [])

    def test_aliases_follow_their_album(self):
        # An alias under the source pointing at a moved album must move too,
        # or the source's next sync recreates the release it just gave away.
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases (artist_id, normalized_title, "
                "album_id, created_at) VALUES (?, ?, ?, ?)",
                (self.src, "time flies ep", self.ids["Time Flies"],
                 "2026-08-01"))
        plan = self._split_to_new()
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT artist_id FROM album_aliases WHERE normalized_title = ?",
                ("time flies ep",)).fetchone()
        self.assertEqual(row["artist_id"], plan["target"]["id"])

    def test_an_alias_for_an_album_that_stays_does_not_move(self):
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases (artist_id, normalized_title, "
                "album_id, created_at) VALUES (?, ?, ?, ?)",
                (self.src, "whatever deluxe", self.ids["Whatever"],
                 "2026-08-01"))
        self._split_to_new()
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT artist_id FROM album_aliases WHERE normalized_title = ?",
                ("whatever deluxe",)).fetchone()
        self.assertEqual(row["artist_id"], self.src)

    def test_the_new_row_inherits_the_source_monitor_mode(self):
        self.db.set_monitor_mode(self.src, "none")
        plan = self._split_to_new()
        self.assertEqual(
            self.db.get_artist(plan["target"]["id"])["monitor_mode"], "none")

    def test_owned_releases_moving_are_surfaced_as_a_warning(self):
        self.db.set_owned(self.ids["Time Flies"], True)
        plan = self.db.split_artist(
            self.src, move_xrefs=["mb_id"],
            move_album_ids=[self.ids["Time Flies"]],
            target=self._new_target(), dry_run=True)
        self.assertTrue(any("own" in w for w in plan["warnings"]))

    def test_the_moved_id_is_recorded_as_supplied(self):
        # It was chosen by an operator, not guessed from a name search.
        plan = self._split_to_new()
        self.assertEqual(
            self.db.get_artist(plan["target"]["id"])["mb_id_origin"],
            "supplied")


if __name__ == "__main__":
    unittest.main()
