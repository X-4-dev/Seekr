"""Tests for the Last.fm tag and similar-artists importers.

Covers three layers without any network:
  - LastfmClient.top_artists_for_tag / similar_artists response parsing (mbid
    handling, null tolerance, limit clamping) with get_json stubbed.
  - lane_count / per-IP floor selection, matching the other source clients.
  - import_lastfm_tag / import_lastfm_similar orchestration: mbid-only filtering
    and the added/already_existing/no_mbid/failed tally, with add_and_sync_artist
    stubbed. Both importers share _import_artist_list, so the similar tests focus
    on the seed-label difference and re-confirm the shared mechanics.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sync
from sources import SourceUnavailable
from sources.lastfm import LastfmClient


def _ids(entries):
    """Project importer entries to the fields these tests are about.

    A4 widened the entry dicts with `tags` and `seed_artist` (the reference
    set the importers used to discard). These tests are about name/mbid
    parsing, offsets and null tolerance -- the new keys have their own
    coverage in tests/test_importer_reference_sets.py -- so they compare the
    projection rather than the whole dict.
    """
    return [{"name": e["name"], "mbid": e["mbid"]} for e in entries]


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


class TopArtistsParseTest(unittest.TestCase):
    def _client(self) -> LastfmClient:
        return LastfmClient("key", "ua")

    def test_parses_name_and_mbid(self):
        c = self._client()
        payload = {"topartists": {"artist": [
            {"name": "Slowdive", "mbid": "abc-123"},
            {"name": "Ride", "mbid": "def-456"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze", 25)
        self.assertEqual(_ids(out), [
            {"name": "Slowdive", "mbid": "abc-123"},
            {"name": "Ride", "mbid": "def-456"},
        ])

    def test_empty_mbid_becomes_none(self):
        c = self._client()
        payload = {"topartists": {"artist": [{"name": "Nobody", "mbid": ""}]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze")
        self.assertEqual(_ids(out), [{"name": "Nobody", "mbid": None}])

    def test_drops_nameless_entries(self):
        c = self._client()
        payload = {"topartists": {"artist": [
            {"name": "", "mbid": "x"},
            {"mbid": "y"},
            "garbage",
            {"name": "Real", "mbid": "z"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze")
        self.assertEqual(_ids(out), [{"name": "Real", "mbid": "z"}])

    def test_missing_or_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, {}, {"topartists": None}, {"topartists": {}},
                        {"topartists": {"artist": None}},
                        {"topartists": {"artist": {}}}):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.top_artists_for_tag("x"), [], payload)

    def test_blank_tag_short_circuits(self):
        c = self._client()
        with patch.object(c, "get_json") as gj:
            self.assertEqual(c.top_artists_for_tag("   "), [])
        gj.assert_not_called()

    def test_request_params(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return {"topartists": {"artist": []}}

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_artists_for_tag("post-rock", 25)
        self.assertEqual(seen["params"]["method"], "tag.gettopartists")
        self.assertEqual(seen["params"]["tag"], "post-rock")
        self.assertEqual(seen["params"]["api_key"], "key")
        self.assertEqual(seen["params"]["format"], "json")
        self.assertEqual(seen["params"]["limit"], 25)
        # A window inside the first page is not a paged request at all — the
        # `page` param only appears once it has to.
        self.assertNotIn("page", seen["params"])

    def test_offset_skips_and_windows(self):
        """offset drops the first N ranked artists and limit windows the rest,
        so the caller reaches lesser-known artists further down the list."""
        c = self._client()
        payload = {"topartists": {"artist": [
            {"name": f"A{i}", "mbid": f"m{i}"} for i in range(10)
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze", 3, offset=2)
        self.assertEqual(_ids(out), [
            {"name": "A2", "mbid": "m2"},
            {"name": "A3", "mbid": "m3"},
            {"name": "A4", "mbid": "m4"},
        ])

    def test_offset_fetches_offset_plus_limit(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["params"] = params
            return {"topartists": {"artist": []}}

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_artists_for_tag("post-rock", 20, offset=40)
        # One page, so the request must fetch far enough to include the window.
        self.assertEqual(seen["params"]["limit"], 60)

    def test_negative_offset_clamped_to_zero(self):
        c = self._client()
        payload = {"topartists": {"artist": [
            {"name": "First", "mbid": "a"}, {"name": "Second", "mbid": "b"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze", 2, offset=-5)
        self.assertEqual(_ids(out), [
            {"name": "First", "mbid": "a"}, {"name": "Second", "mbid": "b"},
        ])

    def test_offset_past_available_yields_empty(self):
        c = self._client()
        payload = {"topartists": {"artist": [
            {"name": "Only", "mbid": "a"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze", 5, offset=10)
        self.assertEqual(_ids(out), [])

    def test_enabled_flag(self):
        self.assertTrue(LastfmClient("key", "ua").enabled)
        self.assertFalse(LastfmClient("", "ua").enabled)


class TopArtistsPagingTest(unittest.TestCase):
    """tag.gettopartists is the one importer whose depth is ours to choose.

    Measured 2026-09-05 against the live API: tag "rock" reports
    ``@attr.total=126339`` over ``totalPages=127``, and page 11 returns real
    artists — so a window past rank 1000 is reachable, it just costs more than
    one request. (The other two importers are capped by the *server*: 250 for
    artist.getSimilar, 1000 for ListenBrainz's sitewide ranking. No amount of
    paging moves those.)

    These tests pin the arithmetic: which pages get asked for, and how the
    window is cut out of them.
    """

    def _client(self) -> LastfmClient:
        return LastfmClient("key", "ua")

    def _pager(self, total: int, calls: list):
        """Stub get_json serving a tag of `total` artists, one page at a time.

        Records every (page, limit) asked for in `calls`, so a test can assert
        the *request* pattern and not just the returned rows — the whole point
        of paging is which requests it does and doesn't make.
        """
        def _get(url, params=None, **kw):
            page = int(params.get("page", 1))
            per = int(params["limit"])
            calls.append((page, per))
            start = (page - 1) * per
            return {"topartists": {"artist": [
                {"name": f"A{i}", "mbid": f"m{i}"}
                for i in range(start, min(start + per, total))
            ]}}
        return _get

    def test_shallow_window_stays_a_single_request(self):
        """The default-sized import must not become 1000 rows of traffic."""
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(126339, calls)):
            out = c.top_artists_for_tag("rock", 25)
        self.assertEqual(calls, [(1, 25)])
        self.assertEqual(len(out), 25)
        self.assertEqual(out[0]["name"], "A0")

    def test_window_exactly_filling_the_first_page(self):
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(126339, calls)):
            out = c.top_artists_for_tag("rock", 1000)
        self.assertEqual(calls, [(1, 1000)])
        self.assertEqual(len(out), 1000)

    def test_deep_count_pages_through(self):
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(126339, calls)):
            out = c.top_artists_for_tag("rock", 5000)
        self.assertEqual(calls, [(p, 1000) for p in range(1, 6)])
        self.assertEqual(len(out), 5000)
        # Rank order is preserved across the page seam, which is the whole
        # contract: page 2 continues page 1, it does not restart it.
        self.assertEqual(_ids(out)[:2], [
            {"name": "A0", "mbid": "m0"}, {"name": "A1", "mbid": "m1"}])
        self.assertEqual(out[999]["name"], "A999")
        self.assertEqual(out[1000]["name"], "A1000")
        self.assertEqual(out[-1]["name"], "A4999")

    def test_ten_thousand_artists(self):
        """The case that prompted this: a tag with far more than 1000 artists."""
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(126339, calls)):
            out = c.top_artists_for_tag("rock", 10000)
        self.assertEqual(len(calls), 10)
        self.assertEqual(len(out), 10000)
        self.assertEqual(out[-1]["name"], "A9999")

    def test_deep_offset_jumps_straight_to_its_page(self):
        """A deep skip must not download everything above it."""
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(126339, calls)):
            out = c.top_artists_for_tag("rock", 25, offset=5000)
        self.assertEqual(calls, [(6, 1000)])
        self.assertEqual(_ids(out)[0], {"name": "A5000", "mbid": "m5000"})
        self.assertEqual(len(out), 25)

    def test_window_spanning_a_page_boundary(self):
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(126339, calls)):
            out = c.top_artists_for_tag("rock", 50, offset=990)
        self.assertEqual(calls, [(1, 1000), (2, 1000)])
        self.assertEqual(len(out), 50)
        self.assertEqual(out[0]["name"], "A990")
        self.assertEqual(out[-1]["name"], "A1039")

    def test_short_page_stops_paging(self):
        """A page thinner than requested is how the end of a tag announces
        itself; asking for more must not spin on empty pages."""
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(2500, calls)):
            out = c.top_artists_for_tag("obscure", 100000)
        self.assertEqual(calls, [(1, 1000), (2, 1000), (3, 1000)])
        self.assertEqual(len(out), 2500)
        self.assertEqual(out[-1]["name"], "A2499")

    def test_empty_page_stops_paging(self):
        """Exact multiple of the page size: the tag ends on a full page, so the
        stop only comes from the empty page after it."""
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(2000, calls)):
            out = c.top_artists_for_tag("obscure", 5000)
        self.assertEqual(calls, [(1, 1000), (2, 1000), (3, 1000)])
        self.assertEqual(len(out), 2000)

    def test_junk_entries_do_not_read_as_the_end_of_the_tag(self):
        """Short-page detection counts what Last.fm sent, not what parsed — a
        page carrying two nameless rows is still a full page."""
        c = self._client()
        calls: list = []

        def _get(url, params=None, **kw):
            page = int(params.get("page", 1))
            calls.append(page)
            if page > 2:
                return {"topartists": {"artist": []}}
            start = (page - 1) * 1000
            rows = [{"name": f"A{i}", "mbid": f"m{i}"}
                    for i in range(start, start + 998)]
            rows += [{"name": "", "mbid": "x"}, "garbage"]
            return {"topartists": {"artist": rows}}

        with patch.object(c, "get_json", side_effect=_get):
            out = c.top_artists_for_tag("rock", 3000)
        self.assertEqual(calls, [1, 2, 3])
        self.assertEqual(len(out), 1996)  # 998 usable per full page

    def test_failure_on_the_first_page_returns_empty(self):
        c = self._client()
        with patch.object(c, "get_json", return_value=None):
            self.assertEqual(c.top_artists_for_tag("rock", 5000), [])

    def test_failure_mid_paging_keeps_what_it_has(self):
        """A partial ranking is worth more to the importer than nothing."""
        c = self._client()
        calls: list = []

        def _get(url, params=None, **kw):
            page = int(params.get("page", 1))
            calls.append(page)
            if page == 3:
                return None  # transport failure part way down the ranking
            start = (page - 1) * 1000
            return {"topartists": {"artist": [
                {"name": f"A{i}", "mbid": f"m{i}"}
                for i in range(start, start + 1000)
            ]}}

        with patch.object(c, "get_json", side_effect=_get):
            out = c.top_artists_for_tag("rock", 5000)
        self.assertEqual(calls, [1, 2, 3])
        self.assertEqual(len(out), 2000)
        self.assertEqual(out[-1]["name"], "A1999")

    def test_deep_window_past_the_end_yields_empty(self):
        c = self._client()
        calls: list = []
        with patch.object(c, "get_json", side_effect=self._pager(2500, calls)):
            out = c.top_artists_for_tag("obscure", 25, offset=9000)
        self.assertEqual(calls, [(10, 1000)])
        self.assertEqual(out, [])


class SimilarArtistsParseTest(unittest.TestCase):
    """artist.getSimilar parsing — same shape as top_artists_for_tag but keyed
    on the `similarartists` container instead of `topartists`."""

    def _client(self) -> LastfmClient:
        return LastfmClient("key", "ua")

    def test_parses_name_and_mbid(self):
        c = self._client()
        payload = {"similarartists": {"artist": [
            {"name": "Ride", "mbid": "def-456"},
            {"name": "Lush", "mbid": "ghi-789"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("Slowdive", 25)
        self.assertEqual(_ids(out), [
            {"name": "Ride", "mbid": "def-456"},
            {"name": "Lush", "mbid": "ghi-789"},
        ])

    def test_empty_mbid_becomes_none(self):
        c = self._client()
        payload = {"similarartists": {"artist": [{"name": "Nobody", "mbid": ""}]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("Slowdive")
        self.assertEqual(_ids(out), [{"name": "Nobody", "mbid": None}])

    def test_drops_nameless_entries(self):
        c = self._client()
        payload = {"similarartists": {"artist": [
            {"name": "", "mbid": "x"},
            {"mbid": "y"},
            "garbage",
            {"name": "Real", "mbid": "z"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("Slowdive")
        self.assertEqual(_ids(out), [{"name": "Real", "mbid": "z"}])

    def test_missing_or_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, {}, {"similarartists": None}, {"similarartists": {}},
                        {"similarartists": {"artist": None}},
                        {"similarartists": {"artist": {}}},
                        {"topartists": {"artist": [{"name": "X"}]}}):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.similar_artists("x"), [], payload)

    def test_blank_artist_short_circuits(self):
        c = self._client()
        with patch.object(c, "get_json") as gj:
            self.assertEqual(c.similar_artists("   "), [])
        gj.assert_not_called()

    def test_request_params_and_limit_clamp(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return {"similarartists": {"artist": []}}

        with patch.object(c, "get_json", side_effect=_capture):
            c.similar_artists("Radiohead", 99999)
        self.assertEqual(seen["params"]["method"], "artist.getSimilar")
        self.assertEqual(seen["params"]["artist"], "Radiohead")
        self.assertEqual(seen["params"]["api_key"], "key")
        self.assertEqual(seen["params"]["format"], "json")
        # Clamped to SIMILAR_MAX -- Last.fm's ceiling, not ours. Measured
        # 2026-09-05: limit=1000 and limit=5000 both return exactly 250, so
        # asking for more only misleads the caller about what it can get.
        self.assertEqual(seen["params"]["limit"], 250)

    def test_never_pages_because_the_endpoint_does_not(self):
        """artist.getSimilar ignores `page` (measured: page=2 returns the same
        250 rows as page 1), so the client must not pretend otherwise."""
        c = self._client()
        calls = []

        def _capture(url, params=None, **kw):
            calls.append(params)
            return {"similarartists": {"artist": [
                {"name": f"S{i}", "mbid": f"m{i}"} for i in range(250)
            ]}}

        with patch.object(c, "get_json", side_effect=_capture):
            out = c.similar_artists("Radiohead", 5000)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("page", calls[0])
        self.assertEqual(len(out), 250)

    def test_window_past_the_ceiling_yields_nothing(self):
        c = self._client()
        payload = {"similarartists": {"artist": [
            {"name": f"S{i}", "mbid": f"m{i}"} for i in range(250)
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.similar_artists("Radiohead", 25, offset=250), [])

    def test_offset_skips_and_windows(self):
        """artist.getSimilar does not paginate, so offset fetches enough and
        slices — dropping the most-similar N to surface lesser-known artists."""
        c = self._client()
        payload = {"similarartists": {"artist": [
            {"name": f"S{i}", "mbid": f"m{i}"} for i in range(10)
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("Slowdive", 3, offset=2)
        self.assertEqual(_ids(out), [
            {"name": "S2", "mbid": "m2"},
            {"name": "S3", "mbid": "m3"},
            {"name": "S4", "mbid": "m4"},
        ])

    def test_offset_fetches_offset_plus_limit(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["params"] = params
            return {"similarartists": {"artist": []}}

        with patch.object(c, "get_json", side_effect=_capture):
            c.similar_artists("Radiohead", 20, offset=40)
        self.assertEqual(seen["params"]["limit"], 60)

    def test_offset_plus_limit_capped_at_max(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["params"] = params
            return {"similarartists": {"artist": []}}

        with patch.object(c, "get_json", side_effect=_capture):
            c.similar_artists("Radiohead", 50, offset=240)
        self.assertEqual(seen["params"]["limit"], 250)  # capped at SIMILAR_MAX

    def test_negative_offset_clamped_to_zero(self):
        c = self._client()
        payload = {"similarartists": {"artist": [
            {"name": "First", "mbid": "a"}, {"name": "Second", "mbid": "b"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("Slowdive", 2, offset=-5)
        self.assertEqual(_ids(out), [
            {"name": "First", "mbid": "a"}, {"name": "Second", "mbid": "b"},
        ])


class TopTracksParseTest(unittest.TestCase):
    """artist.getTopTracks parsing — mirrors TopArtistsParseTest: request
    params, mbid-over-name keying, null tolerance, and the never-raises
    contract (popularity is discovery data)."""

    def _client(self) -> LastfmClient:
        return LastfmClient("key", "ua")

    def _capture(self, payload):
        seen = {}

        def _fake(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return payload

        return seen, _fake

    def test_request_params_and_limit_clamp(self):
        c = self._client()
        seen, fake = self._capture({"toptracks": {"track": []}})
        with patch.object(c, "get_json", side_effect=fake):
            c.top_tracks(name="Slowdive", limit=99999)
        self.assertEqual(seen["params"]["method"], "artist.gettoptracks")
        self.assertEqual(seen["params"]["artist"], "Slowdive")
        self.assertEqual(seen["params"]["api_key"], "key")
        self.assertEqual(seen["params"]["format"], "json")
        self.assertEqual(seen["params"]["autocorrect"], 1)
        # top_tracks is a single un-paged request, so PAGE_SIZE is also
        # its ceiling.
        self.assertEqual(seen["params"]["limit"], 1000)

    def test_mbid_preferred_over_name(self):
        c = self._client()
        seen, fake = self._capture({"toptracks": {"track": []}})
        with patch.object(c, "get_json", side_effect=fake):
            c.top_tracks(mbid="abc-123", name="Slowdive")
        self.assertEqual(seen["params"]["mbid"], "abc-123")
        self.assertNotIn("artist", seen["params"])

    def test_no_identifiers_short_circuits(self):
        c = self._client()
        with patch.object(c, "get_json") as gj:
            self.assertEqual(c.top_tracks(), [])
            self.assertEqual(c.top_tracks(name="   "), [])
        gj.assert_not_called()

    def test_titles_in_order_with_1_based_ranks(self):
        c = self._client()
        payload = {"toptracks": {"track": [
            {"name": "Alison"},
            {"name": "When the Sun Hits"},
            {"name": "Sugar for the Pill"},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(name="Slowdive", limit=3)
        self.assertEqual([t.title for t in out],
                         ["Alison", "When the Sun Hits", "Sugar for the Pill"])
        self.assertEqual([t.rank for t in out], [1, 2, 3])

    def test_drops_nameless_and_garbage_entries(self):
        c = self._client()
        payload = {"toptracks": {"track": [
            {"name": ""},
            "garbage",
            {"nomame": "x"},
            {"name": "  Real  "},
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(name="X")
        self.assertEqual([(t.title, t.rank) for t in out], [("Real", 1)])

    def test_missing_or_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, {}, {"toptracks": None}, {"toptracks": {}},
                        {"toptracks": {"track": None}},
                        {"toptracks": {"track": "garbage"}},
                        {"error": 6, "message": "artist not found"}):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.top_tracks(name="x"), [], payload)


# ---------------------------------------------------------------------------
# Lane / rate-floor configuration
# ---------------------------------------------------------------------------


class LaneConfigTest(unittest.TestCase):
    PROXY = dict(proxy_url="http://p:3128", rate_limit_profile="proxy", proxy_ip_count=6)

    def test_default_mode_single_lane(self):
        c = LastfmClient("k", "ua")
        self.assertEqual(len(c._pool._lanes), 1)

    def test_proxy_mode_n_lanes(self):
        c = LastfmClient("k", "ua", **self.PROXY)
        self.assertEqual(len(c._pool._lanes), 6)


# ---------------------------------------------------------------------------
# import_lastfm_tag orchestration
# ---------------------------------------------------------------------------


class _FakeLastfm:
    def __init__(self, artists):
        self._artists = artists

    def top_artists_for_tag(self, tag, limit, *, offset=0):
        return self._artists[offset:offset + limit]

    def similar_artists(self, artist, limit, *, offset=0):
        return self._artists[offset:offset + limit]


def _candidate(mb_id, name="Culture Shock", score=100, *, exact=True,
               disambiguation=""):
    return {"mb_id": mb_id, "name": name, "score": score, "exact": exact,
            "disambiguation": disambiguation}


class _FakeResolver:
    """Stub for musicbrainz/deezer/discogs that returns a fixed value.

    The MB anchor path searches for candidates rather than resolving, so a
    fixed `return_value` is presented as exactly one exact-name candidate —
    the unambiguous case, which is what every mb_rv= test means. Pass
    `candidates` explicitly to model MusicBrainz holding several distinct
    artists of one name.
    """

    def __init__(self, return_value=None, candidates=None, rg_counts=None):
        self._rv = return_value
        self._candidates = candidates
        # Release-group counts per MB id for the anchor guard's catalogue
        # probe. The default gives every candidate the SAME real catalogue,
        # which is what "genuinely two artists share this name" looks like —
        # so a test that just lists two candidates still means what it used
        # to mean. Tests that want one to be a parody set it explicitly.
        self._rg_counts = rg_counts or {}
        self.count_calls: list[str] = []

    def resolve_artist(self, name):
        return self._rv

    def search_artist_candidates(self, name):
        if self._candidates is not None:
            return list(self._candidates)
        return [_candidate(self._rv, name)] if self._rv else []

    def release_group_count(self, mb_id):
        self.count_calls.append(mb_id)
        return self._rg_counts.get(mb_id, 25)


# What migration m032 seeds the artist_blocks table with, folded the way the
# gate folds a candidate name. Derived from the migration rather than retyped,
# so a change to the seed cannot leave these tests asserting a list nothing
# ships.
def _seeded_blocks():
    import sqlite3
    import migrations
    conn = sqlite3.connect(":memory:")
    try:
        migrations.run(conn)
        rows = conn.execute(
            "SELECT match_key, mb_id FROM artist_blocks").fetchall()
    finally:
        conn.close()
    return (frozenset(k for k, _ in rows if k),
            frozenset(i for _, i in rows if i))


_SEEDED_BLOCKS = _seeded_blocks()


class _FakeDb:
    """Minimal db stand-in for the importer's wanted-marking path.

    Records which artist ids the importer flagged wanted so tests can assert
    a monitor-all import actually lands albums on the Wanted page.
    """

    def __init__(self, needs_track_sync=False, blocks=None):
        self._needs_track_sync = needs_track_sync
        self.wanted_calls = []
        self.monitor_calls = []
        # The blocklist the pre-pool gate reads (m032). Defaults to the names
        # the migration seeds, so a test that says nothing about blocking sees
        # the behaviour a fresh install has.
        self._blocks = _SEEDED_BLOCKS if blocks is None else blocks
        self.held: list = []

    def blocked_artist_keys(self):
        return self._blocks

    def add_local_artist(self, name):
        """A blocked entry is HELD as a local placeholder now, not dropped."""
        self.held.append(name)
        return (900 + self.held.index(name), True)

    def artist_needs_track_sync(self, artist_id):
        return self._needs_track_sync

    def artists_by_normalized_name(self, normalized_name):
        # Reporting only for the ambiguity report; never part of a decision.
        return []

    def get_setting(self, key):
        # The importer resolves its worker default through settings.resolve,
        # which consults the settings table; the fake has no overrides.
        return None

    def set_monitor_mode(self, artist_id, monitor_mode):
        self.monitor_calls.append((artist_id, monitor_mode))
        return True

    def set_wanted_for_artist(self, artist_id, wanted):
        self.wanted_calls.append((artist_id, wanted))


class ImportLastfmTagTest(unittest.TestCase):
    def _sources(self, artists, *, mb_rv=None, dz_rv=None, dc_rv=None):
        """Build a sources stub. mb_rv/dz_rv/dc_rv set the return value of each
        source's resolve_artist for tests that exercise the no-MBID fallback."""
        return SimpleNamespace(
            lastfm=_FakeLastfm(artists),
            musicbrainz=_FakeResolver(mb_rv),
            deezer=_FakeResolver(dz_rv),
            discogs=_FakeResolver(dc_rv),
        )

    def test_an_identity_with_no_releases_is_reported_not_added(self):
        # add_and_sync_artist drops a row whose sync succeeded and found nothing
        # (the identity has no catalogue, so the name resolved to the wrong
        # entity). The importer must tally that as its own outcome: counting it
        # as "added" tells the operator they gained an artist they did not, and
        # folding it into no_mbid would say nothing resolved when something did.
        artists = [{"name": "Real", "mbid": "uuid-1"},
                   {"name": "Shell", "mbid": "uuid-2"}]

        def _fake_add(sources, db, **kw):
            if kw["name"] == "Shell":
                return {"status": "empty", "existed_by": None, "artist_id": 9,
                        "albums_synced": 0, "tracks_fetched": 0}
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 3, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["added_names"], ["Real"])
        self.assertEqual(summary["empty"], 1)
        self.assertEqual(summary["empty_names"], ["Shell"])
        self.assertEqual(summary["no_mbid"], 0)
        self.assertEqual(summary["failed"], 0)

    def test_importers_ask_for_the_empty_resolution_guard(self):
        # The guard is opt-in, so an importer that forgets to ask for it goes on
        # creating shell rows. Assert the request is actually made.
        artists = [{"name": "Real", "mbid": "uuid-1"}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 1, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
            )
        self.assertTrue(calls[0].get("drop_if_empty"))

    def test_no_mbid_falls_through_to_no_mbid_bucket_when_all_resolvers_fail(self):
        # An artist without a LastFM-supplied MBID is tried against all three
        # source resolvers; if all return None it lands in no_mbid, never added.
        artists = [
            {"name": "Has", "mbid": "uuid-1"},
            {"name": "Missing", "mbid": None},
        ]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        # All resolvers return None (default _FakeResolver behaviour).
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
            )
        self.assertEqual(summary["requested"], 2)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["no_mbid"], 1)
        # Names accompany the counts so the UI can list each bucket.
        self.assertEqual(summary["added_names"], ["Has"])
        self.assertEqual(summary["no_mbid_names"], ["Missing"])
        # Only the artist with an MBID was added, anchored on MusicBrainz.
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source"], "musicbrainz")
        self.assertEqual(calls[0]["source_artist_id"], "uuid-1")
        self.assertEqual(calls[0]["mb_id"], "uuid-1")
        self.assertEqual(calls[0]["monitor_mode"], "all")  # default

    def test_no_mbid_resolved_via_mb_name(self):
        # When MB name-resolution succeeds the artist is added anchored on MB.
        artists = [{"name": "NoId", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 5,
                    "albums_synced": 2, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, mb_rv="mb-uuid-99"),
                _FakeDb(), "post-rock", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["no_mbid"], 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source"], "musicbrainz")
        self.assertEqual(calls[0]["source_artist_id"], "mb-uuid-99")
        self.assertEqual(calls[0]["mb_id"], "mb-uuid-99")

    def test_no_mbid_and_no_bridge_is_dropped_not_name_resolved(self):
        """A4b replaced the Deezer-then-Discogs NAME fallback that used to
        stand here. It was section 1.3's third door and the worst of the
        three: a name search returns the most popular namesake, so it either
        pollutes the row with someone else's discography or fuses two real
        artists into one and reports success.

        Last.fm supplies no track durations (top_tracks is title + rank), so
        an entry with no MBID cannot be bridged either -- it is dropped and
        RECORDED (R18/R19), never resolved by name.
        """
        artists = [{"name": "NoId", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 6,
                    "albums_synced": 1, "tracks_fetched": 0}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, mb_rv=None, dz_rv=42, dc_rv=99),
                db, "ambient", 25,
            )
        self.assertEqual(summary["added"], 0)
        self.assertEqual(calls, [], "no artist may be added from a name")

    def test_a_dropped_entry_is_recorded(self):
        """R19: recording is not escalating. Without it the residue is
        discarded with no way to ever check the rule that discarded it."""
        drops = []

        class _RecordingDb(_FakeDb):
            def record_import_drop(self, *, name, door, identifiers_tried):
                drops.append((name, door, identifiers_tried))

        with patch.object(sync, "add_and_sync_artist"):
            sync.import_lastfm_tag(
                self._sources([{"name": "NoId", "mbid": None}],
                              mb_rv=None, dz_rv=None, dc_rv=None),
                _RecordingDb(), "ambient", 25,
            )
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0][0], "NoId")
        self.assertTrue(any(t.startswith("name:") for t in drops[0][2]))

    def test_a_bridge_outage_is_not_reported_as_already_existing(self):
        """A source outage during the bridge must not read as a success.

        `_do` returns status "source_unavailable" for it, deliberately: the
        entry is kept out of the drop record so a later run retries it. But
        the tally had no branch for that status, so it fell through to the
        catch-all `else` and was counted as `already_existing` — telling the
        operator the artist is already in their library when nothing was
        added, nothing was recorded, and the name needs re-importing.

        Reported as a failure with its own error line instead: the import did
        not place this artist, and the operator's action is to run it again.
        """
        artists = [{"name": "Bridged", "mbid": None}]

        with patch.object(sync, "add_and_sync_artist") as add_mock, \
                patch.object(sync, "bridge_artist_from_tracks",
                             side_effect=SourceUnavailable("mb down")):
            summary = sync.import_lastfm_tag(
                self._sources(artists, mb_rv=None, dz_rv=None, dc_rv=None),
                _FakeDb(), "ambient", 25,
            )
        add_mock.assert_not_called()
        self.assertEqual(summary["already_existing"], 0)
        self.assertEqual(summary["already_existing_names"], [])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertIn("Bridged", summary["errors"][0])

    def test_progress_is_reported_before_the_pool_and_after_each_artist(self):
        """The panel's only signal that a long import is still moving.

        Reported once with done=0 before the pool starts — which is also the
        first moment the operator learns the importer's pre-phase (playlist
        scrape, chart fetch) finished — then once per completed artist.
        """
        artists = [{"name": "A", "mbid": "u1"}, {"name": "B", "mbid": "u2"}]
        seen = []

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
                progress=lambda done, total: seen.append((done, total)),
            )
        # Futures complete out of order, but the count is monotonic.
        self.assertEqual(seen, [(0, 2), (1, 2), (2, 2)])

    def test_a_failing_progress_callback_cannot_fail_the_import(self):
        """Progress is a display detail. An import that added every artist
        must not be reported as failed because the panel's counter raised."""
        artists = [{"name": "A", "mbid": "u1"}]

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        def _boom(done, total):
            raise RuntimeError("panel gone")

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
                progress=_boom,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["failed"], 0)

    def test_various_artists_is_never_added(self):
        """A compilation credit is not an artist, and syncing it is what makes
        an import look hung.

        MEASURED 2026-08-15: MusicBrainz's "Various Artists" holds 289,533
        release groups. sync_artist enumerates a catalogue in full, 100 per
        page, sequentially on one thread — 2,896 pages, ~1.2-2.1 hours for
        that single entry, while `as_completed` withholds the whole run's
        summary until it lands. 50 of that playlist's 56 artists were done in
        35 seconds.

        Refused before the pool, with a supplied MBID, because the id is not
        the problem: the entity is real and the id is correct. It is simply
        not something a library holds as an artist.
        """
        artists = [{"name": "Real", "mbid": "u1"},
                   {"name": "Various Artists", "mbid": "u2"}]
        added = []

        def _fake_add(sources, db, **kw):
            added.append(kw["name"])
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 1, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
            )
        self.assertEqual(added, ["Real"], "Various Artists reached the pool")
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["blocked_names"], ["Various Artists"])
        # requested still counts it, so the buckets account for every entry.
        self.assertEqual(summary["requested"], 2)

    def test_various_artists_spellings_are_all_refused(self):
        # Every one of these folds onto a key the m032 seed carries. The
        # folding is normalize_title, so "v.a." reaches the same row as "VA"
        # rather than needing its own.
        for name in ("Various Artists", "various artists", "VARIOUS",
                     "VA", "v.a.", "Compilation"):
            with self.subTest(name=name):
                with patch.object(sync, "add_and_sync_artist") as add_mock:
                    summary = sync.import_lastfm_tag(
                        self._sources([{"name": name, "mbid": "u1"}]),
                        _FakeDb(), "shoegaze", 25,
                    )
                add_mock.assert_not_called()
                self.assertEqual(summary["blocked"], 1)

    def test_a_real_artist_whose_name_merely_contains_various_is_added(self):
        # The guard is a whole-name match after folding, not a substring:
        # refusing these would silently drop real artists, which is worse than
        # the slowness it exists to prevent.
        for name in ("Various Cruelties", "Various Production", "VA VA VOOM"):
            with self.subTest(name=name):
                with patch.object(sync, "add_and_sync_artist") as add_mock:
                    add_mock.return_value = {
                        "status": "ok", "existed_by": None, "artist_id": 1,
                        "albums_synced": 1, "tracks_fetched": 0}
                    summary = sync.import_lastfm_tag(
                        self._sources([{"name": name, "mbid": "u1"}]),
                        _FakeDb(), "shoegaze", 25,
                    )
                add_mock.assert_called_once()
                self.assertEqual(summary["blocked"], 0)
                self.assertEqual(summary["added"], 1)

    # -- Task 6b: which of the importer's ids are guesses -------------------

    def _effective_origin(self, kw, column):
        """What the row will actually record for `column`.

        add_and_sync_artist defaults an id arriving as an argument to
        'supplied', so an absent override IS an assertion that the importer
        claims the id was given to it — which is only true of Last.fm's MBID.
        """
        return (kw.get("origins") or {}).get(column, "supplied")

    def _capture(self, artists, **rv):
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_tag(
                self._sources(artists, **rv), _FakeDb(), "tag", 25,
            )
        return calls

    def test_a_feed_supplied_mbid_is_not_marked_a_guess(self):
        # Last.fm handed us this one. We did not guess it, and whether Last.fm
        # did is not something this row can honestly assert.
        calls = self._capture([{"name": "Has", "mbid": "uuid-1"}])
        self.assertEqual(self._effective_origin(calls[0], "mb_id"), "supplied")

    # The deezer/discogs name-resolution origin tests that used to sit below
    # were removed with the path itself (A4b): the importer no longer
    # name-resolves either source, so there is no guessed id left to mark.
    # The MBID case survives because _resolve_mb_anchor is catalogue-checked
    # rather than a bare name search.

    def test_a_name_resolved_mbid_is_marked_a_guess(self):
        # Defect C: without this the id reaches add_and_sync_artist looking
        # exactly like an operator-supplied MBID, and nothing downstream —
        # not _resolve_distinct, not the merge page — can tell them apart.
        calls = self._capture([{"name": "NoId", "mbid": None}],
                              mb_rv="mb-uuid-99")
        self.assertEqual(self._effective_origin(calls[0], "mb_id"), "name")

    def test_empty_artist_list_returns_early(self):
        # An empty list exits before the thread pool is constructed.
        with patch.object(sync, "add_and_sync_artist") as add_mock:
            summary = sync.import_lastfm_tag(
                self._sources([]), _FakeDb(), "x", 25,
            )
        add_mock.assert_not_called()
        self.assertEqual(summary["no_mbid"], 0)
        self.assertEqual(summary["added"], 0)

    def test_tallies_existing_and_failed(self):
        artists = [
            {"name": "New", "mbid": "u1"},
            {"name": "Old", "mbid": "u2"},
            {"name": "Boom", "mbid": "u3"},
        ]

        def _fake_add(sources, db, *, source_artist_id, **kw):
            if source_artist_id == "u2":
                return {"status": "exists", "existed_by": "cross_ref",
                        "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}
            if source_artist_id == "u3":
                raise RuntimeError("sync blew up")
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 2, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
                monitor_mode="all",
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["already_existing"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["no_mbid"], 0)
        self.assertEqual(summary["added_names"], ["New"])
        self.assertEqual(summary["already_existing_names"], ["Old"])
        self.assertEqual(len(summary["errors"]), 1)
        self.assertIn("Boom", summary["errors"][0])

    def test_all_unresolvable_artists_end_in_no_mbid_bucket(self):
        # When no artist can be resolved by any source, add_and_sync_artist is
        # never called and every artist lands in the no_mbid bucket.
        artists = [{"name": "A", "mbid": None}, {"name": "B", "mbid": None}]
        with patch.object(sync, "add_and_sync_artist") as add_mock:
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "x", 25,
            )
        add_mock.assert_not_called()
        self.assertEqual(summary["no_mbid"], 2)
        self.assertEqual(summary["no_mbid_names"], ["A", "B"])
        self.assertEqual(summary["added"], 0)

    def test_monitor_all_marks_new_and_existing_artists_wanted(self):
        # A monitor-all import lands every artist's unowned albums on the
        # Wanted page — both freshly-added artists and ones that already
        # existed. Existing artists are first re-monitored to 'all' so all
        # their unowned albums qualify; new artists were added monitor-all.
        artists = [
            {"name": "New", "mbid": "u1"},
            {"name": "Old", "mbid": "u2"},
        ]

        def _fake_add(sources, db, *, source_artist_id, **kw):
            if source_artist_id == "u2":
                return {"status": "exists", "existed_by": "cross_ref",
                        "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 2, "tracks_fetched": 0}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_tag(
                self._sources(artists), db, "shoegaze", 25, monitor_mode="all",
            )
        # Both the new (7) and existing (9) artists were flagged wanted.
        self.assertEqual(sorted(db.wanted_calls), [(7, True), (9, True)])
        # Both are re-monitored to 'all' before the wanted flip — the new one
        # too, so set_wanted_for_artist can never miss it on an album whose
        # insert-time monitored flag didn't stick.
        self.assertEqual(sorted(db.monitor_calls), [(7, "all"), (9, "all")])

    def test_monitor_selected_does_not_mark_wanted(self):
        # 'selected'/'none' leave the wanted choice to the user.
        artists = [{"name": "New", "mbid": "u1"}]

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 1, "tracks_fetched": 0}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_tag(
                self._sources(artists), db, "shoegaze", 25,
                monitor_mode="selected",
            )
        self.assertEqual(db.wanted_calls, [])

    def test_want_scope_popular_marks_via_popular_path(self):
        # Popular scope: monitor-all is re-asserted per artist (new AND
        # existing — same invariant as want-all), the popular path runs with
        # one shared N, and the whole-discography flood never happens.
        artists = [
            {"name": "New", "mbid": "u1"},
            {"name": "Old", "mbid": "u2"},
            {"name": "Nodata", "mbid": "u3"},
        ]

        def _fake_add(sources, db, *, source_artist_id, **kw):
            if source_artist_id == "u2":
                return {"status": "exists", "existed_by": "cross_ref",
                        "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}
            aid = 7 if source_artist_id == "u1" else 11
            return {"status": "ok", "existed_by": None, "artist_id": aid,
                    "albums_synced": 2, "tracks_fetched": 0}

        calls = []

        def _fake_popular(sources, db, artist_id, *, top_n=None, **kw):
            calls.append((artist_id, top_n))
            if artist_id == 11:  # no popularity data anywhere
                return {"tracks_matched": 0, "tracks_owned": 0,
                        "tracks_unmatched": 0, "albums_marked": 0,
                        "unmatched": [], "top_tracks_found": 0,
                        "popularity_source": None}
            return {"tracks_matched": 4, "tracks_owned": 1,
                    "tracks_unmatched": 1, "albums_marked": 2,
                    "tracks_resolved_loose": 1,
                    "unmatched": ["x"], "top_tracks_found": 5,
                    "popularity_source": "lastfm"}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
             patch.object(sync, "want_popular_for_artist",
                          side_effect=_fake_popular):
            summary = sync.import_lastfm_tag(
                self._sources(artists), db, "shoegaze", 25,
                monitor_mode="all", want_scope="popular", popular_top_n=5,
            )
        # One shared N for every artist, incl. the pre-existing one.
        self.assertEqual(sorted(calls), [(7, 5), (9, 5), (11, 5)])
        self.assertEqual(sorted(db.monitor_calls),
                         [(7, "all"), (9, "all"), (11, "all")])
        # No whole-discography wanting.
        self.assertEqual(db.wanted_calls, [])
        # Summary tallies: sums plus the no-data bucket (sorted names).
        self.assertEqual(summary["popular_top_n"], 5)
        self.assertEqual(summary["popular_albums_marked"], 4)
        self.assertEqual(summary["popular_tracks_matched"], 8)
        self.assertEqual(summary["popular_tracks_owned"], 2)
        self.assertEqual(summary["popular_tracks_unmatched"], 2)
        self.assertEqual(summary["popular_tracks_resolved_loose"], 2)
        # The titles behind the count, artist-prefixed and sorted — the
        # popular path used to discard them, leaving a number the operator
        # could not adjudicate. The no-data artist contributes none.
        self.assertEqual(summary["popular_unmatched_tracks"],
                         ["New — x", "Old — x"])
        self.assertEqual(summary["popular_no_data"], 1)
        self.assertEqual(summary["popular_no_data_names"], ["Nodata"])

    def test_want_scope_popular_respects_monitor_gate(self):
        # 'selected'/'none' monitor modes never want — popular included.
        artists = [{"name": "New", "mbid": "u1"}]

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 1, "tracks_fetched": 0}

        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
             patch.object(sync, "want_popular_for_artist") as popular:
            summary = sync.import_lastfm_tag(
                self._sources(artists), db, "shoegaze", 25,
                monitor_mode="selected", want_scope="popular",
            )
        popular.assert_not_called()
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(db.monitor_calls, [])
        # The popular keys still exist (zeroed) so the UI block renders.
        self.assertEqual(summary["popular_albums_marked"], 0)

    def test_want_scope_popular_resolves_default_n_once(self):
        # popular_top_n=None resolves SEEKR_POPULAR_TRACKS_DEFAULT (built-in
        # 10) once up front; every artist sees the same value.
        artists = [{"name": "A", "mbid": "u1"}, {"name": "B", "mbid": "u2"}]

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None,
                    "artist_id": 1 if kw["name"] == "A" else 2,
                    "albums_synced": 0, "tracks_fetched": 0}

        calls = []

        def _fake_popular(sources, db, artist_id, *, top_n=None, **kw):
            calls.append(top_n)
            return {"tracks_matched": 0, "tracks_owned": 0,
                    "tracks_unmatched": 0, "albums_marked": 0,
                    "unmatched": [], "top_tracks_found": 1,
                    "popularity_source": "lastfm"}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
             patch.object(sync, "want_popular_for_artist",
                          side_effect=_fake_popular):
            summary = sync.import_lastfm_tag(
                self._sources(artists), _FakeDb(), "shoegaze", 25,
                monitor_mode="all", want_scope="popular",
            )
        self.assertEqual(calls, [10, 10])
        self.assertEqual(summary["popular_top_n"], 10)

    def test_resync_existing_refreshes_only_existing_artists(self):
        # With resync_existing the importer re-syncs artists that already
        # exist (to pick up new releases) but never re-syncs freshly-added
        # ones — add_and_sync_artist already synced those.
        artists = [
            {"name": "New", "mbid": "u1"},
            {"name": "Old", "mbid": "u2"},
        ]

        def _fake_add(sources, db, *, source_artist_id, **kw):
            if source_artist_id == "u2":
                return {"status": "exists", "existed_by": "cross_ref",
                        "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 2, "tracks_fetched": 0}

        resynced = []
        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
             patch.object(sync, "sync_artist",
                          side_effect=lambda s, d, aid, **kw: resynced.append(aid)):
            summary = sync.import_lastfm_tag(
                self._sources(artists), db, "shoegaze", 25,
                monitor_mode="all", resync_existing=True,
            )
        self.assertEqual(resynced, [9])
        self.assertTrue(summary["resync_existing"])

    def test_no_resync_when_flag_off(self):
        artists = [{"name": "Old", "mbid": "u2"}]

        def _fake_add(sources, db, **kw):
            return {"status": "exists", "existed_by": "cross_ref",
                    "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}

        resynced = []
        db = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
             patch.object(sync, "sync_artist",
                          side_effect=lambda s, d, aid, **kw: resynced.append(aid)):
            summary = sync.import_lastfm_tag(
                self._sources(artists), db, "shoegaze", 25, monitor_mode="all",
            )
        self.assertEqual(resynced, [])
        self.assertFalse(summary["resync_existing"])


class ImportLastfmSimilarTest(unittest.TestCase):
    """import_lastfm_similar shares _import_artist_list with the tag importer,
    so these confirm the seed-label difference plus the shared resolution
    fallback, wanted-marking, and resync behavior through the similar entry
    point. Full resolution-chain coverage lives in ImportLastfmTagTest."""

    def _sources(self, artists, *, mb_rv=None, dz_rv=None, dc_rv=None):
        return SimpleNamespace(
            lastfm=_FakeLastfm(artists),
            musicbrainz=_FakeResolver(mb_rv),
            deezer=_FakeResolver(dz_rv),
            discogs=_FakeResolver(dc_rv),
        )

    def test_summary_uses_seed_artist_label(self):
        artists = [{"name": "Has", "mbid": "uuid-1"}]

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_similar(
                self._sources(artists), _FakeDb(), "Radiohead", 25,
            )
        # The seed is labelled seed_artist, not tag.
        self.assertEqual(summary["seed_artist"], "Radiohead")
        self.assertNotIn("tag", summary)
        self.assertEqual(summary["requested"], 1)
        self.assertEqual(summary["added"], 1)

    def test_no_mbid_falls_through_to_no_mbid_bucket_when_all_resolvers_fail(self):
        # Confirms the shared resolution-fallback path through the similar
        # entry point: unresolvable artists end up in no_mbid, not added.
        artists = [
            {"name": "Has", "mbid": "uuid-1"},
            {"name": "Missing", "mbid": None},
        ]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_similar(
                self._sources(artists), _FakeDb(), "Radiohead", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["no_mbid"], 1)
        self.assertEqual(summary["added_names"], ["Has"])
        self.assertEqual(summary["no_mbid_names"], ["Missing"])
        # Anchored on MusicBrainz, like the tag importer.
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source"], "musicbrainz")
        self.assertEqual(calls[0]["source_artist_id"], "uuid-1")
        self.assertEqual(calls[0]["mb_id"], "uuid-1")

    def test_tallies_existing_and_failed(self):
        artists = [
            {"name": "New", "mbid": "u1"},
            {"name": "Old", "mbid": "u2"},
            {"name": "Boom", "mbid": "u3"},
        ]

        def _fake_add(sources, db, *, source_artist_id, **kw):
            if source_artist_id == "u2":
                return {"status": "exists", "existed_by": "cross_ref",
                        "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}
            if source_artist_id == "u3":
                raise RuntimeError("sync blew up")
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 2, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_similar(
                self._sources(artists), _FakeDb(), "Radiohead", 25,
                monitor_mode="all",
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["already_existing"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["added_names"], ["New"])
        self.assertEqual(summary["already_existing_names"], ["Old"])
        self.assertIn("Boom", summary["errors"][0])

    def test_all_unresolvable_artists_end_in_no_mbid_bucket(self):
        artists = [{"name": "A", "mbid": None}, {"name": "B", "mbid": None}]
        with patch.object(sync, "add_and_sync_artist") as add_mock:
            summary = sync.import_lastfm_similar(
                self._sources(artists), _FakeDb(), "Radiohead", 25,
            )
        add_mock.assert_not_called()
        self.assertEqual(summary["no_mbid"], 2)
        self.assertEqual(summary["added"], 0)

    def test_monitor_all_marks_wanted_selected_does_not(self):
        artists = [{"name": "New", "mbid": "u1"}]

        def _fake_add(sources, db, **kw):
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 1, "tracks_fetched": 0}

        db_all = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_similar(
                self._sources(artists), db_all, "Radiohead", 25,
                monitor_mode="all",
            )
        self.assertEqual(db_all.wanted_calls, [(7, True)])

        db_sel = _FakeDb()
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            sync.import_lastfm_similar(
                self._sources(artists), db_sel, "Radiohead", 25,
                monitor_mode="selected",
            )
        self.assertEqual(db_sel.wanted_calls, [])

    def test_resync_existing_refreshes_only_existing(self):
        artists = [
            {"name": "New", "mbid": "u1"},
            {"name": "Old", "mbid": "u2"},
        ]

        def _fake_add(sources, db, *, source_artist_id, **kw):
            if source_artist_id == "u2":
                return {"status": "exists", "existed_by": "cross_ref",
                        "artist_id": 9, "albums_synced": 0, "tracks_fetched": 0}
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 2, "tracks_fetched": 0}

        resynced = []
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add), \
             patch.object(sync, "sync_artist",
                          side_effect=lambda s, d, aid, **kw: resynced.append(aid)):
            summary = sync.import_lastfm_similar(
                self._sources(artists), _FakeDb(), "Radiohead", 25,
                monitor_mode="all", resync_existing=True,
            )
        self.assertEqual(resynced, [9])
        self.assertTrue(summary["resync_existing"])


class ArtistBioTest(unittest.TestCase):
    _CONTENT = (
        "Slowdive are an English rock band.\n\nFormed in 1989. "
        '<a href="https://www.last.fm/music/Slowdive">Read more on Last.fm</a>. '
        "User-contributed text is available under the Creative Commons "
        "By-SA License; additional terms may apply."
    )

    def _client(self) -> LastfmClient:
        return LastfmClient("key", "ua")

    def _bio(self, payload, **kw):
        c = self._client()
        with patch.object(c, "get_json", return_value=payload) as get:
            out = c.artist_bio(**kw)
        self.params = get.call_args.kwargs.get("params") or get.call_args.args[1]
        return out

    def test_strips_read_more_and_license_boilerplate(self):
        out = self._bio(
            {"artist": {"bio": {"content": self._CONTENT}}},
            name="Slowdive",
        )
        self.assertEqual(
            out, "Slowdive are an English rock band.\n\nFormed in 1989.",
        )

    def test_html_tags_stripped_and_entities_unescaped(self):
        out = self._bio(
            {"artist": {"bio": {"content": "<strong>Loud &amp; quiet</strong>"}}},
            name="X",
        )
        self.assertEqual(out, "Loud & quiet")

    def test_mbid_preferred_over_name(self):
        self._bio({"artist": {"bio": {"content": "x"}}},
                  mbid="abc-123", name="Slowdive")
        self.assertEqual(self.params.get("mbid"), "abc-123")
        self.assertNotIn("artist", self.params)

    def test_name_used_without_mbid(self):
        self._bio({"artist": {"bio": {"content": "x"}}}, name="Slowdive")
        self.assertEqual(self.params.get("artist"), "Slowdive")

    def test_none_without_identifiers(self):
        c = self._client()
        self.assertIsNone(c.artist_bio())

    def test_none_on_empty_bio_or_failure(self):
        self.assertIsNone(self._bio({"artist": {"bio": {"content": ""}}}, name="X"))
        self.assertIsNone(self._bio(None, name="X"))


PUNK = "11111111-1111-1111-1111-111111111111"
DNB = "22222222-2222-2222-2222-222222222222"


class AnchorAmbiguityGuardTest(unittest.TestCase):
    """The anchor guard shared by all six name-based importers.

    _import_artist_list resolves a name to an MBID and anchors the new row on
    it. Last.fm supplies only {name, mbid} and leaves mbid empty for many
    artists, so there is no catalogue to tell same-named MB entities apart —
    the artist does not exist locally yet. Guessing here is worse than a bad
    cross-reference: the winner becomes the row itself.
    """

    def _sources(self, artists, *, candidates=None, dz_rv=None, dc_rv=None):
        return SimpleNamespace(
            lastfm=_FakeLastfm(artists),
            musicbrainz=_FakeResolver(candidates=candidates),
            deezer=_FakeResolver(dz_rv),
            discogs=_FakeResolver(dc_rv),
        )

    def _two_entities(self):
        return [
            _candidate(PUNK, "Culture Shock", 100,
                       disambiguation="ex Subhumans, UK punk band"),
            _candidate(DNB, "Culture Shock", 90,
                       disambiguation="Drum & Bass Producer"),
        ]

    # -- the acceptance test: fusion, the silent data loss ----------------

    def test_two_same_named_artists_are_both_reported_and_neither_is_fused(self):
        # Two DIFFERENT artists that happen to share a name, both arriving
        # without an MBID. Before the guard both bare-resolved to the same
        # most-popular entity: the first created a row, and the second's
        # cross-ref pre-check found it and returned "exists" — so the second
        # artist was never added, and the importer counted it as already
        # present. Data loss reported as success.
        artists = [{"name": "Culture Shock", "mbid": None},
                   {"name": "Culture Shock", "mbid": None}]
        added = []

        def _fake_add(sources, db, **kw):
            added.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, candidates=self._two_entities()),
                _FakeDb(), "punk", 25,
            )
        self.assertEqual(summary["ambiguous"], 2)
        self.assertEqual(summary["ambiguous_names"],
                         ["Culture Shock", "Culture Shock"])
        self.assertEqual(added, [], "nothing may be anchored on a coin flip")
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["already_existing"], 0)
        # Not "not found on any source" — the sources found two, which is a
        # different problem needing a different answer from the operator.
        self.assertEqual(summary["no_mbid"], 0)

    # -- short-circuit ----------------------------------------------------

    def test_ambiguity_does_not_fall_through_to_deezer_or_discogs(self):
        # The NAME is what is ambiguous, so the next source is no more
        # trustworthy; anchoring there yields a row of unknown identity whose
        # MBID the cross-ref guard then correctly refuses to fill, leaving it
        # permanently identity-less.
        artists = [{"name": "Culture Shock", "mbid": None}]
        sources = self._sources(artists, candidates=self._two_entities(),
                                dz_rv=410770, dc_rv=57105)
        seen = []
        for client in (sources.deezer, sources.discogs):
            client.resolve_artist = lambda name, _s=seen: _s.append(name)

        with patch.object(sync, "add_and_sync_artist") as add:
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "punk", 25)
        self.assertEqual(summary["ambiguous"], 1)
        self.assertEqual(seen, [], "the chain must stop, not advance")
        add.assert_not_called()

    # -- evidence ---------------------------------------------------------

    def test_a_famous_artist_is_not_blocked_by_a_parody(self):
        # Measured: without this, 27% of a popular-artist import refused,
        # almost all of it famous names against parody/mashup uploads.
        artists = [{"name": "The Beatles", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 1, "tracks_fetched": 0}

        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("fab-four", "The Beatles", 100),
                        _candidate("doo-wop", "The Beatles", 56,
                                   disambiguation="1960s Philadelphia doo-wop")],
            rg_counts={"fab-four": 1042, "doo-wop": 6},
        )
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "rock", 25)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(calls[0]["mb_id"], "fab-four")

    def test_a_settled_name_reports_the_artist_it_passed_over(self):
        # The quiet half. 'Nirvana' imports the grunge band on catalogue
        # size, but the 1960s UK band is a real artist — and the operator who
        # wants two same-named artists held apart can only decide to hold
        # them if something says the second one exists.
        artists = [{"name": "Nirvana", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("grunge", "Nirvana", 100,
                                   disambiguation="US grunge band"),
                        _candidate("sixties", "Nirvana", 75,
                                   disambiguation="60s band from the UK")],
            rg_counts={"grunge": 587, "sixties": 19},
        )
        with patch.object(sync, "add_and_sync_artist",
                          return_value={"status": "ok", "existed_by": None,
                                        "artist_id": 5, "albums_synced": 1,
                                        "tracks_fetched": 0}):
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "grunge", 25)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(summary["namesakes"], 1)
        note = summary["namesake_details"][0]
        self.assertEqual(note["chosen"]["mb_id"], "grunge")
        self.assertEqual([o["mb_id"] for o in note["others"]], ["sixties"])
        self.assertEqual(note["others"][0]["release_groups"], 19)

    def test_a_fragment_is_not_reported_as_a_namesake(self):
        # 77 of the 99 settled names passed over nothing but parody uploads
        # and one-single acts. Reporting those would bury the 22 that matter.
        artists = [{"name": "The Beatles", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("fab", "The Beatles", 100),
                        _candidate("parody", "The Beatles", 56,
                                   disambiguation="SiIvaGunner collab")],
            rg_counts={"fab": 1042, "parody": 1},
        )
        with patch.object(sync, "add_and_sync_artist",
                          return_value={"status": "ok", "existed_by": None,
                                        "artist_id": 6, "albums_synced": 1,
                                        "tracks_fetched": 0}):
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "rock", 25)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["namesakes"], 0)
        self.assertEqual(summary["namesake_details"], [])

    def test_an_unambiguous_name_reports_no_namesakes(self):
        # Nothing searched for rivals, so nothing may claim there are none
        # OR that there are some. The bucket stays empty.
        artists = [{"name": "NoId", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("only-one", "NoId", 100)])
        with patch.object(sync, "add_and_sync_artist",
                          return_value={"status": "ok", "existed_by": None,
                                        "artist_id": 7, "albums_synced": 0,
                                        "tracks_fetched": 0}):
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "x", 25)
        self.assertEqual(summary["namesakes"], 0)

    def test_two_real_artists_sharing_a_name_still_refuse(self):
        # The operator's own case: they own BOTH Justices and want them kept
        # apart. Auto-picking one here would not just guess — the other would
        # then hit find_artist_by_any_cross_ref on a later import, come back
        # "exists", and never be added at all. Reporting is what lets them
        # add each by MBID.
        artists = [{"name": "Justice", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("electro", "Justice", 100,
                                   disambiguation="French electro house"),
                        _candidate("dnb", "Justice", 92,
                                   disambiguation="drum & bass producer")],
            rg_counts={"electro": 85, "dnb": 63},
        )
        with patch.object(sync, "add_and_sync_artist") as add_mock:
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "electro", 25)
        add_mock.assert_not_called()
        self.assertEqual(summary["ambiguous"], 1)
        # The report must carry the sizes: choosing between "85 releases" and
        # "63 releases" is a decision; choosing between two identical names
        # is not.
        cands = summary["ambiguous_details"][0]["candidates"]
        self.assertEqual({c["mb_id"]: c["release_groups"] for c in cands},
                         {"electro": 85, "dnb": 63})

    def test_the_catalogue_probe_costs_one_request_per_candidate(self):
        # At MB's 1 req/sec floor this is the whole cost of the change, and
        # it is paid only on an ambiguous name.
        artists = [{"name": "Justice", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("electro", "Justice", 100),
                        _candidate("dnb", "Justice", 92)],
            rg_counts={"electro": 85, "dnb": 63},
        )
        with patch.object(sync, "add_and_sync_artist"):
            sync.import_lastfm_tag(sources, _FakeDb(), "electro", 25)
        self.assertEqual(sorted(sources.musicbrainz.count_calls),
                         ["dnb", "electro"])

    def test_an_unambiguous_name_never_probes(self):
        artists = [{"name": "NoId", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(
            candidates=[_candidate("mb-uuid-99", "NoId", 100)])
        with patch.object(sync, "add_and_sync_artist",
                          return_value={"status": "ok", "existed_by": None,
                                        "artist_id": 5, "albums_synced": 0,
                                        "tracks_fetched": 0}):
            sync.import_lastfm_tag(sources, _FakeDb(), "post-rock", 25)
        self.assertEqual(sources.musicbrainz.count_calls, [])

    def test_punctuation_settles_a_name_normalization_had_confused(self):
        # Measured against six real Last.fm tag imports: 'OOMPH!' was one of
        # only four refusals, and the sole one where the intended artist was
        # obvious — normalize_title drops the '!', so an obscure klezmer
        # 'Oomph' collided with the German band. Punctuation is part of a
        # name; this must import, not report.
        artists = [{"name": "OOMPH!", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 5,
                    "albums_synced": 1, "tracks_fetched": 0}

        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(candidates=[
            _candidate("band-uuid", "Oomph!", 100),
            _candidate("klezmer-uuid", "Oomph", 77),
        ])
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "industrial", 25)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(calls[0]["mb_id"], "band-uuid")

    def test_case_alone_still_reports_ambiguity(self):
        # The other half of the rule, and the reason it folds case but not
        # punctuation: MB's 'EAR' vs 'Ear' is not a claim that these are
        # different names, and Last.fm's lowercasing is not evidence either.
        artists = [{"name": "ear", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz = _FakeResolver(candidates=[
            _candidate("dj-uuid", "EAR", 100, disambiguation="rave DJ"),
            _candidate("duo-uuid", "ear", 90, disambiguation="NYC duo"),
        ])
        with patch.object(sync, "add_and_sync_artist") as add_mock:
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "electronic", 25)
        add_mock.assert_not_called()
        self.assertEqual(summary["ambiguous"], 1)

    def test_the_report_carries_every_candidate_with_its_disambiguation(self):
        artists = [{"name": "Culture Shock", "mbid": None}]
        summary = sync.import_lastfm_tag(
            self._sources(artists, candidates=self._two_entities()),
            _FakeDb(), "punk", 25,
        )
        detail = summary["ambiguous_details"][0]
        self.assertEqual(detail["name"], "Culture Shock")
        self.assertEqual([c["mb_id"] for c in detail["candidates"]],
                         [PUNK, DNB])
        self.assertEqual(detail["candidates"][0]["disambiguation"],
                         "ex Subhumans, UK punk band")

    def test_existing_same_named_rows_are_reported_but_change_nothing(self):
        # Binding to an existing same-named row would silently attach one
        # artist's import intent to another — the fusion this guard stops. So
        # it is shown to the operator and nothing more.
        artists = [{"name": "Culture Shock", "mbid": None}]
        db = _FakeDb()
        db.artists_by_normalized_name = lambda n: [
            {"id": 7, "name": "Culture Shock", "source": "deezer",
             "source_artist_id": "410770", "mb_id": None},
        ]
        with patch.object(sync, "add_and_sync_artist") as add:
            summary = sync.import_lastfm_tag(
                self._sources(artists, candidates=self._two_entities()),
                db, "punk", 25,
            )
        self.assertEqual(summary["ambiguous_details"][0]["existing"][0]["id"], 7)
        add.assert_not_called()

    # -- unambiguous paths, unchanged --------------------------------------

    def test_one_exact_match_still_anchors_on_musicbrainz(self):
        artists = [{"name": "Solo Artist", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, candidates=[
                    _candidate(DNB, "Solo Artist", 90)]),
                _FakeDb(), "punk", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(calls[0]["source"], "musicbrainz")
        self.assertEqual(calls[0]["mb_id"], DNB)

    def test_no_exact_match_no_longer_falls_through_to_deezer(self):
        """Near-matches only: MB has no confident answer. The chain used to
        continue into a bare Deezer name search; A4b removed it.

        The guard's own job is unchanged -- this is NOT ambiguous, because
        the name matched nothing MusicBrainz holds -- but "not ambiguous" is
        no longer a licence to guess. With nothing to bridge (Last.fm carries
        no durations) the entry is dropped and recorded instead.
        """
        artists = [{"name": "Culture Shock", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        sources = self._sources(artists, candidates=[], dz_rv=410770)
        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(sources, _FakeDb(), "punk", 25)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(calls, [],
                         "a Deezer name search is exactly what A4b removed")

    def test_a_supplied_mbid_skips_the_guard_entirely(self):
        # Last.fm gave us the identity, so there is nothing to disambiguate.
        artists = [{"name": "Culture Shock", "mbid": DNB}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 1,
                    "albums_synced": 0, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, candidates=self._two_entities()),
                _FakeDb(), "punk", 25,
            )
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(calls[0]["mb_id"], DNB)

    def test_a_failed_search_does_not_report_ambiguity(self):
        # A transport failure is not a decision for the operator to make.
        artists = [{"name": "Culture Shock", "mbid": None}]
        sources = self._sources(artists)
        sources.musicbrainz.search_artist_candidates = _raise
        summary = sync.import_lastfm_tag(sources, _FakeDb(), "punk", 25)
        self.assertEqual(summary["ambiguous"], 0)
        self.assertEqual(summary["no_mbid"], 1)


def _raise(*a, **kw):
    raise RuntimeError("mb boom")


if __name__ == "__main__":
    unittest.main()
