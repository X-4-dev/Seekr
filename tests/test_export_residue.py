"""B1 (R8): export the operator residue a rebuild would destroy, and put it back.

The whole difficulty is that **artist ids do not survive a rebuild**. A wipe and
re-import re-creates rows with new ids, so an export keyed on `artists.id` is
worthless the moment it is needed. Every key here is a cross-source identifier,
with normalized_name as the last resort.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from db import Database
from tools.export_residue import apply_residue, build_residue


def _album(title, **kw):
    rec = {
        "title": title, "year": 2000, "thumb": None, "release_type": "Album",
        "source": "musicbrainz", "source_priority": 1,
        "discogs_master_id": None, "mb_release_group_id": None,
        "deezer_album_id": None,
    }
    rec.update(kw)
    return rec


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _artist(self, name, **kw):
        aid, _ = self.db.add_artist(
            source=kw.pop("source", "musicbrainz"),
            source_artist_id=kw.pop("source_artist_id", name.lower()),
            name=name, **kw)
        return aid


class BuildResidueTest(_Fixture):
    def test_artist_with_no_owned_albums_is_captured(self):
        self._artist("Nothing Owned", mb_id="mb-1")
        owner = self._artist("Has Files", mb_id="mb-2")
        self.db.upsert_albums(owner, [_album("Real")])
        alb = self.db.get_albums_for_artist(owner)[0]
        self.db.set_owned(alb["id"], True)

        res = build_residue(self.db)
        names = [a["name"] for a in res["artists_without_owned"]]
        self.assertIn("Nothing Owned", names)
        self.assertNotIn("Has Files", names)

    def test_artists_are_keyed_on_cross_refs_not_row_id(self):
        self._artist("Keyed", mb_id="mb-k", deezer_id=77, discogs_id=88)
        res = build_residue(self.db)
        rec = next(a for a in res["artists_without_owned"]
                   if a["name"] == "Keyed")
        self.assertEqual(rec["mb_id"], "mb-k")
        self.assertEqual(rec["deezer_id"], 77)
        self.assertEqual(rec["discogs_id"], 88)
        self.assertNotIn("id", rec)

    def test_wanted_albums_captured_with_their_artist_key(self):
        aid = self._artist("Wanter", mb_id="mb-w")
        self.db.upsert_albums(aid, [_album("Wanted One",
                                           mb_release_group_id="rg-1")])
        alb = self.db.get_albums_for_artist(aid)[0]
        self.db.set_album_wanted(alb["id"], True)

        res = build_residue(self.db)
        self.assertEqual(len(res["wanted_albums"]), 1)
        w = res["wanted_albums"][0]
        self.assertEqual(w["title"], "Wanted One")
        self.assertEqual(w["mb_release_group_id"], "rg-1")
        self.assertEqual(w["artist"]["mb_id"], "mb-w")

    def test_non_default_monitor_mode_captured_and_default_skipped(self):
        a = self._artist("Selected", mb_id="mb-s")
        self._artist("Default", mb_id="mb-d")
        self.db.set_monitor_mode(a, "selected")
        res = build_residue(self.db)
        got = {m["artist"]["mb_id"]: m["monitor_mode"]
               for m in res["monitor_modes"]}
        self.assertEqual(got, {"mb-s": "selected"})

    def test_priorities_captured_in_rank_order(self):
        a = self._artist("First", mb_id="mb-1")
        b = self._artist("Second", mb_id="mb-2")
        self.db.reorder_wanted_artists([b, a])       # b=1, a=2
        res = build_residue(self.db)
        self.assertEqual([p["artist"]["mb_id"] for p in res["priorities"]],
                         ["mb-2", "mb-1"])

    def test_counts_block_matches_the_payload(self):
        a = self._artist("Solo", mb_id="mb-1")
        self.db.set_monitor_mode(a, "selected")
        res = build_residue(self.db)
        self.assertEqual(res["counts"]["monitor_modes"],
                         len(res["monitor_modes"]))
        self.assertEqual(res["counts"]["artists_without_owned"],
                         len(res["artists_without_owned"]))

    def test_round_trips_through_json(self):
        self._artist("JSON Safe", mb_id="mb-j", deezer_id=5)
        res = build_residue(self.db)
        self.assertEqual(json.loads(json.dumps(res)), res)


class ApplyResidueTest(_Fixture):
    """Apply against a DB whose ids differ from the exported ones -- which is
    the only situation this tool ever runs in."""

    def _rebuild_shaped_db(self):
        """A second DB with the same artists in a different id order."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db2 = Database(str(Path(tmp.name) / "rebuilt.db"))
        db2.init()
        self.addCleanup(db2.close)
        # Deliberately reversed insertion order so no id lines up.
        for name, mb in (("Zed", "mb-z"), ("Wanter", "mb-w"),
                         ("Selected", "mb-s")):
            db2.add_artist(source="musicbrainz", source_artist_id=mb,
                           name=name, mb_id=mb)
        return db2

    def test_restores_monitor_mode_onto_new_ids(self):
        a = self._artist("Selected", mb_id="mb-s")
        self.db.set_monitor_mode(a, "selected")
        res = build_residue(self.db)

        db2 = self._rebuild_shaped_db()
        report = apply_residue(db2, res, write=True)
        new_id = db2.find_artist_by_any_cross_ref(mb_id="mb-s")["id"]
        self.assertNotEqual(new_id, a)
        self.assertEqual(db2.get_artist(new_id)["monitor_mode"], "selected")
        self.assertEqual(report["monitor_modes"]["applied"], 1)

    def test_restores_wanted_album_by_release_group(self):
        aid = self._artist("Wanter", mb_id="mb-w")
        self.db.upsert_albums(aid, [_album("Wanted One",
                                           mb_release_group_id="rg-1")])
        self.db.set_album_wanted(
            self.db.get_albums_for_artist(aid)[0]["id"], True)
        res = build_residue(self.db)

        db2 = self._rebuild_shaped_db()
        new_id = db2.find_artist_by_any_cross_ref(mb_id="mb-w")["id"]
        db2.upsert_albums(new_id, [_album("Wanted One",
                                          mb_release_group_id="rg-1")])
        report = apply_residue(db2, res, write=True)
        alb = db2.get_albums_for_artist(new_id)[0]
        self.assertEqual(alb["wanted"], 1)
        self.assertEqual(report["wanted_albums"]["applied"], 1)

    def test_restores_priority_rank_order(self):
        a = self._artist("Selected", mb_id="mb-s")
        b = self._artist("Wanter", mb_id="mb-w")
        self.db.reorder_wanted_artists([b, a])
        res = build_residue(self.db)

        db2 = self._rebuild_shaped_db()
        apply_residue(db2, res, write=True)
        pw = db2.get_artist(db2.find_artist_by_any_cross_ref(mb_id="mb-w")["id"])["priority"]
        ps = db2.get_artist(db2.find_artist_by_any_cross_ref(mb_id="mb-s")["id"])["priority"]
        self.assertLess(pw, ps)

    def test_missing_artists_are_reported_not_invented(self):
        """A rebuild cannot re-create an artist that owns no files -- it has
        no tags to read. Those must be reported for re-adding, never faked."""
        self._artist("Ghost", mb_id="mb-ghost", deezer_id=1234)
        res = build_residue(self.db)

        db2 = self._rebuild_shaped_db()
        report = apply_residue(db2, res, write=True)
        missing = report["artists_without_owned"]["missing"]
        self.assertEqual([m["mb_id"] for m in missing], ["mb-ghost"])
        self.assertIsNone(db2.find_artist_by_any_cross_ref(mb_id="mb-ghost"))

    def test_dry_run_writes_nothing(self):
        a = self._artist("Selected", mb_id="mb-s")
        self.db.set_monitor_mode(a, "selected")
        res = build_residue(self.db)

        db2 = self._rebuild_shaped_db()
        report = apply_residue(db2, res, write=False)
        new_id = db2.find_artist_by_any_cross_ref(mb_id="mb-s")["id"]
        self.assertEqual(db2.get_artist(new_id)["monitor_mode"], "all")
        self.assertEqual(report["monitor_modes"]["applied"], 1)

    def test_resolves_by_deezer_id_when_mb_id_absent(self):
        self._artist("DeezerOnly", source="deezer", source_artist_id="9",
                     deezer_id=9)
        res = build_residue(self.db)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db2 = Database(str(Path(tmp.name) / "r2.db"))
        db2.init()
        self.addCleanup(db2.close)
        db2.add_artist(source="deezer", source_artist_id="9",
                       name="DeezerOnly", deezer_id=9)
        report = apply_residue(db2, res, write=True)
        self.assertEqual(report["artists_without_owned"]["missing"], [])


if __name__ == "__main__":
    unittest.main()
