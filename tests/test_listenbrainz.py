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


if __name__ == "__main__":
    unittest.main()
