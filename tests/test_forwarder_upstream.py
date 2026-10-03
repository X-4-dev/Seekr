"""forwarder/upstream.py - the metered path to musicbrainz.org."""

from __future__ import annotations

import threading
import time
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
    """A streamed requests.Response: the forwarder reads iter_content, then closes."""

    def __init__(self, status, content):
        self.status_code = status
        self.content = content

    def iter_content(self, chunk_size=None):
        yield self.content

    def close(self):
        pass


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


class GlobalLimiterConcurrencyTest(unittest.TestCase):
    """The limiter is shared mutable state and the forwarder is threaded.

    WHAT THESE TESTS DO AND DO NOT ESTABLISH -- read before extending them.

    They assert the limiter's CONTRACT under concurrent callers: every acquire
    is granted, grants are distinct and interval-spaced, refusals do not consume
    slots, and nothing deadlocks. Those are real regressions to guard against --
    a non-reentrant change, a lost grant, or a deadlock would all be caught.

    They do NOT prove mutual exclusion. That was checked by mutation: a
    lock-free copy of GlobalLimiter passes every one of them, 5 trials out of 5,
    because CPython's GIL does not deschedule a thread inside a critical section
    this short. The read-modify-write of `_next_at` has no injectable seam
    between the read and the write, so the race cannot be forced from outside.

    Do not "strengthen" these into a mutual-exclusion proof; it was attempted and
    is not achievable at this level. If the locking itself needs verifying, that
    is a code review or a stress harness with an instrumented build, not a unit
    test -- and removing `self._lock` will NOT turn any of these red.
    """

    def test_every_concurrent_acquire_is_granted_a_distinct_spaced_slot(self):
        # Frozen clock, recorded sleeps: no wall-clock waiting, fully
        # deterministic. The Nth grant must sleep exactly (N-1) * interval.
        rate = 4.0
        interval = 1.0 / rate
        waits = []
        waits_lock = threading.Lock()

        def record_sleep(seconds):
            with waits_lock:
                waits.append(round(seconds, 6))

        limiter = GlobalLimiter(rate, now=lambda: 0.0, sleep=record_sleep)
        threads = 12
        barrier = threading.Barrier(threads)

        def worker():
            barrier.wait()      # maximise overlap on the critical section
            limiter.acquire(max_wait=1000.0)

        ts = [threading.Thread(target=worker) for _ in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in ts), "a thread deadlocked")

        # The first grant is immediate (wait 0, no sleep call); the rest form an
        # exact arithmetic sequence with no duplicates and none missing.
        expected = [round(interval * i, 6) for i in range(1, threads)]
        self.assertEqual(sorted(waits), expected)

    def test_a_refused_acquire_does_not_consume_a_slot_under_load(self):
        # Refusals and grants interleaved across threads: a refusal must leave
        # the slot for a caller willing to wait. This one is genuinely about
        # logic rather than locking, and would catch an early `_next_at` bump.
        limiter = GlobalLimiter(1000.0, now=lambda: 0.0, sleep=lambda _s: None)
        granted = []
        granted_lock = threading.Lock()

        def greedy():
            for _ in range(20):
                if limiter.acquire(max_wait=1000.0):
                    with granted_lock:
                        granted.append(1)

        def impatient():
            # Frozen clock: after the first grant the next slot is always
            # further out than 0, so every one of these must refuse.
            for _ in range(20):
                limiter.acquire(max_wait=0.0)

        ts = ([threading.Thread(target=greedy) for _ in range(3)]
              + [threading.Thread(target=impatient) for _ in range(3)])
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)

        self.assertEqual(
            len(granted), 60,
            "refusals stole slots from callers that were willing to wait",
        )

    def test_real_threads_do_not_exceed_the_configured_rate(self):
        """The aggregate rate holds against the real clock.

        Asserts on TOTAL elapsed, not the minimum gap: an earlier version
        checked min-gap and came within 0.1ms of failing on correct code, so it
        was flaky without being able to catch anything.
        """
        rate = 40.0
        limiter = GlobalLimiter(rate)
        acquires = 24
        stamps = []
        stamps_lock = threading.Lock()

        def worker():
            for _ in range(4):
                limiter.acquire(max_wait=30.0)
                with stamps_lock:
                    stamps.append(time.monotonic())

        ts = [threading.Thread(target=worker) for _ in range(6)]
        started = time.monotonic()
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        elapsed = time.monotonic() - started

        self.assertEqual(len(stamps), acquires, "a grant was lost")
        # 24 grants at 40/s cannot legitimately finish faster than ~0.575s.
        # Generous floor so scheduler noise cannot make this flap.
        floor = (acquires - 1) / rate * 0.8
        self.assertGreater(
            elapsed, floor,
            f"{acquires} grants in {elapsed:.3f}s exceeds {rate}/s",
        )


class ClientTimeoutBudgetTest(unittest.TestCase):
    """The forwarder must answer inside the CLIENT's patience, not the proxy's.

    beets sets timeout=10 on every request (beetsplug/_utils/requests.py:99) and
    then retries up to 6 times. A response arriving after 10s is worthless: the
    client abandoned the connection and re-asked, so a slow success spends
    upstream budget twice and turns one search into up to seven.

    These numbers were WRONG in the first cut -- queue 30s and read 45s, giving a
    75s worst case against a 10s client -- because they were reasoned from what
    the proxy can manage rather than from what the caller will wait for.
    """

    # beetsplug/_utils/requests.py:99 -- kwargs.setdefault("timeout", 10)
    BEETS_CLIENT_TIMEOUT = 10.0

    def test_a_single_attempt_fits_inside_the_client_timeout(self):
        cfg = Config.from_env({})
        single_attempt = cfg.queue_max_wait + cfg.connect_timeout + cfg.read_timeout
        self.assertLess(
            single_attempt, self.BEETS_CLIENT_TIMEOUT,
            f"queue({cfg.queue_max_wait}) + connect({cfg.connect_timeout}) + "
            f"read({cfg.read_timeout}) = {single_attempt}s, which the client "
            f"({self.BEETS_CLIENT_TIMEOUT}s) will not wait for",
        )

    def test_queue_wait_alone_is_a_small_fraction_of_the_budget(self):
        # Queueing is the one delay that buys the caller nothing at all -- it is
        # not even work, just waiting for a turn.
        cfg = Config.from_env({})
        self.assertLessEqual(cfg.queue_max_wait, self.BEETS_CLIENT_TIMEOUT * 0.25)

    def test_timeouts_are_configurable(self):
        cfg = Config.from_env({
            "MBF_CONNECT_TIMEOUT": "1.5", "MBF_READ_TIMEOUT": "4",
        })
        self.assertEqual(cfg.connect_timeout, 1.5)
        self.assertEqual(cfg.read_timeout, 4.0)

    def test_the_configured_timeouts_reach_the_request(self):
        # Assert on what is PASSED to requests, not on a successful call: a
        # hardcoded constant left behind would still return 200.
        seen = {}

        class _Sess:
            headers = {}

            def get(self, *a, **k):
                seen["timeout"] = k.get("timeout")

                return _Resp(200, b'{"count":1}')

            def close(self):
                pass

        cfg = Config.from_env({
            "MBF_CONNECT_TIMEOUT": "2", "MBF_READ_TIMEOUT": "5",
            "MBF_GLOBAL_RATE": "1000",
        })
        up = Upstream(cfg, Metrics(), session_factory=lambda _p: _Sess(),
                      rate_limiter_factory=_no_sleep)
        try:
            up.search("/ws/2/release", "query=x")
        finally:
            up.close()
        self.assertEqual(seen["timeout"], (2.0, 5.0))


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

    def test_a_429_with_retry_after_reaches_the_forwarder_at_once(self):
        # Real HTTP, real urllib3. Before CappedRetry, bounded_retry() was a
        # plain Retry: urllib3 retried a 429 carrying Retry-After itself,
        # sleeping the header uncapped with the lane held, and the 429 never
        # reached the rate_limit_hits handling in Upstream.search.
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Throttle(BaseHTTPRequestHandler):
            hits = 0

            def do_GET(self):
                type(self).hits += 1
                self.send_response(429)
                self.send_header("Retry-After", "30")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Throttle)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cfg = Config.from_env({
            "MBF_UPSTREAM_URL": f"http://127.0.0.1:{srv.server_address[1]}",
            "MBF_LANE_COUNT": "1", "MBF_GLOBAL_RATE": "1000",
        })
        metrics = Metrics()
        up = Upstream(cfg, metrics, rate_limiter_factory=_no_sleep)
        result = {}
        done = threading.Event()

        def call():
            result["status"], _ = up.search("/ws/2/release", "query=x")
            done.set()

        try:
            # On a thread, so a regression fails here instead of sleeping 30 s.
            threading.Thread(target=call, daemon=True).start()
            self.assertTrue(done.wait(3.0), "the 429's Retry-After was slept inside urllib3")
        finally:
            srv.shutdown()
            up.close()
        self.assertEqual(result["status"], 429)
        self.assertEqual(_Throttle.hits, 1)
        self.assertIn("mbf_rate_limit_hits 1", metrics.render())

    def test_retry_budget_is_configurable(self):
        cfg = Config.from_env({"MBF_RETRY_TOTAL": "2", "MBF_RETRY_STATUS": "1"})
        self.assertEqual(cfg.retry_total, 2)
        self.assertEqual(cfg.retry_status, 1)


if __name__ == "__main__":
    unittest.main()
