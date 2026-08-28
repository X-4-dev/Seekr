"""forwarder/cache.py - persistent cache for upstream search responses.

Only searches are cached. Lookups and browses come from the local mirror and are
already free, so caching them would add staleness for no gain.

Split TTLs follow art_cache.py's NEGATIVE_TTL idiom: a query that returned
nothing is exactly the one worth retrying sooner, because the release may since
have been added to MusicBrainz. Under a single TTL those albums -- the ones that
park in needs-review -- would stay un-findable for the full week after
MusicBrainz learns about them.

Only 200 responses may be stored. That rule is what stops musicbrainz.org's
"server busy" body (valid JSON, no `count` field, so count_hits scores it 1)
from being cached as a positive entry for seven days.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Callable, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS search_cache (
  key        TEXT PRIMARY KEY,
  body       BLOB NOT NULL,
  n_hits     INTEGER NOT NULL,
  fetched_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS search_cache_fetched ON search_cache(fetched_at);
"""


def count_hits(body: bytes) -> int:
    """Hit count from a MusicBrainz search response.

    Anything unparseable counts as a hit: a body we cannot read must not be
    given the short negative TTL and refetched every hour.
    """
    try:
        doc = json.loads(body)
    except Exception:
        return 1
    if not isinstance(doc, dict):
        return 1
    value = doc.get("count")
    return value if isinstance(value, int) else 1


class SearchCache:
    def __init__(
        self,
        path: str,
        ttl_positive: int,
        ttl_negative: int,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self._ttl_positive = ttl_positive
        self._ttl_negative = ttl_negative
        self._now = now
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def _ttl_for(self, n_hits: int) -> int:
        return self._ttl_negative if n_hits == 0 else self._ttl_positive

    def get(self, key: str) -> Optional[bytes]:
        with self._lock:
            row = self._conn.execute(
                "SELECT body, n_hits, fetched_at FROM search_cache WHERE key=?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        body, n_hits, fetched_at = row
        if self._now() - fetched_at > self._ttl_for(n_hits):
            return None
        return body

    def put(self, key: str, body: bytes, n_hits: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO search_cache(key, body, n_hits, fetched_at)"
                " VALUES (?,?,?,?)",
                (key, body, n_hits, int(self._now())),
            )
            self._conn.commit()

    def prune(self, max_rows: int = 50_000) -> int:
        """Drop expired rows, then the oldest rows beyond max_rows."""
        now = int(self._now())
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM search_cache WHERE"
                " (n_hits = 0 AND ? - fetched_at > ?)"
                " OR (n_hits != 0 AND ? - fetched_at > ?)",
                (now, self._ttl_negative, now, self._ttl_positive),
            )
            removed = cur.rowcount or 0
            cur = self._conn.execute(
                "DELETE FROM search_cache WHERE key IN ("
                "  SELECT key FROM search_cache ORDER BY fetched_at DESC"
                "  LIMIT -1 OFFSET ?)",
                (max_rows,),
            )
            removed += cur.rowcount or 0
            self._conn.commit()
        return removed

    def close(self) -> None:
        with self._lock:
            self._conn.close()
