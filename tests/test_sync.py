"""Smoke tests for sync.py — parse_duration and _clamp_workers.

These are the validators behind /sync's ?skip_synced_within=… and
?workers=… query params. A regression that accepts a bad duration or
miscomputes worker bounds would silently change behaviour of every
full-sync invocation."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import sync
from db import Database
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


def _album_record(title: str, year: int = 2000) -> dict:
    return {
        "title": title, "year": year, "thumb": None,
        "release_type": "Album", "source": "discogs", "source_priority": 0,
        "discogs_master_id": 1, "mb_release_group_id": None,
        "deezer_album_id": None,
    }


class FetchTracksScopeTest(unittest.TestCase):
    """track_scope selects which albums fetch_tracks_only_for_artist feeds
    into the track fetcher. We patch the fetcher itself and assert on the
    album set it was handed — this exercises the full scope plumbing
    (CLI/API value -> db.get_track_candidates -> fetch) without needing to
    mock the source clients."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1",
            name="Test", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            _album_record("Missing"), _album_record("Owned"),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        owned_id = next(r["id"] for r in rows if r["title"] == "Owned")
        self.db.set_owned(owned_id, True)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _selected_titles(self, scope: str) -> set[str]:
        captured: dict[str, set[str]] = {}

        def fake_fetch(sources, db, artist, missing, deezer_catalog, **kw):
            captured["titles"] = {a["title"] for a in missing}
            return len(missing)

        with patch.object(sync, "_fetch_tracks_for_artist", side_effect=fake_fetch):
            sync.fetch_tracks_only_for_artist(
                None, self.db, self.aid, track_scope=scope,
            )
        return captured.get("titles", set())

    def test_missing_scope(self):
        self.assertEqual(self._selected_titles("missing"), {"Missing"})

    def test_owned_scope(self):
        self.assertEqual(self._selected_titles("owned"), {"Owned"})

    def test_all_scope(self):
        self.assertEqual(self._selected_titles("all"), {"Missing", "Owned"})

    def test_default_is_missing(self):
        # No track_scope passed -> the historic missing-only behaviour.
        captured: dict[str, set[str]] = {}

        def fake_fetch(sources, db, artist, missing, deezer_catalog, **kw):
            captured["titles"] = {a["title"] for a in missing}
            return 0

        with patch.object(sync, "_fetch_tracks_for_artist", side_effect=fake_fetch):
            sync.fetch_tracks_only_for_artist(None, self.db, self.aid)
        self.assertEqual(captured.get("titles"), {"Missing"})


if __name__ == "__main__":
    unittest.main()
