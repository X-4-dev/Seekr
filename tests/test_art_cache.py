"""Tests for art_cache.py — the persistent image cache.

The guarantees the cache sells: an image is downloaded at most once and
served from disk thereafter (perpetuity), failures are negative-cached so
dead URLs aren't hammered, non-image bodies are never stored (a CDN error
page must not be served as a cover), and the directory derives from the
database location so it lands in the persisted Docker volume. All network
is stubbed at the session level.
"""

from __future__ import annotations

import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

import art_cache
from art_cache import ArtCache, caa_release_group_url, recompress


class _FakeResp:
    """A minimal streamed-response stand-in: fetch() now calls the session
    with stream=True, reads the body via iter_content, and closes the
    response as a context manager."""

    def __init__(self, status=200, ctype="image/jpeg", body=b"\xff\xd8fakejpeg",
                 clen="auto", location=None):
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        if clen == "auto":
            clen = str(len(body))
        if clen is not None:
            self.headers["Content-Length"] = clen
        if location is not None:
            self.headers["Location"] = location
        # fetch() follows redirects itself (allow_redirects=False), so the
        # fake must answer requests' own is_redirect test.
        self.is_redirect = location is not None and status in (
            301, 302, 303, 307, 308)
        self._body = body
        self.closed = False

    def close(self):
        self.closed = True

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


def _resp(status=200, ctype="image/jpeg", body=b"\xff\xd8fakejpeg", clen="auto",
          location=None):
    return _FakeResp(status=status, ctype=ctype, body=body, clen=clen,
                     location=location)


def _img_bytes(width=600, height=400, fmt="JPEG", mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, (width, height), "purple").save(buf, fmt)
    return buf.getvalue()


class _CacheFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = ArtCache(Path(self._tmp.name) / "art")

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def _fetch(self, url, response, calls=None, max_edge=None):
        def _get(u, timeout=None, stream=False, allow_redirects=True):
            if calls is not None:
                calls.append(u)
            return response
        # These tests stub the network and use non-resolvable fake hosts to
        # exercise the caching/disk behaviour; the SSRF URL guard (which does
        # real DNS resolution and is covered by SsrfGuardTest below) would
        # reject those hosts before the stub, so neutralize it here.
        with patch.object(self.cache._session, "get", side_effect=_get), \
                patch("art_cache.is_fetchable_url", return_value=True):
            return self.cache.fetch(url, max_edge=max_edge)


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

        def _boom(u, timeout=None, stream=False, allow_redirects=True):
            raise requests.ConnectionError("down")
        with patch.object(self.cache._session, "get", side_effect=_boom):
            self.assertIsNone(self.cache.fetch("http://cdn/down"))
        self.assertTrue(self.cache._negative_fresh("http://cdn/down"))

    def test_oversized_body_rejected_by_declared_length(self):
        # A server honest about Content-Length is rejected before the body is
        # read at all (the streamed iter_content is never consumed).
        big = b"x" * (art_cache.MAX_IMAGE_BYTES + 1)
        resp = _resp(body=big)
        self.assertIsNone(self._fetch("http://cdn/huge", resp))
        self.assertTrue(self.cache._negative_fresh("http://cdn/huge"))

    def test_oversized_body_rejected_mid_stream_when_length_undeclared(self):
        # No Content-Length (or a lying one): the cap is enforced while
        # reading, so a warming thread still can't buffer an unbounded body.
        big = b"x" * (art_cache.MAX_IMAGE_BYTES + 1)
        self.assertIsNone(
            self._fetch("http://cdn/huge2", _resp(body=big, clen=None)))
        self.assertTrue(self.cache._negative_fresh("http://cdn/huge2"))

    def test_no_tmp_files_left_behind(self):
        self._fetch("http://cdn/x.jpg", _resp())
        leftovers = [p for p in self.cache.root.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers, [])


class RecompressOnIngestTest(_CacheFixture):
    def test_oversized_download_stored_shrunk_as_webp(self):
        art = self._fetch(
            "http://cdn/big.jpg", _resp(body=_img_bytes(600, 400)),
            max_edge=128,
        )
        self.assertEqual(art.media_type, "image/webp")
        self.assertTrue(art.path.name.endswith(".webp"))
        with Image.open(art.path) as img:
            self.assertEqual(img.format, "WEBP")
            self.assertLessEqual(max(img.size), 128)

    def test_small_image_not_upscaled(self):
        art = self._fetch(
            "http://cdn/small.png",
            _resp(ctype="image/png", body=_img_bytes(40, 30, fmt="PNG")),
            max_edge=128,
        )
        with Image.open(art.path) as img:
            self.assertEqual(img.size, (40, 30))  # re-encoded, not resized

    def test_undecodable_body_stored_verbatim(self):
        # Bytes the CDN claims are a JPEG but aren't must still be cached
        # as-is (better a broken original than a lost image), under the
        # content-type's extension.
        art = self._fetch(
            "http://cdn/x.jpg", _resp(body=b"\xff\xd8not-actually-jpeg"),
            max_edge=128,
        )
        self.assertEqual(art.media_type, "image/jpeg")
        self.assertEqual(art.path.read_bytes(), b"\xff\xd8not-actually-jpeg")

    def test_no_max_edge_stores_original(self):
        body = _img_bytes(600, 400)
        art = self._fetch("http://cdn/raw.jpg", _resp(body=body))
        self.assertEqual(art.path.read_bytes(), body)


class RecompressHelperTest(unittest.TestCase):
    def test_shrinks_and_reencodes(self):
        packed = recompress(_img_bytes(1000, 500), 128)
        body, media_type = packed
        self.assertEqual(media_type, "image/webp")
        with Image.open(io.BytesIO(body)) as img:
            self.assertEqual(img.format, "WEBP")
            self.assertEqual(max(img.size), 128)

    def test_palette_mode_converted(self):
        buf = io.BytesIO()
        Image.new("RGB", (300, 300), "purple").convert("P").save(buf, "PNG")
        packed = recompress(buf.getvalue(), 128)
        self.assertIsNotNone(packed)
        with Image.open(io.BytesIO(packed[0])) as img:
            self.assertIn(img.mode, ("RGB", "RGBA"))

    def test_animated_gif_left_alone(self):
        # A WebP re-encode would keep only the first frame — the original
        # must be stored instead.
        frames = [Image.new("RGB", (300, 300), c) for c in ("red", "blue")]
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
        self.assertIsNone(recompress(buf.getvalue(), 128))

    def test_garbage_returns_none(self):
        self.assertIsNone(recompress(b"not an image at all", 128))


class WarmTest(_CacheFixture):
    def test_warm_skips_nones_dupes_and_cached(self):
        calls = []
        self._fetch("http://cdn/a.jpg", _resp(), calls)  # pre-cached
        def _get(u, timeout=None, stream=False, allow_redirects=True):
            calls.append(u)
            return _resp()
        # Fake hosts + stubbed network: bypass the DNS-based SSRF guard, which
        # is covered on its own in SsrfGuardTest.
        with patch.object(self.cache._session, "get", side_effect=_get), \
                patch("art_cache.is_fetchable_url", return_value=True):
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


class SsrfGuardTest(_CacheFixture):
    """The outbound art fetch must refuse non-public / non-http(s) targets so
    a caller-supplied image URL (the `thumb` on add) can't make the server
    reach internal addresses (cloud metadata, loopback, RFC1918, …)."""

    def test_is_fetchable_url_rejects_unsafe_targets(self):
        for url in (
            "http://169.254.169.254/latest/meta-data/",  # cloud metadata
            "http://127.0.0.1:8000/health",              # loopback IP
            "http://localhost/x",                         # loopback name
            "http://10.0.0.5/x",                          # private
            "http://192.168.1.10/x",                      # private
            "http://[::1]/x",                             # ipv6 loopback
            "file:///etc/passwd",                         # non-http scheme
            "gopher://host/x",                            # non-http scheme
            "http:///nohost",                             # no host
        ):
            self.assertFalse(
                art_cache.is_fetchable_url(url), f"should reject {url}"
            )

    def test_is_fetchable_url_allows_public_https(self):
        # Patch DNS so the test doesn't depend on the network; the public IP
        # makes the guard return True.
        addrinfo = [(None, None, None, None, ("93.184.216.34", 0))]
        with patch("art_cache.socket.getaddrinfo", return_value=addrinfo):
            self.assertTrue(
                art_cache.is_fetchable_url("https://i.discogs.com/x.jpg")
            )

    def test_host_parser_differential_is_rejected(self):
        # urlsplit reads the host AFTER the '@'; urllib3, which connects,
        # reads '\' as '/' and connects to localhost. DNS says the urlsplit
        # host is public, so only the differential check can refuse this.
        addrinfo = [(None, None, None, None, ("93.184.216.34", 0))]
        with patch("art_cache.socket.getaddrinfo", return_value=addrinfo):
            for url in ("http://localhost\\@i.discogs.com/x.jpg",
                        "http://user@i.discogs.com/x.jpg",
                        "http://i.discogs.com/a b.jpg"):
                self.assertFalse(art_cache.is_fetchable_url(url), url)

    def _redirect_chain(self, responses):
        """Run fetch() over a scripted session; only cdn.example is public."""
        seen = []

        def _get(u, timeout=None, stream=False, allow_redirects=True):
            self.assertFalse(allow_redirects,
                             "requests must not follow redirects unchecked")
            seen.append(u)
            return responses.pop(0)

        with patch.object(self.cache._session, "get", side_effect=_get), \
                patch("art_cache._addr_is_public",
                      side_effect=lambda h: h == "cdn.example"):
            art = self.cache.fetch("http://cdn.example/start.jpg")
        return art, seen

    def test_redirect_to_an_internal_address_is_refused(self):
        art, seen = self._redirect_chain([
            _resp(status=302, location="http://169.254.169.254/latest/"),
            _resp(),  # must never be requested
        ])
        self.assertIsNone(art)
        self.assertEqual(seen, ["http://cdn.example/start.jpg"])

    def test_redirect_to_a_public_address_is_followed(self):
        art, seen = self._redirect_chain([
            _resp(status=302, location="/real.jpg"),
            _resp(),
        ])
        self.assertIsNotNone(art)
        self.assertEqual(seen, ["http://cdn.example/start.jpg",
                                "http://cdn.example/real.jpg"])

    def test_redirect_loop_gives_up(self):
        loop = [_resp(status=302, location="/again.jpg")
                for _ in range(art_cache._MAX_REDIRECTS + 1)]
        art, seen = self._redirect_chain(loop)
        self.assertIsNone(art)
        self.assertEqual(len(seen), art_cache._MAX_REDIRECTS + 1)

    def test_is_fetchable_url_rejects_ipv4_mapped_private(self):
        # A hostname that resolves to an IPv4-mapped IPv6 wrapper around an
        # internal address (::ffff:127.0.0.1, ::ffff:10.0.0.5) must be unwrapped
        # and rejected — the IPv6 category flags alone don't catch the mapping.
        for mapped in ("::ffff:127.0.0.1", "::ffff:10.0.0.5", "::ffff:169.254.169.254"):
            addrinfo = [(None, None, None, None, (mapped, 0, 0, 0))]
            with patch("art_cache.socket.getaddrinfo", return_value=addrinfo):
                self.assertFalse(
                    art_cache.is_fetchable_url("http://sneaky.example/x"),
                    f"should reject mapped {mapped}",
                )

    def test_fetch_refuses_unsafe_url_without_network(self):
        # A poisoned row pointing at the metadata IP must never reach the
        # session, and must be negative-cached so it isn't re-resolved.
        with patch.object(
            self.cache._session, "get",
            side_effect=AssertionError("SSRF guard let the request through"),
        ):
            self.assertIsNone(
                self.cache.fetch("http://169.254.169.254/latest/meta-data/")
            )
        self.assertTrue(
            self.cache._negative_fresh("http://169.254.169.254/latest/meta-data/")
        )


if __name__ == "__main__":
    unittest.main()
