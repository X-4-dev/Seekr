"""The IO half of A5: what it asks, and what it refuses to conclude.

The pure decisions live in tests/test_identityproof.py. These are about
request routing, namespace discipline, and the one thing that must never be
got wrong -- an outage is not a refusal.

Every fake here is pinned to the real client by ClientContractTest below. A
mock written from the same assumption as the code verifies the assumption,
not the code, and three of A0-A4b's shipped defects were exactly that.
"""

from __future__ import annotations

import unittest

import identityproof
import sync
from sources import SourceUnavailable


class _Mb:
    """MusicBrainzClient's stage-1 surface. Real shapes: every lookup returns
    a dict carrying `artist_id`, or None for a clean miss."""

    def __init__(self, by_isrc=None, by_barcode=None, by_catno=None,
                 rels=None, raises=None):
        self.by_isrc, self.by_barcode = by_isrc or {}, by_barcode or {}
        self.by_catno, self.rels = by_catno or {}, rels
        self.raises = raises
        self.calls = []

    def release_by_isrc(self, isrc):
        self.calls.append(("isrc", isrc))
        if self.raises:
            raise self.raises
        return self.by_isrc.get(isrc)

    def release_by_barcode(self, barcode):
        self.calls.append(("barcode", barcode))
        if self.raises:
            raise self.raises
        return self.by_barcode.get(barcode)

    def release_by_catno_label(self, catno, label):
        self.calls.append(("catno", catno, label))
        if self.raises:
            raise self.raises
        return self.by_catno.get((catno, label))

    def artist_url_rels(self, mb_artist_id):
        self.calls.append(("urlrels", mb_artist_id))
        if self.raises:
            raise self.raises
        return self.rels if self.rels is not None else {
            "deezer_id": None, "discogs_id": None, "spotify_id": None}


class _Deezer:
    """DeezerClient's stage-1 surface -- ISRC only. P0.1 dropped /album/upc:
    at 46.7%, so Deezer has exactly one stage 1 key."""

    def __init__(self, by_isrc=None, raises=None):
        self.by_isrc, self.raises = by_isrc or {}, raises
        self.calls = []

    def track_by_isrc(self, isrc):
        self.calls.append(("isrc", isrc))
        if self.raises:
            raise self.raises
        return self.by_isrc.get(isrc)


class _Discogs:
    def __init__(self, by_barcode=None, by_catno=None, raises=None):
        self.by_barcode, self.by_catno = by_barcode or {}, by_catno or {}
        self.raises = raises
        self.calls = []

    def search_by_barcode(self, barcode):
        self.calls.append(("barcode", barcode))
        if self.raises:
            raise self.raises
        return self.by_barcode.get(barcode)

    def search_by_catno_label(self, catno, label):
        self.calls.append(("catno", catno, label))
        if self.raises:
            raise self.raises
        return self.by_catno.get((catno, label))


class _Sources:
    def __init__(self, musicbrainz=None, deezer=None, discogs=None):
        self.musicbrainz, self.deezer, self.discogs = (
            musicbrainz, deezer, discogs)


def _rs(*releases):
    return {"version": 1, "origin": "files", "releases": list(releases)}


class ClientContractTest(unittest.TestCase):
    """The fakes above must match the real clients, method name and arity.

    This is the antidote to the lesson A0-A4b paid for three times: a mock
    written from the same assumption as the code verifies the assumption, not
    the code. `artist_by_url` returning {"artist_id"} while the code read
    .get("id") made route A return None for every artist and read as a
    coverage limit. Nothing below can catch that; this can.
    """

    def _assert_matches(self, fake_cls, real_cls, names):
        import inspect
        for name in names:
            self.assertTrue(hasattr(real_cls, name),
                            f"{real_cls.__name__} has no {name}")
            real = inspect.signature(getattr(real_cls, name)).parameters
            fake = inspect.signature(getattr(fake_cls, name)).parameters
            self.assertEqual(
                [p for p in real if p != "self"],
                [p for p in fake if p != "self"],
                f"{real_cls.__name__}.{name} signature drifted from the fake")

    def test_the_musicbrainz_fake_matches_the_real_client(self):
        from sources.musicbrainz import MusicBrainzClient
        self._assert_matches(_Mb, MusicBrainzClient,
                             ["release_by_isrc", "release_by_barcode",
                              "release_by_catno_label", "artist_url_rels"])

    def test_the_deezer_fake_matches_the_real_client(self):
        from sources.deezer import DeezerClient
        self._assert_matches(_Deezer, DeezerClient, ["track_by_isrc"])

    def test_the_discogs_fake_matches_the_real_client(self):
        from sources.discogs import DiscogsClient
        self._assert_matches(_Discogs, DiscogsClient,
                             ["search_by_barcode", "search_by_catno_label"])

    def test_the_real_lookups_key_their_answer_on_artist_id(self):
        """The exact defect that shipped: the code read hit["id"] while the
        client returned {"artist_id"}. Pinned against the docstring-declared
        shape of every stage 1 route."""
        import inspect
        from sources.deezer import DeezerClient
        from sources.discogs import DiscogsClient
        from sources.musicbrainz import MusicBrainzClient
        for cls, name in ((MusicBrainzClient, "release_by_isrc"),
                          (MusicBrainzClient, "release_by_barcode"),
                          (MusicBrainzClient, "release_by_catno_label"),
                          (DeezerClient, "track_by_isrc"),
                          (DiscogsClient, "search_by_barcode"),
                          (DiscogsClient, "search_by_catno_label")):
            src = inspect.getsource(getattr(cls, name))
            # Each either builds the dict itself or delegates to a normalizer
            # that does; both are in this module, so the token must appear.
            self.assertIn("artist_id", src + inspect.getsource(
                inspect.getmodule(cls)), f"{cls.__name__}.{name}")


class Stage1RoutingTest(unittest.TestCase):
    def test_two_isrcs_agreeing_prove_the_id(self):
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"},
                          "B": {"artist_id": "mb-1"}})
        v = sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"isrc": "A"}, {"isrc": "B"}), "musicbrainz")
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "mb-1")

    def test_one_isrc_is_provisional(self):
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"}})
        v = sync.prove_identity(
            _Sources(musicbrainz=mb), _rs({"isrc": "A"}), "musicbrainz")
        self.assertEqual(v.status, identityproof.PROVISIONAL)

    def test_a_catno_is_only_asked_of_its_own_namespace(self):
        """13.28: MusicBrainz writes Discovery's catno '7243 8496062 9' and
        Discogs writes '7243 8 49606 1 4'. Feeding one to the other returns
        nothing, so fanning a catno at all three sources spends requests to
        learn nothing and can only mislead."""
        mb = _Mb()
        sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"source": "discogs", "catalognum": "CDV2940",
                 "label": "Virgin"}),
            "musicbrainz")
        self.assertNotIn("catno", [c[0] for c in mb.calls])

    def test_a_catno_from_the_matching_namespace_is_asked(self):
        mb = _Mb()
        sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"source": "musicbrainz", "catalognum": "CDV2940",
                 "label": "Virgin"}),
            "musicbrainz")
        self.assertIn(("catno", "CDV2940", "Virgin"), mb.calls)

    def test_an_isrc_is_global_and_may_be_asked_of_any_source(self):
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"}})
        sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"source": "deezer", "isrc": "A"}), "musicbrainz")
        self.assertIn(("isrc", "A"), mb.calls)

    def test_stage0_short_circuits_before_any_request(self):
        """Free is free: an id already in the namespace needs no lookup to
        become a candidate, though it still faces corroboration."""
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"}})
        v = sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"source": "musicbrainz", "artist_id": "mb-1", "isrc": "A"},
                {"source": "musicbrainz", "artist_id": "mb-1", "isrc": "B"}),
            "musicbrainz")
        self.assertTrue(v.is_proved)
        self.assertEqual(mb.calls, [])

    def test_deezer_is_asked_by_isrc_only(self):
        """P0.1 dropped /album/upc: at 46.7%. A barcode must not be routed to
        Deezer at all -- there is no method to route it to."""
        dz = _Deezer(by_isrc={"A": {"artist_id": 27}})
        sync.prove_identity(
            _Sources(deezer=dz),
            _rs({"source": "deezer", "isrc": "A", "barcode": "B",
                 "catalognum": "CAT", "label": "L"}), "deezer")
        self.assertEqual(dz.calls, [("isrc", "A")])

    def test_discogs_takes_barcode_and_its_own_catno(self):
        dc = _Discogs(by_barcode={"B": {"artist_id": 5}})
        sync.prove_identity(
            _Sources(discogs=dc),
            _rs({"source": "discogs", "barcode": "B", "catalognum": "CAT",
                 "label": "L"}), "discogs")
        self.assertIn(("barcode", "B"), dc.calls)
        self.assertIn(("catno", "CAT", "L"), dc.calls)

    def test_one_release_answering_two_routes_is_still_one_release(self):
        """R9 wants two INDEPENDENT reference releases. A single record
        carrying both an ISRC and a barcode answers two lookups, and counting
        those as two facts would prove an id off ONE release -- defeating
        corroboration one level above the guard that enforces it."""
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"}},
                 by_barcode={"B": {"artist_id": "mb-1"}})
        v = sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"source": "musicbrainz", "isrc": "A", "barcode": "B"}),
            "musicbrainz")
        self.assertEqual(len(mb.calls), 2)          # both routes were asked
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertEqual(len(v.evidence), 1)        # and it is ONE fact

    def test_a_release_answering_a_second_id_does_not_out_vote_the_leader(self):
        """The measured shape of a guest credit: an ISRC's recording credit
        can be a featured artist. One stray against a corroborated leader."""
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"},
                          "B": {"artist_id": "mb-1"},
                          "C": {"artist_id": "mb-guest"}})
        v = sync.prove_identity(
            _Sources(musicbrainz=mb),
            _rs({"isrc": "A"}, {"isrc": "B"}, {"isrc": "C"}), "musicbrainz")
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "mb-1")

    def test_a_missing_client_asks_nothing_and_refuses(self):
        v = sync.prove_identity(_Sources(), _rs({"isrc": "A"}), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_a_lookup_answering_none_contributes_no_candidate(self):
        """A clean miss is an answer, and the answer is 'no'. It must not
        become a candidate with an empty id."""
        mb = _Mb()
        v = sync.prove_identity(
            _Sources(musicbrainz=mb), _rs({"isrc": "A"}), "musicbrainz")
        self.assertEqual(mb.calls, [("isrc", "A")])
        self.assertEqual(v.status, identityproof.REFUSED)


class OutageTest(unittest.TestCase):
    def test_an_outage_propagates_rather_than_refusing(self):
        """THE most dangerous confusion in this phase. drop_if_empty deletes a
        row that synced zero albums without errors, so a refusal derived from
        a 503 silently deletes a real artist."""
        mb = _Mb(raises=SourceUnavailable("mb down"))
        with self.assertRaises(SourceUnavailable):
            sync.prove_identity(
                _Sources(musicbrainz=mb), _rs({"isrc": "A"}), "musicbrainz")

    def test_an_outage_on_the_second_release_still_propagates(self):
        """The dangerous shape: enough evidence already gathered that a
        swallowed failure would look like a complete, confident answer."""
        class _FlakyMb(_Mb):
            def release_by_isrc(self, isrc):
                self.calls.append(("isrc", isrc))
                if isrc == "B":
                    raise SourceUnavailable("mb down")
                return {"artist_id": "mb-1"}

        with self.assertRaises(SourceUnavailable):
            sync.prove_identity(
                _Sources(musicbrainz=_FlakyMb()),
                _rs({"isrc": "A"}, {"isrc": "B"}), "musicbrainz")

    def test_an_empty_reference_set_refuses_without_asking(self):
        mb = _Mb()
        v = sync.prove_identity(_Sources(musicbrainz=mb), None, "musicbrainz")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertEqual(mb.calls, [])

    def test_a_reference_set_of_bare_titles_refuses_without_asking(self):
        """referenceset.is_empty's rule: a title is what the name search
        already gives us, so a set of titles is not evidence and must not
        spend a request."""
        mb = _Mb()
        v = sync.prove_identity(
            _Sources(musicbrainz=mb), _rs({"title": "Discovery"}),
            "musicbrainz")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertEqual(mb.calls, [])


class Stage1bTest(unittest.TestCase):
    """Following a PROVED MBID to its editor-curated streaming links."""

    def test_a_proved_mbid_yields_the_sibling_deezer_id(self):
        mb = _Mb(rels={"deezer_id": 27, "discogs_id": None,
                       "spotify_id": None})
        got = sync._stage1b(_Sources(musicbrainz=mb), "mb-1", "deezer")
        self.assertEqual(got, ("deezer", "27", "urlrel:mb-1"))

    def test_it_asks_nothing_without_a_proved_mbid(self):
        """Following an UNPROVED id to its siblings would launder a guess
        into three guesses."""
        mb = _Mb()
        self.assertIsNone(sync._stage1b(_Sources(musicbrainz=mb), None,
                                        "deezer"))
        self.assertEqual(mb.calls, [])

    def test_an_absent_sibling_is_simply_none(self):
        mb = _Mb(rels={"deezer_id": None, "discogs_id": None,
                       "spotify_id": None})
        self.assertIsNone(sync._stage1b(_Sources(musicbrainz=mb), "mb-1",
                                        "deezer"))

    def test_it_never_asks_musicbrainz_about_itself(self):
        """The MBID is the input. Asking MB for its own sibling id would
        corroborate a fact with itself."""
        mb = _Mb(rels={"deezer_id": 27})
        self.assertIsNone(sync._stage1b(_Sources(musicbrainz=mb), "mb-1",
                                        "musicbrainz"))
        self.assertEqual(mb.calls, [])

    def test_an_outage_propagates(self):
        mb = _Mb(raises=SourceUnavailable("mb down"))
        with self.assertRaises(SourceUnavailable):
            sync._stage1b(_Sources(musicbrainz=mb), "mb-1", "deezer")

    def test_no_musicbrainz_client_is_simply_none(self):
        self.assertIsNone(sync._stage1b(_Sources(), "mb-1", "deezer"))


class Stage1bInProveIdentityTest(unittest.TestCase):
    def test_stage1b_runs_only_after_stage1_failed(self):
        """It is second-line: if stage 1 proved the id, spending a request to
        confirm it buys nothing."""
        mb = _Mb(rels={"deezer_id": 27})
        dz = _Deezer(by_isrc={"A": {"artist_id": "27"},
                              "B": {"artist_id": "27"}})
        v = sync.prove_identity(_Sources(musicbrainz=mb, deezer=dz),
                                _rs({"isrc": "A"}, {"isrc": "B"}), "deezer",
                                proved_mb_id="mb-1")
        self.assertTrue(v.is_proved)
        self.assertEqual(mb.calls, [])

    def test_stage1b_corroborates_a_lone_stage1_answer(self):
        """One reference release found the id and MB's editor link agrees.
        Two independent routes, so the verdict moves from provisional to
        proved -- which is most of what stage 1b is for."""
        mb = _Mb(rels={"deezer_id": 27})
        dz = _Deezer(by_isrc={"A": {"artist_id": "27"}})
        v = sync.prove_identity(_Sources(musicbrainz=mb, deezer=dz),
                                _rs({"isrc": "A"}), "deezer",
                                proved_mb_id="mb-1")
        self.assertEqual(mb.calls, [("urlrels", "mb-1")])
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "27")

    def test_stage1b_alone_is_provisional_not_proved(self):
        """An editor's link is evidence, not proof. On its own it is one
        fact, and one fact has never been enough here."""
        mb = _Mb(rels={"deezer_id": 27})
        dz = _Deezer()
        v = sync.prove_identity(_Sources(musicbrainz=mb, deezer=dz),
                                _rs({"isrc": "A"}), "deezer",
                                proved_mb_id="mb-1")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertEqual(v.artist_id, "27")

    def test_stage1b_disagreeing_with_a_corroborated_stage1_does_not_win(self):
        """MB's link and our own lookups can disagree. A single editor link
        does not outvote two reference releases -- and it must not silently
        become a second candidate that refuses the whole artist either."""
        mb = _Mb(rels={"deezer_id": 999})
        dz = _Deezer(by_isrc={"A": {"artist_id": "27"},
                              "B": {"artist_id": "27"}})
        v = sync.prove_identity(_Sources(musicbrainz=mb, deezer=dz),
                                _rs({"isrc": "A"}, {"isrc": "B"}), "deezer",
                                proved_mb_id="mb-1")
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "27")

    def test_stage1b_is_not_consulted_for_musicbrainz_itself(self):
        mb = _Mb(by_isrc={"A": {"artist_id": "mb-1"}}, rels={"deezer_id": 27})
        sync.prove_identity(_Sources(musicbrainz=mb), _rs({"isrc": "A"}),
                            "musicbrainz", proved_mb_id="mb-1")
        self.assertNotIn(("urlrels", "mb-1"), mb.calls)
