"""End-to-end route tests for main.py + web.py via Starlette's TestClient.

These drive the real ASGI app (lifespan, auth middleware, session +
templates), so they cover the HTTP wiring the direct-call tests can't:
the middleware allow/login/deny matrix, the lifespan, and the Jinja-
rendered UI pages.

Auth shortcut: a valid X-API-Key allows *any* path (auth_outcome rule 3),
including UI pages — so we set an API key and send the header on every
request instead of fighting the Secure-cookie/TestClient interaction for
session login. CSRF on a few state-changing routes is bypassed by patching
the (separately unit-tested) csrf helpers so the handler bodies run.

Skipped entirely if httpx (TestClient's dependency) isn't installed, so a
runtime-only environment still passes the suite.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except Exception:  # pragma: no cover - exercised only without httpx
    _HAS_TESTCLIENT = False

import main
import web
from db import Database

_KEY = "testkey"
_HEADERS = {"X-API-Key": _KEY}


class _FakeDiscogs:
    def search_artists(self, q):
        return [{"discogs_id": 1, "name": "Result", "thumb": None}]


class _FakeResolver:
    def resolve_artist(self, name):
        return None


class _FakeSources:
    def __init__(self):
        self.discogs = _FakeDiscogs()
        self.musicbrainz = _FakeResolver()
        self.deezer = _FakeResolver()

    def close(self):
        pass


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class _RouteFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

        self._saved = {
            "db": main.db,
            "state_db": getattr(main.app.state, "db", None),
            "api_key": main.SEEKR_API_KEY,
            "ui_pw": web.SEEKR_UI_PASSWORD,
            "sources": getattr(main, "sources", None),
        }
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = _KEY
        web.SEEKR_UI_PASSWORD = "pw"

        self._patcher = patch.object(
            main, "build_sources_from_env", return_value=_FakeSources(),
        )
        self._patcher.start()

        self.client = TestClient(main.app)
        self.client.__enter__()  # runs lifespan -> app.state.sources set

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self._patcher.stop()
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
        web.SEEKR_UI_PASSWORD = self._saved["ui_pw"]
        if self._saved["sources"] is not None:
            main.sources = self._saved["sources"]
        self.db.close()
        self._tmp.cleanup()

    def _artist(self, name="Test", **kw):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=kw.pop("sid", "1"),
            name=name, monitor_mode=kw.pop("monitor_mode", "all"), **kw,
        )
        return aid


class MiddlewareTest(_RouteFixture):
    def test_health_open_without_key(self):
        r = self.client.get("/health")  # no header
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_json_api_denied_without_key(self):
        r = self.client.get("/artists")  # key configured, none provided
        self.assertEqual(r.status_code, 403)

    def test_json_api_allowed_with_key(self):
        r = self.client.get("/artists", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)

    def test_ui_path_redirects_to_login_without_auth(self):
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])


class JsonRouteTest(_RouteFixture):
    def test_artist_crud_roundtrip(self):
        self._artist("Portishead")
        r = self.client.get("/artists", headers=_HEADERS)
        self.assertEqual(len(r.json()), 1)
        aid = r.json()[0]["id"]
        self.assertEqual(
            self.client.get(f"/artists/{aid}", headers=_HEADERS).json()["name"],
            "Portishead",
        )

    def test_get_missing_404_for_unknown(self):
        r = self.client.get("/artists/999/missing", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)

    def test_sync_status(self):
        r = self.client.get("/sync/status", headers=_HEADERS)
        self.assertEqual(r.json()["running"], False)

    def test_lastfm_tag_import_passes_resync_existing(self):
        with patch.object(main, "import_lastfm_tag",
                          return_value={"tag": "x"}) as imp:
            r = self.client.post(
                "/import/lastfm-tag", headers=_HEADERS,
                json={"tag": "x", "resync_existing": True},
            )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(imp.call_args.kwargs["resync_existing"])

    def test_lastfm_tag_import_resync_defaults_off(self):
        with patch.object(main, "import_lastfm_tag",
                          return_value={"tag": "x"}) as imp:
            self.client.post(
                "/import/lastfm-tag", headers=_HEADERS, json={"tag": "x"},
            )
        self.assertFalse(imp.call_args.kwargs["resync_existing"])

    def test_wanted_empty(self):
        self.assertEqual(self.client.get("/wanted", headers=_HEADERS).json(), [])


class UiGetPageTest(_RouteFixture):
    """Every server-rendered GET page should return 200 and render its
    template. Hit them with the API key so the middleware lets them through
    without a session."""

    def test_login_page_public(self):
        self.assertEqual(self.client.get("/login").status_code, 200)

    def test_root_redirects_to_ui(self):
        r = self.client.get("/", headers=_HEADERS, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")

    def test_library_page(self):
        self._artist("A")
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("A", r.text)

    def test_partials_artists(self):
        self._artist("Findable")
        r = self.client.get("/ui/partials/artists?q=find", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Findable", r.text)

    def test_library_renders_no_cover_images(self):
        # The whole point of the redesign: the index never emits <img> tags,
        # so 15k rows cost zero source-CDN fetches. A stored thumb must be
        # ignored by the listing.
        self._artist("Withthumb", thumb="http://cdn.example/cover.jpg")
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<img", r.text)
        self.assertNotIn("cover.jpg", r.text)

    def test_partials_artists_letter_filter(self):
        self._artist("Aardvark", sid="1")
        self._artist("Zebra", sid="2")
        r = self.client.get("/ui/partials/artists?letter=A", headers=_HEADERS)
        self.assertIn("Aardvark", r.text)
        self.assertNotIn("Zebra", r.text)

    def test_partials_artists_paginates_with_sentinel(self):
        from web import PAGE_SIZE
        for i in range(PAGE_SIZE + 5):
            self._artist(f"Artist {i:04d}", sid=str(i))
        first = self.client.get("/ui/partials/artists", headers=_HEADERS)
        self.assertEqual(first.status_code, 200)
        # First page stops at PAGE_SIZE rows and offers a scroll-in sentinel
        # for the remainder.
        self.assertEqual(first.text.count('class="artist-row"'), PAGE_SIZE)
        self.assertIn("load-sentinel", first.text)
        self.assertIn(f'"offset": {PAGE_SIZE}', first.text)
        # The final page carries the rest and no further sentinel.
        last = self.client.get(
            f"/ui/partials/artists?offset={PAGE_SIZE}", headers=_HEADERS
        )
        self.assertEqual(last.text.count('class="artist-row"'), 5)
        self.assertNotIn("load-sentinel", last.text)

    def test_add_page_and_search_partial(self):
        self.assertEqual(self.client.get("/ui/add", headers=_HEADERS).status_code, 200)
        r = self.client.get("/ui/partials/discogs-search?q=x", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Result", r.text)  # from _FakeDiscogs

    def test_artist_detail_and_albums_fragment(self):
        aid = self._artist("Detail", thumb="http://cdn.example/artist.jpg")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": "http://cdn.example/alb.jpg",
            "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        detail = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertEqual(detail.status_code, 200)
        # Detail page is image-free too: neither the hero nor the album rows
        # fetch cover art from the sources.
        self.assertNotIn("<img", detail.text)
        self.assertNotIn("cdn.example", detail.text)
        r = self.client.get(
            f"/ui/artists/{aid}/albums?sort=title&dir=desc&owned=missing",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)

    def test_artist_detail_unknown_redirects(self):
        r = self.client.get("/ui/artists/999", headers=_HEADERS, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def test_album_tracks_fragment(self):
        aid = self._artist("Tracky")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.save_tracks(album_id, [{"medium_number": 1, "position": 1, "title": "T"}])
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("T", r.text)

    def test_album_tracks_404(self):
        r = self.client.get("/ui/albums/999/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)

    def test_wanted_sync_pages(self):
        for path in ("/ui/wanted", "/ui/sync", "/ui/partials/sync-status"):
            with self.subTest(path=path):
                self.assertEqual(
                    self.client.get(path, headers=_HEADERS).status_code, 200,
                )


class UiPostTest(_RouteFixture):
    """State-changing routes. CSRF is bypassed by patching the csrf helpers
    (unit-tested separately) so the handler bodies execute."""

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_toggle_owned_flips_state(self):
        aid = self._artist("A")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        with self._no_csrf():
            r = self.client.post(
                f"/ui/albums/{album_id}/own", headers=_HEADERS, data={"owned": "all"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_album(album_id)["owned"], 1)

    def test_toggle_owned_403_without_csrf(self):
        # No csrf patch + no session token -> _csrf_header_ok is False.
        r = self.client.post("/ui/albums/1/own", headers=_HEADERS, data={"owned": "all"})
        self.assertEqual(r.status_code, 403)

    def test_monitor_mode_invalid_400(self):
        aid = self._artist("A")
        with self._no_csrf():
            r = self.client.post(
                f"/ui/artists/{aid}/monitor-mode", headers=_HEADERS,
                data={"monitor_mode": "bogus"},
            )
        self.assertEqual(r.status_code, 400)

    def test_monitor_mode_ok(self):
        aid = self._artist("A")
        with self._no_csrf():
            r = self.client.post(
                f"/ui/artists/{aid}/monitor-mode", headers=_HEADERS,
                data={"monitor_mode": "none"},
            )
        self.assertEqual(r.status_code, 200)

    def test_mark_all_wanted(self):
        aid = self._artist("A")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        with self._no_csrf(), \
             patch.object(web, "fetch_tracks_only_for_artist", return_value=0):
            r = self.client.post(f"/ui/artists/{aid}/wanted", headers=_HEADERS, data={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)

    def _wanted_album(self, artist="A"):
        aid = self._artist(artist)
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.set_album_wanted(album_id, True)
        return album_id

    def test_remove_wanted_unwants_selected(self):
        album_id = self._wanted_album()
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)
        with self._no_csrf():
            r = self.client.post(
                "/ui/wanted/remove", headers=_HEADERS,
                data={"album_ids": [album_id]},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_all_wanted_missing(), [])
        self.assertEqual(self.db.get_album(album_id)["owned"], 0)  # ownership untouched

    def test_remove_wanted_403_without_csrf(self):
        r = self.client.post(
            "/ui/wanted/remove", headers=_HEADERS, data={"album_ids": [1]},
        )
        self.assertEqual(r.status_code, 403)

    def test_remove_wanted_empty_selection_is_noop(self):
        self._wanted_album()
        with self._no_csrf():
            r = self.client.post("/ui/wanted/remove", headers=_HEADERS, data={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)

    def test_wanted_page_shows_counts(self):
        self._wanted_album("Aphex Twin")
        r = self.client.get("/ui/wanted", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Aphex Twin", r.text)
        self.assertIn("wanted release", r.text)

    def test_wanted_groups_same_named_artists_separately(self):
        # Two distinct artists sharing a display name must not merge into
        # one group (the groupby keys on artistId, not artistName).
        for sid in ("1", "2"):
            aid = self._artist("Same Name", sid=sid)
            self.db.upsert_albums(aid, [{
                "title": f"Alb{sid}", "year": 2000, "thumb": None,
                "release_type": "Album", "source": "discogs",
                "source_priority": 0, "discogs_master_id": None,
                "mb_release_group_id": None, "deezer_album_id": None,
            }])
            album_id = self.db.get_albums_for_artist(aid)[0]["id"]
            self.db.set_album_wanted(album_id, True)
        ctx = web._wanted_context(self.db)
        self.assertEqual(ctx["total"], 2)
        self.assertEqual(len(ctx["groups"]), 2)
        self.assertEqual(
            [name for name, _ in ctx["groups"]],
            ["Same Name", "Same Name"],
        )

    def test_delete_artist_redirects(self):
        aid = self._artist("A")
        with self._no_csrf():
            r = self.client.post(
                f"/ui/artists/{aid}/delete", headers=_HEADERS,
                data={"csrf": "x"}, follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_artist(aid))

    def test_add_artist_creates_and_redirects(self):
        # The handler delegates to sync.add_and_sync_artist; patch the
        # initial sync it performs internally so no source calls happen,
        # while the real dedup/add still writes the artist row.
        with self._no_csrf(), patch("sync.sync_artist"):
            r = self.client.post(
                "/ui/add", headers=_HEADERS,
                data={"discogs_id": "5", "name": "New", "csrf": "x"},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertIsNotNone(self.db.find_artist_by_any_cross_ref(discogs_id=5))

    def test_add_artist_existing_redirects_to_record(self):
        aid = self._artist("Existing", discogs_id=5)
        with self._no_csrf(), patch("sync.sync_artist") as syn:
            r = self.client.post(
                "/ui/add", headers=_HEADERS,
                data={"discogs_id": "5", "name": "Existing", "csrf": "x"},
                follow_redirects=False,
            )
        syn.assert_not_called()  # already known -> no re-sync
        self.assertEqual(r.status_code, 303)
        self.assertIn(f"/ui/artists/{aid}", r.headers["location"])

    def test_login_submit_wrong_password_401(self):
        r = self.client.post("/login", data={"password": "wrong"})
        self.assertEqual(r.status_code, 401)

    def test_login_submit_correct_password_redirects(self):
        r = self.client.post(
            "/login", data={"password": "pw"}, follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def test_sync_start(self):
        with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[]):
            r = self.client.post("/ui/sync/start", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class LastfmImportRouteTest(_RouteFixture):
    """POST /ui/lastfm runs the import as a background task (it can take
    minutes — far past browser timeouts) and parks the outcome in
    app.state.lastfm_import for the status partial. TestClient executes
    background tasks before the call returns, so by the time the POST
    response is in hand, the task has finished and the status partial
    already reflects the result."""

    _SUMMARY = {
        "tag": "shoegaze", "requested": 2, "added": 1, "already_existing": 1,
        "no_mbid": 0, "failed": 0, "errors": [], "resync_existing": False,
        "added_names": ["A"], "already_existing_names": ["B"],
        "no_mbid_names": [],
    }

    def setUp(self):
        super().setUp()
        # Job state is module-global (main.app); reset between tests.
        main.app.state.lastfm_import = {
            "tag": None, "summary": None, "error": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_runs_import_and_status_shows_result(self):
        with self._no_csrf(), \
             patch.object(web, "import_lastfm_tag",
                          return_value=self._SUMMARY) as imp:
            r = self.client.post(
                "/ui/lastfm", headers=_HEADERS, data={"tag": "shoegaze"},
            )
        self.assertEqual(r.status_code, 200)
        # Response was rendered before the task ran -> "running" panel.
        self.assertIn("Importing", r.text)
        imp.assert_called_once()
        self.assertFalse(main.app.state.lastfm_import_lock.locked())
        # The status partial now reports the finished summary.
        r2 = self.client.get("/ui/partials/lastfm-status", headers=_HEADERS)
        self.assertIn("shoegaze", r2.text)
        self.assertNotIn("Importing", r2.text)

    def test_empty_tag_starts_nothing(self):
        with self._no_csrf(), patch.object(web, "import_lastfm_tag") as imp:
            r = self.client.post(
                "/ui/lastfm", headers=_HEADERS, data={"tag": "   "},
            )
        imp.assert_not_called()
        self.assertIn("Enter a tag", r.text)
        self.assertFalse(main.app.state.lastfm_import_lock.locked())

    def test_post_while_running_does_not_start_second_import(self):
        lock = main.app.state.lastfm_import_lock
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self._no_csrf(), \
                 patch.object(web, "import_lastfm_tag") as imp:
                r = self.client.post(
                    "/ui/lastfm", headers=_HEADERS, data={"tag": "x"},
                )
            imp.assert_not_called()
            self.assertIn("running", r.text)
        finally:
            lock.release()

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "import_lastfm_tag",
                          side_effect=RuntimeError("boom")):
            self.client.post(
                "/ui/lastfm", headers=_HEADERS, data={"tag": "x"},
            )
        self.assertFalse(main.app.state.lastfm_import_lock.locked())
        r = self.client.get("/ui/partials/lastfm-status", headers=_HEADERS)
        self.assertIn("Import failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class GenreRouteTest(_RouteFixture):
    """The genre endpoints (POST /albums/{id}/genres, GET /genres), the
    /artists genre OR-filter, and that the library page renders genres."""

    def _album(self, artist="Portishead", title="Dummy"):
        aid = self._artist(artist, sid="9")
        self.db.upsert_albums(aid, [{
            "title": title, "year": 1994, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return aid, self.db.get_albums_for_artist(aid)[0]["id"]

    def test_set_genres_then_listed_and_attached(self):
        aid, album_id = self._album()
        r = self.client.post(
            f"/albums/{album_id}/genres",
            json={"genres": ["Trip-Hop", "Electronic"]}, headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        names = {g["name"] for g in self.client.get("/genres", headers=_HEADERS).json()}
        self.assertEqual(names, {"Trip-Hop", "Electronic"})
        detail = self.client.get(f"/artists/{aid}", headers=_HEADERS).json()
        self.assertIn("Trip-Hop", {g["name"] for g in detail["genres"]})

    def test_set_genres_unknown_album_404(self):
        r = self.client.post(
            "/albums/999/genres", json={"genres": ["Rock"]}, headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 404)

    def test_artists_genre_filter_or(self):
        _, album_id = self._album()
        self.client.post(
            f"/albums/{album_id}/genres", json={"genres": ["Trip-Hop"]},
            headers=_HEADERS,
        )
        gid = self.client.get("/genres", headers=_HEADERS).json()[0]["id"]
        listed = self.client.get(f"/artists?genres={gid}", headers=_HEADERS).json()
        self.assertEqual([a["name"] for a in listed], ["Portishead"])
        # A genre id nothing matches -> empty list (no error).
        miss = self.client.get(f"/artists?genres={gid + 999}", headers=_HEADERS)
        self.assertEqual(miss.json(), [])

    def test_library_page_renders_genre(self):
        _, album_id = self._album()
        self.client.post(
            f"/albums/{album_id}/genres", json={"genres": ["Trip-Hop"]},
            headers=_HEADERS,
        )
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Trip-Hop", r.text)

    def test_library_links_to_genres_subpage(self):
        # The genre chip row moved off the library; the A–Z rail's "Genres"
        # tab links to the subpage instead.
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('href="/ui/genres"', r.text)

    def test_genres_subpage_links_each_genre_to_filter(self):
        _, album_id = self._album()
        self.client.post(
            f"/albums/{album_id}/genres", json={"genres": ["Trip-Hop"]},
            headers=_HEADERS,
        )
        gid = self.client.get("/genres", headers=_HEADERS).json()[0]["id"]
        r = self.client.get("/ui/genres", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Trip-Hop", r.text)
        self.assertIn(f'href="/ui?genres={gid}"', r.text)

    def test_library_genre_filter_shows_active_pill(self):
        _, album_id = self._album()
        self.client.post(
            f"/albums/{album_id}/genres", json={"genres": ["Trip-Hop"]},
            headers=_HEADERS,
        )
        gid = self.client.get("/genres", headers=_HEADERS).json()[0]["id"]
        r = self.client.get(f"/ui?genres={gid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        # An active genre filter rides along as a hidden input (so search and
        # letter jumps preserve it) and is surfaced as a removable pill.
        self.assertIn(f'name="genres" value="{gid}"', r.text)
        self.assertIn("active-filters", r.text)


if __name__ == "__main__":
    unittest.main()
