"""In-memory cache for mirror lookups and browses.

Measured under a heavy beets run (2026-09-18): 359 of 2,240 mirror lookups
(16%) repeated a release already fetched -- most within ~22s (beets
re-fetching an album's candidates), the rest ~50 min later. Each costs the
mirror ~0.2s of Perl + Postgres work at a time it peaks near 90% CPU.

Bounded by BYTES (a full release with inc= runs 40-60KB) and by age: the
mirror replicates daily, so an answer an hour old is as fresh as the mirror
itself. Only 200s are stored.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from forwarder.app import Forwarder
from forwarder.cache import SearchCache
from forwarder.config import Config
from forwarder.lookup_cache import LookupCache, lookup_key
from forwarder.metrics import Metrics

MBID = "76df3287-6cda-33eb-8e9a-044b5e15ffdd"
MBID2 = "1d6b086a-aca2-4511-8dfc-789b560ae3fb"


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class LookupCacheTest(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self.cache = LookupCache(max_bytes=100, ttl=60, now=self.clock)

    def test_put_then_get(self):
        self.cache.put("a", b"x" * 10)
        self.assertEqual(self.cache.get("a"), b"x" * 10)

    def test_miss(self):
        self.assertIsNone(self.cache.get("nope"))

    def test_entries_expire(self):
        self.cache.put("a", b"x")
        self.clock.t += 61
        self.assertIsNone(self.cache.get("a"))
        self.assertEqual(self.cache.bytes, 0, "an expired entry must release its bytes")

    def test_least_recently_used_is_evicted_by_bytes(self):
        for key in "abcd":                  # 4 x 25 = 100, exactly full
            self.cache.put(key, b"x" * 25)
        self.cache.get("a")                 # a is now more recent than b
        self.cache.put("e", b"x" * 25)      # 125 > 100: evict the LRU, b
        self.assertIsNotNone(self.cache.get("a"))
        self.assertIsNone(self.cache.get("b"))
        self.assertIsNotNone(self.cache.get("e"))
        self.assertEqual(self.cache.bytes, 100)

    def test_an_entry_too_big_for_its_share_is_not_stored(self):
        # One huge body must not flush every other entry out.
        self.cache.put("a", b"x" * 10)
        self.cache.put("huge", b"x" * 60)   # over a quarter of capacity
        self.assertIsNone(self.cache.get("huge"))
        self.assertIsNotNone(self.cache.get("a"))

    def test_replacing_a_key_does_not_leak_bytes(self):
        self.cache.put("a", b"x" * 20)
        self.cache.put("a", b"x" * 10)
        self.assertEqual(self.cache.bytes, 10)

    def test_zero_capacity_disables(self):
        off = LookupCache(max_bytes=0, ttl=60)
        off.put("a", b"x")
        self.assertIsNone(off.get("a"))

    def test_concurrent_use_keeps_the_byte_count_consistent(self):
        cache = LookupCache(max_bytes=10_000, ttl=60)

        def worker(n):
            for i in range(300):
                cache.put(f"{n}-{i % 50}", b"x" * (i % 97 + 1))
                cache.get(f"{n}-{(i * 7) % 50}")

        ts = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(cache.bytes, sum(len(v) for _, v in cache._entries.values()))
        self.assertLessEqual(cache.bytes, 10_000)


class LookupKeyTest(unittest.TestCase):
    def test_param_order_does_not_matter(self):
        self.assertEqual(lookup_key(f"/ws/2/release/{MBID}", "inc=a&fmt=json"),
                         lookup_key(f"/ws/2/release/{MBID}", "fmt=json&inc=a"))

    def test_different_ids_and_params_differ(self):
        base = lookup_key(f"/ws/2/release/{MBID}", "inc=a")
        self.assertNotEqual(base, lookup_key(f"/ws/2/release/{MBID2}", "inc=a"))
        self.assertNotEqual(base, lookup_key(f"/ws/2/release/{MBID}", "inc=b"))
        # fmt changes the body (json vs xml), so it is part of the key.
        self.assertNotEqual(lookup_key(f"/ws/2/release/{MBID}", "fmt=json"),
                            lookup_key(f"/ws/2/release/{MBID}", "fmt=xml"))


class _Mirror:
    def __init__(self, status=200):
        self.status = status
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        outer = self

        class _R:
            status_code = outer.status
            content = b'{"id":"x"}'

        return _R()


class _NoUpstream:
    def search(self, *a, **k):
        return 200, b'{"count":1}'


def _call(app, path, query=""):
    got = {}

    def start_response(status, headers):
        got["status"] = status

    body = b"".join(app({"PATH_INFO": path, "QUERY_STRING": query,
                         "REQUEST_METHOD": "GET", "REMOTE_ADDR": "x",
                         "HTTP_USER_AGENT": "beets/2.12.0"}, start_response))
    return got["status"], body


class ForwarderWiringTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg = Config.from_env({"MBF_CACHE_PATH": str(Path(self._tmp.name) / "c.db")})
        self.search_cache = SearchCache(self.cfg.cache_path, 60, 60)
        self.metrics = Metrics()
        self.mirror = _Mirror()
        self.app = Forwarder(self.cfg, self.search_cache, _NoUpstream(), self.metrics,
                             mirror_session=self.mirror)

    def tearDown(self):
        self.search_cache.close()
        self._tmp.cleanup()

    def test_a_repeated_lookup_is_served_from_memory(self):
        a = _call(self.app, f"/ws/2/release/{MBID}", "inc=recordings&fmt=json")
        b = _call(self.app, f"/ws/2/release/{MBID}", "fmt=json&inc=recordings")
        self.assertEqual(a, b)
        self.assertEqual(self.mirror.calls, 1)
        self.assertIn('route="lookup_cache"', self.metrics.render())

    def test_browses_are_cached_too(self):
        _call(self.app, "/ws/2/release-group", f"artist={MBID}&limit=100")
        _call(self.app, "/ws/2/release-group", f"artist={MBID}&limit=100")
        self.assertEqual(self.mirror.calls, 1)

    def test_errors_are_not_cached(self):
        self.mirror.status = 404
        _call(self.app, f"/ws/2/release/{MBID}")
        _call(self.app, f"/ws/2/release/{MBID}")
        self.assertEqual(self.mirror.calls, 2)

    def test_unknown_shapes_are_not_cached(self):
        _call(self.app, "/ws/2/release", "")
        _call(self.app, "/ws/2/release", "")
        self.assertEqual(self.mirror.calls, 2)

    def test_it_can_be_turned_off(self):
        cfg = Config.from_env({"MBF_CACHE_PATH": self.cfg.cache_path,
                               "MBF_LOOKUP_CACHE_MB": "0"})
        app = Forwarder(cfg, self.search_cache, _NoUpstream(), Metrics(),
                        mirror_session=self.mirror)
        _call(app, f"/ws/2/release/{MBID}")
        _call(app, f"/ws/2/release/{MBID}")
        self.assertEqual(self.mirror.calls, 2)

    def test_config_defaults(self):
        cfg = Config.from_env({})
        self.assertEqual(cfg.lookup_cache_mb, 64)
        self.assertEqual(cfg.lookup_cache_ttl, 3600)


if __name__ == "__main__":
    unittest.main()
