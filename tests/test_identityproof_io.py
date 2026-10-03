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

from types import SimpleNamespace
from unittest.mock import patch

import artistresolve
import identityproof
import referenceset
import sync
from sources import RateLimiter, SourceUnavailable
from sources.discogs import DiscogsClient
from sources.musicbrainz import MusicBrainzClient


class _Mb:
    """MusicBrainzClient's stage-1 surface. Real shapes: every lookup returns
    a dict carrying `artist_id`, or None for a clean miss."""

    def __init__(self, by_isrc=None, by_barcode=None, by_catno=None,
                 rels=None, raises=None, release_rels=None):
        self.by_isrc, self.by_barcode = by_isrc or {}, by_barcode or {}
        self.by_catno, self.rels = by_catno or {}, rels
        self.release_rels = release_rels or {}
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

    def release_url_rels(self, mb_release_id):
        self.calls.append(("relurlrels", mb_release_id))
        if self.raises:
            raise self.raises
        return dict(self.release_rels.get(mb_release_id)
                    or {"discogs_release_id": None,
                        "discogs_master_id": None})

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
    def __init__(self, by_barcode=None, by_catno=None, raises=None,
                 by_release=None):
        self.by_barcode, self.by_catno = by_barcode or {}, by_catno or {}
        self.by_release = by_release or {}
        self.raises = raises
        self.calls = []

    def get_release(self, release_id):
        self.calls.append(("get_release", int(release_id)))
        if self.raises:
            raise self.raises
        return self.by_release.get(int(release_id))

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

    def test_the_catalogue_fakes_match_list_albums(self):
        """Stage 2b calls `list_albums`, and the two clients disagree about
        it: Deezer takes the id alone and yields RemoteAlbum, Discogs takes
        keyword-only `classify`/`known_types` and yields (album, master_id).
        A fake that flattened either would verify the assumption instead of
        the code -- which is the lesson A0-A4b paid for three times."""
        from sources.deezer import DeezerClient
        from sources.discogs import DiscogsClient
        self._assert_matches(_DeezerWithCatalogue, DeezerClient,
                             ["list_albums"])
        self._assert_matches(_DiscogsWithCatalogue, DiscogsClient,
                             ["list_albums"])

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


#: The route only asks MusicBrainz about a UUID, so the fixtures must carry
#: real MBIDs. A short label like "r-1" is exactly what the production guard
#: refuses, and a test built on one measures the guard rather than the route.
def _mbid(n: int) -> str:
    return "0000abcd-0000-4000-8000-%012d" % n


_MBID_1 = _mbid(1)
_MBID_2 = _mbid(2)


class Stage1cReleaseUrlRelTest(unittest.TestCase):
    """A second global key for Discogs, and the ruling that caps it.

        our tags -> MB RELEASE id -> MB /release?inc=url-rels
                 -> discogs.com/release/N -> get_release(N).artist_id

    Nothing in that is a name search. It exists because `MIN_CORROBORATION`
    is 2, stage 1b is worth exactly one fact per artist, and Discogs' only
    other global key is the barcode -- which this collection largely lacks,
    its releases being digital distributions Discogs never catalogued. 5,257
    rows (99.5% of Discogs' provisional bucket) could never be proved however
    much catalogue they gained.

    **Measured before it was built (C106): 36.2% of the stuck population has
    at least one such link, against 82.5% for a control of releases carrying
    a physical barcode.** The control is what makes that readable: the
    mechanism is sound and densely populated wherever Discogs carries the
    record, and the missing ~64% is structurally absent rather than pending.

    **THE RULING, AND ITS REVERSAL.** It first shipped capped at PROVISIONAL
    (D14, 2026-08-08): both facts originate with MusicBrainz editors, so a
    route failure correlates across them, which is weaker than the two
    independent namespaces §0.5 rule 5 asks for.

    **The cap was dropped the same day (D15), on its own reversal condition.**
    C114 measured what it cost: 8,780 of the 8,822 Discogs provisionals are
    stage1b-only, so the cap left 99.5% of the population exactly where it
    was, and the safety it was meant to buy never materialised either --
    stage 1c disagreed with the held stage-1b id 0 times in 25. A rule that
    changes nothing except to withhold the promotion it was built for is not
    a safeguard, it is a cost. So stage 1b + stage 1c corroborate to PROVED
    like any other two facts.

    **What that concedes, stated so it is not rediscovered as a surprise:**
    a bad or stale MusicBrainz edit can now carry an id to PROVED through
    two of its own assertions. C114's 25/25 agreement is the evidence that
    this is rare rather than an argument that it cannot happen, and the
    honest bound on that sample is ~12%.
    """

    def _rs_with(self, *release_ids):
        return _rs(*[{"title": "T%d" % i, "release_id": rid}
                     for i, rid in enumerate(release_ids)])

    def test_stage1b_plus_this_route_PROVES_the_id(self):
        """Two facts about two different releases, so `corroborate` says
        PROVED -- and since D15 nothing downgrades it for sharing an
        upstream authority. This is the promotion the whole route exists
        for: 8,780 rows sit on stage 1b alone and cannot reach proof any
        other way, their barcodes being digital UPCs Discogs never carried."""
        mb = _Mb(rels={"discogs_id": 77},
                 release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dg = _Discogs(by_release={900: {"artist_id": 77}})
        v = sync.prove_identity(
            _Sources(musicbrainz=mb, discogs=dg),
            self._rs_with(_MBID_1), "discogs", proved_mb_id="mb-1")
        self.assertTrue(v.is_proved)
        self.assertEqual(str(v.artist_id), "77")

    def test_a_barcode_plus_this_route_IS_proved(self):
        """Two genuinely separate namespaces. Discogs' own barcode index
        answered one release and MB's editors linked another, so the ruling
        does not apply and the ordinary two-fact rule stands."""
        mb = _Mb(release_rels={_MBID_2: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dg = _Discogs(by_barcode={"B1": {"artist_id": 77}},
                      by_release={900: {"artist_id": 77}})
        rs = _rs({"title": "A", "barcode": "B1"},
                 {"title": "B", "release_id": _MBID_2})
        v = sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg), rs,
                                "discogs")
        self.assertTrue(v.is_proved)
        self.assertEqual(str(v.artist_id), "77")

    def test_this_route_alone_is_provisional(self):
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dg = _Discogs(by_release={900: {"artist_id": 77}})
        v = sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg),
                                self._rs_with(_MBID_1), "discogs")
        self.assertEqual(v.status, identityproof.PROVISIONAL)

    def test_it_is_not_run_for_deezer(self):
        """Deezer's stuck population is not this one, and the route yields a
        DISCOGS id. Spending an MB request per release to learn nothing is
        the cost §6.4 was measured to avoid."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dz = _Deezer()
        sync.prove_identity(_Sources(musicbrainz=mb, deezer=dz),
                            self._rs_with(_MBID_1), "deezer")
        self.assertNotIn(("relurlrels", _MBID_1), mb.calls)

    def test_it_is_not_run_when_stage_1_already_proved_the_id(self):
        """Second-line, exactly like stage 1b: confirming a proved id buys
        nothing and costs two requests a release."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dg = _Discogs(by_barcode={"B1": {"artist_id": 77},
                                  "B2": {"artist_id": 77}})
        rs = _rs({"title": "A", "barcode": "B1"},
                 {"title": "B", "barcode": "B2"})
        v = sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg), rs,
                                "discogs")
        self.assertTrue(v.is_proved)
        self.assertNotIn(("relurlrels", _MBID_1), mb.calls)

    def test_one_release_answering_twice_is_still_ONE_fact(self):
        """The evidence key is the RELEASE, not the lookup. A record whose
        barcode Discogs knows AND whose MB page carries a Discogs link is one
        release agreeing with itself, and counting it twice would prove an id
        off a single record -- defeating the two-release rule one level above
        the guard that enforces it."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dg = _Discogs(by_barcode={"B1": {"artist_id": 77}},
                      by_release={900: {"artist_id": 77}})
        rs = _rs({"title": "A", "barcode": "B1", "release_id": _MBID_1})
        v = sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg), rs,
                                "discogs")
        self.assertEqual(v.status, identityproof.PROVISIONAL)

    def test_it_stops_at_the_first_link_found(self):
        """One link is enough -- stage 1b supplies the other fact, and each
        further release costs an MB request plus a Discogs one."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None},
                               _MBID_2: {"discogs_release_id": 901,
                                       "discogs_master_id": None}})
        dg = _Discogs(by_release={900: {"artist_id": 77},
                                  901: {"artist_id": 77}})
        sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg),
                            self._rs_with(_MBID_1, _MBID_2), "discogs")
        probes = [c for c in mb.calls if c[0] == "relurlrels"]
        self.assertEqual(len(probes), 1)

    def test_it_is_bounded_when_no_release_carries_a_link(self):
        """The worst case is what needs the bound: an artist owning many
        releases, none of them linked, must not walk all of them."""
        mb = _Mb(release_rels={})
        dg = _Discogs()
        sync.prove_identity(
            _Sources(musicbrainz=mb, discogs=dg),
            self._rs_with(*[_mbid(i) for i in range(20)]), "discogs")
        probes = [c for c in mb.calls if c[0] == "relurlrels"]
        self.assertEqual(len(probes), sync._STAGE1C_RELEASE_PROBE)

    def test_a_numeric_release_id_is_never_sent_to_musicbrainz(self):
        """beets stores a Discogs or Deezer release id in the same column for
        albums imported from those sources. Asking MusicBrainz about one
        produces an error that would be tallied as an outage -- the pilot run
        did exactly this with artist ids."""
        mb = _Mb(release_rels={})
        dg = _Discogs()
        sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg),
                            self._rs_with("249504"), "discogs")
        self.assertEqual([c for c in mb.calls if c[0] == "relurlrels"], [])

    def test_a_master_only_link_is_not_followed(self):
        """`get_release` takes a RELEASE id. Discogs' master and release id
        spaces overlap and resolve to unrelated records, so following a
        master id here would read another artist off an unrelated page."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": None,
                                       "discogs_master_id": 900}})
        dg = _Discogs(by_release={900: {"artist_id": 77}})
        sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg),
                            self._rs_with(_MBID_1), "discogs")
        self.assertEqual([c for c in dg.calls if c[0] == "get_release"], [])

    def test_stage_2c_drops_a_composite_stage1c_answer_too(self):
        """Stage 2c exists because a release whose own credit names several
        artists resolves at a source to whichever the SOURCE chose to lead
        with -- a fact about the release, not about which of them this row
        is. Stage 1c reads `get_release(N).artists[0]`, which IS that lead
        credit rather than merely derived from it, so it has the same failure
        mode and 2c must drop it on the same terms. Filtering only `stage1`
        left in the exact evidence P0.6 removed, and here it manufactures a
        tie that refuses a perfectly good id."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                         "discogs_master_id": None}})
        dg = _Discogs(by_barcode={"B1": {"artist_id": 77}},
                      by_release={900: {"artist_id": 99}})
        rs = _rs(
            {"title": "Solo", "barcode": "B1"},
            {"title": "Split", "release_id": _MBID_1,
             "credited_artist_ids": ["mb-a", "mb-b"]},
        )
        v = sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg), rs,
                                "discogs")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertEqual(str(v.artist_id), "77")

    def test_stage_2c_dissolves_a_collision_and_stage_1c_carries_it(self):
        """Two corroborated candidates refuse, which is what lets stages 1b
        and 1c run at all; stage 2c then drops every composite lead-credit
        answer and re-weighs what is left.

        Here that strips all four barcode facts -- they name whichever artist
        Discogs led each split release with -- and 77 is carried to PROVED by
        stage 1b plus stage 1c, the two facts that survive. Under D14 this
        was the case the cap deliberately held back; under D15 it is the
        promotion the route exists to make.
        """
        mb = _Mb(rels={"discogs_id": 77},
                 release_rels={_MBID_2: {"discogs_release_id": 900,
                                         "discogs_master_id": None}})
        dg = _Discogs(
            by_barcode={"B1": {"artist_id": 77}, "B5": {"artist_id": 77},
                        "B3": {"artist_id": 99}, "B4": {"artist_id": 99}},
            by_release={900: {"artist_id": 77}})
        composite = ["mb-a", "mb-b"]
        rs = _rs(
            {"title": "S1", "barcode": "B1", "credited_artist_ids": composite},
            {"title": "S2", "barcode": "B5", "credited_artist_ids": composite},
            {"title": "S3", "barcode": "B3", "credited_artist_ids": composite},
            {"title": "S4", "barcode": "B4", "credited_artist_ids": composite},
            # The one single-artist release, and the one stage 1c links.
            {"title": "Solo", "release_id": _MBID_2},
        )
        v = sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg), rs,
                                "discogs", proved_mb_id="mb-1")
        self.assertEqual(str(v.artist_id), "77")
        self.assertTrue(v.is_proved)

    def test_an_outage_propagates_rather_than_becoming_a_refusal(self):
        """Everywhere else on this path a SourceUnavailable propagates, for
        the reason drop_if_empty makes concrete: a refusal derived from a 503
        deletes a real artist."""
        mb = _Mb(release_rels={_MBID_1: {"discogs_release_id": 900,
                                       "discogs_master_id": None}})
        dg = _Discogs(raises=SourceUnavailable("503"))
        with self.assertRaises(SourceUnavailable):
            sync.prove_identity(_Sources(musicbrainz=mb, discogs=dg),
                                self._rs_with(_MBID_1), "discogs")


# ---------------------------------------------------------------------------
# Stage 2b — album-title catalogue overlap, for the ties stage 2 refuses
# ---------------------------------------------------------------------------

class _Catalogue:
    """A `list_albums` surface, keyed by artist id.

    Deezer yields RemoteAlbum; Discogs yields (album, master_id). The two
    shapes are deliberately different here because they are different in the
    real clients, and a fake that flattened them would hide the unpacking the
    code has to do.
    """

    def __init__(self, by_artist=None, raises=None, shape="deezer"):
        self.by_artist = by_artist or {}
        self.raises = raises
        self.shape = shape
        self.calls = []

    def _albums(self, artist_id):
        self.calls.append(("list_albums", artist_id))
        if self.raises:
            raise self.raises
        titles = self.by_artist.get(int(artist_id), [])
        for t in titles:
            album = SimpleNamespace(title=t, year=None, release_type="Album",
                                    thumb=None, source_album_id=None)
            yield (album, None) if self.shape == "discogs" else album


class _DeezerWithCatalogue(_Deezer, _Catalogue):
    def __init__(self, by_isrc=None, catalogue=None, raises=None,
                 catalogue_raises=None, catalogue_raises_for=None,
                 tracks_by_album=None, tracks_raises=None):
        _Deezer.__init__(self, by_isrc=by_isrc, raises=raises)
        self.tracks_by_album = tracks_by_album or {}
        self.tracks_raises = tracks_raises
        self.by_artist = catalogue or {}
        self.catalogue_raises = catalogue_raises
        # Per-id failure. The real client raises on a transport fault and
        # yields NOTHING on a genuine "no such artist" (Deezer code 800), so
        # a fake that can only fail globally cannot express the case that
        # matters: one rival's catalogue unreachable while the other answers.
        self.catalogue_raises_for = catalogue_raises_for or {}
        self.shape = "deezer"

    def list_albums(self, deezer_artist_id):
        self.calls.append(("list_albums", deezer_artist_id))
        if self.catalogue_raises:
            raise self.catalogue_raises
        per_id = self.catalogue_raises_for.get(int(deezer_artist_id))
        if per_id:
            raise per_id
        for t in self.by_artist.get(int(deezer_artist_id), []):
            # source_album_id is what stage 3 targets: the release carrying
            # the shared title, fetched without a second catalogue walk.
            yield SimpleNamespace(
                title=t, year=None, release_type="Album", thumb=None,
                source_album_id=f"{deezer_artist_id}:{t}")

    def fetch_tracks(self, album_id, strict=False):
        self.calls.append(("fetch_tracks", album_id))
        if self.tracks_raises:
            raise self.tracks_raises
        rows = self.tracks_by_album.get(str(album_id))
        if rows is None:
            return None
        return [SimpleNamespace(medium_number=1, position=i + 1,
                                title=t, duration_s=d)
                for i, (t, d) in enumerate(rows)]


class _DiscogsWithCatalogue(_Discogs):
    def __init__(self, by_barcode=None, catalogue=None, raises=None,
                 catalogue_raises=None, catalogue_raises_for=None):
        _Discogs.__init__(self, by_barcode=by_barcode, raises=raises)
        self.by_artist = catalogue or {}
        self.catalogue_raises = catalogue_raises
        self.catalogue_raises_for = catalogue_raises_for or {}

    def list_albums(self, artist_id, *, classify=True, known_types=None,
                    concurrent_pages=True):
        self.calls.append(("list_albums", artist_id, classify))
        if self.catalogue_raises:
            raise self.catalogue_raises
        per_id = self.catalogue_raises_for.get(int(artist_id))
        if per_id:
            raise per_id
        for t in self.by_artist.get(int(artist_id), []):
            yield (SimpleNamespace(title=t, year=None, release_type="Album",
                                   thumb=None, source_album_id=None), None)


def _tied_releases():
    """Two releases whose ISRCs resolve to two DIFFERENT ids.

    That is what a tie is, measured: one stage-1 answer against another
    (C84 found the commoner shape is stage 1 against stage 1b, but either
    way stage 2 sees two candidates holding one fact each).
    """
    return (
        {"title": "Alpha", "isrc": "AAA"},
        {"title": "Beta", "isrc": "BBB"},
    )


class Stage2bOverlapTest(unittest.TestCase):
    """Level 1 of §5.7.2: the tie-breaker that costs nothing we do not
    already spend, and refuses whenever it cannot decide."""

    def _deezer(self, catalogue, **kw):
        return _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue=catalogue, **kw))

    def test_a_tie_is_broken_by_the_candidate_holding_our_releases(self):
        sources = self._deezer({11: ["Alpha", "Beta", "Gamma"], 22: ["Zeta"]})
        v = sync.prove_identity(sources, _rs(*_tied_releases()), "deezer")
        self.assertEqual(v.status, identityproof.PROVED)
        self.assertEqual(v.artist_id, "11")
        self.assertTrue(v.is_overlap)

    def test_the_winner_is_stamped_overlap_and_NOT_proved(self):
        """`proved` means two independent reference releases resolved to the
        id. Overlap is different evidence and must stay distinguishable in
        the origin column, or the column stops being able to answer what it
        exists for."""
        sources = self._deezer({11: ["Alpha", "Beta"], 22: []})
        v = sync.prove_identity(sources, _rs(*_tied_releases()), "deezer")
        self.assertEqual(sync._origin_for(v), artistresolve.ORIGIN_OVERLAP)

    def test_neither_candidate_overlapping_leaves_the_refusal(self):
        """C58's positive control, and it fired on 31% of real ties: if
        neither catalogue contains our releases the titles cannot
        discriminate, and the case proves nothing."""
        sources = self._deezer({11: ["Nope"], 22: ["Also nope"]})
        v = sync.prove_identity(sources, _rs(*_tied_releases()), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_an_equal_overlap_leaves_the_refusal(self):
        """A tie on overlap is not weak evidence for the first element, it is
        evidence against both — the bug `b6498b9` shipped once."""
        sources = self._deezer({11: ["Alpha"], 22: ["Alpha"]})
        v = sync.prove_identity(sources, _rs(*_tied_releases()), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_a_proved_verdict_never_reaches_the_catalogue_probe(self):
        """Stage 2b is for ambiguity only. Spending a discography fetch on an
        id two releases already proved is the request budget §5.7.2 says this
        must not need."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 11}},
            catalogue={11: ["Alpha"]})
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*_tied_releases()), "deezer")
        self.assertEqual(v.status, identityproof.PROVED)
        self.assertFalse(v.is_overlap)
        self.assertNotIn("list_albums", [c[0] for c in client.calls])

    def test_a_single_candidate_is_left_provisional(self):
        """This build resolves TIES only. A lone candidate stays provisional:
        promoting it would un-quarantine its catalogue on a signal measured at
        80.9% for exactly that thin-catalogue population."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}}, catalogue={11: ["Alpha"]})
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*_tied_releases()), "deezer")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertNotIn("list_albums", [c[0] for c in client.calls])

    def test_an_outage_during_the_probe_leaves_the_refusal_and_does_not_raise(self):
        """An outage must never become a verdict. Leaving the refusal in
        place is exactly today's behaviour, so a failed probe costs nothing
        it did not already cost."""
        sources = self._deezer({11: ["Alpha"]},
                               catalogue_raises=SourceUnavailable("503"))
        v = sync.prove_identity(sources, _rs(*_tied_releases()), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_titles_are_compared_through_normalize_title(self):
        """The anchor is our own tags and the candidate is the source's
        spelling; `matching.normalize_title` is what makes 'The Alpha!' and
        'the alpha' the same record, and it is the same folding `albums`
        already persists."""
        sources = self._deezer({11: ["  the ALPHA!  "], 22: ["Zeta"]})
        v = sync.prove_identity(
            sources, _rs({"title": "The Alpha", "isrc": "AAA"},
                         {"title": "Beta", "isrc": "BBB"}), "deezer")
        self.assertEqual(v.artist_id, "11")

    def test_discogs_probes_without_paying_to_classify_releases(self):
        """`classify=True` costs a release lookup PER MASTER to type it. This
        probe wants titles only, and `_anchor_titles` already learned that
        lesson on the add path."""
        client = _DiscogsWithCatalogue(
            by_barcode={"1": {"artist_id": 11}, "2": {"artist_id": 22}},
            catalogue={11: ["Alpha", "Beta"], 22: []})
        v = sync.prove_identity(
            _Sources(discogs=client),
            _rs({"title": "Alpha", "barcode": "1"},
                {"title": "Beta", "barcode": "2"}), "discogs")
        self.assertEqual(v.artist_id, "11")
        probes = [c for c in client.calls if c[0] == "list_albums"]
        self.assertTrue(probes)
        self.assertTrue(all(c[2] is False for c in probes),
                        f"classify must be False: {probes}")

    def test_the_evidence_names_the_titles_that_decided(self):
        """A refusal writes nothing and an acceptance writes an id; the
        evidence string is the only record of WHY, and 'overlap=2' is what an
        operator needs to judge it."""
        sources = self._deezer({11: ["Alpha", "Beta"], 22: ["Zeta"]})
        v = sync.prove_identity(sources, _rs(*_tied_releases()), "deezer")
        self.assertTrue(any("overlap" in e for e in v.evidence), v.evidence)

    def test_a_three_way_tie_still_resolves_to_a_strict_winner(self):
        sources = _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22},
                     "CCC": {"artist_id": 33}},
            catalogue={11: ["Alpha"], 22: [], 33: ["Alpha", "Beta", "Gamma"]}))
        v = sync.prove_identity(
            sources, _rs({"title": "Alpha", "isrc": "AAA"},
                         {"title": "Beta", "isrc": "BBB"},
                         {"title": "Gamma", "isrc": "CCC"}), "deezer")
        self.assertEqual(v.artist_id, "33")

    def test_the_probe_is_capped_so_a_pathological_tie_cannot_stall_an_add(self):
        """Every candidate probed is a discography fetch. `_stage1_lookups`
        can produce many on a big reference set, and an unbounded loop here
        turns one add into an outage."""
        by_isrc = {f"K{i}": {"artist_id": 100 + i} for i in range(12)}
        client = _DeezerWithCatalogue(
            by_isrc=by_isrc, catalogue={100 + i: [] for i in range(12)})
        sync.prove_identity(
            _Sources(deezer=client),
            _rs(*({"title": f"T{i}", "isrc": f"K{i}"} for i in range(12))),
            "deezer")
        probes = [c for c in client.calls if c[0] == "list_albums"]
        self.assertLessEqual(len(probes), sync._OVERLAP_CANDIDATE_CAP)


class Stage2bDirectTest(unittest.TestCase):
    """`_stage2b_overlap` tested directly, because two of its guards cannot be
    reached through `prove_identity`.

    A single candidate holding one fact yields PROVISIONAL, not REFUSED, so
    the caller never invokes stage 2b with one candidate — but the guard still
    has to hold, because the function is now a named part of the module and
    the next caller will not know that. A guard no test can fail is the one
    that quietly stops guarding.
    """

    def _sources(self, catalogue):
        return _Sources(deezer=_DeezerWithCatalogue(catalogue=catalogue))

    def test_one_candidate_is_never_probed(self):
        client = _DeezerWithCatalogue(catalogue={11: ["Alpha"]})
        got = sync._stage2b_overlap(
            _Sources(deezer=client), "deezer",
            [{"title": "Alpha"}], ["11"])
        self.assertIsNone(got)
        self.assertEqual(client.calls, [])

    def test_no_candidates_is_never_probed(self):
        client = _DeezerWithCatalogue(catalogue={})
        got = sync._stage2b_overlap(
            _Sources(deezer=client), "deezer", [{"title": "Alpha"}], [])
        self.assertIsNone(got)
        self.assertEqual(client.calls, [])

    def test_an_empty_anchor_is_never_probed(self):
        """No titles on our side means nothing to compare against, and
        `choose_by_overlap` would refuse anyway — but it would refuse AFTER
        paying for two discography fetches."""
        client = _DeezerWithCatalogue(catalogue={11: ["Alpha"], 22: ["Beta"]})
        got = sync._stage2b_overlap(
            _Sources(deezer=client), "deezer", [{"title": ""}], ["11", "22"])
        self.assertIsNone(got)
        self.assertEqual(client.calls, [])

    def test_two_candidates_with_a_strict_winner_decides(self):
        got = sync._stage2b_overlap(
            self._sources({11: ["Alpha", "Beta"], 22: ["Zeta"]}),
            "deezer", [{"title": "Alpha"}, {"title": "Beta"}], ["11", "22"])
        self.assertIsNotNone(got)
        self.assertEqual(got.artist_id, "11")
        self.assertTrue(got.is_overlap)


class Stage2bOutageIsNotEvidenceTest(unittest.TestCase):
    """A catalogue probe that did not answer must not decide the tie.

    `choose_by_overlap` scores a candidate by `len(anchor & titles)`, so an
    empty title set is a 0 — and a 0 is indistinguishable from "we asked and
    this catalogue holds none of our releases". That equivalence was safe
    where the function was born (MB namespace disambiguation, where every
    candidate's titles came out of ONE already-fetched payload) and stops
    being safe the moment each candidate costs its own request, which is
    what stage 2b introduced.

    The failure is silent and it lands on the correct id: the true artist's
    discography 503s, the namesake answers with one matching title, and the
    namesake wins strictly. Everywhere else in `prove_identity` a
    SourceUnavailable propagates precisely so that an outage cannot become
    evidence; stage 2b is the one place that caught it.

    The distinction is available and free: all three clients already yield
    NOTHING for an artist the source does not know (Deezer's code-800
    envelope, a Discogs/MB 404) and RAISE for a transport fault. So an
    answered-but-empty catalogue stays a real zero -- which is §5.7.2's
    "one free discriminator, before any of this: an id that does not
    resolve at all" -- while an unanswered one abstains.
    """

    _RELEASES = ({"title": "Alpha", "isrc": "AAA"},
                 {"title": "Beta", "isrc": "BBB"})

    def test_a_rival_that_did_not_answer_abstains_instead_of_conceding(self):
        """The one that matters. 11 is the artist whose releases we hold;
        its probe fails, 22 answers and happens to share one title. Before
        the guard this returned 22 -- an outage promoted to a verdict, on
        the add path, writing a wrong cross-ref id."""
        sources = _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={22: ["Alpha", "Zeta"]},
            catalogue_raises_for={11: SourceUnavailable("503")}))
        v = sync.prove_identity(sources, _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertFalse(v.is_overlap)

    def test_it_abstains_even_when_the_answering_rival_would_lose(self):
        """Abstention is about what we could not see, not about who won. The
        unseen catalogue is the one that might have held more of our
        releases, so a win over it is not a strict win over anything."""
        sources = _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: ["Alpha", "Beta"]},
            catalogue_raises_for={22: SourceUnavailable("503")}))
        v = sync.prove_identity(sources, _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_an_id_the_source_does_not_know_is_still_a_real_zero(self):
        """The other half, and it must not regress: a candidate the source
        answers for with an EMPTY discography has been tested and found
        wanting. That is evidence, and §5.7.2 counts it as the free
        discriminator -- C85 saw it on 1 tie in 16."""
        sources = _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: ["Alpha", "Beta"], 22: []}))
        v = sync.prove_identity(sources, _rs(*self._RELEASES), "deezer")
        self.assertTrue(v.is_overlap)
        self.assertEqual(v.artist_id, "11")

    def test_discogs_abstains_on_an_unanswered_probe_too(self):
        client = _DiscogsWithCatalogue(
            by_barcode={"1": {"artist_id": 11}, "2": {"artist_id": 22}},
            catalogue={22: ["Alpha"]},
            catalogue_raises_for={11: SourceUnavailable("503")})
        v = sync.prove_identity(
            _Sources(discogs=client),
            _rs({"title": "Alpha", "barcode": "1"},
                {"title": "Beta", "barcode": "2"}), "discogs")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_catalogue_titles_reports_not_answering_as_None(self):
        """The distinction has to survive as a VALUE, not as a log line.
        `None` means unanswered; `set()` means answered and empty. A helper
        that returns `set()` for both cannot be used correctly by anyone."""
        client = _DeezerWithCatalogue(
            catalogue={22: []},
            catalogue_raises_for={11: SourceUnavailable("503")})
        sources = _Sources(deezer=client)
        self.assertIsNone(sync._catalogue_titles(sources, "deezer", 11))
        self.assertEqual(sync._catalogue_titles(sources, "deezer", 22).titles,
                         set())

    def test_a_missing_client_is_unanswered_not_empty(self):
        """No client for the source is not a catalogue of zero releases."""
        self.assertIsNone(
            sync._catalogue_titles(_Sources(), "deezer", 11))


class _FakeResp:
    def __init__(self, status_code=200, body=None, *, text="", headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)

    def get(self, url, params=None, headers=None, timeout=None):
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self):
        pass


def _over_http(client, outcomes):
    client._pool._lanes[0].session = _FakeSession(outcomes)
    # Real clients ship min_sleep=1.0, so a faked request still slept a real
    # second. The throttle is tested in test_base_client; here it only costs.
    for lane in client._pool._lanes:
        lane.limiter = RateLimiter(min_sleep=0, max_sleep=0)
    return client


class NonexistentRivalTest(unittest.TestCase):
    """A rival id the source does not hold must LOSE the tie, not block it.

    This is the one claim `_catalogue_titles`' docstring makes that the
    fakes above cannot check, because they stand in for the very method that
    was wrong. So these drive the REAL clients with the HTTP status as the
    input: an id that 404s must come back as an ANSWERED empty catalogue
    (`set()`), never as unanswered (`None`).

    It was false for both Discogs and MusicBrainz until 2026-08-08 — both
    read their listing pages through the lossy `get_json`, which maps 404,
    500 and a read timeout all to None, and then raised. Measured over the
    finished verdict census, that blocked 19 of 169 Discogs `tie` refusals
    (11.2%), 18 of which would have been left with exactly one live rival.
    Deezer was correct throughout: it checks the code-800 envelope and
    returns.
    """

    def test_discogs_404_is_an_answered_empty_catalogue(self):
        client = _over_http(
            DiscogsClient(token="", user_agent="seekr-test/1.0 ( t@e.com )"),
            [_FakeResp(404, text="not found")],
        )
        probed = sync._catalogue_titles(_Sources(discogs=client),
                                        "discogs", 194)
        self.assertIsNotNone(probed, "a 404 rival must not read as an outage")
        self.assertEqual(probed.titles, set())
        self.assertFalse(probed.truncated)

    def test_musicbrainz_404_is_an_answered_empty_catalogue(self):
        client = _over_http(
            MusicBrainzClient(token="",
                              user_agent="seekr-test/1.0 ( t@e.com )"),
            [_FakeResp(404, text="Not Found")],
        )
        probed = sync._catalogue_titles(
            _Sources(musicbrainz=client), "musicbrainz",
            "00000000-0000-0000-0000-000000000001")
        self.assertIsNotNone(probed)
        self.assertEqual(probed.titles, set())

    def test_discogs_500_is_still_unanswered(self):
        """The narrow claim is 404 vs everything else. An outage must still
        abstain — that rule is right, and widening it was never the fix."""
        client = _over_http(
            DiscogsClient(token="", user_agent="seekr-test/1.0 ( t@e.com )"),
            [_FakeResp(500, text="boom")],
        )
        self.assertIsNone(
            sync._catalogue_titles(_Sources(discogs=client), "discogs", 194))

    def test_musicbrainz_500_is_still_unanswered(self):
        client = _over_http(
            MusicBrainzClient(token="",
                              user_agent="seekr-test/1.0 ( t@e.com )"),
            [_FakeResp(500, text="boom")],
        )
        self.assertIsNone(sync._catalogue_titles(
            _Sources(musicbrainz=client), "musicbrainz", "artist-uuid"))


class Stage2bTruncatedCatalogueTest(unittest.TestCase):
    """A LOSER whose catalogue was truncated has not been beaten.

    `_OVERLAP_TITLE_PROBE` reads the first N releases of each rival. For a
    rival with N or fewer that is its whole catalogue; for a prolific one it
    is a window. Measured on the ties this actually decides: Elton John has
    12,756 Discogs releases and Moby 6,210, against 395 for Brandi Carlile
    and 22 for The Void Pacific Choir -- so the probe read 0.8% of one
    catalogue and 100% of the other, and `choose_by_overlap` read that
    asymmetry as evidence.

    The consequence is systematic and it favours the SMALLER catalogue: the
    collaboration album we hold is exactly the release that sits deep in a
    prolific artist's list, so it can only be found in the small rival. Six
    hand-checked composite-credit decisions went that way, every loser a
    prolific artist -- Moby beaten 6:0 by The Void Pacific Choir on a row
    holding 107 owned Moby albums.

    A truncated count is a LOWER BOUND, not a measurement. So:

    - a truncated LOSER makes the comparison undecidable; reading further
      could have raised its count past the winner's.
    - a truncated WINNER is fine. More titles can only raise the count that
      already won, and every rival was read to the same depth or exhausted.

    **6.1 moved the bound, not the rule.** A blinded Deezer loser is now
    re-read to `_OVERLAP_DEEP_PROBE` before its count is trusted, so the
    catalogues here are sized past THAT bound: a loser truncated only at the
    shallow cap is exactly the case 6.1 recovers, and it is tested in
    `Stage2bDeepProbeTest`. What survives unchanged is the property these
    were written for -- a count that is still a floor is not a loss, however
    deep the read that produced it.
    """

    _RELEASES = ({"title": "Alpha", "isrc": "AAA"},
                 {"title": "Beta", "isrc": "BBB"})

    def _sources(self, catalogue):
        return _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue=catalogue))

    def _full(self, n, *extra):
        """A catalogue of exactly `n` items -- the probe cap, so the probe
        cannot tell whether more follow and must assume they do."""
        return [f"Filler {i}" for i in range(n)] + list(extra)

    def test_a_losing_truncated_catalogue_abstains(self):
        """The measured defect. 22 is small and holds one of our titles; 11
        is prolific and its window holds none of them, which says nothing
        about the 6,000 releases the probe never read."""
        big = self._full(sync._OVERLAP_DEEP_PROBE)
        v = sync.prove_identity(
            self._sources({11: big, 22: ["Alpha"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_a_winning_truncated_catalogue_still_decides(self):
        """Abstaining here would throw away the case stage 2b exists for: a
        prolific artist who genuinely holds our releases. Reading further can
        only raise a count that already won."""
        big = self._full(sync._OVERLAP_TITLE_PROBE - 2, "Alpha", "Beta")
        v = sync.prove_identity(
            self._sources({11: big, 22: ["Zeta"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertTrue(v.is_overlap)
        self.assertEqual(v.artist_id, "11")

    def test_two_short_catalogues_are_unaffected(self):
        """The common case must not regress: both read whole, so both counts
        are measurements and the strict win stands."""
        v = sync.prove_identity(
            self._sources({11: ["Alpha", "Beta"], 22: ["Zeta"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertTrue(v.is_overlap)

    def test_truncation_is_counted_in_ITEMS_not_unique_titles(self):
        """A catalogue of 100 releases under 3 distinct titles is still a
        truncated read. Counting normalized titles would call it complete and
        reintroduce the bias on exactly the reissue-heavy back catalogues
        where it bites hardest."""
        big = ["Same Record"] * sync._OVERLAP_DEEP_PROBE
        v = sync.prove_identity(
            self._sources({11: big, 22: ["Alpha"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_catalogue_titles_reports_truncation(self):
        client = _DeezerWithCatalogue(catalogue={
            11: self._full(sync._OVERLAP_TITLE_PROBE), 22: ["Alpha"]})
        sources = _Sources(deezer=client)
        self.assertTrue(sync._catalogue_titles(sources, "deezer", 11).truncated)
        self.assertFalse(sync._catalogue_titles(sources, "deezer", 22).truncated)


class Stage2bDeepProbeTest(unittest.TestCase):
    """6.1: page the truncated LOSER deeper, and decide only if it still
    loses.

    The truncation guard above is right, and costs 25 correct decisions to be
    right. The principled way to recover them is to spend requests on the one
    rival whose floor is load-bearing, not to relax the rule -- so a blinded
    loser is re-read to `_OVERLAP_DEEP_PROBE` and the tie is decided only if
    the deeper count still loses.

    **Deezer only, and the asymmetry is the decision.** Measured over 60 of
    the 61 affected ties (C107): Deezer is 82.4% decidable at a mean 1.8 s a
    tie and SATURATES at a 500 bound -- worst case 485 items, every further
    doubling buying exactly nothing. Discogs is 61.5% decidable at a mean
    306 s a tie, worst case 1,077 s, and never saturates. Five minutes a tie
    is disqualifying on an add path before any accuracy argument is reached,
    so the Discogs arm stays off it.

    Three outcomes, and none of them is a wrong answer: a decision, a tie
    that stage 3 already exists to break, or an honest continued abstention
    when even the deep read did not exhaust.
    """

    _RELEASES = ({"title": "Alpha", "isrc": "AAA"},
                 {"title": "Beta", "isrc": "BBB"})

    def _sources(self, catalogue):
        return _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue=catalogue))

    def _filler(self, n, *extra):
        return ["Filler %d" % i for i in range(n)] + list(extra)

    def test_a_loser_that_reads_out_deeper_and_still_loses_is_decided(self):
        """The recovered case, and the whole point. 11 is past the shallow
        cap but well inside the deep bound, so reading it out turns its floor
        into a measurement -- and the measurement still loses."""
        deep_but_finite = self._filler(sync._OVERLAP_TITLE_PROBE + 50)
        v = sync.prove_identity(
            self._sources({11: deep_but_finite, 22: ["Alpha"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertTrue(v.is_overlap)
        self.assertEqual(v.artist_id, "22")

    def test_a_loser_that_catches_up_deeper_is_not_given_to_the_winner(self):
        """The guard was RIGHT here, and paging deeper is what proves that
        rather than assuming it. `Alpha` sits past the shallow cap, so 11's
        floor of 0 was hiding a real 1 -- and 1 v 1 is a tie, which is
        evidence against both rather than weak evidence for either."""
        catches_up = self._filler(sync._OVERLAP_TITLE_PROBE + 20, "Alpha")
        v = sync.prove_identity(
            self._sources({11: catches_up, 22: ["Alpha"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_a_loser_still_truncated_at_the_deep_bound_keeps_abstaining(self):
        """The original defect one level up. No fixed bound retires it, so
        the implementation has to carry this third outcome rather than treat
        a deep read as necessarily complete."""
        enormous = self._filler(sync._OVERLAP_DEEP_PROBE)
        v = sync.prove_identity(
            self._sources({11: enormous, 22: ["Alpha"]}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_a_deep_read_that_does_not_answer_keeps_abstaining(self):
        """An outage during the deeper read is not a zero, for the same
        reason it is not a zero during the shallow one."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: self._filler(sync._OVERLAP_TITLE_PROBE),
                       22: ["Alpha"]})
        seen = {"n": 0}
        real = client.list_albums

        def flaky(artist_id):
            # The SECOND read of 11 is the deep one. Failing only that
            # separates "the deep read did not answer" from "the tie never
            # formed", which failing both would conflate.
            if int(artist_id) == 11:
                seen["n"] += 1
                if seen["n"] > 1:
                    raise SourceUnavailable("503 on the deep read")
            return real(artist_id)

        client.list_albums = flaky
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_discogs_does_not_page_deeper(self):
        """Not an oversight -- a measured cost decision. The Discogs arm
        would pay a mean 306 s a tie for 61.5%, on the add path."""
        client = _DiscogsWithCatalogue(
            by_barcode={"1": {"artist_id": 11}, "2": {"artist_id": 22}},
            catalogue={11: self._filler(sync._OVERLAP_TITLE_PROBE),
                       22: ["Alpha"]})
        v = sync.prove_identity(
            _Sources(discogs=client),
            _rs({"title": "Alpha", "barcode": "1"},
                {"title": "Beta", "barcode": "2"}), "discogs")
        self.assertEqual(v.status, identityproof.REFUSED)
        reads = [c for c in client.calls
                 if c[0] == "list_albums" and int(c[1]) == 11]
        self.assertEqual(len(reads), 1,
                         "the Discogs loser must be read once, not paged")

    def test_the_deep_read_is_not_paid_when_nothing_is_truncated(self):
        """The common case pays exactly what it always did. The cap exists so
        the ordinary tie stays bounded, and paging is worth it only for the
        one rival whose floor is load-bearing."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: ["Alpha", "Beta"], 22: ["Zeta"]})
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*self._RELEASES), "deezer")
        self.assertTrue(v.is_overlap)
        reads = [c for c in client.calls if c[0] == "list_albums"]
        self.assertEqual(len(reads), 2, "one read per rival, and no more")

    def test_only_the_blinded_loser_is_re_read_not_the_winner(self):
        """A truncated WINNER needs nothing: reading further can only raise a
        count that already won. Paying for it would double the cost of the
        case 6.1 is trying to make affordable."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={
                11: self._filler(sync._OVERLAP_TITLE_PROBE - 2, "Alpha",
                                 "Beta"),
                22: self._filler(sync._OVERLAP_TITLE_PROBE + 10),
            })
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*self._RELEASES), "deezer")
        self.assertTrue(v.is_overlap)
        self.assertEqual(v.artist_id, "11")
        winner_reads = [c for c in client.calls
                        if c[0] == "list_albums" and int(c[1]) == 11]
        loser_reads = [c for c in client.calls
                       if c[0] == "list_albums" and int(c[1]) == 22]
        self.assertEqual(len(winner_reads), 1)
        self.assertEqual(len(loser_reads), 2)


class Stage3TracklistTest(unittest.TestCase):
    """Level 3, and it runs on exactly one thing level 1 cannot decide.

    An EQUAL overlap means both candidates hold a release with one of our
    titles -- "Greatest Hits", a self-titled record, or two artists who really
    did both release something of that name. Titles have said all they can
    say. Spec 5.7.4 counts 78 such ties.

    P0.3 measured what the comparison is worth (C94/C95): titles AND durations
    97.3% precision, titles alone 68.4% -- which is why `_durationed` drops a
    track carrying no duration, and why this is level 3 and not level 2.

    `no_overlap` is deliberately NOT reachable here: with no shared title
    there is no release to fetch, and finding one would need a search, which
    is the name lookup this design exists to remove.
    """

    _RELEASES = ({"title": "Greatest Hits", "isrc": "AAA",
                  "track_titles": ["One", "Two", "Three", "Four", "Five"],
                  "track_durations": [100, 200, 300, 400, 500]},
                 {"title": "Beta", "isrc": "BBB"})

    #: Both rivals hold a record called "Greatest Hits" -- a 1:1 overlap,
    #: which level 1 reads as no evidence and refuses.
    _TIED = {11: ["Greatest Hits"], 22: ["Greatest Hits"]}

    _OURS = [("One", 100), ("Two", 200), ("Three", 300), ("Four", 400),
             ("Five", 500)]

    def _sources(self, catalogue, tracks, **kw):
        return _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue=catalogue, tracks_by_album=tracks, **kw))

    def test_the_tie_level_1_cannot_break_is_broken_by_the_tracklist(self):
        v = sync.prove_identity(
            self._sources(self._TIED, {
                "11:Greatest Hits": self._OURS,
                "22:Greatest Hits": [("Nope", 11), ("Zip", 22), ("Nada", 33),
                                     ("Zilch", 44), ("None", 55)],
            }), _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.artist_id, "11")
        self.assertEqual(v.stage, identityproof.STAGE_TRACKLIST)
        self.assertTrue(v.is_overlap)
        self.assertEqual(sync._origin_for(v), artistresolve.ORIGIN_OVERLAP)

    def test_both_matching_refuses_rather_than_picking(self):
        """Two survivors is 5.8's "never a silent pick". A record both really
        do carry -- a split single, a shared live set -- must not resolve."""
        v = sync.prove_identity(
            self._sources(self._TIED, {"11:Greatest Hits": self._OURS,
                                       "22:Greatest Hits": self._OURS}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_neither_matching_leaves_the_refusal(self):
        v = sync.prove_identity(
            self._sources(self._TIED, {
                "11:Greatest Hits": [("A", 1), ("B", 2), ("C", 3), ("D", 4),
                                     ("E", 5)],
                "22:Greatest Hits": [("F", 6), ("G", 7), ("H", 8), ("I", 9),
                                     ("J", 10)],
            }), _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_an_unanswered_tracklist_abstains_rather_than_conceding(self):
        """C86 again, one level up. A rival whose tracklist did not load has
        not been beaten, and the one that did load must not win by default."""
        v = sync.prove_identity(
            self._sources(self._TIED, {"11:Greatest Hits": self._OURS},
                          tracks_raises=SourceUnavailable("503")),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_our_release_without_durations_is_not_compared(self):
        """The reference release must carry MIN_TRACKS_TO_COMPARE durationed
        tracks. Without them this is a title-only comparison, measured at
        68.4% precision (C95), and it must not decide -- nor pay a fetch to
        find that out."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue=self._TIED,
            tracks_by_album={"11:Greatest Hits": self._OURS})
        v = sync.prove_identity(
            _Sources(deezer=client),
            _rs({"title": "Greatest Hits", "isrc": "AAA",
                 "track_titles": ["One", "Two", "Three", "Four", "Five"]},
                {"title": "Beta", "isrc": "BBB"}), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertNotIn("fetch_tracks", [c[0] for c in client.calls])

    def test_a_STRICT_level_1_win_never_reaches_stage_3(self):
        """Level 3 costs a fetch per rival. It is for what level 1 could not
        decide, never a second opinion on what it could."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: ["Greatest Hits"], 22: ["Nothing"]},
            tracks_by_album={})
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.stage, identityproof.STAGE_OVERLAP)
        self.assertNotIn("fetch_tracks", [c[0] for c in client.calls])

    def test_no_overlap_at_all_never_reaches_stage_3(self):
        """With no shared title there is no release to fetch, and finding one
        would be a name search."""
        client = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: ["Other"], 22: ["Different"]}, tracks_by_album={})
        v = sync.prove_identity(_Sources(deezer=client),
                                _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertNotIn("fetch_tracks", [c[0] for c in client.calls])

    def test_the_fetches_are_capped_per_candidate(self):
        """A candidate sharing many titles must not cost one fetch each."""
        titles = [f"Shared {i}" for i in range(10)]
        releases = [{"title": t, "isrc": f"K{i}",
                     "track_titles": ["a", "b", "c", "d", "e"],
                     "track_durations": [1, 2, 3, 4, 5]}
                    for i, t in enumerate(titles)]
        client = _DeezerWithCatalogue(
            by_isrc={"K0": {"artist_id": 11}, "K1": {"artist_id": 22}},
            catalogue={11: titles, 22: titles}, tracks_by_album={})
        sync.prove_identity(_Sources(deezer=client), _rs(*releases), "deezer")
        fetches = [c for c in client.calls if c[0] == "fetch_tracks"]
        self.assertLessEqual(len(fetches), sync._STAGE3_TITLE_PROBE * 2)


class Stage2cCompositeCreditTest(unittest.TestCase):
    """P0.6's rule, applied to identification: identity comes from the tag,
    and a credit naming several artists tests PARTICIPATION only.

    A release credited `Moby & The Void Pacific Choir` resolves at a source to
    whichever of the two that source led with. Stage 2 was weighing that as
    evidence about which of them the ROW is, and it is not -- it is a fact
    about the release. Measured: 9.7% of this collection's albums carry a
    multi-artist credit, and composite-credit ties are 71% of Deezer's and 60%
    of Discogs' (5.7.4).

    Stage 2c drops those stage-1 answers and lets the unchanged `corroborate`
    re-weigh what is left. It removes a rival; it never adds evidence.
    """

    #: One composite release and one ordinary one. The ISRCs resolve to
    #: different ids, which is what makes the tie.
    _RELEASES = (
        {"title": "These Systems Are Failing", "isrc": "AAA",
         "artist_id": "mb-moby",
         "credited_artist_ids": ["mb-moby", "mb-choir"]},
        {"title": "Play", "isrc": "BBB", "artist_id": "mb-moby"},
    )

    def _deezer(self, by_isrc, rels=None):
        return _Sources(deezer=_Deezer(by_isrc=by_isrc),
                        musicbrainz=_Mb(rels=rels))

    def test_a_composite_credits_stage_1_answer_stops_outvoting_the_row(self):
        """The shape the whole route exists for. The composite release
        resolves to the collaborator (22); the ordinary one to the row (11).
        Before stage 2c that was a tie and both ids were dropped."""
        v = sync.prove_identity(
            self._deezer({"AAA": {"artist_id": 22}, "BBB": {"artist_id": 11}}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.artist_id, "11")
        self.assertEqual(v.status, identityproof.PROVISIONAL)

    def test_it_is_provisional_not_proved(self):
        """Dropping a rival is not the same as gaining a fact. One release
        still means one fact, so the catalogue is quarantined -- which is the
        safety net for the 5.4% of composite refusals that are truly wrong."""
        v = sync.prove_identity(
            self._deezer({"AAA": {"artist_id": 22}, "BBB": {"artist_id": 11}}),
            _rs(*self._RELEASES), "deezer")
        self.assertEqual(sync._origin_for(v), artistresolve.ORIGIN_PROVISIONAL)

    def test_a_single_artist_credit_is_untouched(self):
        """The signal is the credit, not the tie. Two ordinary releases
        disagreeing is a real ambiguity and must still refuse."""
        v = sync.prove_identity(
            self._deezer({"AAA": {"artist_id": 22}, "BBB": {"artist_id": 11}}),
            _rs({"title": "One", "isrc": "AAA", "artist_id": "mb-x"},
                {"title": "Two", "isrc": "BBB", "artist_id": "mb-x"}),
            "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)

    def test_dropping_everything_leaves_the_original_refusal(self):
        """If the composite releases were the ONLY evidence, there is nothing
        left to weigh -- and replacing "two candidates tied" with "no
        candidate answered" would lose why it refused."""
        v = sync.prove_identity(
            self._deezer({"AAA": {"artist_id": 22}, "CCC": {"artist_id": 11}}),
            _rs({"title": "A", "isrc": "AAA", "artist_id": "mb-m",
                 "credited_artist_ids": ["mb-m", "mb-c"]},
                {"title": "B", "isrc": "CCC", "artist_id": "mb-m",
                 "credited_artist_ids": ["mb-m", "mb-c"]}), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertIn("none leads", v.reason)

    def test_a_composite_release_can_still_PROVE_via_its_own_tag(self):
        """Stage 0 reads the tagged id for the target namespace, and that is
        an identity fact about the row rather than a lookup about the
        release. Stage 2c must not touch it."""
        v = sync.prove_identity(
            _Sources(deezer=_Deezer(by_isrc={})),
            _rs({"title": "A", "isrc": "AAA", "source": "deezer",
                 "artist_id": "77", "credited_artist_ids": ["77", "88"]},
                {"title": "B", "isrc": "BBB", "source": "deezer",
                 "artist_id": "77"}), "deezer")
        self.assertEqual(v.artist_id, "77")
        self.assertTrue(v.is_proved)

    def test_the_row_keeps_the_FIRST_credited_artist_as_its_identity(self):
        """`artist_id` is unchanged by this and stays the credit's first
        entry -- what beets writes as the album artist. Pinned because the
        whole rule rests on it: Moby not The Void Pacific Choir, Grieg not
        Andsnes, Vangelis not Irene Papas."""
        release = referenceset.normalize(
            {"title": "T", "isrc": "AAA", "artist_id": "mb-moby",
             "credited_artist_ids": ["mb-moby", "mb-choir"]})
        self.assertEqual(release["artist_id"], "mb-moby")
        self.assertEqual(release["credited_artist_ids"],
                         ["mb-moby", "mb-choir"])

    def test_a_one_entry_credit_is_not_sent_at_all(self):
        """Presence is the test, so a single-entry list would make it a
        question about length at every call site instead of one."""
        release = referenceset.normalize(
            {"title": "T", "isrc": "AAA", "artist_id": "mb-x",
             "credited_artist_ids": ["mb-x"]})
        self.assertNotIn("credited_artist_ids", release)


class Stage2bLeavesCollisionsAloneTest(unittest.TestCase):
    """A COLLISION is not a tie, and §5.8 forbids resolving it.

    A tie is two ids holding ONE fact each: nothing is proved, nothing leads,
    and today the id is dropped. A collision is two ids each holding TWO OR
    MORE facts — §5.8 and R15 read that as a name that genuinely resolves to
    two verified artists, "not a refusal, and never a silent pick". Choosing
    between them on title overlap would fuse two artists into one row, which
    is the defect this whole design exists to remove.

    Stage 2b originally ran on every refusal with two candidates, which
    included this one. Caught by re-reading §5.8 while documenting the build.
    """

    def _collision_sources(self, catalogue):
        # Four releases: two ISRCs resolving to 11, two to 22. Each candidate
        # reaches MIN_CORROBORATION, so `corroborate` refuses on COLLISION.
        return _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"A1": {"artist_id": 11}, "A2": {"artist_id": 11},
                     "B1": {"artist_id": 22}, "B2": {"artist_id": 22}},
            catalogue=catalogue))

    _RELEASES = ({"title": "Alpha", "isrc": "A1"},
                 {"title": "Beta", "isrc": "A2"},
                 {"title": "Gamma", "isrc": "B1"},
                 {"title": "Delta", "isrc": "B2"})

    def test_a_collision_is_left_refused_even_when_overlap_would_decide(self):
        sources = self._collision_sources(
            {11: ["Alpha", "Beta", "Gamma", "Delta"], 22: ["Nothing"]})
        v = sync.prove_identity(sources, _rs(*self._RELEASES), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertIn("two candidates are corroborated", v.reason)

    def test_a_collision_is_not_even_probed(self):
        """Not merely undecided — unasked. The requests would be spent to
        reach a conclusion the design forbids acting on."""
        client = _DeezerWithCatalogue(
            by_isrc={"A1": {"artist_id": 11}, "A2": {"artist_id": 11},
                     "B1": {"artist_id": 22}, "B2": {"artist_id": 22}},
            catalogue={11: ["Alpha"], 22: []})
        sync.prove_identity(_Sources(deezer=client),
                            _rs(*self._RELEASES), "deezer")
        self.assertNotIn("list_albums", [c[0] for c in client.calls])

    def test_a_genuine_tie_still_resolves(self):
        """The guard must be about CORROBORATION, not about switching stage 2b
        off — this is the mutation that would otherwise pass."""
        sources = _Sources(deezer=_DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 22}},
            catalogue={11: ["Alpha", "Beta"], 22: []}))
        v = sync.prove_identity(
            sources, _rs({"title": "Alpha", "isrc": "AAA"},
                         {"title": "Beta", "isrc": "BBB"}), "deezer")
        self.assertTrue(v.is_overlap)
        self.assertEqual(v.artist_id, "11")


class Stage3LoneProvisionalTest(unittest.TestCase):
    """Level 3 on a LONE PROVISIONAL — the route §5.6 specifies and nothing built.

    5.6: an id is accepted on two independent reference releases "or when one
    resolves *and* that release's tracklist agrees with ours", and it names
    **the single-album owned artist** as a population where that path "must be
    built as one". 5.7.2's gating table says the same from the other side:
    `provisional` "needs a catalogue comparison — one fact, and stage 1b can
    never supply a second".

    Stage 2b deliberately declined this, because un-quarantining a lone
    provisional "rests on a signal measured at 80.9%". That 80.9% is **level
    1** on a one-album row (C80b) and the judgement was right. This spends
    **level 3**, measured at 97.3% against level 2's 68.4% (C95) — so it
    satisfies that objection rather than waiving it.

    A PROVISIONAL that is not confirmed must stay PROVISIONAL. Turning one
    into a refusal would retract a catalogue that D4 keeps deliberately
    wantable, and 0.3 forbids trading completeness for safety.
    """

    #: ONE release, so exactly one candidate answers once: corroboration 1,
    #: no rivals -> PROVISIONAL. Two would be PROVED and never reach here.
    _RELEASE = {"title": "Only One", "isrc": "AAA",
                "track_titles": ["One", "Two", "Three", "Four", "Five"],
                "track_durations": [100, 200, 300, 400, 500]}
    _OURS = [("One", 100), ("Two", 200), ("Three", 300), ("Four", 400),
             ("Five", 500)]
    _THEIRS = [("Nope", 11), ("Zip", 22), ("Nada", 33), ("Zilch", 44),
               ("None", 55)]

    def _client(self, catalogue=None, tracks=None, **kw):
        return _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}},
            catalogue=catalogue if catalogue is not None else {11: ["Only One"]},
            tracks_by_album=tracks if tracks is not None else {},
            **kw)

    def test_a_lone_provisional_is_CONFIRMED_by_its_own_tracklist(self):
        c = self._client(tracks={"11:Only One": self._OURS})
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertTrue(v.is_proved)
        self.assertEqual(v.artist_id, "11")
        self.assertEqual(v.stage, identityproof.STAGE_TRACKLIST)

    def test_the_confirmation_stamps_overlap_and_NEVER_proved(self):
        """'proved' means two independent reference releases. Collapsing this
        into it would silently redefine every figure measured against
        origin='proved'."""
        c = self._client(tracks={"11:Only One": self._OURS})
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertEqual(sync._origin_for(v), artistresolve.ORIGIN_OVERLAP)
        self.assertNotEqual(sync._origin_for(v), artistresolve.ORIGIN_PROVED)

    def test_a_disagreeing_tracklist_leaves_the_PROVISIONAL_standing(self):
        """Not a refusal. The one fact that made it provisional is unchanged;
        all that failed is the attempt to add a second."""
        c = self._client(tracks={"11:Only One": self._THEIRS})
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertEqual(v.artist_id, "11")

    def test_an_outage_leaves_the_provisional_standing(self):
        """C86's rule, one level up: a catalogue we could not read has not
        disagreed. An outage must never become a verdict either way."""
        c = self._client(catalogue_raises=SourceUnavailable("503"))
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertEqual(v.status, identityproof.PROVISIONAL)

    def test_no_shared_title_means_no_tracklist_fetch(self):
        """With no shared title there is no release to compare, and finding
        one would be a name search."""
        c = self._client(catalogue={11: ["Something Else"]})
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertNotIn("fetch_tracks", [call[0] for call in c.calls])

    def test_below_the_track_floor_it_abstains_WITHOUT_paying_a_fetch(self):
        """MIN_TRACKS_TO_COMPARE is 5 and the reference set cannot reach it,
        so the answer is known before any request. This is the 28.7% of
        single-album artists that carry 1-4 comparable tracks."""
        short = {"title": "Only One", "isrc": "AAA",
                 "track_titles": ["One", "Two"], "track_durations": [100, 200]}
        c = self._client(tracks={"11:Only One": self._OURS})
        v = sync.prove_identity(_Sources(deezer=c), _rs(short), "deezer")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertNotIn("list_albums", [call[0] for call in c.calls])

    def test_a_title_only_tracklist_can_never_decide(self):
        """`_durationed` drops a track carrying no duration, so a title-only
        set cannot reach the floor. Level 2 is 68.4% and must not ship as a
        cheaper level 3."""
        titles_only = {"title": "Only One", "isrc": "AAA",
                       "track_titles": ["One", "Two", "Three", "Four", "Five"]}
        c = self._client(tracks={"11:Only One": self._OURS})
        v = sync.prove_identity(_Sources(deezer=c), _rs(titles_only), "deezer")
        self.assertEqual(v.status, identityproof.PROVISIONAL)
        self.assertNotIn("list_albums", [call[0] for call in c.calls])

    def test_it_does_not_fire_on_a_PROVED_verdict(self):
        """Two independent releases is already proof, and no request can
        improve on it."""
        second = {"title": "Second", "isrc": "BBB",
                  "track_titles": ["A", "B", "C", "D", "E"],
                  "track_durations": [1, 2, 3, 4, 5]}
        c = _DeezerWithCatalogue(
            by_isrc={"AAA": {"artist_id": 11}, "BBB": {"artist_id": 11}},
            catalogue={11: ["Only One"]}, tracks_by_album={})
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE, second),
                                "deezer")
        self.assertTrue(v.is_proved)
        self.assertEqual(v.stage, "stage1")
        self.assertNotIn("list_albums", [call[0] for call in c.calls])

    def test_it_does_not_fire_when_nothing_answered(self):
        """A refusal with no candidate has no id to probe; stage 2b/3 own the
        refusal cases that do."""
        c = _DeezerWithCatalogue(by_isrc={}, catalogue={11: ["Only One"]})
        v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertNotIn("list_albums", [call[0] for call in c.calls])

    def test_the_gate_is_not_ENTERED_for_a_refusal(self):
        """Pinned with a spy, not with a request count.

        A refusal carries no `artist_id` (`identityproof.refuse` sets only
        status and reason), so widening the status check to "anything not
        PROVED" changes no observable outcome in these fakes — it just hands
        `None` to `_catalogue_titles` and asks the live client for artist
        `None`. That is a latent defect a behavioural assertion cannot see,
        which is exactly the kind this suite exists to pin.
        """
        calls = []
        real = sync._stage3_lone_provisional

        def spy(*a, **kw):
            calls.append(a[3])
            return real(*a, **kw)

        c = _DeezerWithCatalogue(by_isrc={}, catalogue={11: ["Only One"]})
        with patch.object(sync, "_stage3_lone_provisional", spy):
            v = sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE),
                                    "deezer")
        self.assertEqual(v.status, identityproof.REFUSED)
        self.assertEqual(calls, [], "the gate must not be entered on a refusal")

    def test_the_gate_IS_entered_for_a_lone_provisional(self):
        """The other half of the spy: a guard with no call site is this
        project's most repeated defect (C70, C122, C131)."""
        calls = []
        real = sync._stage3_lone_provisional

        def spy(*a, **kw):
            calls.append(a[3])
            return real(*a, **kw)

        c = self._client(tracks={"11:Only One": self._OURS})
        with patch.object(sync, "_stage3_lone_provisional", spy):
            sync.prove_identity(_Sources(deezer=c), _rs(self._RELEASE), "deezer")
        self.assertEqual(calls, ["11"])
