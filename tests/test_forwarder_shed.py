"""Paced retries for musicbrainz.org's load shedding.

Measured 2026-09-18 on WhatLastGenre traffic: 49 of 150 searches got a shed 503
(`x-ratelimit-zone: global|search`, `retry-after: 0`). urllib3's one immediate
retry rescued 15; the other 34 went back to the client as 503s with most of
the 9s budget unspent. A client that does not retry loses that album's data.

The forwarder retries a SHED 503 itself, paced like any other request -- the
global limiter and the lane's per-IP spacing both apply -- while enough of the
deadline remains. A 503 without the shed header is not retried here.
"""

from __future__ import annotations

import time
import unittest

from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import Upstream


class _Resp:
    def __init__(self, status, zone=None):
        self.status_code = status
        self.headers = {"x-ratelimit-zone": zone} if zone else {}
        self._body = b'{"count":1}' if status == 200 else b'{"error":"busy"}'

    def iter_content(self, chunk_size=None):
        yield self._body

    def close(self):
        pass


class _SeqSess:
    """Returns the scripted statuses in order, then repeats the last."""

    def __init__(self, script):
        self.headers = {}
        self.script = list(script)
        self.calls = 0

    def get(self, *a, **k):
        self.calls += 1
        item = self.script[min(self.calls, len(self.script)) - 1]
        return _Resp(*item) if isinstance(item, tuple) else _Resp(item)

    def close(self):
        pass


class _CountingLimiter:
    def __init__(self):
        self.acquires = 0

    def acquire(self, *a, **k):
        self.acquires += 1
        return True


def _up(script, **env):
    cfg = Config.from_env({"MBF_GLOBAL_RATE": "1000", "MBF_LANE_COUNT": "1", **env})
    sess = _SeqSess(script)
    lim = _CountingLimiter()
    metrics = Metrics()
    up = Upstream(cfg, metrics, session_factory=lambda _p: sess,
                  rate_limiter_factory=lambda: lim)
    return up, sess, lim, metrics


class ShedRetryTest(unittest.TestCase):
    def test_a_shed_503_is_retried_and_the_retry_answers(self):
        up, sess, lim, metrics = _up([(503, "global"), 200])
        status, body = up.search("/ws/2/release", "query=a")
        self.assertEqual(status, 200)
        self.assertEqual(sess.calls, 2)
        self.assertIn("mbf_shed_retry 1", metrics.render())

    def test_each_shed_retry_is_paced_by_the_lane(self):
        up, sess, lim, _ = _up([(503, "search"), (503, "search"), 200])
        up.search("/ws/2/release", "query=a")
        self.assertEqual(sess.calls, 3)
        # One acquire for the first attempt, one per retry: the per-IP spacing
        # applies to retries exactly as to first attempts.
        self.assertEqual(lim.acquires, 3)

    def test_shed_retries_are_capped(self):
        up, sess, _, _ = _up([(503, "global")], MBF_SHED_RETRIES="2")
        status, _ = up.search("/ws/2/release", "query=a")
        self.assertEqual(status, 503)
        self.assertEqual(sess.calls, 3)

    def test_every_shed_response_is_counted_once(self):
        up, _, _, metrics = _up([(503, "global")], MBF_SHED_RETRIES="2")
        up.search("/ws/2/release", "query=a")
        self.assertIn('mbf_upstream_shed{zone="global"} 3', metrics.render())

    def test_a_503_without_the_shed_header_is_not_retried_here(self):
        up, sess, _, _ = _up([503, 200])
        status, _ = up.search("/ws/2/release", "query=a")
        self.assertEqual(status, 503)
        self.assertEqual(sess.calls, 1)

    def test_no_retry_when_too_little_of_the_deadline_is_left(self):
        up, sess, _, _ = _up([(503, "global"), 200], MBF_REQUEST_TIMEOUT="2.0")
        status, _ = up.search("/ws/2/release", "query=a")
        self.assertEqual(status, 503)
        self.assertEqual(sess.calls, 1)

    def test_a_retry_refused_by_the_global_limiter_is_not_sent(self):
        # The aggregate ceiling covers retries too. 0.001/s: the first request
        # takes the only slot, so the retry must be refused, not queued.
        up, sess, _, metrics = _up([(503, "global"), 200],
                                   MBF_GLOBAL_RATE="0.001", MBF_QUEUE_MAX_WAIT="0")
        status, _ = up.search("/ws/2/release", "query=a")
        self.assertEqual(status, 503)
        self.assertEqual(sess.calls, 1)

    def test_retries_are_logged_as_attempts(self):
        up, _, _, _ = _up([(503, "global"), 200])
        with self.assertLogs("forwarder.upstream", "INFO") as logs:
            up.search("/ws/2/release", "query=a")
        self.assertIn("attempts=2", logs.output[-1])
        self.assertIn("status=200", logs.output[-1])

    def test_shed_retries_default_on_and_configurable(self):
        self.assertGreaterEqual(Config.from_env({}).shed_retries, 1)
        self.assertEqual(Config.from_env({"MBF_SHED_RETRIES": "0"}).shed_retries, 0)

    def test_disabled_means_no_retry(self):
        up, sess, _, _ = _up([(503, "global"), 200], MBF_SHED_RETRIES="0")
        up.search("/ws/2/release", "query=a")
        self.assertEqual(sess.calls, 1)


if __name__ == "__main__":
    unittest.main()
