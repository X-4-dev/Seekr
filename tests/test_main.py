"""Tests for main.py route handlers.

The FastAPI routes are plain functions, so we exercise them directly with
main.db / main.sources swapped for a temp DB and a fake source registry.
This covers the request validation, error mapping (HTTPException codes),
and response shapes without needing an HTTP client (httpx/TestClient) —
keeping the suite dependency-free for CI.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import main
from db import Database
from sources import RemoteTrack


class _FakeClient:
    """One source client: get() returns a canned body, search/resolve are
    settable, and any of them can be made to raise."""

    def __init__(self, *, get_body=None, get_raises=False,
                 search=None, resolve=None):
        self._get_body = get_body
        self._get_raises = get_raises
        self._search = search if search is not None else []
        self._resolve = resolve

    def get(self, path, params=None):
        if self._get_raises:
            raise RuntimeError("boom")
        return self._get_body

    def search_artists(self, q):
        return self._search

    def resolve_artist(self, name):
        return self._resolve


class _FakeSources:
    def __init__(self, discogs=None, musicbrainz=None, deezer=None):
        self.discogs = discogs or _FakeClient()
        self.musicbrainz = musicbrainz or _FakeClient()
        self.deezer = deezer or _FakeClient()


class _MainFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self._saved_db = main.db
        self._saved_sources = getattr(main, "sources", None)
        main.db = self.db
        main.sources = _FakeSources()
        # Make sure no prior test left the full-sync lock held.
        if main._full_sync_lock.locked():
            main._full_sync_lock.release()

    def tearDown(self):
        main.db = self._saved_db
        if self._saved_sources is not None:
            main.sources = self._saved_sources
        if main._full_sync_lock.locked():
            main._full_sync_lock.release()
        self.db.close()
        self._tmp.cleanup()

    def _add_artist(self, name="Test", **kw):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=kw.pop("sid", "1"),
            name=name, **kw,
        )
        return aid


class HealthTest(_MainFixture):
    def test_ok(self):
        self.assertEqual(main.health(), {"status": "ok"})


class SessionSecretTest(unittest.TestCase):
    """_load_or_create_session_secret: explicit env wins; otherwise a secret
    is generated and persisted next to the DB and reused on the next call."""

    def test_explicit_env_wins(self):
        with patch.dict("os.environ", {"SEEKR_SESSION_SECRET": "explicit"}):
            self.assertEqual(main._load_or_create_session_secret(), "explicit")

    def test_generates_and_persists(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "seekr.db")
            with patch.dict(os.environ, {"SEEKR_DB_PATH": db_path}, clear=False):
                os.environ.pop("SEEKR_SESSION_SECRET", None)
                first = main._load_or_create_session_secret()
                second = main._load_or_create_session_secret()
            # resolve() canonicalises the tmp path (Windows short paths etc.),
            # so check the secret file under the same resolved parent the
            # function uses rather than the literal tmp string. Assert inside
            # the with-block, before the tempdir (and the file) are removed.
            secret_path = Path(db_path).resolve().parent / ".seekr_session_secret"
            self.assertTrue(first)
            self.assertEqual(first, second)  # persisted + reused
            self.assertTrue(secret_path.exists())


class ArtistReadTest(_MainFixture):
    def test_list_and_filter(self):
        self._add_artist("Portishead", sid="1")
        self._add_artist("Massive Attack", sid="2")
        self.assertEqual(len(main.list_artists(q=None)), 2)
        filtered = main.list_artists(q="port")
        self.assertEqual([a["name"] for a in filtered], ["Portishead"])

    def test_get_artist_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.get_artist(999)
        self.assertEqual(cm.exception.status_code, 404)

    def test_get_artist_ok(self):
        aid = self._add_artist()
        self.assertEqual(main.get_artist(aid)["id"], aid)

    def test_search_artists_passthrough(self):
        main.sources = _FakeSources(
            discogs=_FakeClient(search=[{"discogs_id": 1, "name": "X"}]),
        )
        self.assertEqual(main.search_artists("x")[0]["name"], "X")

    def test_disambiguation_suffix_stripped_on_serve(self):
        # The DB keeps the Discogs disambiguation suffix; the JSON API
        # strips it so consumers don't search external services for "(2)".
        aid = self._add_artist("Dubstar (2)", sid="9")
        self.assertEqual(self.db.get_artist(aid)["name"], "Dubstar (2)")
        self.assertEqual(main.get_artist(aid)["name"], "Dubstar")
        self.assertEqual(
            [a["name"] for a in main.list_artists(q=None)], ["Dubstar"]
        )


class AddArtistTest(_MainFixture):
    def _body(self, **kw):
        base = dict(source="discogs", source_artist_id="100",
                    name="New", discogs_id=100)
        base.update(kw)
        return main.ArtistAddRequest(**base)

    def test_empty_source_artist_id_400(self):
        with self.assertRaises(HTTPException) as cm:
            main.add_artist(self._body(source_artist_id=""))
        self.assertEqual(cm.exception.status_code, 400)

    def test_duplicate_cross_ref_409(self):
        self._add_artist("Existing", sid="100", discogs_id=100)
        with self.assertRaises(HTTPException) as cm:
            main.add_artist(self._body())
        self.assertEqual(cm.exception.status_code, 409)

    def test_ok_path_triggers_sync(self):
        report = SimpleNamespace(albums_synced=3, tracks_fetched=2,
                                 artist_name="New", errors=[])
        with patch.object(main, "sync_artist", return_value=report) as sync_mock:
            res = main.add_artist(self._body())
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["albums_synced"], 3)
        sync_mock.assert_called_once()

    def test_rollback_on_sync_failure(self):
        with patch.object(main, "sync_artist", side_effect=RuntimeError("x")):
            with self.assertRaises(HTTPException) as cm:
                main.add_artist(self._body())
        self.assertEqual(cm.exception.status_code, 500)
        # The half-added row was rolled back.
        self.assertIsNone(self.db.find_artist_by_any_cross_ref(discogs_id=100))

    def test_resolve_uses_de_disambiguated_name(self):
        # MB/Deezer don't know the Discogs "(2)" suffix, so resolution must
        # search the stripped name even though we persist the full one.
        seen: list[str] = []

        class _RecordingClient(_FakeClient):
            def resolve_artist(self, name):
                seen.append(name)
                return None

        main.sources = _FakeSources(
            musicbrainz=_RecordingClient(), deezer=_RecordingClient(),
        )
        report = SimpleNamespace(albums_synced=0, tracks_fetched=0,
                                 artist_name="Dubstar (2)", errors=[])
        with patch.object(main, "sync_artist", return_value=report):
            res = main.add_artist(self._body(name="Dubstar (2)"))
        self.assertEqual(seen, ["Dubstar", "Dubstar"])
        # The stored name keeps the suffix for disambiguation.
        self.assertEqual(
            self.db.get_artist(res["artist_id"])["name"], "Dubstar (2)"
        )


class SyncSingleTest(_MainFixture):
    def test_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.sync_single(999, tracks="missing")
        self.assertEqual(cm.exception.status_code, 404)

    def test_ok_forwards_track_scope(self):
        aid = self._add_artist()
        report = SimpleNamespace(albums_synced=1, tracks_fetched=0,
                                 artist_name="Test", errors=[])
        with patch.object(main, "sync_artist", return_value=report) as sm:
            res = main.sync_single(aid, tracks="all")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sm.call_args.kwargs["track_scope"], "all")


class ArtistWantedTest(_MainFixture):
    def test_mark_wanted_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.mark_artist_wanted(999)
        self.assertEqual(cm.exception.status_code, 404)

    def test_mark_wanted_ok(self):
        aid = self._add_artist(monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "A", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        with patch.object(main, "fetch_tracks_only_for_artist", return_value=0):
            res = main.mark_artist_wanted(aid)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)

    def test_unmark_wanted_404(self):
        with self.assertRaises(HTTPException):
            main.unmark_artist_wanted(999)

    def test_unmark_wanted_ok(self):
        aid = self._add_artist()
        self.assertEqual(main.unmark_artist_wanted(aid)["status"], "ok")


class RemoveAndMonitorTest(_MainFixture):
    def test_remove_404(self):
        with self.assertRaises(HTTPException):
            main.remove_artist(999)

    def test_remove_ok(self):
        aid = self._add_artist()
        self.assertEqual(main.remove_artist(aid)["status"], "ok")
        self.assertIsNone(self.db.get_artist(aid))

    def test_monitor_mode_404(self):
        with self.assertRaises(HTTPException):
            main.set_monitor_mode(999, main.MonitorModeRequest(monitor_mode="none"))

    def test_monitor_mode_ok(self):
        aid = self._add_artist(monitor_mode="all")
        res = main.set_monitor_mode(aid, main.MonitorModeRequest(monitor_mode="none"))
        self.assertEqual(res["monitor_mode"], "none")


class SourceLookupTest(_MainFixture):
    def test_discogs_artist_ok(self):
        main.sources = _FakeSources(
            discogs=_FakeClient(get_body={"id": 7, "name": "Band"}),
        )
        self.assertEqual(main.lookup_discogs_artist(7), {"id": 7, "name": "Band"})

    def test_discogs_artist_404_on_empty(self):
        main.sources = _FakeSources(discogs=_FakeClient(get_body=None))
        with self.assertRaises(HTTPException) as cm:
            main.lookup_discogs_artist(7)
        self.assertEqual(cm.exception.status_code, 404)

    def test_discogs_artist_502_on_error(self):
        main.sources = _FakeSources(discogs=_FakeClient(get_raises=True))
        with self.assertRaises(HTTPException) as cm:
            main.lookup_discogs_artist(7)
        self.assertEqual(cm.exception.status_code, 502)

    def test_mb_artist_invalid_id_400(self):
        with self.assertRaises(HTTPException) as cm:
            main.lookup_musicbrainz_artist("not-a-uuid")
        self.assertEqual(cm.exception.status_code, 400)

    def test_mb_artist_ok(self):
        uuid = "8538e728-ca0b-4321-b7e5-cff6565dd4c0"
        main.sources = _FakeSources(
            musicbrainz=_FakeClient(get_body={"id": uuid, "name": "Band"}),
        )
        self.assertEqual(main.lookup_musicbrainz_artist(uuid)["name"], "Band")

    def test_deezer_artist_error_envelope_404(self):
        main.sources = _FakeSources(
            deezer=_FakeClient(get_body={"error": {"code": 800}}),
        )
        with self.assertRaises(HTTPException) as cm:
            main.lookup_deezer_artist(7)
        self.assertEqual(cm.exception.status_code, 404)


class AlbumEndpointsTest(_MainFixture):
    def setUp(self):
        super().setUp()
        self.aid = self._add_artist(monitor_mode="all")
        self.db.upsert_albums(self.aid, [{
            "title": "A", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def test_artist_albums_404(self):
        with self.assertRaises(HTTPException):
            main.artist_albums(999)

    def test_artist_albums_ok(self):
        self.assertEqual(len(main.artist_albums(self.aid)), 1)

    def test_missing_albums_ok(self):
        self.assertEqual(len(main.missing_albums(self.aid)), 1)

    def test_mark_owned_then_already_owned(self):
        self.assertEqual(main.mark_owned(self.album_id)["status"], "ok")
        self.assertEqual(main.mark_owned(self.album_id)["status"], "already_owned")

    def test_mark_owned_404(self):
        with self.assertRaises(HTTPException):
            main.mark_owned(999)

    def test_album_wanted_toggle(self):
        self.assertEqual(main.mark_album_wanted(self.album_id)["status"], "ok")
        self.assertEqual(main.unmark_album_wanted(self.album_id)["status"], "ok")

    def test_fetch_album_tracks_no_tracks_found(self):
        with patch.object(main, "fetch_tracks_for_single_album", return_value=None):
            res = main.fetch_album_tracks(self.album_id)
        self.assertEqual(res["status"], "no_tracks_found")

    def test_fetch_album_tracks_ok_then_already_synced(self):
        with patch.object(
            main, "fetch_tracks_for_single_album",
            return_value=[RemoteTrack(1, 1, "Song")],
        ):
            res = main.fetch_album_tracks(self.album_id)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["tracks_fetched"], 1)
        # Second call short-circuits on tracks_synced_at.
        self.assertEqual(
            main.fetch_album_tracks(self.album_id)["status"], "already_synced",
        )


class WantedAggregateTest(_MainFixture):
    def test_empty_aggregates(self):
        self.assertEqual(main.get_wanted(), [])
        self.assertEqual(main.get_wanted_artists(), [])

    def test_artist_name_disambiguation_stripped(self):
        # /wanted, /wanted/artists and /missing all echo the artist name;
        # each must strip the Discogs disambiguation suffix.
        aid = self._add_artist("Dubstar (2)", monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "A", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.set_album_wanted(album_id, True)

        self.assertEqual(main.get_wanted()[0]["artistName"], "Dubstar")
        self.assertEqual(main.get_wanted_artists()[0]["name"], "Dubstar")
        self.assertEqual(main.missing_albums(aid)[0]["artistName"], "Dubstar")


class SpotifyImportTest(_MainFixture):
    class _FakeBG:
        def add_task(self, fn, *a, **kw):
            pass  # don't actually run the import

    def test_not_configured_400(self):
        with patch.object(main, "SPOTIFY_CLIENT_ID", ""), \
             patch.object(main, "SPOTIFY_CLIENT_SECRET", ""):
            body = main.SpotifyImportRequest(playlist="37i9dQZF1DXcBWIGoYBM5M")
            with self.assertRaises(HTTPException) as cm:
                main.start_spotify_import(body, self._FakeBG())
        self.assertEqual(cm.exception.status_code, 400)

    def test_bad_playlist_arg_400(self):
        with patch.object(main, "SPOTIFY_CLIENT_ID", "id"), \
             patch.object(main, "SPOTIFY_CLIENT_SECRET", "secret"):
            body = main.SpotifyImportRequest(playlist="not a playlist!!")
            with self.assertRaises(HTTPException) as cm:
                main.start_spotify_import(body, self._FakeBG())
        self.assertEqual(cm.exception.status_code, 400)

    def test_started_returns_job_id(self):
        with patch.object(main, "SPOTIFY_CLIENT_ID", "id"), \
             patch.object(main, "SPOTIFY_CLIENT_SECRET", "secret"):
            body = main.SpotifyImportRequest(playlist="37i9dQZF1DXcBWIGoYBM5M")
            res = main.start_spotify_import(body, self._FakeBG())
        self.assertEqual(res["status"], "started")
        self.assertIn("job_id", res)
        self.assertEqual(res["playlist_id"], "37i9dQZF1DXcBWIGoYBM5M")

    def test_get_unknown_job_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.get_spotify_import("nonexistent")
        self.assertEqual(cm.exception.status_code, 404)

    def test_list_imports_returns_list(self):
        self.assertIsInstance(main.list_spotify_imports(), list)


class FullSyncTest(_MainFixture):
    class _FakeBG:
        """BackgroundTasks stand-in that runs the task synchronously so the
        lock lifecycle (acquire in handler, release in _run) is exercised."""
        def add_task(self, fn, *a, **kw):
            fn(*a, **kw)

    def _call(self, **kw):
        # full_sync's workers/prefix/skip_synced_within/tracks carry FastAPI
        # Query() defaults that only resolve under the HTTP stack; pass them
        # explicitly when invoking the handler directly.
        params = dict(workers=None, prefix=None,
                      skip_synced_within=None, tracks="missing")
        params.update(kw)
        return main.full_sync(self._FakeBG(), **params)

    def test_sync_started_echoes_tracks(self):
        with patch.object(main, "sync_all_artists", return_value=[]):
            res = self._call(tracks="owned")
        self.assertEqual(res["status"], "sync_started")
        self.assertEqual(res["tracks"], "owned")
        # _run released the lock.
        self.assertFalse(main._full_sync_lock.locked())

    def test_already_running(self):
        main._full_sync_lock.acquire()
        try:
            res = self._call()
            self.assertEqual(res["status"], "sync_already_running")
        finally:
            main._full_sync_lock.release()

    def test_invalid_skip_duration_400(self):
        with self.assertRaises(HTTPException) as cm:
            self._call(skip_synced_within="garbage")
        self.assertEqual(cm.exception.status_code, 400)
        # Lock released on the validation-failure path.
        self.assertFalse(main._full_sync_lock.locked())

    def test_prefix_wildcard_stripped(self):
        captured = {}

        def fake(sources, db, **kw):
            captured.update(kw)
            return []

        with patch.object(main, "sync_all_artists", side_effect=fake):
            self._call(prefix="B*")
        self.assertEqual(captured["name_prefix"], "B")

    def test_sync_status_reflects_lock(self):
        self.assertFalse(main.sync_status()["running"])


if __name__ == "__main__":
    unittest.main()
