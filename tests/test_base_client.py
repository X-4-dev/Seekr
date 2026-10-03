"""Tests for sources/__init__.py — BaseClient.get_json failure handling
and the RateLimiter pacing logic.

get_json is the shared HTTP entrypoint for every source client; its
job is to translate transport/HTTP failures into a clean None (so sync
loops stay resilient) rather than raising. We drive it by swapping the
lane's session for a fake, with a zero-sleep rate limiter so tests are
fast."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import requests

from sources import (
    MAX_RETRY_AFTER,
    BaseClient,
    RateLimiter,
    SourceUnavailable,
)


class _FakeResp:
    def __init__(self, status_code=200, body=None, *, text="", headers=None,
                 raise_json=False):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text
        self.headers = headers or {}
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("not json")
        return self._body


class _FakeSession:
    """Returns queued responses (or raises queued exceptions) per .get call."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = 0

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self):
        pass


def _client(outcomes, **kwargs):
    c = BaseClient(
        user_agent="ua",
        rate_limiter_factory=lambda: RateLimiter(min_sleep=0, max_sleep=0),
        lane_count=1,
        **kwargs,
    )
    c._pool._lanes[0].session = _FakeSession(outcomes)
    # The free queue still holds the original lane object; it's the same Lane
    # instance we just mutated, so borrow() hands back the fake-session lane.
    return c


class GetJsonTest(unittest.TestCase):
    def test_success_returns_json(self):
        c = _client([_FakeResp(200, {"ok": True})])
        self.assertEqual(c.get_json("http://x"), {"ok": True})

    def test_4xx_returns_none(self):
        c = _client([_FakeResp(404, text="missing")])
        self.assertIsNone(c.get_json("http://x"))

    def test_non_json_body_returns_none(self):
        c = _client([_FakeResp(200, raise_json=True)])
        self.assertIsNone(c.get_json("http://x"))

    def test_connect_timeout_returns_none(self):
        c = _client([requests.exceptions.ConnectTimeout("boom")])
        self.assertIsNone(c.get_json("http://x"))

    def test_read_timeout_returns_none(self):
        c = _client([requests.exceptions.ReadTimeout("boom")])
        self.assertIsNone(c.get_json("http://x"))

    def test_generic_request_exception_returns_none(self):
        c = _client([requests.exceptions.RequestException("boom")])
        self.assertIsNone(c.get_json("http://x"))

    def test_429_then_success_retries_same_lane(self):
        c = _client([
            _FakeResp(429, headers={"Retry-After": "0"}),
            _FakeResp(200, {"ok": 1}),
        ])
        with patch("sources.time.sleep") as slept:
            self.assertEqual(c.get_json("http://x"), {"ok": 1})
        self.assertEqual(c._pool._lanes[0].session.calls, 2)
        slept.assert_called()  # honoured the Retry-After

    def test_429_invalid_retry_after_defaults_then_fails(self):
        c = _client([
            _FakeResp(429, headers={"Retry-After": "not-a-number"}),
            _FakeResp(500, text="still bad"),
        ])
        with patch("sources.time.sleep"):
            self.assertIsNone(c.get_json("http://x"))

    def test_429_oversized_retry_after_is_clamped(self):
        # An absurd Retry-After must not park the lane for hours.
        c = _client([
            _FakeResp(429, headers={"Retry-After": "99999"}),
            _FakeResp(200, {"ok": 1}),
        ])
        with patch("sources.time.sleep") as slept:
            self.assertEqual(c.get_json("http://x"), {"ok": 1})
        self.assertEqual(slept.call_args.args[0], MAX_RETRY_AFTER)

    def test_429_negative_retry_after_clamped_to_zero(self):
        # A negative value would make time.sleep raise ValueError.
        c = _client([
            _FakeResp(429, headers={"Retry-After": "-5"}),
            _FakeResp(200, {"ok": 1}),
        ])
        with patch("sources.time.sleep") as slept:
            self.assertEqual(c.get_json("http://x"), {"ok": 1})
        self.assertEqual(slept.call_args.args[0], 0)

    def test_rate_limit_header_updates_limiter(self):
        c = _client([_FakeResp(200, {"ok": 1}, headers={"X-RL": "5"})])
        c.get_json("http://x", rate_limit_header="X-RL")
        # The limiter recorded the remaining count from the header.
        self.assertEqual(c._pool._lanes[0].limiter._remaining, 5)

    def test_429_increments_rate_limit_counter(self):
        c = _client([
            _FakeResp(429, headers={"Retry-After": "0"}),
            _FakeResp(200, {"ok": 1}),
        ])
        self.assertEqual(c.rate_limit_hits, 0)
        with patch("sources.time.sleep"):
            c.get_json("http://x")
        self.assertEqual(c.rate_limit_hits, 1)

    def test_rate_limit_counter_accumulates_across_calls(self):
        c = _client([
            _FakeResp(429, headers={"Retry-After": "0"}),
            _FakeResp(200, {"ok": 1}),
            _FakeResp(429, headers={"Retry-After": "0"}),
            _FakeResp(200, {"ok": 2}),
        ])
        with patch("sources.time.sleep"):
            c.get_json("http://x")
            c.get_json("http://x")
        self.assertEqual(c.rate_limit_hits, 2)

    def test_success_does_not_increment_counter(self):
        c = _client([_FakeResp(200, {"ok": 1})])
        c.get_json("http://x")
        self.assertEqual(c.rate_limit_hits, 0)

    def test_extra_throttle_status_backs_off_and_retries(self):
        # Deezer's edge answers an IP-reputation block with 403 + an HTML
        # "Access Denied" page rather than 429. A client that declares 403 a
        # throttle status must back off and retry it like a 429 instead of
        # treating it as a permanent error.
        c = _client(
            [
                _FakeResp(403, text="<HTML><H1>Access Denied</H1>"),
                _FakeResp(200, {"ok": 1}),
            ],
            throttle_statuses=(429, 403),
        )
        with patch("sources.time.sleep") as slept:
            self.assertEqual(c.get_json("http://x"), {"ok": 1})
        self.assertEqual(c._pool._lanes[0].session.calls, 2)
        slept.assert_called()

    def test_extra_throttle_status_counts_as_rate_limit_hit(self):
        c = _client(
            [_FakeResp(403, headers={"Retry-After": "0"}), _FakeResp(200, {"ok": 1})],
            throttle_statuses=(429, 403),
        )
        with patch("sources.time.sleep"):
            c.get_json("http://x")
        self.assertEqual(c.rate_limit_hits, 1)

    def test_extra_throttle_status_still_returns_none_when_retry_fails(self):
        c = _client(
            [_FakeResp(403, text="denied"), _FakeResp(403, text="denied")],
            throttle_statuses=(429, 403),
        )
        with patch("sources.time.sleep"):
            self.assertIsNone(c.get_json("http://x"))

    def test_403_is_permanent_by_default(self):
        # Only clients that opt in get the throttle treatment: for everyone
        # else a 403 is a real authorization failure and must not be retried.
        c = _client([_FakeResp(403, text="denied")])
        with patch("sources.time.sleep") as slept:
            self.assertIsNone(c.get_json("http://x"))
        self.assertEqual(c._pool._lanes[0].session.calls, 1)
        slept.assert_not_called()
        self.assertEqual(c.rate_limit_hits, 0)

    def test_source_name_defaults_from_class(self):
        # BaseClient -> "base"; subclasses like DiscogsClient -> "discogs".
        c = _client([_FakeResp(200, {"ok": 1})])
        self.assertEqual(c.source_name, "base")

    def test_source_name_explicit_override(self):
        c = BaseClient(
            user_agent="ua",
            rate_limiter_factory=lambda: RateLimiter(min_sleep=0, max_sleep=0),
            lane_count=1,
            source_name="discogs",
        )
        self.assertEqual(c.source_name, "discogs")


class RateLimiterTest(unittest.TestCase):
    def test_update_from_headers_parses_int(self):
        rl = RateLimiter(min_sleep=0, max_sleep=0)
        rl.update_from_headers("3")
        self.assertEqual(rl._remaining, 3)

    def test_update_from_headers_ignores_none_and_garbage(self):
        rl = RateLimiter(min_sleep=0, max_sleep=0)
        rl.update_from_headers(None)
        rl.update_from_headers("nan")
        self.assertIsNone(rl._remaining)

    def _clocked(self, rl, at):
        """acquire() at monotonic time `at`; returns the seconds it slept."""
        with patch("sources.time.sleep") as slept, \
             patch("sources.time.monotonic", return_value=at):
            rl.acquire()
        return slept.call_args.args[0] if slept.called else 0.0

    def test_first_call_does_not_sleep(self):
        # The floor is a gap BETWEEN calls; with no previous call there is
        # nothing to keep a gap from.
        rl = RateLimiter(min_sleep=1.0, max_sleep=5.0)
        self.assertEqual(self._clocked(rl, 100.0), 0.0)

    def test_back_to_back_calls_are_spaced_by_the_floor(self):
        rl = RateLimiter(min_sleep=1.0, max_sleep=5.0)
        self._clocked(rl, 100.0)
        self.assertAlmostEqual(self._clocked(rl, 100.0), 1.0)

    def test_floor_counts_from_the_previous_call_not_from_now(self):
        # A lane is held for the whole request. Sleeping the floor from NOW
        # made a lane whose response took r seconds send one call per
        # floor + r; the next call may go once the floor has passed since
        # the previous one started.
        rl = RateLimiter(min_sleep=1.0, max_sleep=5.0)
        self._clocked(rl, 100.0)
        self.assertAlmostEqual(self._clocked(rl, 100.6), 0.4)  # r = 0.6
        self.assertEqual(self._clocked(rl, 104.0), 0.0)        # r = 2.9

    def test_header_backoff_still_sleeps_from_now(self):
        # Header pressure says the server's window is nearly spent, however
        # long ago the lane's last call went.
        rl = RateLimiter(min_sleep=1.0, max_sleep=5.0, headroom=10)
        self._clocked(rl, 100.0)
        rl._remaining = 5  # set directly: never expires (see _remaining_at)
        self.assertAlmostEqual(self._clocked(rl, 200.0), 2.5)

    def test_acquire_long_sleep_when_exhausted(self):
        rl = RateLimiter(min_sleep=0.01, max_sleep=1.0, window_seconds=60)
        rl._remaining = 0
        with patch("sources.time.sleep") as slept, \
             patch("sources.time.monotonic", return_value=0.0):
            rl.acquire()
        # window_seconds + 5 second backoff when out of budget.
        self.assertGreaterEqual(slept.call_args.args[0], 60)


class GetJsonStrictTest(unittest.TestCase):
    """get_json collapses 404, 500, timeouts and non-JSON bodies all into
    None. Identification has to tell "the source answered, nothing found"
    from "the source did not answer": the first is evidence, the second is an
    outage, and treating an outage as a refusal is what silently deletes a
    real artist on the add path (drop_if_empty removes a row that synced zero
    albums *without errors*)."""

    def test_200_returns_body(self):
        c = _client([_FakeResp(200, {"id": "abc"})])
        self.assertEqual(c.get_json_strict("http://x"), {"id": "abc"})

    def test_404_returns_none(self):
        c = _client([_FakeResp(404, text="not found")])
        self.assertIsNone(c.get_json_strict("http://x"))

    def test_500_raises(self):
        c = _client([_FakeResp(500, text="boom")])
        with self.assertRaises(SourceUnavailable):
            c.get_json_strict("http://x")

    def test_read_timeout_raises(self):
        c = _client([requests.exceptions.ReadTimeout("slow")])
        with self.assertRaises(SourceUnavailable):
            c.get_json_strict("http://x")

    def test_connect_timeout_raises(self):
        c = _client([requests.exceptions.ConnectTimeout("slow")])
        with self.assertRaises(SourceUnavailable):
            c.get_json_strict("http://x")

    def test_non_json_body_raises(self):
        """A 200 carrying HTML is an edge/WAF interstitial, not an answer."""
        c = _client([_FakeResp(200, raise_json=True, text="<html>")])
        with self.assertRaises(SourceUnavailable):
            c.get_json_strict("http://x")

    def test_not_found_statuses_is_configurable(self):
        """Some endpoints answer an unknown key with 400 rather than 404."""
        c = _client([_FakeResp(400, text="bad key")])
        self.assertIsNone(
            c.get_json_strict("http://x", not_found_statuses=(400, 404)))

    def test_default_does_not_swallow_400(self):
        c = _client([_FakeResp(400, text="bad key")])
        with self.assertRaises(SourceUnavailable):
            c.get_json_strict("http://x")

    def test_message_names_the_source_and_status(self):
        """The exception is the only trace of a lookup we refused to trust."""
        c = _client([_FakeResp(503, text="down")])
        with self.assertRaises(SourceUnavailable) as caught:
            c.get_json_strict("http://x")
        self.assertIn("503", str(caught.exception))

    def test_throttle_retry_is_still_honoured(self):
        """A 429 must back off and retry on the same lane before any verdict
        is reached — get_json_strict must not bypass that by reading the
        first status it sees."""
        c = _client([
            _FakeResp(429, headers={"Retry-After": "0"}),
            _FakeResp(200, {"ok": True}),
        ])
        with patch("sources.time.sleep"):
            self.assertEqual(c.get_json_strict("http://x"), {"ok": True})

    def test_get_json_contract_is_unchanged(self):
        """get_json_strict is built by extracting a shared implementation, so
        this pins the old behaviour: still None for every failure mode."""
        for outcome in (
            _FakeResp(404, text="missing"),
            _FakeResp(500, text="boom"),
            _FakeResp(200, raise_json=True),
            requests.exceptions.ReadTimeout("slow"),
        ):
            self.assertIsNone(_client([outcome]).get_json("http://x"))


class GetJsonStrictConcurrencyTest(unittest.TestCase):
    """BaseClient is driven from up to max_workers threads through the lane
    pool, so no per-call state may live on the instance. An earlier design
    stashed a status callback on `self`; two threads would have clobbered
    each other and a plain get_json on a third would have fired the wrong
    one."""

    def test_concurrent_strict_and_plain_calls_do_not_interfere(self):
        import threading

        results = []
        errors = []

        def hammer(fn, expected):
            for _ in range(50):
                try:
                    c = _client([_FakeResp(*expected)])
                    results.append(fn(c))
                except Exception as exc:  # noqa: BLE001 - recorded, asserted below
                    errors.append(exc)

        threads = [
            threading.Thread(
                target=hammer,
                args=(lambda c: c.get_json("http://x"), (200, {"a": 1}))),
            threading.Thread(
                target=hammer,
                args=(lambda c: c.get_json_strict("http://x"), (200, {"a": 1}))),
            threading.Thread(
                target=hammer,
                args=(lambda c: c.get_json("http://x"), (404, None))),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 150)


if __name__ == "__main__":
    unittest.main()


class PacingAccountingTest(unittest.TestCase):
    """paced_requests / pacing_wait_s: how long callers waited to send.
    The bulk sync's heartbeat diffs these to name the source it is bound by
    (sync review 2026-10-02, finding 7)."""

    def test_each_request_is_counted_with_its_wait(self):
        c = BaseClient(
            user_agent="ua",
            rate_limiter_factory=lambda: RateLimiter(min_sleep=0.05, max_sleep=0.05),
            lane_count=1,
        )
        c._pool._lanes[0].session = _FakeSession(
            [_FakeResp(200, {}), _FakeResp(200, {})])
        c.get_json("http://x")
        c.get_json("http://x")
        self.assertEqual(c.paced_requests, 2)
        # The limiter spaces calls 0.05s apart, so the two waits sum to at
        # least that; generous upper bound for a loaded CI box.
        self.assertGreaterEqual(c.pacing_wait_s, 0.04)
        self.assertLess(c.pacing_wait_s, 5)

    def test_a_request_that_never_got_a_lane_still_counts_its_wait(self):
        c = _client([], lane_wait=0.05)
        with c._pool.borrow():  # every lane busy
            self.assertIsNone(c.get_json("http://x"))
        self.assertEqual(c.paced_requests, 1)
        self.assertGreaterEqual(c.pacing_wait_s, 0.04)


class _Clock:
    """A fake monotonic clock whose sleep advances it."""

    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class _TimedSession(_FakeSession):
    """_FakeSession that records the clock at every send."""

    def __init__(self, outcomes, clock):
        super().__init__(outcomes)
        self.sent_at = []
        self._clock = clock

    def get(self, url, params=None, headers=None, timeout=None):
        self.sent_at.append(self._clock.t)
        return super().get(url, params, headers, timeout)


def _parking_client(lane_outcomes, *, park=True):
    """A two-lane client on a fake clock. lane_outcomes: one list per lane."""
    clock = _Clock()
    c = BaseClient(
        user_agent="ua",
        rate_limiter_factory=lambda: RateLimiter(min_sleep=0, max_sleep=0),
        lane_count=len(lane_outcomes),
        park_on_throttle=park,
    )
    c._now = clock.now
    c._sleep = clock.sleep
    for lane, outcomes in zip(c._pool._lanes, lane_outcomes):
        lane.session = _TimedSession(outcomes, clock)
    return c, clock


class ParkOnThrottleTest(unittest.TestCase):
    """park_on_throttle: one lane's throttle parks EVERY lane of the client.
    Discogs's second limiter keys on IP + User-Agent and answered 429 across
    the exits at once (2026-10-03); a lane that kept sending into it only
    kept the block alive."""

    def test_a_throttle_on_one_lane_holds_the_other_lanes(self):
        c, clock = _parking_client([
            [_FakeResp(429, headers={"Retry-After": "60"}),
             _FakeResp(429, headers={"Retry-After": "60"})],
            [_FakeResp(200, {"ok": 1})],
        ])
        start = clock.t
        with patch("sources.time.sleep"):
            self.assertIsNone(c.get_json("http://x"))   # lane 0, twice 429
        lane0 = c._pool._lanes[0].session
        self.assertEqual(lane0.sent_at, [start, start + 60])
        self.assertEqual(c.get_json("http://y"), {"ok": 1})  # lane 1
        # The second 429 (at start+60) renewed the park for another 60s.
        self.assertGreaterEqual(c._pool._lanes[1].session.sent_at[0], start + 120)

    def test_the_throttled_request_retries_after_the_park(self):
        c, clock = _parking_client([
            [_FakeResp(429, headers={"Retry-After": "30"}),
             _FakeResp(200, {"ok": 1})],
        ])
        start = clock.t
        with patch("sources.time.sleep"):
            self.assertEqual(c.get_json("http://x"), {"ok": 1})
        self.assertEqual(c._pool._lanes[0].session.sent_at, [start, start + 30])

    def test_the_park_is_clamped(self):
        c, clock = _parking_client([
            [_FakeResp(429, headers={"Retry-After": "99999"}),
             _FakeResp(200, {"ok": 1})],
        ])
        start = clock.t
        c.get_json("http://x")
        self.assertEqual(c._pool._lanes[0].session.sent_at[1],
                         start + MAX_RETRY_AFTER)

    def test_without_the_flag_other_lanes_are_not_held(self):
        c, clock = _parking_client([
            [_FakeResp(429, headers={"Retry-After": "60"}),
             _FakeResp(429, headers={"Retry-After": "60"})],
            [_FakeResp(200, {"ok": 1})],
        ], park=False)
        with patch("sources.time.sleep"):
            c.get_json("http://x")
            sent_before = clock.t
            c.get_json("http://y")
        self.assertEqual(c._pool._lanes[1].session.sent_at, [sent_before])

    def test_a_cancelled_caller_does_not_wait_out_the_park(self):
        from sources._lanes import cancel_scope

        class _Token:
            cancelled = False

        token = _Token()
        c, clock = _parking_client([
            [_FakeResp(429, headers={"Retry-After": "60"}),
             _FakeResp(429, headers={"Retry-After": "60"})],
            [_FakeResp(200, {"ok": 1})],
        ])
        with patch("sources.time.sleep"):
            c.get_json("http://x")          # parks every lane
        real_sleep = c._sleep

        def sleep_then_cancel(seconds):
            real_sleep(seconds)
            token.cancelled = True
        c._sleep = sleep_then_cancel
        before = clock.t
        with cancel_scope(token):
            self.assertIsNone(c.get_json("http://y"))
        self.assertEqual(c._pool._lanes[1].session.calls, 0)
        # Woke within one poll step of being cancelled, not at the park's end.
        self.assertLessEqual(clock.t - before, 0.25)

    def test_a_throttle_answered_to_a_cancelled_caller_still_parks(self):
        from sources._lanes import cancel_scope

        class _Token:
            cancelled = True

        c, clock = _parking_client([
            [_FakeResp(429, headers={"Retry-After": "60"})],
            [_FakeResp(200, {"ok": 1})],
        ])
        start = clock.t
        # Cancelled only after the lane is borrowed and the GET is sent.
        lane0 = c._pool._lanes[0].session
        token = _Token()
        token.cancelled = False
        orig_get = lane0.get

        def get_then_cancel(*a, **kw):
            resp = orig_get(*a, **kw)
            token.cancelled = True
            return resp
        lane0.get = get_then_cancel
        with cancel_scope(token):
            self.assertIsNone(c.get_json("http://x"))
        self.assertEqual(c.get_json("http://y"), {"ok": 1})
        self.assertGreaterEqual(c._pool._lanes[1].session.sent_at[0], start + 60)

    def test_discogs_parks_every_lane(self):
        from sources.discogs import DiscogsClient
        c = DiscogsClient("", "ua", proxy_url="http://p:1",
                          rate_limit_profile="proxy", proxy_ip_count=3)
        self.assertTrue(c._park_on_throttle)
