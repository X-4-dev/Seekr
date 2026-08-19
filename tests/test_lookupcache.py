"""Tests for sources/lookupcache.py.

Identifier lookups are asked twice by construction: Stage 2 corroboration
re-resolves a reference release against a second source, and the track bridge
feeds a recovered ISRC straight back into the Stage 1 routes. Against
MusicBrainz's 1 req/s per-IP floor an uncached identification pass costs
roughly double what it needs to, so this cache is a request budget control
rather than a micro-optimisation.

The behaviours that matter and would each be a silent bug:
  * a negative answer is cached (a miss costs the same request as a hit);
  * an EXCEPTION is never cached (remembering a 503 turns one outage into a
    permanent refusal, which is the failure mode the whole layer exists to
    prevent);
  * two sources never share a namespace (musicbrainz.release_by_isrc and
    deezer.track_by_isrc take the same argument and mean different things);
  * a caller mutating a result cannot poison later hits.
"""

from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from sources.lookupcache import cached_lookup, clear_all_caches


class _Fake:
    source_name = "fake"

    def __init__(self):
        self.calls = 0

    @cached_lookup(ttl_seconds=100)
    def lookup(self, key):
        self.calls += 1
        return {"key": key, "nested": [{"n": 1}]}

    @cached_lookup(ttl_seconds=100)
    def missing(self, key):
        self.calls += 1
        return None

    @cached_lookup(ttl_seconds=100)
    def listy(self, key):
        self.calls += 1
        return [{"k": key}]

    @cached_lookup(ttl_seconds=100)
    def boom(self, key):
        self.calls += 1
        raise RuntimeError("503")


class _Other(_Fake):
    source_name = "other"


class CachedLookupTest(unittest.TestCase):
    def setUp(self):
        clear_all_caches()

    def test_second_call_is_served_from_cache(self):
        f = _Fake()
        self.assertEqual(f.lookup("a")["key"], "a")
        self.assertEqual(f.lookup("a")["key"], "a")
        self.assertEqual(f.calls, 1)

    def test_distinct_args_are_distinct_entries(self):
        f = _Fake()
        f.lookup("a")
        f.lookup("b")
        self.assertEqual(f.calls, 2)

    def test_keyword_args_participate_in_the_key(self):
        class _Kw(_Fake):
            @cached_lookup(ttl_seconds=100)
            def q(self, term, limit=10):
                self.calls += 1
                return {"term": term, "limit": limit}

        k = _Kw()
        k.q("x", limit=5)
        k.q("x", limit=10)
        self.assertEqual(k.calls, 2)

    def test_none_is_cached_too(self):
        """Stage 1 asks constantly about keys a source does not hold, and a
        negative answer costs exactly the same request as a positive one."""
        f = _Fake()
        self.assertIsNone(f.missing("a"))
        self.assertIsNone(f.missing("a"))
        self.assertEqual(f.calls, 1)

    def test_exceptions_are_not_cached(self):
        """An outage must be retried. Caching a SourceUnavailable would turn
        one 503 into a permanent refusal for that identifier."""
        f = _Fake()
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                f.boom("a")
        self.assertEqual(f.calls, 3)

    def test_entries_expire(self):
        f = _Fake()
        with patch("sources.lookupcache.time.monotonic", return_value=0.0):
            f.lookup("a")
        with patch("sources.lookupcache.time.monotonic", return_value=99.0):
            f.lookup("a")
        self.assertEqual(f.calls, 1, "should still be within the 100s TTL")
        with patch("sources.lookupcache.time.monotonic", return_value=101.0):
            f.lookup("a")
        self.assertEqual(f.calls, 2, "should have expired past the TTL")

    def test_two_sources_do_not_share_a_namespace(self):
        a, b = _Fake(), _Other()
        a.lookup("k")
        b.lookup("k")
        self.assertEqual(a.calls, 1)
        self.assertEqual(b.calls, 1)

    def test_two_instances_of_one_source_share(self):
        """The cache is keyed on the SOURCE, not the client object: two
        clients pointed at MusicBrainz asking the same ISRC should cost one
        request, and pinning `self` in the key would keep every client alive
        for the process lifetime."""
        a, b = _Fake(), _Fake()
        a.lookup("k")
        b.lookup("k")
        self.assertEqual(a.calls, 1)
        self.assertEqual(b.calls, 0)

    def test_mutating_a_result_does_not_poison_the_cache(self):
        """A2b retitles incoming records in place. If callers shared one dict
        the second reader would see the first one's edits."""
        f = _Fake()
        first = f.lookup("a")
        first["key"] = "CLOBBERED"
        first["nested"][0]["n"] = 999
        second = f.lookup("a")
        self.assertEqual(second["key"], "a")
        self.assertEqual(second["nested"][0]["n"], 1)

    def test_mutating_a_cached_list_does_not_poison_it(self):
        f = _Fake()
        first = f.listy("a")
        first.append({"k": "extra"})
        self.assertEqual(len(f.listy("a")), 1)

    def test_clear_all_caches_drops_everything(self):
        f = _Fake()
        f.lookup("a")
        clear_all_caches()
        f.lookup("a")
        self.assertEqual(f.calls, 2)

    def test_maxsize_is_enforced(self):
        class _Small:
            source_name = "small"

            def __init__(self):
                self.calls = 0

            @cached_lookup(ttl_seconds=100, maxsize=8)
            def go(self, key):
                self.calls += 1
                return {"key": key}

        s = _Small()
        for i in range(40):
            s.go(i)
        self.assertEqual(s.calls, 40)
        # Nothing asserted about WHICH entries survived -- only that the
        # cache did not grow without bound.
        from sources.lookupcache import _CACHES
        self.assertTrue(all(len(c) <= 8 for c in _CACHES))

    def test_concurrent_callers_do_not_corrupt_the_cache(self):
        f = _Fake()
        errors = []

        def hammer():
            try:
                for i in range(100):
                    f.lookup(i % 5)
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=hammer) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # 5 distinct keys; concurrent misses may duplicate work but must not
        # exceed one call per thread per key.
        self.assertLessEqual(f.calls, 20)
        self.assertGreaterEqual(f.calls, 5)

    def test_wraps_preserves_the_method_name(self):
        self.assertEqual(_Fake.lookup.__name__, "lookup")


if __name__ == "__main__":
    unittest.main()
