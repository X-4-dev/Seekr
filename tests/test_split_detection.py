"""sync_artist notices when its own source lists describe two artists."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sync
from db import Database
from sources import RemoteAlbum
from tests.test_sync import _FakeDeezer, _FakeDiscogs, _FakeMB, _FakeRegistry

PUNK = "11111111-1111-4111-8111-111111111111"


def _album(title):
    return RemoteAlbum(title, 2010, "Album", thumb=None, source_album_id=title)


class _PerIdMB(_FakeMB):
    def __init__(self, albums_by_id, **kw):
        super().__init__(**kw)
        self._by_id = albums_by_id

    def list_albums(self, mb_id):
        return iter(self._by_id.get(mb_id, []))


class SplitDetectionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _artist(self):
        artist_id, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, mb_id=PUNK, monitor_mode="all",
        )
        return artist_id

    def _registry(self, mb_titles, dz_titles):
        return _FakeRegistry(
            order=("musicbrainz", "deezer"),
            musicbrainz=_PerIdMB({PUNK: [_album(t) for t in mb_titles]}),
            deezer=_FakeDeezer(
                albums=[(_album(t), 5000 + i)
                        for i, t in enumerate(dz_titles)]),
            discogs=_FakeDiscogs(),
        )

    def test_disjoint_catalogues_record_a_finding(self):
        artist_id = self._artist()
        sync.sync_artist(
            self._registry(["Time Flies", "Go Wild", "Bomb"],
                           ["Sequence", "Sequel", "Transit EP"]),
            self.db, artist_id, fetch_tracks=False)
        findings = self.db.split_findings()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["artist_id"], artist_id)
        self.assertEqual(findings[0]["evidence"]["counts"],
                         {"deezer": 3, "musicbrainz": 3})

    def test_overlapping_catalogues_record_nothing(self):
        artist_id = self._artist()
        sync.sync_artist(
            self._registry(["Sequence", "Go Wild", "Bomb"],
                           ["Sequence", "Sequel", "Transit EP"]),
            self.db, artist_id, fetch_tracks=False)
        self.assertEqual(self.db.split_findings(), [])

    def test_a_resolved_disagreement_clears_the_old_finding(self):
        artist_id = self._artist()
        sync.sync_artist(
            self._registry(["Time Flies", "Go Wild", "Bomb"],
                           ["Sequence", "Sequel", "Transit EP"]),
            self.db, artist_id, fetch_tracks=False)
        self.assertEqual(len(self.db.split_findings()), 1)
        # Next sync: MB now returns the right artist's catalogue.
        sync.sync_artist(
            self._registry(["Sequence", "Sequel", "Transit EP"],
                           ["Sequence", "Sequel", "Transit EP"]),
            self.db, artist_id, fetch_tracks=False)
        self.assertEqual(self.db.split_findings(), [])

    def test_detection_failure_never_fails_the_sync(self):
        artist_id = self._artist()
        with patch.object(sync.artistsplit, "catalogue_disagreement",
                          side_effect=RuntimeError("boom")):
            report = sync.sync_artist(
                self._registry(["Time Flies", "Go Wild", "Bomb"],
                               ["Sequence", "Sequel", "Transit EP"]),
                self.db, artist_id, fetch_tracks=False)
        self.assertEqual(report.errors, [])
        self.assertIsNotNone(self.db.get_artist(artist_id)["synced_at"])

    def test_detection_makes_no_extra_source_calls(self):
        artist_id = self._artist()
        reg = self._registry(["Time Flies", "Go Wild", "Bomb"],
                             ["Sequence", "Sequel", "Transit EP"])
        sync.sync_artist(reg, self.db, artist_id, fetch_tracks=False)
        # search_artist_candidates / release_group_titles are the probe calls;
        # detection must read what list_albums already returned.
        self.assertEqual(reg.musicbrainz.search_calls, [])
        self.assertEqual(reg.musicbrainz.probe_calls, [])

    def _captured_catalogues(self, reg, artist_id):
        """What sync_artist actually hands the detector."""
        seen = {}

        def capture(db, aid, catalogues):
            seen.update(catalogues)

        with patch.object(sync, "_record_split_finding", capture):
            sync.sync_artist(reg, self.db, artist_id, fetch_tracks=False)
        return seen

    def test_a_failing_source_is_left_out_of_the_comparison(self):
        # Asserted at the boundary, not through the finding. Downstream,
        # CATALOGUE_FLOOR happens to discard an empty catalogue anyway, so a
        # test that only checked split_findings() would pass no matter how the
        # failed fetch was handled — and would keep passing if the floor ever
        # moved. What must hold is that a source that RAISED is absent.
        artist_id = self._artist()
        self.db.set_artist_cross_refs(artist_id, discogs_id=6197)
        reg = self._registry(["Time Flies", "Go Wild", "Bomb"],
                             ["Sequence", "Sequel", "Transit EP"])
        reg.discogs = _FakeDiscogs(raises=True)
        seen = self._captured_catalogues(reg, artist_id)
        self.assertNotIn("discogs", seen)
        self.assertEqual(set(seen), {"musicbrainz", "deezer"})

    def test_a_source_the_row_has_no_id_for_is_left_out(self):
        # No discogs_id at all: nothing was even attempted, so there is no
        # catalogue to compare and the source must not appear as an empty one.
        artist_id = self._artist()
        reg = self._registry(["Time Flies", "Go Wild", "Bomb"],
                             ["Sequence", "Sequel", "Transit EP"])
        seen = self._captured_catalogues(reg, artist_id)
        self.assertEqual(set(seen), {"musicbrainz", "deezer"})

    def test_the_captured_titles_are_normalized(self):
        # artistsplit compares normalized titles and normalizes nothing
        # itself; if sync handed it raw titles the overlap test would miss
        # every case differing only by case or punctuation.
        artist_id = self._artist()
        reg = self._registry(["Time Flies"], ["Sequence"])
        seen = self._captured_catalogues(reg, artist_id)
        self.assertEqual(seen["musicbrainz"]["titles"], {"time flies"})
        self.assertEqual(seen["musicbrainz"]["xref"], PUNK)


if __name__ == "__main__":
    unittest.main()
