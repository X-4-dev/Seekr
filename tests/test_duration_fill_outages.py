"""An outage must never be recorded as "this album has no durations to borrow".

The source clients' fetch_tracks go through `get`, which returns None both when
a source answered "no such tracklist" and when it did not answer at all (5xx,
transport failure, a throttle that outlived its retry). The duration fill read
None as "nothing to borrow" and stamped the album durations_checked_at -- so a
bad hour at MusicBrainz during a days-long full-library fill would mark every
album it touched as checked, with nothing filled, and skip them for
DURATION_RECHECK_DAYS. The failure-as-a-verdict shape SourceUnavailable and
get_json_strict already exist to prevent.

Now the fill asks its donors in strict mode: an outage raises, the album is
left UNSTAMPED (retried next pass) and counted as unreachable.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import sync
from sources import RemoteAlbum, RemoteTrack, SourceUnavailable
from sources import deezer as deezer_mod, discogs as discogs_mod, musicbrainz as mb_mod
from tests.test_sync import _FakeDiscogs, _FakeMB, _FakeRegistry, _SyncDBFixture


class StrictFetchTracksTest(unittest.TestCase):
    """Each client's fetch_tracks(strict=True) raises on an outage and still
    returns None for a genuine not-found; strict=False is unchanged."""

    def _clients(self):
        from tests import test_deezer, test_discogs, test_musicbrainz
        return [(test_musicbrainz._make_client(), "fetch_tracks", ("rg",)),
                (test_deezer._make_client(), "fetch_tracks", (1,)),
                (test_discogs._make_client(), "fetch_tracks", (1,)),
                (test_discogs._make_client(), "fetch_tracks_for_release", (1,))]

    def test_strict_raises_on_an_outage(self):
        for client, method, args in self._clients():
            with self.subTest(client=type(client).__name__, method=method), \
                 patch.object(client, "get_strict", side_effect=SourceUnavailable("down")), \
                 patch.object(client, "get", return_value=None):
                with self.assertRaises(SourceUnavailable):
                    getattr(client, method)(*args, strict=True)

    def test_strict_not_found_is_none(self):
        for client, method, args in self._clients():
            with self.subTest(client=type(client).__name__, method=method), \
                 patch.object(client, "get_strict", return_value=None):
                self.assertIsNone(getattr(client, method)(*args, strict=True))

    def test_the_default_is_unchanged(self):
        for client, method, args in self._clients():
            with self.subTest(client=type(client).__name__, method=method), \
                 patch.object(client, "get_strict", side_effect=AssertionError("strict used")), \
                 patch.object(client, "get", return_value=None):
                self.assertIsNone(getattr(client, method)(*args))


class _DownMB(_FakeMB):
    """MusicBrainz having a bad hour: strict calls raise, lax calls return None."""

    def fetch_tracks(self, rg_id, strict=False):
        if strict:
            raise SourceUnavailable("musicbrainz: 503")
        return None


class _Fixture(_SyncDBFixture):
    def _seed(self):
        aid, _ = self.db.add_artist(source="discogs", source_artist_id="10", name="Radiohead",
                                    discogs_id=10, monitor_mode="all")
        reg = _FakeRegistry(discogs=_FakeDiscogs(
            albums=[(RemoteAlbum("OK Computer", 1997, "Album", source_album_id="100"), 100)],
            tracks={100: [RemoteTrack(1, 1, "Airbag")]}))
        sync.sync_artist(reg, self.db, aid)
        album = self.db.get_albums_for_artist(aid)[0]
        self.db.update_album_source_id(album["id"], "mb_release_group_id", "rg-1")
        return aid, album["id"]

    def _reg(self, mb):
        return _FakeRegistry(
            discogs=_FakeDiscogs(
                albums=[(RemoteAlbum("OK Computer", 1997, "Album", source_album_id="100"), 100)],
                tracks={100: [RemoteTrack(1, 1, "Airbag")]}),
            musicbrainz=mb)

    def _checked(self, album_id):
        with self.db._ro() as conn:
            return conn.execute("SELECT durations_checked_at FROM albums WHERE id = ?",
                                (album_id,)).fetchone()[0]


class OutageIsNotAVerdictTest(_Fixture):
    def test_an_outage_leaves_the_album_unstamped(self):
        _, album_id = self._seed()
        filled = sync.backfill_album_durations(self._reg(_DownMB()), self.db,
                                               self.db.get_album(album_id))
        self.assertEqual(filled, 0)
        self.assertIsNone(self._checked(album_id), "an outage must not park the album for 30 days")

    def test_a_real_no_answer_still_stamps(self):
        _, album_id = self._seed()
        sync.backfill_album_durations(self._reg(_FakeMB(tracks={})), self.db,
                                      self.db.get_album(album_id))
        self.assertIsNotNone(self._checked(album_id))

    def test_donors_are_asked_strictly(self):
        _, album_id = self._seed()
        seen = []

        class _Recording(_FakeMB):
            def fetch_tracks(self, rg_id, strict=False):
                seen.append(strict)
                return [RemoteTrack(1, 1, "Airbag", 284)]

        sync.backfill_album_durations(self._reg(_Recording()), self.db, self.db.get_album(album_id))
        self.assertEqual(seen, [True])

    def test_the_album_is_retried_once_the_source_is_back(self):
        _, album_id = self._seed()
        sync.backfill_album_durations(self._reg(_DownMB()), self.db, self.db.get_album(album_id))
        filled = sync.backfill_album_durations(
            self._reg(_FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]})),
            self.db, self.db.get_album(album_id))
        self.assertEqual(filled, 1)


class SyncReportsUnreachableTest(_Fixture):
    def test_the_sync_counts_albums_left_for_an_outage(self):
        aid, album_id = self._seed()
        report = sync.sync_artist(self._reg(_DownMB()), self.db, aid, fill_durations=True)
        self.assertEqual((report.durations_filled, report.durations_unreachable), (0, 1))
        self.assertIsNone(self._checked(album_id))

    def test_the_summary_carries_it(self):
        reports = [sync.SyncReport(artist_name="A", durations_filled=3, durations_unreachable=2)]
        summary = sync.summarize_sync_reports(reports, 1.0)
        self.assertEqual((summary["durations"], summary["durations_unreachable"]), (3, 2))

    def test_the_per_artist_log_line_shows_the_fill(self):
        aid, _ = self._seed()
        mb = _FakeMB(tracks={"rg-1": [RemoteTrack(1, 1, "Airbag", 284)]})
        with self.assertLogs("sync", level="INFO") as logs:
            sync.sync_all_artists(self._reg(mb), self.db, max_workers=2, fill_durations=True)
        line = next(m for m in logs.output if "Radiohead:" in m and "albums" in m)
        self.assertIn("1 durations filled", line)

    def test_the_log_line_is_unchanged_without_the_option(self):
        self._seed()
        with self.assertLogs("sync", level="INFO") as logs:
            sync.sync_all_artists(self._reg(_FakeMB()), self.db, max_workers=2)
        line = next(m for m in logs.output if "Radiohead:" in m and "albums" in m)
        self.assertNotIn("durations", line)


try:
    from starlette.testclient import TestClient  # noqa: F401
    _HAS_TESTCLIENT = True
except ImportError:  # pragma: no cover
    _HAS_TESTCLIENT = False

if _HAS_TESTCLIENT:
    import main
    import web
    from tests.test_web_routes import _HEADERS, _RouteFixture

    class StatusPanelTest(_RouteFixture):
        def test_unreachable_albums_are_shown(self):
            main.app.state.full_sync_state = {"summary": None, "error": None, "params": None}
            report = sync.SyncReport(artist_name="A", durations_filled=5, durations_unreachable=7)
            with patch.multiple(web, _csrf_header_ok=lambda r: True, _csrf_value_ok=lambda r, t: True), \
                 patch.object(web, "sync_all_artists", return_value=[report]):
                self.client.post("/ui/sync/start", headers=_HEADERS,
                                 data={"skip": "1", "fill_durations": "on"})
            text = self.client.get("/ui/partials/sync-status", headers=_HEADERS).text
            self.assertIn("source unavailable", text)
            self.assertIn(">7<", text)


if __name__ == "__main__":
    unittest.main()
