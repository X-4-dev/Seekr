"""Tests for sources.spotify_scrape — the anonymous playlist reader.

All without network or Playwright: the HTTP layer (`_query`) and the browser
capture (`_capture_session`) are patched; the session cache is seeded into a
temp directory via the `cache_path` constructor injection.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sources import spotify_scrape
from sources.spotify_scrape import (
    SpotifyScrapeClient,
    SpotifyScrapeError,
    _AuthExpired,
    parse_playlist_id,
)

_PID = "37i9dQZF1DXcBWIGoYBM5M"


def _session(captured_for: str | None = None, page_title: str | None = None) -> dict:
    s = {
        "url": "https://api-partner.spotify.com/pathfinder/v2/query",
        "headers": {"authorization": "Bearer tok", "content-type": "application/json"},
        "body": {"operationName": "fetchPlaylistContents", "variables": {}},
    }
    if captured_for:
        s["captured_for"] = captured_for
    if page_title:
        s["page_title"] = page_title
    return s


def _page(total: int, items: list[tuple[list[str], str]]) -> dict:
    """Build one fetchPlaylistContents response page from (artists, title)."""
    return {
        "totalCount": total,
        "items": [
            {
                "itemV2": {
                    "data": {
                        "name": title,
                        "artists": {
                            "items": [{"profile": {"name": a}} for a in artists]
                        },
                    }
                }
            }
            for artists, title in items
        ],
    }


class ParsePlaylistIdTest(unittest.TestCase):
    def test_full_url(self):
        self.assertEqual(
            parse_playlist_id(f"https://open.spotify.com/playlist/{_PID}?si=abc"),
            _PID,
        )

    def test_uri(self):
        self.assertEqual(parse_playlist_id(f"spotify:playlist:{_PID}"), _PID)

    def test_bare_id(self):
        self.assertEqual(parse_playlist_id(_PID), _PID)

    def test_garbage_returns_none(self):
        for junk in ("", "   ", "https://example.com/", "not a url",
                     "https://open.spotify.com/album/123456789012", "short"):
            self.assertIsNone(parse_playlist_id(junk), junk)


class _ClientFixture(unittest.TestCase):
    """Client with an isolated cache dir; seed with _seed_cache."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._tmp.name) / "spotify-session.json"
        self.client = SpotifyScrapeClient(cache_path=self.cache_path)

    def tearDown(self):
        self.client.close()
        self._tmp.cleanup()

    def _seed_cache(self, session: dict) -> None:
        self.cache_path.write_text(json.dumps(session), encoding="utf-8")


class FetchPlaylistTest(_ClientFixture):
    def test_paginates_and_parses(self):
        self._seed_cache(_session())
        pages = {
            0: _page(250, [(["A"], f"t{i}") for i in range(100)]),
            100: _page(250, [(["B", "C"], f"t{i}") for i in range(100, 200)]),
            200: _page(250, [(["D"], f"t{i}") for i in range(200, 250)]),
        }

        def _fake_query(session, uri, offset, limit):
            self.assertEqual(uri, f"spotify:playlist:{_PID}")
            return pages[offset]

        with patch.object(self.client, "_query", side_effect=_fake_query):
            pl = self.client.fetch_playlist(_PID)
        self.assertEqual(pl.total, 250)
        self.assertEqual(len(pl.tracks), 250)
        self.assertFalse(pl.truncated)
        self.assertEqual(pl.tracks[0], (["A"], "t0"))
        self.assertEqual(pl.tracks[100], (["B", "C"], "t100"))
        # Cached session wasn't captured for this playlist: no name claimed.
        self.assertIsNone(pl.name)

    def test_skips_items_missing_title_or_artists(self):
        self._seed_cache(_session())
        page = _page(4, [(["A"], "good")])
        page["items"].extend([
            {"itemV2": {"data": {"name": "no artists", "artists": {"items": []}}}},
            {"itemV2": {"data": {"artists": {"items": [{"profile": {"name": "X"}}]}}}},
            {},  # local file / episode etc.
        ])
        with patch.object(self.client, "_query", return_value=page):
            pl = self.client.fetch_playlist(_PID)
        self.assertEqual(pl.tracks, [(["A"], "good")])
        self.assertEqual(pl.total, 4)

    def test_truncates_at_cap(self):
        self._seed_cache(_session())
        with patch.object(spotify_scrape, "MAX_PLAYLIST_TRACKS", 150):
            def _fake_query(session, uri, offset, limit):
                n = min(100, 300 - offset)
                return _page(300, [(["A"], f"t{offset + i}") for i in range(n)])

            with patch.object(self.client, "_query", side_effect=_fake_query) as q:
                pl = self.client.fetch_playlist(_PID)
        self.assertTrue(pl.truncated)
        self.assertEqual(pl.total, 300)
        # Stopped after the page crossing the cap: offsets 0 and 100 only.
        self.assertEqual(q.call_count, 2)
        self.assertEqual(len(pl.tracks), 200)

    def test_auth_expiry_recaptures_once_and_retries(self):
        self._seed_cache(_session())
        fresh = _session(captured_for=_PID, page_title="My Mix - playlist by me | Spotify")
        calls = []

        def _fake_query(session, uri, offset, limit):
            calls.append(offset)
            if len(calls) == 1:
                raise _AuthExpired()
            return _page(1, [(["A"], "t")])

        with patch.object(self.client, "_query", side_effect=_fake_query), \
             patch.object(self.client, "_capture_session", return_value=fresh) as cap:
            pl = self.client.fetch_playlist(_PID)
        cap.assert_called_once_with(_PID)
        self.assertEqual(calls, [0, 0])  # failed page retried, not skipped
        self.assertEqual(pl.tracks, [(["A"], "t")])
        # The fresh capture was for this playlist, so its title names it.
        self.assertEqual(pl.name, "My Mix")

    def test_auth_expiry_mid_pagination_recaptures(self):
        self._seed_cache(_session())
        state = {"failed": False}

        def _fake_query(session, uri, offset, limit):
            if offset == 100 and not state["failed"]:
                state["failed"] = True
                raise _AuthExpired()
            n = min(100, 150 - offset)
            return _page(150, [(["A"], f"t{offset + i}") for i in range(n)])

        with patch.object(self.client, "_query", side_effect=_fake_query), \
             patch.object(self.client, "_capture_session",
                          return_value=_session()) as cap:
            pl = self.client.fetch_playlist(_PID)
        cap.assert_called_once()
        self.assertEqual(len(pl.tracks), 150)

    def test_double_auth_failure_raises(self):
        self._seed_cache(_session())
        with patch.object(self.client, "_query", side_effect=_AuthExpired()), \
             patch.object(self.client, "_capture_session",
                          return_value=_session()):
            with self.assertRaises(SpotifyScrapeError):
                self.client.fetch_playlist(_PID)

    def test_missing_cache_captures_first(self):
        with patch.object(self.client, "_query",
                          return_value=_page(1, [(["A"], "t")])), \
             patch.object(self.client, "_capture_session",
                          return_value=_session()) as cap:
            self.client.fetch_playlist(_PID)
        cap.assert_called_once_with(_PID)

    def test_corrupted_cache_captures(self):
        self.cache_path.write_text("{not json", encoding="utf-8")
        with patch.object(self.client, "_query",
                          return_value=_page(1, [(["A"], "t")])), \
             patch.object(self.client, "_capture_session",
                          return_value=_session()) as cap:
            self.client.fetch_playlist(_PID)
        cap.assert_called_once()

    def test_unusable_cache_shape_captures(self):
        # Valid JSON but not a usable session (no url/body).
        self._seed_cache({"hello": "world"})
        with patch.object(self.client, "_query",
                          return_value=_page(0, [])), \
             patch.object(self.client, "_capture_session",
                          return_value=_session()) as cap:
            self.client.fetch_playlist(_PID)
        cap.assert_called_once()

    def test_bad_total_count_raises(self):
        self._seed_cache(_session())
        with patch.object(self.client, "_query", return_value={"items": []}):
            with self.assertRaises(SpotifyScrapeError):
                self.client.fetch_playlist(_PID)


class SessionCacheTest(_ClientFixture):
    def test_write_cache_round_trips(self):
        session = _session(captured_for=_PID, page_title="X")
        self.client._write_cache(session)
        self.assertEqual(self.client._load_cached_session(), session)

    def test_failed_write_cleans_up_its_temp_file(self):
        # A failed atomic write (disk full, permissions) must not strand the
        # mkstemp file in the shared cache dir — and must stay non-fatal.
        with patch.object(spotify_scrape.os, "replace",
                          side_effect=OSError("disk full")):
            self.client._write_cache(_session())
        self.assertFalse(self.cache_path.exists())
        self.assertEqual(
            [p.name for p in self.cache_path.parent.iterdir()
             if p.suffix == ".tmp"],
            [],
        )

    def test_playlist_name_strips_title_suffix(self):
        # Both observed title formats reduce to the bare playlist name.
        for title in ("Deep Focus - playlist by Spotify | Spotify",
                      "Deep Focus | Spotify Playlist",
                      "Deep Focus | Spotify"):
            s = _session(captured_for=_PID, page_title=title)
            self.assertEqual(
                SpotifyScrapeClient._playlist_name(s, _PID), "Deep Focus",
                title,
            )

    def test_playlist_name_requires_matching_capture(self):
        s = _session(captured_for="otherplaylist00", page_title="Wrong - playlist by x | Spotify")
        self.assertIsNone(SpotifyScrapeClient._playlist_name(s, _PID))


class PlaywrightLazinessTest(unittest.TestCase):
    def test_no_top_level_playwright_import(self):
        # The module is already imported by this test file; Playwright must
        # not have come with it (it's absent from dev environments and the
        # host CLI, and only the capture path may touch it).
        self.assertNotIn("playwright", sys.modules)
        self.assertNotIn("playwright.sync_api", sys.modules)

    def test_capture_without_playwright_is_a_scrape_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = SpotifyScrapeClient(cache_path=Path(tmp) / "s.json")
            try:
                # A None entry makes `from playwright.sync_api import ...`
                # raise ImportError even if the package were installed.
                with patch.dict(sys.modules, {"playwright.sync_api": None}):
                    with self.assertRaises(SpotifyScrapeError):
                        client._capture_session(_PID)
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
