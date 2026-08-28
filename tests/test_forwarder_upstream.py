"""forwarder/upstream.py - the metered path to musicbrainz.org."""

from __future__ import annotations

import unittest

from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.upstream import GlobalLimiter, Upstream
from sources._lanes import RateLimiter, bounded_retry, default_retry


def _no_sleep() -> RateLimiter:
    """A per-lane limiter that does not actually pace, so tests stay fast.

    The real one sleeps min_sleep=1.0s per request (MB's per-IP floor); pacing
    is BaseClient's behaviour and is covered by tests/test_sources_lanes.py.
    """
    return RateLimiter(min_sleep=0.0, max_sleep=0.0, headroom=0)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class GlobalLimiterTest(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self.limiter = GlobalLimiter(rate=2.0, now=self.clock, sleep=self.clock.sleep)

    def test_first_acquire_is_immediate(self):
        self.assertTrue(self.limiter.acquire(max_wait=30.0))
        self.assertEqual(self.clock.t, 0.0)

    def test_second_acquire_waits_the_interval(self):
        self.limiter.acquire(max_wait=30.0)
        self.limiter.acquire(max_wait=30.0)
        self.assertAlmostEqual(self.clock.t, 0.5)  # rate 2/s => 0.5s apart

    def test_acquire_refuses_when_wait_would_exceed_max_wait(self):
        for _ in range(10):
            self.limiter.acquire(max_wait=30.0)
        before = self.clock.t
        self.assertFalse(self.limiter.acquire(max_wait=0.1))
        self.assertEqual(self.clock.t, before, "refusal must not consume time")

    def test_refusal_does_not_consume_the_slot(self):
        self.limiter.acquire(max_wait=30.0)
        self.assertFalse(self.limiter.acquire(max_wait=0.1))
        # The slot it refused is still available to a caller willing to wait.
        self.assertTrue(self.limiter.acquire(max_wait=30.0))


class _Resp:
    def __init__(self, status, content):
        self.status_code = status
        self.content = content


class _Sess:
    """Minimal stand-in for a requests.Session."""

    def __init__(self, status, content):
        self.headers = {}
        self._status = status
        self._content = content
        self.calls = 0

    def get(self, *a, **k):
        self.calls += 1
        return _Resp(self._status, self._content)

    def close(self):
        pass


class BusyVsRateLimitTest(unittest.TestCase):
    """503 and 429 must be counted separately -- only 429 may collapse lanes.

    musicbrainz.org occasionally returns 503 'server busy'. It is rare, but when
    it happens it hits every exit IP equally, so it is their load and not our
    rate -- and collapsing lanes over it would make things worse.
    """

    def setUp(self):
        self.metrics = Metrics()
        self.cfg = Config.from_env({"MBF_LANE_COUNT": "2", "MBF_GLOBAL_RATE": "1000"})

    def _upstream_returning(self, status, content=b'{"count":1}'):
        return Upstream(
            self.cfg,
            self.metrics,
            session_factory=lambda _p: _Sess(status, content),
            rate_limiter_factory=_no_sleep,
        )

    def test_503_counts_as_busy_not_rate_limit(self):
        up = self._upstream_returning(
            503,
            b'{"error": "The MusicBrainz web server is currently busy."}',
        )
        status, _ = up.search("/ws/2/release", "query=x")
        self.assertEqual(status, 503)
        rendered = self.metrics.render()
        self.assertIn("mbf_upstream_busy 1", rendered)
        self.assertNotIn("mbf_rate_limit_hits", rendered)

    def test_429_counts_as_rate_limit_not_busy(self):
        up = self._upstream_returning(429)
        up.search("/ws/2/release", "query=x")
        rendered = self.metrics.render()
        self.assertIn("mbf_rate_limit_hits 1", rendered)
        self.assertNotIn("mbf_upstream_busy", rendered)

    def test_success_counts_neither(self):
        up = self._upstream_returning(200)
        status, body = up.search("/ws/2/release", "query=x")
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"count":1}')
        rendered = self.metrics.render()
        self.assertNotIn("mbf_rate_limit_hits", rendered)
        self.assertNotIn("mbf_upstream_busy", rendered)


class LaneUsageTest(unittest.TestCase):
    def setUp(self):
        self.metrics = Metrics()
        self.cfg = Config.from_env({"MBF_LANE_COUNT": "3", "MBF_GLOBAL_RATE": "1000"})

    def test_builds_one_lane_per_configured_count(self):
        up = Upstream(
            self.cfg, self.metrics,
            session_factory=lambda _p: _Sess(200, b'{"count":1}'),
            rate_limiter_factory=_no_sleep,
        )
        self.assertEqual(len(up._pool._lanes), 3)

    def test_search_goes_through_a_lane_when_the_limiter_allows(self):
        up = Upstream(
            self.cfg, self.metrics,
            session_factory=lambda _p: _Sess(200, b'{"count":1}'),
            rate_limiter_factory=_no_sleep,
        )
        up.search("/ws/2/release", "query=x")
        self.assertIn('route="lane"', self.metrics.render())

    def test_queue_overflow_takes_the_direct_escape(self):
        # rate 0 slots/sec with a zero wait budget => the limiter must refuse and
        # the request must fall to the mirror's own IP rather than hang (R5).
        cfg = Config.from_env({
            "MBF_LANE_COUNT": "1",
            "MBF_GLOBAL_RATE": "0.001",
            "MBF_QUEUE_MAX_WAIT": "0",
        })
        up = Upstream(
            cfg, self.metrics,
            session_factory=lambda _p: _Sess(200, b'{"count":1}'),
            rate_limiter_factory=_no_sleep,
        )
        up.search("/ws/2/release", "query=a")   # consumes the first slot
        up.search("/ws/2/release", "query=b")   # next slot is far out -> escape
        rendered = self.metrics.render()
        self.assertIn("mbf_queue_overflow 1", rendered)
        self.assertIn('route="direct"', rendered)


class RetryBudgetTest(unittest.TestCase):
    """The forwarder's upstream budget must be bounded in wall time.

    Seekr's sync policy permits ~128s of cumulative backoff (0.5+1+2+4+8+16+32+64),
    which is right for a background job and wrong for a service with a client
    waiting: measured at 130.4s against a real upstream 503, by which point beets
    has timed out and retried, multiplying the load rather than waiting it out.
    """

    def test_seekr_default_is_left_patient(self):
        d = default_retry()
        self.assertEqual(d.total, 8)
        self.assertEqual(d.backoff_factor, 0.5)

    def test_bounded_retry_caps_status_retries_separately(self):
        b = bounded_retry(total=4, status=2)
        self.assertEqual(b.total, 4)
        self.assertEqual(b.status, 2)
        # A 503 keeps being a 503; connect failures are cheap and worth more
        # attempts. That is why status is capped below total.
        self.assertLess(b.status, b.total)

    def test_worst_case_status_backoff_is_bounded(self):
        b = bounded_retry(total=4, status=2, backoff_factor=0.5)
        # Every status retry sleeps at most backoff_max, so the whole status
        # budget cannot exceed status * backoff_max.
        self.assertLessEqual(b.status * b.backoff_max, 20.0)

    def test_forwarder_sessions_use_the_bounded_policy(self):
        cfg = Config.from_env({})
        up = Upstream(cfg, Metrics(), rate_limiter_factory=_no_sleep)
        try:
            adapter = up._pool._lanes[0].session.get_adapter("https://musicbrainz.org")
            self.assertEqual(adapter.max_retries.total, cfg.retry_total)
            self.assertEqual(adapter.max_retries.status, cfg.retry_status)
            self.assertLess(
                adapter.max_retries.total, default_retry().total,
                "the forwarder must not inherit the sync policy",
            )
        finally:
            up.close()

    def test_retry_budget_is_configurable(self):
        cfg = Config.from_env({"MBF_RETRY_TOTAL": "2", "MBF_RETRY_STATUS": "1"})
        self.assertEqual(cfg.retry_total, 2)
        self.assertEqual(cfg.retry_status, 1)


if __name__ == "__main__":
    unittest.main()
