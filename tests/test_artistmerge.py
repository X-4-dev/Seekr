"""Tests for artistmerge.py — the pure half of the artist-merge path.

No database. Everything here operates on plain dicts shaped like the rows
db.duplicate_artist_candidates() produces.
"""

from __future__ import annotations

import unittest

import artistmerge


def _row(rid, **kw):
    row = {
        "id": rid,
        "name": "Culture Shock",
        "normalized_name": "culture shock",
        "source": "musicbrainz",
        "source_artist_id": f"uuid-{rid}",
        "mb_id": f"uuid-{rid}",
        "deezer_id": None,
        "discogs_id": None,
        "monitor_mode": "all",
        "added_at": "2026-01-01T00:00:00+00:00",
        "synced_at": "2026-01-02T00:00:00+00:00",
        "album_count": 10,
        "owned_count": 1,
    }
    row.update(kw)
    return row


class ClassifyTest(unittest.TestCase):
    def test_no_shared_titles_is_unlikely(self):
        rows = [_row(1, deezer_id=5), _row(2)]
        self.assertEqual(artistmerge.classify(rows, []), "unlikely")

    def test_one_row_with_side_xrefs_is_likely(self):
        # The 61-of-73 signature: exactly one row carries Deezer/Discogs ids.
        rows = [_row(1, deezer_id=410770, discogs_id=57105), _row(2)]
        self.assertEqual(artistmerge.classify(rows, ["sequence"]), "likely")

    def test_several_rows_with_side_xrefs_is_possible(self):
        rows = [_row(1, deezer_id=1), _row(2, discogs_id=2)]
        self.assertEqual(artistmerge.classify(rows, ["sequence"]), "possible")

    def test_no_row_with_side_xrefs_is_possible(self):
        rows = [_row(1), _row(2)]
        self.assertEqual(artistmerge.classify(rows, ["sequence"]), "possible")

    def test_mb_id_alone_does_not_count_as_a_side_xref(self):
        # Nearly every row carries an mb_id, so it cannot discriminate.
        self.assertFalse(artistmerge.has_side_xrefs(_row(1, mb_id="uuid-x")))
        self.assertTrue(artistmerge.has_side_xrefs(_row(1, deezer_id=1)))
        self.assertTrue(artistmerge.has_side_xrefs(_row(1, discogs_id=1)))


class DefaultSurvivorTest(unittest.TestCase):
    def test_largest_catalogue_wins(self):
        rows = [_row(16089, album_count=19), _row(3137, album_count=89)]
        self.assertEqual(artistmerge.default_survivor(rows), 3137)

    def test_oldest_row_breaks_the_tie(self):
        # Must not depend on which twin the operator happened to click.
        rows = [_row(900, album_count=5), _row(100, album_count=5)]
        self.assertEqual(artistmerge.default_survivor(rows), 100)

    def test_side_xrefs_do_not_influence_the_tie(self):
        # The discriminating case: tied catalogue, and the row carrying the
        # Deezer id is the younger one. Under the two-level rule the older row
        # wins. A has_side_xrefs term in the key would flip this — which is the
        # regression this test exists to catch, and the reason it cannot be
        # folded into the other tie test.
        rows = [_row(100, album_count=5), _row(900, album_count=5, deezer_id=7)]
        self.assertEqual(artistmerge.default_survivor(rows), 100)


class BuildCandidatesTest(unittest.TestCase):
    def test_groups_by_normalized_name_and_sorts_likely_first(self):
        rows = [
            _row(1, normalized_name="aaa", name="Aaa"),
            _row(2, normalized_name="aaa", name="Aaa", album_count=30, deezer_id=7),
            _row(3, normalized_name="zzz", name="Zzz"),
            _row(4, normalized_name="zzz", name="Zzz"),
        ]
        shared = {"aaa": ["one"], "zzz": ["two", "three"]}
        out = artistmerge.build_candidates(rows, shared)
        self.assertEqual([c["bucket"] for c in out], ["likely", "possible"])
        self.assertEqual(out[0]["normalized_name"], "aaa")
        self.assertEqual(out[0]["default_survivor"], 2)

    def test_singleton_names_are_not_candidates(self):
        rows = [_row(1, normalized_name="solo")]
        self.assertEqual(artistmerge.build_candidates(rows, {}), [])

    def test_more_shared_titles_sorts_first_within_a_bucket(self):
        rows = [
            _row(1, normalized_name="aaa", name="Aaa", deezer_id=1),
            _row(2, normalized_name="aaa", name="Aaa"),
            _row(3, normalized_name="bbb", name="Bbb", deezer_id=2),
            _row(4, normalized_name="bbb", name="Bbb"),
        ]
        shared = {"aaa": ["x"], "bbb": ["x", "y", "z"]}
        out = artistmerge.build_candidates(rows, shared)
        self.assertEqual([c["normalized_name"] for c in out], ["bbb", "aaa"])
