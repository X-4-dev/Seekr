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

Discogs counts per source IP. If Discogs traffic is ever sent through the proxy
rotator (13 exits, each with its own 60/min), this plugin would throttle it to one
IP's budget: take it out of `plugins:` then.

Config (optional):

    discogspacer:
        headroom: 2    # requests per minute kept spare, for network jitter
"""
import bisect
import threading
import time

from beets.plugins import BeetsPlugin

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
                    return now
            # Nothing is reserved while waiting: a request in flight may settle
            # meanwhile and push the free slot later, so look again on waking.
            # time.sleep is looked up here, not bound at import, so beettiming's timed
            # sleep records the wait (as "beetsplug.discogspacer.acquire").
            (self._sleep or time.sleep)(free_at - now)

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


def install(headroom=2):
    """Pace discogs_client's HTTP calls. Every fetcher sends through the `request`
    global of discogs_client.fetchers, beneath its backoff decorator, so retries
    are paced too."""
    from discogs_client import fetchers
    if installed_pacer() is not None:
        return installed_pacer()
    unpaced = fetchers.request
    pacer = Pacer(headroom=headroom)

    def request(*args, **kwargs):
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


class DiscogsPacer(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"headroom": 2})
        try:
            install(headroom=self.config["headroom"].get(int))
        except (ImportError, AttributeError) as exc:
            # A discogs_client without the `request` global this relies on.
            self._log.warning("not pacing Discogs requests: {}", exc)
