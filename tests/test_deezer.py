"""Tests for sources/deezer.py — focused on resolve_artist, which has
caused silent data-loss.

The 2026-05 incident (second order, after the MB filter bug): resolve_artist
compared names with a raw .lower() and, on no exact match, blindly returned
the top search hit. For artists whose tag name differs from Deezer's catalog
spelling by punctuation/accents (curly vs straight quotes, en-dash vs hyphen)
or script (CJK/Cyrillic vs a romanized entry), the exact match failed and the
top hit was frequently a thin tribute/karaoke/duplicate page with no
discography. Those artists got a deezer_id stored but synced zero albums, so
no album row ever received a deezer_album_id.

These tests lock in:
  1. Normalized name matching (punctuation/accent-insensitive).
  2. Among same-name candidates, the one with the larger catalog wins.
  3. No-match falls back to the most-populated result, not results[0].
  4. Empty search -> None.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sources import SourceUnavailable
from sources.lookupcache import clear_all_caches
from sources.deezer import DeezerClient, DeezerError, album_count_parts
from tests.test_base_client import _FakeResp, _FakeSession


def _make_client() -> DeezerClient:
    return DeezerClient(token="", user_agent="seekr-test/1.0 ( test@example.com )")


def _result(id_, name, nb_album=0, nb_fan=0):
    return {"id": id_, "name": name, "nb_album": nb_album, "nb_fan": nb_fan}


class ResolveArtistTest(unittest.TestCase):
    def _resolve(self, name, results):
        client = _make_client()
        with patch.object(client, "get", return_value={"data": results}):
            return client.resolve_artist(name)

    def test_none_when_no_results(self):
        self.assertIsNone(self._resolve("Nobody", []))

    def test_punctuation_insensitive_match(self):
        """Tag name with a curly apostrophe must match Deezer's straight one."""
        rid = self._resolve(
            "Rag’n’Bone Man",                       # curly U+2019
            [_result(99, "Rag'n'Bone Man", nb_album=7)],      # straight quote
        )
        self.assertEqual(rid, 99)

    def test_endash_vs_hyphen_match(self):
        rid = self._resolve(
            "Bachman–Turner Overdrive",                  # en-dash
            [_result(42, "Bachman-Turner Overdrive", nb_album=12)],
        )
        self.assertEqual(rid, 42)

    def test_prefers_larger_catalog_among_same_name(self):
        """The 'Cat Stevens' case: an empty duplicate page must lose to the
        populated canonical one even though both match the name exactly."""
        rid = self._resolve(
            "Cat Stevens",
            [
                _result(1, "Cat Stevens", nb_album=0, nb_fan=3),     # thin dup
                _result(2, "Cat Stevens", nb_album=30, nb_fan=900),  # real
            ],
        )
        self.assertEqual(rid, 2)

    def test_no_name_match_picks_most_populated_not_first(self):
        """Non-Latin / unmatched name: fall back to the result with the real
        discography, not whatever Deezer ranked first."""
        rid = self._resolve(
            "かめりあ",                       # かめりあ
            [
                _result(10, "Camellia Tribute", nb_album=0, nb_fan=5),
                _result(11, "Camellia", nb_album=40, nb_fan=5000),
            ],
        )
        self.assertEqual(rid, 11)

    def test_exact_match_wins_over_more_populated_other_name(self):
        """A correctly-named smaller artist beats a huge differently-named one."""
        rid = self._resolve(
            "Some Artist",
            [
                _result(1, "Some Artist Mega Hits", nb_album=500),
                _result(2, "Some Artist", nb_album=4),
            ],
        )
        self.assertEqual(rid, 2)


class ListAlbumsTest(unittest.TestCase):
    """list_albums_with_catalog normalises Deezer's record_type ->
    release_type, parses the 4-digit year (rejecting out-of-range), and
    follows the `next` pagination cursor."""

    def test_parses_fields_and_type_map(self):
        client = _make_client()
        page = {
            "data": [
                {"id": 5, "title": "LP", "record_type": "album",
                 "release_date": "1994-08-22", "cover_medium": "c"},
                {"id": 6, "title": "An EP", "record_type": "ep",
                 "release_date": "2001-01-01"},
                {"id": 7, "title": "Single", "record_type": "single",
                 "release_date": ""},
                {"id": 8, "title": "Weird", "record_type": "mystery",
                 "release_date": "1700-01-01"},  # out-of-range year
            ],
        }
        with patch.object(client, "get", return_value=page):
            out = list(client.list_albums_with_catalog(123))
        albums = {a.title: (a, aid) for a, aid in out}
        self.assertEqual(albums["LP"][0].release_type, "Album")
        self.assertEqual(albums["LP"][0].year, 1994)
        self.assertEqual(albums["An EP"][0].release_type, "EP")
        self.assertEqual(albums["Single"][0].release_type, "Single")
        self.assertIsNone(albums["Single"][0].year)  # empty release_date
        self.assertEqual(albums["Weird"][0].release_type, "Other")  # unknown type
        self.assertIsNone(albums["Weird"][0].year)  # year out of range -> None
        self.assertEqual(albums["LP"][1], 5)  # deezer_album_id

    def test_pagination_follows_next(self):
        client = _make_client()
        page1 = {"data": [{"id": 1, "title": "A", "record_type": "album"}],
                 "next": "https://api.deezer.com/next"}
        page2 = {"data": [{"id": 2, "title": "B", "record_type": "album"}]}
        with patch.object(client, "get", side_effect=[page1, page2]):
            out = list(client.list_albums_with_catalog(123))
        self.assertEqual([a.title for a, _ in out], ["A", "B"])

    def test_edge_403_mid_pagination_is_retried_not_fatal(self):
        """Deezer's edge answers an IP-reputation block with 403 + an HTML
        "Access Denied" body (app-level errors come back as 200 + an error
        envelope, so a 403 from api.deezer.com is never an auth failure).
        That block lands most often on page 2+, because only artists with
        >100 releases paginate at all. It must back off and retry rather
        than abort the whole discography."""
        client = _make_client()
        page1 = {"data": [{"id": 1, "title": "A", "record_type": "album"}],
                 "next": "https://api.deezer.com/artist/1/albums?limit=100&index=100"}
        page2 = {"data": [{"id": 2, "title": "B", "record_type": "album"}]}
        session = _FakeSession([
            _FakeResp(200, page1),
            _FakeResp(403, text="<HTML><H1>Access Denied</H1>"),
            _FakeResp(200, page2),
        ])
        client._pool._lanes[0].session = session
        with patch("sources.time.sleep"):
            out = list(client.list_albums_with_catalog(1))
        self.assertEqual([a.title for a, _ in out], ["A", "B"])
        self.assertEqual(session.calls, 3)
        self.assertEqual(client.rate_limit_hits, 1)

    def test_raises_on_transport_failure(self):
        """get_json returns None on HTTP/transport failure. The album listing
        must surface that as an exception so sync_artist refuses to stamp
        synced_at — a silent empty yield would record a Deezer-anchored artist
        as fully synced with zero albums (mirrors Discogs/MusicBrainz)."""
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(DeezerError):
                list(client.list_albums_with_catalog(123))

    def test_raises_on_failure_partway_through_pagination(self):
        """A page-2 failure must raise, not silently truncate the
        discography after page 1's results."""
        client = _make_client()
        page1 = {"data": [{"id": 1, "title": "A", "record_type": "album"}],
                 "next": "https://api.deezer.com/next"}
        with patch.object(client, "get", side_effect=[page1, None]):
            with self.assertRaises(DeezerError):
                list(client.list_albums_with_catalog(123))

    def test_raises_on_error_envelope(self):
        """Deezer reports quota exhaustion as HTTP 200 + {"error": ...};
        treating that as an empty discography is the same silent truncation
        as a transport failure."""
        client = _make_client()
        body = {"error": {"type": "Exception",
                          "message": "Quota limit exceeded", "code": 4}}
        with patch.object(client, "get", return_value=body):
            with self.assertRaises(DeezerError):
                list(client.list_albums_with_catalog(123))

    def test_data_not_found_envelope_yields_nothing(self):
        """Code 800 (DataException) means the artist id doesn't exist on
        Deezer — an empty discography, not a fault; it must not raise (a
        stale deezer_id would otherwise block synced_at forever)."""
        client = _make_client()
        body = {"error": {"type": "DataException",
                          "message": "no data", "code": 800}}
        with patch.object(client, "get", return_value=body):
            self.assertEqual(list(client.list_albums_with_catalog(123)), [])

    def test_empty_200_yields_nothing(self):
        """A real artist with zero albums is a legitimate 200-OK with an
        empty list — no exception."""
        client = _make_client()
        with patch.object(client, "get", return_value={"data": []}):
            self.assertEqual(list(client.list_albums_with_catalog(123)), [])

    def test_build_catalog_maps_normalized_title(self):
        client = _make_client()
        page = {"data": [
            {"id": 50, "title": "Dummy!", "record_type": "album"},
        ]}
        with patch.object(client, "get", return_value=page):
            catalog = client.build_catalog(123)
        from matching import normalize_title
        self.assertEqual(catalog[normalize_title("Dummy!")], 50)

    def test_build_catalog_keeps_symbol_only_titles_apart(self):
        # All of these used to share the key "", so the last one won and a
        # track fetch for "÷" could be handed the id of "-".
        client = _make_client()
        page = {"data": [
            {"id": 1, "title": "÷", "record_type": "album"},
            {"id": 2, "title": "-", "record_type": "album"},
        ]}
        with patch.object(client, "get", return_value=page):
            catalog = client.build_catalog(123)
        from matching import album_key
        self.assertEqual(catalog[album_key("÷")], 1)
        self.assertEqual(catalog[album_key("-")], 2)


class FetchTracksTest(unittest.TestCase):
    def test_parses_tracks(self):
        client = _make_client()
        body = {"data": [
            {"title": "One", "disk_number": 1, "track_position": 1},
            {"title": "Two", "disk_number": 1, "track_position": 2},
            {"title": "Disc2", "disk_number": 2, "track_position": 1},
        ]}
        with patch.object(client, "get", return_value=body):
            tracks = client.fetch_tracks(999)
        self.assertEqual(len(tracks), 3)
        self.assertEqual(tracks[0].title, "One")
        self.assertEqual(tracks[2].medium_number, 2)

    def test_defaults_for_missing_position_fields(self):
        client = _make_client()
        body = {"data": [{"title": "X"}]}  # no disk_number / track_position
        with patch.object(client, "get", return_value=body):
            tracks = client.fetch_tracks(1)
        self.assertEqual(tracks[0].medium_number, 1)
        self.assertEqual(tracks[0].position, 0)

    def test_pagination_follows_next(self):
        client = _make_client()
        page1 = {"data": [{"title": "One", "disk_number": 1, "track_position": 1}],
                 "next": "https://api.deezer.com/album/1/tracks?index=200"}
        page2 = {"data": [{"title": "Two", "disk_number": 1, "track_position": 2}]}
        with patch.object(client, "get", side_effect=[page1, page2]) as get:
            tracks = client.fetch_tracks(1)
        self.assertEqual([t.title for t in tracks], ["One", "Two"])
        # Second request follows the absolute `next` URL verbatim.
        self.assertEqual(get.call_args.args[0], page1["next"])

    def test_falls_back_to_the_album_payloads_inline_tracklist(self):
        # Deezer answers /album/{id}/tracks with a DataException for albums
        # whose tracklist it will still hand over inline on /album/{id}.
        # Real case: album 10543632 ('Touched'), 5 tracks.
        client = _make_client()

        def fake_get(path, params=None):
            if path.endswith("/tracks"):
                return {"error": {"type": "DataException", "message": "no data",
                                  "code": 800}}
            return {"nb_tracks": 2, "tracks": {"data": [
                {"title": "You Mean So Much To Me"},
                {"title": "Second"},
            ]}}

        with patch.object(client, "get", side_effect=fake_get), \
                self.assertLogs("sources.deezer", level="WARNING"):
            tracks = client.fetch_tracks(10543632)
        self.assertEqual([t.title for t in tracks],
                         ["You Mean So Much To Me", "Second"])
        # The inline payload carries no disk/position, so number sequentially.
        self.assertEqual([t.position for t in tracks], [1, 2])
        self.assertTrue(all(t.medium_number == 1 for t in tracks))

    def test_fallback_returns_none_when_album_has_no_inline_tracks(self):
        # Album resolves and even reports nb_tracks, but Deezer holds no
        # tracklist for it anywhere. Not recoverable — must stay None so the
        # album is retried rather than stamped empty.
        client = _make_client()

        def fake_get(path, params=None):
            if path.endswith("/tracks"):
                return {"data": []}
            return {"nb_tracks": 4, "tracks": {"data": []}}

        with patch.object(client, "get", side_effect=fake_get):
            self.assertIsNone(client.fetch_tracks(1265503))

    def test_fallback_returns_none_when_album_itself_is_gone(self):
        client = _make_client()

        def fake_get(path, params=None):
            return {"error": {"type": "DataException", "message": "no data",
                              "code": 800}}

        with patch.object(client, "get", side_effect=fake_get), \
                self.assertLogs("sources.deezer", level="WARNING"):
            self.assertIsNone(client.fetch_tracks(1023156811))

    def test_no_fallback_request_when_the_tracks_endpoint_succeeds(self):
        client = _make_client()
        body = {"data": [{"title": "One", "disk_number": 1, "track_position": 1}]}
        with patch.object(client, "get", return_value=body) as g:
            client.fetch_tracks(1)
        self.assertEqual(g.call_count, 1)

    def test_no_fallback_after_a_partial_pagination_failure(self):
        # A mid-pagination failure means we already hold a partial list; the
        # inline payload is capped and would silently truncate the album.
        client = _make_client()
        page1 = {"data": [{"title": "One", "disk_number": 1, "track_position": 1}],
                 "next": "https://api.deezer.com/album/1/tracks?index=200"}
        with patch.object(client, "get", side_effect=[page1, None]) as g:
            self.assertIsNone(client.fetch_tracks(1))
        self.assertEqual(g.call_count, 2)

    def test_partial_page_failure_returns_none(self):
        """A failed page mid-pagination must yield None, not a truncated
        list — a partial save would be stamped tracks_synced_at and the
        missing tracks never retried."""
        client = _make_client()
        page1 = {"data": [{"title": "One", "disk_number": 1, "track_position": 1}],
                 "next": "https://api.deezer.com/album/1/tracks?index=200"}
        with patch.object(client, "get", side_effect=[page1, None]):
            self.assertIsNone(client.fetch_tracks(1))

    def test_partial_page_error_envelope_returns_none(self):
        """Same contract as test_partial_page_failure_returns_none, for the
        other way Deezer reports a fault: 200 OK + an error envelope (that is
        how quota exhaustion arrives). The envelope carries no "data" key, so
        without an explicit check the page adds no tracks, "next" is absent,
        the loop exits normally and the page-1 tracks are returned as if
        complete — then saved and stamped tracks_synced_at, never retried.
        Only Deezer paginates tracks, so only Deezer is exposed to this."""
        client = _make_client()
        page1 = {"data": [{"title": "One", "disk_number": 1, "track_position": 1}],
                 "next": "https://api.deezer.com/album/1/tracks?index=200"}
        envelope = {"error": {"code": 4, "message": "Quota limit exceeded",
                              "type": "Exception"}}
        with patch.object(client, "get", side_effect=[page1, envelope]):
            self.assertIsNone(client.fetch_tracks(1))

    def test_error_envelope_on_first_page_returns_none(self):
        client = _make_client()
        envelope = {"error": {"code": 800, "message": "no data",
                              "type": "DataException"}}
        with patch.object(client, "get", return_value=envelope):
            self.assertIsNone(client.fetch_tracks(1))

    def test_none_when_no_data(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertIsNone(client.fetch_tracks(1))

    def test_none_when_empty_track_list(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"data": []}):
            self.assertIsNone(client.fetch_tracks(1))


class TopTracksTest(unittest.TestCase):
    """top_tracks is the best-effort popularity fallback: unlike the album
    listing it must NEVER raise — a failure degrades to [] (the caller's
    'no popularity data' path), never aborts an import worker."""

    def test_limit_param_and_truncation(self):
        client = _make_client()
        body = {"data": [{"title": f"T{i}"} for i in range(10)]}
        with patch.object(client, "get", return_value=body) as get:
            out = client.top_tracks(27, limit=3)
        self.assertEqual(get.call_args.kwargs.get("params")
                         or get.call_args.args[1], {"limit": 3})
        self.assertEqual([t.title for t in out], ["T0", "T1", "T2"])
        self.assertEqual([t.rank for t in out], [1, 2, 3])

    def test_pagination_follows_next_until_limit(self):
        client = _make_client()
        page1 = {"data": [{"title": "One"}, {"title": "Two"}],
                 "next": "https://api.deezer.com/artist/27/top?index=2"}
        page2 = {"data": [{"title": "Three"}]}
        with patch.object(client, "get", side_effect=[page1, page2]) as get:
            out = client.top_tracks(27, limit=3)
        self.assertEqual([t.title for t in out], ["One", "Two", "Three"])
        self.assertEqual([t.rank for t in out], [1, 2, 3])
        # Second request follows the absolute `next` URL verbatim.
        self.assertEqual(get.call_args.args[0], page1["next"])

    def test_stops_at_limit_without_extra_page(self):
        client = _make_client()
        page1 = {"data": [{"title": "One"}, {"title": "Two"}],
                 "next": "https://api.deezer.com/artist/27/top?index=2"}
        with patch.object(client, "get", side_effect=[page1]) as get:
            out = client.top_tracks(27, limit=2)
        self.assertEqual(len(out), 2)
        self.assertEqual(get.call_count, 1)

    def test_data_not_found_envelope_returns_empty(self):
        client = _make_client()
        body = {"error": {"type": "DataException",
                          "message": "no data", "code": 800}}
        with patch.object(client, "get", return_value=body):
            self.assertEqual(client.top_tracks(27), [])

    def test_other_error_envelope_returns_empty_without_raising(self):
        client = _make_client()
        body = {"error": {"type": "Exception",
                          "message": "Quota limit exceeded", "code": 4}}
        with patch.object(client, "get", return_value=body):
            self.assertEqual(client.top_tracks(27), [])

    def test_transport_failure_returns_empty(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertEqual(client.top_tracks(27), [])

    def test_mid_pagination_failure_keeps_partial(self):
        client = _make_client()
        page1 = {"data": [{"title": "One"}],
                 "next": "https://api.deezer.com/artist/27/top?index=1"}
        with patch.object(client, "get", side_effect=[page1, None]):
            out = client.top_tracks(27, limit=5)
        self.assertEqual([t.title for t in out], ["One"])

    def test_blank_titles_skipped(self):
        client = _make_client()
        body = {"data": [{"title": ""}, {"title": "  Real "}, {}]}
        with patch.object(client, "get", return_value=body):
            out = client.top_tracks(27)
        self.assertEqual([(t.title, t.rank) for t in out], [("Real", 1)])


class GetArtistMetaTest(unittest.TestCase):
    def _meta(self, payload):
        client = _make_client()
        with patch.object(client, "get", return_value=payload):
            return client.get_artist_meta(27)

    def test_picks_medium_and_xl(self):
        meta = self._meta({
            "picture": "p.jpg", "picture_medium": "m.jpg",
            "picture_big": "b.jpg", "picture_xl": "xl.jpg",
        })
        self.assertEqual(meta.thumb, "m.jpg")
        self.assertEqual(meta.image, "xl.jpg")
        self.assertIsNone(meta.bio)  # Deezer never carries a bio

    def test_falls_back_to_smaller_sizes(self):
        meta = self._meta({"picture": "p.jpg", "picture_big": "b.jpg"})
        self.assertEqual(meta.thumb, "p.jpg")
        self.assertEqual(meta.image, "b.jpg")

    def test_none_on_transport_failure(self):
        self.assertIsNone(self._meta(None))


_TRACK_BODY = {
    "id": 3135556,
    "isrc": "GBDUW0000059",
    "title": "Harder Better Faster Stronger",
    "duration": 224,
    "artist": {"id": 27, "name": "Daft Punk"},
    "album": {"id": 302127},
}

# Deezer reports "no such item" as HTTP 200 with this envelope, so get_json
# hands it back as a success. Code 800 is DataException -- a real answer.
_NOT_FOUND_BODY = {
    "error": {"type": "DataException", "message": "no data", "code": 800},
}

# Any OTHER error code is a fault, not an answer. Quota exhaustion arrives
# this way, and reading it as "this ISRC does not exist" would turn an outage
# into evidence -- the exact failure mode Stage 1 must never have.
_QUOTA_BODY = {
    "error": {"type": "Exception", "message": "Quota limit exceeded",
              "code": 4},
}


class _CacheIsolated(unittest.TestCase):
    """Base for tests of the cached identifier lookups.

    Lookup results are cached process-wide (sources/lookupcache.py), so a
    value cached by one test would be served to the next and the fake `get`
    would never run -- making a test pass while asserting nothing. Clearing
    per test keeps each one honest about the requests it actually makes.
    """

    def setUp(self):
        clear_all_caches()


class TrackByIsrcTest(_CacheIsolated):
    """Deezer's only Stage 1 key -- /album/upc: was dropped at 46.7%.
    Measured 100% answered at n=30."""

    def test_returns_normalized_track(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_TRACK_BODY):
            self.assertEqual(client.track_by_isrc("GBDUW0000059"), {
                "track_id": 3135556,
                "isrc": "GBDUW0000059",
                "title": "Harder Better Faster Stronger",
                "duration": 224,
                "artist_id": 27,
                "artist_name": "Daft Punk",
                "album_id": 302127,
            })

    def test_data_not_found_envelope_is_a_clean_none(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_NOT_FOUND_BODY):
            self.assertIsNone(client.track_by_isrc("ZZZZZ0000000"))

    def test_other_error_envelope_raises(self):
        """Quota exhaustion is an outage wearing a 200. Treating it as "no
        such ISRC" would let Stage 1 record a refusal it never earned."""
        client = _make_client()
        with patch.object(client, "get", return_value=_QUOTA_BODY):
            with self.assertRaises(SourceUnavailable):
                client.track_by_isrc("GBDUW0000059")

    def test_transport_failure_raises(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.track_by_isrc("GBDUW0000059")

    def test_isrc_is_normalized_before_the_request(self):
        client = _make_client()
        seen = {}

        def fake(url, params=None):
            seen["url"] = url
            return _TRACK_BODY

        with patch.object(client, "get", side_effect=fake):
            client.track_by_isrc(" gbduw-0000059 ")
        self.assertEqual(seen["url"], "/track/isrc:GBDUW0000059")

    def test_blank_isrc_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertIsNone(client.track_by_isrc(""))
        get.assert_not_called()

    def test_track_without_an_artist_is_not_an_answer(self):
        """The artist id is the whole payload of the bridge."""
        client = _make_client()
        body = dict(_TRACK_BODY, artist={})
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.track_by_isrc("GBDUW0000059"))


class GetTrackTest(_CacheIsolated):
    def test_returns_normalized_track(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_TRACK_BODY):
            self.assertEqual(
                client.get_track(3135556)["isrc"], "GBDUW0000059")

    def test_not_found_returns_none(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_NOT_FOUND_BODY):
            self.assertIsNone(client.get_track(1))

    def test_transport_failure_raises(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.get_track(1)


class SearchTrackTest(_CacheIsolated):
    """The first half of the section 5.10 bridge. Returns CANDIDATES: the
    caller accepts one only if its duration is within tolerance, which is
    what keeps the decision a countable threshold rather than a name
    judgement."""

    def test_builds_the_fielded_query_the_probe_measured(self):
        client = _make_client()
        seen = {}

        def fake(url, params=None):
            seen.update({"url": url, "params": params})
            return {"data": [_TRACK_BODY]}

        with patch.object(client, "get", side_effect=fake):
            client.search_track("Da Funk", "Daft Punk")
        self.assertEqual(seen["url"], "/search/track")
        self.assertEqual(
            seen["params"]["q"], 'artist:"Daft Punk" track:"Da Funk"')

    def test_returns_every_usable_candidate_in_order(self):
        client = _make_client()
        second = dict(_TRACK_BODY, id=2, duration=300)
        with patch.object(
            client, "get", return_value={"data": [_TRACK_BODY, second]}
        ):
            got = client.search_track("x", "y")
        self.assertEqual([t["track_id"] for t in got], [3135556, 2])

    def test_quotes_are_neutralized(self):
        """An unescaped quote breaks the fielded query and Deezer silently
        returns unrelated results -- a wrong answer, not an error."""
        client = _make_client()
        seen = {}

        def fake(url, params=None):
            seen["params"] = params
            return {"data": []}

        with patch.object(client, "get", side_effect=fake):
            client.search_track('12" Mix', 'The "Band"')
        self.assertNotIn('12" Mix', seen["params"]["q"])
        self.assertEqual(seen["params"]["q"].count('"'), 4)

    def test_no_results_returns_empty_list(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"data": []}):
            self.assertEqual(client.search_track("x", "y"), [])

    def test_data_not_found_envelope_returns_empty_list(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_NOT_FOUND_BODY):
            self.assertEqual(client.search_track("x", "y"), [])

    def test_other_error_envelope_raises(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_QUOTA_BODY):
            with self.assertRaises(SourceUnavailable):
                client.search_track("x", "y")

    def test_transport_failure_raises(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.search_track("x", "y")

    def test_malformed_entry_does_not_lose_the_good_ones(self):
        client = _make_client()
        body = {"data": [{"id": None}, {"id": 5, "artist": {}}, _TRACK_BODY]}
        with patch.object(client, "get", return_value=body):
            got = client.search_track("x", "y")
        self.assertEqual([t["track_id"] for t in got], [3135556])

    def test_blank_terms_make_no_request(self):
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertEqual(client.search_track("", "Artist"), [])
            self.assertEqual(client.search_track("Title", ""), [])
        get.assert_not_called()




class TrackDurationTest(unittest.TestCase):
    """Deezer serves a duration in the very payload the parser already reads.

    `/album/{id}/tracks` returns `"duration": 320` alongside `disk_number`,
    `track_position` and `title`, and the parser took the other three and
    dropped this one. Stage 3 was recorded as unbuildable because
    `RemoteTrack` had no duration to compare — the data was there and paid
    for the whole time.
    """

    def test_the_duration_is_kept(self):
        client = _make_client()
        body = {"data": [{"title": "One More Time", "disk_number": 1,
                          "track_position": 1, "duration": 320}]}
        with patch.object(client, "get", return_value=body):
            tracks = client.fetch_tracks(302127)
        self.assertEqual(tracks[0].duration_s, 320)

    def test_a_missing_duration_is_None_not_zero(self):
        """Zero is a duration; None is the absence of one. Stage 3 skips a
        track it cannot compare, and a zero would compare — wrongly, against
        every other zero."""
        client = _make_client()
        body = {"data": [{"title": "X", "disk_number": 1, "track_position": 1}]}
        with patch.object(client, "get", return_value=body):
            tracks = client.fetch_tracks(1)
        self.assertIsNone(tracks[0].duration_s)

    def test_an_unparsable_duration_is_None_rather_than_an_exception(self):
        client = _make_client()
        body = {"data": [{"title": "X", "duration": "not a number"}]}
        with patch.object(client, "get", return_value=body):
            tracks = client.fetch_tracks(1)
        self.assertIsNone(tracks[0].duration_s)

    def test_the_inline_fallback_keeps_it_too(self):
        """The fallback path is a second parser of the same shape. It dropped
        position handling once already, which is why it has its own test."""
        client = _make_client()

        def fake_get(path, params=None):
            if path.endswith("/tracks"):
                return {"error": {"type": "DataException", "code": 800}}
            return {"tracks": {"data": [{"title": "A", "duration": 210}]}}

        with patch.object(client, "get", side_effect=fake_get), \
                self.assertLogs("sources.deezer", level="WARNING"):
            tracks = client.fetch_tracks(10543632)
        self.assertEqual(tracks[0].duration_s, 210)

    def test_a_zero_duration_is_None(self):
        """Deezer returns `"duration": 0` for tracks it has no length for.
        Kept as 0 it would compare equal to every other zero-length track and
        agree with all of them."""
        client = _make_client()
        body = {"data": [{"title": "X", "duration": 0}]}
        with patch.object(client, "get", return_value=body):
            tracks = client.fetch_tracks(1)
        self.assertIsNone(tracks[0].duration_s)


class AlbumCountPartsTest(unittest.TestCase):
    def test_plural_and_thousands_separator(self):
        self.assertEqual(album_count_parts({"nb_album": 1234}),
                         ["1,234 albums"])

    def test_singular(self):
        self.assertEqual(album_count_parts({"nb_album": 1}), ["1 album"])

    def test_zero_and_missing_say_nothing(self):
        # A tribute page with no catalogue is the case this exists to expose,
        # but "0 albums" as a subtitle reads like a fetch failure. The row's
        # position at the bottom of the nb_album sort already says it.
        self.assertEqual(album_count_parts({"nb_album": 0}), [])
        self.assertEqual(album_count_parts({}), [])

    def test_a_non_integer_is_ignored_rather_than_formatted(self):
        self.assertEqual(album_count_parts({"nb_album": "many"}), [])
        self.assertEqual(album_count_parts({"nb_album": True}), [])

    def test_a_stringified_count_reads_the_same_as_the_sort_read_it(self):
        # The sort coerces "12" to 12 and ranks the row first; a subtitle
        # that then said nothing would withhold the evidence for that rank
        # from exactly the row it matters most for.
        self.assertEqual(album_count_parts({"nb_album": "12"}), ["12 albums"])


class AnsweredShapeTest(unittest.TestCase):
    """A body that parsed but is not an object is a malformed answer.

    `_answered` read it with `.get()`, which raises AttributeError on a list --
    neither SourceUnavailable nor a clean not-found, so it escaped every
    caller's handling and 500'd the route. It runs INSIDE get_strict, so
    sourcelookup's guard on the returned body is downstream and never got the
    chance to see it.
    """

    def test_a_list_body_is_an_outage_not_a_traceback(self):
        client = _make_client()
        with self.assertRaises(SourceUnavailable):
            client._answered([{"id": 1}], "GET /artist/1")

    def test_a_scalar_body_is_an_outage_too(self):
        client = _make_client()
        for body in ("a string", 42, True):
            with self.subTest(body=body):
                with self.assertRaises(SourceUnavailable):
                    client._answered(body, "GET /artist/1")

    def test_a_real_object_still_passes_through(self):
        client = _make_client()
        self.assertEqual(client._answered({"id": 1, "name": "A"}, "w"),
                         {"id": 1, "name": "A"})

    def test_a_code_800_body_is_still_a_clean_not_found(self):
        client = _make_client()
        self.assertIsNone(
            client._answered({"error": {"code": 800}}, "GET /artist/9"))


class SearchArtistsDetailTest(unittest.TestCase):
    def test_rows_carry_an_album_count(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"data": [
            _result(7, "Savage", nb_album=12),
            _result(8, "Savage", nb_album=1),
        ]}):
            rows = client.search_artists("savage")
        self.assertEqual([r["detail_parts"] for r in rows],
                         [["12 albums"], ["1 album"]])


class CatalogSizeCoercionTest(unittest.TestCase):
    """`(nb_album or 0, ...)` looks safe and is not: a non-integer is truthy,
    survives the `or`, and then raises TypeError inside the sort — taking the
    whole source out silently, because every caller logs and swallows.
    MusicBrainz has already done this with `score`."""

    _MIXED = {"data": [
        {"id": 1, "name": "Savage", "nb_album": "12", "nb_fan": 3},
        {"id": 2, "name": "Savage", "nb_album": 5, "nb_fan": 9},
    ]}

    def test_search_artists_ranks_a_stringified_count_rather_than_raising(self):
        client = _make_client()
        with patch.object(client, "get", return_value=self._MIXED):
            rows = client.search_artists("savage")
        self.assertEqual([r["source_artist_id"] for r in rows], ["1", "2"])

    def test_resolve_artist_picks_the_bigger_catalogue_not_a_traceback(self):
        client = _make_client()
        clear_all_caches()
        with patch.object(client, "get", return_value=self._MIXED):
            self.assertEqual(client.resolve_artist("Savage"), 1)

    def test_junk_ranks_as_zero_rather_than_above_a_real_count(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"data": [
            {"id": 1, "name": "A", "nb_album": "many"},
            {"id": 2, "name": "B", "nb_album": 3},
        ]}):
            rows = client.search_artists("a")
        self.assertEqual([r["source_artist_id"] for r in rows], ["2", "1"])


if __name__ == "__main__":
    unittest.main()
