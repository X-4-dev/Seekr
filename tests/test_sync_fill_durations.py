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

        def test_the_api_accepts_it(self):
            with patch.object(main, "sync_all_artists", return_value=[]) as syn:
                r = self.client.post("/sync?fill_durations=true&skip_synced_within=1d",
                                     headers=_HEADERS)
            self.assertEqual(r.json()["fill_durations"], True)
            self.assertIs(syn.call_args.kwargs["fill_durations"], True)


if __name__ == "__main__":
    unittest.main()
