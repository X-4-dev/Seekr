"""Tests for art_cache.py — the persistent image cache.

The guarantees the cache sells: an image is downloaded at most once and
served from disk thereafter (perpetuity), failures are negative-cached so
dead URLs aren't hammered, non-image bodies are never stored (a CDN error
page must not be served as a cover), and the directory derives from the
database location so it lands in the persisted Docker volume. All network
is stubbed at the session level.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import art_cache
from art_cache import ArtCache, caa_release_group_url


def _resp(status=200, ctype="image/jpeg", body=b"\xff\xd8fakejpeg"):
    return SimpleNamespace(
        status_code=status,
        headers={"Content-Type": ctype},
        content=body,
    )


class _CacheFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = ArtCache(Path(self._tmp.name) / "art")

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def _fetch(self, url, response, calls=None):
        def _get(u, timeout=None):
            if calls is not None:
                calls.append(u)
            return response
        with patch.object(self.cache._session, "get", side_effect=_get):
            return self.cache.fetch(url)


class FetchTest(_CacheFixture):
    def test_downloads_once_then_serves_from_disk(self):
        calls = []
        first = self._fetch("http://cdn/x.jpg", _resp(), calls)
        self.assertIsNotNone(first)
        self.assertEqual(first.media_type, "image/jpeg")
        self.assertEqual(first.path.read_bytes(), b"\xff\xd8fakejpeg")
        self.assertEqual(len(calls), 1)
        # Second fetch: pure disk, the session must not be touched.
        with patch.object(
            self.cache._session, "get",
            side_effect=AssertionError("network hit on a cache hit"),
        ):
            second = self.cache.fetch("http://cdn/x.jpg")
        self.assertEqual(second.path, first.path)

    def test_extension_tracks_content_type(self):
        art = self._fetch("http://cdn/x", _resp(ctype="image/png"))
        self.assertTrue(art.path.name.endswith(".png"))
        self.assertEqual(art.media_type, "image/png")

    def test_non_image_body_not_stored(self):
        # A CDN error page served with 200 must become a miss, not a file
        # we'd later serve as an image.
        calls = []
        art = self._fetch(
            "http://cdn/err", _resp(ctype="text/html", body=b"<html>oops"),
            calls,
        )
        self.assertIsNone(art)
        # Negative-cached: a retry within the TTL never hits the network.
        art = self._fetch("http://cdn/err", _resp(), calls)
        self.assertIsNone(art)
        self.assertEqual(len(calls), 1)

    def test_404_negative_cached_until_ttl_expires(self):
        calls = []
        self.assertIsNone(self._fetch("http://cdn/gone", _resp(status=404), calls))
        self.assertIsNone(self._fetch("http://cdn/gone", _resp(), calls))
        self.assertEqual(len(calls), 1)
        # Age the marker past the TTL: the next fetch retries — and this
        # time the art exists (the CAA-added-it-later case).
        marker = self.cache._miss_marker("http://cdn/gone")
        old = time.time() - art_cache.NEGATIVE_TTL_SECONDS - 10
        os.utime(marker, (old, old))
        art = self._fetch("http://cdn/gone", _resp(), calls)
        self.assertIsNotNone(art)
        self.assertEqual(len(calls), 2)
        # Success cleared the stale marker.
        self.assertFalse(marker.exists())

    def test_transport_failure_negative_cached(self):
        import requests

        def _boom(u, timeout=None):
            raise requests.ConnectionError("down")
        with patch.object(self.cache._session, "get", side_effect=_boom):
            self.assertIsNone(self.cache.fetch("http://cdn/down"))
        self.assertTrue(self.cache._negative_fresh("http://cdn/down"))

    def test_oversized_body_rejected(self):
        big = b"x" * (art_cache.MAX_IMAGE_BYTES + 1)
        self.assertIsNone(self._fetch("http://cdn/huge", _resp(body=big)))
        self.assertTrue(self.cache._negative_fresh("http://cdn/huge"))

    def test_no_tmp_files_left_behind(self):
        self._fetch("http://cdn/x.jpg", _resp())
        leftovers = [p for p in self.cache.root.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers, [])


class WarmTest(_CacheFixture):
    def test_warm_skips_nones_dupes_and_cached(self):
        calls = []
        self._fetch("http://cdn/a.jpg", _resp(), calls)  # pre-cached
        def _get(u, timeout=None):
            calls.append(u)
            return _resp()
        with patch.object(self.cache._session, "get", side_effect=_get):
            fetched = self.cache.warm([
                None, "http://cdn/a.jpg", "http://cdn/b.jpg",
                "http://cdn/b.jpg",
            ])
        self.assertEqual(fetched, 1)          # only b was new
        self.assertEqual(len(calls), 2)       # a once (setup) + b once

    def test_warm_never_raises(self):
        with patch.object(
            self.cache, "fetch", side_effect=RuntimeError("boom"),
        ):
            self.assertEqual(self.cache.warm(["http://cdn/x.jpg"]), 0)


class HelpersTest(unittest.TestCase):
    def test_caa_url_shape(self):
        self.assertEqual(
            caa_release_group_url("ab-cd"),
            "https://coverartarchive.org/release-group/ab-cd/front-250",
        )

    def test_cache_dir_next_to_db_by_default(self):
        db = SimpleNamespace(path=str(Path("some") / "dir" / "seekr.db"))
        with patch.dict(os.environ, {"SEEKR_ART_CACHE_DIR": ""}):
            out = art_cache.cache_dir_for(db)
        self.assertEqual(out.name, art_cache.DEFAULT_DIR_NAME)
        self.assertEqual(out.parent.name, "dir")

    def test_cache_dir_env_override(self):
        db = SimpleNamespace(path="seekr.db")
        with patch.dict(os.environ, {"SEEKR_ART_CACHE_DIR": "/elsewhere/art"}):
            self.assertEqual(
                art_cache.cache_dir_for(db), Path("/elsewhere/art"),
            )

    def test_cache_for_memoizes_per_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = SimpleNamespace(path=str(Path(tmp) / "seekr.db"))
            with patch.dict(os.environ, {"SEEKR_ART_CACHE_DIR": ""}):
                first = art_cache.cache_for(db)
                second = art_cache.cache_for(db)
            self.assertIs(first, second)


if __name__ == "__main__":
    unittest.main()
