"""A request through the proxy can block far past its timeout.

Observed 2026-09-18 on the mirror box: a lane-shaped session (keep-alive
through the proxy, timeout=(3, 15), retries off) sent one lookup and was still
blocked 15+ minutes later, with no reset ever arriving. It did not reproduce on
demand. In the forwarder such a thread would hold its lane for good.

Two defences, tested here:
  * TCP keepalive + TCP_USER_TIMEOUT on every upstream socket, so the kernel
    tears down a silently-dead path and the blocked call errors out;
  * a watchdog that logs the full stack of any fetch still running well past
    its deadline, so the next occurrence says where it blocked.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
import unittest

from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import UPSTREAM_SOCKET_OPTIONS, Upstream
from sources._lanes import build_session


def _opts(session, url="https://musicbrainz.org/", proxy=None):
    adapter = session.get_adapter(url)
    if proxy:
        return adapter.proxy_manager_for(proxy).connection_pool_kw.get("socket_options")
    return adapter.poolmanager.connection_pool_kw.get("socket_options")


class SocketOptionsTest(unittest.TestCase):
    def test_keepalive_is_on_for_direct_and_proxied_connections(self):
        s = build_session(user_agent="x", proxy_url="http://proxy:3128",
                          disable_keepalive=False, default_headers=None,
                          socket_options=UPSTREAM_SOCKET_OPTIONS)
        for opts in (_opts(s), _opts(s, proxy="http://proxy:3128")):
            self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), opts)
            # urllib3's own default must survive, not be replaced.
            self.assertIn((socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), opts)

    @unittest.skipUnless(hasattr(socket, "TCP_USER_TIMEOUT"), "Linux only")
    def test_user_timeout_is_set_where_the_platform_has_it(self):
        self.assertTrue(any(o[1] == socket.TCP_USER_TIMEOUT
                            for o in UPSTREAM_SOCKET_OPTIONS))

    def test_the_forwarder_sessions_carry_the_options(self):
        cfg = Config.from_env({"MBF_PROXY_URL": "http://proxy:3128"})
        up = Upstream(cfg, Metrics())
        try:
            lane = up._pool.lanes[0].session
            self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
                          _opts(lane, proxy="http://proxy:3128"))
            self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
                          _opts(up._direct))
        finally:
            up.close()

    def test_seekr_sessions_are_unchanged_by_default(self):
        s = build_session(user_agent="x", proxy_url=None,
                          disable_keepalive=False, default_headers=None)
        self.assertIsNone(_opts(s))

    def test_the_adapter_keeps_its_retry_and_pool_policy(self):
        from sources._lanes import bounded_retry
        r = bounded_retry(total=2, status=1)
        s = build_session(user_agent="x", proxy_url=None, disable_keepalive=False,
                          default_headers=None, retry=r,
                          socket_options=UPSTREAM_SOCKET_OPTIONS)
        a = s.get_adapter("https://musicbrainz.org/")
        self.assertIs(a.max_retries, r)
        self.assertEqual(a._pool_maxsize, 1)
        self.assertTrue(a._pool_block)


class _HangingSess:
    def __init__(self):
        self.headers = {}
        self.release = threading.Event()

    def get(self, *a, **k):
        self.release.wait(10)
        raise OSError("released")

    def close(self):
        self.release.set()


class StuckFetchWatchdogTest(unittest.TestCase):
    def test_a_fetch_stuck_past_the_limit_logs_its_stack_once(self):
        cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000", "MBF_LANE_COUNT": "1"})
        sess = _HangingSess()
        metrics = Metrics()
        up = Upstream(cfg, metrics, session_factory=lambda _p: sess,
                      rate_limiter_factory=lambda: type(
                          "L", (), {"acquire": lambda self, *a, **k: True})())
        t = threading.Thread(target=up.search, args=("/ws/2/release", "query=a"),
                             daemon=True)
        t.start()
        try:
            time.sleep(0.2)
            with self.assertLogs("forwarder.upstream", logging.WARNING) as logs:
                self.assertEqual(up.check_stuck(older_than=0.1), 1)
            text = "\n".join(logs.output)
            self.assertIn("stuck fetch", text)
            self.assertIn("in get", text, "the stuck thread's stack must be logged")
            # Reported once, not on every check.
            self.assertEqual(up.check_stuck(older_than=0.1), 0)
            self.assertIn("mbf_stuck_fetch 1", metrics.render())
        finally:
            sess.release.set()
            t.join(5)

    def test_a_finished_fetch_is_not_reported(self):
        cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000", "MBF_LANE_COUNT": "1"})
        up = Upstream(cfg, Metrics(), session_factory=lambda _p: _HangingSess())
        self.assertEqual(up.check_stuck(older_than=0.0), 0)


if __name__ == "__main__":
    unittest.main()
