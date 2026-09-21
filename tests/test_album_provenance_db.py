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


class _RetractionFixture(_Fixture):
    # SourceRegistry's default ordering, lower = better (sync.py:125).
    PRIORITIES = {"discogs": 0, "musicbrainz": 1, "deezer": 2}

    def _retract(self, source="deezer", sid="dz-99", **kw):
        return self.db.retract_provenance(
            source, sid, priorities=self.PRIORITIES, **kw)

    def _album_with(self, title, provenances, *, owned=False):
        # The record's OWN source decides the provenance row's source --
        # _provenance_rows_for_batch reads records[0]["source"], not the
        # caller's intent. Passing the default (musicbrainz) alongside a
        # deezer source_artist_id would write a phantom
        # ("musicbrainz", "dz-99") row, and that row is non-quarantined and
        # not the refuted pair, so it would satisfy the NOT EXISTS guard and
        # keep every album alive -- making test_owned_album_is_never_deleted
        # pass for the wrong reason.
        self.db.upsert_albums(
            self.artist_id, [_album(title, source=provenances[0][0])],
            source_artist_id=provenances[0][1], origin="sync")
        album = [a for a in self.db.get_albums_for_artist(self.artist_id)
                 if a["title"] == title][0]
        with self.db._tx() as conn:
            for source, sid in provenances:
                conn.execute(
                    "INSERT OR IGNORE INTO album_provenance VALUES "
                    "(?,?,?,'sync',0,'x')", (album["id"], source, sid))
            conn.execute(
                "UPDATE albums SET deezer_album_id = 555, owned = ? "
                "WHERE id = ?", (1 if owned else 0, album["id"]))
        return album["id"]


class RetractionTest(_RetractionFixture):
    def test_album_with_another_proved_source_survives(self):
        """23% of album rows carry ids from two or more sources. Deleting
        them on a single refutation is the bug this rule exists to prevent."""
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")])
        result = self._retract()
        self.assertEqual(result["albums_deleted"], 0)
        self.assertEqual(result["albums_kept"], 1)
        self.assertTrue(self.db.get_album(album_id))

    def test_survivor_loses_the_refuted_sources_id(self):
        """Leaving it lets track sync keep fetching from the refuted id --
        the retraction would remove the evidence and keep the behaviour."""
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")])
        self._retract()
        self.assertIsNone(self.db.get_album(album_id)["deezer_album_id"])

    def test_sole_provenance_and_unowned_is_deleted(self):
        album_id = self._album_with("Only Deezer", [("deezer", "dz-99")])
        result = self._retract()
        self.assertEqual(result["albums_deleted"], 1)
        self.assertIsNone(self.db.get_album(album_id))

    def test_owned_album_is_never_deleted(self):
        """An owned album is backed by audio on disk. Deleting one is the
        single thing this design must never do."""
        album_id = self._album_with(
            "Owned", [("deezer", "dz-99")], owned=True)
        result = self._retract()
        self.assertEqual(result["albums_deleted"], 0)
        self.assertTrue(self.db.get_album(album_id))

    def test_quarantined_sibling_does_not_rescue_an_album(self):
        """A quarantined provenance is not evidence (R3), so it cannot be the
        thing that keeps an album alive."""
        album_id = self._album_with(
            "Both Unproved",
            [("deezer", "dz-99"), ("discogs", "dg-77")])
        self.db.set_provenance_quarantined(
            album_id, "discogs", "dg-77", quarantined=True)
        result = self._retract()
        self.assertEqual(result["albums_deleted"], 1)

    def test_provenance_row_is_removed_even_when_the_album_survives(self):
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")])
        self._retract()
        self.assertNotIn(("deezer", "dz-99"), self._prov(album_id))

    def test_dry_run_changes_nothing(self):
        album_id = self._album_with("Only Deezer", [("deezer", "dz-99")])
        result = self._retract(dry_run=True)
        self.assertEqual(result["albums_deleted"], 1)
        self.assertTrue(self.db.get_album(album_id))
        self.assertIn(("deezer", "dz-99"), self._prov(album_id))

    def test_deleted_albums_take_their_tracks(self):
        album_id = self._album_with("Only Deezer", [("deezer", "dz-99")])
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": 1, "title": "T"}])
        self._retract()
        with self.db._ro() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM tracks WHERE album_id = ?",
                             (album_id,)).fetchone()[0], 0)

    def test_surviving_album_keeps_its_tracks(self):
        """The other half of the spec's acceptance, and the one an
        over-eager cascade would break silently."""
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")])
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": 1, "title": "Angel"}])
        self._retract()
        self.assertEqual(len(self.db.get_album_tracks(album_id)), 1)

    def test_unknown_id_is_a_no_op(self):
        self._album_with("Mezzanine", [("musicbrainz", "mb-art-1")])
        result = self._retract(sid="nobody")
        self.assertEqual(result["albums_deleted"], 0)
        self.assertEqual(result["provenance_rows_removed"], 0)

    def test_deleting_an_album_clears_its_fts_row(self):
        """m021's album_search_ad trigger fires on delete; a stale FTS row
        would keep a retracted album searchable."""
        album_id = self._album_with("Only Deezer", [("deezer", "dz-99")])
        self._retract()
        with self.db._ro() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM album_search WHERE rowid = ?",
                    (album_id,)).fetchone()[0], 0)


class RetractionQueryPlanTest(_RetractionFixture):
    def test_candidates_query_uses_the_reverse_index(self):
        """Asserted on Database._RETRACTION_CANDIDATES_SQL itself, not on a
        hand-written copy: a plan checked against a simplified query proves
        nothing about the one that runs, and composite indexes regress
        silently. A SCAN here walks a ~1.9M-row table."""
        with self.db._ro() as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN " + self.db._RETRACTION_CANDIDATES_SQL,
                ("deezer", "dz-99"),
            ).fetchall()
        detail = " ".join(str(tuple(r)) for r in plan)
        self.assertIn("idx_album_provenance_artist", detail)
        self.assertNotIn("SCAN album_provenance", detail)


class RetractionRelabelTest(_RetractionFixture):
    """source and source_priority are written as a pair on every upsert arm,
    so a retraction must recompute them as a pair. A row labelled with the
    refuted source is a row that lies about where it came from."""

    def _mixed(self):
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")])
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE albums SET source = 'deezer', source_priority = 2 "
                "WHERE id = ?", (album_id,))
        return album_id

    def test_survivor_is_relabelled_to_a_surviving_source(self):
        album_id = self._mixed()
        self._retract()
        self.assertEqual(self.db.get_album(album_id)["source"], "musicbrainz")

    def test_source_priority_moves_with_the_label(self):
        """Relabelling to musicbrainz while leaving priority 2 makes the row
        sort as deezer everywhere source_priority is used."""
        album_id = self._mixed()
        self._retract()
        self.assertEqual(
            self.db.get_album(album_id)["source_priority"],
            self.PRIORITIES["musicbrainz"])

    def test_the_refuted_source_is_never_chosen_as_the_new_label(self):
        """Regression for the ordering bug: recomputing BEFORE deleting the
        refuted provenance rows lets the subquery pick the refuted source
        itself, and the relabel becomes a no-op that looks like success."""
        album_id = self._mixed()
        self._retract()
        self.assertNotEqual(self.db.get_album(album_id)["source"], "deezer")

    def test_a_row_not_labelled_with_the_refuted_source_is_left_alone(self):
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")])
        before = self.db.get_album(album_id)
        self._retract()
        after = self.db.get_album(album_id)
        self.assertEqual(after["source"], before["source"])
        self.assertEqual(after["source_priority"], before["source_priority"])

    def test_a_quarantined_survivor_is_not_used_as_the_new_label(self):
        """Quarantined provenance is not evidence, so it cannot supply a
        label either. The album is owned so it survives the retraction on
        that ground alone -- otherwise nothing non-quarantined remains and
        it would be deleted rather than relabelled."""
        album_id = self._album_with(
            "Mezzanine",
            [("musicbrainz", "mb-art-1"), ("deezer", "dz-99")], owned=True)
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE albums SET source = 'deezer', source_priority = 2 "
                "WHERE id = ?", (album_id,))
        self.db.set_provenance_quarantined(
            album_id, "musicbrainz", "mb-art-1", quarantined=True)
        self._retract()
        album = self.db.get_album(album_id)
        self.assertIsNotNone(album)
        self.assertEqual(album["source"], "deezer")




class QuarantineBulkTest(_Fixture):
    """A5's bulk quarantine: a provisional id's catalogue is FETCHED, then
    every row it produced is flagged so it contributes no evidence."""

    def test_quarantines_every_album_that_arrived_under_an_id(self):
        self.db.upsert_albums(
            self.artist_id, [_album("A"), _album("B")],
            source_artist_id="mb-art-1", origin="sync")
        n = self.db.quarantine_provenance("musicbrainz", "mb-art-1")
        self.assertEqual(n, 2)
        for album in self.db.get_albums_for_artist(self.artist_id):
            self.assertEqual(
                self._prov(album["id"])[("musicbrainz", "mb-art-1")]
                ["quarantined"], 1)

    def test_it_touches_no_other_source(self):
        """A quarantined Deezer row and a proved MusicBrainz row coexist on
        one album -- that is the coexistence 5.11 defines."""
        self.db.upsert_albums(
            self.artist_id, [_album("A")],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_provenance "
                "(album_id, source, source_artist_id, origin, quarantined, "
                " first_seen) VALUES (?,'deezer','dz-9','sync',0,'x')",
                (album_id,))
        self.db.quarantine_provenance("deezer", "dz-9")
        prov = self._prov(album_id)
        self.assertEqual(prov[("deezer", "dz-9")]["quarantined"], 1)
        self.assertEqual(prov[("musicbrainz", "mb-art-1")]["quarantined"], 0)

    def test_an_id_with_no_rows_reports_zero(self):
        """A provisional id whose catalogue turned out empty is not an error;
        the caller logs the count."""
        self.assertEqual(
            self.db.quarantine_provenance("deezer", "nobody"), 0)

    def test_the_id_is_matched_as_a_string(self):
        """Verdicts carry artist ids as strings and Deezer's are numeric, so
        a caller passing an int must still flag the rows it wrote."""
        self.db.upsert_albums(
            self.artist_id, [_album("A")],
            source_artist_id="12345", origin="sync")
        self.assertEqual(self.db.quarantine_provenance("musicbrainz", 12345), 1)


class ArtistHasOwnedAlbumsTest(_Fixture):
    """The drop_if_empty guard. Deleting a row backed by audio on disk is the
    one thing this design must never do."""

    def _add_album(self, title, *, owned):
        self.db.upsert_albums(
            self.artist_id, [_album(title)],
            source_artist_id="mb-art-1", origin="sync")
        album_id = self.db.get_albums_for_artist(self.artist_id)[-1]["id"]
        if owned:
            with self.db._tx() as conn:
                conn.execute("UPDATE albums SET owned = 1 WHERE id = ?",
                             (album_id,))
        return album_id

    def test_false_when_the_artist_owns_nothing(self):
        self._add_album("A", owned=False)
        self.assertFalse(self.db.artist_has_owned_albums(self.artist_id))

    def test_true_when_one_album_is_owned(self):
        self._add_album("A", owned=False)
        self._add_album("B", owned=True)
        self.assertTrue(self.db.artist_has_owned_albums(self.artist_id))

    def test_false_for_an_artist_with_no_albums_at_all(self):
        self.assertFalse(self.db.artist_has_owned_albums(self.artist_id))

    def test_another_artists_owned_album_does_not_count(self):
        other, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="mb-art-2",
            name="Someone Else", mb_id="mb-art-2")
        self.db.upsert_albums(other, [_album("A")],
                              source_artist_id="mb-art-2", origin="sync")
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET owned = 1 WHERE artist_id = ?",
                         (other,))
        self.assertFalse(self.db.artist_has_owned_albums(self.artist_id))

    def test_it_uses_an_index_rather_than_scanning_albums(self):
        """`albums` is ~1.9M rows in production and this runs on the add
        path. A SCAN here is not a slow path, it is an unusable one -- and an
        index regresses silently, so the plan is asserted on the real SQL."""
        with self.db._ro() as conn:
            plan = " ".join(
                r["detail"] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT 1 FROM albums "
                    "WHERE artist_id = ? AND owned = 1 LIMIT 1", (1,))
            )
        self.assertIn("idx_albums_artist_owned_monitored", plan)
        self.assertNotIn("SCAN albums", plan)


if __name__ == "__main__":
    unittest.main()
