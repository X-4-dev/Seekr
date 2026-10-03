"""Tests for the ListenBrainz source client and its wiring.

Covers, without network:
  - ListenBrainzClient.top_tracks response parsing: the bare-array popularity
    shape, MBID-only lookup (no name fallback), listen-count ordering,
    case-insensitive title dedup, null tolerance, and the disabled/500 path
    (get_json returns None) yielding [].
  - lane_count / per-IP floor selection, matching the other source clients.
  - _fetch_top_track_titles chain placement: ListenBrainz sits between Last.fm
    and Deezer, is MBID-gated, its exceptions are swallowed, and Deezer still
    wins when LB is empty.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sync
from sources import RemoteTopTrack
from sources.listenbrainz import ListenBrainzClient


def _ids(entries):
    """Project importer entries to the fields these tests are about.

    A4 widened the entry dicts with `tags` and `seed_artist` (the reference
    set the importers used to discard). These tests are about name/mbid
    parsing, offsets and null tolerance -- the new keys have their own
    coverage in tests/test_importer_reference_sets.py -- so they compare the
    projection rather than the whole dict.
    """
    return [{"name": e["name"], "mbid": e["mbid"]} for e in entries]


def _rec(name, listens, users=0):
    """One popularity/top-recordings-for-artist entry."""
    return {
        "recording_name": name,
        "recording_mbid": f"rec-{name}",
        "total_listen_count": listens,
        "total_user_count": users,
    }


# ---------------------------------------------------------------------------
# top_tracks parsing
# ---------------------------------------------------------------------------


class TopTracksParseTest(unittest.TestCase):
    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_parses_titles_in_listen_count_order(self):
        c = self._client()
        # Deliberately unsorted; the client sorts by total_listen_count desc.
        payload = [_rec("Mid", 50), _rec("Top", 100), _rec("Low", 10)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1", limit=10)
        self.assertEqual(
            out,
            [RemoteTopTrack("Top", 1), RemoteTopTrack("Mid", 2),
             RemoteTopTrack("Low", 3)],
        )

    def test_truncates_to_limit(self):
        c = self._client()
        payload = [_rec("A", 30), _rec("B", 20), _rec("C", 10)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1", limit=2)
        self.assertEqual([t.title for t in out], ["A", "B"])

    def test_dedups_titles_case_insensitively(self):
        c = self._client()
        payload = [_rec("Creep", 100), _rec("creep", 90), _rec("Karma", 80)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1", limit=10)
        self.assertEqual([t.title for t in out], ["Creep", "Karma"])
        self.assertEqual([t.rank for t in out], [1, 2])

    def test_drops_nameless_and_nondict_entries(self):
        c = self._client()
        payload = [_rec("Real", 10), {"recording_name": ""},
                   {"total_listen_count": 5}, "garbage"]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1")
        self.assertEqual([t.title for t in out], ["Real"])

    def test_missing_listen_count_sorts_last(self):
        c = self._client()
        payload = [{"recording_name": "NoCount"}, _rec("HasCount", 5)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1")
        self.assertEqual([t.title for t in out], ["HasCount", "NoCount"])

    def test_no_mbid_short_circuits(self):
        c = self._client()
        with patch.object(c, "get_json") as gj:
            self.assertEqual(c.top_tracks(), [])
            self.assertEqual(c.top_tracks(name="Radiohead"), [])
        gj.assert_not_called()

    def test_disabled_api_returns_empty(self):
        # LB's popularity API is periodically disabled under load; get_json
        # returns None on the 500 and top_tracks yields [] so the caller
        # falls through to the next popularity source.
        c = self._client()
        for payload in (None, {}, {"code": 500}, [], [None], ["x"]):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.top_tracks(mbid="u1"), [], payload)

    def test_request_targets_popularity_endpoint_by_mbid(self):
        c = self._client()
        seen = {}

        def _capture(url, *a, **kw):
            seen["url"] = url
            return []

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_tracks(mbid="a74b1b7f-71a5-4011-9441-d0b5e4122711")
        self.assertIn(
            "/1/popularity/top-recordings-for-artist/"
            "a74b1b7f-71a5-4011-9441-d0b5e4122711",
            seen["url"],
        )


# ---------------------------------------------------------------------------
# similar_artists parsing
# ---------------------------------------------------------------------------


def _sim(name, mbid, score):
    return {"name": name, "artist_mbid": mbid, "score": score}


class SimilarArtistsParseTest(unittest.TestCase):
    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_maps_name_and_mbid_in_score_order(self):
        c = self._client()
        payload = [_sim("Mid", "m", 50), _sim("Top", "t", 100),
                   _sim("Low", "l", 10)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("seed-mbid", 25)
        self.assertEqual(_ids(out), [
            {"name": "Top", "mbid": "t"},
            {"name": "Mid", "mbid": "m"},
            {"name": "Low", "mbid": "l"},
        ])

    def test_blank_mbid_short_circuits(self):
        c = self._client()
        with patch.object(c, "get_json") as gj:
            self.assertEqual(c.similar_artists("  "), [])
        gj.assert_not_called()

    def test_empty_artist_mbid_becomes_none(self):
        c = self._client()
        payload = [_sim("NoMbid", "", 5)]
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(_ids(c.similar_artists("seed")),
                             [{"name": "NoMbid", "mbid": None}])

    def test_offset_and_limit_window(self):
        c = self._client()
        payload = [_sim(n, n, 100 - i) for i, n in enumerate("ABCDE")]
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("seed", limit=2, offset=1)
        self.assertEqual([a["name"] for a in out], ["B", "C"])

    def test_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, {}, {"x": 1}, [None], ["garbage"]):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.similar_artists("seed"), [], payload)

    def test_request_targets_labs_endpoint(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return []

        with patch.object(c, "get_json", side_effect=_capture):
            c.similar_artists("seed-mbid")
        self.assertIn("labs.api.listenbrainz.org/similar-artists/json",
                      seen["url"])
        self.assertEqual(seen["params"]["artist_mbids"], "seed-mbid")


# ---------------------------------------------------------------------------
# lane / rate-profile selection (mirrors the other clients)
# ---------------------------------------------------------------------------


class LaneSelectionTest(unittest.TestCase):
    def test_single_lane_without_proxy(self):
        c = ListenBrainzClient("ua")
        self.assertEqual(len(c._pool._lanes), 1)

    def test_per_ip_lanes_under_proxy(self):
        c = ListenBrainzClient(
            "ua", proxy_url="http://p", rate_limit_profile="proxy",
            proxy_ip_count=4,
        )
        self.assertEqual(len(c._pool._lanes), 4)

    def test_source_name_defaults_to_listenbrainz(self):
        self.assertEqual(ListenBrainzClient("ua").source_name, "listenbrainz")

    def test_the_floor_keeps_a_busy_lane_inside_lbs_window(self):
        # LB allows 30 requests per ~10 s per IP (measured 2026-10-02). The
        # floor is the gap between call starts, so a busy lane sends exactly
        # 1/floor per second: it must not exceed 30/10 = 3/s.
        from sources import listenbrainz
        c = ListenBrainzClient("ua")
        floor = c._pool.lanes[0].limiter.min_sleep
        self.assertEqual(floor, listenbrainz._LB_FLOOR)
        self.assertLessEqual(1 / floor, 30 / listenbrainz._LB_WINDOW_SECONDS)


# ---------------------------------------------------------------------------
# _fetch_top_track_titles chain placement
# ---------------------------------------------------------------------------


class _FakeLastfm:
    def __init__(self, by_key=None, raises=False):
        self._by_key = by_key or {}
        self._raises = raises
        self.calls = []

    def top_tracks(self, *, mbid=None, name=None, limit=10):
        self.calls.append({"mbid": mbid, "name": name, "limit": limit})
        if self._raises:
            raise RuntimeError("lastfm exploded")
        key = f"mbid:{mbid}" if mbid else f"name:{name}"
        return self._by_key.get(key, [])


class _FakeLB:
    def __init__(self, tracks=None, raises=False):
        self._tracks = tracks or []
        self._raises = raises
        self.calls = []

    def top_tracks(self, *, mbid=None, name=None, limit=10):
        self.calls.append({"mbid": mbid, "name": name, "limit": limit})
        if self._raises:
            raise RuntimeError("lb exploded")
        return self._tracks


class _FakeDeezer:
    def __init__(self, tracks=None, raises=False):
        self._tracks = tracks or []
        self._raises = raises
        self.calls = []

    def top_tracks(self, deezer_artist_id, limit=10):
        self.calls.append({"id": deezer_artist_id, "limit": limit})
        if self._raises:
            raise RuntimeError("deezer exploded")
        return self._tracks


class _FakeArtistDb:
    def __init__(self, mb_id=None, deezer_id=None, name="The Artist"):
        self._row = {"mb_id": mb_id, "deezer_id": deezer_id, "name": name}

    def get_artist(self, artist_id):
        return dict(self._row)


def _tracks(*titles):
    return [RemoteTopTrack(title=t, rank=i + 1) for i, t in enumerate(titles)]


class ChainPlacementTest(unittest.TestCase):
    def test_lastfm_wins_lb_not_consulted(self):
        lastfm = _FakeLastfm({"mbid:u1": _tracks("A")})
        lb = _FakeLB(_tracks("LB"))
        sources = SimpleNamespace(lastfm=lastfm, listenbrainz=lb,
                                  deezer=_FakeDeezer())
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=5), 1, 10,
        )
        self.assertEqual((titles, src), (["A"], "lastfm"))
        self.assertEqual(lb.calls, [])

    def test_lb_used_when_lastfm_empty(self):
        lb = _FakeLB(_tracks("LB1", "LB2"))
        sources = SimpleNamespace(lastfm=_FakeLastfm(), listenbrainz=lb,
                                  deezer=_FakeDeezer(_tracks("D")))
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 10,
        )
        self.assertEqual((titles, src), (["LB1", "LB2"], "listenbrainz"))
        self.assertEqual(lb.calls, [{"mbid": "u1", "name": None, "limit": 10}])
        # Deezer never consulted once LB answered.
        self.assertEqual(sources.deezer.calls, [])

    def test_lb_skipped_without_mbid(self):
        lb = _FakeLB(_tracks("LB"))
        sources = SimpleNamespace(lastfm=_FakeLastfm(), listenbrainz=lb,
                                  deezer=_FakeDeezer(_tracks("D")))
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id=None, deezer_id=42), 1, 10,
        )
        # No mb_id -> LB (MBID-only) skipped; Deezer answers.
        self.assertEqual((titles, src), (["D"], "deezer"))
        self.assertEqual(lb.calls, [])

    def test_lb_empty_falls_through_to_deezer(self):
        sources = SimpleNamespace(lastfm=_FakeLastfm(), listenbrainz=_FakeLB(),
                                  deezer=_FakeDeezer(_tracks("D")))
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 10,
        )
        self.assertEqual((titles, src), (["D"], "deezer"))

    def test_lb_exception_swallowed(self):
        sources = SimpleNamespace(
            lastfm=_FakeLastfm(), listenbrainz=_FakeLB(raises=True),
            deezer=_FakeDeezer(_tracks("D")),
        )
        titles, src = sync._fetch_top_track_titles(
            sources, _FakeArtistDb(mb_id="u1", deezer_id=42), 1, 10,
        )
        self.assertEqual((titles, src), (["D"], "deezer"))


# ---------------------------------------------------------------------------
# _merge_similar_lists
# ---------------------------------------------------------------------------


def _a(name, mbid=None):
    return {"name": name, "mbid": mbid}


class MergeSimilarListsTest(unittest.TestCase):
    def test_interleaves_primary_first(self):
        out = sync._merge_similar_lists(
            [_a("P1", "p1"), _a("P2", "p2")],
            [_a("S1", "s1"), _a("S2", "s2")],
            10,
        )
        self.assertEqual([a["name"] for a in out], ["P1", "S1", "P2", "S2"])

    def test_dedups_by_mbid(self):
        out = sync._merge_similar_lists(
            [_a("Radiohead", "rh")],
            [_a("Radiohead (dup)", "rh"), _a("Muse", "mu")],
            10,
        )
        self.assertEqual([a["name"] for a in out], ["Radiohead", "Muse"])

    def test_dedups_by_casefolded_name_when_no_mbid(self):
        out = sync._merge_similar_lists(
            [_a("Slowdive")], [_a("slowdive"), _a("Ride")], 10,
        )
        self.assertEqual([a["name"] for a in out], ["Slowdive", "Ride"])

    def test_dedups_name_only_entry_against_mbid_entry(self):
        # Last.fm often omits the mbid; the same artist arriving from LB
        # *with* one must still collapse to a single entry (either identity
        # key matching counts as the same artist — see _artist_keys).
        out = sync._merge_similar_lists(
            [_a("Boards of Canada")],
            [_a("Boards of Canada", "boc"), _a("Ride", "r")],
            10,
        )
        self.assertEqual([a["name"] for a in out],
                         ["Boards of Canada", "Ride"])

    def test_caps_at_limit(self):
        out = sync._merge_similar_lists(
            [_a("A", "a"), _a("B", "b")], [_a("C", "c"), _a("D", "d")], 3,
        )
        self.assertEqual(len(out), 3)

    def test_empty_secondary_returns_primary(self):
        primary = [_a("A", "a"), _a("B", "b")]
        self.assertEqual(sync._merge_similar_lists(primary, [], 10), primary)

    def test_drops_nameless(self):
        out = sync._merge_similar_lists([_a("", "a")], [_a("Real", "r")], 10)
        self.assertEqual([a["name"] for a in out], ["Real"])


# ---------------------------------------------------------------------------
# import_lastfm_similar union with ListenBrainz
# ---------------------------------------------------------------------------


class _FakeResolver:
    def __init__(self, rv=None):
        self._rv = rv

    def resolve_artist(self, name):
        return self._rv


class _FakeSimilarLB:
    def __init__(self, artists=None):
        self._artists = artists or []
        self.calls = []

    def similar_artists(self, mbid, count=25, *, offset=0):
        self.calls.append({"mbid": mbid, "count": count, "offset": offset})
        return list(self._artists)


class _FakeSimilarLastfm:
    def __init__(self, artists=None):
        self._artists = artists or []

    def similar_artists(self, artist, count=25, *, offset=0):
        return list(self._artists)


class ImportSimilarUnionTest(unittest.TestCase):
    def _run(self, sources):
        captured = {}

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            captured["kw"] = kw
            return {"requested": len(artists)}

        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            sync.import_lastfm_similar(sources, object(), "Radiohead", count=10)
        return captured

    def test_unions_lastfm_and_lb_resolving_seed_mbid(self):
        lb = _FakeSimilarLB([_a("Nirvana", "nv")])
        sources = SimpleNamespace(
            lastfm=_FakeSimilarLastfm([_a("Muse", "mu")]),
            musicbrainz=_FakeResolver("seed-mbid"),
            listenbrainz=lb,
        )
        captured = self._run(sources)
        # Seed name was resolved to an mbid and handed to LB.
        self.assertEqual(lb.calls, [{"mbid": "seed-mbid", "count": 10,
                                     "offset": 0}])
        # Both providers' artists present, interleaved (Last.fm first).
        self.assertEqual([a["name"] for a in captured["artists"]],
                         ["Muse", "Nirvana"])

    def test_lb_skipped_when_seed_unresolvable(self):
        lb = _FakeSimilarLB([_a("Nirvana", "nv")])
        sources = SimpleNamespace(
            lastfm=_FakeSimilarLastfm([_a("Muse", "mu")]),
            musicbrainz=_FakeResolver(None),  # no mbid for the seed
            listenbrainz=lb,
        )
        captured = self._run(sources)
        self.assertEqual(lb.calls, [])  # never called without a seed mbid
        self.assertEqual([a["name"] for a in captured["artists"]], ["Muse"])

    def test_include_listenbrainz_false_uses_only_lastfm(self):
        lb = _FakeSimilarLB([_a("Nirvana", "nv")])
        sources = SimpleNamespace(
            lastfm=_FakeSimilarLastfm([_a("Muse", "mu")]),
            musicbrainz=_FakeResolver("seed-mbid"),
            listenbrainz=lb,
        )
        captured = {}

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            return {}

        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            sync.import_lastfm_similar(sources, object(), "Radiohead",
                                       count=10, include_listenbrainz=False)
        self.assertEqual(lb.calls, [])
        self.assertEqual([a["name"] for a in captured["artists"]], ["Muse"])

    def test_seed_resolution_strips_disambiguation(self):
        # The LB seed resolve must normalize like the shared resolve chain:
        # a Discogs-style "(2)" suffix would otherwise mis-resolve.
        names = []

        class _CapturingResolver:
            def resolve_artist(self, name):
                names.append(name)
                return "m"

        sources = SimpleNamespace(
            lastfm=_FakeSimilarLastfm([]),
            musicbrainz=_CapturingResolver(),
            listenbrainz=_FakeSimilarLB([]),
        )
        with patch.object(sync, "_import_artist_list", return_value={}):
            sync.import_lastfm_similar(sources, object(), "Dubstar (2)",
                                       count=5)
        self.assertEqual(names, ["Dubstar"])

    def test_seed_mbid_bypasses_resolution(self):
        lb = _FakeSimilarLB([_a("Nirvana", "nv")])
        sources = SimpleNamespace(
            lastfm=_FakeSimilarLastfm([]),
            musicbrainz=_FakeResolver("should-not-be-used"),
            listenbrainz=lb,
        )
        captured = {}

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            return {}

        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            sync.import_lastfm_similar(sources, object(), "Radiohead",
                                       count=10, seed_mbid="known-mbid")
        self.assertEqual(lb.calls[0]["mbid"], "known-mbid")
        self.assertEqual([a["name"] for a in captured["artists"]], ["Nirvana"])


# ---------------------------------------------------------------------------
# top_artists_sitewide parsing
# ---------------------------------------------------------------------------


def _stats_payload(*artists):
    """A /1/stats/sitewide/artists response wrapping (name, mbid, listens)."""
    return {"payload": {
        "artists": [
            {"artist_name": n, "artist_mbid": m, "listen_count": c}
            for (n, m, c) in artists
        ],
        "count": len(artists), "offset": 0, "range": "all_time",
    }}


class TopArtistsSitewideParseTest(unittest.TestCase):
    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_maps_name_and_mbid(self):
        c = self._client()
        payload = _stats_payload(("Radiohead", "rh", 100), ("Muse", "mu", 50))
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_sitewide("all_time", 25)
        self.assertEqual(_ids(out), [
            {"name": "Radiohead", "mbid": "rh"},
            {"name": "Muse", "mbid": "mu"},
        ])

    def test_missing_mbid_becomes_none(self):
        c = self._client()
        payload = _stats_payload(("NoMbid", "", 5))
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(_ids(c.top_artists_sitewide()),
                             [{"name": "NoMbid", "mbid": None}])

    def test_offset_and_limit_window(self):
        c = self._client()
        payload = _stats_payload(*[(n, n, 100 - i)
                                   for i, n in enumerate("ABCDE")])
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_sitewide("all_time", limit=2, offset=1)
        self.assertEqual([a["name"] for a in out], ["B", "C"])

    def test_drops_nameless_and_nondict_entries(self):
        c = self._client()
        payload = {"payload": {"artists": [
            {"artist_name": "Real", "artist_mbid": "r"},
            {"artist_name": ""}, {"artist_mbid": "x"}, "garbage",
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_sitewide()
        self.assertEqual([a["name"] for a in out], ["Real"])

    def test_unknown_range_falls_back_to_all_time(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["params"] = params
            return _stats_payload(("A", "a", 1))

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_artists_sitewide("nonsense", 25)
        self.assertEqual(seen["params"]["range"], "all_time")

    def test_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, [], {}, {"payload": {}},
                        {"payload": {"artists": "x"}},
                        {"payload": {"artists": [None, "x"]}}):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.top_artists_sitewide(), [], payload)

    def test_request_targets_stats_endpoint(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return _stats_payload()

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_artists_sitewide("year", limit=10, offset=5)
        self.assertIn("/1/stats/sitewide/artists", seen["url"])
        self.assertEqual(seen["params"]["range"], "year")
        # Fetches offset+limit so the client-side slice has enough rows.
        self.assertEqual(seen["params"]["count"], 15)


# ---------------------------------------------------------------------------
# top_release_groups_sitewide parsing
# ---------------------------------------------------------------------------


def _rg_stats_payload(*groups):
    """A /1/stats/sitewide/release-groups response wrapping
    (artist_name, artist_mbids, release_group_mbid, release_group_name)."""
    return {"payload": {
        "release_groups": [
            {"artist_name": a, "artist_mbids": mbids,
             "release_group_mbid": rg, "release_group_name": name,
             "listen_count": 10}
            for (a, mbids, rg, name) in groups
        ],
        "count": len(groups), "offset": 0, "range": "all_time",
    }}


class TopReleaseGroupsSitewideParseTest(unittest.TestCase):
    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_maps_to_fresh_release_shape(self):
        c = self._client()
        payload = _rg_stats_payload(
            ("Radiohead", ["rh"], "rg1", "OK Computer"),
        )
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_release_groups_sitewide("all_time", 25)
        self.assertEqual(out, [{
            "name": "Radiohead", "mbid": "rh", "artist_mbids": ["rh"],
            "release_group_mbid": "rg1", "release_name": "OK Computer",
            "release_date": "", "tags": [],
        }])

    def test_missing_mbids_become_none_and_empty(self):
        c = self._client()
        payload = _rg_stats_payload(("NoMbid", [], "rg9", "Album"))
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_release_groups_sitewide()
        self.assertEqual(out[0]["mbid"], None)
        self.assertEqual(out[0]["artist_mbids"], [])

    def test_first_credited_mbid_anchors_multi_artist(self):
        c = self._client()
        payload = _rg_stats_payload(
            ("A & B", ["a", "b"], "rg1", "Split"),
        )
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_release_groups_sitewide()
        self.assertEqual(out[0]["mbid"], "a")
        self.assertEqual(out[0]["artist_mbids"], ["a", "b"])

    def test_offset_and_limit_window(self):
        c = self._client()
        payload = _rg_stats_payload(
            *[(n, [n], f"rg{n}", n) for n in "ABCDE"]
        )
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_release_groups_sitewide("all_time", limit=2, offset=1)
        self.assertEqual([r["name"] for r in out], ["B", "C"])

    def test_drops_entries_missing_name_or_rg(self):
        c = self._client()
        payload = {"payload": {"release_groups": [
            {"artist_name": "Real", "release_group_mbid": "rg1",
             "release_group_name": "R"},
            {"artist_name": "", "release_group_mbid": "rg2"},   # no name
            {"artist_name": "NoRg", "release_group_mbid": ""},  # no rg
            "garbage",
        ]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_release_groups_sitewide()
        self.assertEqual([r["name"] for r in out], ["Real"])

    def test_unknown_range_falls_back_to_all_time(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["params"] = params
            return _rg_stats_payload(("A", ["a"], "rg1", "X"))

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_release_groups_sitewide("nonsense", 25)
        self.assertEqual(seen["params"]["range"], "all_time")

    def test_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, [], {}, {"payload": {}},
                        {"payload": {"release_groups": "x"}},
                        {"payload": {"release_groups": [None, "x"]}}):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.top_release_groups_sitewide(), [], payload)

    def test_request_targets_release_groups_endpoint(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return _rg_stats_payload()

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_release_groups_sitewide("year", limit=10, offset=5)
        self.assertIn("/1/stats/sitewide/release-groups", seen["url"])
        self.assertEqual(seen["params"]["range"], "year")
        # Fetches offset+limit so the client-side slice has enough rows.
        self.assertEqual(seen["params"]["count"], 15)


# ---------------------------------------------------------------------------
# import_listenbrainz_chart
# ---------------------------------------------------------------------------


class _FakeChartLB:
    def __init__(self, artists=None):
        self._artists = artists or []
        self.calls = []

    def top_artists_sitewide(self, range_="all_time", count=25, *, offset=0):
        self.calls.append({"range": range_, "count": count, "offset": offset})
        return [dict(a) for a in self._artists]


class ImportChartTest(unittest.TestCase):
    def _run(self, sources, **kwargs):
        captured = {}

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            captured["kw"] = kw
            return {"chart": kw.get("seed_value"), "requested": len(artists)}

        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            captured["result"] = sync.import_listenbrainz_chart(
                sources, object(), **kwargs,
            )
        return captured

    def test_feeds_chart_artists_with_range_label(self):
        lb = _FakeChartLB([_a("Radiohead", "rh")])
        cap = self._run(SimpleNamespace(listenbrainz=lb),
                        count=10, range_="year", offset=3)
        self.assertEqual(lb.calls, [{"range": "year", "count": 10,
                                     "offset": 3}])
        self.assertEqual(cap["kw"]["seed_key"], "chart")
        self.assertEqual(cap["kw"]["seed_value"], "year")
        self.assertEqual([a["name"] for a in cap["artists"]], ["Radiohead"])

    def test_absent_lb_source_yields_no_artists(self):
        cap = self._run(SimpleNamespace(), count=5)
        self.assertEqual(cap["artists"], [])

    def test_fetch_genres_threads_through(self):
        lb = _FakeChartLB([_a("A", "a")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), count=5,
                        fetch_genres=True)
        self.assertTrue(cap["kw"]["fetch_genres"])


class _RecordingDB:
    """Captures record_import_drop, which is all R19 asks of the db here."""

    def __init__(self):
        self.drops = []

    def record_import_drop(self, *, name, door, identifiers_tried):
        self.drops.append({"name": name, "door": door,
                           "identifiers_tried": list(identifiers_tried)})


class ChartSkipIsRecordedTest(unittest.TestCase):
    """R19: an R17 skip is a DROP, and every drop is recorded.

    These entries are filtered out before ``_import_artist_list``, so the
    one call site that records a drop never sees them. Without this they
    reach the operator only as a log line and a per-run count, both of which
    die with the process -- leaving the one residue section 5.10 cannot
    escalate as the only class with no persistent evidence.
    """

    def _run(self, lb, db):
        def _fake_import(sources_, db_, artists, **kw):
            return {"requested": len(artists)}

        with patch.object(sync, "_import_artist_list",
                          side_effect=_fake_import):
            return sync.import_listenbrainz_chart(
                SimpleNamespace(listenbrainz=lb), db, count=10)

    def test_entry_with_no_mbid_is_recorded_as_a_drop(self):
        db = _RecordingDB()
        self._run(_FakeChartLB([_a("Placed", "mbid-1"), _a("Nameless")]), db)
        self.assertEqual([d["name"] for d in db.drops], ["Nameless"])
        self.assertEqual(db.drops[0]["door"], "chart")
        self.assertEqual(db.drops[0]["identifiers_tried"],
                         ["listenbrainz:no artist_mbid"])

    def test_a_placed_entry_is_not_recorded(self):
        db = _RecordingDB()
        self._run(_FakeChartLB([_a("Placed", "mbid-1")]), db)
        self.assertEqual(db.drops, [])

    def test_the_count_the_operator_sees_still_matches_the_records(self):
        db = _RecordingDB()
        report = self._run(
            _FakeChartLB([_a("A"), _a("B"), _a("C", "mbid-c")]), db)
        self.assertEqual(report["skipped_no_identifier"], 2)
        self.assertEqual(len(db.drops), 2)

    def test_a_recording_failure_does_not_fail_the_import(self):
        """The drop record is evidence, not a precondition -- losing it must
        never cost the operator the import that was otherwise succeeding."""

        class _BrokenDB:
            def record_import_drop(self, **kw):
                raise RuntimeError("disk full")

        report = self._run(_FakeChartLB([_a("A"), _a("B", "mbid-b")]),
                           _BrokenDB())
        self.assertEqual(report["skipped_no_identifier"], 1)


# ---------------------------------------------------------------------------
# fresh_releases parsing
# ---------------------------------------------------------------------------


def _release(name, rg, mbids=None, release_name="", date="", tags=None):
    r = {"artist_credit_name": name, "release_group_mbid": rg,
         "release_name": release_name, "release_date": date}
    if mbids is not None:
        r["artist_mbids"] = mbids
    if tags is not None:
        r["release_tags"] = tags
    return r


def _fresh_payload(*releases):
    return {"payload": {"releases": list(releases),
                        "count": len(releases)}}


class FreshReleasesParseTest(unittest.TestCase):
    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_maps_release_fields(self):
        c = self._client()
        payload = _fresh_payload(
            _release("Radiohead", "rg1", ["rh"], "OK Computer", "2026-07-01",
                     ["rock", "alternative"]),
        )
        with patch.object(c, "get_json", return_value=payload):
            out = c.fresh_releases(7)
        self.assertEqual(out, [{
            "name": "Radiohead", "mbid": "rh", "artist_mbids": ["rh"],
            "release_group_mbid": "rg1",
            "release_name": "OK Computer", "release_date": "2026-07-01",
            "tags": ["rock", "alternative"],
        }])

    def test_missing_artist_mbid_is_none(self):
        c = self._client()
        payload = _fresh_payload(_release("NoMbid", "rg2"))
        with patch.object(c, "get_json", return_value=payload):
            out = c.fresh_releases()
        self.assertEqual(out[0]["mbid"], None)
        self.assertEqual(out[0]["artist_mbids"], [])
        self.assertEqual(out[0]["tags"], [])

    def test_multi_artist_credit_keeps_all_mbids(self):
        # A joint credit carries every credited mbid; `mbid` anchors on the
        # first *usable* one, and non-string junk in the list is dropped
        # rather than crashing the mapping.
        c = self._client()
        payload = _fresh_payload(
            _release("A & B", "rg1", [None, " a ", "b"]),
        )
        with patch.object(c, "get_json", return_value=payload):
            out = c.fresh_releases()
        self.assertEqual(out[0]["mbid"], "a")
        self.assertEqual(out[0]["artist_mbids"], ["a", "b"])

    def test_drops_releases_without_name_or_rg(self):
        c = self._client()
        payload = _fresh_payload(
            _release("Keeper", "rg-ok", ["m"]),
            _release("", "rg-x", ["m"]),          # no artist name
            _release("NoRG", "", ["m"]),          # no release-group mbid
            "garbage",
        )
        with patch.object(c, "get_json", return_value=payload):
            out = c.fresh_releases()
        self.assertEqual([r["name"] for r in out], ["Keeper"])

    def test_unknown_sort_falls_back_and_trailing_slash_url(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return _fresh_payload()

        with patch.object(c, "get_json", side_effect=_capture):
            c.fresh_releases(10, sort="nonsense", past=True, future=True)
        # Trailing slash is required (308 otherwise) — assert it's there.
        self.assertTrue(seen["url"].endswith("/explore/fresh-releases/"))
        self.assertEqual(seen["params"]["sort"], "release_date")
        self.assertEqual(seen["params"]["days"], 10)
        self.assertEqual(seen["params"]["past"], "true")
        self.assertEqual(seen["params"]["future"], "true")

    def test_days_clamped(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["params"] = params
            return _fresh_payload()

        with patch.object(c, "get_json", side_effect=_capture):
            c.fresh_releases(9999)
        self.assertEqual(seen["params"]["days"], 90)

    def test_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, [], {}, {"payload": {}},
                        {"payload": {"releases": "x"}}):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.fresh_releases(), [], payload)


# ---------------------------------------------------------------------------
# _want_release_groups + import_listenbrainz_fresh
# ---------------------------------------------------------------------------


class _FakeAlbumsDb:
    """Records set_album_wanted / set_monitor_mode calls over a fixed album
    roster (mutable, so a fake sync_artist can add rows mid-test)."""

    def __init__(self, albums):
        self._albums = albums
        self.wanted_calls = []
        self.monitor_calls = []

    def get_albums_for_artist(self, artist_id):
        return [dict(a) for a in self._albums]

    def set_album_wanted(self, album_id, wanted):
        self.wanted_calls.append((album_id, wanted))
        for a in self._albums:
            if a["id"] == album_id:
                a["wanted"] = 1 if wanted else 0

    def set_albums_wanted_bulk(self, album_ids, wanted):
        for aid in album_ids:
            self.set_album_wanted(aid, wanted)

    def set_monitor_mode(self, artist_id, monitor_mode):
        self.monitor_calls.append((artist_id, monitor_mode))


def _album(album_id, rg, *, owned=0, monitored=1, wanted=0):
    return {"id": album_id, "mb_release_group_id": rg, "owned": owned,
            "monitored": monitored, "wanted": wanted}


class WantReleaseGroupsTest(unittest.TestCase):
    def test_marks_only_monitored_unowned_matches(self):
        db = _FakeAlbumsDb([
            _album(1, "rg-want"),                       # eligible
            _album(2, "rg-owned", owned=1),             # owned -> matched, skip
            _album(3, "rg-unmon", monitored=0),         # not monitored -> skip
            _album(4, "rg-other"),                      # not requested
        ])
        stats = sync._want_release_groups(
            db, 99, ["rg-want", "rg-owned", "rg-unmon", "rg-missing"],
        )
        self.assertEqual(db.wanted_calls, [(1, True)])
        self.assertEqual(stats["albums_marked"], 1)
        # want/owned/unmon all exist as rows -> matched; missing does not.
        self.assertEqual(stats["releases_matched"], 3)
        self.assertEqual(stats["releases_unmatched"], 1)

    def test_already_wanted_is_noop(self):
        db = _FakeAlbumsDb([_album(1, "rg", wanted=1)])
        stats = sync._want_release_groups(db, 1, ["rg"])
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(stats["albums_marked"], 0)
        self.assertEqual(stats["releases_matched"], 1)

    def test_empty_request_is_noop(self):
        db = _FakeAlbumsDb([_album(1, "rg")])
        stats = sync._want_release_groups(db, 1, [])
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(stats, {"albums_marked": 0, "releases_matched": 0,
                                 "releases_unmatched": 0})

    def test_duplicate_rows_prefer_flippable(self):
        # Pre-dedup remnants: two rows share one release-group; the
        # unmonitored one sorting first must not shadow the eligible one.
        db = _FakeAlbumsDb([_album(1, "rg", monitored=0), _album(2, "rg")])
        stats = sync._want_release_groups(db, 1, ["rg"])
        self.assertEqual(db.wanted_calls, [(2, True)])
        self.assertEqual(stats["albums_marked"], 1)

    def test_duplicate_rows_owned_wins(self):
        # If any duplicate row is owned we already have the release — the
        # unowned twin must not be marked wanted.
        db = _FakeAlbumsDb([_album(1, "rg"), _album(2, "rg", owned=1)])
        stats = sync._want_release_groups(db, 1, ["rg"])
        self.assertEqual(db.wanted_calls, [])
        self.assertEqual(stats["releases_matched"], 1)


class _FakeFreshLB:
    def __init__(self, releases=None):
        self._releases = releases or []
        self.calls = []

    def fresh_releases(self, days=7, *, sort="release_date", past=True,
                       future=False):
        self.calls.append({"days": days, "sort": sort, "past": past,
                           "future": future})
        return [dict(r) for r in self._releases]


def _rel(name, rg, mbid=None, mbids=None):
    if mbids is None:
        mbids = [mbid] if mbid else []
    return {"name": name, "mbid": mbid, "artist_mbids": mbids,
            "release_group_mbid": rg,
            "release_name": "", "release_date": "", "tags": []}


class ImportFreshTest(unittest.TestCase):
    def _run(self, sources, db=None, hook_status="ok", **kwargs):
        captured = {}
        db = db if db is not None else _FakeAlbumsDb([])

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            captured["kw"] = kw
            # Drive each artist's per_artist_hook so the fresh tally is
            # exercised, mimicking _import_artist_list's real behaviour.
            hook = kw.get("per_artist_hook")
            if hook:
                for i, a in enumerate(artists):
                    hook(a, {"artist_id": 100 + i, "status": hook_status})
            return {"fresh": kw.get("seed_value"), "requested": len(artists),
                    "added": len(artists)}

        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            captured["result"] = sync.import_listenbrainz_fresh(
                sources, db, **kwargs,
            )
        return captured

    def test_hook_marks_matching_release_groups_wanted(self):
        lb = _FakeFreshLB([_rel("A", "rg1", "a"), _rel("A", "rg2", "a")])
        db = _FakeAlbumsDb([_album(1, "rg1"), _album(2, "rg2", owned=1)])
        cap = self._run(SimpleNamespace(listenbrainz=lb), db=db)
        # rg1 eligible -> marked; rg2 owned -> matched but not marked.
        self.assertEqual(db.wanted_calls, [(1, True)])
        self.assertEqual(cap["result"]["feed_albums_marked"], 1)
        self.assertEqual(cap["result"]["feed_releases_matched"], 2)

    def test_groups_releases_by_artist(self):
        lb = _FakeFreshLB([
            _rel("Radiohead", "rg1", "rh"),
            _rel("Radiohead", "rg2", "rh"),   # same artist, second release
            _rel("Muse", "rg3", "mu"),
        ])
        cap = self._run(SimpleNamespace(listenbrainz=lb), days=14)
        self.assertEqual(lb.calls[0]["days"], 14)
        artists = {a["name"]: a for a in cap["artists"]}
        self.assertEqual(sorted(artists), ["Muse", "Radiohead"])
        self.assertEqual(artists["Radiohead"]["release_group_mbids"],
                         ["rg1", "rg2"])
        # Release-centric wiring: monitor all, want_scope none, hook present.
        self.assertEqual(cap["kw"]["monitor_mode"], "all")
        self.assertEqual(cap["kw"]["want_scope"], "none")
        self.assertIsNotNone(cap["kw"]["per_artist_hook"])
        self.assertEqual(cap["kw"]["seed_key"], "fresh")

    def test_dedups_repeated_release_group_for_artist(self):
        lb = _FakeFreshLB([
            _rel("A", "rg1", "a"), _rel("A", "rg1", "a"),
        ])
        cap = self._run(SimpleNamespace(listenbrainz=lb))
        self.assertEqual(cap["artists"][0]["release_group_mbids"], ["rg1"])

    def test_want_scope_override_passes_through(self):
        lb = _FakeFreshLB([_rel("A", "rg1", "a")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), want_scope="all")
        self.assertEqual(cap["kw"]["want_scope"], "all")
        self.assertEqual(cap["result"]["want_scope"], "all")

    def test_absent_lb_source_yields_no_artists(self):
        cap = self._run(SimpleNamespace())
        self.assertEqual(cap["artists"], [])
        self.assertEqual(cap["result"]["releases"], 0)

    def test_fetch_genres_threads_through(self):
        lb = _FakeFreshLB([_rel("A", "rg1", "a")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), fetch_genres=True)
        self.assertTrue(cap["kw"]["fetch_genres"])

    def test_hook_reasserts_monitor_all(self):
        # An artist already in the library may sit at 'selected'/'none';
        # under the default monitor-all the hook re-asserts it (like
        # _want_all_unowned does) so the fresh albums qualify for wanting.
        lb = _FakeFreshLB([_rel("A", "rg1", "a")])
        db = _FakeAlbumsDb([_album(1, "rg1")])
        self._run(SimpleNamespace(listenbrainz=lb), db=db)
        self.assertEqual(db.monitor_calls, [(100, "all")])

    def test_monitor_mode_honored_and_skips_reassert(self):
        # monitor_mode is part of the endpoint contract; a non-"all" mode
        # must reach _import_artist_list and suppress the hook's re-assert.
        lb = _FakeFreshLB([_rel("A", "rg1", "a")])
        db = _FakeAlbumsDb([_album(1, "rg1")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), db=db,
                        monitor_mode="none")
        self.assertEqual(cap["kw"]["monitor_mode"], "none")
        self.assertEqual(db.monitor_calls, [])

    def test_existing_artist_resyncs_when_fresh_release_missing(self):
        # Without resync_existing, an existing artist's last sync predates
        # the fresh release, so its album row is missing: the hook re-syncs
        # that one artist and retries, landing the new album on Wanted.
        lb = _FakeFreshLB([_rel("A", "rg-new", "a")])
        db = _FakeAlbumsDb([_album(1, "rg-old")])  # rg-new not synced yet

        def _fake_sync(sources_, db_, artist_id):
            db._albums.append(_album(2, "rg-new"))

        with patch.object(sync, "sync_artist", side_effect=_fake_sync):
            cap = self._run(SimpleNamespace(listenbrainz=lb), db=db,
                            hook_status="exists")
        self.assertIn((2, True), db.wanted_calls)
        self.assertEqual(cap["result"]["feed_albums_marked"], 1)
        self.assertEqual(cap["result"]["feed_releases_unmatched"], 0)

    def test_joint_credit_resolves_canonical_name_for_new_artist(self):
        # A release credited "A & B" anchors on A's mbid; a new artist row
        # must not be created under the joint credit — the canonical name
        # comes from one MB lookup.
        lb = _FakeFreshLB([_rel("A & B", "rg1", "a", mbids=["a", "b"])])
        mb_calls = []

        class _FakeMB:
            def get(self, path, params=None):
                mb_calls.append(path)
                return {"name": "Artist A"}

        class _NoMatchDb(_FakeAlbumsDb):
            def find_artist_by_any_cross_ref(self, **kw):
                return None

        cap = self._run(
            SimpleNamespace(listenbrainz=lb, musicbrainz=_FakeMB()),
            db=_NoMatchDb([]),
        )
        self.assertEqual(mb_calls, ["/artist/a"])
        self.assertEqual(cap["artists"][0]["name"], "Artist A")
        self.assertNotIn("joint_credit", cap["artists"][0])

    def test_joint_credit_prefers_solo_release_name_over_mb_lookup(self):
        # A solo-credited release elsewhere in the feed already names the
        # artist canonically — no MB call needed.
        lb = _FakeFreshLB([
            _rel("A & B", "rg1", "a", mbids=["a", "b"]),
            _rel("Artist A", "rg2", "a"),
        ])

        class _FakeMB:
            def get(self, path, params=None):  # pragma: no cover
                raise AssertionError("MB lookup should not run")

        cap = self._run(SimpleNamespace(listenbrainz=lb, musicbrainz=_FakeMB()))
        self.assertEqual(cap["artists"][0]["name"], "Artist A")
        self.assertEqual(cap["artists"][0]["release_group_mbids"],
                         ["rg1", "rg2"])

    def test_joint_credit_skips_lookup_for_existing_artist(self):
        # The add path dedups on mbid, so an existing artist keeps its stored
        # name — the MB lookup would be a wasted rate-limited call.
        lb = _FakeFreshLB([_rel("A & B", "rg1", "a", mbids=["a", "b"])])

        class _FakeMB:
            def get(self, path, params=None):  # pragma: no cover
                raise AssertionError("MB lookup should not run")

        class _MatchDb(_FakeAlbumsDb):
            def find_artist_by_any_cross_ref(self, **kw):
                return {"id": 7}

        cap = self._run(
            SimpleNamespace(listenbrainz=lb, musicbrainz=_FakeMB()),
            db=_MatchDb([]),
        )
        self.assertEqual(cap["artists"][0]["name"], "A & B")

    def test_joint_credit_without_mb_source_keeps_credit_name(self):
        lb = _FakeFreshLB([_rel("A & B", "rg1", "a", mbids=["a", "b"])])
        cap = self._run(SimpleNamespace(listenbrainz=lb))
        self.assertEqual(cap["artists"][0]["name"], "A & B")
        self.assertNotIn("joint_credit", cap["artists"][0])

    def test_no_hook_resync_when_resync_existing_already_on(self):
        # resync_existing=True already refreshed the discography before the
        # hook ran; a second sync per artist would double the cost.
        lb = _FakeFreshLB([_rel("A", "rg-new", "a")])
        db = _FakeAlbumsDb([_album(1, "rg-old")])
        with patch.object(sync, "sync_artist") as ss:
            self._run(SimpleNamespace(listenbrainz=lb), db=db,
                      hook_status="exists", resync_existing=True)
        ss.assert_not_called()


# ---------------------------------------------------------------------------
# import_listenbrainz_releases_chart (sitewide album chart, release-centric)
# ---------------------------------------------------------------------------


class _FakeReleasesChartLB:
    def __init__(self, releases=None):
        self._releases = releases or []
        self.calls = []

    def top_release_groups_sitewide(self, range_="all_time", count=25,
                                    *, offset=0):
        self.calls.append({"range": range_, "count": count, "offset": offset})
        return [dict(r) for r in self._releases]


class ImportReleasesChartTest(unittest.TestCase):
    """The album-chart wrapper shares _import_release_feed with the fresh
    importer (covered above), so these only pin the wrapper: it pulls the
    sitewide release-group chart with the right args, labels the seed, defaults
    want_scope to none, and — end to end through the real feed machinery —
    wants only the charting release-groups."""

    def _run(self, sources, db=None, **kwargs):
        captured = {}
        db = db if db is not None else _FakeAlbumsDb([])

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            captured["kw"] = kw
            hook = kw.get("per_artist_hook")
            if hook:
                for i, a in enumerate(artists):
                    hook(a, {"artist_id": 100 + i, "status": "ok"})
            return {"albums_chart": kw.get("seed_value"),
                    "requested": len(artists), "added": len(artists)}

        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            captured["result"] = sync.import_listenbrainz_releases_chart(
                sources, db, **kwargs,
            )
        return captured

    def test_pulls_chart_with_args_and_labels_seed(self):
        lb = _FakeReleasesChartLB([_rel("Radiohead", "rg1", "rh")])
        cap = self._run(SimpleNamespace(listenbrainz=lb),
                        count=10, range_="year", offset=3)
        self.assertEqual(lb.calls, [{"range": "year", "count": 10,
                                     "offset": 3}])
        self.assertEqual(cap["kw"]["seed_key"], "albums_chart")
        self.assertEqual(cap["kw"]["seed_value"], "year")
        # Release-centric wiring, like the fresh importer.
        self.assertEqual(cap["kw"]["want_scope"], "none")
        self.assertIsNotNone(cap["kw"]["per_artist_hook"])
        self.assertEqual([a["name"] for a in cap["artists"]], ["Radiohead"])

    def test_wants_only_the_charting_release_groups(self):
        lb = _FakeReleasesChartLB([_rel("A", "rg1", "a")])
        db = _FakeAlbumsDb([_album(1, "rg1"), _album(2, "rg-other")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), db=db)
        # Only the charting rg1 is flipped; rg-other (not charting) is left be.
        self.assertEqual(db.wanted_calls, [(1, True)])
        self.assertEqual(cap["result"]["feed_albums_marked"], 1)

    def test_want_scope_override_passes_through(self):
        lb = _FakeReleasesChartLB([_rel("A", "rg1", "a")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), want_scope="all")
        self.assertEqual(cap["kw"]["want_scope"], "all")
        self.assertEqual(cap["result"]["want_scope"], "all")

    def test_absent_lb_source_yields_no_artists(self):
        cap = self._run(SimpleNamespace(), count=5)
        self.assertEqual(cap["artists"], [])
        self.assertEqual(cap["result"]["releases"], 0)

    def test_fetch_genres_threads_through(self):
        lb = _FakeReleasesChartLB([_rel("A", "rg1", "a")])
        cap = self._run(SimpleNamespace(listenbrainz=lb), fetch_genres=True)
        self.assertTrue(cap["kw"]["fetch_genres"])


# ---------------------------------------------------------------------------
# release_group_tags parsing (Phase 5 genres)
# ---------------------------------------------------------------------------


def _tag(name, count, genre_mbid=None):
    d = {"tag": name, "count": count}
    if genre_mbid is not None:
        d["genre_mbid"] = genre_mbid
    return d


def _meta(rg_tags=None, artist_tags=None):
    block = {}
    if rg_tags is not None:
        block["release_group"] = rg_tags
    if artist_tags is not None:
        block["artist"] = artist_tags
    return {"tag": block}


class ReleaseGroupTagsParseTest(unittest.TestCase):
    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_prefers_release_group_tags_over_artist(self):
        c = self._client()
        payload = {"rg1": _meta(
            rg_tags=[_tag("rock", 5, "g-rock")],
            artist_tags=[_tag("pop", 9, "g-pop")],
        )}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.release_group_tags(["rg1"]), {"rg1": ["rock"]})

    def test_falls_back_to_artist_tags_when_no_release_group(self):
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[],
                                artist_tags=[_tag("pop", 9, "g-pop")])}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.release_group_tags(["rg1"]), {"rg1": ["pop"]})

    def test_falls_back_to_artist_when_rg_tags_all_freeform(self):
        # A non-empty release-group list that genres_only filters away
        # entirely must still fall back to the artist's canonical genres.
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[_tag("seen live", 12)],
                                artist_tags=[_tag("shoegaze", 40, "g-sg")])}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.release_group_tags(["rg1"]),
                             {"rg1": ["shoegaze"]})

    def test_genre_mbid_filter_default(self):
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[
            _tag("shoegaze", 10, "g-sg"), _tag("freeform noise", 20),
        ])}
        with patch.object(c, "get_json", return_value=payload):
            # genres_only drops the tag with no genre_mbid despite its count.
            self.assertEqual(c.release_group_tags(["rg1"]), {"rg1": ["shoegaze"]})

    def test_genres_only_false_keeps_freeform(self):
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[
            _tag("shoegaze", 10, "g-sg"), _tag("freeform", 20),
        ])}
        with patch.object(c, "get_json", return_value=payload):
            out = c.release_group_tags(["rg1"], genres_only=False)
        # Count desc: freeform(20) before shoegaze(10).
        self.assertEqual(out, {"rg1": ["freeform", "shoegaze"]})

    def test_count_order_and_casefold_dedup(self):
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[
            _tag("Rock", 5, "g"), _tag("metal", 20, "g"), _tag("rock", 1, "g"),
        ])}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.release_group_tags(["rg1"]),
                             {"rg1": ["metal", "Rock"]})

    def test_release_groups_without_tags_absent(self):
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[_tag("rock", 5, "g")]),
                   "rg2": _meta(rg_tags=[]),  # nothing usable
                   "rg3": "garbage"}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.release_group_tags(["rg1", "rg2", "rg3"]),
                             {"rg1": ["rock"]})

    def test_empty_or_blank_mbids_short_circuit(self):
        c = self._client()
        with patch.object(c, "get_json") as gj:
            self.assertEqual(c.release_group_tags([]), {})
            self.assertEqual(c.release_group_tags(["  ", "", None]), {})
        gj.assert_not_called()

    def test_batches_requests(self):
        c = self._client()
        calls = []

        def _capture(url, params=None, **kw):
            calls.append(params["release_group_mbids"].split(","))
            return {}

        mbids = [f"rg{i}" for i in range(120)]
        with patch.object(c, "get_json", side_effect=_capture):
            c.release_group_tags(mbids)
        # 50 + 50 + 20 across three requests.
        self.assertEqual([len(b) for b in calls], [50, 50, 20])

    def test_request_targets_metadata_endpoint(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return {}

        with patch.object(c, "get_json", side_effect=_capture):
            c.release_group_tags(["rg1", "rg1", "rg2"])  # dedups rg1
        self.assertIn("/1/metadata/release_group/", seen["url"])
        self.assertEqual(seen["params"]["inc"], "tag")
        self.assertEqual(seen["params"]["release_group_mbids"], "rg1,rg2")

    def test_malformed_response_returns_empty(self):
        c = self._client()
        for payload in (None, [], "x", 5):
            with patch.object(c, "get_json", return_value=payload):
                self.assertEqual(c.release_group_tags(["rg1"]), {}, payload)


# ---------------------------------------------------------------------------
# _enrich_artist_genres
# ---------------------------------------------------------------------------


class _FakeGenresDb:
    def __init__(self, albums, genres=None):
        self._albums = albums
        self._genres = genres or {}  # album_id -> existing genre rows
        self.bulk_calls = []

    def get_albums_for_artist(self, artist_id):
        return [dict(a) for a in self._albums]

    def get_genres_for_album(self, album_id):
        return list(self._genres.get(album_id, []))

    def set_album_genres_bulk(self, items):
        self.bulk_calls.append(list(items))
        return []


class _FakeTagsLB:
    def __init__(self, by_rg=None):
        self._by_rg = by_rg or {}
        self.calls = []

    def release_group_tags(self, mbids, *, genres_only=True):
        self.calls.append({"mbids": list(mbids), "genres_only": genres_only})
        want = set(mbids)
        return {rg: list(g) for rg, g in self._by_rg.items() if rg in want}


class GenreGapReleaseGroupsTest(unittest.TestCase):
    def test_only_unowned_untagged_albums_with_rg(self):
        # Owned albums keep their scanned genres; already-tagged unowned
        # albums keep what they have (fill gaps only); no-rg rows can't be
        # looked up at all.
        db = _FakeGenresDb(
            [_album(1, "rg1"), _album(2, "rg2", owned=1), _album(3, ""),
             _album(4, "rg4")],
            genres={4: [{"name": "curated"}]},
        )
        self.assertEqual(sync._genre_gap_release_groups(db, 7), {1: "rg1"})

    def test_no_gaps_returns_empty(self):
        db = _FakeGenresDb([_album(1, "rg", owned=1)])
        self.assertEqual(sync._genre_gap_release_groups(db, 7), {})


class ApplyGenreTagsTest(unittest.TestCase):
    def test_one_fetch_covers_every_artists_gaps(self):
        # The whole point of the split: gaps from many artists ride in ONE
        # release_group_tags call (which batches 50 mbids per request), not
        # one call per artist.
        db = _FakeGenresDb([])
        lb = _FakeTagsLB({"rg1": ["rock"], "rg2": ["pop"]})
        n = sync._apply_genre_tags(
            SimpleNamespace(listenbrainz=lb), db,
            {1: "rg1", 2: "rg2", 3: "rg-miss"},
        )
        self.assertEqual(len(lb.calls), 1)
        self.assertEqual(sorted(lb.calls[0]["mbids"]),
                         ["rg-miss", "rg1", "rg2"])
        self.assertEqual(db.bulk_calls, [[(1, ["rock"]), (2, ["pop"])]])
        self.assertEqual(n, 2)

    def test_absent_lb_or_empty_map_noop(self):
        db = _FakeGenresDb([])
        self.assertEqual(
            sync._apply_genre_tags(SimpleNamespace(), db, {1: "rg"}), 0,
        )
        lb = _FakeTagsLB({})
        self.assertEqual(
            sync._apply_genre_tags(SimpleNamespace(listenbrainz=lb), db, {}),
            0,
        )
        self.assertEqual(lb.calls, [])


class ImportGenreBatchingTest(unittest.TestCase):
    def test_one_metadata_fetch_for_whole_import(self):
        lb = _FakeTagsLB({"rg-a": ["rock"], "rg-b": ["pop"]})
        albums = {101: [_album(1, "rg-a")], 102: [_album(2, "rg-b")]}

        class _Db:
            def __init__(self):
                self.bulk_calls = []

            def artists_by_normalized_name(self, normalized_name):
                # Nothing held under the name, so the importer's namesake
                # check for a feed-supplied MBID has nothing to clash with.
                return []

            def blocked_artist_keys(self):
                # Nothing blocked: this test is about genre batching, and a
                # seeded list would only add a name neither entry uses.
                return frozenset(), frozenset()

            def get_albums_for_artist(self, artist_id):
                return [dict(a) for a in albums[artist_id]]

            def get_genres_for_album(self, album_id):
                return []

            def set_album_genres_bulk(self, items):
                self.bulk_calls.append(sorted(items))
                return []

        db = _Db()
        ids = iter([101, 102])

        def _fake_add(sources_, db_, **kw):
            return {"status": "ok", "artist_id": next(ids)}

        sources = SimpleNamespace(listenbrainz=lb)
        with patch.object(sync, "add_and_sync_artist",
                          side_effect=_fake_add):
            summary = sync._import_artist_list(
                sources, db,
                [{"name": "A", "mbid": "ma"}, {"name": "B", "mbid": "mb"}],
                seed_key="tag", seed_value="t",
                monitor_mode="none", want_scope="none",
                max_workers=1, fetch_genres=True,
            )
        self.assertEqual(len(lb.calls), 1)
        self.assertEqual(sorted(lb.calls[0]["mbids"]), ["rg-a", "rg-b"])
        self.assertEqual(db.bulk_calls, [[(1, ["rock"]), (2, ["pop"])]])
        self.assertEqual(summary["genres_albums_tagged"], 2)


# ---------------------------------------------------------------------------
# enrich_library_genres (library-wide genre backfill)
# ---------------------------------------------------------------------------


class _FakeLibraryGenresDb:
    def __init__(self, rows):
        self._rows = rows          # [{album_id, mb_release_group_id, owned}]
        self.bulk_calls = []
        self.needing_calls = []

    def albums_needing_genres(self, limit=None, *, include_owned=False):
        self.needing_calls.append({"limit": limit, "include_owned": include_owned})
        return [dict(r) for r in self._rows]

    def set_album_genres_bulk(self, items):
        self.bulk_calls.append(list(items))
        return []


class _FakeRGTagsLB:
    def __init__(self, by_rg, boom=None):
        self.by_rg = by_rg          # {rg: [genres]}
        self.boom = boom            # rg that raises when present in a chunk
        self.calls = []

    def release_group_tags(self, mbids, *, genres_only=True):
        self.calls.append(list(mbids))
        if self.boom is not None and self.boom in mbids:
            raise RuntimeError("chunk failed")
        want = set(mbids)
        return {rg: list(g) for rg, g in self.by_rg.items() if rg in want}


def _need(album_id, rg, owned=0):
    return {"album_id": album_id, "mb_release_group_id": rg, "owned": owned}


class EnrichLibraryGenresTest(unittest.TestCase):
    def test_groups_writes_and_summary(self):
        db = _FakeLibraryGenresDb([
            _need(1, "rg-a"), _need(2, "rg-a"),   # two albums share a RG
            _need(3, "rg-b"), _need(4, "rg-c"),   # rg-c has no tags
        ])
        lb = _FakeRGTagsLB({"rg-a": ["rock"], "rg-b": ["jazz"]})
        summary = sync.enrich_library_genres(
            SimpleNamespace(listenbrainz=lb), db, max_workers=2,
        )
        written = {aid: g for call in db.bulk_calls for (aid, g) in call}
        self.assertEqual(written, {1: ["rock"], 2: ["rock"], 3: ["jazz"]})
        self.assertEqual(summary["albums_considered"], 4)
        self.assertEqual(summary["release_groups"], 3)
        self.assertEqual(summary["albums_tagged"], 3)
        self.assertEqual(summary["owned_overwritten"], 0)
        self.assertFalse(summary["overwrite_owned"])

    def test_overwrite_owned_passes_flag_and_tallies(self):
        db = _FakeLibraryGenresDb([_need(1, "rg-a", owned=1), _need(2, "rg-b")])
        lb = _FakeRGTagsLB({"rg-a": ["rock"], "rg-b": ["jazz"]})
        summary = sync.enrich_library_genres(
            SimpleNamespace(listenbrainz=lb), db,
            overwrite_owned=True, max_workers=2,
        )
        self.assertTrue(db.needing_calls[0]["include_owned"])
        self.assertEqual(summary["albums_tagged"], 2)
        self.assertEqual(summary["owned_overwritten"], 1)  # only album 1 owned

    def test_chunks_at_genre_chunk(self):
        rows = [_need(i, f"rg-{i}") for i in range(3)]
        db = _FakeLibraryGenresDb(rows)
        lb = _FakeRGTagsLB({})   # no tags; we only count requests
        with patch.object(sync, "GENRE_CHUNK", 1):
            summary = sync.enrich_library_genres(
                SimpleNamespace(listenbrainz=lb), db, max_workers=1,
            )
        self.assertEqual(len(lb.calls), 3)       # one request per RG
        self.assertEqual(summary["chunks"], 3)

    def test_progress_callback(self):
        rows = [_need(i, f"rg-{i}") for i in range(3)]
        db = _FakeLibraryGenresDb(rows)
        lb = _FakeRGTagsLB({"rg-0": ["a"], "rg-1": ["b"], "rg-2": ["c"]})
        seen = []
        with patch.object(sync, "GENRE_CHUNK", 1):
            summary = sync.enrich_library_genres(
                SimpleNamespace(listenbrainz=lb), db, max_workers=1,
                progress=lambda done, total, tagged: seen.append((done, total, tagged)),
            )
        self.assertEqual(seen[-1], (3, 3, 3))    # final: all chunks done
        self.assertEqual(summary["albums_tagged"], 3)

    def test_failed_chunk_tallied_others_land(self):
        db = _FakeLibraryGenresDb([_need(1, "good"), _need(2, "BOOM")])
        lb = _FakeRGTagsLB({"good": ["rock"]}, boom="BOOM")
        with patch.object(sync, "GENRE_CHUNK", 1):
            summary = sync.enrich_library_genres(
                SimpleNamespace(listenbrainz=lb), db, max_workers=1,
            )
        self.assertEqual(summary["albums_tagged"], 1)   # good chunk still wrote
        self.assertEqual(len(summary["errors"]), 1)

    def test_absent_lb_source_noop(self):
        db = _FakeLibraryGenresDb([_need(1, "rg-a")])
        summary = sync.enrich_library_genres(SimpleNamespace(), db, max_workers=2)
        self.assertEqual(db.bulk_calls, [])
        self.assertEqual(summary["albums_tagged"], 0)
        self.assertEqual(summary["release_groups"], 1)  # grouping still reported


# ---------------------------------------------------------------------------
# import_listenbrainz_similar_from_library (seed-from-library)
# ---------------------------------------------------------------------------


class _FakeLibraryDb:
    """Stands in for Database.get_artists(cross_ref=True): a fixed roster of
    {id, name, mb_id, deezer_id, discogs_id} rows, returned name-sorted like
    the real query (the caller relies on that order for `max_seeds`)."""

    def __init__(self, artists):
        self._artists = sorted(
            artists, key=lambda a: (a.get("name") or "").casefold(),
        )

    def get_artists(self, *, cross_ref=False, with_genres=True, **kw):
        return [dict(a) for a in self._artists]

    def get_setting(self, key):
        # No DB overrides: the parallel seed gather sizes its worker pool
        # via default_parallel_artists(db) -> settings.resolve(db, ...).
        return None


class _FakeLibrarySimilarLB:
    """Similar-artists source keyed per seed mbid (unlike _FakeSimilarLB,
    which returns one fixed list for any seed)."""

    def __init__(self, by_mbid=None):
        self._by_mbid = by_mbid or {}
        self.calls = []

    def similar_artists(self, mbid, count=25, *, offset=0):
        self.calls.append({"mbid": mbid, "count": count, "offset": offset})
        return [dict(a) for a in self._by_mbid.get(mbid, [])]


def _lib_row(name, mb_id=None, artist_id=1):
    return {"id": artist_id, "name": name, "mb_id": mb_id,
            "deezer_id": None, "discogs_id": None}


class ImportFromLibraryTest(unittest.TestCase):
    def _run(self, db, lb, **kwargs):
        captured = {}

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            captured["kw"] = kw
            return {"library": kw.get("seed_value"), "requested": len(artists),
                    "added": len(artists), "already_existing": 0}

        sources = SimpleNamespace(listenbrainz=lb)
        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            captured["result"] = sync.import_listenbrainz_similar_from_library(
                sources, db, **kwargs,
            )
        return captured

    def test_only_mbid_artists_seed_via_seed_mbid_path(self):
        # B has no mb_id, so it is never used as a seed (LB is MBID-keyed).
        db = _FakeLibraryDb([
            _lib_row("A", "a", 1), _lib_row("B", None, 2),
            _lib_row("C", "c", 3),
        ])
        lb = _FakeLibrarySimilarLB({
            "a": [_a("Nirvana", "nv")], "c": [_a("Muse", "mu")],
        })
        cap = self._run(db, lb, per_seed=5)
        # Gathering may run in parallel, so compare the call set, not order.
        self.assertEqual(sorted(c["mbid"] for c in lb.calls), ["a", "c"])
        self.assertEqual(sorted(a["name"] for a in cap["artists"]),
                         ["Muse", "Nirvana"])

    def test_drops_neighbours_already_in_library(self):
        # Muse already owned (by mbid), Ride already owned (by name, no mbid).
        db = _FakeLibraryDb([
            _lib_row("Seed", "s", 1), _lib_row("Muse", "mu", 2),
            _lib_row("Ride", None, 3),
        ])
        lb = _FakeLibrarySimilarLB({
            "s": [_a("Muse", "mu"), _a("ride"), _a("Nirvana", "nv")],
        })
        cap = self._run(db, lb, per_seed=10)
        self.assertEqual([a["name"] for a in cap["artists"]], ["Nirvana"])

    def test_candidate_order_follows_seed_order(self):
        # Gathering may run in parallel, but candidates must come out in
        # seed order (dedup depends on a stable first-seen winner).
        db = _FakeLibraryDb([
            _lib_row("A", "a", 1), _lib_row("B", "b", 2),
            _lib_row("C", "c", 3),
        ])
        lb = _FakeLibrarySimilarLB({
            "a": [_a("N1", "n1")], "b": [_a("N2", "n2")],
            "c": [_a("N1", "n1"), _a("N3", "n3")],  # dup of A's neighbour
        })
        cap = self._run(db, lb, per_seed=5)
        self.assertEqual([a["name"] for a in cap["artists"]],
                         ["N1", "N2", "N3"])

    def test_drops_mbid_neighbour_matching_owned_name_only_row(self):
        # Ride is owned without an mb_id; the same artist arriving from LB
        # *with* an mbid must still be recognized as owned (either identity
        # key matching counts — see _artist_keys) and not re-added.
        db = _FakeLibraryDb([
            _lib_row("Seed", "s", 1), _lib_row("Ride", None, 2),
        ])
        lb = _FakeLibrarySimilarLB({
            "s": [_a("Ride", "ride-mbid"), _a("Nirvana", "nv")],
        })
        cap = self._run(db, lb, per_seed=10)
        self.assertEqual([a["name"] for a in cap["artists"]], ["Nirvana"])

    def test_dedups_same_neighbour_across_seeds(self):
        db = _FakeLibraryDb([_lib_row("A", "a", 1), _lib_row("B", "b", 2)])
        lb = _FakeLibrarySimilarLB({
            "a": [_a("Nirvana", "nv")], "b": [_a("Nirvana", "nv")],
        })
        cap = self._run(db, lb, per_seed=5)
        self.assertEqual([a["name"] for a in cap["artists"]], ["Nirvana"])

    def test_max_seeds_caps_seed_count(self):
        db = _FakeLibraryDb([
            _lib_row("A", "a", 1), _lib_row("B", "b", 2), _lib_row("C", "c", 3),
        ])
        lb = _FakeLibrarySimilarLB({
            "a": [_a("N1", "n1")], "b": [_a("N2", "n2")], "c": [_a("N3", "n3")],
        })
        cap = self._run(db, lb, per_seed=5, max_seeds=2)
        # Name-sorted seeds, first two only (call order may be parallel).
        self.assertEqual(sorted(c["mbid"] for c in lb.calls), ["a", "b"])
        self.assertEqual(cap["result"]["seeds_considered"], 2)

    def test_passes_scope_kwargs_to_import_artist_list(self):
        db = _FakeLibraryDb([_lib_row("A", "a", 1)])
        lb = _FakeLibrarySimilarLB({"a": [_a("Nirvana", "nv")]})
        cap = self._run(
            db, lb, per_seed=3, monitor_mode="none",
            want_scope="popular", popular_top_n=7, resync_existing=True,
        )
        kw = cap["kw"]
        self.assertEqual(kw["seed_key"], "library")
        self.assertEqual(kw["monitor_mode"], "none")
        self.assertEqual(kw["want_scope"], "popular")
        self.assertEqual(kw["popular_top_n"], 7)
        self.assertEqual(kw["resync_existing"], True)
        # per_seed is the LB neighbour count, threaded to similar_artists.
        self.assertEqual(lb.calls[0]["count"], 3)

    def test_summary_carries_seed_and_candidate_counts(self):
        db = _FakeLibraryDb([_lib_row("A", "a", 1), _lib_row("B", "b", 2)])
        lb = _FakeLibrarySimilarLB({
            "a": [_a("Nirvana", "nv")], "b": [],  # B yields nothing
        })
        cap = self._run(db, lb, per_seed=5)
        r = cap["result"]
        self.assertEqual(r["seeds_considered"], 2)
        self.assertEqual(r["seeds_used"], 1)  # only A returned neighbours
        self.assertEqual(r["candidates"], 1)

    def test_fetch_genres_threads_through(self):
        db = _FakeLibraryDb([_lib_row("A", "a", 1)])
        lb = _FakeLibrarySimilarLB({"a": [_a("N", "n")]})
        cap = self._run(db, lb, per_seed=3, fetch_genres=True)
        self.assertTrue(cap["kw"]["fetch_genres"])

    def test_absent_lb_source_yields_no_candidates(self):
        db = _FakeLibraryDb([_lib_row("A", "a", 1)])
        captured = {}

        def _fake_import(sources_, db_, artists, **kw):
            captured["artists"] = artists
            return {"requested": len(artists)}

        # A partial registry with no listenbrainz attribute (see the getattr
        # guard house pattern) must degrade to zero candidates, not crash.
        sources = SimpleNamespace()
        with patch.object(sync, "_import_artist_list", side_effect=_fake_import):
            result = sync.import_listenbrainz_similar_from_library(
                sources, db, per_seed=5,
            )
        self.assertEqual(captured["artists"], [])
        self.assertEqual(result["candidates"], 0)


class RankCoercionTest(unittest.TestCase):
    """Every ranked LB response sorts on a number the API supplied.

    `value or 0` looks defensive and is not: a non-numeric is truthy, so it
    survives the `or` and raises TypeError inside the sort. All three callers
    return a list an importer walks, so the symptom is not a traceback but a
    silently empty result. MusicBrainz has already sent `score` as a string.
    """

    def _client(self) -> ListenBrainzClient:
        return ListenBrainzClient("ua")

    def test_top_tracks_ranks_a_stringified_listen_count(self):
        c = self._client()
        payload = [_rec("Mid", "50"), _rec("Top", 100), _rec("Low", "10")]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1", limit=10)
        self.assertEqual([t.title for t in out], ["Top", "Mid", "Low"])

    def test_similar_artists_ranks_a_stringified_score(self):
        c = self._client()
        payload = [_sim("Mid", "m", "50"), _sim("Top", "t", 100),
                   _sim("Low", "l", "10")]
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("seed-mbid", 25)
        self.assertEqual([a["name"] for a in out], ["Top", "Mid", "Low"])

    def test_a_fractional_score_still_ranks_fractionally(self):
        # float, not int: rounding 0.9 and 0.1 both to 0 would flatten the
        # ranking this endpoint exists to provide.
        c = self._client()
        payload = [_sim("Low", "l", 0.1), _sim("Top", "t", 0.9)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("seed-mbid", 25)
        self.assertEqual([a["name"] for a in out], ["Top", "Low"])

    def test_release_group_tags_ranks_a_stringified_count(self):
        c = self._client()
        payload = {"rg1": _meta(rg_tags=[
            _tag("pop", "9", "g-pop"), _tag("rock", 50, "g-rock"),
        ])}
        with patch.object(c, "get_json", return_value=payload):
            self.assertEqual(c.release_group_tags(["rg1"]),
                             {"rg1": ["rock", "pop"]})

    def test_junk_ranks_as_zero_rather_than_taking_the_sort_down(self):
        c = self._client()
        payload = [_rec("Junk", "lots"), _rec("Real", 5)]
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_tracks(mbid="u1", limit=10)
        self.assertEqual([t.title for t in out], ["Real", "Junk"])


class TokenAndPacingTest(unittest.TestCase):
    """LISTENBRAINZ_TOKEN (2026-10-02). The popularity API answers 401
    keyless, so the token has to reach THAT call -- and only that call: the
    keyless endpoints keep their per-IP budgets and their lanes. LB's
    remaining-calls header has to reach the limiter, which it never did, and
    a count from one window must not outlive it."""

    PROXY = dict(proxy_url="http://proxy:8080", rate_limit_profile="proxy",
                 proxy_ip_count=13)

    def _session_auth(self, client):
        return [lane.session.headers.get("Authorization")
                for lane in client._pool.lanes]

    def _call_headers(self, client, fn):
        with patch.object(client, "_get_json_with_status",
                          return_value=([], 200)) as call:
            fn()
        return call.call_args.kwargs

    def test_the_token_rides_the_popularity_call(self):
        c = ListenBrainzClient("ua", token=" 01ce-token ")
        self.assertTrue(c.has_token)
        kw = self._call_headers(c, lambda: c.top_tracks(mbid="u1"))
        self.assertEqual(kw["headers"], {"Authorization": "Token 01ce-token"})

    def test_the_token_rides_nothing_else(self):
        """Charts, similar artists, genres: keyless endpoints, billed to the
        per-IP budget as before -- not to the token's."""
        c = ListenBrainzClient("ua", token="t")
        self.assertEqual(self._session_auth(c), [None])
        kw = self._call_headers(
            c, lambda: c.top_artists_sitewide("all_time", 5))
        self.assertIsNone(kw["headers"])

    def test_no_token_sends_no_authorization(self):
        for token in ("", "   "):
            c = ListenBrainzClient("ua", token=token)
            self.assertFalse(c.has_token)
            kw = self._call_headers(c, lambda: c.top_tracks(mbid="u1"))
            self.assertIsNone(kw["headers"])

    def test_lanes_are_one_per_proxy_ip_token_or_not(self):
        """A token must not cut genre enrichment and the importers to one
        lane: it only changes the popularity call."""
        for token in ("", "t"):
            c = ListenBrainzClient("ua", token=token, **self.PROXY)
            self.assertEqual(len(c._pool.lanes), 13, token)

    def test_remaining_header_reaches_the_limiter_by_default(self):
        c = ListenBrainzClient("ua")
        kw = self._call_headers(
            c, lambda: c.get_json("https://api.listenbrainz.org/x"))
        self.assertEqual(kw["rate_limit_header"], "X-RateLimit-Remaining")
        kw = self._call_headers(c, lambda: c.top_tracks(mbid="u1"))
        self.assertEqual(kw["rate_limit_header"], "X-RateLimit-Remaining")

    def test_an_exhausted_window_sleeps_lbs_window_not_a_minute(self):
        """LB's window is ~10 s (X-RateLimit-Reset-In). The limiter's
        default 60 s would park the lane six times longer than asked."""
        c = ListenBrainzClient("ua")
        limiter = c._pool.lanes[0].limiter
        with patch("sources._lanes.time.monotonic", return_value=1000.0):
            limiter.update_from_headers("0")
        with patch("sources._lanes.time.sleep") as sleep,                 patch("sources._lanes.time.monotonic", return_value=1000.0):
            limiter.acquire()
        self.assertLessEqual(sleep.call_args.args[0], 15)

    def test_a_stale_zero_expires_with_its_window(self):
        """labs.api sends no X-RateLimit headers, so a 0 read on the main
        host is never replaced by a labs response. Once its window has
        passed it must stop forcing the exhausted-budget backoff."""
        c = ListenBrainzClient("ua")
        limiter = c._pool.lanes[0].limiter
        with patch("sources._lanes.time.monotonic", return_value=1000.0):
            limiter.update_from_headers("0")
        with patch("sources._lanes.time.sleep") as sleep,                 patch("sources._lanes.time.monotonic", return_value=1100.0):
            limiter.acquire()
        self.assertLess(sleep.call_args.args[0] if sleep.called else 0, 1)

    def test_registry_reads_listenbrainz_token_from_env(self):
        import os
        with patch.dict(os.environ, {
            "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
            "PROXY_URL": "", "RATE_LIMIT_PROFILE": "default",
            "LISTENBRAINZ_TOKEN": "env-token",
        }, clear=False):
            reg = sync.build_sources_from_env()
        try:
            kw = self._call_headers(
                reg.listenbrainz,
                lambda: reg.listenbrainz.top_tracks(mbid="u1"))
            self.assertEqual(kw["headers"],
                             {"Authorization": "Token env-token"})
        finally:
            reg.close()


if __name__ == "__main__":
    unittest.main()
