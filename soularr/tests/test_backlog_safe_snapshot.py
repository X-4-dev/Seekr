"""_safe_set must not answer "empty" when it means "I could not tell".

It snapshots no_match_ids / failed_grab — containers the driver thread mutates
while the refresher thread reads them — by retrying past CPython's "set changed
size during iteration". On exhaustion it used to return set(), and an empty
snapshot is indistinguishable from "nothing has been accounted this run", which
is exactly wrong at both call sites:

  - _refresh_backlog_once drops `accounted` from `exclude`, so albums the
    pipeline has just failed or given up on are immediately re-queued into the
    backlog and re-downloaded — the thing that comment says it prevents;
  - _resolve_stale_failures classifies every failure as a TRANSFER failure
    rather than a no-match, sending it down the denylist/purge path instead.

This mirrors the reasoning already applied one function away, where get_records
is called with raise_on_error=True because its default empty-list failure mode
"is indistinguishable from a genuinely empty wanted list" and would evict the
whole backlog. Raising lands in _backlog_refresher's catch, which leaves the
backlog untouched and retries next interval.
"""

import unittest

from soularr import backlog as backlog_mod


class SafeSetTest(unittest.TestCase):
    def test_returns_the_snapshot_when_it_can(self):
        self.assertEqual(backlog_mod._safe_set(lambda: {1, 2}), {1, 2})

    def test_retries_past_a_transient_concurrent_mutation(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 5:
                raise RuntimeError("set changed size during iteration")
            return {7}

        self.assertEqual(backlog_mod._safe_set(flaky), {7})
        self.assertEqual(calls["n"], 5)

    def test_raises_rather_than_reporting_an_empty_snapshot(self):
        def always_racing():
            raise RuntimeError("set changed size during iteration")

        with self.assertRaises(RuntimeError):
            backlog_mod._safe_set(always_racing)

    def test_an_unrelated_error_is_not_swallowed_either(self):
        def broken():
            raise ValueError("not a race")

        with self.assertRaises(ValueError):
            backlog_mod._safe_set(broken)


if __name__ == "__main__":
    unittest.main()
