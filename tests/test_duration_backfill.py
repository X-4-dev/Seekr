"""Back-filling track durations for wanted albums.

m029 added tracks.duration_s and promised "the next track sync of each album
fills it". An album with a tracklist is never synced again -- fetches run only
while tracks_synced_at is NULL -- so every album synced before m029 kept NULL
durations for good. MEASURED 2026-09-23 on a copy of the production library:
2.34M of 16.3M tracks (14%) had a duration, and household-name studio albums had
none, although every source now returns them (Kid A, Mezzanine: all three
sources, full durations).

Durations only matter for albums about to be downloaded -- Soularr's duration
gate reads them from the wanted payload -- so the backfill works through the
WANTED list, fills durations in place (never replacing a tracklist), and stamps
albums.durations_checked_at so an album no source can help is not asked again
for DURATION_RECHECK_DAYS.
"""
from __future__ import annotations

import unittest

import sync
from sources import RemoteTrack
from tests.test_sync import _FakeDeezer, _FakeDiscogs, _FakeMB, _FakeRegistry, _SyncDBFixture


class _Fixture(_SyncDBFixture):
    def _album(self, title="OK Computer", *, wanted=True, owned=False, tracks=None,
               mb="rg-1", deezer=55, master=100):
        # A counter, not hash(title): str hashes are salted per process, so a
        # hash-derived id could collide on one run in a few million and fail
        # the test for a reason nobody could reproduce.
        self._next_discogs_id = getattr(self, "_next_discogs_id", 0) + 1
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=title, name=f"Artist {title}",
            discogs_id=self._next_discogs_id, monitor_mode="all",
        )
        self.db.upsert_albums(aid, [{
            "title": title, "year": 1997, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": master,
            "discogs_release_id": None, "mb_release_group_id": mb,
            "deezer_album_id": deezer,
        }])
        album = self.db.get_albums_for_artist(aid)[0]
        if tracks is not None:
            self.db.save_tracks(album["id"], tracks)
        self.db.set_album_wanted(album["id"], wanted)
        if owned:
            self.db.set_owned(album["id"], True)
        return album["id"]

    @staticmethod
    def _rows(*titles_and_durations):
        return [{"medium_number": 1, "position": i + 1, "title": t, "duration_s": d}
                for i, (t, d) in enumerate(titles_and_durations)]

    def _durations(self, album_id):
        with self.db._ro() as conn:
            return [r[0] for r in conn.execute(
                "SELECT duration_s FROM tracks WHERE album_id = ? ORDER BY medium_number, position",
                (album_id,))]

    def _checked_at(self, album_id):
        with self.db._ro() as conn:
            return conn.execute("SELECT durations_checked_at FROM albums WHERE id = ?",
                                (album_id,)).fetchone()[0]


class MigrationTest(_Fixture):
    def test_albums_gain_durations_checked_at(self):
        with self.db._ro() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(albums)")}
        self.assertIn("durations_checked_at", cols)


class SelectionTest(_Fixture):
    def test_a_wanted_album_missing_durations_is_selected(self):
        aid = self._album(tracks=self._rows(("Airbag", None), ("Lucky", 259)))
        self.assertEqual([a["id"] for a in self.db.albums_needing_durations(10)], [aid])

    def test_complete_unwanted_owned_and_trackless_albums_are_not(self):
        self._album("Complete", tracks=self._rows(("A", 100)))
        self._album("Unwanted", wanted=False, tracks=self._rows(("A", None)))
        self._album("Owned", owned=True, tracks=self._rows(("A", None)))
        self._album("Trackless", tracks=None)
        self.assertEqual(self.db.albums_needing_durations(10), [])

    def test_a_blocked_artist_is_never_selected(self):
        aid = self._album("Blocked", tracks=self._rows(("A", None)))
        self.db.add_artist_block(name="Artist Blocked")
        self.assertNotIn(aid, [a["id"] for a in self.db.albums_needing_durations(10)])

    def test_recently_checked_albums_wait_their_turn(self):
        aid = self._album(tracks=self._rows(("A", None)))
        self.db.mark_durations_checked(aid)
        self.assertEqual(self.db.albums_needing_durations(10, recheck_days=30), [])
        with self.db._tx() as conn:
            conn.execute("UPDATE albums SET durations_checked_at = 946684800 "  # 2000-01-01
                         "WHERE id = ?", (aid,))
        self.assertEqual([a["id"] for a in self.db.albums_needing_durations(10, recheck_days=30)],
                         [aid])

    def test_the_limit_is_honoured(self):
        for i in range(3):
            self._album(f"Album {i}", tracks=self._rows(("A", None)))
        self.assertEqual(len(self.db.albums_needing_durations(2)), 2)


class FillTest(_Fixture):
    def test_only_missing_durations_are_written(self):
        aid = self._album(tracks=self._rows(("Airbag", None), ("Lucky", 259)))
        n = self.db.fill_track_durations(aid, [(1, 1, 284), (1, 2, 999)])
        self.assertEqual(n, 1)
        self.assertEqual(self._durations(aid), [284, 259])


class BackfillAlbumTest(_Fixture):
    def _album_dict(self, aid):
        return self.db.get_album(aid)

    def test_fills_from_the_first_source_that_lines_up(self):
        aid = self._album(tracks=self._rows(("Airbag", None), ("Paranoid Android", None)))
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(tracks={100: [RemoteTrack(1, 1, "Airbag"),
                                                RemoteTrack(2, 2, "Paranoid Android")]}),
            musicbrainz=_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284),
                                                  RemoteTrack(1, 2, "Paranoid Android", 383)]}),
        )
        self.assertEqual(sync.backfill_album_durations(reg, self.db, self._album_dict(aid)), 2)
        self.assertEqual(self._durations(aid), [284, 383])
        self.assertIsNotNone(self._checked_at(aid))

    def test_the_stored_tracklist_is_never_replaced(self):
        aid = self._album(tracks=self._rows(("Airbag", None), ("Paranoid Android", None)))
        reg = _FakeRegistry(musicbrainz=_FakeMB(tracks={"rg-1": [
            RemoteTrack(1, 1, "Airbag", 284), RemoteTrack(1, 2, "Paranoid Android", 383),
            RemoteTrack(1, 3, "Bonus", 200)]}))
        # Three tracks against our two: does not line up, so nothing changes.
        self.assertEqual(sync.backfill_album_durations(reg, self.db, self._album_dict(aid)), 0)
        with self.db._ro() as conn:
            titles = [r[0] for r in conn.execute(
                "SELECT title FROM tracks WHERE album_id = ? ORDER BY position", (aid,))]
        self.assertEqual(titles, ["Airbag", "Paranoid Android"])
        self.assertEqual(self._durations(aid), [None, None])

    def test_an_album_no_source_helps_is_still_marked_checked(self):
        aid = self._album(tracks=self._rows(("Airbag", None)))
        reg = _FakeRegistry()
        self.assertEqual(sync.backfill_album_durations(reg, self.db, self._album_dict(aid)), 0)
        self.assertIsNotNone(self._checked_at(aid))

    def test_a_failing_source_is_skipped(self):
        aid = self._album(tracks=self._rows(("Airbag", None)))

        class _BoomDiscogs(_FakeDiscogs):
            def fetch_tracks(self, master_id, strict=False):
                raise RuntimeError("discogs down")

        reg = _FakeRegistry(discogs=_BoomDiscogs(),
                            musicbrainz=_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}))
        self.assertEqual(sync.backfill_album_durations(reg, self.db, self._album_dict(aid)), 1)


class BackfillBatchTest(_Fixture):
    def test_one_pass_works_through_a_batch(self):
        a = self._album("A", tracks=self._rows(("One", None)), mb="rg-a")
        b = self._album("B", tracks=self._rows(("Two", None)), mb="rg-b")
        reg = _FakeRegistry(musicbrainz=_FakeMB(tracks={
            "rg-a": [RemoteTrack(1, 1, "One", 100)], "rg-b": [RemoteTrack(1, 1, "Two", 200)]}))
        self.assertEqual(sync.backfill_wanted_durations(reg, self.db, batch=10), (2, 2))
        self.assertEqual(self._durations(a) + self._durations(b), [100, 200])

    def test_one_album_raising_does_not_stop_the_batch(self):
        self._album("A", tracks=self._rows(("One", None)), mb="rg-a")
        b = self._album("B", tracks=self._rows(("Two", None)), mb="rg-b")

        class _PickyMB(_FakeMB):
            def fetch_tracks(self, rg_id, strict=False):
                if rg_id == "rg-a":
                    raise RuntimeError("boom")
                return super().fetch_tracks(rg_id)

        reg = _FakeRegistry(discogs=_FakeDiscogs(), deezer=_FakeDeezer(),
                            musicbrainz=_PickyMB(tracks={"rg-b": [RemoteTrack(1, 1, "Two", 200)]}))
        albums, filled = sync.backfill_wanted_durations(reg, self.db, batch=10)
        self.assertEqual((albums, filled), (2, 1))
        self.assertEqual(self._durations(b), [200])


if __name__ == "__main__":
    unittest.main()


class BackgroundJobTest(_Fixture):
    """The backfill runs on its own thread for the life of the server, like the
    claim reaper, and for the same reason must never let an exception out: a
    dead thread is a feature silently gone for the life of the process."""

    def setUp(self):
        super().setUp()
        from unittest.mock import MagicMock, patch
        import main
        self._main = main
        self._saved = (main.db, getattr(main.app.state, "db", None), main.SEEKR_API_KEY)
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = "test-key"
        self._patcher = patch.object(main, "build_sources_from_env", return_value=MagicMock())
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        main = self._main
        main.db, main.app.state.db, main.SEEKR_API_KEY = self._saved
        super().tearDown()

    def test_a_pass_actually_fills(self):
        # The positive case is what proves the job is wired: a pass that hit a
        # NameError would be swallowed by the never-raise rule and still
        # "succeed" at doing nothing.
        aid = self._album(tracks=self._rows(("Airbag", None)))
        reg = _FakeRegistry(musicbrainz=_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}))
        self.assertEqual(self._main._duration_backfill_once(reg), 1)
        self.assertEqual(self._durations(aid), [284])

    def test_a_failing_pass_does_not_raise(self):
        from unittest.mock import patch
        with patch.object(self._main, "backfill_wanted_durations",
                          side_effect=RuntimeError("boom")):
            self.assertEqual(self._main._duration_backfill_once(object()), 0)

    def test_the_lifespan_starts_and_stops_the_job(self):
        import threading
        from starlette.testclient import TestClient
        client = TestClient(self._main.app)
        client.__enter__()
        try:
            self.assertIn("duration-backfill", {t.name for t in threading.enumerate()})
        finally:
            client.__exit__(None, None, None)
        self.assertTrue(self._main._duration_backfill_stop.is_set())
