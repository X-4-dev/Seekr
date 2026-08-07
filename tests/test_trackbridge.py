"""Pure rules for the track->ISRC bridge (A4b).

The bridge turns a named track into a global identifier, which is what keeps
the residue off an operator queue. These are its countable decisions --
no scores, no rankings, no probabilities (spec section 0.5 rule 4).
"""

from __future__ import annotations

import unittest

import trackbridge


class DurationGateTest(unittest.TestCase):
    def test_accepts_within_tolerance(self):
        self.assertTrue(trackbridge.accept_candidate(320, 322))
        self.assertTrue(trackbridge.accept_candidate(320, 317))
        self.assertTrue(trackbridge.accept_candidate(320, 320))

    def test_rejects_outside_tolerance(self):
        self.assertFalse(trackbridge.accept_candidate(320, 330))
        self.assertFalse(trackbridge.accept_candidate(320, 310))

    def test_boundary_is_inclusive(self):
        t = trackbridge.BRIDGE_DURATION_TOLERANCE_S
        self.assertTrue(trackbridge.accept_candidate(320, 320 + t))
        self.assertTrue(trackbridge.accept_candidate(320, 320 - t))
        self.assertFalse(trackbridge.accept_candidate(320, 320 + t + 1))

    def test_missing_duration_never_accepts(self):
        """Duration is the guard. Without it there is no countable threshold
        left and the decision would become a name judgement."""
        self.assertFalse(trackbridge.accept_candidate(None, 320))
        self.assertFalse(trackbridge.accept_candidate(320, None))
        self.assertFalse(trackbridge.accept_candidate(None, None))
        self.assertFalse(trackbridge.accept_candidate(320, 0))
        self.assertFalse(trackbridge.accept_candidate(0, 320))

    def test_tolerance_is_overridable_for_the_p03_sweep(self):
        self.assertTrue(trackbridge.accept_candidate(320, 328, tolerance=10))
        self.assertFalse(trackbridge.accept_candidate(320, 328, tolerance=1))

    def test_tolerance_is_a_named_constant(self):
        self.assertIsInstance(trackbridge.BRIDGE_DURATION_TOLERANCE_S, int)

    def test_tolerance_is_the_one_P0_3_DERIVED(self):
        """Pinned to the sweep, not to a preference.

        P0.3's second half swept 1/2/3/5/10s over the same 120 ground-truth
        tracks C29/C30 were measured on. Precision held at 100% across the
        whole range, so the rule's second clause decided it: prefer reach
        where precision does not fall. Reach saturates at 5s (90.8%, against
        89.2% at the old 3s) and 10s buys no further reach while losing
        exact-ISRC recovery. 5 is the tightest point at maximum reach.

        Changing this means re-running
        `tools/probe_p03_bridge_tolerance.py`, not editing this line.
        """
        self.assertEqual(trackbridge.BRIDGE_DURATION_TOLERANCE_S, 5)

    def test_junk_durations_do_not_raise(self):
        self.assertFalse(trackbridge.accept_candidate("abc", 320))
        self.assertFalse(trackbridge.accept_candidate(320, "abc"))


class TitleNormalisationTest(unittest.TestCase):
    def test_strips_remix_and_edit_suffixes(self):
        """The measured failure mode on a real playlist: nearly every miss
        was a remix or edit tail defeating the search."""
        for raw, want in (
            ("Do I Do - Extended Mix", "Do I Do"),
            ("Confusion - Pump Panel Reconstruction Mix", "Confusion"),
            ("Defiant Order - Orignal Mix", "Defiant Order"),
            ("Blue Monday - 2016 Remaster", "Blue Monday"),
            ("Windowlicker - Radio Edit", "Windowlicker"),
            ("Sueno Latino - Original Version", "Sueno Latino"),
        ):
            self.assertEqual(trackbridge.normalize_query_title(raw), want, raw)

    def test_leaves_a_hyphen_that_is_part_of_the_title(self):
        """Only the known tail words trigger the strip, so a hyphen that is
        genuinely part of a title survives."""
        for title in ("Wolf - Man", "Sunday - Monday", "A - B"):
            self.assertEqual(trackbridge.normalize_query_title(title), title)

    def test_a_title_that_is_only_a_tail_is_not_emptied(self):
        """Stripping to nothing would search for an empty string."""
        self.assertEqual(trackbridge.normalize_query_title("Mix"), "Mix")

    def test_empty_input(self):
        self.assertEqual(trackbridge.normalize_query_title(""), "")
        self.assertEqual(trackbridge.normalize_query_title(None), "")

    def test_variants_try_the_full_title_first(self):
        variants = trackbridge.title_variants("Do I Do - Extended Mix")
        self.assertEqual(variants[0], "Do I Do - Extended Mix")
        self.assertIn("Do I Do", variants)

    def test_variants_are_deduplicated(self):
        variants = trackbridge.title_variants("Windowlicker")
        self.assertEqual(variants, ["Windowlicker"])
        self.assertEqual(len(variants), len(set(variants)))

    def test_variants_of_nothing_is_empty(self):
        self.assertEqual(trackbridge.title_variants(""), [])


class VariousArtistsTest(unittest.TestCase):
    def test_recognises_va_credits(self):
        """Spec 5.8 trap 1: a compilation resolves to 'Various Artists' or an
        arbitrary contributor, so it must never be searched by artist."""
        for name in ("Various Artists", "various artists", "VA", "Various",
                     "  V.A.  "):
            self.assertTrue(trackbridge.is_various_artists(name), name)

    def test_a_real_artist_is_not_va(self):
        for name in ("Variety Lab", "The Various Sea", "Daft Punk", "Vansire"):
            self.assertFalse(trackbridge.is_various_artists(name), name)

    def test_empty_is_not_va(self):
        self.assertFalse(trackbridge.is_various_artists(""))
        self.assertFalse(trackbridge.is_various_artists(None))


class UsableTrackTest(unittest.TestCase):
    """What the bridge will even attempt. A track with no duration cannot
    pass the gate, so searching for it spends a request to learn nothing."""

    def test_a_track_needs_a_title_an_artist_and_a_duration(self):
        self.assertTrue(trackbridge.is_usable_track(
            {"title": "T", "artist": "A", "duration_s": 200}))

    def test_rejects_missing_pieces(self):
        for track in (
            {"title": "", "artist": "A", "duration_s": 200},
            {"title": "T", "artist": "", "duration_s": 200},
            {"title": "T", "artist": "A", "duration_s": None},
            {"title": "T", "artist": "A", "duration_s": 0},
            {},
        ):
            self.assertFalse(trackbridge.is_usable_track(track), track)

    def test_rejects_a_various_artists_credit(self):
        self.assertFalse(trackbridge.is_usable_track(
            {"title": "T", "artist": "Various Artists", "duration_s": 200}))


class _FakeDeezer:
    def __init__(self, hits=None, track=None, raises=None,
                 unfielded_hits=None):
        self._hits, self._track, self._raises = hits or [], track, raises
        self._unfielded = unfielded_hits
        self.searches = []

    def search_track(self, title, artist, limit=10, *, fielded=True):
        self.searches.append((title, artist, fielded))
        if self._raises:
            raise self._raises
        if not fielded:
            return self._unfielded or []
        return self._hits

    def get_track(self, track_id):
        return self._track


class _FakeMb:
    def __init__(self, credited=None, raises=None):
        self._credited, self._raises = credited, raises

    def release_by_isrc(self, isrc):
        if self._raises:
            raise self._raises
        return self._credited


class _Sources:
    def __init__(self, deezer, musicbrainz):
        self.deezer, self.musicbrainz = deezer, musicbrainz


class SpotifyRouteTest(unittest.TestCase):
    """Route A: spotify artist id -> MBID via MusicBrainz url relationships.

    The return-shape assertions are the point. artist_by_url answers
    {"artist_id", "artist_name"}, and reading "id" instead returned None for
    every artist MusicBrainz DOES link -- indistinguishable from "no editor
    linked this one", and caught only by driving it against the live API.
    """

    class _Mb:
        def __init__(self, result=None, raises=None):
            self.result, self.raises, self.urls = result, raises, []

        def artist_by_url(self, url):
            self.urls.append(url)
            if self.raises:
                raise self.raises
            return self.result

    def test_reads_artist_id_not_id(self):
        import sync
        mb = self._Mb(result={"artist_id": "056e4f3e", "artist_name": "Daft"})
        got = sync._mb_artist_from_spotify_id(
            _Sources(None, mb), "4tZwfgrHOc3mvqYlEYSvVi")
        self.assertEqual(got, "056e4f3e")

    def test_builds_the_open_spotify_url(self):
        import sync
        mb = self._Mb(result=None)
        sync._mb_artist_from_spotify_id(_Sources(None, mb), "abc123")
        self.assertEqual(mb.urls,
                         ["https://open.spotify.com/artist/abc123"])

    def test_unlinked_is_none(self):
        import sync
        self.assertIsNone(sync._mb_artist_from_spotify_id(
            _Sources(None, self._Mb(result=None)), "abc123"))

    def test_blank_id_asks_nothing(self):
        import sync
        mb = self._Mb()
        self.assertIsNone(sync._mb_artist_from_spotify_id(_Sources(None, mb), ""))
        self.assertEqual(mb.urls, [])

    def test_an_outage_propagates(self):
        import sync
        from sources import SourceUnavailable
        with self.assertRaises(SourceUnavailable):
            sync._mb_artist_from_spotify_id(
                _Sources(None, self._Mb(raises=SourceUnavailable("down"))),
                "abc123")


class BridgeIOTest(unittest.TestCase):
    """sync.bridge_artist_from_tracks -- the IO half. The pure rules are
    above; this is about what it asks and what it refuses to conclude."""

    TRACK = {"title": "One More Time", "artist": "Daft Punk",
             "duration_s": 320}

    def test_resolves_through_isrc_to_a_musicbrainz_artist(self):
        import sync
        dz = _FakeDeezer(hits=[{"track_id": 7, "duration": 321,
                                "isrc": "GBDUW0000059", "artist_id": 27}])
        mb = _FakeMb(credited={"artist_id": "mb-daft"})
        got = sync.bridge_artist_from_tracks(_Sources(dz, mb), [self.TRACK])
        self.assertEqual(got, ("musicbrainz", "mb-daft"))

    def test_falls_back_to_the_deezer_artist_when_mb_has_no_isrc(self):
        import sync
        dz = _FakeDeezer(hits=[{"track_id": 7, "duration": 321,
                                "isrc": "X", "artist_id": 27}])
        got = sync.bridge_artist_from_tracks(
            _Sources(dz, _FakeMb(credited=None)), [self.TRACK])
        self.assertEqual(got, ("deezer", "27"))

    def test_a_duration_mismatch_is_refused(self):
        """The gate is the whole point: a same-titled track by another act
        must not resolve just because the title matched."""
        import sync
        dz = _FakeDeezer(hits=[{"track_id": 7, "duration": 401,
                                "isrc": "GBDUW0000059"}])
        got = sync.bridge_artist_from_tracks(
            _Sources(dz, _FakeMb(credited={"artist_id": "mb-x"})),
            [self.TRACK])
        self.assertIsNone(got)

    def test_retries_with_the_stripped_title(self):
        """The measured failure mode -- a remix tail defeating the search."""
        import sync
        dz = _FakeDeezer(hits=[], track=None)
        sync.bridge_artist_from_tracks(_Sources(dz, _FakeMb()), [{
            "title": "Do I Do - Extended Mix", "artist": "A",
            "duration_s": 200}])
        self.assertEqual([t for t, _, _ in dz.searches],
                         ["Do I Do - Extended Mix", "Do I Do - Extended Mix",
                          "Do I Do", "Do I Do"])

    def test_various_artists_is_never_searched(self):
        import sync
        dz = _FakeDeezer()
        got = sync.bridge_artist_from_tracks(_Sources(dz, _FakeMb()), [{
            "title": "T", "artist": "Various Artists", "duration_s": 200}])
        self.assertIsNone(got)
        self.assertEqual(dz.searches, [])

    def test_a_track_with_no_duration_is_never_searched(self):
        import sync
        dz = _FakeDeezer()
        got = sync.bridge_artist_from_tracks(_Sources(dz, _FakeMb()), [{
            "title": "T", "artist": "A", "duration_s": None}])
        self.assertIsNone(got)
        self.assertEqual(dz.searches, [])

    def test_tries_every_track_until_one_resolves(self):
        """Reach compounds per artist: one resolving track settles it, so the
        per-track rates are a floor on the per-artist rate."""
        import sync
        dz = _FakeDeezer(hits=[{"track_id": 7, "duration": 999}], track=None)
        sync.bridge_artist_from_tracks(_Sources(dz, _FakeMb()), [
            {"title": "A", "artist": "X", "duration_s": 100},
            {"title": "B", "artist": "X", "duration_s": 200},
        ])
        # Two searches, not four: the fielded query returned hits, so the
        # unfielded fallback short-circuits and is never spent.
        self.assertEqual([t for t, _, _ in dz.searches], ["A", "B"])

    def test_an_outage_propagates_rather_than_reading_as_absence(self):
        """The most dangerous confusion in this phase: an outage read as
        'cannot be placed' turns a transient 503 into a dropped artist."""
        import sync
        from sources import SourceUnavailable
        dz = _FakeDeezer(raises=SourceUnavailable("deezer down"))
        with self.assertRaises(SourceUnavailable):
            sync.bridge_artist_from_tracks(
                _Sources(dz, _FakeMb()), [self.TRACK])

    def test_falls_back_to_an_unfielded_search(self):
        """Deezer's fielded syntax answers ZERO for tracks it plainly has --
        measured live on Daft Punk's One More Time, which the unfielded form
        returns first with the right duration. Treating the fielded miss as
        "not on Deezer" would have silently halved the bridge's reach."""
        import sync
        dz = _FakeDeezer(hits=[],
                         unfielded_hits=[{"track_id": 7, "duration": 320,
                                          "isrc": "GBDUW0000059"}])
        got = sync.bridge_artist_from_tracks(
            _Sources(dz, _FakeMb(credited={"artist_id": "mb-daft"})),
            [self.TRACK])
        self.assertEqual(got, ("musicbrainz", "mb-daft"))
        self.assertEqual([f for _, _, f in dz.searches], [True, False])

    def test_no_tracks_is_simply_unresolved(self):
        import sync
        self.assertIsNone(sync.bridge_artist_from_tracks(
            _Sources(_FakeDeezer(), _FakeMb()), []))


if __name__ == "__main__":
    unittest.main()
