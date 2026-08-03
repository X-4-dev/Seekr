"""lookupcache.py - process-local TTL cache for identifier lookups.

Stage 2 corroboration asks the same ISRC twice by construction, and the track
bridge feeds a recovered ISRC straight back into the Stage 1 routes. Against
MusicBrainz's 1 req/s per-IP floor an uncached identification pass costs
roughly double the requests it needs, so this is a budget control rather than
a micro-optimisation.

Deliberately NOT functools.lru_cache:
  * it has no TTL, and a negative answer must expire -- an editor adding a
    missing URL relationship is exactly the re-entrancy the design depends on
    to turn today's refusal into tomorrow's proof;
  * keying on `self` would pin every client instance for the process
    lifetime, and would stop two clients pointed at one source from sharing.

Two rules here are correctness, not policy:

  * An EXCEPTION is never cached. SourceUnavailable means "the source did not
    answer"; remembering it would turn one 503 into a permanent refusal for
    that identifier, which is the precise failure this whole layer exists to
    prevent.

  * Results are copied in and out. A cached dict is one shared object, so a
    caller that mutates what it got back would silently rewrite the answer
    every later caller sees.
"""

from __future__ import annotations

import copy
import functools
import threading
import time
from typing import Any, Callable

# Every cache created by the decorator, so clear_all_caches can reach them.
# Appended to at import time (decorators run at class-body evaluation), so
# the list is stable by the time any lookup runs.
_LOCK = threading.Lock()
_CACHES: list[dict] = []


def clear_all_caches() -> None:
    """Drop every entry in every lookup cache.

    For tests, and for a forced re-verification pass: A8 re-runs
    identification over refused and provisional ids precisely because the
    answer may have changed, so it must not be served yesterday's.
    """
    with _LOCK:
        for cache in _CACHES:
            cache.clear()


def cached_lookup(
    ttl_seconds: int = 3600, maxsize: int = 8192,
) -> Callable:
    """Cache a client lookup on (source_name, method, args) for `ttl_seconds`.

    Applied to methods whose result depends only on their arguments and the
    remote source's state — the Stage 1, Stage 1b and bridge lookups. Not
    applied to anything that writes, paginates a live listing, or depends on
    client state.
    """
    def decorator(func: Callable) -> Callable:
        cache: dict[tuple, tuple[float, Any]] = {}
        with _LOCK:
            _CACHES.append(cache)

        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            key = (
                getattr(self, "source_name", type(self).__name__),
                func.__name__,
                args,
                tuple(sorted(kwargs.items())),
            )
            now = time.monotonic()

            with _LOCK:
                hit = cache.get(key)
                if hit is not None and hit[0] > now:
                    return copy.deepcopy(hit[1])

            # Called OUTSIDE the lock: these are HTTP calls taking up to
            # seconds, and holding the lock across them would serialize every
            # lookup in the process. Two threads missing the same key
            # concurrently duplicate one request, which is cheaper than that.
            value = func(self, *args, **kwargs)

            with _LOCK:
                if len(cache) >= maxsize:
                    _evict(cache, now, maxsize)
                cache[key] = (now + ttl_seconds, copy.deepcopy(value))
            return value

        return wrapper
    return decorator


def _evict(cache: dict, now: float, maxsize: int) -> None:
    """Make room: drop everything already expired, then the oldest quarter if
    that freed nothing.

    Not an exact LRU. Tracking recency would need a second structure and a
    write on every read, and these caches live for one identification pass —
    the cost of occasionally evicting a still-useful entry is one request.
    """
    expired = [k for k, (expires_at, _) in cache.items() if expires_at <= now]
    for k in expired:
        del cache[k]
    if len(cache) >= maxsize:
        oldest = sorted(cache, key=lambda k: cache[k][0])[:max(1, maxsize // 4)]
        for k in oldest:
            del cache[k]
