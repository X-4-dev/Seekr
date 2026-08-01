"""The two failures this feature exists to remedy, end to end.

Both were reproduced against the merged guard work before this branch:

  H1  An mb_id-NULL row cannot be defended by _resolve_distinct, so adding the
      real namesake by MBID fuses it into that row, backfills the namesake's
      MBID onto it, and the next sync drags in the wrong discography.
  H2  sync_artist only ever upserts, so a row that held a wrong mb_id keeps
      those releases forever — merging and fixing the id does not remove them.

The split is the remedy for the wreckage either one leaves.
"""

import tempfile
import unittest
from pathlib import Path

import sync
from db import Database
from sources import RemoteAlbum
from tests.test_sync import _FakeDeezer, _FakeDiscogs, _FakeMB, _FakeRegistry

PUNK = "11111111-1111-4111-8111-111111111111"
DNB = "22222222-2222-4222-8222-222222222222"


def _album(t):
    return RemoteAlbum(t, 2010, "Album", thumb=None, source_album_id=t)


class _PerIdMB(_FakeMB):
    def __init__(self, albums_by_id, **kw):
        super().__init__(**kw)
        self._by_id = albums_by_id

    def list_albums(self, mb_id):
        return iter(self._by_id.get(mb_id, []))


class SplitAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        self.reg = _FakeRegistry(
            order=("musicbrainz", "deezer"),
            musicbrainz=_PerIdMB({
                PUNK: [_album("Time Flies"), _album("Go Wild"),
                       _album("Bomb")],
            }),
            deezer=_FakeDeezer(albums=[
                (_album("Sequence"), 5001), (_album("Sequel"), 5002),
                (_album("Transit EP"), 5003)]),
            discogs=_FakeDiscogs(),
        )

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _fused_row(self):
        """The wreckage: one row, the D&B producer's Deezer catalogue, the
        punk band's MBID and therefore the punk band's releases too."""
        artist_id, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, mb_id=PUNK, monitor_mode="all")
        sync.sync_artist(self.reg, self.db, artist_id, fetch_tracks=False)
        return artist_id

    def test_sync_reports_the_fused_row(self):
        artist_id = self._fused_row()
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(artist_id)),
            ["Bomb", "Go Wild", "Sequel", "Sequence", "Time Flies",
             "Transit EP"])
        findings = self.db.split_findings()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["artist_id"], artist_id)

    def test_the_split_separates_both_discographies(self):
        artist_id = self._fused_row()
        ids = {a["title"]: a["id"]
               for a in self.db.get_albums_for_artist(artist_id)}
        plan = self.db.split_artist(
            artist_id,
            move_xrefs=["mb_id"],
            move_album_ids=[ids["Time Flies"], ids["Go Wild"], ids["Bomb"]],
            target={"source": "musicbrainz", "source_artist_id": PUNK,
                    "name": "Culture Shock"},
        )
        punk_id = plan["target"]["id"]

        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(artist_id)),
            ["Sequel", "Sequence", "Transit EP"])
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(punk_id)),
            ["Bomb", "Go Wild", "Time Flies"])
        # Both artists still exist. This is the whole point.
        self.assertIsNotNone(self.db.get_artist(artist_id))
        self.assertIsNotNone(self.db.get_artist(punk_id))

    def test_the_split_survives_the_next_sync_of_both_rows(self):
        # The durability test. The id moved with its releases, so neither
        # row's next sync can pull the other's catalogue back.
        artist_id = self._fused_row()
        ids = {a["title"]: a["id"]
               for a in self.db.get_albums_for_artist(artist_id)}
        plan = self.db.split_artist(
            artist_id, move_xrefs=["mb_id"],
            move_album_ids=[ids["Time Flies"], ids["Go Wild"], ids["Bomb"]],
            target={"source": "musicbrainz", "source_artist_id": PUNK,
                    "name": "Culture Shock"})
        punk_id = plan["target"]["id"]

        sync.sync_artist(self.reg, self.db, artist_id, fetch_tracks=False)
        sync.sync_artist(self.reg, self.db, punk_id, fetch_tracks=False)

        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(artist_id)),
            ["Sequel", "Sequence", "Transit EP"])
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(punk_id)),
            ["Bomb", "Go Wild", "Time Flies"])

    def test_the_finding_does_not_come_back(self):
        artist_id = self._fused_row()
        ids = {a["title"]: a["id"]
               for a in self.db.get_albums_for_artist(artist_id)}
        plan = self.db.split_artist(
            artist_id, move_xrefs=["mb_id"],
            move_album_ids=[ids["Time Flies"], ids["Go Wild"], ids["Bomb"]],
            target={"source": "musicbrainz", "source_artist_id": PUNK,
                    "name": "Culture Shock"})
        sync.sync_artist(self.reg, self.db, artist_id, fetch_tracks=False)
        sync.sync_artist(self.reg, self.db, plan["target"]["id"],
                         fetch_tracks=False)
        self.assertEqual(self.db.split_findings(), [])


if __name__ == "__main__":
    unittest.main()
