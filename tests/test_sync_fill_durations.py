"""Full sync option: fill missing track durations for the artists it visits.

A full sync fetches tracks only for albums that have NONE (tracks_synced_at is
NULL), so it never adds durations to an existing tracklist -- and 86% of stored
tracks have none (measured 2026-09-23 on a copy of the production library,
because rows synced before m029 are never re-synced). With `fill_durations`,
each artist the sync visits also gets the in-place fill the wanted-album
backfill uses (sync.backfill_album_durations): durations borrowed only from a
source tracklist that lines up, never replacing a tracklist, and stamped in
albums.durations_checked_at so a repeat run inside DURATION_RECHECK_DAYS does
not ask again.
"""
from __future__ import annotations

import threading
import unittest
from datetime import timedelta
from unittest.mock import patch

import sync
from sources import RemoteAlbum, RemoteTrack
from tests.test_sync import _FakeDiscogs, _FakeMB, _FakeRegistry, _SyncDBFixture


class _Artist(_SyncDBFixture):
    """One Discogs artist whose album already has a tracklist without durations,
    and a MusicBrainz tracklist for it that does carry them."""

    def _seed(self, *, owned=False):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="10", name="Radiohead",
            discogs_id=10, monitor_mode="all",
        )
        reg = _FakeRegistry(discogs=_FakeDiscogs(
            albums=[(RemoteAlbum("OK Computer", 1997, "Album", source_album_id="100"), 100)],
            tracks={100: [RemoteTrack(1, 1, "Airbag"), RemoteTrack(2, 2, "Lucky")]},
        ))
        sync.sync_artist(reg, self.db, aid)  # stores the tracklist, no durations
        album = self.db.get_albums_for_artist(aid)[0]
        self.db.update_album_source_id(album["id"], "mb_release_group_id", "rg-1")
        if owned:
            self.db.set_owned(album["id"], True)
        return aid, album["id"]

    def _registry(self):
        return _FakeRegistry(
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("OK Computer", 1997, "Album", source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Airbag"), RemoteTrack(2, 2, "Lucky")]},
            ),
            musicbrainz=_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284),
                                                  RemoteTrack(1, 2, "Lucky", 259)]}),
        )

    def _durations(self, album_id):
        with self.db._ro() as conn:
            return [r[0] for r in conn.execute(
                "SELECT duration_s FROM tracks WHERE album_id = ? ORDER BY medium_number, position",
                (album_id,))]


class SelectionTest(_Artist):
    def test_an_album_in_scope_with_gaps_is_selected(self):
        aid, album_id = self._seed()
        got = self.db.albums_needing_durations_for_artist(aid, "missing")
        self.assertEqual([a["id"] for a in got], [album_id])

    def test_the_track_scope_applies(self):
        aid, _ = self._seed()
        self.assertEqual(self.db.albums_needing_durations_for_artist(aid, "owned"), [])

    def test_a_recently_checked_album_is_not(self):
        aid, album_id = self._seed()
        self.db.mark_durations_checked(album_id)
        self.assertEqual(self.db.albums_needing_durations_for_artist(aid, "missing"), [])

    def test_another_artists_albums_are_not(self):
        aid, _ = self._seed()
        self.assertEqual(self.db.albums_needing_durations_for_artist(aid + 999, "missing"), [])


class SyncArtistTest(_Artist):
    def test_fill_durations_fills_an_existing_tracklist(self):
        aid, album_id = self._seed()
        report = sync.sync_artist(self._registry(), self.db, aid, fill_durations=True)
        self.assertEqual(self._durations(album_id), [284, 259])
        self.assertEqual(report.durations_filled, 2)

    def test_without_the_option_nothing_is_filled(self):
        aid, album_id = self._seed()
        report = sync.sync_artist(self._registry(), self.db, aid)
        self.assertEqual(self._durations(album_id), [None, None])
        self.assertEqual(report.durations_filled, 0)

    def test_the_tracklist_is_not_replaced(self):
        aid, album_id = self._seed()
        sync.sync_artist(self._registry(), self.db, aid, fill_durations=True)
        with self.db._ro() as conn:
            rows = conn.execute("SELECT medium_number, title FROM tracks WHERE album_id = ? "
                                "ORDER BY position", (album_id,)).fetchall()
        # Discogs' vinyl sides stay; only durations were borrowed.
        self.assertEqual([tuple(r) for r in rows], [(1, "Airbag"), (2, "Lucky")])

    def test_one_album_failing_does_not_fail_the_artist(self):
        aid, _ = self._seed()
        with patch.object(sync, "_backfill_album", side_effect=RuntimeError("boom")):
            report = sync.sync_artist(self._registry(), self.db, aid, fill_durations=True)
        self.assertEqual(report.durations_filled, 0)
        # Counted, not hidden: the album was left for the next run.
        self.assertEqual(report.durations_unreachable, 1)
        self.assertEqual(report.errors, [])


class SyncAllArtistsTest(_Artist):
    def test_the_option_reaches_every_artist(self):
        aid, album_id = self._seed()
        reports = sync.sync_all_artists(self._registry(), self.db, max_workers=2,
                                        fill_durations=True)
        self.assertEqual(self._durations(album_id), [284, 259])
        self.assertEqual(sync.summarize_sync_reports(reports, 1.0)["durations"], 2)

    def test_off_by_default(self):
        aid, album_id = self._seed()
        sync.sync_all_artists(self._registry(), self.db, max_workers=2)
        self.assertEqual(self._durations(album_id), [None, None])

    def test_the_fill_goes_through_the_per_source_pipeline(self):
        aid, album_id = self._seed()
        with patch.object(sync, "_DurationPipeline",
                          wraps=sync._DurationPipeline) as made, \
                patch.object(sync, "_backfill_album") as pooled:
            sync.sync_all_artists(self._registry(), self.db, max_workers=2,
                                  fill_durations=True)
        self.assertEqual(made.call_count, 1)
        pooled.assert_not_called()  # not the album pool's one-thread fill
        self.assertEqual(self._durations(album_id), [284, 259])

    def test_no_pipeline_without_the_option(self):
        self._seed()
        with patch.object(sync, "_DurationPipeline") as made:
            sync.sync_all_artists(self._registry(), self.db, max_workers=2)
        made.assert_not_called()


class DurationsOnlyTest(_Artist):
    """durations_only: the fill and nothing else, over what a previous sync
    stored. In prod's 2026-10-02 full sync, discography listings were 71% of
    artist-worker time and artwork 23% -- all of it paid again by a sync run
    only to fill durations."""

    def _run(self, reg=None, **kwargs):
        reg = reg or self._registry()
        return reg, sync.sync_all_artists(reg, self.db, max_workers=2,
                                          durations_only=True, **kwargs)

    def _synced_at(self, aid):
        return self.db.get_artist(aid)["synced_at"]

    def test_it_fills_without_listing_anything(self):
        aid, album_id = self._seed()
        reg, reports = self._run()
        self.assertEqual(self._durations(album_id), [284, 259])
        self.assertEqual(sync.summarize_sync_reports(reports, 1.0)["durations"], 2)
        self.assertEqual(reg.discogs.classify_calls, [])  # no list_albums

    def test_it_adds_no_albums_and_leaves_synced_at_alone(self):
        aid, _ = self._seed()
        before = self._synced_at(aid)
        reg = self._registry()
        reg.discogs._albums.append(
            (RemoteAlbum("Kid A", 2000, "Album", source_album_id="200"), 200))
        self._run(reg)
        self.assertEqual([a["title"] for a in self.db.get_albums_for_artist(aid)],
                         ["OK Computer"])
        self.assertEqual(self._synced_at(aid), before)

    def test_it_ignores_the_skip_window(self):
        # The artist was synced moments ago (by _seed). A skip window would
        # leave out exactly the artists whose stored tracklists are the point.
        aid, album_id = self._seed()
        self._run(skip_synced_within=timedelta(days=7))
        self.assertEqual(self._durations(album_id), [284, 259])

    def test_a_rerun_asks_no_source_again(self):
        aid, album_id = self._seed()
        reg = self._registry()
        self._run(reg)
        with patch.object(reg.musicbrainz, "fetch_tracks") as fetch:
            self._run(reg)
        fetch.assert_not_called()

    def test_the_track_scope_applies(self):
        aid, album_id = self._seed()
        self._run(track_scope="owned")
        self.assertEqual(self._durations(album_id), [None, None])

    def test_the_telemetry_records_what_it_filled(self):
        import json
        from pathlib import Path
        self._seed()
        self._run()
        root = Path(self.db.path).resolve().parent / "sync-telemetry"
        recs = [json.loads(line) for f in sorted(root.glob("sync-*.jsonl"))
                for line in f.read_text("utf-8").splitlines()]
        start = [r for r in recs if r["t"] == "start"][-1]
        self.assertTrue(start["params"]["durations_only"])
        self.assertEqual([r["durations"] for r in recs if r["t"] == "artist"][-1], 2)
        self.assertEqual([r for r in recs if r["t"] == "end"][-1]["durations"], 2)
        # The albums went through the per-source pipeline, not the album pool.
        self.assertIn("musicbrainz",
                      [r for r in recs if r["t"] == "hb"][-1]["stage_queues"])

    def test_a_source_outage_leaves_the_album_for_the_next_run(self):
        aid, album_id = self._seed()
        reg = self._registry()
        with patch.object(reg.musicbrainz, "fetch_tracks",
                          side_effect=sync.SourceUnavailable("mirror down")):
            _, reports = self._run(reg)
        self.assertEqual(
            sync.summarize_sync_reports(reports, 1.0)["durations_unreachable"], 1)
        self.assertEqual(len(self.db.albums_needing_durations_for_artist(aid)), 1)


class _StubDB:
    """The four calls the pipeline makes, over in-memory tracklists."""

    def __init__(self, tracklists):
        self._tracklists = tracklists  # album id -> [(title, duration_s)]
        self.fills: dict[int, list] = {}
        self.checked: set[int] = set()

    def get_album_track_rows(self, album_id):
        return [{"medium_number": 1, "position": i, "title": title, "duration_s": d}
                for i, (title, d) in enumerate(self._tracklists[album_id], 1)]

    def fill_track_durations(self, album_id, fills):
        self.fills[album_id] = fills
        return len(fills)

    def mark_durations_checked(self, album_id):
        self.checked.add(album_id)


class _Donor:
    """A source's fetch_tracks: answers from `tracks`, after `gate` opens
    when one is given, or raises SourceUnavailable for ids in `down`."""

    def __init__(self, tracks=None, gate=None, down=(), lane_count=1):
        self._tracks = tracks or {}
        self._gate = gate
        self._down = set(down)
        self.lane_count = lane_count
        self.calls: list = []
        self._lock = threading.Lock()

    def fetch_tracks(self, key, strict=False):
        with self._lock:
            self.calls.append(key)
        if self._gate is not None:
            self._gate.wait(10)
        if key in self._down:
            raise sync.SourceUnavailable("down")
        return self._tracks.get(key)

    fetch_tracks_for_release = fetch_tracks


_ORDER = ["musicbrainz", "deezer", "discogs"]
_TWO = [("A", None), ("B", None)]


def _album(album_id, *, rg=None, deezer=None, master=None):
    return {"id": album_id, "mb_release_group_id": rg, "deezer_album_id": deezer,
            "discogs_master_id": master, "discogs_release_id": None}


class DurationPipelineTest(unittest.TestCase):
    """durations-only runs move albums through one pool per source
    (sync._DurationPipeline), so a source at its budget queues albums
    instead of holding the threads every other source needs."""

    def setUp(self):
        patcher = patch.object(sync, "_source_order", return_value=list(_ORDER))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _pipeline(self, db, **donors):
        reg = _FakeRegistry(musicbrainz=donors.get("musicbrainz", _Donor()),
                            deezer=donors.get("deezer", _Donor()),
                            discogs=donors.get("discogs", _Donor()))
        pipe = sync._DurationPipeline(reg, db)
        self.addCleanup(pipe.shutdown)
        return reg, pipe

    def test_a_saturated_source_does_not_hold_up_another(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        db = _StubDB({i: _TWO for i in range(1, 6)})
        reg, pipe = self._pipeline(
            db, deezer=_Donor(tracks={}, gate=gate),
            musicbrainz=_Donor(tracks={"rg": [RemoteTrack(1, 1, "A", 1),
                                              RemoteTrack(1, 2, "B", 2)]}))
        # Four Deezer-only albums: more than Deezer's two threads.
        stuck = [pipe.submit(_album(i, deezer=i)) for i in range(1, 5)]
        quick = pipe.submit(_album(5, rg="rg"))
        self.assertEqual(quick.result(timeout=5), (2, True))
        self.assertFalse(any(f.done() for f in stuck))
        self.assertEqual(pipe.queued().get("deezer"), 2)
        gate.set()
        self.assertEqual([f.result(timeout=5) for f in stuck], [(0, True)] * 4)

    def test_donors_are_asked_in_order_only_while_gaps_remain(self):
        db = _StubDB({1: _TWO})
        reg, pipe = self._pipeline(
            db,
            musicbrainz=_Donor(tracks={"rg": [RemoteTrack(1, 1, "A", 1),
                                              RemoteTrack(1, 2, "B", None)]}),
            deezer=_Donor(tracks={7: [RemoteTrack(1, 1, "A", 9),
                                      RemoteTrack(1, 2, "B", 2)]}),
            discogs=_Donor(tracks={8: [RemoteTrack(1, 1, "A", 3),
                                       RemoteTrack(1, 2, "B", 3)]}))
        result = pipe.submit(_album(1, rg="rg", deezer=7, master=8)).result(timeout=5)
        self.assertEqual(result, (2, True))
        # Deezer filled only the gap MusicBrainz left; Discogs was not asked.
        self.assertEqual(db.fills[1], [(1, 1, 1), (1, 2, 2)])
        self.assertEqual(reg.discogs.calls, [])
        # Nor even queued for: a full album must not wait in a busy stage.
        self.assertNotIn("discogs", pipe.queued())
        self.assertEqual(db.checked, {1})

    def test_an_outage_is_not_stamped_and_the_next_donor_still_answers(self):
        db = _StubDB({1: _TWO})
        reg, pipe = self._pipeline(
            db, musicbrainz=_Donor(down={"rg"}),
            deezer=_Donor(tracks={7: [RemoteTrack(1, 1, "A", 1),
                                      RemoteTrack(1, 2, "B", 2)]}))
        result = pipe.submit(_album(1, rg="rg", deezer=7)).result(timeout=5)
        self.assertEqual(result, (2, False))
        self.assertEqual(db.fills[1], [(1, 1, 1), (1, 2, 2)])
        self.assertEqual(db.checked, set())

    def test_a_tracklist_that_does_not_line_up_lends_nothing(self):
        db = _StubDB({1: _TWO})
        reg, pipe = self._pipeline(
            db, musicbrainz=_Donor(tracks={"rg": [RemoteTrack(1, 1, "A", 1)]}))
        self.assertEqual(pipe.submit(_album(1, rg="rg")).result(timeout=5), (0, True))
        self.assertEqual(db.fills[1], [])

    def test_a_source_without_the_albums_id_is_not_queued(self):
        db = _StubDB({1: _TWO})
        reg, pipe = self._pipeline(db)
        self.assertEqual(pipe.submit(_album(1, rg="rg")).result(timeout=5), (0, True))
        self.assertEqual(set(pipe.queued()), {"musicbrainz"})
        self.assertEqual(db.checked, {1})

    def test_an_album_without_gaps_asks_no_one_and_is_stamped(self):
        db = _StubDB({1: [("A", 1)], 2: []})
        reg, pipe = self._pipeline(db)
        self.assertEqual(pipe.submit(_album(1, rg="rg")).result(timeout=5), (0, True))
        self.assertEqual(pipe.submit(_album(2, rg="rg")).result(timeout=5), (0, True))
        self.assertEqual(reg.musicbrainz.calls, [])
        self.assertEqual(db.fills, {})
        self.assertEqual(db.checked, {1, 2})

    def test_a_failure_reads_as_unreachable_and_is_logged(self):
        db = _StubDB({1: _TWO})
        db.fill_track_durations = lambda *a: (_ for _ in ()).throw(RuntimeError("disk"))
        reg, pipe = self._pipeline(
            db, musicbrainz=_Donor(tracks={"rg": [RemoteTrack(1, 1, "A", 1),
                                                  RemoteTrack(1, 2, "B", 2)]}))
        with self.assertLogs("sync", level="ERROR"):
            self.assertEqual(pipe.submit(_album(1, rg="rg")).result(timeout=5), (0, False))

    def test_the_skip_rule_matches_what_the_fetch_asks(self):
        # _sends_a_request restates which ids _fetch_tracks_from_source asks
        # each source by. If the two drift apart, the pipeline silently never
        # asks a source the fetch would have. Every combination of ids, every
        # source: "would send" must be exactly "the fetch called the client".
        import itertools
        from unittest.mock import MagicMock
        fields = ("mb_release_group_id", "deezer_album_id",
                  "discogs_master_id", "discogs_release_id")
        for present in itertools.product((False, True), repeat=len(fields)):
            album = {"id": 1, "title": "T",
                     **{f: (7 if p else None) for f, p in zip(fields, present)}}
            for source in _ORDER:
                reg = MagicMock()
                for client in (reg.musicbrainz, reg.deezer, reg.discogs):
                    client.fetch_tracks.return_value = None
                    client.fetch_tracks_for_release.return_value = None
                sync._fetch_tracks_from_source(reg, MagicMock(), album, source,
                                               None, strict=True)
                asked = bool(getattr(reg, source).method_calls)
                with self.subTest(source=source, album=album):
                    self.assertEqual(sync._sends_a_request(album, source), asked)

    def test_each_source_gets_two_threads_per_lane(self):
        reg, pipe = self._pipeline(_StubDB({}), deezer=_Donor(lane_count=8))
        self.assertEqual(pipe._pool("deezer")._max_workers, 16)

    def test_the_report_counts_one_task_per_album(self):
        db = _StubDB({1: _TWO})
        reg, pipe = self._pipeline(
            db, musicbrainz=_Donor(tracks={"rg": [RemoteTrack(1, 1, "A", 1),
                                                  RemoteTrack(1, 2, "B", None)]}),
            deezer=_Donor(tracks={7: [RemoteTrack(1, 1, "A", 1),
                                      RemoteTrack(1, 2, "B", 2)]}))
        report = sync.SyncReport(artist_name="x")
        pipe.submit(_album(1, rg="rg", deezer=7), report).result(timeout=5)
        self.assertEqual((report.dur_tasks, report.pool_tasks), (1, 0))

    def test_the_heartbeat_reports_each_stages_queue(self):
        reg, pipe = self._pipeline(_StubDB({}))
        pipe._pool("deezer")
        album_pool = sync.ThreadPoolExecutor(max_workers=1)
        self.addCleanup(album_pool.shutdown)
        tel = sync._SyncTelemetry(None, reg, album_pool, pipe)
        written = []
        tel._write = written.append
        tel.heartbeat()
        self.assertEqual(written[0]["stage_queues"], {"deezer": 0})
        # The album pool's own queue is still reported beside the stages.
        self.assertEqual(written[0]["album_queue"], 0)


try:
    from starlette.testclient import TestClient  # noqa: F401
    _HAS_TESTCLIENT = True
except ImportError:  # pragma: no cover
    _HAS_TESTCLIENT = False

if _HAS_TESTCLIENT:
    import main
    import web
    from tests.test_web_routes import _HEADERS, _RouteFixture

    class EntryPointTest(_RouteFixture):
        def setUp(self):
            super().setUp()
            main.app.state.full_sync_state = {"summary": None, "error": None, "params": None}

        def _no_csrf(self):
            return patch.multiple(web, _csrf_header_ok=lambda request: True,
                                  _csrf_value_ok=lambda request, token: True)

        def test_the_form_checkbox_reaches_the_sync(self):
            with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[]) as syn:
                self.client.post("/ui/sync/start", headers=_HEADERS,
                                 data={"skip": "1", "fill_durations": "on"})
            self.assertIs(syn.call_args.kwargs["fill_durations"], True)

        def test_the_form_default_is_off(self):
            with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[]) as syn:
                self.client.post("/ui/sync/start", headers=_HEADERS, data={"skip": "1"})
            self.assertIs(syn.call_args.kwargs["fill_durations"], False)

        def test_the_status_panel_reports_it(self):
            report = sync.SyncReport(artist_name="A", durations_filled=5)
            with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[report]):
                self.client.post("/ui/sync/start", headers=_HEADERS,
                                 data={"skip": "1", "fill_durations": "on"})
            text = self.client.get("/ui/partials/sync-status", headers=_HEADERS).text
            self.assertIn("Track durations filled", text)
            self.assertIn("fill durations", text)

        def test_the_durations_only_checkbox_reaches_the_sync(self):
            # The form's skip box defaults to 7d; durations only must not
            # pass it on (it would skip every artist synced this week).
            with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[]) as syn:
                self.client.post("/ui/sync/start", headers=_HEADERS,
                                 data={"skip": "7", "durations_only": "on"})
            kw = syn.call_args.kwargs
            self.assertIs(kw["durations_only"], True)
            self.assertIs(kw["fill_durations"], True)
            self.assertIsNone(kw["skip_synced_within"])

        def test_the_status_panel_reports_durations_only(self):
            report = sync.SyncReport(artist_name="A", durations_filled=5)
            with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[report]):
                self.client.post("/ui/sync/start", headers=_HEADERS,
                                 data={"skip": "7", "durations_only": "on"})
            text = self.client.get("/ui/partials/sync-status", headers=_HEADERS).text
            self.assertIn("Track durations filled", text)
            self.assertIn("durations only", text)
            self.assertNotIn("Albums synced", text)
            self.assertIn("No skip window", text)

        def test_the_api_accepts_durations_only(self):
            with patch.object(main, "sync_all_artists", return_value=[]) as syn:
                r = self.client.post("/sync?durations_only=true&skip_synced_within=7d",
                                     headers=_HEADERS)
            body = r.json()
            self.assertEqual((body["durations_only"], body["fill_durations"],
                              body["skip_synced_within"]), (True, True, None))
            self.assertIs(syn.call_args.kwargs["durations_only"], True)
            self.assertIsNone(syn.call_args.kwargs["skip_synced_within"])

        def test_the_api_accepts_it(self):
            with patch.object(main, "sync_all_artists", return_value=[]) as syn:
                r = self.client.post("/sync?fill_durations=true&skip_synced_within=1d",
                                     headers=_HEADERS)
            self.assertEqual(r.json()["fill_durations"], True)
            self.assertIs(syn.call_args.kwargs["fill_durations"], True)


if __name__ == "__main__":
    unittest.main()
