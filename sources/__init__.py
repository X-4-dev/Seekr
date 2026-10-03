"""
sources/__init__.py - Shared HTTP client base, rate limiter, and common types.

Each source (discogs, musicbrainz, deezer) inherits from BaseClient, which
provides retry-on-transient-failure, structured logging, and a pluggable
rate-limiting strategy.

Rate limiter design:
  - Lock protects ONLY the counter read/write, never the HTTP call itself.
  - Sleep happens outside the lock so concurrent threads can serialize their
    sleeps independently rather than blocking each other.

Lane model (RateLimiter, Lane, LanePool and build_session now live in
sources/_lanes.py and are re-exported here):
  - BaseClient owns a LanePool of N lanes. A lane is a persistent connection
    (pool_maxsize=1) with its own RateLimiter. Behind a connection-bound
    sticky proxy each lane pins to one exit IP for its lifetime, so throttling
    a lane at the per-IP floor caps that IP regardless of concurrency.
  - get_json borrows a lane for the whole call (including the 429 retry, so it
    stays on the same IP) and the checkout queue caps in-flight requests to N.
  - N = the proxy IP count when proxied, else 1 — which is exactly the old
    single-session behaviour.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

import requests
from urllib3.exceptions import (
    ConnectTimeoutError as _Urllib3ConnectTimeoutError,
    ReadTimeoutError as _Urllib3ReadTimeoutError,
)

# The rate limiter, the lane model and the per-lane session builder live in
# sources/_lanes.py so the MusicBrainz forwarder can reuse them without
# importing Seekr. Re-exported here because every existing importer says
# `from sources import RateLimiter` and must keep working.
from sources._lanes import (  # noqa: F401
    MAX_RETRY_AFTER,
    Lane,
    LanePool,
    RateLimiter,
    build_session,
    cancel_scope,
    cancelled,
)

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

# How long a caller waits for a free lane before giving up. `LanePool.borrow`
# defaults to waiting forever, and its own docstring says why that is wrong
# here: "if every lane is held by a stalled request, an unbounded wait here
# hangs the client with it". Lanes cannot leak — borrow() returns one in an
# unconditional `finally` — so the failure this bounds is a PILE-UP, not a
# deadlock: lane_count defaults to 1, and a throttled lane sleeps up to
# MAX_RETRY_AFTER (300s) while holding it, so callers queue behind it and the
# nth waits n*300s with nothing capping n.
#
# Deliberately ABOVE MAX_RETRY_AFTER plus one whole request: a legitimate
# throttle must never trip this, or a 429 the client is correctly waiting out
# would start failing every other caller. That makes it a backstop against an
# unbounded queue, NOT a latency bound for an interactive caller — bounding
# THAT means passing a deadline per call, which is a policy this layer cannot
# pick on the caller's behalf (see bounded_retry, which exists for the same
# reason on the retry side).
DEFAULT_LANE_WAIT = MAX_RETRY_AFTER + DEFAULT_CONNECT_TIMEOUT + DEFAULT_READ_TIMEOUT + 20


class SourceUnavailable(RuntimeError):
    """A source did not answer: transport failure, 5xx, a throttle that
    outlived its retry, or a body that was not JSON.

    Deliberately distinct from a 404. `get_json` returns None for both, which
    is the right contract for a sync loop that just skips the album — but
    identification treats "not found" as *evidence*, and evidence must never
    be derived from an outage. A refused id is recorded and the artist may be
    dropped, so a 503 read as "this release does not exist" deletes a real
    artist. See get_json_strict.
    """


def barcode_variants(barcode: Optional[str]) -> list[str]:
    """A barcode's plausible spellings, most-likely first.

    UPC-12 and EAN-13 are the same number with different zero padding, and
    real tags carry it spaced ("7 2438 49606 1 4") or with the leading zero
    stripped. Trying each is not a fallback chain — it is one lookup
    expressed several ways, which is why a miss on all of them is a genuine
    "not found" rather than a partial answer.

    Lives here rather than on a client because it is a fact about barcodes,
    and both the MusicBrainz and Discogs barcode routes need it.

    Deliberately identical to the helper `probe_stage1_endpoints.py` used to
    measure barcode reach at 96.7% on MusicBrainz and 63.3% on Discogs. If
    the shipped list differed, those numbers would no longer describe the
    shipped code — and the probe is the only evidence these routes work.

    Non-digits are stripped, so a tag reading "none" yields no variants and
    costs no request.
    """
    digits = re.sub(r"\D", "", barcode or "")
    if not digits:
        return []
    out = [digits]
    if len(digits) < 13:
        out.append(digits.zfill(13))
    if len(digits) < 12:
        out.append(digits.zfill(12))
    out.append(digits.lstrip("0") or digits)

    seen: set[str] = set()
    unique: list[str] = []
    for variant in out:
        if variant not in seen:
            seen.add(variant)
            unique.append(variant)
    return unique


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
    """Normalized track record returned by a source's fetch_tracks().

    `duration_s` is the field `identityproof.tracklists_agree` compares on,
    and it is what durations are FOR here: two artists with a same-titled
    track rarely agree within a couple of seconds, so a title-only comparison
    is a name judgement wearing a tracklist's clothes.

    **None means the source gave no duration. It never means zero.** A track
    with no duration cannot participate in a comparison; a zero would
    participate, and agree with every other zero.
    """

    medium_number: int
    position: int
    title: str
    #: Defaulted, because three parsers and their tests construct this
    #: positionally, and a required field would have made adding it a
    #: rewrite of every call site rather than a change to what they read.
    duration_s: Optional[int] = None

    def as_row(self) -> dict:
        """The shape `db.save_tracks` stores.

        Lives here rather than at each call site because there are THREE
        (sync, main, web) and they were identical, field for field — so
        adding `duration_s` meant editing all three and leaving the next one
        to drift. `matching.py` is this project's standing example of what
        that costs.
        """
        return {
            "medium_number": self.medium_number,
            "position": self.position,
            "title": self.title,
            "duration_s": self.duration_s,
        }


@dataclass(slots=True)
class RemoteTopTrack:
    """One of an artist's most-streamed tracks, most popular first —
    returned by a source's top_tracks(). rank is the 1-based popularity
    position per the returning source."""

    title: str
    rank: int


@dataclass(slots=True)
class RemoteArtistMeta:
    """Normalized artist presentation metadata (images, bio) returned by a
    source's get_artist_meta(). Every field is optional — a source supplies
    what it has and the sync-side merge fills gaps from the next source."""

    thumb: Optional[str] = None   # small image URL (list-scale)
    image: Optional[str] = None   # full-size image URL (detail hero)
    bio: Optional[str] = None     # plain-text biography


def _retry_after_seconds(resp) -> int:
    """A throttle response's Retry-After, in seconds: 60 when absent or
    unparseable, clamped to [0, MAX_RETRY_AFTER] -- a negative value would
    make time.sleep raise, and an oversized one would park a lane for its
    whole duration."""
    try:
        wait = int(resp.headers.get("Retry-After", "60"))
    except ValueError:
        wait = 60
    return max(0, min(wait, MAX_RETRY_AFTER))


class BaseClient:
    """Shared HTTP plumbing: retries, per-lane pooling, structured GET with
    rate limiting. Owns a LanePool of N lanes (N = proxy IP count when
    proxied, else 1 — equivalent to the old single-session client)."""

    def __init__(
        self,
        *,
        user_agent: str,
        rate_limiter_factory: Callable[[], RateLimiter],
        lane_count: int = 1,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        proxy_url: Optional[str] = None,
        disable_keepalive: bool = False,
        default_headers: Optional[dict] = None,
        source_name: Optional[str] = None,
        throttle_statuses: Iterable[int] = (429,),
        lane_wait: Optional[float] = DEFAULT_LANE_WAIT,
        park_on_throttle: bool = False,
    ):
        # Short tag prefixed to every log line so a 429/timeout/HTTP error in
        # the shared container logs names its source instead of leaving the
        # reader to infer it from the URL host. Defaults to the subclass name
        # with the "Client" suffix stripped (MusicBrainzClient -> "musicbrainz").
        self.source_name = source_name or type(self).__name__.removesuffix("Client").lower()

        # Running count of 429s this client has seen since construction. Lanes
        # call get_json concurrently, so the increment is guarded by a lock;
        # the count is surfaced both in the "rate limited" log line and as a
        # readable attribute for callers that want an end-of-sync summary.
        self._rate_limit_lock = threading.Lock()
        self.rate_limit_hits = 0
        # Requests this client has paced, and the seconds callers spent
        # waiting before each could go out -- for a free lane plus the
        # lane's limiter sleep. Cumulative since construction, under the
        # same lock. This is what says which source a bulk sync is waiting
        # ON: a source whose average wait keeps climbing as workers are
        # added is saturated, and adding more buys nothing.
        self.paced_requests = 0
        self.pacing_wait_s = 0.0

        # requests accepts a (connect, read) tuple directly.
        self.timeout = (connect_timeout, read_timeout)

        # Longest this client waits for a free lane. None blocks for
        # ever, which is what LanePool.borrow warns against.
        self._lane_wait = lane_wait

        # Statuses that mean "you are being throttled, back off and retry"
        # rather than "this request is permanently rejected". 429 is the
        # standards-compliant answer and the default for every source; a
        # source whose edge/WAF throttles with something else opts in (see
        # DeezerClient, whose CDN answers an IP-reputation block with a 403
        # HTML page). Anything not listed here stays a permanent failure —
        # notably a plain 403, which for most APIs is a real authorization
        # error that retrying would only waste calls on.
        self._throttle_statuses = frozenset(throttle_statuses)

        # A throttle on ANY lane parks EVERY lane until its Retry-After is
        # out, instead of only the lane that drew it. For a source whose
        # limiter is not per exit IP: Discogs's second limiter keys on IP +
        # User-Agent and answered 429 (Retry-After 300+) across the exits at
        # once (2026-10-03), so the other lanes only kept sending into the
        # block. _parked_until is a _now() reading, under _rate_limit_lock;
        # _now/_sleep are attributes so tests can drive a fake clock.
        self._park_on_throttle = park_on_throttle
        self._parked_until = 0.0
        self._now = time.monotonic
        self._sleep = time.sleep

        # Each lane gets its OWN session (one pinned connection) and its OWN
        # rate limiter (built fresh from the factory), so per-lane throttling
        # maps one-to-one onto per-IP throttling behind a sticky proxy.
        lanes = [
            Lane(
                session=build_session(
                    user_agent=user_agent,
                    proxy_url=proxy_url,
                    disable_keepalive=disable_keepalive,
                    default_headers=default_headers,
                ),
                limiter=rate_limiter_factory(),
            )
            for _ in range(max(1, lane_count))
        ]
        self._pool = LanePool(lanes)

        # The floor this client was BUILT with — its subclass's profile pick,
        # which is the value a cleared override must revert to. Captured here
        # because once a lane's limiter is re-floored the original is gone,
        # and "revert to default" would otherwise mean "restart".
        self._default_rate_floor = lanes[0].limiter.min_sleep

    def close(self) -> None:
        self._pool.close()

    @property
    def lane_count(self) -> int:
        """How many requests this client can have in flight at once."""
        return len(self._pool.lanes)

    def set_rate_floor(self, seconds: Optional[float]) -> None:
        """Re-floor every lane's rate limiter, in seconds between calls.
        None restores the floor this client was constructed with.

        Per-lane, because the floor is a PER-IP budget and a lane is the
        thing pinned to one exit IP. Reaches borrowed lanes too (see
        LanePool.lanes) — the lane in flight when an operator retunes is
        the one whose rate prompted the retune.
        """
        floor = self._default_rate_floor if seconds is None else seconds
        for lane in self._pool.lanes:
            lane.limiter.set_min_sleep(floor)

    def _record_pacing(self, waited_s: float) -> None:
        with self._rate_limit_lock:
            self.paced_requests += 1
            self.pacing_wait_s += waited_s

    def _record_rate_limit(self) -> int:
        """Bump the 429 counter under the lock and return the new total."""
        with self._rate_limit_lock:
            self.rate_limit_hits += 1
            return self.rate_limit_hits

    def _park(self, seconds: float) -> None:
        """Hold every lane for `seconds` from now (park_on_throttle). Only
        ever extends a park: a shorter Retry-After never cuts one short."""
        with self._rate_limit_lock:
            self._parked_until = max(self._parked_until, self._now() + seconds)

    def _wait_out_park(self) -> bool:
        """Sleep until no park is in force. Wakes every 0.25s to check
        cancelled(), like CancellableRetry's backoff, and re-reads the park
        each time, so a throttle another lane draws meanwhile extends this
        wait. Returns False if the caller was cancelled while waiting."""
        while True:
            if cancelled():
                return False
            with self._rate_limit_lock:
                left = self._parked_until - self._now()
            if left <= 0:
                return True
            self._sleep(min(left, 0.25))

    def get_json(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        rate_limit_header: Optional[str] = None,
    ) -> Optional[dict]:
        """
        GET a URL, return parsed JSON or None on failure.

        Borrows one lane for the whole call — including the throttle
        (429/Retry-After) re-GET — so the retry stays on the same
        connection/IP, which is what the per-IP penalty expects. Honours the
        lane's rate limiter and logs + returns None on permanent failures
        rather than raising, so sync loops stay resilient to single-call
        failures.

        Every failure mode collapses to None, which is the right contract for
        a sync loop that just skips the album. Callers that must tell "the
        source answered, nothing found" from "the source did not answer" —
        identification does — use get_json_strict instead.
        """
        body, _status = self._get_json_with_status(
            url, params=params, headers=headers,
            rate_limit_header=rate_limit_header,
        )
        return body

    def get_json_strict(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        rate_limit_header: Optional[str] = None,
        not_found_statuses: tuple[int, ...] = (404,),
    ) -> Optional[dict]:
        """
        GET a URL, distinguishing "answered, nothing found" from "did not
        answer".

        Returns the parsed body on success, None when the response carried a
        status in `not_found_statuses`, and raises SourceUnavailable for
        everything else — 5xx, transport failure, a non-JSON body, or a
        throttle that outlived its retry.

        This exists because identification treats "not found" as *evidence*.
        A refused id is recorded and the artist may be dropped (the add path's
        drop_if_empty deletes a row that synced zero albums without errors),
        so an outage read as a refusal deletes a real artist. get_json cannot
        make that distinction: it maps 404, 500 and a read timeout all to None.
        """
        body, status = self._get_json_with_status(
            url, params=params, headers=headers,
            rate_limit_header=rate_limit_header,
        )
        if body is not None:
            return body
        if status is not None and status in not_found_statuses:
            return None
        raise SourceUnavailable(
            f"{self.source_name}: GET {url} did not answer "
            f"(status={status if status is not None else 'transport failure'})"
        )

    def _get_json_with_status(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
        rate_limit_header: Optional[str] = None,
    ) -> tuple[Optional[dict], Optional[int]]:
        """The shared implementation behind get_json and get_json_strict.

        Returns (body, status). `status` is the HTTP status of the response
        that produced the verdict — after any throttle retry, so it describes
        the attempt that actually counted — or None when no response was
        obtained at all (connect/read timeout, connection error).

        The status is returned rather than stashed on the instance: this
        client is driven from up to max_workers threads through the lane
        pool, so any per-call state on `self` would be clobbered by a
        concurrent caller.
        """
        stack = contextlib.ExitStack()
        waited_from = time.monotonic()
        try:
            lane = stack.enter_context(self._pool.borrow(timeout=self._lane_wait))
        except TimeoutError:
            self._record_pacing(time.monotonic() - waited_from)
            # Only the wait raises this; entering the stack separately keeps
            # the body out of the except, so a genuine timeout inside the
            # request cannot be misreported as a wedged pool.
            log.error(
                "[%s] GET %s gave up after %ss waiting for a free lane "
                "(all %d busy)",
                self.source_name, url, self._lane_wait, len(self._pool.lanes),
            )
            return None, None

        with stack:
            # Work abandoned while it queued for a lane (see cancel_scope)
            # gives the lane straight back rather than spending a request,
            # and the limiter slot that comes with it, on an answer nobody
            # will read.
            if cancelled():
                return None, None
            if self._park_on_throttle and not self._wait_out_park():
                self._record_pacing(time.monotonic() - waited_from)
                return None, None
            lane.limiter.acquire()
            self._record_pacing(time.monotonic() - waited_from)
            if cancelled():
                return None, None

            try:
                resp = lane.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.exceptions.ConnectTimeout as exc:
                log.error(
                    "[%s] GET %s connect timeout (limit=%ss): %s",
                    self.source_name, url, self.timeout[0], exc,
                )
                return None, None
            except requests.exceptions.ReadTimeout as exc:
                log.error(
                    "[%s] GET %s read timeout (limit=%ss): %s",
                    self.source_name, url, self.timeout[1], exc,
                )
                return None, None
            except requests.RequestException as exc:
                if cancelled():
                    # CancellableRetry stopped retrying because the caller
                    # went away: not a failure of the source.
                    log.debug("[%s] GET %s abandoned: %s",
                              self.source_name, url, exc)
                    return None, None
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
                log.error("[%s] GET %s %s%s: %s", self.source_name, url, kind, limit_str, exc)
                return None, None

            if resp.status_code in self._throttle_statuses and cancelled():
                # Do not sit out a Retry-After (up to MAX_RETRY_AFTER, with
                # the lane held) for an answer nobody will read. Still a
                # throttle the server sent, so it is still counted -- and
                # still parks the other lanes.
                self._record_rate_limit()
                if self._park_on_throttle:
                    self._park(_retry_after_seconds(resp))
                return None, resp.status_code
            if resp.status_code in self._throttle_statuses:
                hits = self._record_rate_limit()
                wait = _retry_after_seconds(resp)
                if self._park_on_throttle:
                    self._park(wait)
                    log.warning(
                        "[%s] rate limited on %s, parking all %d lanes for "
                        "%ss (HTTP %d, throttle #%d this run)",
                        self.source_name, url, self.lane_count, wait,
                        resp.status_code, hits,
                    )
                    waited = self._wait_out_park()
                else:
                    log.warning(
                        "[%s] rate limited on %s, sleeping %ss (HTTP %d, "
                        "throttle #%d this run)",
                        self.source_name, url, wait, resp.status_code, hits,
                    )
                    time.sleep(wait)
                    waited = not cancelled()
                if not waited:
                    # Abandoned during the wait: do not spend the retry.
                    return None, resp.status_code
                try:
                    resp = lane.session.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=self.timeout,
                    )
                except requests.RequestException as exc:
                    log.error("[%s] GET %s retry failed: %s", self.source_name, url, exc)
                    return None, None
                if (self._park_on_throttle
                        and resp.status_code in self._throttle_statuses):
                    # Still blocked: renew the park so no lane sends into
                    # the block, then fall through to the failure below.
                    self._park(_retry_after_seconds(resp))

            if rate_limit_header:
                lane.limiter.update_from_headers(resp.headers.get(rate_limit_header))

            if resp.status_code >= 400:
                log.warning(
                    "[%s] GET %s -> %s: %s",
                    self.source_name, url, resp.status_code, resp.text[:200],
                )
                return None, resp.status_code

            try:
                return resp.json(), resp.status_code
            except ValueError:
                log.warning("[%s] GET %s returned non-JSON body", self.source_name, url)
                # Status deliberately dropped: a 200 carrying HTML is an
                # edge/WAF interstitial, not an answer, and reporting the 200
                # would let get_json_strict treat it as one.
                return None, None


# ---------------------------------------------------------------------------
# Proxy lane self-check
# ---------------------------------------------------------------------------


def _parse_exit_ip(text: str) -> Optional[str]:
    """Pull an IP out of an echo endpoint body — JSON ({"ip":...}/{"origin":...})
    or plain text (first line)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, str):
            return data.strip()
        if isinstance(data, dict):
            for key in ("ip", "origin", "address", "query"):
                if data.get(key):
                    return str(data[key]).strip()
    except (ValueError, TypeError):
        pass
    return text.splitlines()[0].strip()


def probe_exit_ips(
    proxy_url: str,
    count: int,
    *,
    echo_url: str,
    timeout: float = 10.0,
) -> list[Optional[str]]:
    """Open `count` simultaneous connections through `proxy_url` and return
    each one's reported exit IP (None on failure).

    Verifies a connection-bound sticky proxy actually exposes `count` distinct
    exit IPs at once, before per-lane throttling trusts that it does. Fully
    self-contained — fresh sessions with their own pools, never touches the
    source clients — and never raises.
    """
    count = max(1, count)
    barrier = threading.Barrier(count)
    results: list[Optional[str]] = [None] * count

    def _worker(i: int) -> None:
        session = requests.Session()
        session.proxies = {"http": proxy_url, "https": proxy_url}
        try:
            # Align the connection opens so the proxy must hand out `count`
            # backends concurrently rather than reuse one.
            try:
                barrier.wait(timeout=timeout)
            except threading.BrokenBarrierError:
                pass
            resp = session.get(echo_url, timeout=(timeout, timeout))
            if resp.status_code == 200:
                results[i] = _parse_exit_ip(resp.text)
        except requests.RequestException:
            pass
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=count, thread_name_prefix="ipprobe") as ex:
        list(ex.map(_worker, range(count)))
    return results
