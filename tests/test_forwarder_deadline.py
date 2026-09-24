"""The forwarder must always ANSWER, inside the client's patience.

beets sits on the socket waiting for a reply. If the forwarder stalls and never
answers or closes the connection, beets stalls with it, and so does the whole
import pipeline behind it. Per-socket-operation timeouts are not enough to stop
that. Several waits in this service had no bound at all:

  * LanePool.borrow() -- queue.get() with no timeout, so once every lane was
    held by a slow request, each new search waited forever for one to free up.
  * the direct escape session -- pool_maxsize=1 + pool_block=True, and requests
    passes no pool timeout, so concurrent escapes queued forever behind one.
  * a trickling upstream -- read_timeout bounds the gap BETWEEN bytes, so a
    body arriving a few bytes at a time never trips it.

These tests hold each of those to a bound, plus a whole-request deadline in the
app that guarantees a response whatever the internals do.
"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from forwarder.app import Forwarder, build_server
from forwarder.cache import SearchCache
from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import Upstream
from sources._lanes import RateLimiter

MBID = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"

# beetsplug/_utils/requests.py:99 -- kwargs.setdefault("timeout", 10)
BEETS_CLIENT_TIMEOUT = 10.0


def _no_sleep() -> RateLimiter:
    return RateLimiter(min_sleep=0.0, max_sleep=0.0, headroom=0)


class _Resp:
    def __init__(self, status=200, chunks=(b'{"count":1}',), chunk_delay=0.0):
        self.status_code = status
        self._chunks = chunks
        self._delay = chunk_delay
        self.closed = False

    @property
    def content(self):
        return b"".join(self._chunks)

    def iter_content(self, chunk_size=None):
        for c in self._chunks:
            if self._delay:
                time.sleep(self._delay)
            yield c

    def close(self):
        self.closed = True


class _BlockingSess:
    """A session whose get() hangs until released, like a peer that never answers."""

    def __init__(self):
        self.headers = {}
        self.release = threading.Event()
        self.entered = threading.Event()

    def get(self, *a, **k):
        self.entered.set()
        self.release.wait(10)
        return _Resp()

    def close(self):
        self.release.set()


class _FastSess:
    def __init__(self, resp=None):
        self.headers = {}
        self.resp = resp or _Resp()
        self.kwargs = None

    def get(self, *a, **k):
        self.kwargs = k
        return self.resp

    def close(self):
        pass


class ConfigTest(unittest.TestCase):
    def test_request_timeout_fits_inside_the_client_timeout(self):
        cfg = Config.from_env({})
        self.assertLess(cfg.request_timeout, BEETS_CLIENT_TIMEOUT)
        self.assertGreater(cfg.request_timeout, 0)

    def test_timeouts_are_configurable(self):
        cfg = Config.from_env({
            "MBF_REQUEST_TIMEOUT": "7.5", "MBF_CLIENT_SOCKET_TIMEOUT": "20",
        })
        self.assertEqual(cfg.request_timeout, 7.5)
        self.assertEqual(cfg.client_socket_timeout, 20.0)


class UpstreamBoundsTest(unittest.TestCase):
    def _timed(self, fn):
        started = time.monotonic()
        result = fn()
        return result, time.monotonic() - started

    def test_all_lanes_busy_returns_503_instead_of_waiting_forever(self):
        cfg = Config.from_env({
            "MBF_LANE_COUNT": "1", "MBF_GLOBAL_RATE": "1000",
            "MBF_QUEUE_MAX_WAIT": "0.2",
        })
        sess = _BlockingSess()
        metrics = Metrics()
        up = Upstream(cfg, metrics, session_factory=lambda _p: sess,
                      rate_limiter_factory=_no_sleep)
        holder = threading.Thread(
            target=up.search, args=("/ws/2/release", "query=a"), daemon=True)
        holder.start()
        try:
            self.assertTrue(sess.entered.wait(2), "first search never started")
            (status, _), elapsed = self._timed(
                lambda: up.search("/ws/2/release", "query=b"))
            self.assertEqual(status, 503)
            self.assertLess(elapsed, 2.0, "borrow waited past its bound")
            self.assertIn("mbf_lane_wait_exceeded 1", metrics.render())
        finally:
            sess.release.set()
            holder.join(5)

    def test_concurrent_direct_escapes_are_bounded(self):
        # Lanes go through a proxy, the escape is direct (proxy_url None): that
        # is how the factory tells them apart.
        cfg = Config.from_env({
            "MBF_LANE_COUNT": "1", "MBF_GLOBAL_RATE": "0.001",
            "MBF_QUEUE_MAX_WAIT": "0", "MBF_PROXY_URL": "http://proxy:3128",
        })
        direct = _BlockingSess()
        metrics = Metrics()
        up = Upstream(
            cfg, metrics,
            session_factory=lambda p: _FastSess() if p else direct,
            rate_limiter_factory=_no_sleep,
        )
        up.search("/ws/2/release", "query=first")   # takes the only lane slot
        holder = threading.Thread(
            target=up.search, args=("/ws/2/release", "query=a"), daemon=True)
        holder.start()
        try:
            self.assertTrue(direct.entered.wait(2), "escape never started")
            (status, _), elapsed = self._timed(
                lambda: up.search("/ws/2/release", "query=b"))
            self.assertEqual(status, 503)
            self.assertLess(elapsed, 2.0, "escape waited past its bound")
            self.assertIn("mbf_direct_wait_exceeded 1", metrics.render())
        finally:
            direct.release.set()
            holder.join(5)

    def test_a_trickling_body_is_abandoned_at_the_deadline(self):
        # Every chunk arrives inside read_timeout, so requests never raises --
        # only a whole-body deadline can stop this.
        resp = _Resp(chunks=[b"x"] * 1000, chunk_delay=0.05)
        cfg = Config.from_env({
            "MBF_GLOBAL_RATE": "1000", "MBF_REQUEST_TIMEOUT": "0.3",
        })
        metrics = Metrics()
        up = Upstream(cfg, metrics, session_factory=lambda _p: _FastSess(resp),
                      rate_limiter_factory=_no_sleep)
        (status, _), elapsed = self._timed(
            lambda: up.search("/ws/2/release", "query=x"))
        self.assertEqual(status, 504)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(resp.closed, "the abandoned response must be closed")
        self.assertIn("mbf_upstream_deadline 1", metrics.render())

    def test_the_body_is_streamed_so_the_deadline_can_see_it(self):
        sess = _FastSess()
        cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000"})
        up = Upstream(cfg, Metrics(), session_factory=lambda _p: sess,
                      rate_limiter_factory=_no_sleep)
        status, body = up.search("/ws/2/release", "query=x")
        self.assertEqual((status, body), (200, b'{"count":1}'))
        self.assertIs(sess.kwargs.get("stream"), True)


class _SlowUpstream:
    def __init__(self):
        self.release = threading.Event()

    def search(self, path, query_string):
        self.release.wait(10)
        return 200, b'{"count":1}'


class _RaisingUpstream:
    def search(self, path, query_string):
        raise RuntimeError("boom")


class _SlowMirror:
    def __init__(self):
        self.release = threading.Event()

    def get(self, url, params=None, timeout=None, stream=False):
        self.release.wait(10)
        return _Resp(chunks=(b'{"id":"x"}',))


def _call(app, path, query=""):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    body = b"".join(app({
        "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": "GET",
        "REMOTE_ADDR": "100.64.10.20", "HTTP_USER_AGENT": "beets/2.12.0",
    }, start_response))
    return captured["status"], body


class AppDeadlineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env({
            "MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db"),
            "MBF_REQUEST_TIMEOUT": "0.3",
        })
        self.cache = SearchCache(self.cfg.cache_path, 7 * 86400, 86400)
        self.metrics = Metrics()
        self.upstream = _SlowUpstream()
        self.mirror = _SlowMirror()
        self.app = Forwarder(self.cfg, self.cache, self.upstream, self.metrics,
                             mirror_session=self.mirror)

    def tearDown(self):
        self.upstream.release.set()
        self.mirror.release.set()
        self.cache.close()
        self._tmp.cleanup()

    def _timed_call(self, path, query=""):
        started = time.monotonic()
        result = _call(self.app, path, query)
        return result, time.monotonic() - started

    def test_a_stalled_search_is_answered_504_at_the_deadline(self):
        (status, _), elapsed = self._timed_call("/ws/2/release", "query=abc")
        self.assertEqual(status, "504 Gateway Timeout")
        self.assertLess(elapsed, 2.0)
        self.assertIn('mbf_request_timeout{shape="search"} 1', self.metrics.render())

    def test_a_slow_mirror_browse_is_not_cut_off_at_the_search_deadline(self):
        # Seekr's sync pages discographies through the mirror; a big artist's
        # page can take longer than beets' patience and is still wanted.
        # The mirror hop has its own timeouts, so the deadline stays off it.
        threading.Timer(0.6, self.mirror.release.set).start()
        (status, _), elapsed = self._timed_call(
            "/ws/2/release-group", f"artist={MBID}&limit=100")
        self.assertEqual(status, "200 OK")
        self.assertGreater(elapsed, self.cfg.request_timeout)

    def test_an_internal_error_is_answered_not_swallowed(self):
        app = Forwarder(self.cfg, self.cache, _RaisingUpstream(), self.metrics,
                        mirror_session=self.mirror)
        status, _ = _call(app, "/ws/2/release", "query=abc")
        self.assertEqual(status, "502 Bad Gateway")

    def test_a_late_result_still_warms_the_cache_for_the_retry(self):
        # The abandoned worker finishes after the deadline. Its 200 is still
        # cached, so beets' retry of the same search is served locally instead
        # of spending a second upstream request.
        _call(self.app, "/ws/2/release", "query=abc")
        self.upstream.release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status, _ = _call(self.app, "/ws/2/release", "query=abc")
            if status == "200 OK":
                break
            time.sleep(0.05)
        self.assertEqual(status, "200 OK")


class ServerTest(unittest.TestCase):
    """Over a real socket: what beets actually experiences."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env({
            "MBF_LISTEN_HOST": "127.0.0.1", "MBF_LISTEN_PORT": "0",
            "MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db"),
            "MBF_REQUEST_TIMEOUT": "0.3", "MBF_CLIENT_SOCKET_TIMEOUT": "0.3",
        })
        self.cache = SearchCache(self.cfg.cache_path, 7 * 86400, 86400)
        self.upstream = _SlowUpstream()
        app = Forwarder(self.cfg, self.cache, self.upstream, Metrics(),
                        mirror_session=_SlowMirror())
        self.httpd = build_server(self.cfg, app)
        self.port = self.httpd.server_address[1]
        # shutdown() blocks until serve_forever next polls: 0.5s by default.
        threading.Thread(target=self.httpd.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.upstream.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.cache.close()
        self._tmp.cleanup()

    def test_a_stalled_search_reaches_the_client_as_a_504(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"GET /ws/2/release?query=abc HTTP/1.1\r\n"
                      b"Host: x\r\n\r\n")
            data = s.recv(4096)
        self.assertTrue(data.startswith(b"HTTP/1.0 504") or
                        data.startswith(b"HTTP/1.1 504"), data[:40])

    def test_a_silent_client_connection_is_closed_not_held(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            started = time.monotonic()
            data = s.recv(4096)   # send nothing; the server must hang up
            elapsed = time.monotonic() - started
        self.assertEqual(data, b"")
        self.assertLess(elapsed, 3.0)


if __name__ == "__main__":
    unittest.main()
