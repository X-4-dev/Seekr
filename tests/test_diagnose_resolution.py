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


if __name__ == "__main__":
    unittest.main()
