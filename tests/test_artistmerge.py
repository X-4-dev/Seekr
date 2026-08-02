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


class ReleaseDepthTest(unittest.TestCase):
    def test_identical_tracklists_agree_at_their_size(self):
        t = {"one", "two", "three", "four"}
        self.assertEqual(artistmerge.release_depth(t, set(t)), 4)

    def test_depth_is_the_smaller_tracklist(self):
        # A deluxe edition of the same record is still the same record, so the
        # containment is measured against the shorter side.
        deluxe = {"one", "two", "three", "bonus"}
        plain = {"one", "two", "three"}
        self.assertEqual(artistmerge.release_depth(deluxe, plain), 3)

    def test_different_records_sharing_a_title_do_not_agree(self):
        self.assertIsNone(
            artistmerge.release_depth({"a", "b", "c"}, {"x", "y", "z"}))

    def test_a_missing_tracklist_is_not_agreement(self):
        # Absence of evidence: 1.4% of albums in these groups have no tracks,
        # and treating that as a match would confirm every title collision.
        self.assertIsNone(artistmerge.release_depth(set(), {"a"}))


class OverlapConfirmedTest(unittest.TestCase):
    def test_one_deep_agreement_is_proof(self):
        self.assertTrue(artistmerge.overlap_confirmed([5]))

    def test_one_shallow_agreement_is_not(self):
        # Two different artists can each have a single whose only track shares
        # the release title. One such match proves nothing.
        self.assertFalse(artistmerge.overlap_confirmed([1]))

    def test_enough_shallow_agreements_are_proof(self):
        # Videoclub: nine one-track singles matching track-for-track, same
        # years. The per-pair MIN_TRACKS rule discarded every one of them and
        # the group fell through as "no overlap" — which is how the library's
        # clearest duplicate stayed invisible. The reasoning behind the rule is
        # about ONE match; it does not survive being applied nine times.
        self.assertTrue(artistmerge.overlap_confirmed([1] * 9))

    def test_the_shallow_threshold_is_three(self):
        self.assertFalse(artistmerge.overlap_confirmed([1, 1]))
        self.assertTrue(artistmerge.overlap_confirmed([1, 1, 1]))

    def test_no_agreements_is_not_proof(self):
        self.assertFalse(artistmerge.overlap_confirmed([]))


class ClassifyTest(unittest.TestCase):
    """The rule is INVERTED from what shipped.

    Overlap between two same-named rows is the signature of contamination —
    one row absorbed part of the other's catalogue through a cross-reference
    id resolved by name — so it is evidence AGAINST merging. The shipped rule
    read it as evidence for, and promoted 60 groups to a pre-ticked two-click
    merge. A genuine duplicate has NO overlap, because two rows for one artist
    divide a catalogue rather than duplicate it.
    """

    def test_confirmed_overlap_is_contamination(self):
        self.assertEqual(
            artistmerge.classify(["sequence"], [5]), "contaminated")

    def test_colliding_titles_that_are_different_records_are_distinct(self):
        self.assertEqual(artistmerge.classify(["sequence"], []), "distinct")

    def test_disjoint_catalogues_are_undetermined(self):
        # Where the genuine duplicates live (OGUZ), alongside the namesakes.
        # Only the MusicBrainz identity check in the preview can tell them
        # apart, so the page must not claim to know.
        self.assertEqual(artistmerge.classify([], []), "undetermined")

    def test_a_lone_shallow_agreement_does_not_reach_contamination(self):
        self.assertEqual(artistmerge.classify(["sequence"], [1]), "distinct")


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
    def test_groups_by_normalized_name_and_sorts_contamination_first(self):
        rows = [
            _row(1, normalized_name="aaa", name="Aaa"),
            _row(2, normalized_name="aaa", name="Aaa", album_count=30, deezer_id=7),
            _row(3, normalized_name="zzz", name="Zzz"),
            _row(4, normalized_name="zzz", name="Zzz"),
        ]
        shared = {"aaa": ["one"], "zzz": ["two", "three"]}
        depths = {"aaa": [7], "zzz": []}
        out = artistmerge.build_candidates(rows, shared, depths)
        self.assertEqual([c["bucket"] for c in out], ["contaminated", "distinct"])
        self.assertEqual(out[0]["normalized_name"], "aaa")
        self.assertEqual(out[0]["default_survivor"], 2)

    def test_singleton_names_are_not_candidates(self):
        rows = [_row(1, normalized_name="solo")]
        self.assertEqual(artistmerge.build_candidates(rows, {}, {}), [])

    def test_more_shared_titles_sorts_first_within_a_bucket(self):
        rows = [
            _row(1, normalized_name="aaa", name="Aaa", deezer_id=1),
            _row(2, normalized_name="aaa", name="Aaa"),
            _row(3, normalized_name="bbb", name="Bbb", deezer_id=2),
            _row(4, normalized_name="bbb", name="Bbb"),
        ]
        shared = {"aaa": ["x"], "bbb": ["x", "y", "z"]}
        depths = {"aaa": [4], "bbb": [4, 4, 4]}
        out = artistmerge.build_candidates(rows, shared, depths)
        self.assertEqual([c["normalized_name"] for c in out], ["bbb", "aaa"])

    def test_undetermined_outranks_distinct(self):
        # A merge, if there is one, lives in `undetermined` — disjoint
        # catalogues. `distinct` is the bucket that says "leave these alone",
        # so it must not sit above the one the operator has work in.
        rows = [
            _row(1, normalized_name="aaa", name="Aaa"),
            _row(2, normalized_name="aaa", name="Aaa"),
            _row(3, normalized_name="zzz", name="Zzz"),
            _row(4, normalized_name="zzz", name="Zzz"),
        ]
        out = artistmerge.build_candidates(
            rows, {"aaa": ["x"], "zzz": []}, {"aaa": [], "zzz": []})
        self.assertEqual([c["bucket"] for c in out],
                         ["undetermined", "distinct"])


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
