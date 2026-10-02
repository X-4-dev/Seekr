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
from unittest.mock import patch

import db as db_module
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


class WantedListenerTest(_Fixture):
    """db.add_wanted_listener: told exactly which albums just became wanted."""

    def setUp(self):
        super().setUp()
        self.heard: list[list[int]] = []
        self.db.add_wanted_listener(self.heard.append)

    def _unwanted(self, title, **kw):
        return self._album(title, wanted=False, **kw)

    def test_a_single_want_reports_the_album(self):
        aid = self._unwanted("One")
        self.db.set_album_wanted(aid, True)
        self.assertEqual(self.heard, [[aid]])

    def test_re_wanting_an_already_wanted_album_reports_nothing(self):
        aid = self._album("Already")  # wanted by the fixture
        self.heard.clear()
        self.db.set_album_wanted(aid, True)
        self.db.set_albums_wanted_bulk([aid], True)
        self.assertEqual(self.heard, [])

    def test_unwanting_reports_nothing(self):
        aid = self._album("Leaving")
        self.heard.clear()
        self.db.set_album_wanted(aid, False)
        self.assertEqual(self.heard, [])

    def test_bulk_reports_only_the_albums_that_flipped(self):
        a = self._unwanted("A")
        b = self._album("B")  # already wanted
        self.heard.clear()
        self.db.set_albums_wanted_bulk([a, b, 999_999], True)
        self.assertEqual(self.heard, [[a]])

    def test_want_all_for_an_artist_reports_its_flipped_albums(self):
        aid = self._unwanted("Artist Album")
        artist_id = self.db.get_album(aid)["artist_id"]
        self.db.set_wanted_for_artist(artist_id, True)
        self.assertEqual(self.heard, [[aid]])

    def test_a_blocked_artist_reports_nothing(self):
        aid = self._unwanted("Blocked")
        self.db.add_artist_block(name="Artist Blocked")
        self.db.set_album_wanted(aid, True)
        self.assertEqual(self.heard, [])

    def test_a_failing_listener_never_fails_the_write(self):
        def _boom(ids):
            raise RuntimeError("listener boom")
        self.db.add_wanted_listener(_boom)
        aid = self._unwanted("Sturdy")
        with self.assertLogs("db", level="ERROR"):
            self.db.set_album_wanted(aid, True)
        self.assertEqual(self.db.get_album(aid)["wanted"], 1)
        self.assertEqual(self.heard, [[aid]])  # the other listener still ran


class QueueOrderTest(_Fixture):
    """The backlog follows the downloader's queue order, not album id."""

    def test_a_prioritised_artist_is_filled_before_older_albums(self):
        old = self._album("Old", tracks=self._rows(("A", None)))
        new = self._album("New", tracks=self._rows(("B", None)))
        self.assertEqual([a["id"] for a in self.db.albums_needing_durations(10)],
                         [old, new])
        self.db.reorder_wanted_artists([self.db.get_album(new)["artist_id"]])
        self.assertEqual([a["id"] for a in self.db.albums_needing_durations(10)],
                         [new, old])

    def test_it_is_the_claim_order(self):
        # Whatever the downloader would claim first is filled first.
        ids = [self._album(t, tracks=self._rows(("x", None))) for t in "CAB"]
        self.db.reorder_wanted_artists(
            [self.db.get_album(ids[2])["artist_id"],
             self.db.get_album(ids[0])["artist_id"]])
        claim_order = [r["id"] for r in self.db._connect().execute(
            db_module.CLAIM_SELECT_SQL, (0, "w", 0, 10))]
        self.assertEqual([a["id"] for a in self.db.albums_needing_durations(10)],
                         claim_order)

    def test_artist_fifo_counts_every_wanted_album(self):
        # Artist X was queued first (its complete album is oldest); its gapped
        # album came later. The FIFO key must still rank X ahead of Y.
        x_done = self._album("X", tracks=self._rows(("a", 100)))
        y_gap = self._album("Y", tracks=self._rows(("b", None)))
        x_artist = self.db.get_album(x_done)["artist_id"]
        self.db.upsert_albums(x_artist, [{
            "title": "X Later", "year": 1999, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 900,
            "discogs_release_id": None, "mb_release_group_id": None,
            "deezer_album_id": None}])
        x_gap = next(a["id"] for a in self.db.get_albums_for_artist(x_artist)
                     if a["title"] == "X Later")
        self.db.save_tracks(x_gap, self._rows(("c", None)))
        self.db.set_album_wanted(x_gap, True)
        self.assertEqual([a["id"] for a in self.db.albums_needing_durations(10)],
                         [x_gap, y_gap])


class WantedToFillTest(_Fixture):
    def test_picks_trackless_and_gapped_albums_in_the_order_given(self):
        gapped = self._album("Gapped", tracks=self._rows(("a", None)))
        trackless = self._album("Trackless", tracks=None)
        complete = self._album("Complete", tracks=self._rows(("a", 100)))
        unwanted = self._album("Unwanted", wanted=False, tracks=None)
        got = self.db.wanted_albums_to_fill([trackless, complete, gapped, unwanted])
        self.assertEqual([a["id"] for a in got], [trackless, gapped])

    def test_recently_checked_albums_are_left_alone(self):
        gapped = self._album("Gapped", tracks=self._rows(("a", None)))
        trackless = self._album("Trackless", tracks=None)
        self.db.mark_durations_checked(gapped)
        self.db.mark_tracks_checked(trackless)
        self.assertEqual(self.db.wanted_albums_to_fill([gapped, trackless]), [])


class FillJustWantedTest(_Fixture):
    def test_a_trackless_album_gets_a_tracklist_with_durations(self):
        aid = self._album("Fresh", tracks=None)
        reg = _FakeRegistry(
            discogs=_FakeDiscogs(tracks={100: [RemoteTrack(1, 1, "Airbag", None)]}),
            musicbrainz=_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}))
        self.assertEqual(sync.fill_just_wanted(reg, self.db, [aid]), (1, 1))
        self.assertEqual(self._durations(aid), [284])

    def test_a_gapped_album_is_filled_in_place(self):
        aid = self._album("Gapped", tracks=self._rows(("Airbag", None)))
        reg = _FakeRegistry(musicbrainz=_FakeMB(
            tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}))
        self.assertEqual(sync.fill_just_wanted(reg, self.db, [aid]), (1, 1))
        self.assertEqual(self._durations(aid), [284])
        self.assertIsNotNone(self._checked_at(aid))

    def test_one_album_raising_does_not_stop_the_rest(self):
        bad = self._album("Bad", tracks=self._rows(("x", None)))
        good = self._album("Good", tracks=self._rows(("Airbag", None)))
        reg = _FakeRegistry(musicbrainz=_FakeMB(
            tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}))
        real = sync._backfill_album

        def _flaky(sources, db, album):
            if album["id"] == bad:
                raise RuntimeError("boom")
            return real(sources, db, album)

        with patch.object(sync, "_backfill_album", side_effect=_flaky), \
                self.assertLogs("sync", level="ERROR"):
            sync.fill_just_wanted(reg, self.db, [bad, good])
        self.assertEqual(self._durations(good), [284])


class HintLoopTest(_Fixture):
    """main's backfill loop: a just-wanted album is filled at once, not when
    the 5-minute pass comes round."""

    def setUp(self):
        super().setUp()
        import main
        self._main = main
        with main._duration_hints_lock:
            main._duration_hints.clear()
        main._duration_backfill_stop.clear()
        main._duration_backfill_wake.clear()

    def tearDown(self):
        self._main._duration_backfill_stop.set()
        self._main._duration_backfill_wake.set()
        super().tearDown()

    def test_hints_keep_their_order_and_dedupe(self):
        self._main._hint_just_wanted([3, 1])
        self._main._hint_just_wanted([1, 2])
        self.assertEqual(self._main._take_hints(2), [3, 1])
        self.assertEqual(self._main._take_hints(10), [2])

    def test_a_flood_keeps_only_the_newest_hints(self):
        # An importer's want-all must not pin the fill for hours; whatever is
        # dropped is still reached by the queue-ordered backlog.
        with patch.object(self._main, "DURATION_HINT_PENDING_MAX", 3), \
                self.assertLogs("main", level="INFO") as logs:
            self._main._hint_just_wanted([1, 2, 3, 4, 5])
            self._main._hint_just_wanted([9])  # wanted by hand, mid-flood
        self.assertEqual(self._main._take_hints(10), [4, 5, 9])
        self.assertTrue(any("left to the queue-ordered backlog" in m
                            for m in logs.output))

    def test_a_hint_is_filled_without_waiting_for_the_interval(self):
        import threading
        filled = threading.Event()
        seen: list[list[int]] = []

        def _fill(_reg, ids):
            seen.append(ids)
            filled.set()
            return 0

        with patch.object(self._main, "DURATION_BACKFILL_INTERVAL_SECONDS", 3600), \
                patch.object(self._main, "_duration_fill_hinted_once", side_effect=_fill), \
                patch.object(self._main, "_duration_backfill_once") as backlog:
            worker = threading.Thread(
                target=self._main._duration_backfill_loop, args=(object(),))
            worker.start()
            self._main._hint_just_wanted([7, 8])
            self.assertTrue(filled.wait(5))
            self._main._duration_backfill_stop.set()
            self._main._duration_backfill_wake.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(seen, [[7, 8]])
        backlog.assert_not_called()  # the 1-hour backlog clock never ran out

    def test_a_flood_drains_in_batches_with_the_short_gap(self):
        import threading
        seen: list[list[int]] = []
        done = threading.Event()

        def _fill(_reg, ids):
            seen.append(ids)
            if sum(map(len, seen)) >= 5:
                done.set()
            return 0

        with patch.object(self._main, "DURATION_BACKFILL_INTERVAL_SECONDS", 3600), \
                patch.object(self._main, "DURATION_BACKFILL_BATCH", 2), \
                patch.object(self._main, "DURATION_HINT_GAP_SECONDS", 0.05), \
                patch.object(self._main, "_duration_fill_hinted_once", side_effect=_fill), \
                patch.object(self._main, "_duration_backfill_once"):
            worker = threading.Thread(
                target=self._main._duration_backfill_loop, args=(object(),))
            worker.start()
            self._main._hint_just_wanted([1, 2, 3, 4, 5])
            self.assertTrue(done.wait(5))
            self._main._duration_backfill_stop.set()
            self._main._duration_backfill_wake.set()
            worker.join(5)
        self.assertEqual(seen, [[1, 2], [3, 4], [5]])

    def test_end_to_end_wanting_through_the_api_fills_durations(self):
        # The whole chain in the running app: POST /albums/{id}/wanted ->
        # db listener -> hint -> backfill thread -> sources -> tracks. The
        # backlog interval is an hour, so only the hint can have filled it.
        import time as _time
        from starlette.testclient import TestClient
        aid = self._album("Queued", wanted=False, tracks=self._rows(("Airbag", None)))
        reg = _FakeRegistry(musicbrainz=_FakeMB(
            tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]}))
        reg.close = lambda: None  # the app closes its registry on shutdown
        saved = (self._main.db, getattr(self._main.app.state, "db", None),
                 self._main.SEEKR_API_KEY)
        self._main.db = self.db
        self._main.app.state.db = self.db
        self._main.SEEKR_API_KEY = "test-key"
        try:
            with patch.object(self._main, "build_sources_from_env", return_value=reg), \
                    patch.object(self._main, "DURATION_BACKFILL_INTERVAL_SECONDS", 3600):
                with TestClient(self._main.app) as client:
                    r = client.post(f"/albums/{aid}/wanted",
                                    headers={"X-API-Key": "test-key"})
                    self.assertEqual(r.status_code, 200)
                    deadline = _time.monotonic() + 10
                    while (self._durations(aid) != [284]
                           and _time.monotonic() < deadline):
                        _time.sleep(0.05)
        finally:
            (self._main.db, self._main.app.state.db,
             self._main.SEEKR_API_KEY) = saved
        self.assertEqual(self._durations(aid), [284])

    def test_the_lifespan_registers_the_listener(self):
        from unittest.mock import MagicMock
        from starlette.testclient import TestClient
        saved = (self._main.db, getattr(self._main.app.state, "db", None),
                 self._main.SEEKR_API_KEY)
        self._main.db = self.db
        self._main.app.state.db = self.db
        self._main.SEEKR_API_KEY = "test-key"
        try:
            with patch.object(self._main, "build_sources_from_env",
                              return_value=MagicMock()):
                with TestClient(self._main.app):
                    self.assertIn(self._main._hint_just_wanted,
                                  self.db._wanted_listeners)
        finally:
            (self._main.db, self._main.app.state.db,
             self._main.SEEKR_API_KEY) = saved
