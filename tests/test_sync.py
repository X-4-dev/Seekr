"""Smoke tests for sync.py — parse_duration and _clamp_workers.

These are the validators behind /sync's ?skip_synced_within=… and
?workers=… query params. A regression that accepts a bad duration or
miscomputes worker bounds would silently change behaviour of every
full-sync invocation."""

from __future__ import annotations

import unittest
from datetime import timedelta

from sync import MAX_PARALLEL_ARTISTS, _clamp_workers, parse_duration


class ParseDurationTest(unittest.TestCase):
    def test_each_unit(self):
        self.assertEqual(parse_duration("45s"), timedelta(seconds=45))
        self.assertEqual(parse_duration("30m"), timedelta(minutes=30))
        self.assertEqual(parse_duration("12h"), timedelta(hours=12))
        self.assertEqual(parse_duration("7d"), timedelta(days=7))
        self.assertEqual(parse_duration("2w"), timedelta(weeks=2))

    def test_whitespace_tolerated(self):
        self.assertEqual(parse_duration("  7d  "), timedelta(days=7))

    def test_uppercase_unit(self):
        self.assertEqual(parse_duration("7D"), timedelta(days=7))

    def test_bare_integer_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("7")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("")

    def test_bad_unit_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("7x")

    def test_garbage_rejected(self):
        with self.assertRaises(ValueError):
            parse_duration("seven days")


class ClampWorkersTest(unittest.TestCase):
    def test_within_range_unchanged(self):
        self.assertEqual(_clamp_workers(4), 4)
        self.assertEqual(_clamp_workers(1), 1)
        self.assertEqual(_clamp_workers(MAX_PARALLEL_ARTISTS), MAX_PARALLEL_ARTISTS)

    def test_below_floor_clamped_to_one(self):
        self.assertEqual(_clamp_workers(0), 1)
        self.assertEqual(_clamp_workers(-5), 1)

    def test_above_ceiling_clamped_to_max(self):
        self.assertEqual(_clamp_workers(999), MAX_PARALLEL_ARTISTS)
        self.assertEqual(_clamp_workers(MAX_PARALLEL_ARTISTS + 1), MAX_PARALLEL_ARTISTS)


if __name__ == "__main__":
    unittest.main()
