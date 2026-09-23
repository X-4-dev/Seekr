"""The source-direct reads, and the one contract every caller depends on.

`sourcelookup` exists so `main.py`'s endpoints and the in-process scan run the
SAME code rather than two copies of it — which is what the CLI deprecation was
about in the first place. So the thing worth pinning here is not "does it
parse a URL" but the three-way outcome every function promises:

    a body   the source answered and holds this record
    None     the source answered and holds no such record
    raise    the lookup did not complete

The scan records the middle one as evidence about an id (`mb_404`, a dead tag)
and the last as evidence about the network (`api_failure`, retry next run),
and an artist add can be dropped on the strength of the first. Collapsing them
— which the endpoints did for as long as they called the non-strict `get` —
makes a rate-limited hour look like a collection full of bad tags.
"""

from __future__ import annotations

import unittest

import sourcelookup
from sources import SourceUnavailable

_MBID = "8538e728-ca0b-4321-b7e5-cff6565dd4c0"
_RG = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"


class _Client:
    def __init__(self, bodies=None, *, fail=False, search=None):
        self.bodies = bodies or {}
        self.fail = fail
        self.search = search if search is not None else []
        self.calls: list = []

    def get_strict(self, path, params=None):
        self.calls.append((path, params))
        if self.fail:
            raise SourceUnavailable("down")
        return self.bodies.get(path)

    def search_artists_strict(self, query, per_page=10):
        self.calls.append((f"search:{query}", None))
        if self.fail:
            raise SourceUnavailable("down")
        return self.search


class _Always:
    """A `bodies` mapping that answers every path with the same body."""

    def __init__(self, body):
        self.body = body

    def get(self, _path):
        return self.body


class _Sources:
    def __init__(self, musicbrainz=None, deezer=None, discogs=None):
        self.musicbrainz = musicbrainz or _Client()
        self.deezer = deezer or _Client()
        self.discogs = discogs or _Client()


class ArtistLookupTest(unittest.TestCase):
    def test_a_musicbrainz_artist_comes_back_as_id_and_name(self):
        mb = _Client({f"/artist/{_MBID}": {"id": _MBID, "name": "Björk",
                                           "profile": "ignored"}})
        self.assertEqual(
            sourcelookup.musicbrainz_artist(_Sources(mb), _MBID),
            {"id": _MBID, "name": "Björk", "thumb": None,
             "detail_parts": []})

    def test_a_missing_artist_is_None_not_an_exception(self):
        self.assertIsNone(
            sourcelookup.musicbrainz_artist(_Sources(), _MBID))

    def test_an_outage_raises_rather_than_reading_as_a_miss(self):
        mb = _Client(fail=True)
        with self.assertRaises(SourceUnavailable):
            sourcelookup.musicbrainz_artist(_Sources(mb), _MBID)

    def test_a_malformed_mbid_is_refused_before_the_request(self):
        """The id is interpolated into an upstream URL path."""
        mb = _Client()
        with self.assertRaises(sourcelookup.InvalidSourceId):
            sourcelookup.musicbrainz_artist(_Sources(mb), "../../etc/passwd")
        self.assertEqual(mb.calls, [])

    def test_a_body_missing_its_name_is_a_miss(self):
        mb = _Client({f"/artist/{_MBID}": {"id": _MBID}})
        self.assertIsNone(
            sourcelookup.musicbrainz_artist(_Sources(mb), _MBID))

    def test_deezer_and_discogs_take_the_same_shape(self):
        dz = _Client({"/artist/7": {"id": 7, "name": "A"}})
        dc = _Client({"/artists/7": {"id": 7, "name": "B"}})
        srcs = _Sources(deezer=dz, discogs=dc)
        self.assertEqual(sourcelookup.deezer_artist(srcs, 7),
                         {"id": 7, "name": "A", "thumb": None,
                          "detail_parts": []})
        self.assertEqual(sourcelookup.discogs_artist(srcs, 7),
                         {"id": 7, "name": "B", "thumb": None,
                          "detail_parts": []})


class DiscogsArtistSearchTest(unittest.TestCase):
    """Choosing one hit from a ranked list — the CLI's `search_artist`.

    This had NO server-side counterpart after the deletion, and
    `matching._search_exactness_holds` was left documented as re-running
    "`search_artist`'s own exactness test" against a function that no longer
    existed. Both halves of the gate belong together or neither means anything.
    """

    def _search(self, *hits):
        return _Sources(discogs=_Client(search=[
            {"discogs_id": i, "name": n} for i, n in hits]))

    def test_one_exact_hit_resolves(self):
        got = sourcelookup.search_discogs_artist(
            self._search((1, "Radiohead"), (2, "Radiohead Covers Band")),
            "Radiohead")
        self.assertEqual(got["discogs_id"], 1)

    def test_the_disambiguation_suffix_is_ignored_on_both_sides(self):
        """Otherwise a disambiguated artist is unfindable: the folder carries
        no suffix and Discogs' entry does."""
        got = sourcelookup.search_discogs_artist(
            self._search((9, "Savage (2)")), "Savage")
        self.assertEqual(got["discogs_id"], 9)

    def test_two_same_named_artists_refuse_rather_than_pick_the_first(self):
        """Preferring the suffix-free entry monitors the wrong artist whenever
        the collection's album belongs to the disambiguated one — and then its
        whole catalogue floods the wanted list."""
        self.assertIsNone(sourcelookup.search_discogs_artist(
            self._search((1, "Savage"), (2, "Savage (2)")), "Savage"))

    def test_no_exact_hit_falls_back_to_the_top_result(self):
        """A guess, and the caller knows it: `resolve_from_name` re-tests the
        name and records origins={"discogs_id": "name"}."""
        got = sourcelookup.search_discogs_artist(
            self._search((5, "Something Else")), "Nobody At All")
        self.assertEqual(got["discogs_id"], 5)

    def test_no_results_at_all_is_None(self):
        self.assertIsNone(
            sourcelookup.search_discogs_artist(self._search(), "Nobody"))

    def test_an_outage_raises_rather_than_reading_as_no_such_artist(self):
        """The distinction `search_artists` cannot make: it returns [] for
        both, and the scan records an empty result as "this folder names
        nobody"."""
        with self.assertRaises(SourceUnavailable):
            sourcelookup.search_discogs_artist(
                _Sources(discogs=_Client(fail=True)), "Radiohead")


class ReleaseGroupXrefTest(unittest.TestCase):
    def _rg(self, *urls):
        return {f"/release-group/{_RG}": {
            "id": _RG, "title": "Forever",
            "relations": [{"type": "free streaming", "url": {"resource": u}}
                          for u in urls]}}

    def test_it_extracts_each_namespace_into_its_own_field(self):
        got = sourcelookup.musicbrainz_release_group_xref(
            _Sources(_Client(self._rg(
                "https://www.deezer.com/album/8244766",
                "https://www.discogs.com/master/751852",
                "https://www.discogs.com/release/21070"))), _RG)
        self.assertEqual(got["deezer_album_id"], 8244766)
        self.assertEqual(got["discogs_master_id"], 751852)
        self.assertEqual(got["discogs_release_id"], 21070)

    def test_a_master_link_never_populates_the_release_id(self):
        """Two different id spaces that overlap: master 21070 and release
        21070 are unrelated records, so conflating them binds the wrong row."""
        got = sourcelookup.musicbrainz_release_group_xref(
            _Sources(_Client(self._rg(
                "https://www.discogs.com/master/21070"))), _RG)
        self.assertEqual(got["discogs_master_id"], 21070)
        self.assertIsNone(got["discogs_release_id"])

    def test_locale_prefixes_and_title_slugs_are_tolerated(self):
        got = sourcelookup.musicbrainz_release_group_xref(
            _Sources(_Client(self._rg(
                "https://www.deezer.com/en/album/8244766",
                "https://www.discogs.com/de/master/751852-Artist-Title"))),
            _RG)
        self.assertEqual(got["deezer_album_id"], 8244766)
        self.assertEqual(got["discogs_master_id"], 751852)

    def test_a_release_group_with_no_links_answers_nulls_not_a_miss(self):
        """"This cannot be bridged" is an answer. Reporting it as a miss reads
        to the caller as a bad id."""
        got = sourcelookup.musicbrainz_release_group_xref(
            _Sources(_Client(self._rg())), _RG)
        self.assertIsNotNone(got)
        self.assertIsNone(got["deezer_album_id"])

    def test_an_unknown_release_group_is_a_miss(self):
        self.assertIsNone(
            sourcelookup.musicbrainz_release_group_xref(_Sources(), _RG))


class ArtistLinksTest(unittest.TestCase):
    """`musicbrainz_artist_links`: the twin-merge pass's identity evidence."""

    def _artist(self, *urls, answer_id=_MBID):
        return {f"/artist/{_MBID}": {
            "id": answer_id, "name": "X",
            "relations": [{"type": "discogs", "url": {"resource": u}}
                          for u in urls]}}

    def test_every_linked_id_is_kept_not_just_the_first(self):
        """An artist with two Discogs pages links both; keeping the first
        would read the second as a contradiction."""
        got = sourcelookup.musicbrainz_artist_links(_Sources(_Client(
            self._artist("https://www.discogs.com/artist/393688",
                         "https://www.discogs.com/artist/1292826-Name",
                         "https://www.deezer.com/fr/artist/94519"))), _MBID)
        self.assertEqual(got["discogs_ids"], [393688, 1292826])
        self.assertEqual(got["deezer_ids"], [94519])

    def test_a_master_or_release_link_is_not_an_artist_link(self):
        got = sourcelookup.musicbrainz_artist_links(_Sources(_Client(
            self._artist("https://www.discogs.com/master/21070",
                         "https://www.discogs.com/release/21070",
                         "https://www.deezer.com/album/5"))), _MBID)
        self.assertEqual(got["discogs_ids"], [])
        self.assertEqual(got["deezer_ids"], [])

    def test_the_id_is_the_one_mb_answers_with(self):
        """A merged-away MBID answers with the artist it was merged into."""
        other = "0d23ca32-6136-4522-8cc2-1b624d0ea2d1"
        got = sourcelookup.musicbrainz_artist_links(
            _Sources(_Client(self._artist(answer_id=other))), _MBID)
        self.assertEqual(got["id"], other)

    def test_it_asks_for_url_rels(self):
        client = _Client(self._artist())
        sourcelookup.musicbrainz_artist_links(_Sources(client), _MBID)
        self.assertEqual(client.calls, [(f"/artist/{_MBID}",
                                         {"inc": "url-rels"})])

    def test_the_three_way_contract(self):
        self.assertIsNone(sourcelookup.musicbrainz_artist_links(
            _Sources(), _MBID))
        with self.assertRaises(SourceUnavailable):
            sourcelookup.musicbrainz_artist_links(
                _Sources(_Client(fail=True)), _MBID)
        with self.assertRaises(sourcelookup.InvalidSourceId):
            sourcelookup.musicbrainz_artist_links(_Sources(), "4820166")


class AlbumLookupTest(unittest.TestCase):
    def test_a_musicbrainz_release_translates_to_its_release_group(self):
        """beets writes a release id; seekr stores release groups."""
        mb = _Client({f"/release/{_MBID}": {
            "id": _MBID, "title": "Kid A", "release-group": {"id": _RG}}})
        self.assertEqual(
            sourcelookup.musicbrainz_release(_Sources(mb), _MBID),
            {"id": _MBID, "title": "Kid A", "release_group_id": _RG})

    def test_a_release_with_no_release_group_is_a_miss(self):
        mb = _Client({f"/release/{_MBID}": {"id": _MBID, "title": "Kid A"}})
        self.assertIsNone(sourcelookup.musicbrainz_release(_Sources(mb), _MBID))

    def test_a_standalone_discogs_release_reports_a_null_master(self):
        """Seekr stores masters, so there is nothing to match it against —
        which the caller has to be able to see."""
        dc = _Client({"/releases/5": {"id": 5, "title": "X", "master_id": 0}})
        got = sourcelookup.discogs_release(_Sources(discogs=dc), 5)
        self.assertIsNone(got["master_id"])

    def test_a_deezer_album_comes_back_as_id_and_title(self):
        dz = _Client({"/album/4242": {"id": 4242, "title": "Geogaddi"}})
        self.assertEqual(sourcelookup.deezer_album(_Sources(deezer=dz), 4242),
                         {"id": 4242, "title": "Geogaddi"})


class ArtistLookupPresentationTest(unittest.TestCase):
    """The Add page's result row needs a picture and a subtitle, and these are
    the only three functions that fetch an artist by id. The keys are additive:
    the scan's callers read "id" and "name" and are blind to the rest."""

    def test_musicbrainz_carries_detail_parts_and_no_thumb(self):
        mb = _Client({f"/artist/{_MBID}": {
            "id": _MBID, "name": "Nirvana", "type": "Group",
            "area": {"name": "United States"},
            "disambiguation": "1980s Seattle grunge band",
        }})
        found = sourcelookup.musicbrainz_artist(_Sources(musicbrainz=mb), _MBID)
        self.assertIsNone(found["thumb"])   # MB holds no artist images
        self.assertEqual(found["detail_parts"],
                         ["Group", "United States", "1980s Seattle grunge band"])

    def test_discogs_carries_the_primary_thumb_and_no_detail(self):
        dc = _Client({"/artists/125246": {
            "id": 125246, "name": "Savage (2)",
            "images": [{"type": "secondary", "uri150": "no.jpg"},
                       {"type": "primary", "uri150": "yes.jpg"}],
        }})
        found = sourcelookup.discogs_artist(_Sources(discogs=dc), 125246)
        self.assertEqual(found["thumb"], "yes.jpg")
        self.assertEqual(found["detail_parts"], [])

    def test_deezer_carries_a_thumb_and_an_album_count(self):
        dz = _Client({"/artist/1424": {
            "id": 1424, "name": "Savage", "picture_small": "s.jpg",
            "nb_album": 12,
        }})
        found = sourcelookup.deezer_artist(_Sources(deezer=dz), 1424)
        self.assertEqual(found["thumb"], "s.jpg")
        self.assertEqual(found["detail_parts"], ["12 albums"])

    def test_a_body_missing_every_optional_field_still_shapes(self):
        # The keys must be present and typed even when the source says nothing:
        # the template indexes them unconditionally.
        dz = _Client({"/artist/1424": {"id": 1424, "name": "Bare"}})
        found = sourcelookup.deezer_artist(_Sources(deezer=dz), 1424)
        self.assertIsNone(found["thumb"])
        self.assertEqual(found["detail_parts"], [])

    def test_a_miss_is_still_none_and_carries_no_keys(self):
        dz = _Client({})
        self.assertIsNone(sourcelookup.deezer_artist(_Sources(deezer=dz), 1424))


class MalformedBodyTest(unittest.TestCase):
    """A body that parsed as JSON but is not a record reads as a miss.

    `get_strict` promises "the source answered", not "the source answered in
    the shape we expect". A JSON array -- an edge/WAF error page, an endpoint
    that changed shape -- is truthy, so the old `if not body` let it through
    and the next `body.get(...)` raised AttributeError. That is not
    SourceUnavailable, so it escaped `main.py`'s and `web.py`'s handlers and
    500'd the route; on the Add page's htmx partial a 500 means no swap at
    all, so the operator saw nothing whatsoever.
    """

    _JUNK = ([{"id": 1, "name": "x"}], "a string", 42, [], {})

    def test_every_artist_lookup_treats_a_non_object_as_a_miss(self):
        for body in self._JUNK:
            for name, call in (
                ("musicbrainz", lambda s: sourcelookup.musicbrainz_artist(
                    s, _MBID)),
                ("deezer", lambda s: sourcelookup.deezer_artist(s, 1424)),
                ("discogs", lambda s: sourcelookup.discogs_artist(s, 125246)),
            ):
                with self.subTest(body=body, source=name):
                    client = _Client()
                    client.bodies = _Always(body)
                    self.assertIsNone(call(_Sources(
                        musicbrainz=client, deezer=client, discogs=client)))

    def test_every_album_lookup_treats_a_non_object_as_a_miss(self):
        for body in self._JUNK:
            for name, call in (
                ("mb_release", lambda s: sourcelookup.musicbrainz_release(
                    s, _MBID)),
                ("mb_xref",
                 lambda s: sourcelookup.musicbrainz_release_group_xref(s, _RG)),
                ("discogs_release",
                 lambda s: sourcelookup.discogs_release(s, 1)),
                ("deezer_album", lambda s: sourcelookup.deezer_album(s, 1)),
            ):
                with self.subTest(body=body, source=name):
                    client = _Client()
                    client.bodies = _Always(body)
                    self.assertIsNone(call(_Sources(
                        musicbrainz=client, deezer=client, discogs=client)))


if __name__ == "__main__":
    unittest.main()
