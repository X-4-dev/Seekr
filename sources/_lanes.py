"""
sources/_lanes.py - rate limiting, lane construction and the connection pool.

Split out of sources/__init__.py so the MusicBrainz forwarder can reuse this
model without importing Seekr. sources/__init__.py imports and re-exports every
public name here, so existing importers are unaffected.

Nothing in this module may import from sources/__init__.py or any other Seekr
module: its whole purpose is to be importable on its own, and the forwarder's
container image copies only this file plus the package marker.

Rate limiter design:
  - Lock protects ONLY the counter read/write, never the HTTP call itself.
  - Sleep happens outside the lock so concurrent threads can serialize their
    sleeps independently rather than blocking each other.

Lane model:
  - A lane is a persistent connection (pool_maxsize=1) with its own
    RateLimiter. Behind a connection-bound sticky proxy each lane pins to one
    exit IP for its lifetime, so throttling a lane caps that IP regardless of
    concurrency.
  - LanePool.borrow() caps in-flight requests at the lane count and guarantees
    a lane's single connection is never used concurrently.

build_session() carries the retry and pooling policy every lane depends on. It
lives here, not in the forwarder, so there is exactly one copy of it.
"""

from __future__ import annotations

import queue
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError
from urllib3.util.retry import Retry

# Ceiling on how long a 429's Retry-After can make us sleep. The sleep holds
# the lane (and the borrowing thread) for its whole duration, so an absurd or
# hostile header value must not be able to park a lane for hours.
MAX_RETRY_AFTER = 300


class RateLimiter:
    """
    Adaptive rate limiter that respects server-provided remaining-call hints.

    `acquire()` blocks the caller for the right amount of time before returning,
    but does NOT hold the lock during the sleep — only during counter reads.
    """

    def __init__(
        self,
        *,
        min_sleep: float,
        max_sleep: float,
        window_seconds: int = 60,
        headroom: int = 10,
    ):
        self._lock = threading.Lock()
        self._min_sleep = min_sleep
        self._max_sleep = max_sleep
        self._window_seconds = window_seconds
        self._headroom = headroom
        self._remaining: Optional[int] = None  # None = no info yet
        # When `_remaining` was last read off a response. A remaining-calls
        # count describes ONE window; once that window has passed it says
        # nothing, and a response without the header (another host behind
        # the same client, a timeout) never replaces it. Kept, a stale 0
        # made every later call sleep a full backoff -- ListenBrainz's labs
        # host sends no X-RateLimit headers, so one exhausted window on the
        # main host would have stalled every labs call on that lane.
        # None = never stamped (set directly), which never expires.
        self._remaining_at: Optional[float] = None
        self._next_call_at = 0.0

    @property
    def min_sleep(self) -> float:
        """The current floor, in seconds between calls."""
        with self._lock:
            return self._min_sleep

    def set_min_sleep(self, seconds: float) -> None:
        """Re-floor this limiter, in seconds between calls.

        Exists so an operator can retune a source against a RUNNING scan.
        The per-IP budget these floors spend is shared with whatever else
        routes through the same proxy, so the correct value is not knowable
        from inside this process; and applying one by restart is not an
        option, because a restart kills an in-flight scan and discards the
        signature pass it had accumulated.

        Takes effect on the next acquire(): the already-scheduled
        `_next_call_at` is left alone, so a change can never pull a call
        EARLIER than the previous floor had already promised.
        """
        with self._lock:
            self._min_sleep = max(0.0, float(seconds))

    def acquire(self) -> None:
        """Block until it's safe to make a request, then return."""
        with self._lock:
            now = time.monotonic()
            if (self._remaining_at is not None
                    and now - self._remaining_at > self._window_seconds):
                self._remaining = None
                self._remaining_at = None

            if self._remaining is not None and self._remaining <= 0:
                backoff = self._window_seconds + 5
            elif self._remaining is not None and self._remaining < self._headroom:
                # Linearly scale sleep as we approach the limit
                scale = 1 - (self._remaining / self._headroom)
                backoff = max(self._min_sleep, self._max_sleep * scale)
            else:
                backoff = None

            # The floor is a minimum GAP between call starts, not a sleep in
            # front of every call. A lane is held for the whole request, so
            # sleeping the floor from NOW made a busy lane send one call per
            # floor + response time -- with Discogs' multi-second listing
            # pages, under half the rate the floor allows. Header pressure
            # still sleeps from now: it says the server's window is nearly
            # spent, however long ago the last call went.
            if backoff is None:
                wake_at = max(now, self._next_call_at)
            else:
                wake_at = max(now + backoff, self._next_call_at)
            self._next_call_at = wake_at + self._min_sleep
            wait = wake_at - now

        if wait > 0:
            time.sleep(wait)

    def update_from_headers(
        self,
        remaining_header: Optional[str],
    ) -> None:
        if remaining_header is None:
            return
        try:
            value = int(remaining_header)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._remaining = value
            self._remaining_at = time.monotonic()


@dataclass(slots=True)
class Lane:
    """One persistent connection plus its own rate limiter. Behind a
    connection-bound sticky proxy a lane pins to a single exit IP for its
    lifetime, so pacing the lane paces that IP."""

    session: requests.Session
    limiter: RateLimiter


class LanePool:
    """A fixed set of lanes, checked out one request at a time.

    borrow() hands out a free lane and blocks when all are busy, so in-flight
    requests never exceed the lane count and a lane's single connection is
    never used concurrently (which would spawn an ephemeral connection on a
    different IP and break per-IP accounting).
    """

    def __init__(self, lanes: list[Lane]):
        self._lanes = lanes
        self._free: "queue.Queue[Lane]" = queue.Queue()
        for lane in lanes:
            self._free.put(lane)

    @property
    def lanes(self) -> list[Lane]:
        """Every lane, borrowed or free.

        The free QUEUE is not the set of lanes — a borrowed lane has been
        taken out of it. Anything that must reach all of them (close(), and
        re-flooring their limiters) reads this, or it would silently skip
        whichever lanes are busiest at the time.
        """
        return list(self._lanes)

    @contextmanager
    def borrow(self, timeout: Optional[float] = None) -> Iterator[Lane]:
        """Check out a lane. With `timeout`, raise TimeoutError rather than
        wait longer than that for one to come free.

        The default (block forever) is right for Seekr's background sync. A
        service with a client waiting on the socket must pass a timeout: if
        every lane is held by a stalled request, an unbounded wait here hangs
        the client with it.
        """
        try:
            lane = self._free.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"no lane free within {timeout}s") from None
        try:
            yield lane
        finally:
            self._free.put(lane)

    def close(self) -> None:
        for lane in self.lanes:
            lane.session.close()


_scope = threading.local()


def cancelled() -> bool:
    """Whether the calling thread's work has been abandoned (cancel_scope)."""
    token = getattr(_scope, "token", None)
    return token is not None and bool(getattr(token, "cancelled", False))


@contextmanager
def cancel_scope(token) -> Iterator[None]:
    """Run the block with `token` -- anything with a `cancelled` attribute --
    as this thread's cancellation token.

    Once the token reads cancelled, BaseClient skips any GET it has not yet
    sent and CancellableRetry stops retrying, so a worker fetching for a
    consumer that has gone away stops within a fraction of a second instead
    of riding out the whole retry budget (minutes, under default_retry) on
    a lane other work is waiting for. A request already on the wire still
    runs to its answer: nothing here can interrupt a socket read.
    """
    previous = getattr(_scope, "token", None)
    _scope.token = token
    try:
        yield
    finally:
        _scope.token = previous


class RequestCancelled(Exception):
    """The caller abandoned this request (see cancel_scope)."""


class CappedRetry(Retry):
    """The Retry-After rules EVERY retry policy here shares.

    Both default_retry() (Seekr's sync) and bounded_retry() (the forwarder)
    build on this, so the two rules below cannot drift apart again: f6ec83cc
    put them in CancellableRetry only, and the forwarder's plain-Retry policy
    went on sleeping a 429's Retry-After uncapped.
    """

    # 429 is NOT retried by urllib3. urllib3 retries any status in this set
    # that carries Retry-After, sleeping it out uncapped with the lane held,
    # up to `total` times -- and the 429 never reaches the caller's own
    # throttle handling (BaseClient clamps, retries once, logs and counts;
    # the forwarder counts mbf_rate_limit_hits). MEASURED 2026-10-03: Discogs
    # answered 429 + Retry-After 392 on most proxy exits; all 13 lanes slept
    # in here, the durations run stalled with 1,933 albums queued, and the
    # telemetry read "0 429s".
    RETRY_AFTER_STATUS_CODES = frozenset({413, 503})

    def retry_after_cap(self) -> float:
        """Longest a server's Retry-After may make one retry wait."""
        # Same ceiling BaseClient puts on a 429's Retry-After: a server's
        # header must not be able to park a lane for longer.
        return MAX_RETRY_AFTER

    def sleep_seconds(self, response=None) -> float:
        """What urllib3 would sleep before the next retry, capped."""
        seconds = None
        if self.respect_retry_after_header and response:
            seconds = self.get_retry_after(response)
        if not seconds:
            seconds = self.get_backoff_time()
        return max(0.0, min(seconds, self.retry_after_cap()))

    def sleep(self, response=None):
        seconds = self.sleep_seconds(response)
        if seconds > 0:
            time.sleep(seconds)


class _WallBoundedRetry(CappedRetry):
    """bounded_retry()'s policy: a client is waiting, so no single sleep --
    backoff OR a server's Retry-After -- may exceed backoff_max. backoff_max
    is a urllib3 field, so it survives the copy urllib3 makes per retry."""

    def retry_after_cap(self) -> float:
        return min(MAX_RETRY_AFTER, self.backoff_max)


class CancellableRetry(CappedRetry):
    """Retry that gives up as soon as the calling thread's work is cancelled.

    Checked before each retry and throughout each backoff sleep -- the sleep
    is sliced, because a backoff can be 64 s. Without a cancel_scope it is
    exactly CappedRetry.
    """

    _SLICE = 0.25

    def _stop(self, url=None, pool=None):
        raise MaxRetryError(pool, url or "", RequestCancelled("abandoned"))

    def increment(self, method=None, url=None, *args, **kwargs):
        if cancelled():
            self._stop(url, kwargs.get("_pool"))
        return super().increment(method, url, *args, **kwargs)

    def sleep(self, response=None):
        deadline = time.monotonic() + self.sleep_seconds(response)
        while True:
            if cancelled():
                self._stop()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, self._SLICE))


def default_retry() -> Retry:
    """Seekr's sync retry policy: patient, because nothing is waiting on it.

    total=8 with backoff_factor=0.5 permits ~128s of cumulative backoff
    (0.5+1+2+4+8+16+32+64). That is correct for a background sync and WRONG for
    anything serving an interactive client -- see bounded_retry().
    """
    return CancellableRetry(
        # total caps ALL retry types combined (connect + read + status).
        # Keep it high enough that a flurry of mixed failures doesn't
        # exhaust the budget before legitimate retries can succeed.
        total=8,
        connect=5,
        read=3,
        # 0.5 * 2^n backoff: ~0.5, 1, 2, 4, 8s between attempts.
        # Lower than the urllib3 default because for our workload most
        # retries are recovering from individual stuck calls rather than
        # backing off from server overload — the 429 path handles
        # genuine rate-limit cases separately.
        backoff_factor=0.5,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
        # Don't raise on retryable status codes — let our handler decide.
        raise_on_status=False,
    )


def bounded_retry(
    *,
    total: int,
    status: int,
    backoff_factor: float = 0.5,
    backoff_max: float = 8.0,
    read: Optional[int] = None,
) -> Retry:
    """A retry policy bounded in WALL TIME, for a service with a client waiting.

    `read` defaults to `total`. Pass 0 when the caller retries read timeouts
    itself: urllib3 reuses the timeout fixed at call time, so its read retries
    cannot fit a shrinking deadline.

    Same shape as default_retry(), but `status` caps retries on 5xx separately
    from connect/read. That distinction is the point: a dropped connection is
    cheap to retry and worth several attempts, whereas a server answering 503
    quickly will keep answering 503, and each attempt costs the caller its full
    backoff. Under default_retry() a persistent 503 holds the caller for ~128s;
    the caller has usually given up and retried by then, which multiplies the
    load rather than waiting it out.

    backoff_max clamps any single sleep -- a server's Retry-After included
    (_WallBoundedRetry) -- so the budget cannot be dominated by one long tail.
    A 429 is not retried here at all: it goes back to the caller (CappedRetry).
    """
    return _WallBoundedRetry(
        total=total,
        connect=total,
        read=total if read is None else read,
        status=status,
        backoff_factor=backoff_factor,
        backoff_max=backoff_max,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
        raise_on_status=False,
    )


class _SocketOptionsAdapter(HTTPAdapter):
    """HTTPAdapter that applies socket options to direct AND proxied pools.

    requests has no public knob for this. The proxied path builds its own
    manager in proxy_manager_for(), so both hooks must carry the options.
    """

    def __init__(self, socket_options: list, **kwargs):
        # Set before super().__init__, which calls init_poolmanager().
        self._socket_options = socket_options
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["socket_options"] = self._socket_options
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        proxy_kwargs["socket_options"] = self._socket_options
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def build_session(
    *,
    user_agent: str,
    proxy_url: Optional[str],
    disable_keepalive: bool,
    default_headers: Optional[dict],
    retry: Optional[Retry] = None,
    socket_options: Optional[list] = None,
) -> requests.Session:
    """Build one lane's session, with the retry budget and pooling guards.

    Was BaseClient._build_session. Moved here so the forwarder gets exactly this
    policy rather than a second, drifting copy of it.

    `retry` defaults to Seekr's sync policy (default_retry). Pass bounded_retry()
    when a client is waiting on the response.
    """
    session = requests.Session()
    retry = retry if retry is not None else default_retry()
    # One connection per lane: a lane pins to a single exit IP, so its pool
    # holds exactly one connection. pool_block=True makes any accidental
    # concurrent reuse wait rather than open an ephemeral second connection
    # (which would draw a different IP and break per-IP accounting) — the
    # LanePool checkout already guarantees one-at-a-time use, so this is a
    # belt-and-suspenders guard. Each source talks to a single API host, so
    # one cached pool (pool_connections=1) is sufficient.
    #
    # socket_options (default None: unchanged) is for callers that need the
    # kernel to detect a silently-dead path, e.g. TCP keepalive.
    pool_kwargs = dict(
        max_retries=retry,
        pool_connections=1,
        pool_maxsize=1,
        pool_block=True,
    )
    adapter = (
        _SocketOptionsAdapter(socket_options, **pool_kwargs)
        if socket_options is not None
        else HTTPAdapter(**pool_kwargs)
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers["User-Agent"] = user_agent
    session.headers["Accept"] = "application/json"
    if default_headers:
        session.headers.update(default_headers)

    if disable_keepalive:
        # Force a fresh TCP/TLS connection for every request. Useful
        # for servers (MusicBrainz, notably) that aggressively close
        # pooled connections under load, causing intermittent
        # SSLError(WRONG_VERSION_NUMBER) when urllib3 sends on a
        # half-closed socket. Costs one TLS handshake per request,
        # but at MB's 1 req/sec limit that's negligible overhead.
        session.headers["Connection"] = "close"

    if proxy_url:
        # Single URL applies to both schemes. Upstream rotator handles
        # IP cycling; we just forward.
        session.proxies = {"http": proxy_url, "https": proxy_url}
    return session
