"""forwarder/app.py - searches answered by the mirror's own Solr indexes.

The mirror box loads only the search indexes its clients use (release,
release-group, artist; see tools/mb-search-refresh/). Those searches go to the
mirror first. musicbrainz.org is asked only when the mirror has no answer: an
error, or zero results -- the loaded indexes are a few days old, so a zero may
just mean "added since".
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import requests

from forwarder.app import Forwarder
from forwarder.cache import SearchCache
from forwarder.config import Config
from forwarder.metrics import Metrics
from tests.test_forwarder_app import _call, _FakeMirrorSession, _FakeUpstream

LOCAL_HITS = b'{"created":"x","count":3,"offset":0,"releases":[]}'
LOCAL_EMPTY = b'{"created":"x","count":0,"offset":0,"releases":[]}'
UPSTREAM_HITS = b'{"created":"y","count":5,"offset":0,"releases":[]}'


class _RaisingMirror(_FakeMirrorSession):
    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        raise requests.ConnectionError("search down")


class LocalSearchTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env({
            "MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db"),
            "MBF_LOCAL_SEARCH": "release, Release-Group,artist",
        })
        self.cache = SearchCache(self.cfg.cache_path, 7 * 86400, 86400)
        self.metrics = Metrics()
        self.upstream = _FakeUpstream(body=UPSTREAM_HITS)
        self.mirror = _FakeMirrorSession(body=LOCAL_HITS)
        self.app = self._app(self.mirror)

    def _app(self, mirror):
        return Forwarder(
            self.cfg, self.cache, self.upstream, self.metrics, mirror_session=mirror,
        )

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_config_parses_the_entity_list(self):
        self.assertEqual(
            self.cfg.local_search_entities,
            frozenset({"release", "release-group", "artist"}),
        )

    def test_local_search_is_off_by_default(self):
        self.assertEqual(Config.from_env({}).local_search_entities, frozenset())

    def test_a_local_hit_is_served_without_asking_upstream(self):
        with self.assertLogs("forwarder", "INFO") as logs:
            status, body = _call(self.app, "/ws/2/release", "query=abc&fmt=json")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, LOCAL_HITS)
        self.assertEqual(self.upstream.calls, [])
        self.assertEqual(self.mirror.calls, ["http://127.0.0.1:5000/ws/2/release"])
        self.assertIn("route=local ", logs.output[-1])
        self.assertIn('mbf_local_search{outcome="hit"} 1', self.metrics.render())

    def test_every_configured_entity_is_local(self):
        for path in ("/ws/2/release-group", "/ws/2/artist", "/ws/2/RELEASE"):
            with self.subTest(path=path):
                _call(self.app, path, "query=abc")
        self.assertEqual(len(self.mirror.calls), 3)
        self.assertEqual(self.upstream.calls, [])

    def test_an_unconfigured_entity_goes_straight_upstream(self):
        _call(self.app, "/ws/2/recording", "query=abc")
        self.assertEqual(self.mirror.calls, [])
        self.assertEqual(len(self.upstream.calls), 1)

    def test_zero_local_results_fall_back_upstream(self):
        self.mirror.body = LOCAL_EMPTY
        with self.assertLogs("forwarder", "INFO") as logs:
            status, body = _call(self.app, "/ws/2/release", "query=new+album")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, UPSTREAM_HITS)
        self.assertEqual(len(self.upstream.calls), 1)
        self.assertIn("route=upstream_after_local_empty ", logs.output[-1])
        self.assertIn('mbf_local_search{outcome="empty"} 1', self.metrics.render())

    def test_empty_upstream_fallback_is_on_unless_configured_off(self):
        self.assertTrue(self.cfg.local_search_empty_upstream)
        for raw, want in (("0", False), ("false", False), ("no", False), ("1", True), ("", True)):
            with self.subTest(raw=raw):
                cfg = Config.from_env({"MBF_LOCAL_SEARCH_EMPTY_UPSTREAM": raw})
                self.assertIs(cfg.local_search_empty_upstream, want)

    def test_zero_local_results_are_served_when_empty_fallback_is_off(self):
        # Measured 2026-10-03: of ~9,220 local-empty searches sent upstream since
        # 09-29, 7 found anything. Off, an empty answer is final: no proxy wait,
        # no share of the global upstream rate.
        self.cfg = Config.from_env({
            "MBF_CACHE_PATH": self.cfg.cache_path,
            "MBF_LOCAL_SEARCH": "release",
            "MBF_LOCAL_SEARCH_EMPTY_UPSTREAM": "0",
        })
        self.mirror.body = LOCAL_EMPTY
        app = self._app(self.mirror)
        with self.assertLogs("forwarder", "INFO") as logs:
            status, body = _call(app, "/ws/2/release", "query=nothing+here")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, LOCAL_EMPTY)
        self.assertEqual(self.upstream.calls, [])
        self.assertIn("route=local_empty ", logs.output[-1])
        self.assertIn('mbf_local_search{outcome="empty"} 1', self.metrics.render())

    def test_errors_still_fall_back_when_empty_fallback_is_off(self):
        self.cfg = Config.from_env({
            "MBF_CACHE_PATH": self.cfg.cache_path,
            "MBF_LOCAL_SEARCH": "release",
            "MBF_LOCAL_SEARCH_EMPTY_UPSTREAM": "0",
        })
        self.mirror.status = 503
        status, body = _call(self._app(self.mirror), "/ws/2/release", "query=abc")
        self.assertEqual(body, UPSTREAM_HITS)
        self.assertEqual(len(self.upstream.calls), 1)

    def test_a_local_error_status_falls_back_upstream(self):
        # musicbrainz-server answers 5xx when Solr is down or mid-restore.
        for status in (500, 503, 404):
            with self.subTest(status=status):
                self.mirror.status = status
                _call(self.app, "/ws/2/release", f"query=s{status}")
        self.assertEqual(len(self.upstream.calls), 3)
        self.assertIn('mbf_local_search{outcome="error"} 3', self.metrics.render())

    def test_an_unreachable_mirror_falls_back_upstream(self):
        app = self._app(_RaisingMirror())
        status, body = _call(app, "/ws/2/release", "query=abc")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, UPSTREAM_HITS)

    def test_a_body_without_a_count_is_not_trusted(self):
        # Unlike the upstream cache (where unparseable counts as a hit so it is
        # not refetched hourly), here the cheap, safe answer is to ask upstream.
        bodies = (b"<metadata/>", b'{"error":"x"}', b'{"count":"3"}', b"[]")
        for i, body in enumerate(bodies):
            with self.subTest(body=body):
                self.mirror.body = body
                _call(self.app, "/ws/2/release", f"query=q{i}")
        self.assertEqual(len(self.upstream.calls), 4)

    def test_local_hits_are_not_written_to_the_upstream_cache(self):
        # The cache exists to spare musicbrainz.org; a local answer is free and
        # is replaced by every index refresh, so storing it for 7 days would
        # only serve stale results.
        _call(self.app, "/ws/2/release", "query=abc")
        self.assertIsNone(self.cache.get(
            __import__("forwarder.router", fromlist=["cache_key"]).cache_key(
                "/ws/2/release", {"query": ["abc"]})
        ))

    def test_the_mirror_is_asked_before_the_cache(self):
        # A zero-result fallback is cached (negative TTL or positive); the next
        # identical search must still try the mirror first -- a refreshed index
        # may now have it -- and then use the cache rather than upstream.
        self.mirror.body = LOCAL_EMPTY
        _call(self.app, "/ws/2/release", "query=abc")
        with self.assertLogs("forwarder", "INFO") as logs:
            status, body = _call(self.app, "/ws/2/release", "query=abc")
        self.assertEqual(body, UPSTREAM_HITS)
        self.assertEqual(len(self.mirror.calls), 2)
        self.assertEqual(len(self.upstream.calls), 1)
        self.assertIn("route=cache_after_local_empty ", logs.output[-1])


if __name__ == "__main__":
    unittest.main()
