"""Real-sqlite tests for provenance writes, the merge re-home and retraction.

These cover the paths that regress silently: R4's files-wins precedence is a
write rule the PK does not enforce, and a merge deletes rows whose provenance
would otherwise cascade away while the survivor keeps their ids.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import Database


def _album(title, *, source="musicbrainz", source_priority=1, **kw):
    rec = {
        "title": title, "year": 2000, "thumb": None,
        "release_type": "Album", "source": source,
        "source_priority": source_priority,
        "discogs_master_id": None, "mb_release_group_id": None,
        "deezer_album_id": None,
    }
    rec.update(kw)
    return rec


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "t.db"))
        # Database() only opens the file; init() runs the migrations. Without
        # it every test fails on "no such table: artists".
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="mb-art-1",
            name="Videoclub", mb_id="mb-art-1",
        )

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _prov(self, album_id):
        return {
            (r["source"], r["source_artist_id"]): r
            for r in self.db.get_album_provenance(album_id)
        }


class ProvenanceWriteRulesTest(_Fixture):
    def test_files_supersedes_sync(self):
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="files")
        self.assertEqual(
            self._prov(album_id)[("musicbrainz", "mb-art-1")]["origin"], "files")

    def test_sync_does_not_downgrade_files(self):
        """The reverse of the above, and the half that is easy to get wrong:
        a later sync must not overwrite a fact from the audio with a guess."""
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="files")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        self.assertEqual(
            self._prov(album_id)[("musicbrainz", "mb-art-1")]["origin"], "files")

    def test_first_seen_is_not_moved_by_a_later_write(self):
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        first = self._prov(album_id)[("musicbrainz", "mb-art-1")]["first_seen"]
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="files")
        self.assertEqual(
            self._prov(album_id)[("musicbrainz", "mb-art-1")]["first_seen"],
            first)


if __name__ == "__main__":
    unittest.main()
