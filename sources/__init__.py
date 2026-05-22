"""
sources/__init__.py - Shared HTTP client base, rate limiter, and common types.

Each source (discogs, musicbrainz, deezer) inherits from BaseClient, which
provides retry-on-transient-failure, structured logging, and a pluggable
rate-limiting strategy.

Rate limiter design:
  - Lock protects ONLY the counter read/write, never the HTTP call itself.
  - Sleep happens outside the lock so concurrent threads can serialize their
    sleeps independently rather than blocking each other.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import (
    ConnectTimeoutError as _Urllib3ConnectTimeoutError,
    ReadTimeoutError as _Urllib3ReadTimeoutError,
)
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

# Timeouts are a (connect, read) tuple — connect is short because a dead
# host should fail fast, but read is balanced between "give servers time to
# respond on slow endpoints" and "fail fast enough that retries can resolve
# stuck calls without burning minutes per attempt." A few APIs (Deezer
# paginated lists for prolific artists, MB release-group listings) can
# legitimately take ~30s; longer than that and a retry is more productive
# than waiting.
DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_READ_TIMEOUT = 30
POOL_SIZE = 16


@dataclass(slots=True)
class RemoteAlbum:
    """Normalized release record returned by a source's list_albums()."""

    title: str
    year: Optional[int]
    release_type: str  # one of db.VALID_RELEASE_TYPES (Album/EP/Single/
                       # Compilation/Live/Soundtrack/Remix/Mixtape/Demo/Other)
    thumb: Optional[str] = None
    source_album_id: Optional[str] = None  # provider-specific id (as str for uniformity)


@dataclass(slots=True)
class RemoteTrack:
    """Normalized track record returned by a source's fetch_tracks()."""

    medium_number: int
    position: int
    title: str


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
        self._next_call_at = 0.0

    def acquire(self) -> None:
        """Block until it's safe to make a request, then return."""
        with self._lock:
            now = time.monotonic()

            if self._remaining is not None and self._remaining <= 0:
                sleep_for = self._window_seconds + 5
            elif self._remaining is not None and self._remaining < self._headroom:
                # Linearly scale sleep as we approach the limit
                scale = 1 - (self._remaining / self._headroom)
                sleep_for = max(self._min_sleep, self._max_sleep * scale)
            else:
                sleep_for = self._min_sleep

            wake_at = max(now + sleep_for, self._next_call_at)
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


class BaseClient:
    """Shared HTTP plumbing: retries, pooling, structured GET with rate limiting."""

    def __init__(
        self,
        *,
        user_agent: str,
        rate_limiter: RateLimiter,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        proxy_url: Optional[str] = None,
        disable_keepalive: bool = False,
    ):
        self.rate_limiter = rate_limiter
        # requests accepts a (connect, read) tuple directly.
        self.timeout = (connect_timeout, read_timeout)

        self.session = requests.Session()
        retry = Retry(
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
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=POOL_SIZE,
            pool_maxsize=POOL_SIZE,
        )
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers["User-Agent"] = user_agent
        self.session.headers["Accept"] = "application/json"

        if disable_keepalive:
            # Force a fresh TCP/TLS connection for every request. Useful
            # for servers (MusicBrainz, notably) that aggressively close
            # pooled connections under load, causing intermittent
            # SSLError(WRONG_VERSION_NUMBER) when urllib3 sends on a
            # half-closed socket. Costs one TLS handshake per request,
            # but at MB's 1 req/sec limit that's negligible overhead.
            self.session.headers["Connection"] = "close"

        if proxy_url:
            # Single URL applies to both schemes. Upstream rotator handles
            # IP cycling; we just forward.
            self.session.proxies = {"http": proxy_url, "https": proxy_url}

    def close(self) -> None:
        self.session.close()

    def get_json(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        rate_limit_header: Optional[str] = None,
    ) -> Optional[dict]:
        """
        GET a URL, return parsed JSON or None on failure.

        Honours the source's rate limiter and Retry-After on 429 responses.
        Logs and returns None on permanent failures rather than raising —
        sync loops should be resilient to single-call failures.
        """
        self.rate_limiter.acquire()

        try:
            resp = self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.exceptions.ConnectTimeout as exc:
            log.warning(
                "GET %s connect timeout (limit=%ss): %s",
                url, self.timeout[0], exc,
            )
            return None
        except requests.exceptions.ReadTimeout as exc:
            log.warning(
                "GET %s read timeout (limit=%ss): %s",
                url, self.timeout[1], exc,
            )
            return None
        except requests.RequestException as exc:
            # urllib3 wraps MaxRetryError around the underlying cause; check
            # it so we can log a useful timeout value even after retries.
            #
            # NOTE: urllib3's inner WARNING lines say "read timeout=X" even
            # when the underlying failure was a connect-phase timeout during
            # TLS handshake or connection validation (it formats the message
            # from `conn.timeout`, which equals the connect_timeout at that
            # point in the code). Don't trust urllib3's labels — trust the
            # exception class.
            kind = "failed"
            limit_str = ""
            cause = getattr(exc, "__cause__", None) or exc
            if isinstance(cause, _Urllib3ConnectTimeoutError):
                kind = "connect timeout (all retries exhausted)"
                limit_str = f" (per-attempt limit={self.timeout[0]}s)"
            elif isinstance(cause, _Urllib3ReadTimeoutError):
                kind = "read timeout (all retries exhausted)"
                limit_str = f" (per-attempt limit={self.timeout[1]}s)"
            log.warning("GET %s %s%s: %s", url, kind, limit_str, exc)
            return None

        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After", "60")
            try:
                wait = int(retry_after)
            except ValueError:
                wait = 60
            log.warning("Rate limited on %s, sleeping %ss", url, wait)
            time.sleep(wait)
            try:
                resp = self.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                log.warning("GET %s retry failed: %s", url, exc)
                return None

        if rate_limit_header:
            self.rate_limiter.update_from_headers(resp.headers.get(rate_limit_header))

        if resp.status_code >= 400:
            log.warning("GET %s -> %s: %s", url, resp.status_code, resp.text[:200])
            return None

        try:
            return resp.json()
        except ValueError:
            log.warning("GET %s returned non-JSON body", url)
            return None
