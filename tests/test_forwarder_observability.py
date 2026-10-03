"""Latency and visibility of the upstream leg, measured on the mirror box 2026-09-18.

Two findings drove these tests:

  * Every search slept a full second before it was sent, even on an idle lane.
    The per-lane limiter was Seekr's RateLimiter, which sleeps min_sleep on
    EVERY acquire -- harmless for a background sync, pure latency in front of a
    waiting client.
  * Searches averaged ~7s while probes of the same endpoint answered in
    0.1-2.7s, and the logs could not say why: a 503 retried inside urllib3 and
    then succeeded was logged as a plain 200. musicbrainz.org sheds search
    load with 503 + `x-ratelimit-zone: search|global` + `retry-after: 0`, so
    those hidden retries are common.
"""

from __future__ import annotations

import logging
import time
import unittest

from urllib3.util.retry import RequestHistory

from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import Upstream


class _Raw:
    def __init__(self, history):
        class _Retries:
            pass

        self.retries = _Retries()
        self.retries.history = tuple(history)


class _Resp:
    def __init__(self, status=200, body=b'{"count":1}', headers=None, history=()):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.raw = _Raw(history)

    def iter_content(self, chunk_size=None):
        yield self._body

    def close(self):
        pass


class _Sess:
    def __init__(self, resp):
        self.headers = {}
        self.resp = resp

    def get(self, *a, **k):
        return self.resp

    def close(self):
        pass


def _up(resp, **env):
    cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000", **env})
    metrics = Metrics()
    return Upstream(cfg, metrics, session_factory=lambda _p: _Sess(resp)), metrics


class LanePacingTest(unittest.TestCase):
    """Uses the REAL per-lane limiter -- no rate_limiter_factory override."""

    def test_an_idle_lane_sends_without_sleeping(self):
        up, _ = _up(_Resp(), MBF_LANE_COUNT="1")
        started = time.monotonic()
        up.search("/ws/2/release", "query=a")
        self.assertLess(time.monotonic() - started, 0.5,
                        "an idle lane must not sleep before its first request")

    def test_back_to_back_requests_on_one_lane_are_still_spaced(self):
        # The per-IP budget is unchanged: 1 req/s on each exit IP.
        up, _ = _up(_Resp(), MBF_LANE_COUNT="1")
        up.search("/ws/2/release", "query=a")
        started = time.monotonic()
        up.search("/ws/2/release", "query=b")
        self.assertGreaterEqual(time.monotonic() - started, 0.9)


class HiddenRetryTest(unittest.TestCase):
    def test_a_retried_503_is_counted_even_when_the_final_answer_is_200(self):
        hist = [RequestHistory("GET", "/ws/2/release", None, 503, None)]
        up, metrics = _up(_Resp(history=hist))
        status, _ = up.search("/ws/2/release", "query=a")
        self.assertEqual(status, 200)
        self.assertIn('mbf_upstream_retry{status="503"} 1', metrics.render())

    def test_a_shed_503_is_counted_by_zone(self):
        up, metrics = _up(_Resp(
            status=503, body=b'{"error":"busy"}',
            headers={"x-ratelimit-zone": "search"},
        ), MBF_SHED_RETRIES="0")
        up.search("/ws/2/release", "query=a")
        self.assertIn('mbf_upstream_shed{zone="search"} 1', metrics.render())

    def test_each_fetch_logs_its_breakdown(self):
        hist = [RequestHistory("GET", "/ws/2/release", None, 503, None)]
        up, _ = _up(_Resp(history=hist, body=b"x" * 1234))
        with self.assertLogs("forwarder.upstream", logging.INFO) as logs:
            up.search("/ws/2/release", "query=a")
        line = logs.output[-1]
        for field in ("route=lane", "status=200", "attempts=2", "retried=503",
                      "bytes=1234", "wait_ms=", "fetch_ms="):
            self.assertIn(field, line)

    def test_a_fake_without_raw_still_works(self):
        class _Bare:
            status_code = 200
            headers = {}

            def iter_content(self, chunk_size=None):
                yield b"{}"

            def close(self):
                pass

        up, _ = _up(_Bare())
        self.assertEqual(up.search("/ws/2/release", "query=a"), (200, b"{}"))


class PrunerTest(unittest.TestCase):
    def test_expired_rows_are_pruned_at_start_and_on_the_interval(self):
        import tempfile
        import threading
        from pathlib import Path

        from forwarder.app import start_pruner
        from forwarder.cache import SearchCache

        clock = [1_000_000.0]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cache = SearchCache(str(Path(tmp) / "c.db"), 100, 10,
                                now=lambda: clock[0])
            cache.put("old", b"{}", 1)
            clock[0] += 101            # past the positive TTL
            stop = threading.Event()

            def rows_after_waiting():
                # Poll rather than sleep a fixed 0.2s: returns as soon as
                # the pruner has run, and a loaded machine gets 5s, not 0.2.
                deadline = time.monotonic() + 5
                while True:
                    with cache._lock:
                        n = cache._conn.execute(
                            "SELECT count(*) FROM search_cache").fetchone()[0]
                    if n == 0 or time.monotonic() > deadline:
                        return n
                    time.sleep(0.01)

            try:
                start_pruner(cache, interval=0.05, stop=stop)
                self.assertEqual(rows_after_waiting(), 0,
                                 "the expired row was never pruned")

                cache.put("later", b"{}", 1)
                clock[0] += 101
                self.assertEqual(rows_after_waiting(), 0,
                                 "pruning did not repeat on the interval")
            finally:
                stop.set()
                cache.close()


class AccessLogTest(unittest.TestCase):
    def test_the_server_does_not_write_a_second_access_line(self):
        # Forwarder.__call__ logs every request with shape, route and timing.
        # wsgiref's own stderr line duplicated each one: ~900k extra lines per
        # fortnight in a json-file log that had no rotation.
        import io
        import threading
        import urllib.request
        from contextlib import redirect_stderr

        from forwarder.app import build_server

        cfg = Config.from_env({"MBF_LISTEN_HOST": "127.0.0.1", "MBF_LISTEN_PORT": "0"})

        def app(environ, start_response):
            start_response("200 OK", [("Content-Length", "2")])
            return [b"{}"]

        err = io.StringIO()
        with redirect_stderr(err):
            httpd = build_server(cfg, app)
            # shutdown() blocks until serve_forever next polls: 0.5s by default.
            threading.Thread(target=httpd.serve_forever,
                             kwargs={"poll_interval": 0.05}, daemon=True).start()
            try:
                port = httpd.server_address[1]
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read()
            finally:
                httpd.shutdown()
                httpd.server_close()
        self.assertNotIn("GET /health", err.getvalue())

    def test_listen_backlog_absorbs_a_burst(self):
        # socketserver listens with a backlog of 5. Past that the kernel drops
        # the SYN and the client waits out a 1s+ retransmit: the mirror box
        # counted 24 ListenOverflows in the forwarder's netns under a load test.
        from forwarder.app import build_server

        cfg = Config.from_env({"MBF_LISTEN_HOST": "127.0.0.1", "MBF_LISTEN_PORT": "0"})
        httpd = build_server(cfg, lambda environ, start_response: [])
        try:
            self.assertGreaterEqual(httpd.request_queue_size, 128)
        finally:
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
