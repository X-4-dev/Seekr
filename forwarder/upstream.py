"""forwarder/upstream.py - the metered path to musicbrainz.org.

Two limiters, doing different jobs:

  * per-lane (a GlobalLimiter at 1 req/s, one per lane) protects MusicBrainz's
    PER-IP budget; each lane pins to one exit IP behind the connection-bound
    proxy.
  * GlobalLimiter protects the AGGREGATE, across every client. It is not
    redundant: the proxy pool is shared with Seekr's Discogs and Deezer clients,
    which this process cannot see.

The escape path (the mirror's own IP, used when the queue wait is exceeded) sits
OUTSIDE the global ceiling on purpose -- it is a different source IP with its own
1 req/s budget -- and therefore carries its own limiter.
"""

from __future__ import annotations

import logging
import math
import socket
import sys
import threading
import time
import traceback
from typing import Callable, Optional, Tuple

import requests
from urllib3 import exceptions as urllib3_exceptions
from urllib3.connection import HTTPConnection

from forwarder.config import Config
from forwarder.metrics import Metrics
from sources._lanes import Lane, LanePool, bounded_retry, build_session

log = logging.getLogger(__name__)

# Timeouts are config (MBF_CONNECT_TIMEOUT / MBF_READ_TIMEOUT, and
# MBF_REQUEST_TIMEOUT for the whole body). They are bounded by the CLIENT's
# patience, not by what the proxy can manage: beets abandons a request after
# 10s, so a response that arrives later is work nobody wanted.
#
# NO WAIT IN THIS MODULE MAY BE UNBOUNDED. Each one here -- lane checkout, the
# escape lock, the body read -- used to be able to block forever, and a thread
# blocked here leaves its client waiting on a silent socket.

# MB's floor is 1 req/s per source IP and each lane pins to one IP, so pacing
# the lane paces the IP.
#
# NOT Seekr's RateLimiter, deliberately. That one sleeps min_sleep on EVERY
# acquire, idle or not -- fine for a background sync, but here it put a full
# second in front of every search a client was waiting on (measured on the
# mirror box, 2026-09-18). GlobalLimiter spaces grants by the same interval
# and lets the first one on an idle lane go at once.
_PER_LANE_RATE_PER_S = 1.0

# Answered when THIS service refuses (no lane or escape slot came free in time),
# as distinct from musicbrainz.org's own 503. Deliberately not counted as
# upstream_busy: nothing was sent upstream.
_BUSY_BODY = b'{"error":"forwarder busy, retry"}'

# Kernel-level dead-peer detection on every upstream socket. On 2026-09-18 a
# lane-shaped request through the proxy blocked 15+ minutes despite
# timeout=(3, 15), with no reset ever arriving. Keepalive probes a quiet
# connection after 30s (10s apart, 3 misses), and TCP_USER_TIMEOUT drops one
# whose sent data goes unacknowledged for 30s. Either way the kernel errors
# the socket and the blocked call returns. Linux constants are guarded so the
# suite still runs elsewhere.
UPSTREAM_SOCKET_OPTIONS = list(HTTPConnection.default_socket_options) + [
    (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
] + [
    (socket.IPPROTO_TCP, getattr(socket, name), value)
    for name, value in (
        ("TCP_KEEPIDLE", 30),
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 3),
        ("TCP_USER_TIMEOUT", 30_000),
    )
    if hasattr(socket, name)
]

# A fetch still running this long after it started is stuck: the deadline is
# 9s and the kernel options above should end any dead path within ~60s.
STUCK_FETCH_AFTER = 30.0

# A shed retry costs the lane's ~1s spacing plus a fetch (~0.1-0.5s typical),
# so it is only worth starting with this much of the deadline left.
_SHED_RETRY_MIN_REMAINING = 3.0

# A read-timeout retry is a slow request's second chance; below this much
# deadline it would only be cut off again.
_READ_RETRY_MIN_REMAINING = 2.0
_TIMEOUT_BODY = b'{"error":"upstream timed out"}'


def _retry_history(resp) -> list:
    """What urllib3 retried before this response: statuses, or error names.

    requests exposes it on resp.raw.retries. Absent on test fakes; empty when
    the first attempt was the answer.
    """
    retries = getattr(getattr(resp, "raw", None), "retries", None)
    out = []
    for h in getattr(retries, "history", None) or ():
        if h.status is not None:
            out.append(str(h.status))
        else:
            out.append(type(h.error).__name__ if h.error else "error")
    return out


def _describe(exc: BaseException) -> str:
    """The innermost cause: ReadTimeoutError, say, rather than ConnectionError."""
    inner = exc.args[0] if exc.args else None
    return type(getattr(inner, "reason", None) or exc).__name__


def _is_read_timeout(exc: BaseException) -> bool:
    """True if a read timeout is anywhere in the exception's chain.

    requests wraps it differently by phase: ReadTimeout from the response
    headers, ConnectionError(ReadTimeoutError) from a streamed body, or
    ConnectionError(MaxRetryError(reason=ReadTimeoutError)). A connect
    timeout's chain holds only a bare socket timeout, which is deliberately
    not matched (tests/test_forwarder_read_retry.py checks all three shapes
    over real sockets).
    """
    seen, stack = set(), [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, (requests.exceptions.ReadTimeout,
                          urllib3_exceptions.ReadTimeoutError)):
            return True
        stack.extend([getattr(e, "reason", None), e.__cause__, e.__context__])
        stack.extend(a for a in getattr(e, "args", ()) if isinstance(a, BaseException))
    return False


class GlobalLimiter:
    """Evenly-paced aggregate limiter over all clients.

    acquire() returns False rather than sleeping when the next slot is further
    out than max_wait, and a refusal does not consume the slot.
    """

    def __init__(
        self,
        rate: float,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._interval = 1.0 / rate
        self._now = now
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self, max_wait: float = math.inf) -> bool:
        with self._lock:
            now = self._now()
            slot = max(now, self._next_at)
            wait = slot - now
            if wait > max_wait:
                return False
            self._next_at = slot + self._interval
        if wait > 0:
            self._sleep(wait)
        return True


class Upstream:
    def __init__(
        self,
        cfg: Config,
        metrics: Metrics,
        session_factory: Optional[Callable[[Optional[str]], requests.Session]] = None,
        rate_limiter_factory: Optional[Callable[[], object]] = None,
    ) -> None:
        self._cfg = cfg
        self._metrics = metrics
        self._limiter = GlobalLimiter(cfg.global_rate)
        make = session_factory or self._session
        # Same shape as BaseClient's rate_limiter_factory: one FRESH limiter per
        # lane, never a shared one, because a lane's pacing must track its own
        # exit IP. Injectable so tests need not sleep a real second per request.
        # Anything with a no-argument acquire() will do.
        make_limiter = rate_limiter_factory or (
            lambda: GlobalLimiter(_PER_LANE_RATE_PER_S)
        )
        lanes = [
            Lane(session=make(cfg.proxy_url), limiter=make_limiter())
            for _ in range(max(1, cfg.lane_count))
        ]
        self._pool = LanePool(lanes)
        # Escape path: the mirror's own IP, with its own 1 req/s budget that the
        # lane pool never touches.
        self._direct = make(None)
        self._direct_limiter = make_limiter()
        self._direct_lock = threading.Lock()
        # Fetches in flight, by thread, for check_stuck().
        self._flight_lock = threading.Lock()
        self._in_flight: dict = {}

    def _session(self, proxy_url: Optional[str]) -> requests.Session:
        # Reuse Seekr's session builder verbatim. It carries the retry budget
        # (total=8, connect=5, read=3, backoff 0.5, status_forcelist including
        # 503) and pool_block=True, both of which this service needs: the proxy
        # drops kept-alive connections mid-sequence, and without those retries
        # every drop becomes a 502 to the client.
        #
        # disable_keepalive: OFF through the proxy, ON when direct. Connection:
        # close through a proxy means a new CONNECT tunnel and full TLS handshake
        # per request; direct to MusicBrainz it avoids the
        # SSLError(WRONG_VERSION_NUMBER) their terminator causes on pooled
        # connections. Same reasoning as sources/musicbrainz.py.
        return build_session(
            user_agent=self._cfg.user_agent,
            proxy_url=proxy_url,
            disable_keepalive=proxy_url is None,
            default_headers=None,
            # BOUNDED, unlike Seekr's sync default. A client is waiting on this.
            retry=bounded_retry(
                total=self._cfg.retry_total,
                status=self._cfg.retry_status,
                backoff_factor=self._cfg.retry_backoff,
                # Read timeouts are retried by _retry_transient instead, where
                # each attempt gets what is left of the deadline.
                read=0,
            ),
            socket_options=UPSTREAM_SOCKET_OPTIONS,
        )

    def check_stuck(self, older_than: float = STUCK_FETCH_AFTER) -> int:
        """Log, once each, every fetch in flight longer than `older_than`.

        Logs the stuck thread's full stack, because that is the one thing a
        hang this rare leaves no other trace of. Returns how many it reported.
        """
        now = time.monotonic()
        with self._flight_lock:
            stuck = [
                (ident, rec) for ident, rec in self._in_flight.items()
                if not rec["reported"] and now - rec["started"] > older_than
            ]
            for _, rec in stuck:
                rec["reported"] = True
        frames = sys._current_frames()
        for ident, rec in stuck:
            self._metrics.incr("stuck_fetch")
            stack = "".join(traceback.format_stack(frames[ident])) if ident in frames else "?"
            log.warning(
                "stuck fetch: %.0fs in flight url=%s thread=%s\n%s",
                now - rec["started"], rec["url"], ident, stack,
            )
        return len(stuck)

    def search(
        self, path: str, query_string: str,
        timeout: Optional[float] = None, read_timeout: Optional[float] = None,
    ) -> Tuple[int, bytes]:
        """`timeout`/`read_timeout` override the configured budget for one
        request -- the app passes a longer one for clients that wait longer."""
        url = f"{self._cfg.upstream_url}{path}"
        started = time.monotonic()
        deadline = started + (timeout or self._cfg.request_timeout)
        read = read_timeout or self._cfg.read_timeout
        if self._limiter.acquire(self._cfg.queue_max_wait):
            self._metrics.observe_wait(time.monotonic() - started)
            # The only TimeoutError here is borrow()'s: _fetch catches OSError,
            # of which TimeoutError is a subclass.
            try:
                with self._pool.borrow(timeout=self._cfg.queue_max_wait) as lane:
                    lane.limiter.acquire()
                    queued = time.monotonic() - started
                    status, body, info = self._fetch(
                        lane.session, url, query_string, deadline, read
                    )
                    status, body, info = self._retry_transient(
                        lane, url, query_string, deadline, read, status, body, info
                    )
            except TimeoutError:
                # Every lane is held -- most likely by requests stalled on a
                # silent peer. Waiting for one is how the client hung before.
                # Answer now: beets retries a 503 with backoff.
                self._metrics.incr("lane_wait_exceeded")
                return 503, _BUSY_BODY
            route = "lane"
        else:
            # Queue wait exceeded -- take the escape valve rather than hang.
            self._metrics.incr("queue_overflow")
            # The direct session holds ONE pooled connection with pool_block=True
            # and requests passes urllib3 no pool timeout, so a second concurrent
            # escape would wait on it forever. This lock is that wait, bounded.
            if not self._direct_lock.acquire(timeout=self._cfg.queue_max_wait):
                self._metrics.incr("direct_wait_exceeded")
                return 503, _BUSY_BODY
            try:
                self._direct_limiter.acquire()
                queued = time.monotonic() - started
                status, body, info = self._fetch(
                    self._direct, url, query_string, deadline, read
                )
            finally:
                self._direct_lock.release()
            route = "direct"

        self._metrics.incr("upstream", route=route, status=str(status))
        for retried in info["retried"]:
            self._metrics.incr("upstream_retry", status=retried)
        if status == 429:
            # ONLY 429 counts toward the collapse threshold.
            self._metrics.incr("rate_limit_hits")
        elif status == 503:
            # musicbrainz.org's "server busy" -- their LOAD SHEDDING, not our
            # rate. It carries `x-ratelimit-zone: search` or `global` with
            # `retry-after: 0`, and hits paced single probes too. NOT rare:
            # ~12-25% of searches on 2026-09-18. The session's
            # status_forcelist has already retried it by the time a 503
            # reaches here. It must NOT feed the 429-collapse: cutting lanes
            # would do nothing for a problem that is not ours.
            self._metrics.incr("upstream_busy")
            if info["zone"]:
                self._metrics.incr("upstream_shed", zone=info["zone"])
        # One line per upstream fetch, so a slow search can be attributed:
        # wait_ms is our own queueing and pacing, fetch_ms is musicbrainz.org
        # plus the proxy, and retried= lists the attempts urllib3 made, which
        # a final 200 would otherwise hide.
        log.info(
            "upstream route=%s status=%s attempts=%d retried=%s zone=%s "
            "wait_ms=%d fetch_ms=%d total_ms=%d bytes=%d error=%s",
            route, status, 1 + len(info["retried"]),
            ",".join(info["retried"]) or "-", info["zone"] or "-",
            int(queued * 1000), int(info["fetch_s"] * 1000),
            int((time.monotonic() - started) * 1000), len(body),
            info["error"] or "-",
        )
        return status, body

    def _retry_transient(self, lane, url, query_string, deadline, read,
                         status, body, info):
        """Retry what is worth retrying, inside the deadline.

        Two cases: a 503 that musicbrainz.org marks as load shedding (up to
        MBF_SHED_RETRIES), and a read timeout (up to MBF_RETRY_TOTAL -- urllib3
        no longer retries these, because it would reuse the timeout fixed at
        call time and overrun the deadline). Each retry is paced exactly like a
        first attempt: the global limiter (refused, not queued, if it has no
        slot within the queue wait) and then the lane's per-IP spacing. Each
        fetch gets min(read timeout, time left). The client gets the last
        answer otherwise, as before.
        """
        shed_tries = read_tries = 0
        while True:
            left = deadline - time.monotonic()
            if (status == 503 and info["zone"]
                    and shed_tries < self._cfg.shed_retries
                    and left >= _SHED_RETRY_MIN_REMAINING):
                shed_tries += 1
                kind, label = "shed_retry", "503"
            elif (info["read_timeout"]
                    and read_tries < self._cfg.retry_total
                    and left >= _READ_RETRY_MIN_REMAINING):
                read_tries += 1
                kind, label = "read_timeout_retry", "ReadTimeoutError"
            else:
                break
            if not self._limiter.acquire(self._cfg.queue_max_wait):
                break
            lane.limiter.acquire()
            self._metrics.incr(kind)
            if kind == "shed_retry":
                self._metrics.incr("upstream_shed", zone=info["zone"])
            before, spent = info["retried"] + [label], info["fetch_s"]
            status, body, info = self._fetch(
                lane.session, url, query_string, deadline, read
            )
            info["retried"] = before + info["retried"]
            info["fetch_s"] += spent
        return status, body, info

    def _fetch(
        self, session: requests.Session, url: str, query_string: str,
        deadline: float, read_timeout: float,
    ) -> Tuple[int, bytes, dict]:
        info = {"retried": [], "zone": None, "fetch_s": 0.0, "error": None,
                "read_timeout": False}
        self._metrics.enter_flight()
        started = time.monotonic()
        ident = threading.get_ident()
        with self._flight_lock:
            self._in_flight[ident] = {"started": started, "url": url, "reported": False}
        try:
            remaining = max(0.1, deadline - started)
            resp = session.get(
                url,
                params=query_string,
                timeout=(
                    min(self._cfg.connect_timeout, remaining),
                    min(read_timeout, remaining),
                ),
                # Streamed so the body can be read against the DEADLINE. The
                # read timeout covers only the gap between bytes, so a body
                # trickling in never trips it and would hold the lane for as
                # long as the peer liked.
                stream=True,
            )
            info["retried"] = _retry_history(resp)
            info["zone"] = (getattr(resp, "headers", None) or {}).get(
                "x-ratelimit-zone"
            )
            try:
                chunks = []
                for chunk in resp.iter_content(64 * 1024):
                    chunks.append(chunk)
                    if time.monotonic() > deadline:
                        self._metrics.incr("upstream_deadline")
                        info["error"] = "deadline"
                        return 504, _TIMEOUT_BODY, info
                return resp.status_code, b"".join(chunks), info
            finally:
                # Returns a fully-read connection to the pool; drops a
                # half-read one, which must never be reused.
                resp.close()
        except (requests.RequestException, OSError) as exc:
            info["error"] = _describe(exc)
            info["read_timeout"] = _is_read_timeout(exc)
            return 502, b'{"error":"upstream unreachable"}', info
        finally:
            info["fetch_s"] = time.monotonic() - started
            with self._flight_lock:
                self._in_flight.pop(ident, None)
            self._metrics.exit_flight()

    def close(self) -> None:
        self._pool.close()
        self._direct.close()
