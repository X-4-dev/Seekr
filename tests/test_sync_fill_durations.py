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
        self._run()
        with patch.object(sync, "_backfill_album") as backfill:
            self._run()
        backfill.assert_not_called()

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

    def test_a_source_outage_leaves_the_album_for_the_next_run(self):
        aid, album_id = self._seed()
        with patch.object(sync, "_backfill_album", return_value=(0, False)):
            _, reports = self._run()
        self.assertEqual(
            sync.summarize_sync_reports(reports, 1.0)["durations_unreachable"], 1)
        self.assertEqual(len(self.db.albums_needing_durations_for_artist(aid)), 1)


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
