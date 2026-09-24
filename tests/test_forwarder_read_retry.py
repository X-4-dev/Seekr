"""Read-timeout retries belong to the forwarder, not to urllib3.

urllib3 retries a read timeout with the timeout fixed when the call started.
Live on 2026-09-18 with the patient 10s read timeout, one fetch ran three 10s
attempts -- 31s against a 25s deadline -- holding its lane, and spending
upstream requests, after the client had its 504. The same shape at the default
budget is 5s + 5s against 9s.

The forwarder now retries read timeouts itself: each attempt gets
min(read_timeout, time left), paced like any request, and none starts without
enough of the deadline left to be worth it.
"""

from __future__ import annotations

import socket
import time
import unittest
import unittest.mock

import requests

from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import Upstream


class _Resp:
    status_code = 200
    headers = {}

    def iter_content(self, chunk_size=None):
        yield b'{"count":1}'

    def close(self):
        pass


class _Sess:
    """Raises ReadTimeout for the first `fails` calls, then answers 200."""

    def __init__(self, fails, stall=0.0):
        self.headers = {}
        self.fails = fails
        self.stall = stall
        self.read_timeouts = []

    def get(self, *a, **k):
        self.read_timeouts.append(k["timeout"][1])
        if len(self.read_timeouts) <= self.fails:
            time.sleep(self.stall)
            raise requests.exceptions.ReadTimeout("read timed out")
        return _Resp()

    def close(self):
        pass


class _Free:
    def acquire(self, *a, **k):
        return True


def _up(sess, **env):
    cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000", "MBF_LANE_COUNT": "1", **env})
    metrics = Metrics()
    return Upstream(cfg, metrics, session_factory=lambda _p: sess,
                    rate_limiter_factory=_Free), metrics


class ReadRetryTest(unittest.TestCase):
    def test_a_read_timeout_is_retried_and_the_retry_answers(self):
        sess = _Sess(fails=1)
        up, metrics = _up(sess)
        self.assertEqual(up.search("/ws/2/release", "query=a")[0], 200)
        self.assertEqual(len(sess.read_timeouts), 2)
        self.assertIn("mbf_read_timeout_retry 1", metrics.render())

    def test_read_timeout_retries_are_capped_by_retry_total(self):
        sess = _Sess(fails=99)
        up, _ = _up(sess, MBF_RETRY_TOTAL="2")
        self.assertEqual(up.search("/ws/2/release", "query=a")[0], 502)
        self.assertEqual(len(sess.read_timeouts), 3)

    def test_each_attempt_fits_what_is_left_of_the_deadline(self):
        # 1.2s budget, 1s read timeout, each failure burns 0.5s: the retry must
        # be offered at most what remains, never the full configured value.
        sess = _Sess(fails=1, stall=0.5)
        up, _ = _up(sess, MBF_REQUEST_TIMEOUT="1.2", MBF_READ_TIMEOUT="1.0")
        with unittest.mock.patch("forwarder.upstream._READ_RETRY_MIN_REMAINING", 0.1):
            up.search("/ws/2/release", "query=a")
        self.assertEqual(sess.read_timeouts[0], 1.0)
        self.assertLessEqual(sess.read_timeouts[1], 0.75)

    def test_no_retry_without_enough_deadline_left(self):
        sess = _Sess(fails=1, stall=0.2)
        up, _ = _up(sess, MBF_REQUEST_TIMEOUT="1.0")
        self.assertEqual(up.search("/ws/2/release", "query=a")[0], 502)
        self.assertEqual(len(sess.read_timeouts), 1)

    def test_other_errors_are_not_retried_here(self):
        class _Refused(_Sess):
            def get(self, *a, **k):
                self.read_timeouts.append(k["timeout"][1])
                raise requests.exceptions.ConnectionError("refused")

        sess = _Refused(fails=0)
        up, _ = _up(sess)
        self.assertEqual(up.search("/ws/2/release", "query=a")[0], 502)
        self.assertEqual(len(sess.read_timeouts), 1)

    def test_urllib3_no_longer_retries_read_timeouts_itself(self):
        up = Upstream(Config.from_env({}), Metrics())
        try:
            for s in (up._pool.lanes[0].session, up._direct):
                retry = s.get_adapter("https://musicbrainz.org/").max_retries
                self.assertEqual(retry.read, 0)
                self.assertGreater(retry.connect, 0, "connect retries are cheap; keep them")
        finally:
            up.close()


class RealExceptionShapesTest(unittest.TestCase):
    """_is_read_timeout against what requests really raises, over real sockets,
    through the forwarder's own session and retry policy."""

    def _serve(self, handler):
        import socket as s
        import threading

        srv = s.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=handler, args=(c, stop), daemon=True).start()

        threading.Thread(target=loop, daemon=True).start()
        self.addCleanup(lambda: (stop.set(), srv.close()))
        return srv.getsockname()[1]

    def _fetch_error(self, port, read_timeout=0.3):
        from forwarder.upstream import _is_read_timeout
        up = Upstream(Config.from_env({}), Metrics())
        self.addCleanup(up.close)
        s = up._direct
        try:
            r = s.get(f"http://127.0.0.1:{port}/", timeout=(1.0, read_timeout), stream=True)
            for _ in r.iter_content(1024):
                pass
        except Exception as exc:  # noqa: BLE001
            return _is_read_timeout(exc)
        self.fail("expected a timeout")

    def test_stall_before_headers_is_a_read_timeout(self):
        def h(c, stop):
            c.recv(4096)
            stop.wait(5)
            c.close()
        self.assertTrue(self._fetch_error(self._serve(h)))

    def test_stall_mid_body_is_a_read_timeout(self):
        def h(c, stop):
            c.recv(4096)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"x" * 10)
            stop.wait(5)
            c.close()
        self.assertTrue(self._fetch_error(self._serve(h)))

    def test_a_connect_timeout_is_not_a_read_timeout(self):
        from forwarder.upstream import _is_read_timeout
        up = Upstream(Config.from_env({}), Metrics())
        self.addCleanup(up.close)
        # A real connect timeout needs an unroutable address, which
        # tests/conftest.py refuses (as an AssertionError -- and an
        # `except Exception` here once caught THAT and passed). So the socket
        # raises what a timed-out connect() raises, and urllib3 and requests
        # do their own wrapping on top of it, unmodified.
        with unittest.mock.patch.object(
                socket.socket, "connect",
                side_effect=TimeoutError("timed out")):
            with self.assertRaises(requests.exceptions.ConnectTimeout) as cm:
                up._direct.get("http://192.0.2.1/", timeout=(0.2, 5))
        self.assertFalse(_is_read_timeout(cm.exception), repr(cm.exception))


class DefaultBudgetTest(unittest.TestCase):
    def test_three_read_attempts_fit_the_default_deadline(self):
        # Stalls are random per request (a retry usually answers in <1s), so
        # the default must leave room for the first try plus both retries;
        # at 5s + 5s the second attempt was always truncated.
        cfg = Config.from_env({})
        self.assertLessEqual(cfg.read_timeout * (1 + cfg.retry_total),
                             cfg.request_timeout)


class ShedCapTest(unittest.TestCase):
    def test_the_default_allows_more_than_two_paced_shed_retries(self):
        # Two retries spent ~2s and handed a patient client a 503 with 23s left.
        self.assertGreaterEqual(Config.from_env({}).shed_retries, 4)


if __name__ == "__main__":
    unittest.main()
