"""Tests for variant collapsing in the 'popular releases only' scope.

Last.fm's top-N routinely holds several spellings of ONE song — Ultra Shock's
whole top-10 is "The Sound Of E" ten ways — and counting each spelling
separately both wastes the top-N budget and reports one missing song as many.

Covers:
  - _song_key: the canonical key that folds "(feat. X)", "(Mixed)" and
    " - Remastered 2010" onto the bare song, without folding distinct songs
    together.
  - _group_title_variants: rank-ordered grouping, capped at N *songs*.
  - want_popular_for_artist end-to-end: one song counts once, any spelling
    may carry the match, and the freed slots are refilled from deeper in the
    over-fetched list.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import sync
from db import Database
from sources import RemoteTopTrack


def _tracks(*titles):
    return [RemoteTopTrack(title=t, rank=i + 1)
            for i, t in enumerate(titles)]


class _FakeLastfm:
    def __init__(self, by_key=None):
        self._by_key = by_key or {}
        self.calls = []

    def top_tracks(self, *, mbid=None, name=None, limit=10):
        self.calls.append({"mbid": mbid, "name": name, "limit": limit})
        key = f"mbid:{mbid}" if mbid else f"name:{name}"
        return self._by_key.get(key, [])[:limit]


class _FakeDeezer:
    def __init__(self, tracks=None):
        self._tracks = tracks or []
        self.calls = []

    def top_tracks(self, deezer_artist_id, limit=10):
        self.calls.append({"id": deezer_artist_id, "limit": limit})
        return self._tracks


class SongKeyTest(unittest.TestCase):
    def test_parenthetical_feature_folds_onto_bare_title(self):
        self.assertEqual(
            sync._song_key("Good Luck (Feat Lisa Kekaula)"),
            sync._song_key("Good Luck"),
        )

    def test_version_tail_after_dash_folds_onto_bare_title(self):
        self.assertEqual(
            sync._song_key("Imagine - Remastered 2010"),
            sync._song_key("Imagine"),
        )

    def test_bracketed_and_dash_tail_fold_together(self):
        self.assertEqual(
            sync._song_key(
                "The Sound Of E (ASOT 892) [Tune Of The Week] - "
                "Jorn van Deynhoven Remix"),
            sync._song_key("The Sound of E"),
        )

    def test_distinct_songs_do_not_fold(self):
        self.assertNotEqual(
            sync._song_key("Clint Eastwood"), sync._song_key("Dirty Harry"),
        )

    def test_with_inside_a_title_is_not_a_credit(self):
        # "with" is an ordinary English word. Only a BRACKETED "(with X)" is
        # a credit; treating a bare one as a credit folds "Dancing With
        # Myself" onto the unrelated song "Dancing" and loses one of them.
        self.assertNotEqual(
            sync._song_key("Dancing With Myself"), sync._song_key("Dancing"),
        )
        self.assertNotEqual(
            sync._song_key("Sleeping With the Enemy"),
            sync._song_key("Sleeping"),
        )

    def test_bracketed_with_credit_still_folds(self):
        self.assertEqual(
            sync._song_key("Cave (with Tove Lo)"), sync._song_key("Cave"),
        )

    def test_feat_without_brackets_still_folds(self):
        self.assertEqual(
            sync._song_key("Some Girl feat. Steve Lacy"),
            sync._song_key("Some Girl"),
        )

    def test_title_that_is_entirely_parenthetical_keeps_its_identity(self):
        # Stripping everything would collapse this onto every other
        # all-parenthetical title, so the bare title has to survive.
        self.assertTrue(sync._song_key("(Nice Dream)"))
        self.assertNotEqual(
            sync._song_key("(Nice Dream)"), sync._song_key("(Anyone Else)"),
        )


class GroupTitleVariantsTest(unittest.TestCase):
    def test_variants_collapse_into_one_group_in_rank_order(self):
        groups = sync._group_title_variants(
            ["Hit - Radio Edit", "Other", "Hit", "Hit (Live)"], 10,
        )
        self.assertEqual(
            groups, [["Hit - Radio Edit", "Hit", "Hit (Live)"], ["Other"]],
        )

    def test_caps_at_n_songs_not_n_titles(self):
        # Four titles, two songs: a cap of 2 keeps both songs whole.
        groups = sync._group_title_variants(
            ["A", "A (Live)", "B", "B - Remastered"], 2,
        )
        self.assertEqual(groups, [["A", "A (Live)"], ["B", "B - Remastered"]])

    def test_cap_drops_the_least_popular_songs(self):
        groups = sync._group_title_variants(["A", "B", "C"], 2)
        self.assertEqual(groups, [["A"], ["B"]])

    def test_blank_titles_are_dropped(self):
        self.assertEqual(sync._group_title_variants(["", "   ", "A"], 5),
                         [["A"]])


def _album_record(title, year=2000, *, release_type="Album"):
    return {
        "title": title, "year": year, "thumb": None,
        "release_type": release_type, "source": "discogs",
        "source_priority": 0, "discogs_master_id": None,
        "mb_release_group_id": None, "deezer_album_id": None,
    }


class WantPopularVariantTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="u1", name="A",
            mb_id="u1", monitor_mode="all",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _add_album(self, title, tracks, **kw):
        self.db.upsert_albums(self.artist_id, [_album_record(title, **kw)])
        album = next(a for a in self.db.get_albums_for_artist(self.artist_id)
                     if a["title"] == title)
        self.db.save_tracks(album["id"], [
            {"medium_number": 1, "position": i, "title": t}
            for i, t in enumerate(tracks, start=1)
        ])
        return album["id"]

    def _wanted_ids(self):
        return {a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                if a["wanted"]}

    def _sources(self, tracks):
        return SimpleNamespace(
            lastfm=_FakeLastfm({"mbid:u1": tracks}), deezer=_FakeDeezer(),
        )

    def test_one_song_spelled_many_ways_counts_once(self):
        # None of the spellings is in the library: the song must be reported
        # as ONE unmatched track, not four.
        self._add_album("Debut", ["Something Else"])
        stats = sync.want_popular_for_artist(
            self._sources(_tracks(
                "The Sound Of E - Energy Mix",
                "The Sound Of E (Mixed) - Jorn van Deynhoven Remix",
                "The Sound of E",
                "The Sound Of E - A*S*Y*S Remix",
            )),
            self.db, self.artist_id, top_n=4,
        )
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(stats["unmatched"], ["The Sound Of E - Energy Mix"])
        self.assertEqual(stats["top_tracks_found"], 1)

    def test_any_spelling_may_carry_the_match(self):
        # The top-ranked spelling is decorated and matches nothing; a
        # lower-ranked spelling of the SAME song is the one the library holds.
        debut = self._add_album("Debut", ["The Sound of E"])
        stats = sync.want_popular_for_artist(
            self._sources(_tracks(
                "The Sound Of E - Jorn Van Deynhoven Remix",
                "The Sound of E",
            )),
            self.db, self.artist_id, top_n=2,
        )
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_unmatched"], 0)
        self.assertEqual(self._wanted_ids(), {debut})

    def test_owned_via_a_variant_spelling_marks_nothing(self):
        owned = self._add_album("Debut", ["The Sound of E"])
        self.db.set_owned(owned, True)
        stats = sync.want_popular_for_artist(
            self._sources(_tracks(
                "The Sound Of E - Energy Mix", "The Sound of E",
            )),
            self.db, self.artist_id, top_n=2,
        )
        self.assertEqual(stats["tracks_owned"], 1)
        self.assertEqual(stats["albums_marked"], 0)
        self.assertEqual(self._wanted_ids(), set())

    def test_collapsed_slots_are_refilled_from_deeper_in_the_list(self):
        # Two songs' worth of budget, but the first three titles are one
        # song. Over-fetching must reach the real second song.
        first = self._add_album("Debut", ["Hit"], year=2000)
        second = self._add_album("Second", ["Deep Cut"], year=2004)
        stats = sync.want_popular_for_artist(
            self._sources(_tracks(
                "Hit", "Hit - Radio Edit", "Hit (Live)", "Deep Cut",
            )),
            self.db, self.artist_id, top_n=2,
        )
        self.assertEqual(stats["top_tracks_found"], 2)
        self.assertEqual(stats["tracks_matched"], 2)
        self.assertEqual(self._wanted_ids(), {first, second})

    def test_overfetches_beyond_the_requested_song_count(self):
        self._add_album("Debut", ["Hit"])
        lastfm = _FakeLastfm({"mbid:u1": _tracks("Hit")})
        sources = SimpleNamespace(lastfm=lastfm, deezer=_FakeDeezer())
        sync.want_popular_for_artist(sources, self.db, self.artist_id,
                                     top_n=10)
        self.assertGreater(lastfm.calls[0]["limit"], 10)

    def test_best_album_chosen_across_every_spelling(self):
        # The decorated spelling lives only on a compilation; the bare one is
        # on the studio album. Grouping must prefer the studio release.
        studio = self._add_album("Debut", ["Hit"], year=2000)
        self._add_album("Rarities", ["Hit - Radio Edit"], year=2010,
                        release_type="Compilation")
        sync.want_popular_for_artist(
            self._sources(_tracks("Hit - Radio Edit", "Hit")),
            self.db, self.artist_id, top_n=2,
        )
        self.assertEqual(self._wanted_ids(), {studio})


class FlatMatcherUnchangedTest(unittest.TestCase):
    """The Spotify tracks mode counts every playlist entry separately — the
    grouping must NOT leak into the shared flat matcher."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="u1", name="A",
            mb_id="u1", monitor_mode="all",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_variant_spellings_still_count_separately(self):
        self.db.upsert_albums(self.artist_id, [_album_record("Debut")])
        album = self.db.get_albums_for_artist(self.artist_id)[0]
        self.db.save_tracks(album["id"], [
            {"medium_number": 1, "position": 1, "title": "Other"},
        ])
        stats = sync._want_albums_containing_tracks(
            SimpleNamespace(lastfm=_FakeLastfm(), deezer=_FakeDeezer()),
            self.db, self.artist_id,
            ["Hit", "Hit - Radio Edit"],
        )
        self.assertEqual(stats["tracks_unmatched"], 2)


if __name__ == "__main__":
    unittest.main()
