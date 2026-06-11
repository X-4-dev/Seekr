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

from sources import MAX_RETRY_AFTER, BaseClient, RateLimiter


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


def _client(outcomes):
    c = BaseClient(
        user_agent="ua",
        rate_limiter_factory=lambda: RateLimiter(min_sleep=0, max_sleep=0),
        lane_count=1,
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

    def test_acquire_sleeps_min_when_no_info(self):
        rl = RateLimiter(min_sleep=0.01, max_sleep=1.0)
        with patch("sources.time.sleep") as slept, \
             patch("sources.time.monotonic", return_value=0.0):
            rl.acquire()
        slept.assert_called_once()

    def test_acquire_long_sleep_when_exhausted(self):
        rl = RateLimiter(min_sleep=0.01, max_sleep=1.0, window_seconds=60)
        rl._remaining = 0
        with patch("sources.time.sleep") as slept, \
             patch("sources.time.monotonic", return_value=0.0):
            rl.acquire()
        # window_seconds + 5 second backoff when out of budget.
        self.assertGreaterEqual(slept.call_args.args[0], 60)


if __name__ == "__main__":
    unittest.main()
