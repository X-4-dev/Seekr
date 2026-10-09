"""Keep beets' Discogs requests inside Discogs' rate limit instead of hitting it.

Discogs allows 60 requests per rolling minute per source IP (25 without a token) and
answers 429 beyond that. discogs_client's only answer is to back off: sleep a random
0..2^n seconds and retry, doubling n on every further 429. Those sleeps overshoot.
Measured by beettiming on the music server (beets 2.14.1, 2026-09-26, 2,450 albums):
2,400 429s and 59 minutes of backoff sleep, 30% of a 3.2h import whose bottleneck was
the metadata lookup.

This plugin paces every HTTP request discogs_client makes (backoff retries included)
against a rolling 60s window, as Discogs counts them: a request goes at once while
fewer than `limit - headroom` went in the last minute, otherwise it waits until the
oldest leaves the window. Discogs counts a request when it arrives, which this side
can't see, so each request's minute runs from when its response came back: never
earlier than its arrival, so a slow request can't let a later one in early. Bursts
stay fast; only the request that would be refused waits, and only as long as it
must. The limit is read from Discogs'
`X-Discogs-Ratelimit` header, so a missing token (25/min) is paced too. When
`X-Discogs-Ratelimit-Used` reports more requests than this process sent (a beet run
that just ended, another process on the same IP), the pacer counts those as well.
discogs_client's backoff stays in place for any 429 that still gets through.

Discogs counts per source IP, so with `proxy` set the requests go out over lanes
instead: one per exit of the sticky proxy rotator (a lane holds one connection,
and a connection keeps one exit IP), plus this host's own IP. Each lane has its
own pacer, fed by that IP's `X-Discogs-Ratelimit-Used`, so another client on the
same exit (Seekr's Discogs sync) is counted too. A request takes the free lane
whose budget allows it soonest. Lanes also keep their connection alive, where
discogs_client opens a new TLS connection per request. Discogs' second limiter,
keyed on IP and User-Agent, answers 429 with Retry-After and no ratelimit
headers, and has been seen across every exit at once: that parks every lane
until it expires (at most 15 minutes). A lane that cannot connect (the rotator
down, a dead exit) never reached Discogs, so the request is sent again on
another lane and that lane sits out for a minute; without this a rotator outage
would silently drop Discogs candidates.

Config (optional):

    discogspacer:
        headroom: 2      # requests per minute kept spare per IP, for network jitter
        proxy: ""        # e.g. http://100.64.10.14:3128; empty = this host's IP only
        lanes: 13        # proxied lanes, one per rotator exit
        direct_lane: yes # also send from this host's own IP
        user_agent: ""   # empty = beets' own; never put an account email in it
"""
import bisect
import threading
import time

from beets import logging
from beets.plugins import BeetsPlugin

_log = logging.getLogger("beets")

WINDOW = 60.0
DEFAULT_LIMIT = 60  # Discogs' authenticated limit, until a response says otherwise


class Pacer:
    """A rolling-window request budget shared by every thread in the process."""

    def __init__(self, headroom=2, limit=DEFAULT_LIMIT, clock=time.monotonic, sleep=None):
        self.headroom = headroom
        self.limit = limit
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        # Sorted. In flight: the send time; done: when the response came back.
        self._stamps = []

    def acquire(self):
        """Block until a request may be sent, and count it. Returns the slot, for
        settle()."""
        while True:
            slot, free_at, now = self.try_acquire()
            if slot is not None:
                return slot
            # Nothing is reserved while waiting: a request in flight may settle
            # meanwhile and push the free slot later, so look again on waking.
            # time.sleep is looked up here, not bound at import, so beettiming's timed
            # sleep records the wait (as "beetsplug.discogspacer.acquire").
            (self._sleep or time.sleep)(free_at - now)

    def try_acquire(self):
        """Count a request and return (slot, None, now) if one may go now, else
        (None, when one may, now) without counting anything."""
        with self._lock:
            now = self._clock()
            self._expire(now)
            budget = max(1, self.limit - self.headroom)
            # A slot is free once all but budget-1 of the stamps are a window old.
            free_at = now
            if len(self._stamps) >= budget:
                free_at = self._stamps[-budget] + WINDOW
            if free_at <= now:
                bisect.insort(self._stamps, now)
                return now, None, now
            return None, free_at, now

    def settle(self, slot):
        """The request sent in `slot` is over: count it from now."""
        with self._lock:
            i = bisect.bisect_left(self._stamps, slot)
            if i < len(self._stamps) and self._stamps[i] == slot:
                del self._stamps[i]
            bisect.insort(self._stamps, self._clock())

    def observe(self, headers):
        """Take Discogs' own view of this IP's budget from a response's headers."""
        limit = _int(headers.get("X-Discogs-Ratelimit"))
        used = _int(headers.get("X-Discogs-Ratelimit-Used"))
        with self._lock:
            if limit:
                self.limit = limit
            if used is None:
                return
            now = self._clock()
            self._expire(now)
            ours = bisect.bisect_right(self._stamps, now)
            for _ in range(used - ours):
                bisect.insort(self._stamps, now)

    def _expire(self, now):
        del self._stamps[:bisect.bisect_right(self._stamps, now - WINDOW)]


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def installed_pacer():
    from discogs_client import fetchers
    return getattr(fetchers.request, "pacer", None)


def install(headroom=2, user_agent=""):
    """Pace discogs_client's HTTP calls. Every fetcher sends through the `request`
    global of discogs_client.fetchers, beneath its backoff decorator, so retries
    are paced too."""
    from discogs_client import fetchers
    if installed_pacer() is not None:
        return installed_pacer()
    unpaced = fetchers.request
    pacer = Pacer(headroom=headroom)

    def request(*args, **kwargs):
        if user_agent:
            kwargs["headers"] = {**(kwargs.get("headers") or {}), "User-Agent": user_agent}
        slot = pacer.acquire()
        try:
            response = unpaced(*args, **kwargs)
        finally:
            # A request that timed out may still have reached Discogs.
            pacer.settle(slot)
        pacer.observe(response.headers)
        return response

    request.pacer = pacer
    fetchers.request = request
    return pacer


# --------------------------------------------------------------------------- lanes


class Lane:
    """One way out to Discogs: its own session (one kept-alive connection, so one
    exit IP behind a sticky proxy) and its own pacer (that IP's budget)."""

    def __init__(self, name, session, pacer):
        self.name = name
        self.session = session
        self.pacer = pacer
        self.busy = False
        self.benched_until = 0.0  # set when it could not connect (bench())


class LanePool:
    """Hands each request the free lane whose budget allows it soonest.

    A lane carries one request at a time, so its session keeps one connection
    and so one exit IP. A 429 from Discogs' second limiter (keyed on IP and
    User-Agent: Retry-After, no ratelimit headers) has been seen across every
    exit at once, so it parks every lane until it expires: sending into it only
    extends it."""

    def __init__(self, lanes, clock=time.monotonic, sleep=None):
        self.lanes = lanes
        self._clock = clock
        self._sleep = sleep
        self._cond = threading.Condition()
        self.parked_until = 0.0

    def borrow(self, avoid=()):
        """Block until a lane may send. Returns (lane, slot); give both back to
        give_back(). Lanes in `avoid`, and benched lanes, are used only when no
        other lane is left."""
        while True:
            with self._cond:
                now = self._clock()
                any_busy = any(lane.busy for lane in self.lanes)
                fresh = [lane for lane in self.lanes if lane not in avoid]
                usable = ([lane for lane in fresh if lane.benched_until <= now]
                          or fresh or self.lanes)
                if self.parked_until > now:
                    wait = self.parked_until - now
                else:
                    soonest = None
                    for lane in usable:
                        if lane.busy:
                            continue
                        slot, free_at, _ = lane.pacer.try_acquire()
                        if slot is not None:
                            lane.busy = True
                            return lane, slot
                        soonest = free_at if soonest is None else min(soonest, free_at)
                    if soonest is None:
                        # Every lane is carrying a request: wait for one back.
                        self._cond.wait()
                        continue
                    wait = soonest - now
                if any_busy:
                    # A lane coming back may be free sooner: wake on it too.
                    self._cond.wait(max(wait, 0.0))
                    continue
            # Every lane idle and waiting on its budget (or a park): sleep
            # outside the lock, through time.sleep so beettiming records it.
            (self._sleep or time.sleep)(max(wait, 0.0))

    def give_back(self, lane, slot, response=None):
        lane.pacer.settle(slot)
        if response is not None:
            lane.pacer.observe(response.headers)
            if response.status_code == 429 and not _int(
                    response.headers.get("X-Discogs-Ratelimit")):
                self.park(_retry_after(response.headers))
        with self._cond:
            lane.busy = False
            self._cond.notify()

    def bench(self, lane, seconds):
        """Take `lane` out of use for `seconds` (it could not connect)."""
        with self._cond:
            lane.benched_until = self._clock() + seconds
            self._cond.notify_all()

    def park(self, seconds):
        """Hold every lane for `seconds` from now. Only ever extends a park."""
        with self._cond:
            self.parked_until = max(self.parked_until, self._clock() + seconds)


MAX_PARK = 900.0
# How long a lane that could not connect (proxy down, exit dead) sits out.
BENCH = 60.0


def _never_sent(exc):
    """True when the request failed before reaching Discogs (the proxy or the
    connection could not be set up), so sending it again can't double it."""
    import requests
    from urllib3.exceptions import NewConnectionError

    if isinstance(exc, (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout)):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError) and exc.args:
        return isinstance(getattr(exc.args[0], "reason", None), NewConnectionError)
    return False


def _retry_after(headers):
    """Retry-After in seconds: 60 when absent or unparseable, within [1, MAX_PARK]
    (392 has been seen; a bigger value would stall the whole import)."""
    seconds = _int(headers.get("Retry-After"))
    return float(min(max(seconds if seconds is not None else 60, 1), MAX_PARK))


def _lane_session(proxy):
    import requests
    from requests.adapters import HTTPAdapter

    session = requests.Session()
    # One connection per lane: behind the rotator, one connection is one exit.
    adapter = HTTPAdapter(pool_connections=1, pool_maxsize=1)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    return session


def installed_pool():
    from discogs_client import fetchers
    return getattr(fetchers.request, "pool", None)


def install_lanes(proxy, lanes, direct=True, headroom=2, user_agent=""):
    """Send discogs_client's requests over `lanes` proxied lanes (one per exit of
    the sticky rotator at `proxy`) plus, with `direct`, one from this host's own
    IP, each paced to one IP's budget. Retries go through it too (it replaces
    the `request` global beneath discogs_client's backoff)."""
    from discogs_client import fetchers
    if installed_pool() is not None:
        return installed_pool()
    built = []
    if direct:
        built.append(Lane("direct", _lane_session(None), Pacer(headroom=headroom)))
    for n in range(lanes):
        built.append(Lane(f"proxy-{n + 1}", _lane_session(proxy), Pacer(headroom=headroom)))
    if not built:
        raise ValueError("no lanes: set lanes above 0 or keep direct_lane")
    pool = LanePool(built)

    def request(method, url, **kwargs):
        if user_agent:
            kwargs["headers"] = {**(kwargs.get("headers") or {}), "User-Agent": user_agent}
        tried = []
        while True:
            lane, slot = pool.borrow(avoid=tried)
            response = None
            try:
                # Per request, per attempt (a retry may go out on the direct
                # lane): requests ranks HTTP(S)_PROXY from the environment
                # above session.proxies, but below these. Left to the session,
                # every lane would leave through that one proxy.
                attempt = dict(kwargs)
                if lane.session.proxies:
                    attempt["proxies"] = dict(lane.session.proxies)
                response = lane.session.request(method=method, url=url, **attempt)
                return response
            except Exception as exc:
                # A lane that can't connect (rotator down, dead exit) never
                # reached Discogs: bench it and send on another lane, once per
                # lane, rather than lose the candidate.
                if not _never_sent(exc) or len(tried) + 1 >= len(pool.lanes):
                    raise
                pool.bench(lane, BENCH)
                tried.append(lane)
                # The exception text carries the URL and so the token: name only.
                _log.warning("discogspacer: Discogs lane {} could not connect ({}); "
                             "benched for {:.0f}s, retrying on another lane",
                             lane.name, type(exc).__name__, BENCH)
            finally:
                # A request that failed may still have reached Discogs: settle it.
                pool.give_back(lane, slot, response)

    request.pool = pool
    fetchers.request = request
    return pool


class DiscogsPacer(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({
            "headroom": 2,
            # The proxy rotator, e.g. http://100.64.10.14:3128. Empty: every
            # request goes from this host's IP, paced as one budget (as before).
            "proxy": "",
            "lanes": 13,          # proxied lanes: one per rotator exit
            "direct_lane": True,  # also send from this host's own IP
            "user_agent": "",     # empty: discogs_client's (beets') own
        })
        headroom = self.config["headroom"].get(int)
        proxy = self.config["proxy"].as_str().strip()
        user_agent = self.config["user_agent"].as_str().strip()
        try:
            if proxy:
                try:
                    pool = install_lanes(
                        proxy, self.config["lanes"].get(int),
                        direct=self.config["direct_lane"].get(bool), headroom=headroom,
                        user_agent=user_agent)
                    self._log.debug("Discogs over {} lanes", len(pool.lanes))
                    return
                except ValueError as exc:
                    self._log.warning("Discogs lanes not set up ({}); pacing one IP", exc)
            install(headroom=headroom, user_agent=user_agent)
        except (ImportError, AttributeError) as exc:
            # A discogs_client without the `request` global this relies on.
            self._log.warning("not pacing Discogs requests: {}", exc)
