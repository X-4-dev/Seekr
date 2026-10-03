"""Tests for the per-lane HTTP client (session-reuse Phase 2).

Locks in the invariants the sticky-proxy throughput work depends on:
  - LanePool hands out one lane at a time and blocks when exhausted (so a
    lane's single connection is never used concurrently).
  - lane_count and per-lane rate floors track the proxy config: N lanes at the
    per-IP floor when proxied, 1 lane at the citizen floor otherwise.
  - auth headers reach every lane; close() tears every lane down.
  - get_json borrows a lane for the whole call and always returns it.
  - the opt-in proxy lane self-check warns only when the proxy exposes fewer
    distinct exit IPs than configured lanes.
"""

from __future__ import annotations

import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from urllib3.exceptions import MaxRetryError

import sync
from sources import (
    DEFAULT_LANE_WAIT,
    MAX_RETRY_AFTER,
    BaseClient,
    SourceUnavailable,
    Lane,
    LanePool,
    RateLimiter,
    _parse_exit_ip,
    probe_exit_ips,
)
from sources._lanes import (
    CancellableRetry,
    CappedRetry,
    RequestCancelled,
    bounded_retry,
    cancel_scope,
    cancelled,
    default_retry,
)
from sources.deezer import DeezerClient
from sources.discogs import DiscogsClient
from sources.musicbrainz import MusicBrainzClient


def _zero_limiter() -> RateLimiter:
    return RateLimiter(min_sleep=0.0, max_sleep=0.0)


class _FakeSession:
    """Minimal stand-in for requests.Session in LanePool-only tests."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _fake_lane() -> Lane:
    return Lane(session=_FakeSession(), limiter=_zero_limiter())


class FakeResp:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {"ok": True}
        self.text = str(self._body)
        self.headers = headers or {}

    def json(self):
        return self._body


# ---------------------------------------------------------------------------
# LanePool
# ---------------------------------------------------------------------------


class LanePoolTest(unittest.TestCase):
    def test_borrow_returns_lane_to_pool(self):
        lane = _fake_lane()
        pool = LanePool([lane])
        with pool.borrow() as got:
            self.assertIs(got, lane)
        # Borrowable again immediately.
        with pool.borrow() as again:
            self.assertIs(again, lane)

    def test_borrow_returns_lane_even_on_exception(self):
        pool = LanePool([_fake_lane()])
        with self.assertRaises(RuntimeError):
            with pool.borrow():
                raise RuntimeError("boom")
        # Lane was returned by the contextmanager's finally, so this doesn't hang.
        with pool.borrow():
            pass

    def test_borrow_with_timeout_raises_when_all_lanes_stay_busy(self):
        pool = LanePool([_fake_lane()])
        with pool.borrow():
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                with pool.borrow(timeout=0.1):
                    pass
            self.assertLess(time.monotonic() - started, 1.0)
        # The timed-out borrow must not have leaked or swallowed the lane.
        with pool.borrow(timeout=0.1):
            pass

    def test_borrow_blocks_when_all_lanes_busy(self):
        pool = LanePool([_fake_lane()])  # capacity 1
        held = threading.Event()
        release = threading.Event()
        second_got = threading.Event()

        def hold():
            with pool.borrow():
                held.set()
                release.wait(2)

        def contend():
            with pool.borrow():
                second_got.set()

        t1 = threading.Thread(target=hold)
        t1.start()
        self.assertTrue(held.wait(2), "first borrow never acquired")

        t2 = threading.Thread(target=contend)
        t2.start()
        # The only lane is held, so the second borrow must NOT acquire yet.
        self.assertFalse(second_got.wait(0.2), "borrow did not block on empty pool")

        release.set()  # first lane returns
        self.assertTrue(second_got.wait(2), "borrow never acquired after release")
        t1.join()
        t2.join()

    def test_close_closes_every_lane(self):
        lanes = [_fake_lane() for _ in range(3)]
        LanePool(lanes).close()
        self.assertTrue(all(l.session.closed for l in lanes))


# ---------------------------------------------------------------------------
# Lane count + per-IP floor selection
# ---------------------------------------------------------------------------


class LaneCountTest(unittest.TestCase):
    PROXY = dict(proxy_url="http://p:3128", rate_limit_profile="proxy", proxy_ip_count=6)

    def _floor(self, client) -> float:
        return client._pool._lanes[0].limiter._min_sleep

    def test_default_mode_single_lane_citizen_floor(self):
        dg = DiscogsClient("t", "ua")
        self.assertEqual(len(dg._pool._lanes), 1)
        self.assertEqual(self._floor(dg), 1.05)
        dz = DeezerClient("t", "ua")
        self.assertEqual(len(dz._pool._lanes), 1)
        self.assertEqual(self._floor(dz), 0.2)  # citizen 0.2, not per-IP 0.12

    def test_proxy_mode_n_lanes_at_per_ip_floor(self):
        for cls, floor in (
            (DiscogsClient, 1.05),
            (MusicBrainzClient, 1.05),
            (DeezerClient, 0.12),  # per-IP floor, lower than the 0.2 citizen rate
        ):
            c = cls("t", "ua", **self.PROXY)
            self.assertEqual(len(c._pool._lanes), 6, cls.__name__)
            self.assertEqual(self._floor(c), floor, cls.__name__)

    def test_proxy_lanes_have_distinct_sessions_and_limiters(self):
        c = DiscogsClient("t", "ua", **self.PROXY)
        sessions = {id(l.session) for l in c._pool._lanes}
        limiters = {id(l.limiter) for l in c._pool._lanes}
        self.assertEqual(len(sessions), 6)
        self.assertEqual(len(limiters), 6)

    def test_proxy_profile_without_url_falls_back_to_single_lane(self):
        # RATE_LIMIT_PROFILE=proxy but no proxy_url: N lanes on one real IP
        # would be a ban vector, so the client must stay single-lane.
        c = DiscogsClient("t", "ua", rate_limit_profile="proxy", proxy_ip_count=6)
        self.assertEqual(len(c._pool._lanes), 1)
        self.assertEqual(self._floor(c), 1.05)


# ---------------------------------------------------------------------------
# Deezer's direct route
# ---------------------------------------------------------------------------


class DeezerDirectRouteTest(unittest.TestCase):
    """Deezer off the rotator, on the local IP.

    Deezer publishes 50 req/5s PER IP. Behind the sticky proxy each lane is a
    different IP, so the floor is per-lane and per-IP at once. Direct, every
    lane leaves by the SAME IP — so the lane count has to be carried in the
    floor, or N lanes at the per-IP floor is N times the published ceiling.
    """

    PROXY = dict(proxy_url="http://p:3128", rate_limit_profile="proxy",
                 proxy_ip_count=12)

    def _client(self, **kwargs) -> DeezerClient:
        client = DeezerClient("t", "ua", **kwargs)
        self.addCleanup(client.close)
        return client

    def _floors(self, client) -> set:
        return {lane.limiter.min_sleep for lane in client._pool.lanes}

    def test_direct_mode_takes_deezer_off_the_proxy(self):
        dz = self._client(direct=True, **self.PROXY)
        self.assertTrue(dz.direct)
        self.assertEqual(
            [lane.session.proxies for lane in dz._pool.lanes],
            [{}] * len(dz._pool.lanes),
        )

    def test_direct_mode_spreads_one_ip_budget_across_its_lanes(self):
        dz = self._client(direct=True, direct_lanes=4, **self.PROXY)
        self.assertEqual(len(dz._pool.lanes), 4)
        # 4 lanes x 0.5s apiece = one request every 0.125s against the single
        # exit IP: 8 req/s, just under Deezer's published 10.
        self.assertEqual(self._floors(dz), {0.5})

    def test_direct_lane_count_is_configurable(self):
        dz = self._client(direct=True, direct_lanes=2, **self.PROXY)
        self.assertEqual(len(dz._pool.lanes), 2)
        self.assertEqual(self._floors(dz), {0.25})

    def test_direct_mode_changes_nothing_without_a_proxy(self):
        # An install with no proxy was ALREADY leaving by the local IP: one
        # lane at the citizen floor. "Take Deezer off the proxy" has nothing
        # to do there, and widening it to a pool would be a retune of an
        # install that never had the problem.
        dz = self._client(direct=True)
        self.assertFalse(dz.direct)
        self.assertEqual(len(dz._pool.lanes), 1)
        self.assertEqual(self._floors(dz), {0.2})

    def test_proxy_mode_is_untouched_when_direct_is_off(self):
        dz = self._client(**self.PROXY)
        self.assertFalse(dz.direct)
        self.assertEqual(len(dz._pool.lanes), 12)
        self.assertEqual(self._floors(dz), {0.12})

    def test_a_configured_direct_floor_is_a_per_ip_rate(self):
        # The knob an operator can reason about is Deezer's published per-IP
        # ceiling, not a per-lane spacing they must multiply out by hand --
        # and an error in that direction is the ban itself.
        dz = self._client(direct=True, direct_lanes=4, **self.PROXY)
        dz.set_rate_floor(0.1)          # 10 req/s against the one IP
        self.assertEqual(self._floors(dz), {0.4})

    def test_clearing_the_floor_reverts_to_the_compiled_direct_value(self):
        dz = self._client(direct=True, direct_lanes=4, **self.PROXY)
        dz.set_rate_floor(0.1)
        dz.set_rate_floor(None)
        self.assertEqual(self._floors(dz), {0.5})

    def test_a_proxied_floor_stays_per_lane(self):
        dz = self._client(**self.PROXY)
        dz.set_rate_floor(0.1)
        self.assertEqual(self._floors(dz), {0.1})


# ---------------------------------------------------------------------------
# Header application across lanes
# ---------------------------------------------------------------------------


class LaneHeaderTest(unittest.TestCase):
    def test_auth_applied_to_every_lane(self):
        c = DiscogsClient(
            "tok", "ua", proxy_url="http://p:3128",
            rate_limit_profile="proxy", proxy_ip_count=4,
        )
        for lane in c._pool._lanes:
            self.assertEqual(
                lane.session.headers["Authorization"], "Discogs token=tok"
            )

    def test_mb_keepalive_off_direct_on_proxied(self):
        direct = MusicBrainzClient("t", "ua")._pool._lanes[0]
        self.assertEqual(direct.session.headers.get("Connection"), "close")
        proxied = MusicBrainzClient(
            "t", "ua", proxy_url="http://p:3128",
        )._pool._lanes[0]
        self.assertNotEqual(proxied.session.headers.get("Connection"), "close")


# ---------------------------------------------------------------------------
# get_json over the lane pool
# ---------------------------------------------------------------------------


class GetJsonLaneTest(unittest.TestCase):
    def _client(self, lane_count=2):
        return BaseClient(
            user_agent="ua",
            rate_limiter_factory=_zero_limiter,
            lane_count=lane_count,
        )

    def _stub_all(self, client, resp):
        for lane in client._pool._lanes:
            lane.session.get = lambda *a, **k: resp

    def test_success_returns_json_and_frees_lane(self):
        c = self._client()
        self._stub_all(c, FakeResp(200, {"v": 1}))
        self.assertEqual(c.get_json("https://h/a"), {"v": 1})
        self.assertEqual(c.get_json("https://h/b"), {"v": 1})  # lane was returned
        self.assertEqual(c._pool._free.qsize(), 2)

    def test_http_error_returns_none_and_frees_lane(self):
        c = self._client()
        self._stub_all(c, FakeResp(500, "boom"))
        self.assertIsNone(c.get_json("https://h/c"))
        self.assertEqual(c._pool._free.qsize(), 2)

    def test_rate_limit_header_updates_the_borrowed_lanes_limiter(self):
        c = self._client(lane_count=1)
        c._pool._lanes[0].session.get = lambda *a, **k: FakeResp(
            200, {"v": 1}, headers={"X-RL": "5"}
        )
        c.get_json("https://h/d", rate_limit_header="X-RL")
        self.assertEqual(c._pool._lanes[0].limiter._remaining, 5)

    def test_waiting_for_a_lane_is_bounded_rather_than_forever(self):
        """LanePool.borrow blocks for ever by default, and its own docstring
        says why that is wrong here. Lanes cannot leak, so what this bounds is
        a PILE-UP: one lane, a throttled holder sleeping up to MAX_RETRY_AFTER,
        and callers queueing behind it with nothing capping the queue.
        """
        c = self._client(lane_count=1)
        c._lane_wait = 0.05
        held = threading.Event()
        release = threading.Event()

        def _hog():
            with c._pool.borrow():
                held.set()
                release.wait(5)

        t = threading.Thread(target=_hog, daemon=True)
        t.start()
        self.assertTrue(held.wait(5))
        try:
            started = time.monotonic()
            # get_json collapses every failure to None...
            self.assertIsNone(c.get_json("https://h/wedged"))
            # ...and the strict route calls it what it is: we never asked.
            with self.assertRaises(SourceUnavailable):
                c.get_json_strict("https://h/wedged")
            self.assertLess(time.monotonic() - started, 4)
        finally:
            release.set()
            t.join(5)
        # The hog put its lane back; the client is still usable.
        self._stub_all(c, FakeResp(200, {"v": 1}))
        self.assertEqual(c.get_json("https://h/after"), {"v": 1})

    def test_the_default_wait_cannot_trip_on_a_legitimate_throttle(self):
        # A 429 holds its lane for up to MAX_RETRY_AFTER while it sleeps off
        # the Retry-After. If the cap sat below that, a throttle the client is
        # correctly waiting out would start failing every other caller.
        self.assertGreater(DEFAULT_LANE_WAIT, MAX_RETRY_AFTER)


# ---------------------------------------------------------------------------
# Exit-IP probe + self-check
# ---------------------------------------------------------------------------


class ParseExitIpTest(unittest.TestCase):
    def test_json_ip_key(self):
        self.assertEqual(_parse_exit_ip('{"ip": "1.2.3.4"}'), "1.2.3.4")

    def test_json_origin_key(self):
        self.assertEqual(_parse_exit_ip('{"origin": "5.6.7.8"}'), "5.6.7.8")

    def test_plain_text(self):
        self.assertEqual(_parse_exit_ip("9.9.9.9\n"), "9.9.9.9")

    def test_empty(self):
        self.assertIsNone(_parse_exit_ip(""))


class ProbeExitIpsTest(unittest.TestCase):
    def test_returns_one_result_per_connection(self):
        with patch(
            "requests.Session.get",
            return_value=FakeResp(200, '{"ip": "203.0.113.5"}'),
        ):
            results = probe_exit_ips("http://p:3128", 4, echo_url="https://e", timeout=2)
        self.assertEqual(results, ["203.0.113.5"] * 4)

    def test_failure_yields_none(self):
        import requests

        with patch(
            "requests.Session.get",
            side_effect=requests.RequestException("nope"),
        ):
            results = probe_exit_ips("http://p:3128", 3, echo_url="https://e", timeout=2)
        self.assertEqual(results, [None, None, None])


class VerifyProxyLanesTest(unittest.TestCase):
    def test_enough_distinct_ips_logs_ok(self):
        with patch("sync.probe_exit_ips", return_value=["1", "2", "3"]):
            with self.assertLogs("sync", level="INFO") as cm:
                sync._verify_proxy_lanes("http://p", 3)
        self.assertTrue(any("OK" in m for m in cm.output))
        self.assertFalse(any("WARNING" in m for m in cm.output))

    def test_fewer_ips_than_lanes_warns(self):
        with patch("sync.probe_exit_ips", return_value=["1", "1", "2"]):
            with self.assertLogs("sync", level="WARNING") as cm:
                sync._verify_proxy_lanes("http://p", 3)
        joined = "\n".join(cm.output)
        self.assertIn("SHARE IPs", joined)
        self.assertIn("Lower PROXY_IP_COUNT to 2", joined)

    def test_no_ip_readable_warns(self):
        with patch("sync.probe_exit_ips", return_value=[None, None, None]):
            with self.assertLogs("sync", level="WARNING") as cm:
                sync._verify_proxy_lanes("http://p", 3)
        self.assertIn("could not read any exit IP", "\n".join(cm.output))


class SourceRegistryProxyGuardTest(unittest.TestCase):
    def test_proxy_profile_without_url_warns_and_single_lanes(self):
        with self.assertLogs("sync", level="WARNING") as cm:
            reg = sync.SourceRegistry(
                discogs_token="", mb_token="", deezer_token="",
                user_agent="ua", mb_user_agent="mb",
                priority_str="discogs,musicbrainz,deezer",
                rate_limit_profile="proxy", proxy_ip_count=6,
            )
        try:
            self.assertIn("PROXY_URL is unset", "\n".join(cm.output))
            self.assertTrue(
                all(len(c._pool._lanes) == 1
                    for c in (reg.discogs, reg.musicbrainz, reg.deezer))
            )
        finally:
            reg.close()


class RateFloorTest(unittest.TestCase):
    """The per-source rate floor is settable at runtime.

    The floors are shared with co-tenants — other stacks route through the
    same proxy and draw on the same per-IP budget — so the right value is
    not knowable from inside Seekr and has to be tunable against a live
    run. A restart is not an acceptable way to apply one: it kills any
    scan in flight and discards its whole signature pass.
    """

    def test_set_min_sleep_changes_pacing(self):
        # Three back-to-back acquires at a 0.05 floor must cost >= 0.10, not
        # >= 0.05: the floor is a gap between calls, so the first goes at
        # once and the next two are each spaced by it. The looser bound would
        # still pass if the new floor were applied once and then lost.
        # time.sleep never returns early, so the sum is a hard lower bound.
        limiter = RateLimiter(min_sleep=0.0, max_sleep=0.0)
        limiter.acquire()
        limiter.set_min_sleep(0.05)
        started = time.monotonic()
        limiter.acquire()
        limiter.acquire()
        limiter.acquire()
        self.assertGreaterEqual(time.monotonic() - started, 0.1)

    def test_a_busy_lane_makes_one_call_per_max_of_floor_and_response(self):
        # A lane is held for the whole request (acquire, then the GET). With
        # the floor slept from NOW, a lane whose responses take as long as
        # the floor ran at HALF the floor's rate: one call per floor + r.
        # Measured 2026-10-03: Discogs listing pages take 3-17 s against a
        # 1 s floor. Here floor = r = 0.2 s: 8 calls cost ~1.6 s, not the
        # ~3.2 s the old rule took; the upper bound sits between the two.
        limiter = RateLimiter(min_sleep=0.2, max_sleep=0.2)
        started = time.monotonic()
        for _ in range(8):
            limiter.acquire()
            time.sleep(0.2)  # the response, with the lane still held
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 1.6)
        self.assertLess(elapsed, 2.8)

    def test_min_sleep_is_readable(self):
        limiter = RateLimiter(min_sleep=0.2, max_sleep=1.0)
        self.assertAlmostEqual(limiter.min_sleep, 0.2)
        limiter.set_min_sleep(0.35)
        self.assertAlmostEqual(limiter.min_sleep, 0.35)

    def test_set_rate_floor_reaches_every_lane(self):
        client = BaseClient(
            user_agent="ua", rate_limiter_factory=_zero_limiter, lane_count=3,
        )
        try:
            client.set_rate_floor(0.25)
            self.assertEqual(
                [lane.limiter.min_sleep for lane in client._pool.lanes],
                [0.25, 0.25, 0.25],
            )
        finally:
            client.close()

    def test_clearing_a_floor_restores_the_compiled_default(self):
        # Blanking the field on the settings page means "revert to the
        # built-in", and the page reports it reverted. If clearing only
        # stopped pushing the override, the client would keep running the
        # cleared value until a restart -- the page would be lying, and the
        # restart is the thing this whole knob exists to avoid.
        client = BaseClient(
            user_agent="ua",
            rate_limiter_factory=lambda: RateLimiter(
                min_sleep=0.2, max_sleep=1.0,
            ),
            lane_count=2,
        )
        try:
            client.set_rate_floor(0.75)
            self.assertEqual(
                {lane.limiter.min_sleep for lane in client._pool.lanes}, {0.75},
            )
            client.set_rate_floor(None)
            self.assertEqual(
                {lane.limiter.min_sleep for lane in client._pool.lanes}, {0.2},
            )
        finally:
            client.close()

    def test_set_rate_floor_reaches_a_lane_that_is_in_flight(self):
        # The operator saves a new floor WHILE a scan is running, which is the
        # only time it matters. A borrowed lane is not in the free queue, and
        # it is by definition the busiest one — updating only the idle lanes
        # would leave the offending lane at the old rate.
        client = BaseClient(
            user_agent="ua", rate_limiter_factory=_zero_limiter, lane_count=2,
        )
        try:
            with client._pool.borrow() as busy:
                client.set_rate_floor(0.5)
                self.assertAlmostEqual(busy.limiter.min_sleep, 0.5)
        finally:
            client.close()


# ---------------------------------------------------------------------------
# Cancellation: abandoned work stops instead of riding out its retries
# ---------------------------------------------------------------------------


class _Token:
    def __init__(self, cancelled=False):
        self.cancelled = cancelled


class _CountingSession:
    def __init__(self):
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        return FakeResp(200)

    def close(self):
        pass


class _Always502(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        body = b'{"message": "Discogs is unavailable right now."}'
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class CancellationTest(unittest.TestCase):
    def test_without_a_scope_the_retry_is_plain_retry(self):
        retry = default_retry()
        self.assertIsInstance(retry, CancellableRetry)
        nxt = retry.increment("GET", "/x", error=OSError("boom"))
        self.assertEqual(nxt.total, retry.total - 1)
        self.assertIs(type(nxt), CancellableRetry)

    def test_a_cancelled_scope_stops_retrying(self):
        with cancel_scope(_Token(cancelled=True)):
            with self.assertRaises(MaxRetryError) as caught:
                default_retry().increment("GET", "/x", error=OSError("boom"))
        self.assertIsInstance(caught.exception.reason, RequestCancelled)

    def test_cancelling_wakes_a_long_backoff(self):
        # default_retry's backoff reaches 64 s; an abandoned request must not
        # sit it out holding the lane.
        token = _Token()
        retry = default_retry().new(backoff_factor=10.0)
        for _ in range(3):
            retry = retry.increment("GET", "/x", error=OSError("boom"))
        threading.Timer(0.2, lambda: setattr(token, "cancelled", True)).start()
        started = time.monotonic()
        with cancel_scope(token):
            with self.assertRaises(MaxRetryError):
                retry.sleep()
        self.assertLess(time.monotonic() - started, 1.5)

    def test_the_scope_is_per_thread_and_restored(self):
        token = _Token(cancelled=True)
        seen = []
        with cancel_scope(token):
            t = threading.Thread(target=lambda: seen.append(cancelled()))
            t.start()
            t.join()
            self.assertTrue(cancelled())
        self.assertFalse(cancelled())
        self.assertEqual(seen, [False])

    def test_a_cancelled_caller_sends_no_request(self):
        session = _CountingSession()
        client = BaseClient(user_agent="ua", rate_limiter_factory=_zero_limiter)
        client._pool._lanes[0].session = session
        with cancel_scope(_Token(cancelled=True)):
            self.assertIsNone(client.get_json("http://example.invalid/x"))
        self.assertEqual(session.calls, 0)
        self.assertIsNotNone(client.get_json("http://example.invalid/x"))
        self.assertEqual(session.calls, 1)

    def test_a_cancelled_caller_does_not_wait_out_the_limiter(self):
        # Work abandoned while it queued for a lane gives the lane back at
        # once, rather than sleeping the floor for a request it will not send.
        client = BaseClient(
            user_agent="ua",
            rate_limiter_factory=lambda: RateLimiter(min_sleep=5.0, max_sleep=5.0),
        )
        client._pool._lanes[0].session = _CountingSession()
        client.get_json("http://example.invalid/x")  # next call due in 5 s
        started = time.monotonic()
        with cancel_scope(_Token(cancelled=True)):
            self.assertIsNone(client.get_json("http://example.invalid/x"))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_429_reaches_the_client_instead_of_urllib3(self):
        # MEASURED 2026-10-03: Discogs answered 429 + Retry-After 392 on most
        # proxy exits. urllib3 retried that itself -- 392 s a time, uncapped,
        # up to 8 times, lane held -- all 13 lanes stalled, and the 429 never
        # reached BaseClient, so the run's telemetry read "0 429s".
        class _ThrottleOnce(BaseHTTPRequestHandler):
            hits = 0

            def do_GET(self):
                type(self).hits += 1
                if type(self).hits == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ThrottleOnce)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        client = BaseClient(user_agent="ua", rate_limiter_factory=_zero_limiter)
        try:
            body = client.get_json(f"http://127.0.0.1:{srv.server_address[1]}/x")
        finally:
            srv.shutdown()
            client.close()
        self.assertEqual(body, {"ok": True})
        self.assertEqual(client.rate_limit_hits, 1)  # seen, logged, counted
        self.assertEqual(_ThrottleOnce.hits, 2)      # one retry, not urllib3's

    def test_a_retry_after_urllib3_still_honours_is_capped(self):
        from urllib3.response import HTTPResponse
        resp = HTTPResponse(body=b"", status=503, headers={"Retry-After": "9999"},
                            preload_content=False)
        retry = default_retry().increment("GET", "/x", response=resp)
        # On a thread, so a regression fails the test instead of sleeping
        # 9999 s inside it.
        done = threading.Event()

        def nap():
            retry.sleep(resp)
            done.set()

        with patch("sources._lanes.MAX_RETRY_AFTER", 0.3):
            threading.Thread(target=nap, daemon=True).start()
            self.assertTrue(done.wait(1.5), "Retry-After was not capped")

    def test_an_abandoned_request_stops_hitting_a_failing_server(self):
        # Real HTTP, real urllib3 retries: a server answering 502 forever is
        # retried with backoff (0.5, 1, 2, 4 ... s). Before cancellation
        # existed an abandoned worker went on doing that for minutes.
        _Always502.hits = 0
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Always502)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/x"
        client = BaseClient(user_agent="ua", rate_limiter_factory=_zero_limiter)
        token = _Token()
        done = threading.Event()

        def worker():
            with cancel_scope(token):
                client.get_json(url)
            done.set()

        try:
            threading.Thread(target=worker, daemon=True).start()
            time.sleep(1.0)  # into the backoff ladder
            self.assertGreaterEqual(_Always502.hits, 2)
            token.cancelled = True
            self.assertTrue(done.wait(1.5), "worker kept retrying")
            settled = _Always502.hits
            time.sleep(1.0)
            self.assertEqual(_Always502.hits, settled)
        finally:
            srv.shutdown()
            client.close()


def _resp(status, retry_after):
    from urllib3.response import HTTPResponse
    return HTTPResponse(body=b"", status=status, headers={"Retry-After": retry_after},
                        preload_content=False)


class SharedRetryAfterRuleTest(unittest.TestCase):
    """Both retry policies share CappedRetry, so the 429 rule and the
    Retry-After ceiling cannot drift apart again: f6ec83cc fixed them in
    CancellableRetry only, and the forwarder's bounded_retry() kept sleeping a
    429's Retry-After uncapped, lane held, unseen by its own 429 handling."""

    POLICIES = {
        "default_retry": default_retry,
        "bounded_retry": lambda: bounded_retry(total=4, status=2),
    }

    def test_both_policies_are_capped_retries(self):
        for name, make in self.POLICIES.items():
            with self.subTest(policy=name):
                self.assertIsInstance(make(), CappedRetry)

    def test_neither_policy_retries_a_429_itself(self):
        for name, make in self.POLICIES.items():
            with self.subTest(policy=name):
                self.assertFalse(make().is_retry("GET", 429, has_retry_after=True))

    def test_both_still_honour_retry_after_on_503(self):
        for name, make in self.POLICIES.items():
            with self.subTest(policy=name):
                self.assertTrue(make().is_retry("GET", 503, has_retry_after=True))

    def test_bounded_retry_caps_retry_after_at_backoff_max(self):
        # A client is waiting on the forwarder (9 s, 25 s for patient ones):
        # a header sleep past backoff_max outlives its patience.
        retry = bounded_retry(total=4, status=2, backoff_max=8.0)
        resp = _resp(503, "9999")
        retry = retry.increment("GET", "/x", response=resp)
        with patch("sources._lanes.time.sleep") as sleep:
            retry.sleep(resp)
        self.assertEqual(sleep.call_args.args[0], 8.0)

    def test_the_cap_survives_urllib3_rebuilding_the_policy(self):
        # urllib3 builds a fresh Retry via new() on every increment.
        retry = bounded_retry(total=4, status=3, backoff_max=2.0)
        resp = _resp(503, "9999")
        for _ in range(3):
            retry = retry.increment("GET", "/x", response=resp)
        self.assertIsInstance(retry, CappedRetry)
        with patch("sources._lanes.time.sleep") as sleep:
            retry.sleep(resp)
        self.assertEqual(sleep.call_args.args[0], 2.0)

    def test_a_short_retry_after_is_slept_as_given(self):
        retry = bounded_retry(total=4, status=2, backoff_max=8.0)
        resp = _resp(503, "3")
        retry = retry.increment("GET", "/x", response=resp)
        with patch("sources._lanes.time.sleep") as sleep:
            retry.sleep(resp)
        self.assertEqual(sleep.call_args.args[0], 3.0)

    def test_retry_after_zero_falls_back_to_backoff(self):
        # musicbrainz.org's load-shedding 503s carry `retry-after: 0`.
        retry = bounded_retry(total=4, status=2, backoff_factor=0.5, backoff_max=8.0)
        resp = _resp(503, "0")
        retry = retry.increment("GET", "/x", response=resp).increment("GET", "/x", response=resp)
        with patch("sources._lanes.time.sleep") as sleep:
            retry.sleep(resp)
        self.assertEqual(sleep.call_args.args[0], retry.get_backoff_time())
        self.assertGreater(sleep.call_args.args[0], 0)


if __name__ == "__main__":
    unittest.main()
