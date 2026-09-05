"""Tests for the loose (decoration-stripped) tier of track->album matching.

Exact `normalize_title` equality keeps every word, so a decorated top-track
title ("Imagine - Remastered 2010", "Good Luck (Feat Lisa Kekaula)") never
equals the plain title the library stores, and the song is reported as "not
matched to an album". Measured over 120 long-tail artists on 2026-08-27, that
decoration is 44 of 158 misses -- the only recoverable share.

The fallback keys BOTH sides on `_song_key`, the same fold that already groups
a source's variant spellings, and runs only for a song the exact tier missed.
It cannot invent a track the artist's catalogue does not hold, which is why
the Last.fm mis-attribution case below (58% of misses) must stay unmatched.

Covers: recovery in both directions, exact-tier precedence, the tie-break
inside the loose tier, the distinct-song guard, and the `tracks_resolved_loose`
counter that makes the effect visible.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import sync
from db import Database
import trackbridge
from matching import normalize_title


def _album_record(title, year=2000, *, release_type="Album"):
    return {
        "title": title, "year": year, "thumb": None,
        "release_type": release_type, "source": "discogs",
        "source_priority": 0, "discogs_master_id": None,
        "mb_release_group_id": None, "deezer_album_id": None,
    }


class _MatcherTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A",
            monitor_mode="all",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _add_album(self, title, tracks, **kw):
        self.db.upsert_albums(self.artist_id, [_album_record(title, **kw)])
        album = next(
            a for a in self.db.get_albums_for_artist(self.artist_id)
            if a["title"] == title
        )
        self.db.save_tracks(album["id"], [
            {"medium_number": 1, "position": i, "title": t}
            for i, t in enumerate(tracks, start=1)
        ])
        return album["id"]

    def _wanted_ids(self):
        return {
            a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
            if a["wanted"]
        }

    def _match(self, *titles):
        return sync._want_albums_containing_tracks(
            SimpleNamespace(), self.db, self.artist_id, list(titles),
        )


class LooseTierRecoveryTest(_MatcherTestCase):
    """Decoration on either side no longer costs the match."""

    def test_decorated_source_title_finds_plain_stored_track(self):
        album = self._add_album("Imagine", ["Imagine"])
        stats = self._match("Imagine - Remastered 2010")
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(stats["tracks_unmatched"], 0)
        self.assertEqual(self._wanted_ids(), {album})

    def test_plain_source_title_finds_decorated_stored_track(self):
        album = self._add_album("Debut", ["Good Luck (Feat Lisa Kekaula)"])
        stats = self._match("Good Luck")
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(self._wanted_ids(), {album})

    def test_bracketed_and_tail_decoration_both_stripped(self):
        album = self._add_album("Universal Religion", ["The Sound Of E"])
        stats = self._match(
            "The Sound Of E (ASOT 892) [Tune Of The Week] - "
            "Jorn van Deynhoven Remix",
        )
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(self._wanted_ids(), {album})

    def test_owned_album_satisfies_track_through_loose_tier(self):
        owned = self._add_album("Imagine", ["Imagine"])
        self.db.set_owned(owned, True)
        stats = self._match("Imagine - Remastered 2010")
        self.assertEqual(stats["tracks_owned"], 1)
        self.assertEqual(stats["tracks_matched"], 0)
        self.assertEqual(stats["albums_marked"], 0)
        # Counted: the song resolved only because of the loose tier, whether
        # the outcome was "owned" or "marked".
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(self._wanted_ids(), set())


class LooseTierPrecedenceTest(_MatcherTestCase):
    """The exact tier decides alone whenever it finds anything."""

    def test_exact_hit_wins_even_over_a_better_release_type(self):
        # The compilation holds the exact title; the studio album holds only
        # a decorated spelling. Mixing the tiers would let the tie-break
        # prefer the studio album -- but an exact hit is stronger evidence
        # than a stripped one, so the tiers must not merge.
        comp = self._add_album(
            "Greatest Hits", ["Hit"], year=2010, release_type="Compilation",
        )
        self._add_album("Debut", ["Hit - Remastered"], year=2000)
        stats = self._match("Hit")
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 0)
        self.assertEqual(self._wanted_ids(), {comp})

    def test_exact_match_never_counted_as_loose(self):
        self._add_album("Debut", ["Song A"])
        stats = self._match("Song A")
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 0)

    def test_loose_tier_uses_the_same_tie_break(self):
        # Nothing matches exactly, so the loose tier supplies every
        # candidate: studio over compilation, then oldest.
        self._add_album(
            "Greatest Hits", ["Hit (Single Version)"], year=2010,
            release_type="Compilation",
        )
        studio = self._add_album("Debut", ["Hit - 2004 Mix"], year=2000)
        stats = self._match("Hit")
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(stats["albums_marked"], 1)
        self.assertEqual(self._wanted_ids(), {studio})


class LooseTierRefusalTest(_MatcherTestCase):
    """What the loose tier must still refuse."""

    def test_misattributed_track_stays_unmatched(self):
        # 58% of the measured misses: Last.fm scrobbles another act's record
        # under this artist. No title rule reaches it, and marking anything
        # here would want an album that does not hold the song.
        self._add_album("Debut", ["Song A"])
        stats = self._match("Sexy Chick")
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(stats["tracks_matched"], 0)
        self.assertEqual(stats["tracks_resolved_loose"], 0)
        self.assertEqual(stats["unmatched"], ["Sexy Chick"])
        self.assertEqual(self._wanted_ids(), set())

    def test_bare_with_is_not_a_credit(self):
        # "Dancing With Myself" must not fold onto the unrelated "Dancing":
        # `with` is an ordinary English word, and _song_key deliberately
        # leaves it alone. Same trap _group_title_variants documents.
        self._add_album("Debut", ["Dancing With Myself"])
        stats = self._match("Dancing")
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 0)
        self.assertEqual(self._wanted_ids(), set())

    def test_all_bracketed_title_keeps_its_identity(self):
        # Stripping "(Nice Dream)" to nothing would fold it onto every other
        # all-bracketed title; _song_key falls back to the plain form.
        self._add_album("The Bends", ["(Nice Dream)"])
        stats = self._match("(Planet Telex)")
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(self._wanted_ids(), set())

    def test_unrelated_titles_sharing_a_tail_do_not_match(self):
        self._add_album("Debut", ["Song A - Live"])
        stats = self._match("Song B - Live")
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(self._wanted_ids(), set())


class TailRuleTest(unittest.TestCase):
    """A hyphen tail only folds when it names a KNOWN version word.

    `trackbridge._MIX_TAIL_RE` has required that since it was written ("a
    bare hyphen is not evidence of a remix, and stripping on one would mangle
    real titles"); `_SONG_VARIANT_TAIL` used to strip any tail at all. The
    disagreement was harmless while the fold only grouped a source's top-N,
    and stopped being harmless when it became the album matcher's fallback.
    """

    def test_a_version_tail_still_folds(self):
        for title, expected in [
            ("Imagine - Remastered 2010", "imagine"),
            ("Imagine - Remastered", "imagine"),
            ("Hit - Radio Edit", "hit"),
            ("Song - Jorn van Deynhoven Remix", "song"),
            ("Song - Live at the Apollo", "song"),
            ("Song - Acoustic", "song"),
            ("Song – Extended", "song"),          # en dash
        ]:
            with self.subTest(title=title):
                self.assertEqual(sync._song_key(title), expected)

    def test_a_tail_with_no_version_word_is_part_of_the_title(self):
        # Every one of these was a MEASURED fold on the real library before
        # the rule was tightened — same-artist tracks that are not the same
        # song, so folding them let a miss mark an album for the wrong track.
        for title in [
            "World 1 - Beach Area",
            "Intro - Rosalina Needs Help!",
            "Title Screen - Menus",
            "Hawaiian Roller Coaster Ride - From “Lilo & Stitch”",
            "Der Bettelstudent - 1. Teil",
            "Wolf - Man",
        ]:
            with self.subTest(title=title):
                self.assertEqual(
                    sync._song_key(title), normalize_title(title),
                    "the tail was stripped without a version word",
                )

    def test_only_the_segment_that_earned_it_is_stripped(self):
        # The version word must sit in the tail segment it strips, so a
        # numbered part keeps its number.
        self.assertEqual(sync._song_key("Song - Part 1 - Live"), "song part 1")

    def test_it_accepts_every_word_trackbridge_accepts(self):
        # The two rules share a vocabulary on purpose. A word added to
        # trackbridge's list for the Deezer search must not leave this fold
        # behind — that divergence is what this whole class is about.
        for word in trackbridge.MIX_TAIL_WORDS:
            with self.subTest(word=word):
                self.assertEqual(sync._song_key(f"Song - {word.title()}"),
                                 "song")


class TailRuleMatchingTest(_MatcherTestCase):
    """The tail rule where it now has teeth: what gets marked wanted."""

    def test_a_non_version_tail_no_longer_reaches_another_track(self):
        soundtrack = self._add_album(
            "Game OST", ["World 1", "World 1 - Beach Area"],
        )
        stats = self._match("World 1 - Underwater Ruins")
        self.assertEqual(stats["tracks_unmatched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 0)
        self.assertEqual(self._wanted_ids(), set())
        self.assertNotIn(soundtrack, self._wanted_ids())

    def test_a_version_tail_still_reaches_the_stored_song(self):
        album = self._add_album("Imagine", ["Imagine"])
        stats = self._match("Imagine - Remastered 2010")
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(self._wanted_ids(), {album})


class SongKeyHintTest(unittest.TestCase):
    """The index build skips `_song_key` for titles the hint misses.

    A false negative there would silently stop folding a whole class of
    titles — the album match would quietly fall back to exact-only for them
    and nothing downstream could tell. This is the check that keeps the
    cheap pre-check the union of the folds it stands in for.
    """

    def test_song_key_hint_covers_every_fold(self):
        titles = [
            "Imagine - Remastered 2010",
            "Imagine – Remastered 2010",          # en dash
            "Good Luck (Feat Lisa Kekaula)",
            "Good Luck feat. Lisa Kekaula",
            "Good Luck ft Lisa Kekaula",
            "Good Luck featuring Lisa Kekaula",
            "The Sound Of E [Tune Of The Week]",
            "The Sound Of E (ASOT 892) [Tune Of The Week] - Remix",
            "(Nice Dream)",
            "Song A",
            "Dancing With Myself",
            "4:00 AM",
            "Café del Mar",
            "Alpha & Omega",
            "",
        ]
        for title in titles:
            with self.subTest(title=title):
                folds = sync._song_key(title) != normalize_title(title)
                if folds:
                    self.assertIsNotNone(
                        sync._SONG_VARIANT_HINT.search(title),
                        "the hint misses a title _song_key actually folds",
                    )

    def test_hint_miss_means_the_two_folds_agree(self):
        # The reuse the index build depends on, stated directly.
        for title in ["Song A", "Dancing With Myself", "Café del Mar",
                      "Alpha & Omega", "4:00 AM", "Wolf Man"]:
            with self.subTest(title=title):
                self.assertIsNone(sync._SONG_VARIANT_HINT.search(title))
                self.assertEqual(
                    sync._song_key(title), normalize_title(title),
                )


class LooseTierGroupedTest(_MatcherTestCase):
    """The popular scope's grouped entry point carries the same ladder."""

    def _match_groups(self, *groups):
        return sync._want_albums_containing_track_groups(
            SimpleNamespace(), self.db, self.artist_id, [list(g) for g in groups],
        )

    def test_group_falls_back_to_loose_only_when_every_spelling_misses(self):
        exact = self._add_album("Debut", ["Hit"], year=2000)
        self._add_album("Rarities", ["Hit - Radio Edit"], year=2010,
                        release_type="Compilation")
        stats = self._match_groups(["Hit - Radio Edit", "Hit"])
        # The second spelling matches exactly, so the loose tier never runs
        # and the compilation is not a candidate.
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 0)
        self.assertEqual(self._wanted_ids(), {exact})

    def test_one_song_counted_once_when_recovered_loosely(self):
        album = self._add_album("Debut", ["Hit"])
        stats = self._match_groups(["Hit - Radio Edit", "Hit (Live)"])
        self.assertEqual(stats["tracks_matched"], 1)
        self.assertEqual(stats["tracks_resolved_loose"], 1)
        self.assertEqual(stats["albums_marked"], 1)
        self.assertEqual(self._wanted_ids(), {album})


if __name__ == "__main__":
    unittest.main()
