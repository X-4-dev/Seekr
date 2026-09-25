"""forwarder/app.py - request dispatch."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from forwarder.app import Forwarder
from forwarder.cache import SearchCache
from forwarder.config import Config
from forwarder.metrics import Metrics

MBID = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"


class _FakeUpstream:
    def __init__(self, status=200, body=b'{"count":1}'):
        self.status = status
        self.body = body
        self.calls = []

    def search(self, path, query_string):
        self.calls.append((path, query_string))
        return self.status, self.body


class _FakeMirrorSession:
    def __init__(self, status=200, body=b'{"id":"x"}'):
        self.status = status
        self.body = body
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        outer = self

        class _R:
            status_code = outer.status
            content = outer.body
            headers = {"Content-Type": "application/json"}

        return _R()


def _call(app, path, query=""):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = headers

    body = b"".join(app({
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "REQUEST_METHOD": "GET",
        "REMOTE_ADDR": "100.64.10.20",
        "HTTP_USER_AGENT": "beets/2.12.0",
    }, start_response))
    return captured["status"], body


class ForwarderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env(
            {"MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db")}
        )
        self.cache = SearchCache(self.cfg.cache_path, 7 * 86400, 86400)
        self.metrics = Metrics()
        self.upstream = _FakeUpstream()
        self.mirror = _FakeMirrorSession()
        self.app = Forwarder(
            self.cfg, self.cache, self.upstream, self.metrics,
            mirror_session=self.mirror,
        )

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_a_path_without_a_leading_slash_is_refused(self):
        # f"{mirror_url}{path}" with path "@host:port/x" made the mirror URL
        # userinfo and fetched from a host the client chose, returning its
        # body. Neither leg may be reached.
        for path in ("@10.0.0.5:8080/admin", "evil.example/x", ""):
            with self.subTest(path=path):
                status, _ = _call(self.app, path)
                self.assertEqual(status, "400 Bad Request")
        self.assertEqual(self.mirror.calls, [])
        self.assertEqual(self.upstream.calls, [])

    def test_every_mirror_url_stays_on_the_mirror_host(self):
        from urllib.parse import urlsplit
        mirror_host = urlsplit(self.cfg.mirror_url).hostname
        for path in ("/ws/2/x", "/@evil.example/x", "//evil.example/x"):
            _call(self.app, path)
        self.assertTrue(self.mirror.calls)
        for url in self.mirror.calls:
            self.assertEqual(urlsplit(url).hostname, mirror_host, url)

    def test_lookup_goes_to_the_mirror_not_upstream(self):
        status, _ = _call(self.app, f"/ws/2/release/{MBID}", "inc=recordings")
        self.assertEqual(status, "200 OK")
        self.assertEqual(len(self.mirror.calls), 1)
        self.assertEqual(self.upstream.calls, [])

    def test_browse_goes_to_the_mirror_not_upstream(self):
        _call(self.app, "/ws/2/release-group", f"artist={MBID}&limit=100")
        self.assertEqual(len(self.mirror.calls), 1)
        self.assertEqual(self.upstream.calls, [], "browse must not go upstream")

    def test_search_goes_upstream(self):
        _call(self.app, "/ws/2/release", "query=abc")
        self.assertEqual(len(self.upstream.calls), 1)
        self.assertEqual(self.mirror.calls, [])

    def test_second_identical_search_is_served_from_cache(self):
        _call(self.app, "/ws/2/release", "query=abc")
        _call(self.app, "/ws/2/release", "query=abc")
        self.assertEqual(len(self.upstream.calls), 1, "second call must hit cache")

    def test_param_order_still_hits_the_same_cache_entry(self):
        _call(self.app, "/ws/2/release", "query=abc&limit=10")
        _call(self.app, "/ws/2/release", "limit=10&query=abc")
        self.assertEqual(len(self.upstream.calls), 1)

    def test_non_200_search_is_not_cached(self):
        self.upstream.status = 503
        _call(self.app, "/ws/2/release", "query=abc")
        _call(self.app, "/ws/2/release", "query=abc")
        self.assertEqual(len(self.upstream.calls), 2, "5xx must not be cached")

    def test_musicbrainz_busy_body_is_never_cached(self):
        # The real 'server busy' body is valid JSON with no `count` field, so
        # count_hits() scores it 1 and it would be stored as a POSITIVE entry for
        # seven days -- poisoning every repeat of this search. Only the 200-check
        # prevents that. Rare, but a seven-day poisoning is worth a cheap test.
        self.upstream.status = 503
        self.upstream.body = (
            b'{"error": "The MusicBrainz web server is currently busy. '
            b'Please try again later."}'
        )
        _call(self.app, "/ws/2/release", "query=busy")
        self.upstream.status, self.upstream.body = 200, b'{"count":2}'
        status, body = _call(self.app, "/ws/2/release", "query=busy")
        self.assertEqual(status, "200 OK")
        self.assertIn(b'"count":2', body, "the busy body must not have been cached")

    def test_metrics_endpoint_is_outside_ws2(self):
        status, body = _call(self.app, "/metrics")
        self.assertEqual(status, "200 OK")
        self.assertIn(b"mbf_", body)
        self.assertEqual(self.mirror.calls, [], "/metrics must not be proxied")

    def test_health_endpoint(self):
        status, _ = _call(self.app, "/health")
        self.assertEqual(status, "200 OK")

    def test_unknown_shape_goes_to_the_mirror_and_is_counted(self):
        _call(self.app, "/ws/2/release", "")
        self.assertEqual(len(self.mirror.calls), 1)
        self.assertIn("unknown", self.metrics.render())

    def test_unknown_shape_logs_its_query_string(self):
        with self.assertLogs("forwarder", "INFO") as logs:
            _call(self.app, "/ws/2/release", "artist=Portishead&fmt=json")
        self.assertIn("qs=artist=Portishead&fmt=json", logs.output[-1])

    def test_known_shapes_do_not_log_their_query_string(self):
        with self.assertLogs("forwarder", "INFO") as logs:
            _call(self.app, f"/ws/2/release/{MBID}", "inc=recordings")
        self.assertNotIn("qs=", logs.output[-1])

    def test_mirror_status_is_passed_through(self):
        self.mirror.status = 404
        status, _ = _call(self.app, f"/ws/2/release/{MBID}", "")
        self.assertEqual(status, "404 Not Found")

    def test_cache_hit_is_recorded_as_its_own_route(self):
        _call(self.app, "/ws/2/release", "query=abc")
        _call(self.app, "/ws/2/release", "query=abc")
        self.assertIn('route="cache"', self.metrics.render())


if __name__ == "__main__":
    unittest.main()
