"""forwarder/upstream.py - the metered path to musicbrainz.org.

Two limiters, doing different jobs:

  * per-lane (sources._lanes.RateLimiter) protects MusicBrainz's PER-IP budget;
    each lane pins to one exit IP behind the connection-bound proxy.
  * GlobalLimiter protects the AGGREGATE, across every client. It is not
    redundant: the proxy pool is shared with Seekr's Discogs and Deezer clients,
    which this process cannot see.

The escape path (the mirror's own IP, used when the queue wait is exceeded) sits
OUTSIDE the global ceiling on purpose -- it is a different source IP with its own
1 req/s budget -- and therefore carries its own limiter.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional, Tuple

import requests

from forwarder.config import Config
from forwarder.metrics import Metrics
from sources._lanes import Lane, LanePool, RateLimiter, bounded_retry, build_session

# Timeouts are config (MBF_CONNECT_TIMEOUT / MBF_READ_TIMEOUT). They are bounded
# by the CLIENT's patience, not by what the proxy can manage: beets abandons a
# request after 10s, so a response that arrives later is work nobody wanted.

# Mirrors sources/musicbrainz.py:_RATE_PROFILE_PER_LANE exactly. MB's floor is
# 1 req/s per source IP and each lane pins to one IP, so pacing the lane paces
# the IP. headroom=0 because MB sends no remaining-calls hint. RateLimiter takes
# keyword arguments only.
_PER_LANE_RATE = dict(min_sleep=1.0, max_sleep=2.0, headroom=0)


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

    def acquire(self, max_wait: float) -> bool:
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
        rate_limiter_factory: Optional[Callable[[], RateLimiter]] = None,
    ) -> None:
        self._cfg = cfg
        self._metrics = metrics
        self._limiter = GlobalLimiter(cfg.global_rate)
        make = session_factory or self._session
        # Same shape as BaseClient's rate_limiter_factory: one FRESH limiter per
        # lane, never a shared one, because a lane's pacing must track its own
        # exit IP. Injectable so tests need not sleep a real second per request.
        make_limiter = rate_limiter_factory or (lambda: RateLimiter(**_PER_LANE_RATE))
        lanes = [
            Lane(session=make(cfg.proxy_url), limiter=make_limiter())
            for _ in range(max(1, cfg.lane_count))
        ]
        self._pool = LanePool(lanes)
        # Escape path: the mirror's own IP, with its own 1 req/s budget that the
        # lane pool never touches.
        self._direct = make(None)
        self._direct_limiter = make_limiter()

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
            ),
        )

    def search(self, path: str, query_string: str) -> Tuple[int, bytes]:
        url = f"{self._cfg.upstream_url}{path}"
        started = time.monotonic()
        if self._limiter.acquire(self._cfg.queue_max_wait):
            self._metrics.observe_wait(time.monotonic() - started)
            with self._pool.borrow() as lane:
                lane.limiter.acquire()
                status, body = self._fetch(lane.session, url, query_string)
                route = "lane"
        else:
            # Queue wait exceeded -- take the escape valve rather than hang.
            self._metrics.incr("queue_overflow")
            self._direct_limiter.acquire()
            status, body = self._fetch(self._direct, url, query_string)
            route = "direct"

        self._metrics.incr("upstream", route=route, status=str(status))
        if status == 429:
            # ONLY 429 counts toward the collapse threshold.
            self._metrics.incr("rate_limit_hits")
        elif status == 503:
            # musicbrainz.org's "server busy". RARE in normal operation -- expect
            # this counter near zero -- but when upstream wobbles it hits every
            # exit IP equally, so it is their load and not our per-IP rate. The
            # session's status_forcelist has already retried it by the time a 503
            # reaches here. It must NOT feed the 429-collapse: cutting lanes
            # would reduce retries in flight for a problem that is not ours.
            self._metrics.incr("upstream_busy")
        return status, body

    def _fetch(
        self, session: requests.Session, url: str, query_string: str
    ) -> Tuple[int, bytes]:
        self._metrics.enter_flight()
        try:
            resp = session.get(
                url,
                params=query_string,
                timeout=(self._cfg.connect_timeout, self._cfg.read_timeout),
            )
            return resp.status_code, resp.content
        except requests.RequestException:
            return 502, b'{"error":"upstream unreachable"}'
        finally:
            self._metrics.exit_flight()

    def close(self) -> None:
        self._pool.close()
        self._direct.close()
