"""§4.8: /wanted must expose mb_release_group_id.

Added for Soularr's tier A, which resolved it for `beet --search-id`. Tier A was
removed on 2026-09-23 (it had never run: no grab entry carried the id). The key
stays in the payload as album identity, and this pins its shape.

Additive by design: the key is always present, null when the album has no id.
A key that appears only sometimes forces every consumer to guess.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import db as db_module

RGID = "48140466-cff6-3222-bd55-63c27e43190d"


class WantedReleaseGroupIdTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = db_module.Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="a1", name="Portishead",
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _album(self, title, rgid=None):
        self.db.upsert_albums(self.artist_id, [{
            "title": title, "year": 1994, "thumb": None,
            "release_type": "Album",
            "source": "musicbrainz", "source_priority": 1,
            "discogs_master_id": None, "discogs_release_id": None,
            "mb_release_group_id": rgid, "deezer_album_id": None,
        }])
        with self.db._ro() as conn:
            album_id = conn.execute(
                "SELECT id FROM albums WHERE title=?", (title,)
            ).fetchone()["id"]
        self.db.set_album_wanted(album_id, True)
        return album_id

    def test_wanted_exposes_the_release_group_id(self):
        self._album("Dummy", RGID)
        rows = self.db.get_all_wanted_missing()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["mb_release_group_id"], RGID)

    def test_key_is_present_and_null_when_absent(self):
        # Always present: a key that appears only sometimes makes every consumer
        # guess whether absence means "no id" or "old server".
        self._album("Untagged", None)
        rows = self.db.get_all_wanted_missing()
        self.assertIn("mb_release_group_id", rows[0])
        self.assertIsNone(rows[0]["mb_release_group_id"])

    def test_present_without_tracks_too(self):
        self._album("Dummy", RGID)
        rows = self.db.get_all_wanted_missing(with_tracks=False)
        self.assertEqual(rows[0]["mb_release_group_id"], RGID)

    def test_missing_albums_view_exposes_it_as_well(self):
        # Same projection, so it must not be half-applied.
        self._album("Dummy", RGID)
        rows = self.db.get_missing_albums(self.artist_id)
        self.assertEqual(rows[0]["mb_release_group_id"], RGID)

    def test_existing_keys_are_unchanged(self):
        self._album("Dummy", RGID)
        row = self.db.get_all_wanted_missing()[0]
        for key in ("id", "title", "releaseDate", "release_type",
                    "artistId", "artistName", "media"):
            self.assertIn(key, row, f"{key} disappeared from the projection")


if __name__ == "__main__":
    unittest.main()
