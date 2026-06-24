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
from sources.lastfm import LastfmClient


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
        self.assertEqual(out, [
            {"name": "Slowdive", "mbid": "abc-123"},
            {"name": "Ride", "mbid": "def-456"},
        ])

    def test_empty_mbid_becomes_none(self):
        c = self._client()
        payload = {"topartists": {"artist": [{"name": "Nobody", "mbid": ""}]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.top_artists_for_tag("shoegaze")
        self.assertEqual(out, [{"name": "Nobody", "mbid": None}])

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
        self.assertEqual(out, [{"name": "Real", "mbid": "z"}])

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

    def test_request_params_and_limit_clamp(self):
        c = self._client()
        seen = {}

        def _capture(url, params=None, **kw):
            seen["url"] = url
            seen["params"] = params
            return {"topartists": {"artist": []}}

        with patch.object(c, "get_json", side_effect=_capture):
            c.top_artists_for_tag("post-rock", 99999)
        self.assertEqual(seen["params"]["method"], "tag.gettopartists")
        self.assertEqual(seen["params"]["tag"], "post-rock")
        self.assertEqual(seen["params"]["api_key"], "key")
        self.assertEqual(seen["params"]["format"], "json")
        self.assertEqual(seen["params"]["limit"], 1000)  # clamped to MAX_LIMIT

    def test_enabled_flag(self):
        self.assertTrue(LastfmClient("key", "ua").enabled)
        self.assertFalse(LastfmClient("", "ua").enabled)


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
        self.assertEqual(out, [
            {"name": "Ride", "mbid": "def-456"},
            {"name": "Lush", "mbid": "ghi-789"},
        ])

    def test_empty_mbid_becomes_none(self):
        c = self._client()
        payload = {"similarartists": {"artist": [{"name": "Nobody", "mbid": ""}]}}
        with patch.object(c, "get_json", return_value=payload):
            out = c.similar_artists("Slowdive")
        self.assertEqual(out, [{"name": "Nobody", "mbid": None}])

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
        self.assertEqual(out, [{"name": "Real", "mbid": "z"}])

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
        self.assertEqual(seen["params"]["limit"], 1000)  # clamped to MAX_LIMIT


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

    def top_artists_for_tag(self, tag, limit):
        return self._artists

    def similar_artists(self, artist, limit):
        return self._artists


class _FakeResolver:
    """Stub for musicbrainz/deezer/discogs that returns a fixed value."""
    def __init__(self, return_value=None):
        self._rv = return_value

    def resolve_artist(self, name):
        return self._rv


class _FakeDb:
    """Minimal db stand-in for the importer's wanted-marking path.

    Records which artist ids the importer flagged wanted so tests can assert
    a monitor-all import actually lands albums on the Wanted page.
    """

    def __init__(self, needs_track_sync=False):
        self._needs_track_sync = needs_track_sync
        self.wanted_calls = []
        self.monitor_calls = []

    def artist_needs_track_sync(self, artist_id):
        return self._needs_track_sync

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

    def test_no_mbid_resolved_via_deezer(self):
        # When MB returns None but Deezer resolves, artist anchors on Deezer.
        artists = [{"name": "NoId", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 6,
                    "albums_synced": 1, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, mb_rv=None, dz_rv=42),
                _FakeDb(), "ambient", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["no_mbid"], 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source"], "deezer")
        self.assertEqual(calls[0]["source_artist_id"], "42")
        self.assertEqual(calls[0]["deezer_id"], 42)

    def test_no_mbid_resolved_via_discogs(self):
        # MB and Deezer return None; Discogs exact-match resolves the artist.
        artists = [{"name": "NoId", "mbid": None}]
        calls = []

        def _fake_add(sources, db, **kw):
            calls.append(kw)
            return {"status": "ok", "existed_by": None, "artist_id": 7,
                    "albums_synced": 3, "tracks_fetched": 0}

        with patch.object(sync, "add_and_sync_artist", side_effect=_fake_add):
            summary = sync.import_lastfm_tag(
                self._sources(artists, mb_rv=None, dz_rv=None, dc_rv=99),
                _FakeDb(), "drone", 25,
            )
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["no_mbid"], 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source"], "discogs")
        self.assertEqual(calls[0]["source_artist_id"], "99")
        self.assertEqual(calls[0]["discogs_id"], 99)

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


if __name__ == "__main__":
    unittest.main()
