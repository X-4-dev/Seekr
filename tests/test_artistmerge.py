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


def _album(aid, artist_id, title, normalized_title, owned=0, path=None):
    return {
        "id": aid,
        "artist_id": artist_id,
        "title": title,
        "normalized_title": normalized_title,
        "owned": owned,
        "path": path,
    }


class BuildPlanTest(unittest.TestCase):
    def setUp(self):
        self.survivor = _row(3137, source="deezer", source_artist_id="410770",
                             mb_id="punk-uuid", deezer_id=410770,
                             discogs_id=57105, album_count=89)
        self.victim = _row(16089, source="musicbrainz",
                           source_artist_id="dnb-uuid", mb_id="dnb-uuid",
                           album_count=19)

    def _plan(self, survivor_albums, victim_albums, keep_ids=None,
              alias_titles=None):
        return artistmerge.build_plan(
            self.survivor, [self.victim], survivor_albums,
            alias_titles or {}, victim_albums, keep_ids or {},
        )

    def test_non_colliding_albums_move(self):
        plan = self._plan(
            [_album(1, 3137, "Sequence", "sequence")],
            [_album(2, 16089, "The Vega EP", "the vega ep")],
        )
        self.assertEqual([m["album_id"] for m in plan["moves"]], [2])
        self.assertEqual(plan["collisions"], [])

    def test_colliding_title_becomes_a_collision(self):
        plan = self._plan(
            [_album(1, 3137, "Sequence", "sequence")],
            [_album(2, 16089, "Sequence", "sequence")],
        )
        self.assertEqual(plan["moves"], [])
        self.assertEqual(len(plan["collisions"]), 1)
        self.assertEqual(plan["collisions"][0]["survivor_album_id"], 1)
        self.assertEqual(plan["collisions"][0]["victim_album_id"], 2)

    def test_survivor_alias_title_also_collides(self):
        # An alias means the survivor already answers that title; the victim
        # album must fold into the album the alias points at, not land anew.
        plan = self._plan(
            [_album(1, 3137, "Sequence", "sequence")],
            [_album(2, 16089, "Sequence EP", "sequence ep")],
            alias_titles={"sequence ep": 1},
        )
        self.assertEqual(plan["moves"], [])
        self.assertEqual(plan["collisions"][0]["survivor_album_id"], 1)

    def test_two_victims_colliding_with_each_other(self):
        # The first victim album moves; the second now collides with it.
        plan = artistmerge.build_plan(
            self.survivor, [self.victim, _row(17000)], [],
            {}, [_album(2, 16089, "Run", "run"), _album(3, 17000, "Run", "run")],
            {},
        )
        self.assertEqual([m["album_id"] for m in plan["moves"]], [2])
        self.assertEqual(plan["collisions"][0]["survivor_album_id"], 2)
        self.assertEqual(plan["collisions"][0]["victim_album_id"], 3)

    def test_warns_when_the_collision_target_is_a_moved_victim_album(self):
        # The first victim's album moves and claims the title; the second then
        # collides with IT rather than with a survivor album. The warning has to
        # compare against the moved album's real owned/path — if the mover is not
        # registered as a collision target, this silently degrades to no warning.
        plan = artistmerge.build_plan(
            self.survivor, [self.victim, _row(17000)], [], {},
            [_album(2, 16089, "Run", "run", owned=1, path="/a"),
             _album(3, 17000, "Run", "run", owned=1, path="/b")],
            {},
        )
        self.assertEqual([m["album_id"] for m in plan["moves"]], [2])
        self.assertEqual(plan["collisions"][0]["survivor_album_id"], 2)
        self.assertTrue(any("/a" in w and "/b" in w for w in plan["warnings"]))

    def test_victim_albums_processed_in_stable_order(self):
        # (artist_id, id) ascending, so the previewed plan is the executed one.
        plan = artistmerge.build_plan(
            self.survivor, [self.victim, _row(17000)], [], {},
            [_album(9, 17000, "Run", "run"), _album(4, 16089, "Run", "run")],
            {},
        )
        self.assertEqual([m["album_id"] for m in plan["moves"]], [4])
        self.assertEqual(plan["collisions"][0]["victim_album_id"], 9)

    def test_ids_default_to_the_survivors(self):
        plan = self._plan([], [])
        self.assertEqual(plan["ids"]["mb_id"], "punk-uuid")
        self.assertEqual(plan["ids"]["deezer_id"], 410770)

    def test_keep_ids_override(self):
        plan = self._plan([], [], keep_ids={"mb_id": "dnb-uuid"})
        self.assertEqual(plan["ids"]["mb_id"], "dnb-uuid")
        self.assertEqual(plan["ids"]["deezer_id"], 410770)

    def test_anchor_id_unchanged_leaves_source_artist_id_alone(self):
        # Deezer-anchored survivor changing only mb_id: the anchor is untouched.
        plan = self._plan([], [], keep_ids={"mb_id": "dnb-uuid"})
        self.assertIsNone(plan["source_artist_id"])

    def test_changing_the_anchor_id_moves_source_artist_id(self):
        # An MB-anchored survivor taking a different mb_id must move its anchor,
        # or a later add_artist for the old UUID matches a row that no longer
        # claims to be that artist.
        self.survivor = _row(1, source="musicbrainz", source_artist_id="old",
                             mb_id="old")
        plan = self._plan([], [], keep_ids={"mb_id": "new"})
        self.assertEqual(plan["source_artist_id"], "new")

    def test_monitor_mode_takes_the_most_permissive(self):
        self.survivor = _row(1, monitor_mode="none")
        self.victim = _row(2, monitor_mode="selected")
        self.assertEqual(self._plan([], [])["monitor_mode"], "selected")
        self.victim = _row(2, monitor_mode="all")
        self.assertEqual(self._plan([], [])["monitor_mode"], "all")

    def test_two_distinct_owned_paths_warn_but_do_not_block(self):
        plan = self._plan(
            [_album(1, 3137, "Sequence", "sequence", owned=1, path="/a")],
            [_album(2, 16089, "Sequence", "sequence", owned=1, path="/b")],
        )
        self.assertEqual(len(plan["collisions"]), 1)
        self.assertTrue(any("/a" in w and "/b" in w for w in plan["warnings"]))

    def test_survivor_in_victims_is_refused(self):
        with self.assertRaises(ValueError):
            artistmerge.build_plan(
                self.survivor, [self.survivor], [], {}, [], {},
            )

    def test_empty_victims_is_refused(self):
        with self.assertRaises(ValueError):
            artistmerge.build_plan(self.survivor, [], [], {}, [], {})
