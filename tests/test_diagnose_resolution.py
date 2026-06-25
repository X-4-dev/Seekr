"""Tests for the diagnose_resolution diagnostic — specifically its id-first
album matching (mirror of the scan's _match_album_by_tag_ids), which lets a
release stored under a different title than the folder still match via the MB
release-group-id."""

from __future__ import annotations

import unittest

import diagnostics.diagnose_resolution as dr


class _StubDB:
    def __init__(self, by_aid):
        self._b = by_aid

    def albums(self, aid):
        return self._b.get(aid, [])


class MatchesAnyTest(unittest.TestCase):
    def setUp(self):
        self.db = _StubDB({1: [{
            "title": "The Electric Light Orchestra", "year": 1971,
            "owned": 1, "mb_release_group_id": "rg-elo-debut",
        }]})

    def test_release_group_id_matches_across_title_difference(self):
        # Folder title differs, but the rg-id matches -> match.
        self.assertTrue(
            dr._matches_any(self.db, "No Answer", 1971, [1], ["rg-elo-debut"]))

    def test_no_rg_and_title_differs_is_no_match(self):
        self.assertFalse(
            dr._matches_any(self.db, "No Answer", 1971, [1], None))

    def test_wrong_rg_id_is_no_match(self):
        self.assertFalse(
            dr._matches_any(self.db, "No Answer", 1971, [1], ["rg-other"]))

    def test_title_match_still_works_without_rg(self):
        self.assertTrue(
            dr._matches_any(self.db, "The Electric Light Orchestra", 1971, [1]))


class NameMatchesCreditTest(unittest.TestCase):
    def test_exact_name(self):
        self.assertTrue(dr._name_matches_credit("Vini Vici", "Vini Vici"))

    def test_collab_component(self):
        self.assertTrue(dr._name_matches_credit(
            "Vini Vici", "Armin van Buuren, Vini Vici, Alok"))

    def test_mismatch(self):
        self.assertFalse(dr._name_matches_credit(
            "McCoy Tyner", "Armin van Buuren, Vini Vici, Alok"))

    def test_empty(self):
        self.assertFalse(dr._name_matches_credit("", "Whoever"))
        self.assertFalse(dr._name_matches_credit("Whoever", ""))


class RowsForTagIdsTest(unittest.TestCase):
    def _db(self, *, by_mb=None, by_discogs=None, by_deezer=None):
        db = dr._DB.__new__(dr._DB)  # bypass __init__ (no sqlite needed)
        db.by_mb = by_mb or {}
        db.by_discogs = by_discogs or {}
        db.by_deezer = by_deezer or {}
        return db

    def test_numeric_collision_is_rejected(self):
        # 5119 maps to McCoy Tyner, but the folder is an Armin collab.
        db = self._db(by_deezer={5119: {"id": 3, "name": "McCoy Tyner"}})
        self.assertEqual(
            db.rows_for_tag_ids(["5119"], "Armin van Buuren, Vini Vici"), [])

    def test_numeric_name_match_accepted(self):
        db = self._db(by_discogs={7: {"id": 2, "name": "Vini Vici"}})
        rows = db.rows_for_tag_ids(["7"], "Armin van Buuren, Vini Vici, Alok")
        self.assertEqual([r["id"] for r in rows], [2])

    def test_mb_uuid_is_unconditional(self):
        uuid = "974781ac-0f7d-4922-a537-ac1f611ea247"
        db = self._db(by_mb={uuid: {"id": 9, "name": "Whoever"}})
        rows = db.rows_for_tag_ids([uuid], "A Totally Different Folder")
        self.assertEqual([r["id"] for r in rows], [9])


if __name__ == "__main__":
    unittest.main()
