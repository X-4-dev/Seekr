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


class UpsertArmsTest(_Fixture):
    def test_insert_arm_records(self):
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.assertIn(("musicbrainz", "mb-art-1"), self._prov(album_id))

    def test_conflict_arm_records_the_new_id(self):
        """A re-sync under a CHANGED artist id must record both. This is the
        case the composite key exists for."""
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.db.upsert_albums(
            self.artist_id,
            [_album("Euphories", source="deezer", source_priority=2)],
            source_artist_id="dz-99", origin="sync")
        self.assertEqual(
            set(self._prov(album_id)),
            {("musicbrainz", "mb-art-1"), ("deezer", "dz-99")},
        )

    def test_alias_fold_records(self):
        """A title variant redirected onto a canonical album still arrived
        under this id, and a retraction of that id must be able to find it."""
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        # There is no public add_album_alias -- aliases are written inline
        # inside _merge_album_group. Insert one directly.
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_aliases (artist_id, normalized_title, "
                "album_id, created_at) VALUES (?, ?, ?, ?)",
                (self.artist_id, "euphories ep", album_id, "x"))
        self.db.upsert_albums(
            self.artist_id,
            [_album("Euphories EP", source="deezer", source_priority=2)],
            source_artist_id="dz-99", origin="sync")
        self.assertIn(("deezer", "dz-99"), self._prov(album_id))
        self.assertEqual(len(self.db.get_albums_for_artist(self.artist_id)), 1)

    def test_no_source_artist_id_writes_nothing(self):
        """Old callers must keep working and must not write a bogus row."""
        self.db.upsert_albums(self.artist_id, [_album("Euphories")])
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.assertEqual(self._prov(album_id), {})

    def test_changing_mb_id_afterwards_leaves_provenance_untouched(self):
        """R5: provenance survives a later change to the row's cross-refs."""
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.db.set_artist_cross_refs(self.artist_id, mb_id="mb-art-2")
        self.assertIn(("musicbrainz", "mb-art-1"), self._prov(album_id))

    def test_a_dropped_record_writes_no_provenance(self):
        """upsert_albums drops records with an unknown release_type before
        the rows are built. Provenance is resolved from what was written, so
        a dropped record must leave no row behind."""
        self.db.upsert_albums(
            self.artist_id,
            [_album("Euphories"), _album("Junk", release_type="Bogus")],
            source_artist_id="mb-art-1", origin="sync")
        albums = self.db.get_albums_for_artist(self.artist_id)
        self.assertEqual([a["title"] for a in albums], ["Euphories"])
        self.assertEqual(len(self._prov(albums[0]["id"])), 1)

    def test_provenance_is_scoped_to_this_artist(self):
        """The id-recovery SELECT matches on normalized_title, so it must be
        keyed on artist_id too or a same-titled album on another artist
        collects this batch's provenance."""
        other_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="mb-art-2",
            name="Other", mb_id="mb-art-2")
        self.db.upsert_albums(other_id, [_album("Euphories")])
        other_album = self.db.get_albums_for_artist(other_id)[0]["id"]
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        self.assertEqual(self._prov(other_album), {})


class MergeRehomesProvenanceTest(_Fixture):
    """_merge_album_group deletes the victim rows, and m026 cascades on album
    delete -- while the survivor absorbs the victims' source ids just above.
    Without a re-home the survivor holds an id whose provenance no longer
    exists, and a later retraction of that id finds nothing."""

    MB_TITLE = "Splitting The Atom"
    DZ_TITLE = "Splitting The Atom EP"

    def _two_albums_one_release(self):
        """Same release, two spellings, two sources — the case dedupe.py
        exists for. Keyed by title, not by row id: which row survives is
        _choose_survivor_keeping_catalogue's decision, not ours."""
        self.db.upsert_albums(
            self.artist_id, [_album(self.MB_TITLE)],
            source_artist_id="mb-art-1", origin="sync")
        self.db.upsert_albums(
            self.artist_id,
            [_album(self.DZ_TITLE, source="deezer", source_priority=2)],
            source_artist_id="dz-99", origin="sync")
        albums = {a["title"]: a
                  for a in self.db.get_albums_for_artist(self.artist_id)}
        self.assertEqual(len(albums), 2, "fixture must start with two rows")
        for album in albums.values():
            self.db.save_tracks(album["id"], [
                {"medium_number": 1, "position": 1, "title": "Splitting"},
                {"medium_number": 1, "position": 2, "title": "Pray For Rain"},
            ])
        return albums

    def test_survivor_inherits_victim_provenance(self):
        self._two_albums_one_release()
        self.db.dedupe_artist(self.artist_id)
        remaining = self.db.get_albums_for_artist(self.artist_id)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(
            set(self._prov(remaining[0]["id"])),
            {("musicbrainz", "mb-art-1"), ("deezer", "dz-99")},
        )

    def test_retraction_still_finds_a_merged_release(self):
        """The regression this task exists for: before the fix the survivor
        kept the victim's deezer_album_id while its provenance cascaded away,
        so refuting dz-99 found nothing to retract."""
        self._two_albums_one_release()
        self.db.dedupe_artist(self.artist_id)
        found = self.db.albums_under_provenance("deezer", "dz-99")
        self.assertEqual(len(found), 1)

    def test_quarantine_flag_is_preserved_not_promoted(self):
        """A quarantined provenance merging onto a proved album is the
        coexistence 5.11 defines, not a promotion."""
        albums = self._two_albums_one_release()
        self.db.set_provenance_quarantined(
            albums[self.DZ_TITLE]["id"], "deezer", "dz-99", quarantined=True)
        self.db.dedupe_artist(self.artist_id)
        remaining = self.db.get_albums_for_artist(self.artist_id)[0]
        prov = self._prov(remaining["id"])
        self.assertEqual(prov[("deezer", "dz-99")]["quarantined"], 1)
        self.assertEqual(prov[("musicbrainz", "mb-art-1")]["quarantined"], 0)

    def test_survivors_own_provenance_keeps_its_first_seen(self):
        """ON CONFLICT DO NOTHING: where both rows arrived under the same id
        the survivor's row already says so and holds the older first_seen."""
        albums = self._two_albums_one_release()
        survivor_title = self.MB_TITLE
        before = self._prov(
            albums[survivor_title]["id"])[("musicbrainz", "mb-art-1")]
        self.db.dedupe_artist(self.artist_id)
        remaining = self.db.get_albums_for_artist(self.artist_id)[0]
        after = self._prov(remaining["id"]).get(("musicbrainz", "mb-art-1"))
        self.assertIsNotNone(after)
        if remaining["id"] == albums[survivor_title]["id"]:
            self.assertEqual(after["first_seen"], before["first_seen"])

    def test_merge_artists_also_rehomes(self):
        """The other caller of the chokepoint. An operator-authorised artist
        merge collapses same-titled albums across two rows the same way."""
        other_id, _ = self.db.add_artist(
            source="deezer", source_artist_id="dz-art-2",
            name="Videoclub", deezer_id=222)
        self.db.upsert_albums(
            self.artist_id, [_album("Euphories")],
            source_artist_id="mb-art-1", origin="sync")
        self.db.upsert_albums(
            other_id,
            [_album("Euphories", source="deezer", source_priority=2)],
            source_artist_id="dz-99", origin="sync")
        self.db.merge_artists(self.artist_id, [other_id])
        remaining = self.db.get_albums_for_artist(self.artist_id)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(
            set(self._prov(remaining[0]["id"])),
            {("musicbrainz", "mb-art-1"), ("deezer", "dz-99")},
        )


if __name__ == "__main__":
    unittest.main()
