"""forwarder/cache.py - the SQLite search cache.

n_hits selects which TTL applies; it never changes what is served. A cached
empty result is returned as the same valid document upstream gave us.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from forwarder.cache import SearchCache, count_hits


class _Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


class SearchCacheTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.clock = _Clock()
        self.cache = SearchCache(
            str(Path(self._tmp.name) / "c.db"),
            ttl_positive=7 * 86400,
            ttl_negative=86400,
            now=self.clock,
        )

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_miss_returns_none(self):
        self.assertIsNone(self.cache.get("nope"))

    def test_roundtrip(self):
        self.cache.put("k", b'{"count":3}', n_hits=3)
        self.assertEqual(self.cache.get("k"), b'{"count":3}')

    def test_positive_entry_expires_after_positive_ttl(self):
        self.cache.put("k", b'{"count":3}', n_hits=3)
        self.clock.t += 7 * 86400 - 1
        self.assertIsNotNone(self.cache.get("k"))
        self.clock.t += 2
        self.assertIsNone(self.cache.get("k"))

    def test_negative_entry_expires_after_the_shorter_ttl(self):
        self.cache.put("k", b'{"count":0}', n_hits=0)
        self.clock.t += 86400 - 1
        self.assertIsNotNone(self.cache.get("k"))
        self.clock.t += 2
        self.assertIsNone(self.cache.get("k"))

    def test_negative_entry_serves_its_stored_body_not_a_synthetic_empty(self):
        self.cache.put("k", b'{"count":0,"releases":[]}', n_hits=0)
        self.assertEqual(self.cache.get("k"), b'{"count":0,"releases":[]}')

    def test_put_replaces_an_existing_key(self):
        self.cache.put("k", b"old", n_hits=1)
        self.cache.put("k", b"new", n_hits=2)
        self.assertEqual(self.cache.get("k"), b"new")

    def test_prune_removes_expired_rows(self):
        self.cache.put("a", b"x", n_hits=1)
        self.clock.t += 8 * 86400
        self.cache.put("b", b"y", n_hits=1)
        removed = self.cache.prune()
        self.assertEqual(removed, 1)
        self.assertIsNone(self.cache.get("a"))
        self.assertIsNotNone(self.cache.get("b"))

    def test_prune_trims_to_max_rows_oldest_first(self):
        for i in range(5):
            self.cache.put(f"k{i}", b"v", n_hits=1)
            self.clock.t += 1
        self.cache.prune(max_rows=2)
        # The two most recent survive; the three oldest are gone.
        self.assertIsNotNone(self.cache.get("k4"))
        self.assertIsNotNone(self.cache.get("k3"))
        self.assertIsNone(self.cache.get("k0"))

    def test_survives_reopen(self):
        self.cache.put("k", b"v", n_hits=1)
        path = self.cache.path
        self.cache.close()
        reopened = SearchCache(path, 7 * 86400, 86400, now=self.clock)
        try:
            self.assertEqual(reopened.get("k"), b"v")
        finally:
            reopened.close()


class CountHitsTest(unittest.TestCase):
    def test_reads_count_field(self):
        self.assertEqual(count_hits(b'{"count":42,"releases":[]}'), 42)

    def test_zero_count(self):
        self.assertEqual(count_hits(b'{"count":0,"releases":[]}'), 0)

    def test_unparseable_body_counts_as_a_hit(self):
        # Treat as positive: a body we cannot parse must not get the short
        # negative TTL and be refetched hourly.
        self.assertEqual(count_hits(b"not json"), 1)

    def test_missing_count_field_counts_as_a_hit(self):
        self.assertEqual(count_hits(b'{"releases":[]}'), 1)

    def test_musicbrainz_busy_body_is_not_scored_zero(self):
        # The 'server busy' body has no `count`, so it scores 1 -- i.e. it would
        # be stored with the LONG TTL if it ever reached the cache. It must not,
        # and the app's 200-only rule is what guarantees that (see the app tests).
        busy = (b'{"error": "The MusicBrainz web server is currently busy. '
                b'Please try again later."}')
        self.assertEqual(count_hits(busy), 1)


if __name__ == "__main__":
    unittest.main()
