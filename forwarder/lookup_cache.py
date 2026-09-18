"""forwarder/lookup_cache.py - in-memory cache for mirror lookups and browses.

Measured under a heavy beets run (2026-09-18): 16% of mirror lookups repeated
a release already fetched, most within ~22s (beets re-fetching an album's
candidates) and the rest ~50 min later. Each repeat costs the mirror ~0.2s of
work at a time it peaks near 90% CPU.

Unlike SearchCache this lives in memory: a lookup is cheap to redo, so losing
the cache on restart costs little, and it keeps disk I/O off the hot path.
Bounded by BYTES, since a full release with inc= runs 40-60KB, and by age: the
mirror replicates daily, so an answer an hour old is as fresh as the mirror.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode


def lookup_key(path: str, query_string: str) -> str:
    """Path plus the parameters in a stable order. fmt stays in: json and xml
    are different bodies."""
    params = sorted(parse_qsl(query_string, keep_blank_values=True))
    return f"{path}?{urlencode(params)}"


class LookupCache:
    """A thread-safe LRU of response bodies, bounded by total bytes and age.

    max_bytes <= 0 disables it. A body larger than a quarter of the capacity
    is not stored, so one huge response cannot flush every other entry.
    """

    def __init__(self, max_bytes: int, ttl: float,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._max = max(0, int(max_bytes))
        self._ttl = ttl
        self._now = now
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, tuple[float, bytes]]" = OrderedDict()
        self.bytes = 0

    def get(self, key: str) -> Optional[bytes]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            stored_at, body = entry
            if self._now() - stored_at > self._ttl:
                self._drop(key)
                return None
            self._entries.move_to_end(key)
            return body

    def put(self, key: str, body: bytes) -> None:
        if self._max == 0 or len(body) > self._max // 4:
            return
        with self._lock:
            if key in self._entries:
                self._drop(key)
            self._entries[key] = (self._now(), body)
            self.bytes += len(body)
            while self.bytes > self._max:
                self._drop(next(iter(self._entries)))

    def _drop(self, key: str) -> None:
        _, body = self._entries.pop(key)
        self.bytes -= len(body)
