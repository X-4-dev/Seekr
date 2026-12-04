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

import html
import io
import logging
import os
import re
import shutil
import smtplib
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from sources import RemoteTrack, SourceUnavailable
from unittest.mock import MagicMock, patch

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except Exception:  # pragma: no cover - exercised only without httpx
    _HAS_TESTCLIENT = False

import art_cache
import collectionscan
import downloader
import mailer
import main
import sourcelookup
import storage
import sync
import web
import webauth
import db as db_module
from db import Database

_KEY = "testkey"
_HEADERS = {"X-API-Key": _KEY}


class _FakeRequest:
    """Minimal stand-in for starlette's Request for panel-render tests.

    _ctx only reads request.session and request.url.path.
    """

    def __init__(self):
        self.session = {}
        self.url = SimpleNamespace(path="/ui/lastfm")


class _FakeDiscogs:
    def search_artists(self, q):
        return [{"discogs_id": 1, "name": "Result", "thumb": None}]

    def fetch_tracks(self, _master_id, strict=False):
        return None


class _FakeResolver:
    def resolve_artist(self, name):
        return None

    def search_artists(self, query):
        return []

    def fetch_tracks(self, _album_id, strict=False):
        return None


class _FakeSources:
    def __init__(self):
        self.discogs = _FakeDiscogs()
        self.musicbrainz = _FakeResolver()
        self.deezer = _FakeResolver()

        #: Every (name -> floor) mapping pushed at this fake, in order.
        self.rate_floor_pushes = []

    def ordered_sources(self):
        # Mirrors SourceRegistry's surface so on-demand track fetches that some
        # add/want flows trigger as a side effect run cleanly (and find no
        # tracks) instead of raising AttributeError into the swallow-and-log
        # path, which spewed a stray traceback during otherwise-passing tests.
        return ["discogs", "musicbrainz", "deezer"]

    def apply_rate_floors(self, floors):
        # Same reason as ordered_sources above: EVERY settings save pushes
        # floors, so without this every pre-existing settings test ran the
        # swallow-and-log path and printed a stray AttributeError traceback.
        self.rate_floor_pushes.append(dict(floors))

    def close(self):
        pass


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class _RouteFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

        # The stream-log coalescing cache is module state keyed on
        # (user, album_id, relpath), and every test here builds a FRESH
        # database in which those ids mean something else. Left over, one
        # test's open row id is another's phantom.
        web._stream_logs.clear()
        # Likewise the last fleet queue answer a Queue group reuses.
        web._queue_live = None

        self._saved = {
            "db": main.db,
            "state_db": getattr(main.app.state, "db", None),
            "api_key": main.SEEKR_API_KEY,
            "sources": getattr(main, "sources", None),
        }
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = _KEY

        self._patcher = patch.object(
            main, "build_sources_from_env", return_value=_FakeSources(),
        )
        self._patcher.start()

        # The failed-login throttle is module-global in web.py; give every
        # test a fresh one so failures don't bleed between cases.
        web._login_throttle = webauth.LoginThrottle()
        # Same for the My account / set-password current-password throttle.
        web._account_pw_throttle = webauth.LoginThrottle()

        self.client = TestClient(main.app)
        self.client.__enter__()  # runs lifespan -> app.state.sources set

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self._patcher.stop()
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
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

    def test_startup_gathers_planner_statistics(self):
        # The lifespan ran when the fixture opened the client. Without
        # sqlite_stat1, `artist_id = ? AND owned = ?` queries scan every album
        # with that owned value (see Database.refresh_planner_stats).
        with self.db._ro() as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'"
            ).fetchone())

    def test_an_id_too_big_for_sqlite_is_a_400_not_a_500(self):
        # Any path or query id is a Python int; one past SQLite's 64-bit
        # INTEGER raises OverflowError at the bind, app-wide.
        big = "9" * 25
        for path in (f"/ui/artists/{big}", f"/ui/albums/{big}/tracks",
                     f"/artists/{big}"):
            with self.subTest(path=path):
                r = self.client.get(path, headers=_HEADERS,
                                    follow_redirects=False)
                self.assertEqual(r.status_code, 400)

    def test_an_overflow_400_is_logged_with_its_path_quoted(self):
        # The handler also catches OverflowErrors from the server's own
        # arithmetic, so it logs; the path is quoted (repr) because it is the
        # client's and could carry a newline.
        with self.assertLogs(main.log, level="WARNING") as logs:
            self.client.get(f"/ui/artists/{'9' * 25}", headers=_HEADERS)
        self.assertIn(f"'/ui/artists/{'9' * 25}'", "\n".join(logs.output))

    def test_non_ascii_api_key_denied_not_500(self):
        # Header values can carry latin-1 bytes; the key comparison must deny
        # them, not crash the middleware with a TypeError.
        r = self.client.get(
            "/artists",
            headers={b"X-API-Key": "caf\xe9".encode("latin-1")},
        )
        self.assertEqual(r.status_code, 403)


class CsrfValueTest(unittest.TestCase):
    def test_non_ascii_token_fails_not_raises(self):
        # The token is caller-supplied (form field / X-CSRF-Token header);
        # compare_digest on str raises TypeError for non-ASCII, which would
        # turn every CSRF rejection of such a value into a 500.
        req = SimpleNamespace(session={"csrf": "expected-token"})
        self.assertFalse(web._csrf_value_ok(req, "caf\xe9"))
        self.assertFalse(web._csrf_value_ok(req, "wrong"))
        self.assertTrue(web._csrf_value_ok(req, "expected-token"))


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

    def _album(self, title, **kw):
        return {
            "title": title, "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None, **kw,
        }

    def test_library_shows_release_and_owned_counts(self):
        # The index carries a compact per-artist tally: total releases and how
        # many are owned. Two albums, one owned -> "2 ... 1".
        aid = self._artist("Counted")
        self.db.upsert_albums(aid, [
            self._album("One", discogs_master_id=1),
            self._album("Two", discogs_master_id=2),
        ])
        owned_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.set_owned(owned_id, True)
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertIn('class="artist-row__count"', r.text)
        self.assertIn("2 release", r.text)  # title attribute spells it out
        self.assertIn("1 owned", r.text)

    def test_library_drawer_dividers_per_initial(self):
        # A full-width letter band opens each run of a new initial.
        self._artist("Aardvark", sid="1")
        self._artist("Apple", sid="2")
        self._artist("Banana", sid="3")
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertEqual(r.text.count('class="drawer-divider"'), 2)  # A, B
        self.assertIn(">A</span>", r.text)
        self.assertIn(">B</span>", r.text)

    def test_partial_prev_initial_suppresses_repeat_divider(self):
        # An appended scroll-in page only opens a new band when its first row's
        # initial differs from the previous page's last initial (prev_initial).
        self._artist("Apricot", sid="1")
        same = self.client.get(
            "/ui/partials/artists?prev_initial=A", headers=_HEADERS
        )
        self.assertNotIn("drawer-divider", same.text)
        fresh = self.client.get(
            "/ui/partials/artists?prev_initial=Z", headers=_HEADERS
        )
        self.assertIn("drawer-divider", fresh.text)

    def test_add_page_and_search_partial(self):
        self.assertEqual(self.client.get("/ui/add", headers=_HEADERS).status_code, 200)
        r = self.client.get("/ui/partials/artist-search?q=x", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Result", r.text)  # from _FakeDiscogs

    def test_search_partial_falls_back_to_musicbrainz_when_discogs_empty(self):
        # Discogs returns nothing -> cascade to MusicBrainz, which carries a
        # source badge ("MusicBrainz", not the title-filter's "Musicbrainz").
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[]), \
             patch.object(
                 sources.musicbrainz, "search_artists",
                 return_value=[{
                     "source": "musicbrainz", "source_artist_id": "uuid-1",
                     "name": "MB Artist", "thumb": None,
                 }],
             ):
            r = self.client.get("/ui/partials/artist-search?q=x", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("MB Artist", r.text)
        self.assertIn("MusicBrainz", r.text)
        self.assertNotIn("Musicbrainz", r.text)

    def test_search_partial_falls_back_to_deezer_when_others_empty(self):
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[]), \
             patch.object(sources.musicbrainz, "search_artists", return_value=[]), \
             patch.object(
                 sources.deezer, "search_artists",
                 return_value=[{
                     "source": "deezer", "source_artist_id": "99",
                     "name": "DZ Artist", "thumb": None,
                 }],
             ):
            r = self.client.get("/ui/partials/artist-search?q=x", headers=_HEADERS)
        self.assertIn("DZ Artist", r.text)
        self.assertIn("Deezer", r.text)

    def test_search_partial_discogs_error_falls_through(self):
        # A Discogs exception must not abort the cascade; MB still gets a shot.
        sources = main.app.state.sources
        with patch.object(
                 sources.discogs, "search_artists", side_effect=RuntimeError("boom")), \
             patch.object(
                 sources.musicbrainz, "search_artists",
                 return_value=[{
                     "source": "musicbrainz", "source_artist_id": "uuid-2",
                     "name": "Recovered", "thumb": None,
                 }],
             ):
            r = self.client.get("/ui/partials/artist-search?q=x", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Recovered", r.text)

    def test_a_bare_mbid_does_one_lookup_and_no_name_search(self):
        mbid = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
        sources = main.app.state.sources
        with patch.object(sourcelookup, "musicbrainz_artist", return_value={
            "id": mbid, "name": "Nirvana", "thumb": None,
            "detail_parts": ["Group", "United States"],
        }), patch.object(sources.discogs, "search_artists") as searched:
            r = self.client.get(f"/ui/partials/artist-search?q={mbid}",
                                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Nirvana", r.text)
        self.assertIn(f"musicbrainz.org/artist/{mbid}", r.text)
        self.assertIn("United States", r.text)
        searched.assert_not_called()

    def test_a_bare_name_still_runs_the_cascade(self):
        # The regression guard on the branch added above it.
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists",
                          return_value=[]) as searched:
            self.client.get("/ui/partials/artist-search?q=Nirvana",
                            headers=_HEADERS)
        searched.assert_called_once()

    def test_an_id_the_source_does_not_hold_says_so_not_no_matches(self):
        with patch.object(sourcelookup, "discogs_artist", return_value=None):
            r = self.client.get("/ui/partials/artist-search?q=discogs:125246",
                                headers=_HEADERS)
        self.assertIn("125246", r.text)
        self.assertIn("Discogs", r.text)
        self.assertNotIn("No matches", r.text)

    def test_an_outage_says_so_not_no_matches(self):
        # "No matches" for an outage sends the operator hunting for a bad id.
        with patch.object(sourcelookup, "deezer_artist",
                          side_effect=SourceUnavailable("down")):
            r = self.client.get("/ui/partials/artist-search?q=deezer:1424",
                                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Deezer", r.text)
        self.assertNotIn("No matches", r.text)

    def test_a_release_url_is_refused_and_never_looked_up(self):
        with patch.object(sourcelookup, "discogs_artist") as lookup:
            r = self.client.get(
                "/ui/partials/artist-search"
                "?q=https://www.discogs.com/release/125246",
                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("release", r.text.lower())
        lookup.assert_not_called()

    def test_every_source_row_links_to_its_own_artist_page(self):
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[
            {"discogs_id": 125246, "name": "Savage (2)", "thumb": None},
        ]):
            r = self.client.get("/ui/partials/artist-search?q=savage",
                                headers=_HEADERS)
        self.assertIn('href="https://www.discogs.com/artist/125246"', r.text)
        self.assertIn('rel="noopener"', r.text)

    def test_a_musicbrainz_row_shows_its_disambiguation(self):
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[]), \
             patch.object(sources.musicbrainz, "search_artists", return_value=[
                 {"source": "musicbrainz", "source_artist_id": "uuid-1",
                  "name": "Nirvana", "thumb": None,
                  "detail_parts": ["Group", "United Kingdom",
                                   "1960s psychedelic band"]},
             ]):
            r = self.client.get("/ui/partials/artist-search?q=nirvana",
                                headers=_HEADERS)
        self.assertIn("Group · United Kingdom · 1960s psychedelic band",
                      r.text)
        # The badge's spelling is the one mapping, not a second copy.
        self.assertIn("MusicBrainz", r.text)
        self.assertNotIn("Musicbrainz", r.text)

    def test_each_add_button_names_the_artist_it_adds(self):
        # Three buttons all reading "Add" are "Add, Add, Add" to a screen
        # reader, on the one control meant to tell namesakes apart.
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[
            {"discogs_id": 1, "name": "Nirvana", "thumb": None},
        ]):
            r = self.client.get("/ui/partials/artist-search?q=nirvana",
                                headers=_HEADERS)
        self.assertIn('aria-label="Add Nirvana"', r.text)

    def test_the_add_buttons_accessible_name_separates_namesakes(self):
        # "Add Nirvana" three times is no more use than "Add" three times, and
        # namesakes are exactly what this box returns. The detail parts are the
        # only thing on the row that tells them apart, so the accessible name
        # carries them — the rule _import_result_row.html already applies.
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[]), \
             patch.object(sources.musicbrainz, "search_artists", return_value=[
                 {"source": "musicbrainz", "source_artist_id": "uuid-1",
                  "name": "Nirvana", "thumb": None,
                  "detail_parts": ["Group", "United States"]},
                 {"source": "musicbrainz", "source_artist_id": "uuid-2",
                  "name": "Nirvana", "thumb": None,
                  "detail_parts": ["Group", "United Kingdom"]},
             ]):
            r = self.client.get("/ui/partials/artist-search?q=nirvana",
                                headers=_HEADERS)
        self.assertIn('aria-label="Add Nirvana · Group · United States"', r.text)
        self.assertIn('aria-label="Add Nirvana · Group · United Kingdom"',
                      r.text)

    def test_the_detail_line_is_titled_because_it_is_clipped(self):
        # The row is clipped to one line on purpose so the Add button cannot
        # move. At phone width that clips away the disambiguation -- the part
        # that separates namesakes. A screen reader still gets it from the
        # button's accessible name, so without a title the sighted
        # narrow-viewport reader is the only one who cannot recover it.
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[]),              patch.object(sources.musicbrainz, "search_artists", return_value=[
                 {"source": "musicbrainz", "source_artist_id": "uuid-1",
                  "name": "Nirvana", "thumb": None,
                  "detail_parts": ["Group", "US", "1980s Seattle grunge band"]},
             ]):
            r = self.client.get("/ui/partials/artist-search?q=nirvana",
                                headers=_HEADERS)
        self.assertIn(
            '<span class="rdetail" title="Group · US · '
            '1980s Seattle grunge band">', r.text)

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
        # Unlike the library index, the detail page renders artwork — via
        # the local art-cache endpoints, never a direct source-CDN link.
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.assertIn(f"/ui/art/artist/{aid}/image", detail.text)
        self.assertIn(f"/ui/art/album/{album_id}", detail.text)
        self.assertNotIn("cdn.example", detail.text)
        r = self.client.get(
            f"/ui/artists/{aid}/albums?sort=title&dir=desc&owned=missing",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)

    def test_release_type_filter_dropdown_and_filtering(self):
        aid = self._artist("Typed")
        self.db.upsert_albums(aid, [
            {
                "title": "Full Length", "year": 2000, "thumb": None,
                "release_type": "Album", "source": "discogs",
                "source_priority": 0, "discogs_master_id": 1,
                "mb_release_group_id": None, "deezer_album_id": None,
            },
            {
                "title": "Short One", "year": 2001, "thumb": None,
                "release_type": "EP", "source": "discogs",
                "source_priority": 0, "discogs_master_id": 2,
                "mb_release_group_id": None, "deezer_album_id": None,
            },
        ])
        # The detail page offers the type dropdown with the present types.
        detail = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertIn('id="rtype-filter"', detail.text)
        self.assertIn(">Album</option>", detail.text)
        self.assertIn(">EP</option>", detail.text)
        # Filtering to EP drops the Album row from the fragment.
        ep = self.client.get(
            f"/ui/artists/{aid}/albums?rtype=EP", headers=_HEADERS
        )
        self.assertEqual(ep.status_code, 200)
        self.assertIn("Short One", ep.text)
        self.assertNotIn("Full Length", ep.text)

    def test_album_cover_falls_back_to_cover_art_archive(self):
        # An MB-only album has no source thumb; its row links the Cover Art
        # Archive's deterministic front-cover URL instead. An album with
        # neither renders the placeholder glyph and no <img> at all.
        aid = self._artist("Coverless")
        self.db.upsert_albums(aid, [
            {
                "title": "MB Only", "year": 2001, "thumb": None,
                "release_type": "Album",
                "source": "musicbrainz", "source_priority": 1,
                "discogs_master_id": None,
                "mb_release_group_id": "11111111-2222-3333-4444-555555555555",
                "deezer_album_id": None,
            },
            {
                "title": "Bare", "year": 2002, "thumb": None,
                "release_type": "Album",
                "source": "discogs", "source_priority": 0,
                "discogs_master_id": 9,
                "mb_release_group_id": None, "deezer_album_id": None,
            },
        ])
        r = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        mb_only_id = next(
            a["id"] for a in self.db.get_albums_for_artist(aid)
            if a["title"] == "MB Only"
        )
        self.assertIn(f"/ui/art/album/{mb_only_id}", r.text)
        # Exactly one cover <img> — the bare album contributes none.
        self.assertEqual(r.text.count('loading="lazy"'), 1)

    def test_artist_detail_renders_bio_in_hero(self):
        # The bio now sits in the hero as a click-to-expand teaser, with no
        # source-attribution/licence line (that's surfaced separately).
        aid = self._artist("Biographed", discogs_id=77)
        self.db.update_artist_meta(
            aid, profile="Formed in 1989.", bio_source="discogs",
        )
        r = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertIn("Formed in 1989.", r.text)
        self.assertIn('class="bio-text"', r.text)
        self.assertNotIn("bio__attribution", r.text)

    def test_bio_omits_source_attribution(self):
        # The Last.fm attribution link used to ride under the bio; it's gone
        # now. This artist has no cross-refs, so the Last.fm URL (and the
        # CC-BY-SA notice) have no other source on the page.
        aid = self._artist("Wiki Artist", sid="2")
        self.db.update_artist_meta(
            aid, profile="From the wiki.", bio_source="lastfm",
        )
        r = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertIn("From the wiki.", r.text)
        self.assertNotIn("last.fm/music", r.text)
        self.assertNotIn("CC-BY-SA", r.text)

    def test_no_bio_no_disclosure(self):
        aid = self._artist("Quiet", sid="3")
        r = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Quiet", r.text)  # the page rendered, just without a bio
        self.assertNotIn('class="bio-text"', r.text)
        self.assertNotIn("hero__bio", r.text)


class ExpandAllTracksTest(_RouteFixture):
    """The albums fragment's ?tracks=all state: every filtered row's track
    panel is rendered server-side from one bulk query, instead of the old
    client-side expand-all that fired one /tracks request per album row."""

    def _make_artist(self):
        aid = self._artist("Floyd")
        self.db.upsert_albums(aid, [
            {"title": "Animals", "year": 1977, "thumb": None,
             "release_type": "Album", "source": "discogs",
             "source_priority": 0, "discogs_master_id": 1,
             "mb_release_group_id": None, "deezer_album_id": None},
            {"title": "The Wall", "year": 1979, "thumb": None,
             "release_type": "Album", "source": "discogs",
             "source_priority": 0, "discogs_master_id": 2,
             "mb_release_group_id": None, "deezer_album_id": None},
        ])
        albums = self.db.get_albums_for_artist(aid)
        self.db.save_tracks(albums[0]["id"], [
            {"medium_number": 1, "position": 1, "title": "Pigs on the Wing 1"},
            {"medium_number": 1, "position": 2, "title": "Dogs"},
        ])
        return aid, albums

    def test_tracks_all_renders_listings_inline(self):
        aid, _albums = self._make_artist()
        with patch.object(self.db, "get_album_tracks",
                          side_effect=AssertionError("per-album query")):
            r = self.client.get(
                f"/ui/artists/{aid}/albums?tracks=all", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Pigs on the Wing 1", r.text)
        self.assertIn("Dogs", r.text)
        self.assertIn("Hide all tracks", r.text)
        self.assertIn('aria-pressed="true"', r.text)
        # The hidden state input carries the expansion through filter/sort/
        # monitor-mode re-renders via hx-include.
        self.assertIn('id="tracks-state" name="tracks" value="all"', r.text)
        # The tracked album's own toggle reflects its pre-filled panel; the
        # album without stored tracks stays collapsed (nothing to show).
        self.assertIn('aria-expanded="true"', r.text)
        self.assertIn('aria-expanded="false"', r.text)

    def test_default_is_collapsed(self):
        aid, _albums = self._make_artist()
        r = self.client.get(f"/ui/artists/{aid}/albums", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Pigs on the Wing 1", r.text)
        self.assertIn("Show all tracks", r.text)
        self.assertIn('id="tracks-state" name="tracks" value="none"', r.text)

    def test_bogus_tracks_value_normalized(self):
        aid, _albums = self._make_artist()
        r = self.client.get(
            f"/ui/artists/{aid}/albums?tracks=weird", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Pigs on the Wing 1", r.text)
        self.assertIn('id="tracks-state" name="tracks" value="none"', r.text)

    def test_tracks_all_composes_with_owned_filter(self):
        # The filter prunes rows before the bulk track fetch, so a hidden
        # album's tracks are neither queried nor rendered.
        aid, albums = self._make_artist()
        self.db.set_owned(albums[0]["id"], True)  # Animals (the tracked one)
        r = self.client.get(
            f"/ui/artists/{aid}/albums?tracks=all&owned=missing",
            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Pigs on the Wing 1", r.text)
        self.assertIn("The Wall", r.text)
        self.assertIn("Hide all tracks", r.text)

    def test_detail_page_honors_tracks_param(self):
        aid, _albums = self._make_artist()
        r = self.client.get(f"/ui/artists/{aid}?tracks=all", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Pigs on the Wing 1", r.text)
        self.assertIn("Hide all tracks", r.text)


class _StubArtCache:
    """Stands in for art_cache.cache_for(db): records requested URLs (and
    each request's size class) and serves a real on-disk JPEG so
    FileResponse has something to send."""

    def __init__(self, root: Path):
        self._root = root
        self.fetched: list[str] = []
        self.max_edges: list[int] = []

    def fetch(self, url, *, max_edge=None):
        import art_cache as _ac
        self.fetched.append(url)
        self.max_edges.append(max_edge)
        if "missing" in url:
            return None
        path = self._root / "stub.jpg"
        if not path.exists():
            path.write_bytes(b"\xff\xd8stub")
        return _ac.CachedArt(path=path, media_type="image/jpeg")


class ArtRouteTest(_RouteFixture):
    """The /ui/art endpoints: cache-backed serving, URL resolution from DB
    rows only (artist image preference, album CAA fallback), the disabled-
    cache redirect, and the 404 cases."""

    def setUp(self):
        super().setUp()
        self.art = _StubArtCache(Path(self._tmp.name))
        self._art_patch = patch("art_cache.cache_for", return_value=self.art)
        self._art_patch.start()

    def tearDown(self):
        self._art_patch.stop()
        super().tearDown()

    def test_serves_cached_album_art(self):
        aid = self._artist("A")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": "http://cdn.example/alb.jpg",
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        r = self.client.get(f"/ui/art/album/{album_id}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        self.assertEqual(r.content, b"\xff\xd8stub")
        self.assertIn("max-age=604800", r.headers.get("cache-control", ""))
        self.assertEqual(self.art.fetched, ["http://cdn.example/alb.jpg"])
        self.assertEqual(self.art.max_edges, [art_cache.COVER_MAX_EDGE])

    def test_album_art_resolves_caa_for_mb_only(self):
        aid = self._artist("A")
        self.db.upsert_albums(aid, [{
            "title": "MB Only", "year": 2001, "thumb": None,
            "release_type": "Album", "source": "musicbrainz",
            "source_priority": 1, "discogs_master_id": None,
            "mb_release_group_id": "rg-uuid", "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        r = self.client.get(f"/ui/art/album/{album_id}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.art.fetched, [
            "https://coverartarchive.org/release-group/rg-uuid/front-250",
        ])

    def test_artist_art_kind_preference_and_fallback(self):
        aid = self._artist(
            "Pictured", thumb="http://cdn.example/small.jpg",
        )
        self.db.update_artist_meta(aid, image="http://cdn.example/big.jpg")
        self.client.get(f"/ui/art/artist/{aid}/image", headers=_HEADERS)
        self.client.get(f"/ui/art/artist/{aid}/thumb", headers=_HEADERS)
        self.assertEqual(self.art.fetched, [
            "http://cdn.example/big.jpg",   # image prefers the full size
            "http://cdn.example/small.jpg",  # thumb prefers the small one
        ])
        # Both kinds are artist-class: the size cap is per use, not per URL.
        self.assertEqual(
            self.art.max_edges,
            [art_cache.ARTIST_MAX_EDGE, art_cache.ARTIST_MAX_EDGE],
        )
        # An artist with only a thumb still answers the image kind.
        aid2 = self._artist("ThumbOnly", sid="2", thumb="http://cdn.example/t.jpg")
        self.client.get(f"/ui/art/artist/{aid2}/image", headers=_HEADERS)
        self.assertEqual(self.art.fetched[-1], "http://cdn.example/t.jpg")

    def test_404s(self):
        aid = self._artist("NoArt")  # no thumb, no image
        cases = (
            f"/ui/art/artist/{aid}/image",   # artist without any art
            f"/ui/art/artist/{aid}/poster",  # bad kind
            "/ui/art/artist/999/image",      # unknown artist
            "/ui/art/album/999",             # unknown album
        )
        for path in cases:
            with self.subTest(path=path):
                r = self.client.get(path, headers=_HEADERS)
                self.assertEqual(r.status_code, 404)

    def test_fetch_failure_is_404(self):
        aid = self._artist("Dead", thumb="http://cdn.example/missing.jpg")
        r = self.client.get(f"/ui/art/artist/{aid}/thumb", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)

    def test_disabled_cache_redirects_to_source(self):
        aid = self._artist("Hotlink", thumb="http://cdn.example/t.jpg")
        self.db.set_setting("config.SEEKR_ART_CACHE", "0")
        r = self.client.get(
            f"/ui/art/artist/{aid}/thumb", headers=_HEADERS,
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 307)
        self.assertEqual(r.headers["location"], "http://cdn.example/t.jpg")
        self.assertEqual(self.art.fetched, [])  # cache never consulted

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

    def test_album_tracks_fragment_shows_synced_durations(self):
        # An unowned album has no files to read a length from; the duration
        # a sync stored from the source is what the listing shows.
        aid = self._artist("Timed")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 2,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": 1, "title": "Timed One",
             "duration_s": 245},
            {"medium_number": 1, "position": 2, "title": "Untimed Two"},
        ])
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("4:05", r.text)
        # No duration renders nothing, not "0:00".
        self.assertEqual(r.text.count("listen-dur"), 1)

    def test_album_tracks_404(self):
        r = self.client.get("/ui/albums/999/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)

    def test_queue_sync_pages(self):
        for path in ("/ui/queue", "/ui/sync", "/ui/partials/sync-status"):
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

    def _one_album(self):
        aid = self._artist("A")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return self.db.get_albums_for_artist(aid)[0]["id"]

    def test_row_swap_keeps_the_permission_driven_actions(self):
        # The single-row swap re-renders _album_row.html. It passed no caps, so
        # every permission read false and the row came back stripped of its own
        # / want / un-want controls until a manual page reload. The same bug was
        # already found and fixed at the sync-status refresh site.
        album_id = self._one_album()
        with self._no_csrf():
            r = self.client.post(
                f"/ui/albums/{album_id}/wanted", headers=_HEADERS,
                data={"owned": "all"},
            )
        self.assertEqual(r.status_code, 200)
        # Now wanted: the row must still offer "own", and the Wanted badge must
        # be the admin's un-want *button*, not an inert span.
        self.assertIn(">own<", r.text)
        self.assertIn('class="badge wanted"', r.text)
        self.assertIn("<button", r.text.split('class="badge wanted"')[0][-120:])

    def test_row_swap_keeps_un_own_after_owning(self):
        album_id = self._one_album()
        with self._no_csrf():
            r = self.client.post(
                f"/ui/albums/{album_id}/own", headers=_HEADERS,
                data={"owned": "all"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("un-own", r.text)
        self.assertIn("Owned", r.text)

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

    # The artist-page "Want popular" button. The marking itself
    # (want_popular_for_artist) is unit-tested in test_popular_want.py, so
    # these mock it and cover the route wiring: delegation, top-N clamping,
    # and the out-of-band status line.

    def test_want_popular_delegates_and_reports(self):
        aid = self._artist("A")
        stats = {"tracks_matched": 2, "tracks_owned": 1, "tracks_unmatched": 1,
                 "albums_marked": 2, "unmatched": ["B-side"],
                 "top_tracks_found": 5, "popularity_source": "lastfm"}
        with self._no_csrf(), \
             patch.object(web, "want_popular_for_artist",
                          return_value=stats) as popular:
            r = self.client.post(
                f"/ui/artists/{aid}/wanted-popular", headers=_HEADERS,
                data={"popular_top_n": "5"},
            )
        self.assertEqual(r.status_code, 200)
        popular.assert_called_once()
        self.assertEqual(popular.call_args.kwargs["top_n"], 5)
        self.assertIn("Marked 2 albums from 5 top tracks (lastfm)", r.text)
        self.assertIn("1 already owned", r.text)
        self.assertIn("1 unmatched", r.text)
        self.assertIn("hx-swap-oob", r.text)

    def test_want_popular_no_data_reports_nothing_marked(self):
        aid = self._artist("A")
        stats = {"tracks_matched": 0, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 0, "unmatched": [], "top_tracks_found": 0,
                 "popularity_source": None}
        with self._no_csrf(), \
             patch.object(web, "want_popular_for_artist", return_value=stats):
            r = self.client.post(
                f"/ui/artists/{aid}/wanted-popular", headers=_HEADERS, data={},
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("No popularity data found", r.text)

    def test_want_popular_top_n_out_of_range_becomes_default(self):
        aid = self._artist("A")
        stats = {"tracks_matched": 0, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 0, "unmatched": [], "top_tracks_found": 0,
                 "popularity_source": None}
        with self._no_csrf(), \
             patch.object(web, "want_popular_for_artist",
                          return_value=stats) as popular:
            self.client.post(
                f"/ui/artists/{aid}/wanted-popular", headers=_HEADERS,
                data={"popular_top_n": "500"},
            )
        # Out-of-range N -> None -> sync resolves the setting default.
        self.assertIsNone(popular.call_args.kwargs["top_n"])

    def test_want_popular_404_unknown_artist(self):
        with self._no_csrf(), \
             patch.object(web, "want_popular_for_artist") as popular:
            r = self.client.post(
                "/ui/artists/999/wanted-popular", headers=_HEADERS, data={},
            )
        self.assertEqual(r.status_code, 404)
        popular.assert_not_called()

    def test_want_popular_403_without_csrf(self):
        r = self.client.post(
            "/ui/artists/1/wanted-popular", headers=_HEADERS, data={},
        )
        self.assertEqual(r.status_code, 403)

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

    def _two_wanted_artists(self):
        first = self._artist("First", sid="10")
        second = self._artist("Second", sid="20")
        for aid in (first, second):
            self.db.upsert_albums(aid, [{
                "title": "Alb", "year": 2000, "thumb": None,
                "release_type": "Album", "source": "discogs",
                "source_priority": 0, "discogs_master_id": 1,
                "mb_release_group_id": None, "deezer_album_id": None,
            }])
            self.db.set_wanted_for_artist(aid, True)
        return first, second

    def test_reorder_wanted_sets_priority(self):
        first, second = self._two_wanted_artists()
        # Default (date) order: First leads.
        self.assertEqual(
            [a["id"] for a in self.db.get_wanted_artists()], [first, second],
        )
        with self._no_csrf():
            r = self.client.post(
                "/ui/wanted/reorder", headers=_HEADERS,
                data={"artist_ids": [second, first]},
            )
        self.assertEqual(r.status_code, 204)
        self.assertEqual(
            [a["id"] for a in self.db.get_wanted_artists()], [second, first],
        )

    def test_reorder_wanted_403_without_csrf(self):
        r = self.client.post(
            "/ui/wanted/reorder", headers=_HEADERS, data={"artist_ids": [1]},
        )
        self.assertEqual(r.status_code, 403)

    def test_queue_page_shows_counts(self):
        self._wanted_album("Aphex Twin")
        r = self.client.get("/ui/queue", headers=_HEADERS)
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

    def _bare_album(self):
        """An album with no stored tracks (tracks_synced_at unset)."""
        aid = self._artist("Tracky")
        self.db.upsert_albums(aid, [{
            "title": "Alb", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return self.db.get_albums_for_artist(aid)[0]["id"]

    def test_album_tracks_empty_offers_fetch(self):
        album_id = self._bare_album()
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn("Fetch from sources", r.text)

    def test_a_ui_fetch_stores_the_duration(self):
        """The duration survives the UI's own fetch path — the one a person
        triggers by hand, and the last of the three call sites to be
        converted to `as_row`."""
        album_id = self._bare_album()
        remote = [RemoteTrack(medium_number=1, position=1, title="T1",
                              duration_s=320)]
        with self._no_csrf(), \
             patch.object(web, "fetch_tracks_for_single_album",
                          return_value=remote):
            self.client.post(f"/ui/albums/{album_id}/tracks/fetch",
                             headers=_HEADERS)
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT duration_s FROM tracks WHERE album_id = ?",
                (album_id,)).fetchone()
        self.assertEqual(row["duration_s"], 320)

    def test_album_tracks_fetch_saves_and_renders(self):
        album_id = self._bare_album()
        # The REAL dataclass, not a SimpleNamespace stand-in. The fake had
        # no `as_row`, which is the point: a stub that merely resembles the
        # domain type cannot catch a field the production path relies on.
        remote = [RemoteTrack(medium_number=1, position=1, title="T1",
                              duration_s=320)]
        with self._no_csrf(), \
             patch.object(web, "fetch_tracks_for_single_album",
                          return_value=remote):
            r = self.client.post(
                f"/ui/albums/{album_id}/tracks/fetch", headers=_HEADERS,
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("T1", r.text)
        # Saved: a fresh GET shows the listing, no fetch button.
        r2 = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn("T1", r2.text)
        self.assertNotIn("Fetch from sources", r2.text)

    def test_album_tracks_fetch_none_found(self):
        album_id = self._bare_album()
        with self._no_csrf(), \
             patch.object(web, "fetch_tracks_for_single_album",
                          return_value=[]):
            r = self.client.post(
                f"/ui/albums/{album_id}/tracks/fetch", headers=_HEADERS,
            )
        self.assertIn("sources have no track listing", r.text)
        self.assertNotIn("Fetch from sources", r.text)

    def test_album_tracks_fetch_failure_keeps_button(self):
        album_id = self._bare_album()
        with self._no_csrf(), \
             patch.object(web, "fetch_tracks_for_single_album",
                          side_effect=RuntimeError("boom")):
            r = self.client.post(
                f"/ui/albums/{album_id}/tracks/fetch", headers=_HEADERS,
            )
        self.assertIn("Track fetch failed", r.text)
        self.assertIn("Fetch from sources", r.text)  # retry stays available

    def test_login_submit_wrong_password_401(self):
        self.db.create_user("admin", webauth.hash_password("pw"), "admin", "Admin")
        r = self.client.post(
            "/login", data={"username": "admin", "password": "wrong"},
        )
        self.assertEqual(r.status_code, 401)

    def test_login_submit_correct_password_redirects(self):
        self.db.create_user("admin", webauth.hash_password("pw"), "admin", "Admin")
        r = self.client.post(
            "/login",
            data={"username": "admin", "password": "pw"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def test_login_throttled_after_repeated_failures(self):
        # A tight throttle keeps the test fast; the production default is
        # constructed the same way in web.py.
        web._login_throttle = webauth.LoginThrottle(per_user=2)
        self.db.create_user("admin", webauth.hash_password("pw"), "admin", "Admin")
        for _ in range(2):
            r = self.client.post(
                "/login", data={"username": "admin", "password": "wrong"},
            )
            self.assertEqual(r.status_code, 401)
        r = self.client.post(
            "/login", data={"username": "admin", "password": "wrong"},
        )
        self.assertEqual(r.status_code, 429)
        self.assertIn("Retry-After", r.headers)
        # The correct password is also rejected while the window is hot.
        r = self.client.post(
            "/login", data={"username": "admin", "password": "pw"},
        )
        self.assertEqual(r.status_code, 429)
        # Other usernames are not collaterally blocked (global cap not hit).
        r = self.client.post(
            "/login", data={"username": "other", "password": "wrong"},
        )
        self.assertEqual(r.status_code, 401)

    def test_sync_start(self):
        with self._no_csrf(), patch.object(web, "sync_all_artists", return_value=[]):
            r = self.client.post("/ui/sync/start", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class DownloaderUiTest(_RouteFixture):
    """The admin /ui/downloader panel: status read-through (heartbeat-driven
    liveness) and the CSRF-guarded run/pause/resume controls. downloader.py's
    HTTP is patched out — these cover the page wiring and view shaping, not
    the network (that's test_downloader.py)."""

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    _LIVE = {
        "configured": True, "reachable": True, "exists": True,
        "state": "running", "heartbeat_age": 4.0, "stale": False,
        "admitted": 3, "transferring": 2, "pending": 17, "version": "abc1234",
    }

    def test_page_renders_for_admin(self):
        r = self.client.get("/ui/downloader", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Downloader", r.text)

    def test_status_partial_renders_live_counts(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        with patch.object(web.downloader, "status", return_value=dict(self._LIVE)):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Running", r.text)
        self.assertIn("17", r.text)         # pending count
        self.assertIn("abc1234", r.text)    # version

    def test_importing_row_always_rendered(self):
        # The beets import tail is a live gauge like its siblings: an empty tail
        # must render 0, not vanish. Hiding the row on a falsy value made "nothing
        # importing" indistinguishable from a Soularr build that never sends it.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        for value, shown in ((0, "0"), (4, "4")):
            live = dict(self._LIVE, importing=value)
            with self.subTest(importing=value):
                with patch.object(web.downloader, "status", return_value=live):
                    r = self.client.get(
                        "/ui/partials/downloader-status", headers=_HEADERS)
                self.assertIn(
                    f">Importing</span><strong>{shown}</strong>", r.text)

    def test_importing_row_shows_dash_when_not_reported(self):
        # Soularr builds predating the field omit it entirely; the row stays put
        # and reads '—', matching how admitted/transferring/pending degrade.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        self.assertNotIn("importing", self._LIVE)
        with patch.object(web.downloader, "status", return_value=dict(self._LIVE)):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn(">Importing</span><strong>—</strong>", r.text)

    def test_stale_heartbeat_renders_as_down(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        stale = {"configured": True, "reachable": True, "exists": True,
                 "state": "running", "heartbeat_age": 5000.0, "stale": True}
        with patch.object(web.downloader, "status", return_value=stale):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn("Down", r.text)
        self.assertNotIn(">Running<", r.text)  # frozen state is overridden

    def test_reachable_without_heartbeat_is_unknown_not_running(self):
        # exists:true but no heartbeat at all -> liveness undefined; must not
        # trust the frozen `state` and show it green/Running.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        no_hb = {"configured": True, "reachable": True, "exists": True,
                 "state": "running", "heartbeat_age": None, "stale": False,
                 "admitted": 0, "transferring": 0, "pending": 0}
        with patch.object(web.downloader, "status", return_value=no_hb):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn("Unknown", r.text)
        self.assertNotIn(">Running<", r.text)

    def test_not_configured_message(self):
        with patch.dict(os.environ, {"SOULARR_URL": ""}, clear=False):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Not configured", r.text)

    def test_controls_hidden_without_api_key(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        reachable = dict(self._LIVE)
        with patch.object(web.downloader, "status", return_value=reachable), \
                patch.dict(os.environ, {"SOULARR_API_KEY": ""}, clear=False):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn("SOULARR_API_KEY", r.text)
        self.assertNotIn("hx-post=\"/ui/downloader/run\"", r.text)

    def test_force_import_button_tracks_a_pass_in_flight(self):
        # Through the REAL route, so _downloader_view runs. That view is an
        # explicit allowlist of fields; a block Soularr reports but the view
        # does not copy reaches the template as Undefined, which is falsy, so
        # the button silently renders enabled for the whole pass. Rendering the
        # template with a hand-built context does NOT catch that.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        live = dict(self._LIVE, force_import={
            "state": "running", "sweep_done": 6, "sweep_total": 77})
        with patch.object(web.downloader, "status", return_value=live), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn("Force import: running", r.text)
        self.assertIn("(6/77)", r.text)
        # The disabled button carries no hx-post, which IS the single-flight
        # guard in the UI.
        self.assertNotIn('hx-post="/ui/downloader/import"', r.text)

    def test_force_import_button_is_offered_when_idle(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        live = dict(self._LIVE, force_import={"state": "idle"})
        with patch.object(web.downloader, "status", return_value=live), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn('hx-post="/ui/downloader/import"', r.text)

    def test_force_import_button_is_offered_when_soularr_omits_the_block(self):
        # A Soularr build predating the feature sends no force_import at all;
        # the button must still be offered, not hidden or crashed on.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        self.assertNotIn("force_import", self._LIVE)
        with patch.object(web.downloader, "status", return_value=dict(self._LIVE)), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertIn('hx-post="/ui/downloader/import"', r.text)

    def test_run_forwards_and_flashes(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        called = {}

        def fake_command(base_url, api_key, action, **kw):
            called.update(base_url=base_url, api_key=api_key, action=action)
            return 200, {"ok": True, "command": action, "signalled": True}

        with self._no_csrf(), \
                patch.object(web.downloader, "command", fake_command), \
                patch.object(web.downloader, "status", return_value=dict(self._LIVE)), \
                patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.post("/ui/downloader/run", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(called,
                         {"base_url": "http://host:8265", "api_key": "k",
                          "action": "run"})
        self.assertIn("Run requested", r.text)

    def test_stop_forwards_and_flashes(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        called = {}

        def fake_command(base_url, api_key, action, **kw):
            called.update(action=action)
            return 200, {"ok": True, "command": action}

        with self._no_csrf(), \
             patch.object(web.downloader, "command", fake_command), \
             patch.object(web.downloader, "status", return_value=dict(self._LIVE)), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.post("/ui/downloader/stop", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(called, {"action": "stop"})
        self.assertIn("Stopping", r.text)

    def test_stop_button_asks_for_confirmation(self):
        # Stop deletes partial downloads; one misclick must not do that.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        with patch.object(web.downloader, "status", return_value=dict(self._LIVE)), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        i = r.text.index('hx-post="/ui/downloader/stop"')
        button = r.text[r.text.rindex("<button", 0, i):r.text.index("</button>", i)]
        self.assertIn("hx-confirm=", button)

    def test_command_error_flashes_message(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        unreachable = {"configured": True, "reachable": False, "error": "timed out"}
        with self._no_csrf(), \
                patch.object(web.downloader, "command",
                             return_value=(502, {"ok": False,
                                                 "error": "Soularr unreachable: timed out"})), \
                patch.object(web.downloader, "status", return_value=unreachable):
            r = self.client.post("/ui/downloader/pause", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Soularr unreachable", r.text)

    def test_command_requires_csrf(self):
        # Valid action but no CSRF token (helpers unpatched) -> 403.
        r = self.client.post("/ui/downloader/run", headers=_HEADERS)
        self.assertEqual(r.status_code, 403)

    def test_unknown_action_404(self):
        with self._no_csrf():
            r = self.client.post("/ui/downloader/explode", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ImportPanelSettingsContextTest(_RouteFixture):
    """The panel must remember the settings its import ran with.

    A one-click add from the refusal list has to reproduce them, and they
    were previously reachable only from inside the job lambda's closure.
    """

    def test_render_exposes_the_settings_from_state(self):
        panel = web._ImportPanel("_lastfm_status.html")
        panel.state = {"tag": "electro", "summary": None, "error": None,
                       "monitor_mode": "selected", "want_scope": "popular",
                       "popular_top_n": 7}
        captured = {}

        def _fake(request, name, ctx):
            captured.update(ctx)
            return web.Response("ok")

        with patch.object(web.templates, "TemplateResponse", _fake):
            panel.poll_response(_FakeRequest(), 0)
        self.assertEqual(captured["import_monitor_mode"], "selected")
        self.assertEqual(captured["import_want_scope"], "popular")
        self.assertEqual(captured["import_popular_top_n"], 7)

    def test_defaults_when_a_panel_never_recorded_them(self):
        # Every panel state predating this change, and the idle state built
        # in __init__. Must not raise, and must not silently claim "popular".
        panel = web._ImportPanel("_lastfm_status.html")
        captured = {}

        def _fake(request, name, ctx):
            captured.update(ctx)
            return web.Response("ok")

        with patch.object(web.templates, "TemplateResponse", _fake):
            panel.poll_response(_FakeRequest(), 0)
        self.assertEqual(captured["import_monitor_mode"], "all")
        self.assertEqual(captured["import_want_scope"], "none")
        self.assertIsNone(captured["import_popular_top_n"])

    def test_every_importer_records_its_settings(self):
        # Seven importers share this list; one that forgets would silently
        # give its one-click adds the safe defaults instead of the settings
        # the operator chose.
        starts = []

        # Patched onto the CLASS, so the panel arrives as `self` — the plain
        # function becomes a bound method. A four-positional-arg signature
        # here would be a TypeError, not a failing assertion.
        def _fake_start(panel, bg, request, run_state, **kw):
            starts.append(run_state)
            return web.Response("ok")

        posts = [
            ("/ui/lastfm", {"tag": "electro"}),
            # The form field is `artist`, not `seed_artist` (web.py:1340) —
            # the run_state key is what differs, not the parameter.
            ("/ui/lastfm-similar", {"artist": "Justice"}),
            ("/ui/listenbrainz-library", {}),
            ("/ui/listenbrainz-chart", {"range": "week"}),
            ("/ui/listenbrainz-releases-chart", {"range": "week"}),
            ("/ui/listenbrainz-fresh", {"days": "7"}),
        ]
        for path, form in posts:
            with self.subTest(path=path):
                starts.clear()
                with patch.object(web._ImportPanel, "start", _fake_start), \
                     patch.multiple(
                         web,
                         _csrf_header_ok=lambda request: True,
                         _csrf_value_ok=lambda request, token: True):
                    self.client.post(path, data={"csrf": "x", **form},
                                     headers=_HEADERS)
                self.assertTrue(starts, f"{path} did not start a panel")
                self.assertIn("monitor_mode", starts[0])
                self.assertIn("want_scope", starts[0])
                self.assertIn("popular_top_n", starts[0])
                # Only the ListenBrainz importers offer genre enrichment.
                if "listenbrainz" in path:
                    self.assertIn("fetch_genres", starts[0])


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
        # Job state lives on the panel (web.py); reset between tests.
        web._lastfm_panel.state = {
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
        self.assertFalse(web._lastfm_import_lock.locked())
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
        self.assertFalse(web._lastfm_import_lock.locked())

    def test_post_while_running_does_not_start_second_import(self):
        lock = web._lastfm_import_lock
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
        self.assertFalse(web._lastfm_import_lock.locked())
        r = self.client.get("/ui/partials/lastfm-status", headers=_HEADERS)
        self.assertIn("Import failed", r.text)

    def test_want_scope_and_top_n_forwarded(self):
        with self._no_csrf(), \
             patch.object(web, "import_lastfm_tag",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/lastfm", headers=_HEADERS,
                data={"tag": "shoegaze", "want_scope": "popular",
                      "popular_top_n": "5"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["want_scope"], "popular")
        self.assertEqual(kw["popular_top_n"], 5)

    def test_skip_forwarded_as_offset(self):
        with self._no_csrf(), \
             patch.object(web, "import_lastfm_tag",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/lastfm", headers=_HEADERS,
                data={"tag": "shoegaze", "skip": "40"},
            )
        self.assertEqual(imp.call_args.kwargs["offset"], 40)

    def test_skip_defaults_zero_and_clamps(self):
        # Absent skip -> 0; a negative one clamps to 0. A deep skip is passed
        # straight through: tag rankings run to six figures (measured 126,339
        # for "rock"), so rank 5,000 is a real artist, not past the end. Only
        # MAX_IMPORT_COUNT bounds it, and that is a typo guard.
        with self._no_csrf(), \
             patch.object(web, "import_lastfm_tag",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/lastfm", headers=_HEADERS, data={"tag": "shoegaze"},
            )
            self.assertEqual(imp.call_args.kwargs["offset"], 0)
            self.client.post(
                "/ui/lastfm", headers=_HEADERS,
                data={"tag": "shoegaze", "skip": "-5"},
            )
            self.assertEqual(imp.call_args.kwargs["offset"], 0)
            self.client.post(
                "/ui/lastfm", headers=_HEADERS,
                data={"tag": "shoegaze", "skip": "5000"},
            )
            self.assertEqual(imp.call_args.kwargs["offset"], 5000)
            self.client.post(
                "/ui/lastfm", headers=_HEADERS,
                data={"tag": "shoegaze", "skip": "99999999"},
            )
            self.assertEqual(
                imp.call_args.kwargs["offset"], web.MAX_IMPORT_COUNT)

    def test_skip_is_capped_to_each_sources_reachable_depth(self):
        """Over-asking on `count` is harmless — you get what the source has.
        Over-asking on `skip` is not: past a source's last rank the import is
        empty, and the panel says "0 artists returned" without saying why. So
        the two importers with a real ceiling clamp to it, and the tag import,
        which has none, does not."""
        cases = [
            # url, patched fn, extra form fields, the source's ranking depth
            # (None = no ceiling, so skip is bounded only by MAX_IMPORT_COUNT)
            ("/ui/lastfm", "import_lastfm_tag", {"tag": "rock"}, None),
            ("/ui/lastfm-similar", "import_lastfm_similar",
             {"artist": "Radiohead"}, web.SIMILAR_MAX),
            ("/ui/listenbrainz-chart", "import_listenbrainz_chart", {},
             web.LB_CHART_DEPTH),
            ("/ui/listenbrainz-releases-chart",
             "import_listenbrainz_releases_chart", {}, web.LB_CHART_DEPTH),
        ]
        for url, fn, extra, depth in cases:
            with self.subTest(url=url), self._no_csrf(), \
                 patch.object(web, fn, return_value=self._SUMMARY) as imp:
                # A skip past the source's last rank clamps back onto it.
                self.client.post(
                    url, headers=_HEADERS, data={**extra, "skip": "9999"},
                )
                got = imp.call_args.kwargs["offset"]
                self.assertEqual(got, 9999 if depth is None else depth - 1)
                # The clamp always leaves at least one rank reachable, which
                # is the whole point: it must never produce an empty import.
                if depth is not None:
                    self.assertLess(got, depth)

                # And nothing escapes the typo guard, ceiling or not.
                self.client.post(
                    url, headers=_HEADERS, data={**extra, "skip": "99999999"},
                )
                self.assertLessEqual(
                    imp.call_args.kwargs["offset"], web.MAX_IMPORT_COUNT)

    def test_capped_skip_still_reaches_a_real_rank(self):
        """The clamped values are one short of each ceiling, so the deepest
        skip the form allows still returns something."""
        self.assertEqual(web.SIMILAR_MAX - 1, 249)
        self.assertEqual(web.LB_CHART_DEPTH - 1, 999)

    def test_count_is_not_capped_at_a_thousand(self):
        """The cap that prompted this change: a tag with 10,000+ artists must
        be importable in one run, on every one of the four list importers."""
        cases = [
            ("/ui/lastfm", "import_lastfm_tag", {"tag": "rock"}),
            ("/ui/lastfm-similar", "import_lastfm_similar",
             {"artist": "Radiohead"}),
            ("/ui/listenbrainz-chart", "import_listenbrainz_chart", {}),
            ("/ui/listenbrainz-releases-chart",
             "import_listenbrainz_releases_chart", {}),
        ]
        for url, fn, extra in cases:
            with self.subTest(url=url), self._no_csrf(), \
                 patch.object(web, fn, return_value=self._SUMMARY) as imp:
                self.client.post(
                    url, headers=_HEADERS, data={**extra, "count": "10000"},
                )
                # `count` is the last positional arg on all four importers
                # (sources, db[, seed], count) — pin that position rather
                # than asking whether 10000 appears somewhere in the call.
                self.assertEqual(imp.call_args.args[-1], 10000)
                # Still bounded, so a mistyped field can't queue an
                # unbounded background job.
                self.client.post(
                    url, headers=_HEADERS, data={**extra, "count": "99999999"},
                )
                self.assertEqual(imp.call_args.args[-1], web.MAX_IMPORT_COUNT)

    def test_want_scope_junk_and_top_n_out_of_range_fall_back(self):
        # Junk scope pins to "all" (today's implicit behavior); an
        # out-of-range N becomes None so sync resolves the setting default.
        with self._no_csrf(), \
             patch.object(web, "import_lastfm_tag",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/lastfm", headers=_HEADERS,
                data={"tag": "x", "want_scope": "bogus",
                      "popular_top_n": "0"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["want_scope"], "all")
        self.assertIsNone(kw["popular_top_n"])


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ListenBrainzChartImportRouteTest(_RouteFixture):
    """POST /ui/listenbrainz-chart runs the sitewide top-artists import as a
    background task, mirroring the Last.fm-tag route (seeded by a time range)."""

    _SUMMARY = {
        "chart": "all_time", "requested": 2, "added": 1, "already_existing": 1,
        "no_mbid": 0, "failed": 0, "errors": [], "resync_existing": False,
        "added_names": ["A"], "already_existing_names": ["B"],
        "no_mbid_names": [],
    }

    def setUp(self):
        super().setUp()
        web._lb_chart_panel.state = {
            "range": None, "summary": None, "error": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_runs_import_and_status_shows_result(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_chart",
                          return_value=self._SUMMARY) as imp:
            r = self.client.post(
                "/ui/listenbrainz-chart", headers=_HEADERS,
                data={"range": "year", "count": "5"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Importing", r.text)
        imp.assert_called_once()
        # count is the 3rd positional arg; range_ rides through as a kwarg.
        self.assertEqual(imp.call_args.args[2], 5)
        self.assertEqual(imp.call_args.kwargs["range_"], "year")
        self.assertFalse(web._lb_chart_import_lock.locked())
        r2 = self.client.get(
            "/ui/partials/listenbrainz-chart-status", headers=_HEADERS,
        )
        self.assertNotIn("Importing", r2.text)

    def test_unknown_range_falls_back(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_chart",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-chart", headers=_HEADERS,
                data={"range": "nonsense"},
            )
        self.assertEqual(imp.call_args.kwargs["range_"], "all_time")

    def test_skip_forwarded_as_offset_and_scope_flags(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_chart",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-chart", headers=_HEADERS,
                data={"range": "all_time", "skip": "40",
                      "want_scope": "popular", "popular_top_n": "5",
                      "fetch_genres": "on"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["offset"], 40)
        self.assertEqual(kw["want_scope"], "popular")
        self.assertEqual(kw["popular_top_n"], 5)
        self.assertTrue(kw["fetch_genres"])

    def test_fetch_genres_defaults_off(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_chart",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-chart", headers=_HEADERS,
                data={"range": "all_time"},
            )
        self.assertFalse(imp.call_args.kwargs["fetch_genres"])

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_chart",
                          side_effect=RuntimeError("boom")):
            self.client.post(
                "/ui/listenbrainz-chart", headers=_HEADERS,
                data={"range": "all_time"},
            )
        self.assertFalse(web._lb_chart_import_lock.locked())
        r = self.client.get(
            "/ui/partials/listenbrainz-chart-status", headers=_HEADERS,
        )
        self.assertIn("Import failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ListenBrainzReleasesChartImportRouteTest(_RouteFixture):
    """POST /ui/listenbrainz-releases-chart runs the sitewide top-albums import
    as a background task (release-centric: the hook wants the charting albums)."""

    _SUMMARY = {
        "albums_chart": "all_time", "requested": 1, "added": 1,
        "already_existing": 0, "no_mbid": 0, "failed": 0, "errors": [],
        "resync_existing": False, "added_names": ["A"],
        "already_existing_names": [], "no_mbid_names": [],
        "releases": 1, "feed_albums_marked": 1, "feed_releases_matched": 1,
        "feed_releases_unmatched": 0, "want_scope": "none",
    }

    def setUp(self):
        super().setUp()
        web._lb_releases_chart_panel.state = {
            "range": None, "summary": None, "error": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_runs_import_and_status_shows_result(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_releases_chart",
                          return_value=self._SUMMARY) as imp:
            r = self.client.post(
                "/ui/listenbrainz-releases-chart", headers=_HEADERS,
                data={"range": "year", "count": "5"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Importing", r.text)
        imp.assert_called_once()
        # count is the 3rd positional arg; range_ rides through as a kwarg.
        self.assertEqual(imp.call_args.args[2], 5)
        self.assertEqual(imp.call_args.kwargs["range_"], "year")
        self.assertFalse(web._lb_releases_chart_import_lock.locked())
        r2 = self.client.get(
            "/ui/partials/listenbrainz-releases-chart-status", headers=_HEADERS,
        )
        self.assertNotIn("Importing", r2.text)

    def test_skip_forwarded_and_scope_defaults_none(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_releases_chart",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-releases-chart", headers=_HEADERS,
                data={"range": "all_time", "skip": "40"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["offset"], 40)
        # Album chart defaults to wanting only the charting albums.
        self.assertEqual(kw["want_scope"], "none")

    def test_unknown_range_and_scope_fall_back(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_releases_chart",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-releases-chart", headers=_HEADERS,
                data={"range": "nonsense", "want_scope": "bogus"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["range_"], "all_time")
        self.assertEqual(kw["want_scope"], "none")

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_releases_chart",
                          side_effect=RuntimeError("boom")):
            self.client.post(
                "/ui/listenbrainz-releases-chart", headers=_HEADERS, data={},
            )
        self.assertFalse(web._lb_releases_chart_import_lock.locked())
        r = self.client.get(
            "/ui/partials/listenbrainz-releases-chart-status", headers=_HEADERS,
        )
        self.assertIn("Import failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ListenBrainzFreshImportRouteTest(_RouteFixture):
    """POST /ui/listenbrainz-fresh runs the fresh-releases import as a
    background task (release-centric: the hook wants the new albums)."""

    _SUMMARY = {
        "fresh": "7d", "requested": 1, "added": 1, "already_existing": 0,
        "no_mbid": 0, "failed": 0, "errors": [], "resync_existing": False,
        "added_names": ["A"], "already_existing_names": [], "no_mbid_names": [],
        "releases": 1, "feed_albums_marked": 1, "feed_releases_matched": 1,
        "feed_releases_unmatched": 0, "want_scope": "none",
    }

    def setUp(self):
        super().setUp()
        web._lb_fresh_panel.state = {
            "days": None, "summary": None, "error": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_runs_import_and_forwards_flags(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_fresh",
                          return_value=self._SUMMARY) as imp:
            r = self.client.post(
                "/ui/listenbrainz-fresh", headers=_HEADERS,
                data={"days": "14", "sort": "confidence", "future": "on"},
            )
        self.assertEqual(r.status_code, 200)
        imp.assert_called_once()
        kw = imp.call_args.kwargs
        self.assertEqual(kw["days"], 14)
        self.assertEqual(kw["sort"], "confidence")
        self.assertTrue(kw["future"])
        self.assertEqual(kw["want_scope"], "none")
        self.assertFalse(web._lb_fresh_import_lock.locked())

    def test_days_clamped_and_unknown_sort_falls_back(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_fresh",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-fresh", headers=_HEADERS,
                data={"days": "9999", "sort": "bogus"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["days"], 90)
        self.assertEqual(kw["sort"], "release_date")

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_fresh",
                          side_effect=RuntimeError("boom")):
            self.client.post(
                "/ui/listenbrainz-fresh", headers=_HEADERS, data={},
            )
        self.assertFalse(web._lb_fresh_import_lock.locked())
        r = self.client.get(
            "/ui/partials/listenbrainz-fresh-status", headers=_HEADERS,
        )
        self.assertIn("Import failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ListenBrainzLibraryImportRouteTest(_RouteFixture):
    """POST /ui/listenbrainz-library runs the seed-from-library import as a
    background task (no seed artist — the seeds are the artists you own)."""

    _SUMMARY = {
        "library": "3 artists", "requested": 1, "added": 1,
        "already_existing": 0, "no_mbid": 0, "failed": 0, "errors": [],
        "resync_existing": False, "added_names": ["A"],
        "already_existing_names": [], "no_mbid_names": [],
        "seeds_considered": 3, "seeds_used": 2, "candidates": 1,
    }

    def setUp(self):
        super().setUp()
        web._lb_library_panel.state = {"summary": None, "error": None}

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_runs_import_and_forwards_params(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_similar_from_library",
                          return_value=self._SUMMARY) as imp:
            r = self.client.post(
                "/ui/listenbrainz-library", headers=_HEADERS,
                data={"per_seed": "8", "max_seeds": "50",
                      "want_scope": "popular", "popular_top_n": "5"},
            )
        self.assertEqual(r.status_code, 200)
        imp.assert_called_once()
        kw = imp.call_args.kwargs
        self.assertEqual(kw["per_seed"], 8)
        self.assertEqual(kw["max_seeds"], 50)
        self.assertEqual(kw["want_scope"], "popular")
        self.assertEqual(kw["popular_top_n"], 5)
        self.assertFalse(web._lb_library_import_lock.locked())

    def test_blank_max_seeds_means_all(self):
        # The form's Seed-limit field is optional; absent/0 -> None (every
        # owned artist is a seed).
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_similar_from_library",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/listenbrainz-library", headers=_HEADERS, data={},
            )
        self.assertIsNone(imp.call_args.kwargs["max_seeds"])

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "import_listenbrainz_similar_from_library",
                          side_effect=RuntimeError("boom")):
            self.client.post(
                "/ui/listenbrainz-library", headers=_HEADERS, data={},
            )
        self.assertFalse(web._lb_library_import_lock.locked())
        r = self.client.get(
            "/ui/partials/listenbrainz-library-status", headers=_HEADERS,
        )
        self.assertIn("Import failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ListenBrainzGenreBackfillRouteTest(_RouteFixture):
    """POST /ui/listenbrainz-genres runs the backfill as a background task
    (admin-only)."""

    _SUMMARY = {
        "albums_considered": 3, "release_groups": 2, "chunks": 1,
        "albums_tagged": 2, "owned_overwritten": 1, "overwrite_owned": True,
        "errors": [],
    }

    def setUp(self):
        super().setUp()
        web._lb_genres_import_state = {
            "summary": None, "error": None, "progress": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_runs_backfill_and_forwards_params(self):
        with self._no_csrf(), \
             patch.object(web, "enrich_library_genres",
                          return_value=self._SUMMARY) as e:
            r = self.client.post(
                "/ui/listenbrainz-genres", headers=_HEADERS,
                data={"limit": "500", "overwrite_owned": "on"},
            )
        self.assertEqual(r.status_code, 200)
        e.assert_called_once()
        kw = e.call_args.kwargs
        self.assertEqual(kw["limit"], 500)
        self.assertTrue(kw["overwrite_owned"])
        self.assertFalse(web._lb_genres_import_lock.locked())

    def test_blank_limit_means_all(self):
        with self._no_csrf(), \
             patch.object(web, "enrich_library_genres",
                          return_value=self._SUMMARY) as e:
            self.client.post("/ui/listenbrainz-genres", headers=_HEADERS, data={})
        self.assertIsNone(e.call_args.kwargs["limit"])
        self.assertFalse(e.call_args.kwargs["overwrite_owned"])

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "enrich_library_genres",
                          side_effect=RuntimeError("boom")):
            self.client.post("/ui/listenbrainz-genres", headers=_HEADERS, data={})
        self.assertFalse(web._lb_genres_import_lock.locked())
        r = self.client.get(
            "/ui/partials/listenbrainz-genres-status", headers=_HEADERS,
        )
        self.assertIn("failed", r.text.lower())


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class RecommendationsBackfillTest(_RouteFixture):
    """POST /ui/recommendations/backfill — the action the Discover empty state
    offers. Admin-only, lock-guarded, and driven on a background thread:
    sync.backfill_similar_graph does one resumable batch, so filling the whole
    library is a loop over it and cannot happen inside a request."""

    _BATCH_DONE = {"processed": 0, "stored": 0, "remaining": 0, "last_id": None}

    def setUp(self):
        super().setUp()
        web._similar_backfill_state = {
            "summary": None, "error": None, "progress": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_requires_admin(self):
        # A real session login, not the API key: a valid key is full-trust and
        # would sail past the role gate this test exists to pin.
        self.client.base_url = "https://testserver"
        self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "user", "Bob",
        )
        login = self.client.post(
            "/login", data={"username": "bob", "password": "bobpass1234"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 303)
        with self._no_csrf(), patch.object(
                web, "backfill_similar_graph") as job:
            r = self.client.post("/ui/recommendations/backfill")
        self.assertEqual(r.status_code, 403)
        job.assert_not_called()

    def test_starts_the_job_and_reports_running(self):
        with self._no_csrf(), patch.object(
                web, "backfill_similar_graph",
                return_value=self._BATCH_DONE) as job:
            r = self.client.post(
                "/ui/recommendations/backfill", headers=_HEADERS,
            )
        self.assertEqual(r.status_code, 200)
        job.assert_called_once()
        # The response is rendered before the background task runs, so it is
        # the running panel.
        self.assertIn("Building", r.text)
        self.assertFalse(web._similar_backfill_lock.locked())

    def test_loops_batches_and_advances_the_resume_cursor(self):
        results = [
            {"processed": 2, "stored": 4, "remaining": 2, "last_id": 7},
            {"processed": 2, "stored": 3, "remaining": 0, "last_id": 9},
        ]
        calls: list[dict] = []

        def _fake(sources, db, **kw):
            calls.append(kw)
            return results[len(calls) - 1]

        with self._no_csrf(), patch.object(
                web, "backfill_similar_graph", _fake):
            self.client.post("/ui/recommendations/backfill", headers=_HEADERS)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["after_id"], 0)
        self.assertEqual(calls[1]["after_id"], 7)
        r = self.client.get(
            "/ui/partials/similar-backfill-status", headers=_HEADERS,
        )
        # Cumulative totals across both batches, not just the last one.
        self.assertIn("4 artists", r.text)
        self.assertIn("7 similar-artist edges", r.text)

    def test_a_batch_that_processes_nothing_stops_the_loop(self):
        # processed == 0 with remaining > 0 means the cursor is exhausted (or
        # SEEKR_BUILD_SIMILAR_GRAPH is off). Looping on that never terminates.
        with self._no_csrf(), patch.object(
                web, "backfill_similar_graph",
                return_value={"processed": 0, "stored": 0,
                              "remaining": 5, "last_id": None}) as job:
            self.client.post("/ui/recommendations/backfill", headers=_HEADERS)
        self.assertEqual(job.call_count, 1)

    def test_second_start_is_refused_while_one_runs(self):
        # The lock exists so a double-click cannot start two full-library
        # walks against the same rate-limited sources.
        self.assertTrue(web._similar_backfill_lock.acquire(blocking=False))
        try:
            with self._no_csrf(), patch.object(
                    web, "backfill_similar_graph") as job:
                r = self.client.post(
                    "/ui/recommendations/backfill", headers=_HEADERS,
                )
            self.assertEqual(r.status_code, 200)
            job.assert_not_called()
            self.assertIn("Building", r.text)
        finally:
            web._similar_backfill_lock.release()

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), patch.object(
                web, "backfill_similar_graph",
                side_effect=RuntimeError("boom")):
            self.client.post("/ui/recommendations/backfill", headers=_HEADERS)
        self.assertFalse(web._similar_backfill_lock.locked())
        r = self.client.get(
            "/ui/partials/similar-backfill-status", headers=_HEADERS,
        )
        self.assertIn("failed", r.text.lower())

    def test_status_partial_is_not_reachable_by_a_plain_user(self):
        # The panel is admin-only, so it is deliberately absent from webauth's
        # user allowlist: the middleware bounces it before the route's own
        # _is_admin check ever runs.
        self.client.base_url = "https://testserver"
        self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "user", "Bob",
        )
        self.client.post(
            "/login", data={"username": "bob", "password": "bobpass1234"},
            follow_redirects=False,
        )
        r = self.client.get(
            "/ui/partials/similar-backfill-status", follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        self.assertIn("/ui", r.headers["location"])


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class EmptyStateActionTest(_RouteFixture):
    """Empty states are .empty boxes carrying the action they name (#12)."""

    def test_discover_empty_state_offers_the_backfill(self):
        r = self.client.get("/ui/recommendations", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('class="empty"', r.text)
        self.assertIn("/ui/recommendations/backfill", r.text)

    def test_empty_artist_buckets_render_empty_boxes(self):
        r = self.client.get("/ui/empty-artists", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        # Four buckets, all empty on a fresh DB — no bare "None." paragraphs.
        self.assertNotIn("<p class=\"muted\">None.</p>", r.text)
        self.assertEqual(r.text.count("Nothing in this bucket."), 4)

    def test_import_activity_empty_state_is_an_empty_box(self):
        def _fake_stats(base_url, api_key, **kw):
            return {"configured": False, "reachable": False, "ok": False,
                    "exists": False, "error": None}

        with patch.object(web.downloader, "stats", _fake_stats):
            r = self.client.get(
                "/ui/partials/import-activity", headers=_HEADERS,
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn('class="empty"', r.text)


class _ImportActivityFixture(_RouteFixture):
    """A stats payload of N rows per section, and the partial rendered from it."""

    PAGE = web._ACTIVITY_PAGE_SIZE

    def _stats(self, imports=0, review=0, failures=0, review_dir=None):
        payload = {
            "configured": True, "reachable": True, "ok": True, "exists": True,
            "imports": [{"artist": f"Import {i}", "title": "T", "year": 2020,
                         "filetype": "flac", "bytes": 1,
                         "recorded_at": f"2026-06-25T12:00:{i:02d}"}
                        for i in range(imports)],
            "review": [{"artist": f"Review {i}", "title": "T", "year": 2020,
                        "filetype": "flac", "bytes": 1,
                        "recorded_at": f"2026-06-25T11:00:{i:02d}"}
                       for i in range(review)],
            "failures": [{"artist": f"Failure {i}", "title": "T",
                          "outcome": "no_match",
                          "recorded_at": f"2026-06-25T10:00:{i:02d}"}
                         for i in range(failures)],
        }
        if review_dir is not None:
            payload["review_dir"] = review_dir
        return payload

    def _get(self, stats, query=""):
        with patch.object(web.downloader, "stats", return_value=stats):
            r = self.client.get("/ui/partials/import-activity" + query,
                                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        return r.text


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ImportActivityPagingTest(_ImportActivityFixture):
    """The three Import-activity widgets page 25 rows at a time. The page
    numbers live in the URL, not the browser: the container replaces itself
    every 60s, so any state the markup did not carry would be wiped a minute
    after the operator set it."""

    def test_a_long_list_renders_only_one_page(self):
        text = self._get(self._stats(imports=60))
        self.assertIn("Import 0", text)
        self.assertIn(f"Import {self.PAGE - 1}", text)
        self.assertNotIn(f"Import {self.PAGE}", text)

    def test_the_second_page_holds_the_next_rows(self):
        text = self._get(self._stats(imports=60), "?imports_page=2")
        self.assertNotIn("Import 0<", text)
        self.assertIn(f"Import {self.PAGE}", text)
        self.assertIn(f"Import {2 * self.PAGE - 1}", text)

    def test_the_counter_names_the_rows_on_screen(self):
        text = self._get(self._stats(imports=60), "?imports_page=2")
        self.assertIn("26–50 of 60", text)

    def test_a_page_past_the_end_snaps_to_the_last_one(self):
        # Rows drop off the bottom as new ones arrive, so a Next link an
        # operator clicks a minute later can point past the end. That must show
        # the last page, not an empty table.
        text = self._get(self._stats(imports=60), "?imports_page=99")
        self.assertIn("51–60 of 60", text)
        self.assertIn("Import 59", text)

    def test_a_junk_page_falls_back_to_the_first(self):
        for junk in ("?imports_page=abc", "?imports_page=-4", "?imports_page="):
            with self.subTest(junk=junk):
                text = self._get(self._stats(imports=60), junk)
                self.assertIn("1–25 of 60", text)

    def test_a_section_that_fits_has_no_pager(self):
        # A single-stack deployment with a handful of imports must look exactly
        # as it did before paging existed.
        text = self._get(self._stats(imports=3))
        self.assertNotIn("Next", text)
        self.assertNotIn("of 3", text)

    def test_the_pager_ends_are_inert_but_still_present(self):
        """Removing the end button loses a keyboard user's place: htmx restores
        focus to an element with the SAME id after a swap, and the id it is
        looking for is the button that just vanished. Kept in the document and
        marked aria-disabled instead, it stays focusable, is announced as
        unavailable, and does nothing when pressed -- it carries no hx-get."""
        first = self._get(self._stats(imports=60))
        self.assertIn('id="activity-pager-imports-prev"', first)
        self.assertIn('id="activity-pager-imports-next"', first)
        self.assertEqual(first.count('aria-disabled="true"'), 1)  # Prev only

        last = self._get(self._stats(imports=60), "?imports_page=3")
        self.assertIn('id="activity-pager-imports-prev"', last)
        self.assertIn('id="activity-pager-imports-next"', last)
        self.assertEqual(last.count('aria-disabled="true"'), 1)   # Next only

    def test_a_middle_page_has_two_live_buttons(self):
        middle = self._get(self._stats(imports=60), "?imports_page=2")
        self.assertNotIn('aria-disabled="true"', middle)

    def test_an_inert_end_button_cannot_be_clicked_into_a_request(self):
        # No hx-get on the disabled end, so a click (or an Enter on the focus
        # htmx just restored to it) is genuinely a no-op rather than a request
        # for a page that does not exist.
        first = self._get(self._stats(imports=60))
        pager = first.split('<nav class="pager"')[1].split("</nav>")[0]
        prev = pager.split('id="activity-pager-imports-prev"')[1].split(">")[0]
        self.assertNotIn("hx-get", prev)

    def test_paging_one_section_carries_the_others_pages(self):
        # Every link rebuilds the WHOLE container, so a link that omitted the
        # other two sections' pages would reset them to 1.
        text = self._get(self._stats(imports=60, failures=60),
                         "?imports_page=2&failures_page=2")
        self.assertIn("imports_page=3&amp;review_page=1&amp;failures_page=2",
                      text)
        self.assertIn("imports_page=2&amp;review_page=1&amp;failures_page=3",
                      text)

    def test_the_auto_poll_url_keeps_the_current_pages(self):
        text = self._get(self._stats(imports=60), "?imports_page=2")
        self.assertIn(
            'hx-get="/ui/partials/import-activity'
            '?imports_page=2&amp;review_page=1&amp;failures_page=1"', text)

    def test_the_live_review_queue_pages_too(self):
        review_dir = {"configured": True, "total": 60, "albums": [
            {"folder": f"Parked {i}", "files": 1, "audio_files": 1,
             "bytes": 1, "parked_at": f"2026-07-01T09:00:{i:02d}"}
            for i in range(60)]}
        text = self._get(self._stats(review_dir=review_dir),
                         "?review_page=2")
        self.assertIn("Parked 25", text)
        self.assertNotIn("Parked 24<", text)
        self.assertIn("26–50 of 60", text)

    def test_the_stats_history_review_list_pages_too(self):
        text = self._get(self._stats(review=60), "?review_page=2")
        self.assertIn("Review 25", text)
        self.assertIn("26–50 of 60", text)

    def test_a_review_queue_deeper_than_the_fetch_says_so(self):
        # review_dir.total is the real folder count; albums is capped at the
        # depth Seekr asked for. Paging the capped list while silently implying
        # it is the whole queue would misreport the backlog.
        review_dir = {"configured": True, "total": 900, "albums": [
            {"folder": f"Parked {i}", "files": 1, "audio_files": 1,
             "bytes": 1, "parked_at": f"2026-07-01T09:00:{i % 60:02d}"}
            for i in range(web._ACTIVITY_DEPTH)]}
        text = self._get(self._stats(review_dir=review_dir))
        self.assertIn("900", text)

    def test_a_malformed_payload_does_not_break_the_render(self):
        # _parse_json only guarantees the TOP level is a dict; every section
        # inside it is whatever answered the request, and a misrouted URL can
        # reach some other server entirely. The template used to shrug all of
        # this off as Jinja Undefined — paging it in Python must not turn a
        # junk body into a 500 on a read-only panel.
        junk = [
            {"review_dir": "not-a-dict"},
            {"review_dir": ["not", "a", "dict"]},
            {"imports": "a string"},
            {"failures": 7},
            {"review_dir": {"configured": True, "albums": "nope"}},
            {"review_dir": {"configured": True, "total": "many", "albums": [
                {"folder": "Parked", "files": 1, "audio_files": 1, "bytes": 1,
                 "parked_at": "2026-07-01T09:00:00"}]}},
        ]
        for extra in junk:
            with self.subTest(extra=extra):
                stats = {**self._stats(imports=2, failures=2), **extra}
                with patch.object(web.downloader, "stats",
                                  return_value=stats):
                    r = self.client.get("/ui/partials/import-activity",
                                        headers=_HEADERS)
                self.assertEqual(r.status_code, 200)

    def _two_stacks(self):
        """Register two download stacks and answer /api/stats per stack, so the
        route drives the REAL fleet merge rather than a hand-built pool."""
        self.db.upsert_worker("stack-a", base_url="http://a")
        self.db.upsert_worker("stack-b", base_url="http://b")

        def _stats(base_url, api_key, *, window=None, limit=None, **kw):
            tag = "a" if base_url == "http://a" else "b"
            when = "10" if tag == "a" else "11"
            return {
                "configured": True, "reachable": True, "ok": True,
                "exists": True, "totals": {},
                "imports": [{"artist": f"Import {tag}", "title": "T",
                             "year": 2020, "filetype": "flac", "bytes": 1,
                             "recorded_at": f"2026-06-25T{when}:00:00"}],
                "review": [],
                "failures": [{"artist": f"Failure {tag}", "title": "T",
                              "outcome": "no_match",
                              "recorded_at": f"2026-06-25T{when}:00:00"}],
                "review_dir": {"configured": True, "total": 450, "albums": [
                    {"folder": f"Parked on {tag}", "files": 1,
                     "audio_files": 1, "bytes": 1,
                     "parked_at": f"2026-07-01T{when}:00:00"}]},
            }
        return _stats

    def test_a_fleet_names_the_stack_each_row_came_from(self):
        # fleet.stats tags every merged row with its worker, and until now
        # nothing rendered it. On the review queue especially the tag IS the
        # instruction: the remedy is `beet import` on one named box.
        with patch.object(web.downloader, "stats", self._two_stacks()):
            r = self.client.get("/ui/partials/import-activity",
                                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            len(re.findall(r'id="activity-sort-\w+-worker"', r.text)), 3)
        self.assertIn("stack-a", r.text)
        self.assertIn("stack-b", r.text)

    def test_both_stacks_review_folders_reach_the_page(self):
        # The gap this closes: the queue used to come from one representative
        # stack, so a backlog piling up on the other was invisible.
        with patch.object(web.downloader, "stats", self._two_stacks()):
            r = self.client.get("/ui/partials/import-activity",
                                headers=_HEADERS)
        self.assertIn("Parked on a", r.text)
        self.assertIn("Parked on b", r.text)
        # The backlog line reports the FLEET's queue: 450 parked on each stack,
        # of which two folders were listed.
        self.assertIn("900 parked in total", r.text)
        self.assertIn("the newest 2 are listed here", r.text)

    def test_a_single_stack_gets_no_stack_column(self):
        # One stack means the answer is always the same one, and a column of
        # identical values is noise. Zero registered stacks is the legacy
        # single-SOULARR_URL deployment, where rows carry no worker at all.
        for registered in (0, 1):
            with self.subTest(registered=registered):
                if registered:
                    self.db.upsert_worker("only", base_url="http://a")
                text = self._get(self._stats(imports=2))
                self.assertNotIn("-worker\"", text)
                self.assertNotIn(">Stack<", text)

    # ── the 60s poll, while someone is reading back ──────────────────────

    def _deep_review(self, listed=60, total=900):
        return {"configured": True, "total": total, "albums": [
            {"folder": f"Parked {i:02d}", "files": 1, "audio_files": 1,
             "bytes": 1, "parked_at": f"2026-07-01T09:{i % 60:02d}:00"}
            for i in range(listed)]}

    def test_page_one_everywhere_keeps_the_poll_live(self):
        text = self._get(self._stats(imports=60))
        self.assertIn('hx-trigger="every 60s"', text)
        self.assertNotIn("Live updates paused", text)

    def test_reading_back_pauses_the_poll(self):
        # Offset paging over a list that grows underneath it: two imports
        # landing while you read page 3 shift every row down by two, so you
        # re-read a couple and two slip past unseen. Someone on page 1 wants
        # live data; someone on page 3 is reading history.
        text = self._get(self._stats(imports=60), "?imports_page=3")
        self.assertIn('hx-trigger="none"', text)
        self.assertNotIn('hx-trigger="every 60s"', text)
        self.assertIn("Live updates paused", text)

    def test_any_section_off_page_one_pauses_the_whole_panel(self):
        # The container is swapped as one, so the poll cannot be live for one
        # widget and paused for another.
        text = self._get(self._stats(imports=60, failures=60),
                         "?failures_page=2")
        self.assertIn('hx-trigger="none"', text)

    def test_the_pause_notice_offers_the_way_back_to_live(self):
        text = self._get(self._stats(imports=60), "?imports_page=3")
        # The bare partial URL IS the page-1 state, and resuming the poll is
        # what returning to it does.
        self.assertIn('hx-get="/ui/partials/import-activity"', text)

    def test_returning_to_page_one_resumes_the_poll(self):
        text = self._get(self._stats(imports=60), "?imports_page=1")
        self.assertIn('hx-trigger="every 60s"', text)

    # ── the two denominators on the review widget ────────────────────────

    def test_a_truncated_review_queue_labels_both_numbers(self):
        # "1-25 of 60" (rows fetched) sat next to "of 900" (folders parked)
        # with nothing saying they counted different things.
        text = self._get(self._stats(review_dir=self._deep_review()))
        self.assertIn("1–25 of 60 listed", text)
        self.assertIn("900 parked in total", text)
        self.assertIn("the newest 60 are listed here", text)

    def test_an_untruncated_queue_says_nothing_extra(self):
        text = self._get(self._stats(
            review_dir=self._deep_review(listed=60, total=60)))
        self.assertIn("1–25 of 60", text)
        self.assertNotIn("listed", text)
        self.assertNotIn("parked in total", text)

    # ── keyboard and screen-reader handling of the swap ──────────────────

    def test_a_pager_click_announces_the_new_page(self):
        text = self._get(self._stats(imports=60),
                         "?imports_page=2&announce=imports")
        self.assertIn('hx-swap-oob="true"', text)
        self.assertIn('role="status"', text)
        self.assertIn("Recently imported, page 2 of 3", text)

    def test_the_auto_poll_announces_nothing(self):
        # The container re-fetches every 60s. An announcement on that path
        # would read the page position aloud once a minute, forever.
        text = self._get(self._stats(imports=60), "?imports_page=2")
        self.assertNotIn('hx-swap-oob', text)
        # ...and the poll URL the swapped container carries must not ask for
        # one either, or the first poll after a click would announce again.
        self.assertNotIn("announce", text.split('hx-trigger')[0])

    def test_the_pager_links_ask_for_an_announcement(self):
        text = self._get(self._stats(imports=60, failures=60),
                         "?imports_page=2")
        self.assertIn("announce=imports", text)
        self.assertIn("announce=failures", text)

    def test_pager_buttons_carry_stable_ids_so_focus_survives_the_swap(self):
        # htmx restores focus after a swap to an element with the same id.
        # Without one, every Next click drops a keyboard user back to the top
        # of the document and paging twice in a row is impossible.
        text = self._get(self._stats(imports=60), "?imports_page=2")
        self.assertIn('id="activity-pager-imports-next"', text)
        self.assertIn('id="activity-pager-imports-prev"', text)

    def test_the_page_hosts_a_persistent_live_region(self):
        # The announcement is swapped out-of-band into a region that OUTLIVES
        # the container; a live region replaced along with its content does not
        # reliably announce anything.
        r = self.client.get("/ui/imports", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="activity-announce"', r.text)
        self.assertIn('aria-live="polite"', r.text)

    def test_the_fetch_asks_for_the_paging_depth(self):
        # 25 rows would leave nothing to page through.
        with patch.object(web.fleet, "stats",
                          return_value=self._stats()) as spy:
            self.client.get("/ui/partials/import-activity", headers=_HEADERS)
        self.assertEqual(spy.call_args.kwargs["limit"], web._ACTIVITY_DEPTH)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ImportActivitySortTest(_ImportActivityFixture):
    """Clicking a column header sorts that table. It sorts on the server,
    across every fetched row, and the order travels in the URL beside the page
    numbers -- for the same reason they do: the container replaces itself
    every 60s, and a browser-side sort would reorder only the 25 rows on
    screen."""

    def _rows(self, text, prefix):
        """The first-column values starting with `prefix`, in document order."""
        return re.findall(rf"<td>({prefix}[^<]*)</td>", text)

    def _imports(self, rows):
        return {**self._stats(), "imports": [
            {"title": "T", "filetype": "flac", "bytes": 1,
             "recorded_at": "2026-06-25T12:00:00", **row} for row in rows]}

    def _header(self, text, section, key):
        return re.search(rf'<th[^>]*>\s*<a id="activity-sort-{section}-{key}"'
                         rf'.*?</th>', text, re.S).group(0)

    # ── what the order is ────────────────────────────────────────────────

    def test_a_sort_spans_every_fetched_row_not_just_the_page(self):
        # Import 59 is on page 3 in arrival order; by year, descending, it is
        # the first row of page 1.
        stats = self._stats(imports=60)
        for i, row in enumerate(stats["imports"]):
            row["year"] = 1950 + i
        text = self._get(stats, "?imports_sort=year&imports_dir=desc")
        rows = self._rows(text, "Import ")
        self.assertEqual(rows[0], "Import 59")
        self.assertEqual(len(rows), self.PAGE)
        self.assertNotIn("Import 0", rows)

    def test_text_sorts_ignoring_case(self):
        text = self._get(self._imports([{"artist": "beta"},
                                        {"artist": "Alpha"},
                                        {"artist": "gamma"}]),
                         "?imports_sort=artist&imports_dir=asc")
        self.assertEqual(re.findall(r"<td>(Alpha|beta|gamma)</td>", text),
                         ["Alpha", "beta", "gamma"])

    def test_numbers_sort_as_numbers(self):
        # As text, 100 would land between 10 and 9.
        text = self._get(self._imports([
            {"artist": "Nine", "year": 9}, {"artist": "Hundred", "year": 100},
            {"artist": "Ten", "year": 10}]),
            "?imports_sort=year&imports_dir=asc")
        self.assertEqual(re.findall(r"<td>(Nine|Ten|Hundred)</td>", text),
                         ["Nine", "Ten", "Hundred"])

    def test_blanks_sort_last_in_either_direction(self):
        rows = [{"artist": "Blank", "year": None}, {"artist": "Old", "year": 1970},
                {"artist": "Empty", "year": ""}, {"artist": "New", "year": 2020}]
        for direction, expected in (("asc", ["Old", "New", "Blank", "Empty"]),
                                    ("desc", ["New", "Old", "Blank", "Empty"])):
            with self.subTest(direction=direction):
                text = self._get(self._imports(rows),
                                 f"?imports_sort=year&imports_dir={direction}")
                self.assertEqual(
                    re.findall(r"<td>(Blank|Old|Empty|New)</td>", text),
                    expected)

    def test_a_zero_shown_as_a_dash_sorts_with_the_blanks(self):
        # The table renders year 0 and size 0 as "—": sorting them ahead of
        # every real value would put a column of dashes first.
        rows = [{"artist": "Zero", "year": 0, "bytes": 0},
                {"artist": "Old", "year": 1970, "bytes": 5},
                {"artist": "New", "year": 2020, "bytes": 9}]
        for key in ("year", "bytes"):
            with self.subTest(key=key):
                text = self._get(self._imports(rows),
                                 f"?imports_sort={key}&imports_dir=asc")
                self.assertEqual(
                    re.findall(r"<td>(Zero|Old|New)</td>", text),
                    ["Old", "New", "Zero"])

    def test_no_sorting_by_a_stack_column_that_is_not_shown(self):
        # One stack: no Stack column, so ?imports_sort=worker is junk -- it
        # would order the table by something invisible, with no header marked.
        text = self._get(self._stats(imports=60),
                         "?imports_sort=worker&imports_dir=asc")
        self.assertEqual(self._rows(text, "Import ")[0], "Import 0")
        poll = re.search(r'<div id="import-activity"[^>]*>', text).group(0)
        self.assertNotIn("imports_sort", poll)

    def test_junk_falls_back_to_the_default_order(self):
        for junk in ("?imports_sort=bogus&imports_dir=asc",
                     "?imports_sort=artist&imports_dir=sideways",
                     "?imports_sort=artist",
                     "?imports_sort=__class__&imports_dir=desc"):
            with self.subTest(junk=junk):
                text = self._get(self._stats(imports=60), junk)
                self.assertEqual(self._rows(text, "Import ")[0], "Import 0")
                poll = re.search(r'<div id="import-activity"[^>]*>',
                                 text).group(0)
                self.assertNotIn("imports_sort", poll)

    def test_the_default_order_is_the_arrival_order(self):
        # Newest first, as the fleet merged it -- and asking for exactly that
        # writes nothing extra into the URL.
        text = self._get(self._stats(imports=60),
                         "?imports_sort=recorded_at&imports_dir=desc")
        self.assertEqual(self._rows(text, "Import ")[0], "Import 0")
        self.assertIn('hx-get="/ui/partials/import-activity'
                      '?imports_page=1&amp;review_page=1&amp;failures_page=1"',
                      text)

    def test_the_live_review_queue_sorts_by_its_own_columns(self):
        review_dir = {"configured": True, "total": 3, "albums": [
            {"folder": "Parked b", "files": 9, "audio_files": 1, "bytes": 1,
             "parked_at": "2026-07-01T09:00:00"},
            {"folder": "Parked a", "files": 100, "audio_files": 1, "bytes": 1,
             "parked_at": "2026-07-01T08:00:00"},
            {"folder": "Parked c", "files": 10, "audio_files": 1, "bytes": 1,
             "parked_at": "2026-07-01T07:00:00"}]}
        stats = self._stats(review_dir=review_dir)
        by_folder = self._get(stats, "?review_sort=folder&review_dir=asc")
        self.assertEqual(self._rows(by_folder, "Parked "),
                         ["Parked a", "Parked b", "Parked c"])
        by_files = self._get(stats, "?review_sort=files&review_dir=desc")
        self.assertEqual(self._rows(by_files, "Parked "),
                         ["Parked a", "Parked c", "Parked b"])

    def test_the_failures_sort_by_outcome(self):
        stats = self._stats(failures=2)
        stats["failures"][0]["outcome"] = "timed_out"
        stats["failures"][1]["outcome"] = "no_match"
        text = self._get(stats, "?failures_sort=outcome&failures_dir=asc")
        self.assertEqual(self._rows(text, "Failure "),
                         ["Failure 1", "Failure 0"])

    # ── the order survives everything that rebuilds the container ────────

    def test_the_auto_poll_keeps_the_order(self):
        text = self._get(self._stats(imports=60),
                         "?imports_sort=artist&imports_dir=asc")
        self.assertIn('hx-get="/ui/partials/import-activity'
                      '?imports_page=1&amp;review_page=1&amp;failures_page=1'
                      '&amp;imports_sort=artist&amp;imports_dir=asc"', text)

    def test_paging_carries_every_sections_order(self):
        text = self._get(self._stats(imports=60, failures=60),
                         "?imports_sort=artist&imports_dir=asc")
        for button in ("imports-next", "failures-next"):
            with self.subTest(button=button):
                tag = re.search(rf'id="activity-pager-{button}"[^>]*>',
                                text).group(0)
                self.assertIn("imports_sort=artist&amp;imports_dir=asc", tag)

    def test_back_to_the_latest_keeps_the_order(self):
        text = self._get(self._stats(imports=60),
                         "?imports_page=3&imports_sort=year&imports_dir=desc")
        self.assertIn('hx-get="/ui/partials/import-activity'
                      '?imports_sort=year&amp;imports_dir=desc"', text)

    def test_a_new_order_starts_that_table_at_page_one(self):
        # ...and leaves the other tables where they were.
        text = self._get(self._stats(imports=60, failures=60),
                         "?imports_page=2&failures_page=2")
        link = self._header(text, "imports", "artist")
        self.assertIn("imports_page=1&amp;review_page=1&amp;failures_page=2",
                      link)
        self.assertIn("imports_sort=artist&amp;imports_dir=asc", link)

    # ── the headers ──────────────────────────────────────────────────────

    def test_every_column_is_a_sort_link(self):
        text = self._get(self._stats(imports=2, review=2, failures=2))
        for section, keys in (
                ("imports", ("artist", "title", "year", "filetype", "bytes",
                             "recorded_at")),
                ("review", ("artist", "title", "year", "filetype", "bytes",
                            "recorded_at")),
                ("failures", ("artist", "title", "outcome", "recorded_at"))):
            for key in keys:
                with self.subTest(section=section, key=key):
                    link = self._header(text, section, key)
                    self.assertIn('hx-target="#import-activity"', link)
                    self.assertIn('hx-swap="outerHTML"', link)

    def test_the_default_order_marks_the_date_column(self):
        text = self._get(self._stats(imports=2))
        when = self._header(text, "imports", "recorded_at")
        self.assertIn('aria-sort="descending"', when)
        self.assertIn("▼", when)
        # One sorted column per table.
        table = text.split("Recently imported")[1].split("</thead>")[0]
        self.assertEqual(table.count("aria-sort="), 1)

    def test_clicking_the_sorted_column_flips_it(self):
        text = self._get(self._stats(imports=2))
        self.assertIn("imports_sort=recorded_at&amp;imports_dir=asc",
                      self._header(text, "imports", "recorded_at"))
        text = self._get(self._stats(imports=2),
                         "?imports_sort=artist&imports_dir=asc")
        artist = self._header(text, "imports", "artist")
        self.assertIn('aria-sort="ascending"', artist)
        self.assertIn("▲", artist)
        # Descending on artist is not the default, so it is written out.
        self.assertIn("imports_sort=artist&amp;imports_dir=desc", artist)

    def test_a_new_column_starts_ascending(self):
        text = self._get(self._stats(imports=2))
        self.assertIn("imports_sort=year&amp;imports_dir=asc",
                      self._header(text, "imports", "year"))

    def test_a_sort_click_announces_the_new_order(self):
        text = self._get(self._stats(imports=60),
                         "?imports_sort=artist&imports_dir=asc"
                         "&announce=imports-sort")
        self.assertIn('hx-swap-oob="true"', text)
        self.assertIn("Recently imported, sorted by Artist, ascending", text)
        self.assertIn("announce=imports-sort",
                      self._header(text, "imports", "title"))


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ConfirmDialogTest(_RouteFixture):
    """One confirmation language (#16): forms declare `data-confirm` and the
    shared #modal dialog in base.html handles it. No native confirm() remains,
    and no template needs the |tojson escaping workaround it forced."""

    # The same pattern the phase checkpoint greps the templates for.
    _NATIVE_CONFIRM = re.compile(r"on(?:submit|click)=[^>]*confirm\(")

    def assertNoNativeConfirm(self, html):
        hit = self._NATIVE_CONFIRM.search(html)
        self.assertIsNone(hit, f"inline confirm() handler still present: {hit}")

    def test_artist_delete_uses_data_confirm(self):
        # The quote case the |tojson workaround existed for. Autoescaping puts
        # the apostrophe in the attribute as an entity, so it cannot break it.
        aid = self._artist("Guns N' Roses")
        r = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("data-confirm=", r.text)
        self.assertIn("Guns N&#39; Roses", r.text)
        # base.html legitimately mentions confirm() in the dialog IIFE and
        # carries onsubmit="return false" on the search form, so pin exactly
        # what the checkpoint greps for: an inline handler calling confirm().
        self.assertNoNativeConfirm(r.text)

    def test_empty_artists_deletes_use_data_confirm(self):
        # An artist with a source id, no albums and no sync yet lands in the
        # re-syncable bucket, so its delete form renders.
        self._artist("Nobody", sid="99")
        r = self.client.get("/ui/empty-artists", headers=_HEADERS)
        self.assertNoNativeConfirm(r.text)
        self.assertIn("data-confirm=", r.text)

    def test_users_page_uses_data_confirm(self):
        # `&` is a legal username character, so the message text has to be
        # autoescaped inside the attribute — the property the old |tojson
        # workaround provided by hand.
        self.db.create_user(
            "ev&e", webauth.hash_password("evepass1234"), "user", "Eve",
        )
        r = self.client.get("/ui/users", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNoNativeConfirm(r.text)
        self.assertIn('data-confirm="Delete user ev&amp;e?', r.text)
        self.assertIn('data-confirm="Disable user ev&amp;e?', r.text)


# A summary carrying one refused name with two real candidates -- the shape
# _resolve_mb_anchor reports when it will not guess between namesakes.
_AMBIGUOUS_SUMMARY = {
    "tag": "punk", "requested": 1, "added": 0, "already_existing": 0,
    "no_mbid": 0, "ambiguous": 1, "failed": 0, "errors": [],
    "resync_existing": False, "added_names": [], "already_existing_names": [],
    "no_mbid_names": [], "ambiguous_names": ["Culture Shock"],
    "ambiguous_details": [{
        "name": "Culture Shock",
        "candidates": [
            {"mb_id": "punk-uuid", "name": "Culture Shock", "score": 100,
             "exact": True, "release_groups": 12,
             "disambiguation": "ex Subhumans, UK punk band"},
            {"mb_id": "dnb-uuid", "name": "Culture Shock", "score": 90,
             "exact": True, "release_groups": 9,
             "disambiguation": "Drum & Bass Producer"},
        ],
        "existing": [],
    }],
    "namesakes": 0, "namesake_details": [],
}


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class AmbiguousAddRouteTest(_RouteFixture):
    """One-click add of a candidate the importer refused to choose between."""

    FORM = {"csrf": "x", "mb_id": "dnb-uuid", "name": "Justice",
            "monitor_mode": "all", "want_scope": "popular",
            "popular_top_n": "7"}

    # Shaped as _import_artist_list really builds one: the bucket is
    # `already_existing`, and there is NO `added_ids` key (sync.py:3038).
    _SUMMARY = {"artist": "Justice", "requested": 1, "added": 1,
                "already_existing": 0, "no_mbid": 0, "ambiguous": 0,
                "failed": 0, "errors": [], "resync_existing": False,
                "added_names": ["Justice"], "already_existing_names": [],
                "no_mbid_names": [], "ambiguous_names": [],
                "ambiguous_details": [], "namesakes": 0,
                "namesake_details": []}

    def setUp(self):
        super().setUp()
        web._ambiguous_add_panel.state = {"summary": None, "error": None}

    def _post(self, **over):
        with patch.object(web, "_csrf_value_ok", lambda r, t: True):
            return self.client.post("/ui/imports/add-candidate",
                                    data={**self.FORM, **over},
                                    headers=_HEADERS)

    def _status(self):
        # Whitespace-normalised: the template wraps its sentences for
        # readability, so a raw assertIn on a phrase is really an assertion
        # about indentation.
        return re.sub(r"\s+", " ", self.client.get(
            "/ui/partials/ambiguous-add-status", headers=_HEADERS).text)

    def test_the_chosen_candidate_is_imported_as_itself(self):
        calls = []

        def _fake_import(sources, db, *, name, mb_id, **kw):
            calls.append((name, mb_id, kw))
            return dict(self._SUMMARY)

        with patch.object(web, "import_chosen_artist", _fake_import):
            r = self._post()
        self.assertEqual(r.status_code, 200)
        name, mb_id, kw = calls[0]
        # The operator's own choice, passed straight through: nothing here
        # re-resolves the ambiguous name.
        self.assertEqual((name, mb_id), ("Justice", "dnb-uuid"))
        self.assertEqual(kw["monitor_mode"], "all")
        self.assertEqual(kw["want_scope"], "popular")
        self.assertEqual(kw["popular_top_n"], 7)

    def test_a_bad_csrf_is_refused(self):
        with patch.object(web, "_csrf_value_ok", lambda r, t: False), \
             patch.object(web, "import_chosen_artist") as imp:
            r = self.client.post("/ui/imports/add-candidate",
                                 data=self.FORM, headers=_HEADERS)
        self.assertEqual(r.status_code, 403)
        imp.assert_not_called()

    def test_a_missing_mb_id_is_refused_without_importing(self):
        # assertNotEqual(500) would pass for almost any response, including
        # one that says nothing. The operator has to be told.
        with patch.object(web, "import_chosen_artist") as imp:
            r = self._post(mb_id="")
        imp.assert_not_called()
        self.assertEqual(r.status_code, 200)
        self.assertIn("Nothing to add", re.sub(r"\s+", " ", r.text))

    def test_an_unknown_want_scope_falls_back_to_none(self):
        # The form is operator-supplied. An unvalidated value reaching
        # _import_artist_list would be a want scope nothing recognises.
        calls = []

        def _fake_import(sources, db, *, name, mb_id, **kw):
            calls.append(kw)
            return dict(self._SUMMARY)

        with patch.object(web, "import_chosen_artist", _fake_import):
            self._post(want_scope="everything")
        self.assertEqual(calls[0]["want_scope"], "none")

    def test_the_operator_is_told_the_add_succeeded(self):
        # Rendered, not dict-level: Jinja resolves a missing key to blank, so
        # an assertion about the summary proves nothing about the page. This
        # branch has been burned by that twice.
        with patch.object(web, "import_chosen_artist",
                          return_value=dict(self._SUMMARY)):
            self._post()
        page = self._status()
        self.assertIn("Added Justice", page)
        self.assertIn("/ui?q=Justice", page)

    def test_an_artist_already_held_is_not_reported_as_a_failure(self):
        # The bucket is `already_existing`. Reading a key that does not
        # exist would send this down the "could not be added" branch and
        # tell the operator a successful no-op had failed.
        summary = {**self._SUMMARY, "added": 0, "added_names": [],
                   "already_existing": 1,
                   "already_existing_names": ["Justice"]}
        with patch.object(web, "import_chosen_artist",
                          return_value=summary):
            self._post()
        page = self._status()
        self.assertIn("already in your library", page)
        self.assertNotIn("could not be added", page)

    def test_a_real_panel_render_carries_a_usable_csrf_token(self):
        """The token has to survive _ctx AND the macro import.

        The panels import _import_result_row.html `with context`; without it
        the macro sees no `csrf` at all and Jinja renders the hidden field
        blank, so every Add button 403s with nothing on screen to say why.
        Neither the panel nor the macro is exercised by the route tests
        above, which supply the context by hand -- so this drives the real
        _ImportPanel through the real template chain.
        """
        from starlette.requests import Request as _Request

        panel = web._lastfm_panel
        saved = panel.state
        panel.state = {"tag": "punk", "summary": _AMBIGUOUS_SUMMARY,
                       "error": None, "monitor_mode": "all",
                       "want_scope": "popular", "popular_top_n": 7}
        try:
            req = _Request({
                "type": "http", "method": "GET", "path": "/ui/lastfm",
                "headers": [], "query_string": b"", "app": main.app,
                "router": main.app.router,
                "session": {"csrf": "real-token", "role": "admin",
                            "authed": True},
            })
            body = panel.poll_response(req, 0).body.decode()
        finally:
            panel.state = saved

        self.assertIn('name="csrf" value="real-token"', body)
        self.assertNotIn('name="csrf" value=""', body)
        # And the settings the panel recorded, not the route's defaults.
        self.assertIn('name="want_scope" value="popular"', body)
        self.assertIn('name="popular_top_n" value="7"', body)

    def test_a_second_add_while_one_runs_names_what_was_clicked(self):
        """The panel has one lock, so the second click is refused. What it
        must NOT do is narrate the FIRST add in the second candidate's place.

        With hx-target="this" the response replaces the button that was
        clicked. Rendering the running add's name there tells the operator
        their artist is being added when it never will be -- and takes away
        the button they would retry with. Both halves are the silent-failure
        mode this whole feature exists to remove.
        """
        panel = web._ambiguous_add_panel
        panel.state = {"name": "Culture Shock", "monitor_mode": "all",
                       "want_scope": "none", "popular_top_n": None,
                       "summary": None, "error": None}
        self.assertTrue(panel.lock.acquire(blocking=False))
        try:
            with patch.object(web, "import_chosen_artist") as imp:
                r = self._post(name="Nirvana", mb_id="sixties-uuid",
                               label="Nirvana (60s band from the UK)")
        finally:
            panel.lock.release()
        imp.assert_not_called()
        body = re.sub(r"\s+", " ", r.text)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Nirvana", body)
        # The other add's artist must not appear where Nirvana was clicked.
        self.assertNotIn("Culture Shock", body)
        # The button survives, so the operator can retry.
        self.assertIn('name="mb_id" value="sixties-uuid"', body)
        self.assertIn("<button", body)
        # And it must never poll: a polling element here would later render
        # the OTHER add's outcome in this candidate's place.
        self.assertNotIn("hx-trigger", body)

    def test_the_genre_setting_travels_with_the_add(self):
        # Four ListenBrainz importers can fetch genres. Without this, a
        # one-click add from such an import lands an artist with no genres
        # while every peer from the same run has them.
        calls = []

        def _fake_import(sources, db, *, name, mb_id, **kw):
            calls.append(kw)
            return dict(self._SUMMARY)

        with patch.object(web, "import_chosen_artist", _fake_import):
            self._post(fetch_genres="1")
        self.assertIs(calls[0]["fetch_genres"], True)

    def test_the_genre_setting_defaults_off(self):
        calls = []

        def _fake_import(sources, db, *, name, mb_id, **kw):
            calls.append(kw)
            return dict(self._SUMMARY)

        with patch.object(web, "import_chosen_artist", _fake_import):
            self._post(fetch_genres="")
        self.assertIs(calls[0]["fetch_genres"], False)

    def test_dismiss_removes_the_row_and_changes_nothing(self):
        # View-only: it must not touch the library, and it must not pretend
        # a decision was recorded -- the artist is simply still not added.
        with patch.object(web, "_csrf_value_ok", lambda r, t: True), \
             patch.object(web, "import_chosen_artist") as imp:
            r = self.client.post("/ui/imports/dismiss-candidate",
                                 data={"csrf": "x"}, headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.strip(), "")
        imp.assert_not_called()

    def test_dismiss_refuses_a_bad_csrf(self):
        # It changes nothing, but it is still a POST: leaving it unguarded
        # would be one route in the set that any other origin may drive.
        with patch.object(web, "_csrf_value_ok", lambda r, t: False):
            r = self.client.post("/ui/imports/dismiss-candidate",
                                 data={"csrf": "x"}, headers=_HEADERS)
        self.assertEqual(r.status_code, 403)

    def test_a_failed_add_says_so(self):
        summary = {**self._SUMMARY, "added": 0, "added_names": [],
                   "failed": 1}
        with patch.object(web, "import_chosen_artist",
                          return_value=summary):
            self._post()
        self.assertIn("could not be added", self._status())


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class SpotifyImportRouteTest(_RouteFixture):
    """POST /ui/spotify mirrors the Last.fm importer shell: background task,
    module-global lock/state, polled status partial. import_spotify_playlist
    itself is patched — its orchestration is covered in test_spotify_import."""

    _PID = "37i9dQZF1DXcBWIGoYBM5M"
    _SUMMARY = {
        "playlist": "Test Mix", "requested": 2, "added": 1,
        "already_existing": 1, "no_mbid": 0, "failed": 0, "errors": [],
        "resync_existing": False, "added_names": ["A"],
        "already_existing_names": ["B"], "no_mbid_names": [],
        "mode": "artists", "playlist_id": _PID, "playlist_name": "Test Mix",
        "total_tracks": 12, "truncated": False, "unique_artists": 2,
        "want_scope": "none",
    }

    def setUp(self):
        super().setUp()
        # Job state lives on the panel (web.py); reset between tests.
        web._spotify_panel.state = {
            "playlist": None, "summary": None, "error": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_page_renders(self):
        r = self.client.get("/ui/spotify", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("playlist", r.text)

    def test_start_runs_import_and_status_shows_result(self):
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          return_value=self._SUMMARY) as imp:
            r = self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": f"https://open.spotify.com/playlist/{self._PID}",
                      "mode": "artists"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Importing", r.text)
        imp.assert_called_once()
        # The URL was reduced to the bare playlist id before the run.
        self.assertEqual(imp.call_args.args[2], self._PID)
        self.assertEqual(imp.call_args.kwargs["mode"], "artists")
        self.assertFalse(web._spotify_import_lock.locked())
        r2 = self.client.get("/ui/partials/spotify-status", headers=_HEADERS)
        self.assertIn("Test Mix", r2.text)
        self.assertNotIn("Importing", r2.text)

    def test_poll_204s_until_the_counter_moves(self):
        """The 204 exists so htmx skips the swap and the page's aria-live
        wrapper isn't re-announced every 2s. A progress counter must not
        cost that: a 3-hour import would announce thousands of times. So the
        client sends the count it last rendered and the panel answers 204
        until the number actually changes."""
        web._spotify_panel.state = {
            "playlist": self._PID, "summary": None, "error": None,
            "progress": {"done": 7, "total": 40},
        }
        with web._spotify_import_lock:
            same = self.client.get(
                "/ui/partials/spotify-status?poll=1&seen=7", headers=_HEADERS)
            moved = self.client.get(
                "/ui/partials/spotify-status?poll=1&seen=6", headers=_HEADERS)
        self.assertEqual(same.status_code, 204)
        self.assertEqual(moved.status_code, 200)
        self.assertIn("7 of 40", moved.text)

    def test_poll_204s_while_the_importer_has_reported_nothing_yet(self):
        """The pre-phase (playlist scrape) reports no count at all. That must
        keep the old behaviour exactly — 204, no swap — rather than render on
        every tick because there is no number to compare."""
        web._spotify_panel.state = {
            "playlist": self._PID, "summary": None, "error": None,
        }
        with web._spotify_import_lock:
            r = self.client.get(
                "/ui/partials/spotify-status?poll=1", headers=_HEADERS)
        self.assertEqual(r.status_code, 204)

    def test_a_running_import_publishes_its_progress(self):
        """End to end: the callback the panel hands the importer is what puts
        the count where the poll can read it.

        Sampled from inside the job, because that is the only moment it is
        true — the finishing run replaces the state with its summary, so a
        stale count can never sit beside a finished result."""
        during = {}

        def _fake_import(*a, progress=None, **kw):
            progress(3, 10)
            during.update(web._spotify_panel.state)
            return self._SUMMARY

        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          side_effect=_fake_import):
            self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": self._PID, "mode": "artists"},
            )
        # `label` is the third key every panel's progress dict carries. The
        # importers pass two arguments and so leave it None; only the Fill
        # discographies sweep names the artist it is on.
        self.assertEqual(during.get("progress"),
                         {"done": 3, "total": 10, "label": None})
        self.assertNotIn("progress", web._spotify_panel.state)

    def test_a_form_error_survives_the_counters_swaps(self):
        """A rejected submit mid-run shows its error in the running panel,
        and the panel documents that it stays visible for the rest of the
        run. Before the counter that was free — the poll always 204'd, so
        nothing could overwrite it. Now the panel swaps whenever the count
        moves, so the message has to outlive the swap or it vanishes in 2s."""
        web._spotify_panel.state = {
            "playlist": self._PID, "summary": None, "error": None,
            "progress": {"done": 7, "total": 40},
        }
        with web._spotify_import_lock, self._no_csrf():
            bad = self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": "https://example.com/nope"},
            )
            moved = self.client.get(
                "/ui/partials/spotify-status?poll=1&seen=6", headers=_HEADERS)
        self.assertIn("look like a Spotify playlist", bad.text)
        self.assertIn("look like a Spotify playlist", moved.text)

    def test_bad_playlist_url_starts_nothing(self):
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist") as imp:
            r = self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": "https://example.com/nope"},
            )
        imp.assert_not_called()
        self.assertIn("look like a Spotify playlist", r.text)
        self.assertFalse(web._spotify_import_lock.locked())

    def test_tracks_mode_forces_monitor_all_and_passes_flags(self):
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": self._PID, "mode": "tracks",
                      "monitor_mode": "selected", "want_scope": "all"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["mode"], "tracks")
        self.assertEqual(kw["monitor_mode"], "all")
        # The posted scope rides through; sync ignores it in tracks mode.
        self.assertEqual(kw["want_scope"], "all")

    def test_want_scope_defaults_to_none(self):
        # Matches the old unchecked mark_wanted checkbox: a post without the
        # field must not start wanting discographies.
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": self._PID, "mode": "artists"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["want_scope"], "none")
        self.assertIsNone(kw["popular_top_n"])

    def test_popular_scope_and_top_n_forwarded(self):
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": self._PID, "mode": "artists",
                      "want_scope": "popular", "popular_top_n": "7"},
            )
        kw = imp.call_args.kwargs
        self.assertEqual(kw["want_scope"], "popular")
        self.assertEqual(kw["popular_top_n"], 7)

    def test_unknown_mode_falls_back_to_artists(self):
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          return_value=self._SUMMARY) as imp:
            self.client.post(
                "/ui/spotify", headers=_HEADERS,
                data={"playlist": self._PID, "mode": "everything"},
            )
        self.assertEqual(imp.call_args.kwargs["mode"], "artists")

    def test_post_while_running_does_not_start_second_import(self):
        lock = web._spotify_import_lock
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self._no_csrf(), \
                 patch.object(web, "import_spotify_playlist") as imp:
                r = self.client.post(
                    "/ui/spotify", headers=_HEADERS,
                    data={"playlist": self._PID},
                )
            imp.assert_not_called()
            self.assertIn("Importing", r.text)
        finally:
            lock.release()

    def test_poll_mid_run_returns_204(self):
        lock = web._spotify_import_lock
        self.assertTrue(lock.acquire(blocking=False))
        try:
            r = self.client.get(
                "/ui/partials/spotify-status?poll=1", headers=_HEADERS,
            )
            self.assertEqual(r.status_code, 204)
        finally:
            lock.release()

    def test_scrape_failure_reports_specific_error_and_releases_lock(self):
        from sources.spotify_scrape import SpotifyScrapeError

        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          side_effect=SpotifyScrapeError("it may be private")):
            self.client.post(
                "/ui/spotify", headers=_HEADERS, data={"playlist": self._PID},
            )
        self.assertFalse(web._spotify_import_lock.locked())
        r = self.client.get("/ui/partials/spotify-status", headers=_HEADERS)
        self.assertIn("Couldn&#39;t read the playlist", r.text)
        self.assertIn("it may be private", r.text)

    def test_generic_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "import_spotify_playlist",
                          side_effect=RuntimeError("boom")):
            self.client.post(
                "/ui/spotify", headers=_HEADERS, data={"playlist": self._PID},
            )
        self.assertFalse(web._spotify_import_lock.locked())
        r = self.client.get("/ui/partials/spotify-status", headers=_HEADERS)
        self.assertIn("Import failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class AddArtistRouteTest(_RouteFixture):
    """POST /ui/add runs add_and_sync_artist as a background task (the
    initial sync can take minutes on a prolific artist) and parks the
    outcome in web._add_state for the status partial. sync.sync_artist is
    patched so the real dedup/add/rollback runs without source calls."""

    def setUp(self):
        super().setUp()
        web._add_state = {"name": None, "result": None, "error": None}

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def _post(self, **data):
        base = {"source": "discogs", "source_artist_id": "5", "name": "New", "csrf": "x"}
        base.update(data)
        return self.client.post("/ui/add", headers=_HEADERS, data=base)

    def test_add_creates_and_reports(self):
        with self._no_csrf(), patch("sync.sync_artist"):
            r = self._post()
        self.assertEqual(r.status_code, 200)
        # Response was rendered before the task ran -> "running" panel.
        self.assertIn("Adding New", r.text)
        self.assertIsNotNone(self.db.find_artist_by_any_cross_ref(discogs_id=5))
        self.assertFalse(web._add_lock.locked())
        r2 = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("Added", r2.text)
        self.assertIn("View artist", r2.text)

    def test_add_passes_monitor_mode(self):
        with self._no_csrf(), patch("sync.sync_artist"):
            self._post(monitor_mode="none")
        artist = self.db.find_artist_by_any_cross_ref(discogs_id=5)
        self.assertEqual(artist["monitor_mode"], "none")

    # sync_artist normally fills the discography; this stand-in drops a single
    # monitored, unowned release in so set_wanted_for_artist has something to
    # flip, and returns a report shaped like the real one.
    @staticmethod
    def _fake_sync(sources, db, artist_id, **kw):
        db.upsert_albums(artist_id, [{
            "title": "Rec", "year": 2020, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        return SimpleNamespace(albums_synced=1, tracks_fetched=0)

    def test_add_to_wanted_marks_discography(self):
        with self._no_csrf(), patch("sync.sync_artist", side_effect=self._fake_sync):
            self._post(want_scope="all")
        artist = self.db.find_artist_by_any_cross_ref(discogs_id=5)
        wanted = self.db.get_wanted_artists()
        self.assertTrue(any(w["id"] == artist["id"] for w in wanted))
        r = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("added to Wanted", r.text)

    def test_add_with_scope_none_leaves_unwanted(self):
        with self._no_csrf(), patch("sync.sync_artist", side_effect=self._fake_sync):
            self._post(want_scope="none")
        artist = self.db.find_artist_by_any_cross_ref(discogs_id=5)
        self.assertIsNotNone(artist, "the add never ran")
        wanted = self.db.get_wanted_artists()
        self.assertFalse(any(w["id"] == artist["id"] for w in wanted))

    def test_add_popular_scope_runs_popular_path(self):
        stats = {"tracks_matched": 2, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 2, "unmatched": [], "top_tracks_found": 5,
                 "popularity_source": "lastfm"}
        with self._no_csrf(), \
             patch("sync.sync_artist", side_effect=self._fake_sync), \
             patch.object(web, "want_popular_for_artist",
                          return_value=stats) as popular:
            self._post(want_scope="popular", popular_top_n="5")
        popular.assert_called_once()
        self.assertEqual(popular.call_args.kwargs["top_n"], 5)
        r = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("2 popular albums added to Wanted", r.text)

    def test_add_popular_no_data_reports_nothing_marked(self):
        stats = {"tracks_matched": 0, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 0, "unmatched": [], "top_tracks_found": 0,
                 "popularity_source": None}
        with self._no_csrf(), \
             patch("sync.sync_artist", side_effect=self._fake_sync), \
             patch.object(web, "want_popular_for_artist", return_value=stats):
            self._post(want_scope="popular")
        r = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("no popularity data found", r.text)
        # Nothing landed on the Wanted page.
        artist = self.db.find_artist_by_any_cross_ref(discogs_id=5)
        wanted = self.db.get_wanted_artists()
        self.assertFalse(any(w["id"] == artist["id"] for w in wanted))

    def test_add_invalid_scope_pinned_to_none(self):
        with self._no_csrf(), \
             patch("sync.sync_artist", side_effect=self._fake_sync), \
             patch.object(web, "want_popular_for_artist") as popular:
            self._post(want_scope="everything")
        popular.assert_not_called()
        artist = self.db.find_artist_by_any_cross_ref(discogs_id=5)
        self.assertIsNotNone(artist, "the add never ran")
        wanted = self.db.get_wanted_artists()
        self.assertFalse(any(w["id"] == artist["id"] for w in wanted))

    def test_add_popular_top_n_out_of_range_becomes_default(self):
        stats = {"tracks_matched": 0, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 0, "unmatched": [], "top_tracks_found": 1,
                 "popularity_source": "lastfm"}
        with self._no_csrf(), \
             patch("sync.sync_artist", side_effect=self._fake_sync), \
             patch.object(web, "want_popular_for_artist",
                          return_value=stats) as popular:
            self._post(want_scope="popular", popular_top_n="500")
        # Out-of-range N -> None -> sync resolves the setting default.
        self.assertIsNone(popular.call_args.kwargs["top_n"])

    def test_add_existing_links_to_record(self):
        aid = self._artist("Existing", discogs_id=5)
        with self._no_csrf(), patch("sync.sync_artist") as syn:
            self._post(name="Existing")
        syn.assert_not_called()  # already known -> no re-sync
        r = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("already in your library", r.text)
        self.assertIn(f"/ui/artists/{aid}", r.text)

    def test_readd_existing_with_wanted_remarks(self):
        # Re-adding a known artist with scope "all" is the way to (re-)want
        # them: no re-sync runs, but the discography lands on Wanted. The
        # existing album has no tracks yet, so the track-fetch hook fires.
        aid = self._artist("Existing", discogs_id=5)
        self.db.upsert_albums(aid, [{
            "title": "Rec", "year": 2020, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        with self._no_csrf(), patch("sync.sync_artist") as syn, \
                patch.object(web, "fetch_tracks_only_for_artist") as fetch:
            self._post(name="Existing", want_scope="all")
        syn.assert_not_called()  # already known -> no re-sync
        fetch.assert_called_once()  # untracked album -> tracks fetched first
        wanted = self.db.get_wanted_artists()
        self.assertTrue(any(w["id"] == aid for w in wanted))
        r = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("already in your library", r.text)
        self.assertIn("added to Wanted", r.text)

    def test_poll_mid_run_returns_204(self):
        self.assertTrue(web._add_lock.acquire(blocking=False))
        try:
            r = self.client.get(
                "/ui/partials/add-status?poll=1", headers=_HEADERS,
            )
            self.assertEqual(r.status_code, 204)
        finally:
            web._add_lock.release()

    def test_post_while_running_does_not_start_second_add(self):
        self.assertTrue(web._add_lock.acquire(blocking=False))
        try:
            with self._no_csrf(), \
                 patch.object(web, "add_and_sync_artist") as add:
                r = self._post()
            add.assert_not_called()
            self.assertIn("Adding", r.text)
        finally:
            web._add_lock.release()

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch("sync.sync_artist", side_effect=RuntimeError("boom")):
            self._post()
        self.assertFalse(web._add_lock.locked())
        # The failed initial sync rolled the artist back.
        self.assertIsNone(self.db.find_artist_by_any_cross_ref(discogs_id=5))
        r = self.client.get("/ui/partials/add-status", headers=_HEADERS)
        self.assertIn("failed", r.text)

    def test_add_musicbrainz_source(self):
        # A MUUID anchors on MB; source_artist_id stays a string and no int()
        # coercion happens. add_and_sync_artist is patched so no real sync runs.
        with self._no_csrf(), patch.object(web, "add_and_sync_artist") as add:
            add.return_value = {
                "status": "ok", "existed_by": None, "artist_id": 1,
                "albums_synced": 0, "tracks_fetched": 0,
            }
            r = self._post(source="musicbrainz", source_artist_id="abc-123")
        self.assertEqual(r.status_code, 200)
        _, kwargs = add.call_args
        self.assertEqual(kwargs["source"], "musicbrainz")
        self.assertEqual(kwargs["source_artist_id"], "abc-123")
        self.assertEqual(kwargs["mb_id"], "abc-123")
        self.assertIsNone(kwargs["discogs_id"])
        self.assertIsNone(kwargs["deezer_id"])
        self.assertFalse(web._add_lock.locked())

    def test_add_non_numeric_id_for_integer_source_does_not_leak_lock(self):
        # A non-numeric id for an integer-keyed source (discogs/deezer) must be
        # rejected at the HTTP boundary with the friendly panel, never a 500,
        # and crucially must not leave _add_lock held (which would wedge every
        # future add). add_and_sync_artist must never be reached.
        with self._no_csrf(), patch.object(web, "add_and_sync_artist") as add:
            r = self._post(source="discogs", source_artist_id="not-a-number")
        self.assertEqual(r.status_code, 200)
        add.assert_not_called()
        self.assertFalse(web._add_lock.locked())
        self.assertIn("Invalid artist selection", r.text)

    def test_add_unknown_source_rejected(self):
        with self._no_csrf(), patch.object(web, "add_and_sync_artist") as add:
            r = self._post(source="bandcamp", source_artist_id="5")
        add.assert_not_called()
        self.assertFalse(web._add_lock.locked())
        self.assertIn("Invalid artist selection", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ArtistSyncRouteTest(_RouteFixture):
    """POST /ui/artists/{id}/sync runs sync_artist as a background task
    (lastfm pattern: lock marks running, module-global state holds the
    outcome) and the status partial reports it; mid-run polls get 204."""

    def setUp(self):
        super().setUp()
        web._artist_sync_state = {
            "artist_id": None, "name": None, "report": None, "error": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    @staticmethod
    def _report(albums=3, tracks=2, errors=()):
        return SimpleNamespace(
            artist_name="Portishead", albums_synced=albums,
            tracks_fetched=tracks, errors=list(errors),
        )

    def test_start_runs_sync_and_status_shows_report(self):
        aid = self._artist("Portishead")
        with self._no_csrf(), \
             patch.object(web, "sync_artist",
                          return_value=self._report()) as syn:
            r = self.client.post(f"/ui/artists/{aid}/sync", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        # Response was rendered before the task ran -> "running" panel.
        self.assertIn("Syncing Portishead", r.text)
        syn.assert_called_once()
        self.assertFalse(web._artist_sync_lock.locked())
        r2 = self.client.get(
            f"/ui/artists/{aid}/sync-status", headers=_HEADERS,
        )
        self.assertIn("Synced 3 releases, 2 track listings", r2.text)

    def test_poll_mid_run_returns_204(self):
        aid = self._artist("A")
        self.assertTrue(web._artist_sync_lock.acquire(blocking=False))
        try:
            r = self.client.get(
                f"/ui/artists/{aid}/sync-status?poll=1", headers=_HEADERS,
            )
            self.assertEqual(r.status_code, 204)
        finally:
            web._artist_sync_lock.release()

    def test_post_while_running_does_not_start_second_sync(self):
        aid = self._artist("A")
        self.assertTrue(web._artist_sync_lock.acquire(blocking=False))
        try:
            with self._no_csrf(), patch.object(web, "sync_artist") as syn:
                r = self.client.post(
                    f"/ui/artists/{aid}/sync", headers=_HEADERS,
                )
            syn.assert_not_called()
            self.assertIn("Syncing", r.text)
        finally:
            web._artist_sync_lock.release()

    def test_completion_poll_refreshes_albums_oob(self):
        aid = self._artist("A")
        web._artist_sync_state = {
            "artist_id": aid, "name": "A",
            "report": self._report(albums=1, tracks=0), "error": None,
        }
        r = self.client.get(
            f"/ui/artists/{aid}/sync-status?poll=1", headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Synced 1 release", r.text)
        self.assertIn('hx-swap-oob', r.text)  # albums table refresh rides along

    def test_result_only_shown_on_its_own_artist_page(self):
        aid = self._artist("A", sid="1")
        other = self._artist("B", sid="2")
        web._artist_sync_state = {
            "artist_id": aid, "name": "A",
            "report": self._report(), "error": None,
        }
        r = self.client.get(
            f"/ui/artists/{other}/sync-status", headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Synced 3", r.text)
        # ...while its own page does show it.
        own = self.client.get(f"/ui/artists/{aid}/sync-status", headers=_HEADERS)
        self.assertIn("Synced 3", own.text)

    def test_failure_reports_error_and_releases_lock(self):
        aid = self._artist("A")
        with self._no_csrf(), \
             patch.object(web, "sync_artist",
                          side_effect=RuntimeError("boom")):
            self.client.post(f"/ui/artists/{aid}/sync", headers=_HEADERS)
        self.assertFalse(web._artist_sync_lock.locked())
        r = self.client.get(
            f"/ui/artists/{aid}/sync-status", headers=_HEADERS,
        )
        self.assertIn("Sync failed", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FullSyncRouteTest(_RouteFixture):
    """The /ui/sync/start options form and the last-run summary parked in
    app.state.full_sync_state (shared with POST /sync)."""

    def setUp(self):
        super().setUp()
        main.app.state.full_sync_state = {
            "summary": None, "error": None, "params": None,
        }

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_start_passes_options_and_records_summary(self):
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]) as syn:
            r = self.client.post(
                "/ui/sync/start", headers=_HEADERS,
                data={"skip": "24h", "prefix": "B*", "tracks": "all"},
            )
        self.assertEqual(r.status_code, 200)
        kw = syn.call_args.kwargs
        self.assertEqual(kw["name_prefix"], "B")
        self.assertEqual(kw["track_scope"], "all")
        self.assertEqual(kw["skip_synced_within"], timedelta(hours=24))
        # Outcome parked for the status partial: summary + echoed params.
        r2 = self.client.get("/ui/partials/sync-status", headers=_HEADERS)
        self.assertIn("Last sync", r2.text)
        self.assertIn("24h", r2.text)

    def test_start_defaults(self):
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]) as syn:
            self.client.post("/ui/sync/start", headers=_HEADERS)
        kw = syn.call_args.kwargs
        self.assertIsNone(kw["name_prefix"])
        self.assertEqual(kw["track_scope"], "missing")
        self.assertEqual(kw["skip_synced_within"], timedelta(days=7))

    def test_a_bare_integer_is_read_as_days(self):
        # What the form's number box sends. parse_duration rejects a bare
        # integer by design, so the handler has to mean days itself.
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]) as syn:
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": "90"},
            )
        self.assertEqual(
            syn.call_args.kwargs["skip_synced_within"], timedelta(days=90))

    def test_the_window_reaches_9999_days(self):
        # The point of the box: a window longer than the oldest stamp, so
        # only never-synced artists survive the filter.
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]) as syn:
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": "9999"},
            )
        self.assertEqual(
            syn.call_args.kwargs["skip_synced_within"], timedelta(days=9999))

    def test_an_unusable_window_starts_nothing(self):
        """Refuse, rather than fall back to the most expensive run there is.

        An unparseable value used to mean "no skip window" — every artist,
        ~15k of them. Behind a <select> that was unreachable; behind a text
        box it is one typo away, so it must not be the silent outcome.
        """
        for raw in ("-1", "10000", "abc", "7 days", "7d7"):
            with self.subTest(value=raw):
                with self._no_csrf(), \
                     patch.object(web, "sync_all_artists",
                                  return_value=[]) as syn:
                    r = self.client.post(
                        "/ui/sync/start", headers=_HEADERS,
                        data={"skip": raw},
                    )
                self.assertEqual(r.status_code, 200)
                syn.assert_not_called()
                self.assertIn("whole number of days", r.text)

    def test_a_refusal_does_not_erase_the_last_run(self):
        # The message is a response to THIS request, not an outcome. Parking
        # it in full_sync_state would overwrite the previous run's summary
        # and read as "the sync failed" when no sync ever started.
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]):
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": "7"},
            )
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]):
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": "nope"},
            )
        r = self.client.get("/ui/partials/sync-status", headers=_HEADERS)
        self.assertIn("Last sync", r.text)
        self.assertNotIn("Full sync failed", r.text)

    def test_zero_syncs_every_artist(self):
        # Zero days = skip nothing. It carries "sync everyone" because BLANK
        # cannot: see the test below.
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]) as syn:
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": "0"},
            )
        self.assertIsNone(syn.call_args.kwargs["skip_synced_within"])

    def test_a_blank_field_cannot_mean_anything_but_the_default(self):
        """MEASURED platform behaviour, pinned so nobody "fixes" it back.

        FastAPI substitutes a Form default for an EMPTY-STRING field, and no
        declaration distinguishes blank from absent (`Form("7d")` yields
        "7d" for both; `Form(None)` yields None for both). That is why the
        old <select>'s "Don't skip — sync everyone" option never worked: it
        posted `skip=` and the handler read the 7d default.

        So blank falls back to the documented default, which is also the
        safe direction — a cleared box must not launch the most expensive
        run there is. `0` is the way to ask for that explicitly.
        """
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]) as syn:
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": ""},
            )
        self.assertEqual(
            syn.call_args.kwargs["skip_synced_within"], timedelta(days=7))

    def test_the_form_says_how_to_sync_everyone(self):
        # The convention is only usable if the page states it.
        r = self.client.get("/ui/sync", headers=_HEADERS)
        self.assertIn("0 = sync every artist", r.text)

    def test_the_echoed_window_keeps_the_api_spelling(self):
        # The panel and POST /sync's echo must not drift into two spellings
        # of one window ("7" here, "7d" there).
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists", return_value=[]):
            self.client.post(
                "/ui/sync/start", headers=_HEADERS, data={"skip": "7"},
            )
        r = self.client.get("/ui/partials/sync-status", headers=_HEADERS)
        self.assertIn("7d", r.text)

    def test_the_form_offers_a_bounded_number_box(self):
        r = self.client.get("/ui/sync", headers=_HEADERS)
        self.assertIn('name="skip"', r.text)
        self.assertIn('max="9999"', r.text)
        self.assertNotIn("<select name=\"skip\"", r.text)

    def test_status_poll_mid_run_returns_204(self):
        lock = main.app.state.full_sync_lock
        self.assertTrue(lock.acquire(blocking=False))
        try:
            r = self.client.get(
                "/ui/partials/sync-status?poll=1", headers=_HEADERS,
            )
            self.assertEqual(r.status_code, 204)
        finally:
            lock.release()

    def test_failure_reports_error_and_releases_lock(self):
        with self._no_csrf(), \
             patch.object(web, "sync_all_artists",
                          side_effect=RuntimeError("boom")):
            self.client.post("/ui/sync/start", headers=_HEADERS)
        self.assertFalse(main.app.state.full_sync_lock.locked())
        r = self.client.get("/ui/partials/sync-status", headers=_HEADERS)
        self.assertIn("Full sync failed", r.text)

    def test_api_sync_records_summary_too(self):
        with patch.object(main, "sync_all_artists", return_value=[]):
            r = self.client.post("/sync", headers=_HEADERS)
        self.assertEqual(r.json()["status"], "sync_started")
        r2 = self.client.get("/ui/partials/sync-status", headers=_HEADERS)
        self.assertIn("Last sync", r2.text)


class RelAgeFilterTest(unittest.TestCase):
    """The rel_age template filter behind the library's sync-age column."""

    def test_buckets(self):
        now = datetime.now(timezone.utc)
        def age(**kw):
            return web._rel_age((now - timedelta(**kw)).isoformat())
        self.assertEqual(web._rel_age(None), "never")
        self.assertEqual(age(hours=2), "today")
        self.assertEqual(age(days=3), "3d")
        self.assertEqual(age(days=21), "3w")
        self.assertEqual(age(days=400), "13mo")
        self.assertEqual(age(days=800), "2y")
        self.assertEqual(web._rel_age("garbage"), "")

    def test_naive_timestamps_treated_as_utc(self):
        naive = (datetime.now(timezone.utc) - timedelta(days=3)) \
            .replace(tzinfo=None).isoformat()
        self.assertEqual(web._rel_age(naive), "3d")


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class UiFeatureTest(_RouteFixture):
    """Un-want all, the wanted.txt export, hero source links, and the
    source-health probe panel."""

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def _wanted_album(self, artist="Apollo 440", title="Electro Glide"):
        aid = self._artist(artist)
        self.db.upsert_albums(aid, [{
            "title": title, "year": 1997, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.set_album_wanted(album_id, True)
        return aid, album_id

    def test_unwant_all_clears_marks(self):
        aid, album_id = self._wanted_album()
        with self._no_csrf():
            r = self.client.post(
                f"/ui/artists/{aid}/unwanted", headers=_HEADERS,
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_album(album_id)["wanted"], 0)

    def test_unwant_all_unknown_artist_404(self):
        with self._no_csrf():
            r = self.client.post("/ui/artists/999/unwanted", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)

    def test_wanted_export_txt(self):
        self._wanted_album()
        r = self.client.get("/ui/wanted.txt", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/plain", r.headers["content-type"])
        self.assertIn("attachment", r.headers["content-disposition"])
        self.assertIn("Apollo 440 — Electro Glide", r.text)

    def test_wanted_export_strips_disambiguation(self):
        self._wanted_album(artist="Dubstar (2)", title="Disgraceful")
        r = self.client.get("/ui/wanted.txt", headers=_HEADERS)
        self.assertIn("Dubstar — Disgraceful", r.text)

    def test_artist_page_links_matched_sources_only(self):
        aid = self._artist(
            "Linked", discogs_id=123,
            mb_id="b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d",
        )
        r = self.client.get(f"/ui/artists/{aid}", headers=_HEADERS)
        self.assertIn("discogs.com/artist/123", r.text)
        self.assertIn("musicbrainz.org/artist/b10bbbfc", r.text)
        self.assertNotIn("deezer.com/artist", r.text)  # no deezer match

    def test_source_health_renders_failures(self):
        # The fixture's fake sources lack .get entirely, so every probe
        # raises and the panel must say so rather than 500.
        r = self.client.get("/ui/partials/source-health", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        for name in ("Discogs", "MusicBrainz", "Deezer", "Last.fm"):
            self.assertIn(name, r.text)
        self.assertIn("failed", r.text)

    def test_source_health_renders_ok_with_latency(self):
        probes = (("Discogs", lambda s: {"id": 1}),)
        with patch.object(web, "_HEALTH_PROBES", probes):
            r = self.client.get(
                "/ui/partials/source-health", headers=_HEADERS,
            )
        self.assertIn("ok", r.text)
        self.assertIn("ms", r.text)
        self.assertNotIn("failed", r.text)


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


class SettingsAdminRecheckTest(unittest.TestCase):
    """Defense in depth: even if the middleware allowlist were bypassed, the
    settings handlers themselves refuse a non-admin session role — the same
    re-check contract the /ui/users handlers follow."""

    def test_handlers_refuse_non_admin_session_directly(self):
        import asyncio
        req = SimpleNamespace(session={"role": "user"})
        self.assertEqual(web.settings_page(req).status_code, 403)
        self.assertEqual(asyncio.run(web.settings_save(req)).status_code, 403)
        self.assertEqual(
            web.settings_reset(req, name="SEEKR_ART_CACHE").status_code, 403)
        self.assertEqual(
            web.settings_restart(req, background_tasks=None).status_code, 403)


class SettingsPageTest(_RouteFixture):
    def test_settings_page_lists_catalog_variables(self):
        r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        for name in ("DISCOGS_TOKEN", "PROXY_URL", "HTTP_READ_TIMEOUT"):
            self.assertIn(name, r.text)

    def test_secret_value_is_never_rendered(self):
        token = "supersecrettoken-abc123"
        with patch.dict(os.environ, {"DISCOGS_TOKEN": token}):
            r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(token, r.text)
        # The page still acknowledges the secret exists, via its length.
        self.assertIn(f"set · {len(token)} chars", r.text)

    def test_plain_value_is_rendered(self):
        with patch.dict(os.environ, {"SOURCE_PRIORITY": "deezer,discogs"}):
            r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertIn("deezer,discogs", r.text)

    def test_proxy_url_password_is_redacted(self):
        url = "http://lane:hunter2@10.0.0.1:3128"
        with patch.dict(os.environ, {"PROXY_URL": url}):
            r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertNotIn("hunter2", r.text)
        self.assertIn("10.0.0.1:3128", r.text)

    def test_unset_required_var_flagged_missing(self):
        # Neutralise any real .env beside web.py so the fallback can't
        # supply the token this test needs absent.
        with patch.dict(os.environ, {"DISCOGS_TOKEN": ""}), \
                patch.object(web, "_env_file_values", return_value={}):
            r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertIn("env-missing", r.text)

    # ---- editable settings -------------------------------------------

    def _no_csrf(self):
        return patch.object(web, "_csrf_header_ok", lambda request: True)

    def test_save_round_trip_stores_override(self):
        with self._no_csrf():
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Genre aggregation",
                "SEEKR_GENRE_MAX_PER_ARTIST": "3",
            })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            self.db.get_setting("config.SEEKR_GENRE_MAX_PER_ARTIST"), "3",
        )
        # The re-rendered section shows the value with custom provenance.
        self.assertIn("custom", r.text)
        self.assertIn("Saved.", r.text)

    def test_save_validation_error_writes_nothing(self):
        # validate-all-before-write: the invalid share value must also keep
        # the valid sibling field from being stored.
        with self._no_csrf():
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Genre aggregation",
                "SEEKR_GENRE_MIN_SHARE": "1.5",
                "SEEKR_GENRE_MAX_PER_ARTIST": "3",
            })
        self.assertEqual(r.status_code, 200)
        self.assertIn("must be at most 1", r.text)
        self.assertIsNone(self.db.get_setting("config.SEEKR_GENRE_MIN_SHARE"))
        self.assertIsNone(
            self.db.get_setting("config.SEEKR_GENRE_MAX_PER_ARTIST"),
        )

    def test_save_blank_deletes_override(self):
        self.db.set_setting("config.SEEKR_GENRE_MAX_PER_ARTIST", "3")
        with self._no_csrf():
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Genre aggregation",
                "SEEKR_GENRE_MAX_PER_ARTIST": "",
            })
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(
            self.db.get_setting("config.SEEKR_GENRE_MAX_PER_ARTIST"),
        )

    def test_save_requires_csrf(self):
        r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
            "section": "Genre aggregation",
            "SEEKR_GENRE_MAX_PER_ARTIST": "3",
        })
        self.assertEqual(r.status_code, 200)
        self.assertIn("Session expired", r.text)
        self.assertIsNone(
            self.db.get_setting("config.SEEKR_GENRE_MAX_PER_ARTIST"),
        )

    def test_save_unknown_section_400(self):
        with self._no_csrf():
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "No such section",
            })
        self.assertEqual(r.status_code, 400)

    def test_saving_a_rate_floor_repaces_a_real_registry_end_to_end(self):
        """The whole path, with no mock in the middle.

        Every other test here asserts against a MagicMock on one side and a
        swallowed exception on the other, which would pass even if
        set_rate_floor never reached a lane. This one POSTs the form and
        reads the actual limiters afterwards.
        """
        env = {
            "DISCOGS_TOKEN": "", "MB_TOKEN": "", "DEEZER_TOKEN": "",
            "PROXY_URL": "", "RATE_LIMIT_PROFILE": "default",
            "MUSICBRAINZ_API_BASE": "", "RATE_FLOOR_DEEZER": "",
        }
        with patch.dict(os.environ, env, clear=False):
            registry = sync.build_sources_from_env({})
        self.addCleanup(registry.close)
        main.app.state.sources = registry

        lanes = registry.deezer._pool.lanes
        self.assertEqual({lane.limiter.min_sleep for lane in lanes}, {0.2})

        with self._no_csrf(), patch.dict(os.environ, env, clear=False):
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Source rate limits",
                "RATE_FLOOR_DEEZER": "0.3",
            })
        self.assertEqual(r.status_code, 200)
        self.assertEqual({lane.limiter.min_sleep for lane in lanes}, {0.3})

        # And clearing it puts the compiled-in floor back on the live lanes.
        with self._no_csrf(), patch.dict(os.environ, env, clear=False):
            r = self.client.post("/ui/settings/reset", headers=_HEADERS, data={
                "name": "RATE_FLOOR_DEEZER",
            })
        self.assertEqual(r.status_code, 200)
        self.assertEqual({lane.limiter.min_sleep for lane in lanes}, {0.2})

    def test_saving_a_rate_floor_pushes_it_to_the_live_registry(self):
        spy = MagicMock()
        main.app.state.sources = spy
        with self._no_csrf():
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Source rate limits",
                "RATE_FLOOR_DEEZER": "0.3",
            })
        self.assertEqual(r.status_code, 200)
        spy.apply_rate_floors.assert_called_once()
        self.assertEqual(
            spy.apply_rate_floors.call_args.args[0]["deezer"], 0.3,
        )

    def test_resetting_a_rate_floor_pushes_the_cleared_value(self):
        # Reverting has to reach the registry too, or the page reports a
        # revert the running process never performed.
        self.db.set_setting("config.RATE_FLOOR_DEEZER", "0.3")
        spy = MagicMock()
        main.app.state.sources = spy
        with self._no_csrf():
            r = self.client.post("/ui/settings/reset", headers=_HEADERS, data={
                "name": "RATE_FLOOR_DEEZER",
            })
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(spy.apply_rate_floors.call_args.args[0]["deezer"])

    def test_the_push_is_not_gated_on_which_section_was_saved(self):
        # Deliberately unconditional. Gating on the section TITLE would couple
        # the live push to a display string and stop working silently the day
        # the section is renamed or a floor is moved into another one.
        spy = MagicMock()
        main.app.state.sources = spy
        with self._no_csrf():
            self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Genre aggregation",
                "SEEKR_GENRE_MAX_PER_ARTIST": "3",
            })
        spy.apply_rate_floors.assert_called_once()

    def test_a_failed_push_does_not_fail_the_save(self):
        spy = MagicMock()
        spy.apply_rate_floors.side_effect = RuntimeError("boom")
        main.app.state.sources = spy
        with self._no_csrf():
            r = self.client.post("/ui/settings/save", headers=_HEADERS, data={
                "section": "Source rate limits",
                "RATE_FLOOR_DEEZER": "0.3",
            })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_setting("config.RATE_FLOOR_DEEZER"), "0.3")

    def test_reset_deletes_override(self):
        self.db.set_setting("config.PROXY_IP_COUNT", "9")
        with self._no_csrf():
            r = self.client.post("/ui/settings/reset", headers=_HEADERS, data={
                "name": "PROXY_IP_COUNT",
            })
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(self.db.get_setting("config.PROXY_IP_COUNT"))

    def test_reset_rejects_sensitive_key(self):
        with self._no_csrf():
            r = self.client.post("/ui/settings/reset", headers=_HEADERS, data={
                "name": "DISCOGS_TOKEN",
            })
        self.assertEqual(r.status_code, 400)

    def test_restart_key_override_shows_pending_chip(self):
        # The boot snapshot was taken at lifespan startup; an override that
        # changes a restart-required key's resolution flags the row.
        self.db.set_setting("config.PROXY_IP_COUNT", "9")
        r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertIn("restart-pending", r.text)

    def test_live_key_override_shows_no_pending_chip(self):
        self.db.set_setting("config.MAX_WORKERS", "9")
        r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("MAX_WORKERS", r.text)
        self.assertNotIn("restart-pending", r.text)

    def test_db_override_wins_over_env_in_display(self):
        self.db.set_setting(
            "config.SOURCE_PRIORITY", "deezer,discogs,musicbrainz",
        )
        with patch.dict(
            os.environ, {"SOURCE_PRIORITY": "discogs,musicbrainz,deezer"},
        ):
            r = self.client.get("/ui/settings", headers=_HEADERS)
        self.assertIn("deezer,discogs,musicbrainz", r.text)

    def test_restart_returns_panel_and_signals_self(self):
        # TestClient runs background tasks inline, so the SIGTERM (and its
        # grace sleep) must be stubbed or it would stop the test process.
        with self._no_csrf(), patch.object(web.os, "kill") as kill, \
                patch.object(web.time, "sleep"):
            r = self.client.post("/ui/settings/restart", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("restarting", r.text)
        kill.assert_called_once()

    def test_restart_requires_csrf(self):
        with patch.object(web.os, "kill") as kill:
            r = self.client.post("/ui/settings/restart", headers=_HEADERS)
        self.assertEqual(r.status_code, 403)
        kill.assert_not_called()


class _MusicRootFixture(_RouteFixture):
    """Shared fixture for the endpoints that serve files from the
    SEEKR_MUSIC_ROOT mount (downloads and audition streaming): one artist
    plus helpers to enable the mount and lay albums out on disk."""

    def setUp(self):
        super().setUp()
        self.music = Path(self._tmp.name) / "music"
        self.aid = self._artist("Portishead")

    def _enable(self):
        self.music.mkdir(exist_ok=True)
        self.db.set_setting("config.SEEKR_MUSIC_ROOT", str(self.music))

    def _album(self, title, year, master_id, *, files=("01 track.mp3",),
               own=True, path="auto"):
        """Create an album row (+ its on-disk dir unless files=None) and
        return its id. path='auto' stores the conventional relative path."""
        self.db.upsert_albums(self.aid, [{
            "title": title, "year": year, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": master_id,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = next(a["id"] for a in self.db.get_albums_for_artist(self.aid)
                        if a["title"] == title)
        rel = f"Portishead/{title} ({year})" if path == "auto" else path
        if files is not None:
            d = self.music / "Portishead" / f"{title} ({year})"
            d.mkdir(parents=True, exist_ok=True)
            for name in files:
                # parents, so a name may carry a disc subfolder
                # ("CD1/01.mp3") the way a real multi-disc rip does.
                target = d / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"\x00\x01")
        if own:
            self.db.set_owned(album_id, True, path=rel)
            if files:
                # What a scan leaves behind. LocalStorage ignores the
                # manifest and always walks the disk, but the multi-album
                # player seeds read it (a walk per album is not affordable,
                # and remote mode has nothing else), so a fixture without
                # it is not a scanned collection.
                self.db.set_album_files_bulk([(album_id, [
                    (name, 2, 1.0) for name in files])])
        return album_id


class DownloadTest(_MusicRootFixture):
    """ZIP downloads of owned albums served from the SEEKR_MUSIC_ROOT mount
    at the scan-reported albums.path locations."""

    def _zip(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "application/zip")
        return zipfile.ZipFile(io.BytesIO(resp.content))

    def test_album_download_round_trips(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "cover.jpg"))
        r = self.client.get(f"/ui/albums/{album_id}/download",
                            headers=_HEADERS)
        with self._zip(r) as zf:
            self.assertEqual(zf.namelist(), [
                "Dummy (1994)/01 track.mp3", "Dummy (1994)/cover.jpg",
            ])
            for info in zf.infolist():
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
        self.assertIn("Portishead - Dummy.zip",
                      r.headers["content-disposition"])

    def test_album_download_records_log_row(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "cover.jpg"))
        r = self.client.get(f"/ui/albums/{album_id}/download", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        rows = self.db.list_download_log()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "album")
        self.assertEqual(row["target_id"], album_id)
        self.assertEqual(row["file_count"], 2)
        self.assertEqual(row["planned_bytes"], 4)   # two 2-byte files
        self.assertEqual(row["status"], "completed")
        self.assertGreater(row["bytes_sent"], 0)     # full ZIP stream length
        self.assertIn("Dummy", row["title"])

    def test_artist_download_records_log_row(self):
        self._enable()
        self._album("Dummy", 1994, 1)
        r = self.client.get(f"/ui/artists/{self.aid}/download", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        rows = self.db.list_download_log()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "artist")
        self.assertEqual(rows[0]["target_id"], self.aid)
        self.assertEqual(rows[0]["status"], "completed")

    def test_album_preview_reports_size_and_counts(self):
        self._enable()
        # Two 2-byte files -> 4 bytes, 2 files, 1 album.
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "cover.jpg"))
        r = self.client.get(f"/ui/albums/{album_id}/download/preview",
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Portishead — Dummy", r.text)
        self.assertIn("2 files", r.text)
        self.assertIn("4 bytes", r.text)
        # The confirm link carries a plan token back to the real endpoint.
        self.assertRegex(
            r.text, rf"/ui/albums/{album_id}/download\?plan=[\w-]+")

    def test_artist_preview_counts_albums(self):
        self._enable()
        self._album("Dummy", 1994, 1)
        self._album("Third", 2008, 2)
        r = self.client.get(f"/ui/artists/{self.aid}/download/preview",
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("2 albums", r.text)
        self.assertRegex(
            r.text, rf"/ui/artists/{self.aid}/download\?plan=[\w-]+")

    def test_preview_plan_token_reused_without_rewalk(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1)
        prev = self.client.get(f"/ui/albums/{album_id}/download/preview",
                               headers=_HEADERS)
        token = re.search(r"plan=([\w-]+)", prev.text).group(1)
        # The confirmed download with the token must not walk the dir again.
        with patch.object(storage, "_walk",
                          side_effect=AssertionError("re-walked")) as walk:
            r = self.client.get(
                f"/ui/albums/{album_id}/download?plan={token}",
                headers=_HEADERS)
            walk.assert_not_called()
        with self._zip(r) as zf:
            self.assertEqual(zf.namelist(), ["Dummy (1994)/01 track.mp3"])
        # The plan is single-use: a second download with the same token falls
        # back to a fresh walk (and still succeeds).
        r2 = self.client.get(f"/ui/albums/{album_id}/download?plan={token}",
                             headers=_HEADERS)
        with self._zip(r2) as zf:
            self.assertEqual(zf.namelist(), ["Dummy (1994)/01 track.mp3"])

    def test_download_falls_back_when_plan_expired(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1)
        prev = self.client.get(f"/ui/albums/{album_id}/download/preview",
                               headers=_HEADERS)
        token = re.search(r"plan=([\w-]+)", prev.text).group(1)
        # Jump the clock past the plan TTL so the stashed token is stale: the
        # confirmed download must re-walk the dir rather than reuse the plan,
        # and still succeed (self-healing).
        real = web.time.monotonic
        with patch.object(web.time, "monotonic",
                          side_effect=lambda: real() + web._PLAN_TTL + 1):
            with patch.object(storage, "_walk",
                              wraps=storage._walk) as walk:
                r = self.client.get(
                    f"/ui/albums/{album_id}/download?plan={token}",
                    headers=_HEADERS)
                walk.assert_called()
        with self._zip(r) as zf:
            self.assertEqual(zf.namelist(), ["Dummy (1994)/01 track.mp3"])

    def test_download_ignores_foreign_plan_token(self):
        self._enable()
        a1 = self._album("Dummy", 1994, 1)
        a2 = self._album("Third", 2008, 2)
        prev = self.client.get(f"/ui/albums/{a1}/download/preview",
                               headers=_HEADERS)
        token = re.search(r"plan=([\w-]+)", prev.text).group(1)
        # A token minted for a1 must not be honoured for a2 (kind/id guard);
        # the endpoint falls back to a2's own fresh walk.
        r = self.client.get(f"/ui/albums/{a2}/download?plan={token}",
                            headers=_HEADERS)
        with self._zip(r) as zf:
            self.assertEqual(zf.namelist(), ["Third (2008)/01 track.mp3"])

    def test_preview_404_when_not_owned(self):
        self._enable()
        unowned = self._album("Dummy", 1994, 1, own=False)
        self.assertEqual(
            self.client.get(f"/ui/albums/{unowned}/download/preview",
                            headers=_HEADERS).status_code, 404)

    def test_track_preview_reports_single_file(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "02 more.mp3"))
        r = self.client.get(
            f"/ui/albums/{album_id}/download/track/preview?index=0",
            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Portishead — Dummy — 01 track.mp3", r.text)
        self.assertIn("2 bytes", r.text)
        # Single file: no file-count line, no ZIP/Files split — just one
        # Download action pointing at the loose-file endpoint with the plan.
        self.assertNotIn("files,", r.text)
        self.assertNotIn("data-download-files", r.text)
        self.assertIn(">Download</a>", r.text)
        self.assertRegex(
            r.text,
            rf"/ui/albums/{album_id}/download/file\?plan=[\w-]+&amp;index=0")

    def test_track_preview_confirm_serves_file_without_rewalk(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1)
        prev = self.client.get(
            f"/ui/albums/{album_id}/download/track/preview?index=0",
            headers=_HEADERS)
        token = re.search(r"plan=([\w-]+)", prev.text).group(1)
        with patch.object(storage, "_walk",
                          side_effect=AssertionError("re-walked")):
            r = self.client.get(
                f"/ui/albums/{album_id}/download/file?plan={token}&index=0",
                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"\x00\x01")
        self.assertTrue(
            r.headers["content-disposition"].startswith("attachment"))

    def test_track_preview_404s(self):
        self._enable()
        owned = self._album("Dummy", 1994, 1)
        unowned = self._album("Third", 2008, 2, own=False)
        for url in (
            f"/ui/albums/{owned}/download/track/preview?index=9",    # bad idx
            f"/ui/albums/{unowned}/download/track/preview?index=0",  # unowned
            "/ui/albums/99999/download/track/preview?index=0",       # no row
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    self.client.get(url, headers=_HEADERS).status_code, 404)

    def test_track_preview_404_when_downloads_disabled(self):
        self.music.mkdir(exist_ok=True)  # root exists but setting unset
        album_id = self._album("Dummy", 1994, 1)
        self.assertEqual(self.client.get(
            f"/ui/albums/{album_id}/download/track/preview?index=0",
            headers=_HEADERS).status_code, 404)

    def test_artist_download_aggregates_and_skips_vanished(self):
        self._enable()
        self._album("Dummy", 1994, 1)
        self._album("Third", 2008, 2)
        gone = self._album("Gone", 1997, 3, files=None)  # dir never created
        self.assertIsNotNone(gone)
        r = self.client.get(f"/ui/artists/{self.aid}/download",
                            headers=_HEADERS)
        with self._zip(r) as zf:
            self.assertEqual(sorted(zf.namelist()), [
                "Portishead/Dummy (1994)/01 track.mp3",
                "Portishead/Third (2008)/01 track.mp3",
            ])
        self.assertIn("Portishead.zip", r.headers["content-disposition"])

    def test_404_when_music_root_unset(self):
        # Library tree exists but the setting was never configured.
        self.music.mkdir(exist_ok=True)
        album_id = self._album("Dummy", 1994, 1)
        for url in (f"/ui/albums/{album_id}/download",
                    f"/ui/artists/{self.aid}/download"):
            self.assertEqual(
                self.client.get(url, headers=_HEADERS).status_code, 404)

    def test_404_when_not_owned_or_no_path(self):
        self._enable()
        unowned = self._album("Dummy", 1994, 1, own=False)
        no_path = self._album("Third", 2008, 2, path=None)
        self.db.set_owned(no_path, True)  # owned, but location unknown
        for album_id in (unowned, no_path):
            self.assertEqual(
                self.client.get(f"/ui/albums/{album_id}/download",
                                headers=_HEADERS).status_code, 404)

    def test_404_on_traversal_path(self):
        self._enable()
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "secret.mp3").write_bytes(b"\x00")
        album_id = self._album("Dummy", 1994, 1, files=None)
        # Plant a hostile value directly (the API validates writes, so this
        # models a tampered DB row); the endpoint must refuse it.
        self.db.set_album_path(album_id, "../outside")
        self.assertEqual(
            self.client.get(f"/ui/albums/{album_id}/download",
                            headers=_HEADERS).status_code, 404)

    # --- Unzipped (loose-file) downloads -----------------------------------

    def test_album_preview_offers_files_option(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1)
        r = self.client.get(f"/ui/albums/{album_id}/download/preview",
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        # The modal exposes the per-file endpoint (JS appends &index=N) so the
        # loose-file download can reuse the same plan.
        self.assertRegex(
            r.text,
            rf'data-files-url="/ui/albums/{album_id}/download/file\?plan=[\w-]+"')
        self.assertIn('data-download-files', r.text)

    def test_album_file_download_serves_one_loose_file(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "cover.jpg"))
        prev = self.client.get(f"/ui/albums/{album_id}/download/preview",
                               headers=_HEADERS)
        token = re.search(r"plan=([\w-]+)", prev.text).group(1)
        # index 0 is the first member of the deterministic (sorted) walk.
        r = self.client.get(
            f"/ui/albums/{album_id}/download/file?plan={token}&index=0",
            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"\x00\x01")            # the raw file bytes
        self.assertNotEqual(r.headers["content-type"], "application/zip")
        self.assertEqual(r.headers["content-length"], "2")  # single-file length
        # Flattened, descriptive filename (folder segment -> ' - ').
        self.assertIn("Dummy (1994) - 01 track.mp3",
                      r.headers["content-disposition"])

    def test_album_file_plan_reused_across_files(self):
        # _peek_plan must not consume the plan, so every file of one unzipped
        # download reuses the single stashed walk.
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "cover.jpg"))
        prev = self.client.get(f"/ui/albums/{album_id}/download/preview",
                               headers=_HEADERS)
        token = re.search(r"plan=([\w-]+)", prev.text).group(1)
        with patch.object(storage, "_walk",
                          side_effect=AssertionError("re-walked")):
            names = []
            for i in (0, 1):
                r = self.client.get(
                    f"/ui/albums/{album_id}/download/file?plan={token}&index={i}",
                    headers=_HEADERS)
                self.assertEqual(r.status_code, 200)
                names.append(r.headers["content-disposition"])
        self.assertIn("01 track.mp3", names[0])
        self.assertIn("cover.jpg", names[1])

    def test_album_file_download_records_log_row(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 track.mp3",))
        r = self.client.get(
            f"/ui/albums/{album_id}/download/file?index=0", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        rows = self.db.list_download_log()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "album-file")   # distinct from a ZIP
        self.assertEqual(row["target_id"], album_id)
        self.assertEqual(row["file_count"], 1)
        self.assertEqual(row["planned_bytes"], 2)
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["bytes_sent"], 2)

    def test_album_file_download_works_without_plan(self):
        # A tokenless (or expired) request re-walks the dir and still resolves
        # the same index.
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 track.mp3", "cover.jpg"))
        r = self.client.get(
            f"/ui/albums/{album_id}/download/file?index=1", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("cover.jpg", r.headers["content-disposition"])

    def test_album_file_index_out_of_range_404(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 track.mp3",))
        self.assertEqual(self.client.get(
            f"/ui/albums/{album_id}/download/file?index=9",
            headers=_HEADERS).status_code, 404)

    def test_album_file_negative_index_422(self):
        # ge=0 on the query param rejects a negative index before the handler.
        self._enable()
        album_id = self._album("Dummy", 1994, 1)
        self.assertEqual(self.client.get(
            f"/ui/albums/{album_id}/download/file?index=-1",
            headers=_HEADERS).status_code, 422)

    def test_artist_file_download_serves_loose_file(self):
        self._enable()
        self._album("Dummy", 1994, 1)
        self._album("Third", 2008, 2)
        r = self.client.get(
            f"/ui/artists/{self.aid}/download/file?index=0", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        # Discography arcnames carry the artist folder too, flattened here.
        self.assertIn("Portishead - Dummy (1994) - 01 track.mp3",
                      r.headers["content-disposition"])
        rows = self.db.list_download_log()
        self.assertEqual(rows[0]["kind"], "artist-file")

    def test_symlinked_files_excluded(self):
        self._enable()
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "secret.bin").write_bytes(b"\x00")
        album_id = self._album("Dummy", 1994, 1)
        link = self.music / "Portishead" / "Dummy (1994)" / "link.bin"
        try:
            link.symlink_to(outside / "secret.bin")
        except OSError:  # pragma: no cover - unprivileged Windows
            self.skipTest("symlinks unavailable")
        r = self.client.get(f"/ui/albums/{album_id}/download",
                            headers=_HEADERS)
        with self._zip(r) as zf:
            self.assertEqual(zf.namelist(), ["Dummy (1994)/01 track.mp3"])

    def test_artist_page_shows_download_button_when_available(self):
        self._enable()
        self._album("Dummy", 1994, 1)
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertIn("Download ZIP", r.text)
        self.assertIn(f"/ui/albums/", r.text)
        self.assertIn("download", r.text)

    def test_artist_page_hides_download_button_when_disabled(self):
        # No SEEKR_MUSIC_ROOT: owned album with a path, but downloads off.
        self.music.mkdir(exist_ok=True)
        self._album("Dummy", 1994, 1)
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dummy", r.text)  # the owned album is listed
        self.assertNotIn("Download ZIP", r.text)
        # The per-album/artist download trigger hits a /download/preview URL;
        # match that precisely rather than a bare "/download" (which the
        # admin "Downloads" nav link, /ui/download-log, also contains).
        self.assertNotIn("/download/preview", r.text)

    def test_artist_page_hides_button_without_downloadable_albums(self):
        self._enable()
        self._album("Dummy", 1994, 1, own=False)
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dummy", r.text)
        self.assertNotIn("Download ZIP", r.text)


class AuditionTest(_MusicRootFixture):
    """In-browser audition of an owned album: its tracks panel renders the
    on-disk audio files as play rows and the stream endpoint serves one
    inline with Range support so the <audio> element can seek. Albums
    without streamable files fall back to the stored track listing."""

    _FILES = ("01 one.mp3", "02 two.flac", "cover.jpg", "notes.wma")

    def _listen_album(self, **kw):
        """An owned album whose mp3 holds 10 known bytes for range tests."""
        album_id = self._album("Dummy", 1994, 1,
                               files=kw.pop("files", self._FILES), **kw)
        d = self.music / "Portishead" / "Dummy (1994)"
        mp3 = d / "01 one.mp3"
        if mp3.exists():
            mp3.write_bytes(b"0123456789")
        return album_id

    def _stream(self, album_id, index, **kw):
        headers = dict(_HEADERS)
        headers.update(kw.pop("headers", {}))
        return self.client.get(
            f"/ui/albums/{album_id}/stream?index={index}", headers=headers, **kw)

    # --- tracks panel (audition variant) ------------------------------------

    def test_tracks_panel_lists_playable_files_with_stream_urls(self):
        self._enable()
        album_id = self._listen_album()
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        # The panel carries the stream URL base (with a plan token) once;
        # each playable row carries its member index. Sorted walk order:
        # mp3=0, flac=1, cover.jpg=2, notes.wma=3.
        # Rows carry their relpath, which is what the player selects by;
        # the panel no longer owns an <audio> or a plan token, because the
        # player that reads them lives in the shell now.
        self.assertIn('data-path="01 one.mp3"', r.text)
        self.assertIn('data-path="02 two.flac"', r.text)
        self.assertEqual(r.text.count("data-path"), 2)
        self.assertIn("01 one.mp3", r.text)
        self.assertIn("02 two.flac", r.text)
        # Non-audio files don't appear; non-playable audio is listed but inert.
        self.assertNotIn("cover.jpg", r.text)
        self.assertIn("notes.wma", r.text)
        self.assertIn("not streamable", r.text)
        self.assertNotIn("<audio", r.text)
        # The per-track DOWNLOAD still selects by index -- that endpoint is
        # unchanged, and only the stream selector moved to relpath.
        self.assertIn("download/track/preview?index=0", r.text)

    def test_tracks_panel_prefers_audition_over_stored_listing(self):
        self._enable()
        album_id = self._listen_album()
        self.db.save_tracks(album_id, [
            {"medium_number": 1, "position": 1, "title": "Mysterons"}])
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn('data-path="01 one.mp3"', r.text)
        self.assertNotIn("Mysterons", r.text)

    def test_tracks_panel_plain_when_downloads_disabled(self):
        self.music.mkdir(exist_ok=True)  # root exists but setting unset
        album_id = self._listen_album()
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("data-path", r.text)
        self.assertNotIn("<audio", r.text)

    def test_tracks_panel_plain_when_not_owned(self):
        self._enable()
        album_id = self._listen_album(own=False)
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("data-path", r.text)
        self.assertNotIn("<audio", r.text)

    def test_tracks_panel_plain_when_no_streamable_audio(self):
        self._enable()
        album_id = self._listen_album(files=("cover.jpg", "notes.wma"))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("data-path", r.text)
        self.assertNotIn("<audio", r.text)

    def test_tracks_panel_rows_offer_track_downloads(self):
        self._enable()
        album_id = self._listen_album()
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        # Every audio row — the two playable ones AND the unstreamable .wma —
        # carries the per-track confirm-modal trigger.
        self.assertEqual(
            r.text.count(f"/ui/albums/{album_id}/download/track/preview"), 3)

    def test_expand_all_renders_playable_panels(self):
        # ?tracks=all pre-fills owned streamable albums with the audition
        # variant; other albums keep their stored listing.
        self._enable()
        album_id = self._listen_album()
        missing_id = self._album("Third", 2008, 2, own=False, files=None)
        self.db.save_tracks(missing_id, [
            {"medium_number": 1, "position": 1, "title": "Silence"}])
        r = self.client.get(f"/ui/artists/{self.aid}/albums?tracks=all",
                            headers=_HEADERS)
        self.assertIn('data-path="01 one.mp3"', r.text)
        self.assertIn("Silence", r.text)
        # No plan token any more: the panel does not own a player, so there
        # is no panel-scoped session to cache a listing for.
        self.assertNotIn("plan=", r.text)
        r2 = self.client.get(f"/ui/albums/{album_id}/stream",
                             params={"path": "01 one.mp3"}, headers=_HEADERS)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.content, b"0123456789")

    def test_artist_page_has_no_listen_button(self):
        # The audition player lives inside the tracks panel now — no
        # separate listen button even when streaming is available.
        self._enable()
        album_id = self._listen_album()
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        # Match the per-album listen endpoint precisely rather than a bare
        # "/listen" — the "ListenBrainz" nav link (/ui/listenbrainz) also
        # contains that substring.
        self.assertNotIn(f"/albums/{album_id}/listen", r.text)
        self.assertIn("/tracks", r.text)

    # --- selecting a track by relpath ---------------------------------------
    #
    # The player selects by path, never by index: a queue outlives the page
    # that built it, and any re-scan that adds or removes a file renumbers
    # every index after it.

    def _stream_path(self, album_id, path, **kw):
        headers = dict(_HEADERS)
        headers.update(kw.pop("headers", {}))
        return self.client.get(
            f"/ui/albums/{album_id}/stream",
            params={"path": path}, headers=headers, **kw)

    def test_a_track_can_be_selected_by_path(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream_path(album_id, "01 one.mp3")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")
        self.assertEqual(r.headers["content-type"], "audio/mpeg")

    def test_path_selects_the_same_bytes_as_the_equivalent_index(self):
        self._enable()
        album_id = self._listen_album()
        by_path = self._stream_path(album_id, "01 one.mp3")
        self.assertEqual(by_path.status_code, 200)
        self.assertEqual(by_path.content, b"0123456789")
        self.assertEqual(by_path.content, self._stream(album_id, 0).content)

    def test_a_path_outside_the_listing_is_a_404(self):
        self._enable()
        album_id = self._listen_album()
        for bad in ("../../etc/passwd", "/etc/passwd", "elsewhere.mp3",
                    "../Dummy (1994)/01 one.mp3"):
            with self.subTest(path=bad):
                self.assertEqual(
                    self._stream_path(album_id, bad).status_code, 404)

    def test_a_path_that_is_only_a_prefix_of_a_member_is_a_404(self):
        # Membership, not string matching: no partial, normalised or
        # prefix match resolves to a file.
        self._enable()
        album_id = self._listen_album()
        self.assertEqual(self._stream_path(album_id, "01 one").status_code,
                         404)

    def test_a_non_streamable_member_selected_by_path_is_a_404(self):
        self._enable()
        album_id = self._listen_album()
        self.assertEqual(self._stream_path(album_id, "notes.wma").status_code,
                         404)
        self.assertEqual(self._stream_path(album_id, "cover.jpg").status_code,
                         404)

    def test_path_wins_when_both_path_and_index_are_sent(self):
        # A stale bookmark carrying both should play, not 400.
        self._enable()
        album_id = self._listen_album()
        r = self.client.get(
            f"/ui/albums/{album_id}/stream",
            params={"path": "01 one.mp3", "index": 1}, headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")       # the mp3, not the flac
        self.assertEqual(r.headers["content-type"], "audio/mpeg")

    def test_neither_path_nor_index_is_a_404(self):
        self._enable()
        album_id = self._listen_album()
        r = self.client.get(f"/ui/albums/{album_id}/stream", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)

    def test_range_still_works_when_selecting_by_path(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream_path(album_id, "01 one.mp3",
                              headers={"Range": "bytes=2-5"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"2345")
        self.assertEqual(r.headers["content-range"], "bytes 2-5/10")

    def test_a_multi_disc_path_keeps_its_subfolder(self):
        self._enable()
        album_id = self._album("Discs", 2001, 9,
                               files=("CD1/01 opener.mp3", "CD2/01 closer.mp3"))
        self.assertEqual(
            self._stream_path(album_id, "CD1/01 opener.mp3").status_code, 200)
        self.assertEqual(
            self._stream_path(album_id, "CD2/01 closer.mp3").status_code, 200)
        # The bare leaf name is NOT a member of the listing.
        self.assertEqual(
            self._stream_path(album_id, "01 opener.mp3").status_code, 404)

    # --- stream endpoint ----------------------------------------------------

    def test_stream_serves_full_file_inline(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream(album_id, 0)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")
        self.assertEqual(r.headers["content-type"], "audio/mpeg")
        self.assertEqual(r.headers["accept-ranges"], "bytes")
        self.assertEqual(r.headers["content-length"], "10")
        self.assertTrue(r.headers["content-disposition"].startswith("inline"))

    def test_stream_flac_content_type(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream(album_id, 1)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "audio/flac")

    def test_stream_range_returns_partial(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream(album_id, 0, headers={"Range": "bytes=2-5"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"2345")
        self.assertEqual(r.headers["content-range"], "bytes 2-5/10")
        self.assertEqual(r.headers["content-length"], "4")

    def test_stream_open_ended_and_suffix_ranges(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream(album_id, 0, headers={"Range": "bytes=4-"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"456789")
        self.assertEqual(r.headers["content-range"], "bytes 4-9/10")
        r = self._stream(album_id, 0, headers={"Range": "bytes=-3"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"789")
        self.assertEqual(r.headers["content-range"], "bytes 7-9/10")

    def test_stream_range_end_clamped_to_size(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream(album_id, 0, headers={"Range": "bytes=8-999"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"89")
        self.assertEqual(r.headers["content-range"], "bytes 8-9/10")

    def test_stream_unsatisfiable_range_416(self):
        self._enable()
        album_id = self._listen_album()
        r = self._stream(album_id, 0, headers={"Range": "bytes=99-"})
        self.assertEqual(r.status_code, 416)
        self.assertEqual(r.headers["content-range"], "bytes */10")

    def test_stream_malformed_range_serves_full(self):
        self._enable()
        album_id = self._listen_album()
        for bad in ("bytes=zz", "chunks=0-1", "bytes=5-2", "bytes=-"):
            with self.subTest(range=bad):
                r = self._stream(album_id, 0, headers={"Range": bad})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.content, b"0123456789")

    def test_stream_rejects_non_audio_and_unplayable_files(self):
        self._enable()
        album_id = self._listen_album()
        self.assertEqual(self._stream(album_id, 2).status_code, 404)  # cover.jpg
        self.assertEqual(self._stream(album_id, 3).status_code, 404)  # notes.wma

    def test_stream_index_out_of_range_404(self):
        self._enable()
        album_id = self._listen_album()
        self.assertEqual(self._stream(album_id, 9).status_code, 404)

    def test_stream_404_when_not_owned(self):
        self._enable()
        album_id = self._listen_album(own=False)
        self.assertEqual(self._stream(album_id, 0).status_code, 404)

    def test_one_track_writes_one_log_row_however_many_requests(self):
        """Rewritten deliberately. This used to assert two rows for two
        requests to the same track, which is what the browser does on every
        seek — a player skipping an album wrote a row per skip plus a row
        per scrub and buried the account-sharing monitor's signal in its own
        noise. The TOTAL is what that monitor reads, and it stays exact."""
        self._enable()
        album_id = self._listen_album()
        self._stream(album_id, 0)                                 # 10 bytes
        self._stream(album_id, 0, headers={"Range": "bytes=2-5"})  # 4 bytes
        rows = self.db.list_download_log()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "album-stream")
        self.assertEqual(row["target_id"], album_id)
        self.assertEqual(row["status"], "completed")
        self.assertIn("Dummy", row["title"])
        self.assertEqual(row["bytes_sent"], 14)

    def test_two_tracks_stay_two_rows(self):
        self._enable()
        album_id = self._listen_album()
        self._stream(album_id, 0)
        self._stream(album_id, 1)
        rows = [r for r in self.db.list_download_log()
                if r["kind"] == "album-stream"]
        self.assertEqual(len(rows), 2)

    def test_the_same_track_in_two_albums_stays_two_rows(self):
        self._enable()
        first = self._listen_album()
        second = self._album("Third", 2008, 7, files=("01 one.mp3",))
        self._stream_path(first, "01 one.mp3")
        self._stream_path(second, "01 one.mp3")
        rows = [r for r in self.db.list_download_log()
                if r["kind"] == "album-stream"]
        self.assertEqual(len(rows), 2)

    def test_a_zip_download_is_not_coalesced(self):
        # Only the stream path passes a coalescing key; everything else
        # behaves exactly as it always has.
        self._enable()
        album_id = self._listen_album()
        for _ in range(2):
            self.client.get(f"/ui/albums/{album_id}/download",
                            headers=_HEADERS)
        rows = [r for r in self.db.list_download_log()
                if r["kind"] == "album"]
        self.assertEqual(len(rows), 2)

    def test_an_expired_window_starts_a_new_row(self):
        self._enable()
        album_id = self._listen_album()
        with patch.object(web, "_STREAM_LOG_TTL", -1):
            self._stream(album_id, 0)
            self._stream(album_id, 0)
        rows = [r for r in self.db.list_download_log()
                if r["kind"] == "album-stream"]
        self.assertEqual(len(rows), 2)

    def test_a_pruned_row_does_not_swallow_later_bytes(self):
        """prune_download_log deletes rows past the retention window. A
        cached id that outlives its row would accumulate into nothing and
        lose the bytes from the audit log — the opposite of what this log
        is for. The key is dropped and the next request opens a fresh row.
        """
        self._enable()
        album_id = self._listen_album()
        self._stream(album_id, 0)
        with self.db._tx() as conn:
            conn.execute("DELETE FROM download_log")
        self._stream(album_id, 0)          # accumulate fails -> key dropped
        self._stream(album_id, 0)          # ...so this one records again
        rows = [r for r in self.db.list_download_log()
                if r["kind"] == "album-stream"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["bytes_sent"], 10)

    def test_the_coalescing_cache_is_bounded(self):
        # It is a cache, not a ledger: a long listening session must not
        # grow it without limit.
        # Three distinct tracks against a cap of two: with only two, as this
        # once had, an unbounded cache passed too.
        self._enable()
        files = ("01 one.mp3", "02 two.flac", "03 three.mp3")
        album_id = self._listen_album(files=files)
        with patch.object(web, "_STREAM_LOG_MAX", 2):
            for name in files:
                self.assertEqual(
                    self._stream_path(album_id, name).status_code, 200)
            self.assertEqual(len(web._stream_logs), 2)

    def test_a_supplied_plan_token_still_avoids_a_re_walk(self):
        """The plan path is unchanged and still honoured — a page opened
        before this deploy holds URLs that carry a token.

        What went away is the panel MINTING one. The panel no longer owns
        an <audio>, so there is no panel-scoped session to cache a listing
        for, and the player's own URLs carry no token: stashing one per
        queued album would evict pending download plans, which is the same
        reason expand-all has always refused to stash (_PLAN_MAX is 64 and
        shared). The cost is one directory walk per stream request in
        local mode — a manifest read in remote mode, which is the
        deployment where bytes are expensive — and the old code already
        paid it on any cache miss.
        """
        self._enable()
        album_id = self._listen_album()
        members = storage.get_storage(self.db).list_album(
            self.db.get_album(album_id))
        token = web._stash_plan(main.app, "album-listen", album_id, members)
        with patch.object(storage, "_walk",
                          side_effect=AssertionError("re-walked")):
            r = self.client.get(
                f"/ui/albums/{album_id}/stream",
                params={"path": "01 one.mp3", "plan": token},
                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")



class PlayerQueueTest(_MusicRootFixture):
    """GET /ui/player/queue — one route for every seed.

    One route rather than five: a single allowlist entry is a smaller
    security surface, and a genre name in a path segment is an allowlist
    regex nobody wants to own.
    """

    def _queue(self, **params):
        return self.client.get("/ui/player/queue", params=params,
                               headers=_HEADERS)

    def _album_with_audio(self, title="Dummy", year=1994, master=1):
        return self._album(title, year, master,
                           files=("01 one.mp3", "02 two.flac", "cover.jpg"))

    def test_the_album_seed_returns_the_queue_shape(self):
        self._enable()
        album_id = self._album_with_audio()
        r = self._queue(seed="album", album_id=album_id)
        self.assertEqual(r.status_code, 200)
        track = r.json()["tracks"][0]
        self.assertEqual(
            set(track),
            {"albumId", "path", "title", "artist", "album", "durationS",
             "artUrl"})
        self.assertEqual(track["albumId"], album_id)
        self.assertEqual(track["artUrl"], f"/ui/art/album/{album_id}")
        self.assertEqual(track["album"], "Dummy")
        self.assertEqual(track["artist"], "Portishead")

    def test_non_audio_never_reaches_the_queue(self):
        self._enable()
        album_id = self._album_with_audio()
        paths = [t["path"] for t in self._queue(
            seed="album", album_id=album_id).json()["tracks"]]
        self.assertEqual(paths, ["01 one.mp3", "02 two.flac"])

    def test_an_unindexed_track_titles_from_its_filename_stem(self):
        self._enable()
        album_id = self._album_with_audio()
        titles = {t["path"]: t["title"] for t in self._queue(
            seed="album", album_id=album_id).json()["tracks"]}
        self.assertEqual(titles["01 one.mp3"], "01 one")
        self.assertIsNone(
            self._queue(seed="album",
                        album_id=album_id).json()["tracks"][0]["durationS"])

    def test_an_indexed_track_carries_its_real_title_and_duration(self):
        self._enable()
        album_id = self._album_with_audio()
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Mysterons", "Portishead", 1, 1, 305)])])
        first = self._queue(seed="album",
                            album_id=album_id).json()["tracks"][0]
        self.assertEqual(first["title"], "Mysterons")
        self.assertEqual(first["durationS"], 305)

    def test_the_queue_entry_path_actually_streams(self):
        # The contract that matters: every row the queue hands the player
        # must be playable by the stream endpoint, or it is a dead entry
        # the listener has to skip past.
        self._enable()
        album_id = self._album_with_audio()
        for t in self._queue(seed="album",
                             album_id=album_id).json()["tracks"]:
            with self.subTest(path=t["path"]):
                r = self.client.get(f"/ui/albums/{album_id}/stream",
                                    params={"path": t["path"]},
                                    headers=_HEADERS)
                self.assertEqual(r.status_code, 200)

    # --- seed=next: auto-continue ------------------------------------------

    def test_the_next_seed_returns_the_next_albums_tracks(self):
        self._enable()
        first = self._album_with_audio("Dummy", 1994, 1)
        second = self._album_with_audio("Portishead", 1997, 2)
        tracks = self._queue(seed="next", album_id=first).json()["tracks"]
        self.assertTrue(tracks)
        self.assertEqual({t["albumId"] for t in tracks}, {second})

    def test_the_next_seed_honours_exclude(self):
        self._enable()
        first = self._album_with_audio("Dummy", 1994, 1)
        second = self._album_with_audio("Portishead", 1997, 2)
        third = self._album_with_audio("Third", 2008, 3)
        tracks = self._queue(seed="next", album_id=first,
                             exclude=f"{second}").json()["tracks"]
        self.assertEqual({t["albumId"] for t in tracks}, {third})

    def test_a_malformed_exclude_is_ignored_not_an_error(self):
        self._enable()
        first = self._album_with_audio("Dummy", 1994, 1)
        self._album_with_audio("Portishead", 1997, 2)
        r = self._queue(seed="next", album_id=first, exclude="x,,-3,4.5")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["tracks"])

    def test_the_next_seed_skips_an_album_with_nothing_playable(self):
        self._enable()
        first = self._album_with_audio("Dummy", 1994, 1)
        self._album("Covers Only", 1995, 2, files=("cover.jpg",))
        third = self._album_with_audio("Portishead", 1997, 3)
        tracks = self._queue(seed="next", album_id=first).json()["tracks"]
        self.assertEqual({t["albumId"] for t in tracks}, {third})

    def test_the_next_seed_gives_up_after_five_unplayable_albums(self):
        # Unbounded, a collection of .ape rips would walk every album on
        # the host looking for one it can play.
        self._enable()
        first = self._album_with_audio("Dummy", 1994, 1)
        for i in range(6):
            self._album(f"Unplayable {i}", 1995 + i, 10 + i,
                        files=("cover.jpg",))
        with patch.object(self.db, "next_owned_album",
                          wraps=self.db.next_owned_album) as spy:
            r = self._queue(seed="next", album_id=first)
        self.assertEqual(r.json(), {"tracks": []})
        self.assertEqual(spy.call_count, 5)

    def test_a_crafted_exclude_is_skipped_not_a_500(self):
        # "²" is str.isdigit() but int() refuses it; a 30-digit id is a
        # Python int SQLite cannot bind. Both used to 500 the route.
        self._enable()
        first = self._album_with_audio("Dummy", 1994, 1)
        self._album_with_audio("Portishead", 1997, 2)
        # ...and a 5000-digit token: Python refuses int() on more than
        # 4300 digits with a ValueError, before any SQLite bind.
        for exclude in ("²", "9" * 30, "1,²,9" + "9" * 30, "9" * 5000):
            with self.subTest(exclude=exclude):
                r = self._queue(seed="next", album_id=first, exclude=exclude)
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json()["tracks"])

    def test_the_next_seed_needs_an_album_id(self):
        self._enable()
        self.assertEqual(self._queue(seed="next").status_code, 400)

    def test_the_artist_page_and_the_player_share_one_year_order(self):
        self.assertIs(web._ALBUM_SORTS["year"], db_module.album_year_sort_key)

    def test_a_track_tagged_zero_orders_the_same_in_both_seeds(self):
        # A track number of 0 is a real number -- a hidden or intro track --
        # and _tag_number stores it as 0, not None. The album seed sorts in
        # Python and the artist seed in SQL, and the two have to agree: `or
        # 999999` in the Python turned the 0 into the missing-value sentinel
        # and sorted it LAST, while COALESCE in the SQL kept it and sorted it
        # FIRST, so the same album came out reversed depending on which
        # control started the queue.
        self._enable()
        album_id = self._album_with_audio()
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Intro", "Portishead", None, 0, 12),
            ("02 two.flac", "Mysterons", "Portishead", None, 3, 305)])])
        album_paths = [t["path"] for t in self._queue(
            seed="album", album_id=album_id).json()["tracks"]]
        artist_paths = [t["path"] for t in self._queue(
            seed="artist", artist_id=self.aid).json()["tracks"]]
        self.assertEqual(album_paths, ["01 one.mp3", "02 two.flac"])
        self.assertEqual(album_paths, artist_paths)

    def test_the_artist_seed_spans_the_discography(self):
        self._enable()
        self._album_with_audio()
        self._album("Third", 2008, 2, files=("01 silence.mp3",))
        tracks = self._queue(seed="artist",
                             artist_id=self.aid).json()["tracks"]
        self.assertEqual(len(tracks), 3)

    def test_the_random_seed_returns_one_album(self):
        self._enable()
        self._album_with_audio()
        tracks = self._queue(seed="random").json()["tracks"]
        self.assertTrue(tracks)
        self.assertEqual(len({t["albumId"] for t in tracks}), 1)

    def test_the_genre_seed_reaches_albums_through_their_artist(self):
        # Exercised at the ROUTE, not just the builder: this is where a
        # mismatch between player.js's parameter names and the handler
        # would bite, and both halves are edited by hand.
        self._enable()
        album_id = self._album_with_audio()
        self.db.set_album_genres_bulk([(album_id, ["Trip Hop"])])
        tracks = self._queue(seed="genre", genre="Trip Hop").json()["tracks"]
        self.assertTrue(tracks)
        self.assertEqual({t["albumId"] for t in tracks}, {album_id})
        self.assertEqual(
            self._queue(seed="genre", genre="Polka").json()["tracks"], [])

    def test_the_similar_seed_reaches_an_owned_neighbour(self):
        self._enable()
        neighbour = self._artist("Massive Attack", sid="9")
        self.db.upsert_albums(neighbour, [{
            "title": "Mezzanine", "year": 1998, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 77,
            "mb_release_group_id": None, "deezer_album_id": None}])
        nid = next(a["id"] for a in self.db.get_albums_for_artist(neighbour))
        d = self.music / "Portishead" / "Mezzanine (1998)"
        d.mkdir(parents=True, exist_ok=True)
        (d / "01 angel.mp3").write_bytes(bytes([0, 1]))
        self.db.set_owned(nid, True, path="Portishead/Mezzanine (1998)")
        self.db.set_album_files_bulk([(nid, [("01 angel.mp3", 2, 1.0)])])
        self.db.replace_artist_similar(
            self.aid, [{"name": "Massive Attack", "mbid": None}])
        tracks = self._queue(seed="similar",
                             artist_id=self.aid).json()["tracks"]
        self.assertEqual({t["albumId"] for t in tracks}, {nid})

    def test_an_unknown_seed_is_a_400(self):
        self._enable()
        self.assertEqual(self._queue(seed="wat").status_code, 400)

    def test_a_seed_missing_its_argument_is_a_400(self):
        # 'album' with no album_id must not fall through to "everything".
        self._enable()
        self.assertEqual(self._queue(seed="album").status_code, 400)
        self.assertEqual(self._queue(seed="artist").status_code, 400)
        self.assertEqual(self._queue(seed="genre").status_code, 400)

    def test_the_queue_is_empty_when_the_collection_is_unreachable(self):
        # Empty, not an error: the player degrades the way the download
        # links already do rather than surfacing a failure nobody can act on.
        self._enable()
        album_id = self._album_with_audio()
        with patch.object(web, "_downloads_enabled", return_value=False):
            r = self._queue(seed="album", album_id=album_id)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["tracks"], [])

    def test_an_unowned_album_yields_nothing(self):
        self._enable()
        album_id = self._album("Ghost", 1999, 5, files=("01 one.mp3",),
                               own=False)
        self.assertEqual(
            self._queue(seed="album", album_id=album_id).json()["tracks"], [])

    def test_shuffle_keeps_the_set_and_only_reorders(self):
        self._enable()
        self._album_with_audio()
        self._album("Third", 2008, 2, files=("01 silence.mp3",))
        plain = self._queue(seed="artist",
                            artist_id=self.aid).json()["tracks"]
        shuffled = self._queue(seed="artist", artist_id=self.aid,
                               shuffle=1).json()["tracks"]
        self.assertEqual({t["path"] for t in plain},
                         {t["path"] for t in shuffled})

    def test_the_album_seed_works_without_a_db_manifest(self):
        """The album seed reads the storage listing, not album_files, so it
        agrees with the tracks panel even on a collection that has not been
        scanned since m017. A full panel beside an empty queue is the
        confusing failure this avoids."""
        self._enable()
        album_id = self._album_with_audio()
        with self.db._tx() as conn:
            conn.execute("DELETE FROM album_files WHERE album_id = ?",
                         (album_id,))
        tracks = self._queue(seed="album",
                             album_id=album_id).json()["tracks"]
        self.assertEqual([t["path"] for t in tracks],
                         ["01 one.mp3", "02 two.flac"])

    def test_the_multi_album_seeds_do_need_the_manifest(self):
        """Stated rather than discovered. A walk per album is not
        affordable across a discography, and remote mode has no disk to
        walk — so artist/genre/similar/random read what the scan wrote."""
        self._enable()
        self._album_with_audio()
        with self.db._tx() as conn:
            conn.execute("DELETE FROM album_files")
        self.assertEqual(
            self._queue(seed="artist", artist_id=self.aid).json()["tracks"],
            [])

    def test_the_limit_is_bounded_by_the_route(self):
        self._enable()
        self._album_with_audio()
        self.assertEqual(self._queue(seed="random", limit=0).status_code, 422)
        self.assertEqual(
            self._queue(seed="random", limit=99999).status_code, 422)


class GlobalPlayerTest(_MusicRootFixture):
    """The player lives in the shell, not in the tracks panel.

    The <audio> used to sit inside each panel, so every htmx swap that
    replaced the row — the owned filter, a wanted toggle, expand-all, the
    queue poll — tore it down mid-track.
    """

    def test_the_player_shell_is_on_every_page(self):
        for path in ("/ui", "/ui/queue"):
            with self.subTest(page=path):
                r = self.client.get(path, headers=_HEADERS)
                self.assertIn('id="player-audio"', r.text)

    def test_the_player_sits_outside_the_swap_target(self):
        # The entire point: a swap of #page must not be able to reach it.
        body = self.client.get("/ui", headers=_HEADERS).text
        self.assertIn('id="page"', body)
        self.assertGreater(body.index('id="player-audio"'),
                           body.index("</main>"))

    def test_the_player_script_is_cache_busted(self):
        # Served through static_url, or every deploy ships a stale player.
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertRegex(r.text, r'src="/static/player\.js\?v=[^"]+"')

    def test_the_login_page_has_no_player(self):
        r = self.client.get("/login")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<h1>Sign in</h1>", r.text)
        self.assertNotIn("player-audio", r.text)

    def test_a_tracks_panel_no_longer_carries_its_own_audio(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 one.mp3", "02 two.flac"))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("album-tracks-panel", r.text)
        self.assertNotIn("<audio", r.text)
        self.assertNotIn("data-stream-base", r.text)

    def test_track_rows_carry_their_relpath_and_album(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn('data-path="01 one.mp3"', r.text)
        self.assertIn(f'data-album-id="{album_id}"', r.text)

    def test_a_multi_disc_row_carries_its_subfolder(self):
        self._enable()
        album_id = self._album("Discs", 2001, 4,
                               files=("CD1/01 a.mp3", "CD2/01 b.mp3"))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn('data-path="CD1/01 a.mp3"', r.text)
        self.assertIn('data-path="CD2/01 b.mp3"', r.text)

    def test_the_panel_offers_play_and_queue_for_the_whole_album(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn('data-seed="album"', r.text)
        self.assertIn('data-enqueue="1"', r.text)

    def test_the_panel_shows_a_duration_when_the_album_is_indexed(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Mysterons", "Portishead", 1, 1, 274)])])
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn("4:34", r.text)
        self.assertIn("Mysterons", r.text)

    def test_an_unindexed_panel_shows_filenames_and_no_duration(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn("01 one.mp3", r.text)
        self.assertNotIn("listen-dur", r.text)

    def test_the_panel_orders_by_disc_and_track_when_indexed(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1,
                               files=("01 one.mp3", "02 two.flac"))
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Later", None, 1, 9, None),
            ("02 two.flac", "Earlier", None, 1, 2, None)])])
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertLess(r.text.index("Earlier"), r.text.index("Later"))

    def test_expand_all_still_renders_playable_panels(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/artists/{self.aid}/albums?tracks=all",
                            headers=_HEADERS)
        self.assertIn('data-path="01 one.mp3"', r.text)
        self.assertNotIn("<audio", r.text)


class DiscoverySurfacesTest(_MusicRootFixture):
    """The seed buttons, and the Tracks section of the topbar search.

    One [data-seed] markup shape everywhere, all handled by the player's
    single delegated listener.
    """

    def test_the_album_row_offers_play_and_queue(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertIn('data-seed="album"', r.text)
        self.assertIn('data-enqueue="1"', r.text)

    def test_the_artist_page_offers_play_all_and_shuffle(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertIn('data-seed="artist"', r.text)
        self.assertIn('data-shuffle="1"', r.text)

    def test_the_library_offers_a_random_album(self):
        self._enable()
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertIn('data-seed="random"', r.text)

    def test_the_genres_page_offers_play_genre(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        album_id = next(a["id"] for a in self.db.get_albums_for_artist(self.aid))
        self.db.set_album_genres_bulk([(album_id, ["Trip Hop"])])
        r = self.client.get("/ui/genres", headers=_HEADERS)
        self.assertIn('data-seed="genre"', r.text)
        self.assertIn('data-genre="Trip Hop"', r.text)

    def test_the_genre_play_button_is_not_nested_in_the_chip_anchor(self):
        # A <button> inside an <a> is invalid HTML and browsers reparse it.
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        album_id = next(a["id"] for a in self.db.get_albums_for_artist(self.aid))
        self.db.set_album_genres_bulk([(album_id, ["Trip Hop"])])
        r = self.client.get("/ui/genres", headers=_HEADERS)
        chip = re.search(r'<a class="genre-chip".*?</a>', r.text, re.S).group(0)
        self.assertNotIn("<button", chip)

    def test_the_related_section_seeds_from_the_page_artist(self):
        # The fragment is rendered standalone, where there is no `artist` in
        # context — so the id is passed explicitly or the button vanishes.
        self._enable()
        # A distinct sid: _artist defaults to "1", and a second call with
        # the same one returns the EXISTING artist -- which get_owned_related
        # then correctly excludes as the seed itself.
        self._artist("Massive Attack", sid="2")
        self.db.replace_artist_similar(
            self.aid, [{"name": "Massive Attack", "mbid": None}])
        r = self.client.get(f"/ui/artists/{self.aid}/related", headers=_HEADERS)
        self.assertIn('data-seed="similar"', r.text)
        self.assertIn(f'data-artist-id="{self.aid}"', r.text)

    def test_the_album_row_offers_play_next(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertIn(f'data-album-id="{album_id}" data-next="1"', r.text)

    def test_the_tracks_panel_offers_play_next(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertIn('data-next="1"', r.text)
        self.assertIn("Play next", r.text)

    def test_the_artist_page_offers_queue_all(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertRegex(
            r.text, r'data-seed="artist"[^>]*data-enqueue="1"[^>]*>Queue all<')

    def test_the_related_section_offers_queue_similar(self):
        self._enable()
        self._artist("Massive Attack", sid="2")
        self.db.replace_artist_similar(
            self.aid, [{"name": "Massive Attack", "mbid": None}])
        r = self.client.get(f"/ui/artists/{self.aid}/related", headers=_HEADERS)
        self.assertRegex(
            r.text, r'data-seed="similar"[^>]*data-enqueue="1"[^>]*>Queue similar<')

    def test_the_genres_page_offers_queue_genre(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        album_id = next(a["id"] for a in self.db.get_albums_for_artist(self.aid))
        self.db.set_album_genres_bulk([(album_id, ["Trip Hop"])])
        r = self.client.get("/ui/genres", headers=_HEADERS)
        self.assertIn('aria-label="Queue Trip Hop"', r.text)
        chip = re.search(r'<a class="genre-chip".*?</a>', r.text, re.S).group(0)
        self.assertNotIn("<button", chip)

    def test_every_seed_control_hides_when_the_collection_is_down(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        with patch.object(web, "_downloads_enabled", return_value=False):
            for path in ("/ui", "/ui/genres", f"/ui/artists/{self.aid}"):
                with self.subTest(page=path):
                    r = self.client.get(path, headers=_HEADERS)
                    self.assertEqual(r.status_code, 200)
                    self.assertNotIn("data-seed", r.text)

    # --- the Tracks search section ----------------------------------------

    def test_the_search_partial_has_a_tracks_section(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Mysterons", "Portishead", 1, 1, 305)])])
        r = self.client.get("/ui/partials/search", params={"q": "mysterons"},
                            headers=_HEADERS)
        self.assertIn("Tracks", r.text)
        self.assertIn('data-path="01 one.mp3"', r.text)
        self.assertIn(f'data-album-id="{album_id}"', r.text)

    def test_a_track_hit_seeds_its_album_so_it_plays_in_context(self):
        # data-album-id as well as data-path: a search result should play
        # the record it belongs to, not a queue of one.
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Mysterons", "Portishead", 1, 1, 305)])])
        r = self.client.get("/ui/partials/search", params={"q": "mysterons"},
                            headers=_HEADERS)
        hit = re.search(r'<button[^>]*search-hit--play[^>]*>', r.text).group(0)
        self.assertIn("data-album-id", hit)
        self.assertIn("data-path", hit)

    def test_a_search_with_no_track_hits_omits_the_section(self):
        self._enable()
        r = self.client.get("/ui/partials/search",
                            params={"q": "zzzznothing"}, headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("search-panel", r.text)
        self.assertNotIn(">Tracks<", r.text)

    def test_tracks_are_hidden_when_the_collection_is_unreachable(self):
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        self.db.set_album_track_tags_bulk([(album_id, [
            ("01 one.mp3", "Mysterons", "Portishead", 1, 1, 305)])])
        with patch.object(web, "_downloads_enabled", return_value=False):
            r = self.client.get("/ui/partials/search",
                                params={"q": "mysterons"}, headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("search-panel", r.text)
        self.assertNotIn(">Tracks<", r.text)

    def test_an_unindexed_collection_still_searches_artists_and_albums(self):
        self._enable()
        self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get("/ui/partials/search", params={"q": "dummy"},
                            headers=_HEADERS)
        self.assertIn("Albums", r.text)


class BoostedShellTest(_MusicRootFixture):
    """hx-boost turns navigation into a swap of #page alone, so the topbar
    and the player below <main> are never re-parsed and playback survives
    moving around the app."""

    def test_the_shell_is_boosted(self):
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertIn('hx-boost="true"', r.text)
        self.assertIn('id="page"', r.text)

    def test_the_body_carries_no_inherited_target_or_select(self):
        """This asserted hx-target/hx-select on <body> until a browser
        drive showed what that does: htmx INHERITS them, and 34 of this
        app's ~99 hx-get/hx-post elements carry no hx-target because they
        mean "swap myself" — so the first status poll swapped its own
        response into #page and blanked the page.

        The retarget is scoped to boosted requests in JS instead. Keep the
        attributes off the body.
        """
        r = self.client.get("/ui", headers=_HEADERS)
        body_tag = re.search(r"<body[^>]*>", r.text).group(0)
        self.assertIn('hx-boost="true"', body_tag)
        self.assertNotIn("hx-target", body_tag)
        self.assertNotIn("hx-select", body_tag)

    def test_the_boosted_retarget_hook_is_present_and_scoped(self):
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertIn("htmx:beforeSwap", r.text)
        # Scoped, or it would hijack every partial swap in the app.
        self.assertIn("boosted", r.text)

    def test_a_partial_still_targets_itself(self):
        # The regression the body attributes caused: a load-triggered
        # fragment must carry no inherited target that would redirect its
        # swap into #page.
        r = self.client.get("/ui", headers=_HEADERS)
        strip = re.search(
            r'<div[^>]*hx-get="/ui/partials/status-strip"[^>]*>', r.text)
        self.assertIsNotNone(strip)
        self.assertNotIn("#page", strip.group(0))

    def test_the_logout_form_opts_out(self):
        # Signing out must be a real navigation, not a swap that leaves
        # the signed-in shell on screen.
        r = self.client.get("/ui", headers=_HEADERS)
        form = re.search(r'<form[^>]*action="/logout"[^>]*>', r.text).group(0)
        self.assertIn('hx-boost="false"', form)

    def test_the_download_confirm_anchor_opts_out(self):
        # A boosted anchor AJAXes the response into the page instead of
        # saving the file.
        self._enable()
        album_id = self._album("Dummy", 1994, 1, files=("01 one.mp3",))
        r = self.client.get(f"/ui/albums/{album_id}/download/preview",
                            headers=_HEADERS)
        anchor = re.search(r"<a[^>]*download[^>]*>", r.text)
        self.assertIsNotNone(anchor, r.text[:400])
        self.assertIn('hx-boost="false"', anchor.group(0))

    def test_the_wanted_export_anchor_opts_out(self):
        # The export link only renders when something is wanted.
        album_id = self._album("Dummy", 1994, 1, files=None, own=False)
        self.db.set_album_wanted(album_id, True)
        r = self.client.get("/ui/queue", headers=_HEADERS)
        anchor = re.search(r'<a class="wanted-export"[^>]*>', r.text)
        self.assertIsNotNone(anchor, "the queue page renders no export link")
        self.assertIn('hx-boost="false"', anchor.group(0))

    def test_a_boosted_request_still_returns_the_whole_document(self):
        # hx-select pulls #page out of a full page, so the server is
        # unchanged and a JS-less browser still works.
        r = self.client.get("/ui", headers={**_HEADERS, "HX-Request": "true",
                                            "HX-Boosted": "true"})
        self.assertIn("<!doctype html>", r.text.lower())
        self.assertIn('id="page"', r.text)
        self.assertIn('id="player-audio"', r.text)

    def test_every_page_the_nav_links_to_carries_the_swap_target(self):
        # A page whose content block does not land inside #page would be
        # swapped into oblivion by a boosted link.
        for path in ("/ui", "/ui/queue", "/ui/genres", "/ui/add",
                     "/ui/recommendations", "/ui/downloader", "/ui/settings",
                     "/ui/scan", "/ui/imports", "/ui/download-log"):
            with self.subTest(page=path):
                r = self.client.get(path, headers=_HEADERS)
                self.assertEqual(r.status_code, 200)
                self.assertIn('id="page"', r.text)


class PageScriptHygieneTest(unittest.TestCase):
    """Every page script must register through onPage.

    hx-boost swaps #page alone, so a listener bound to `document` or
    `document.body` by a page template survives the swap and registers
    again on the next visit: duplicate delegated handlers fire twice per
    click, a leaked setInterval polls forever, and a leaked EventSource
    holds a proxied server thread open. All three are silent, so this is a
    structural guard rather than a behavioural one — a seventh page script
    cannot quietly skip the convention.
    """

    _PAGE_SCRIPTS = (
        "_queue_scripts.html", "downloader.html", "empty_artists.html",
        "artist_detail.html", "library.html", "genres.html",
    )

    def _read(self, name):
        return Path("templates", name).read_text(encoding="utf-8")

    def test_every_page_script_registers_through_onpage(self):
        offenders = [n for n in self._PAGE_SCRIPTS
                     if "<script" in self._read(n)
                     and "onPage(" not in self._read(n)]
        self.assertEqual(offenders, [])

    def test_no_page_script_binds_to_document_outside_onpage(self):
        # The specific hazard: a bare document/body listener registered at
        # script top level rather than inside an onPage setup.
        for name in self._PAGE_SCRIPTS:
            body = self._read(name)
            with self.subTest(template=name):
                self.assertNotIn("document.addEventListener", body.split(
                    "onPage(")[0])
                self.assertNotIn("document.body.addEventListener",
                                 body.split("onPage(")[0])

    def test_the_teardown_returners_remove_what_they_added(self):
        # A teardown that calls removeEventListener with a fresh anonymous
        # function removes nothing, so every removal must name a function.
        import re as _re
        for name in self._PAGE_SCRIPTS:
            for call in _re.findall(r"removeEventListener\(([^)]*)\)",
                                    self._read(name)):
                with self.subTest(template=name, call=call):
                    self.assertNotIn("function", call)

    def test_the_onpage_helper_is_in_the_shell(self):
        body = Path("templates", "base.html").read_text(encoding="utf-8")
        self.assertIn("window.onPage", body)


class MmssFilterTest(unittest.TestCase):
    def test_it_formats_minutes_and_seconds(self):
        self.assertEqual(web._mmss(274), "4:34")
        self.assertEqual(web._mmss(59), "0:59")
        self.assertEqual(web._mmss(600), "10:00")

    def test_unknown_is_empty_not_zero(self):
        # An unindexed track has no duration, and "0:00" would read as a
        # real one — the same distinction m041 keeps by storing NULL.
        self.assertEqual(web._mmss(None), "")
        self.assertEqual(web._mmss(0), "")

class _FakeAgentResponse:
    def __init__(self, status_code, body=b""):
        self.status_code = status_code
        self._body = body
        self.closed = False

    def iter_content(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    def close(self):
        self.closed = True


class _FakeAgentSession:
    """Stands in for a real collection agent: serves an in-memory
    {root_relative_path: bytes} map and honors a single Range request exactly
    as collection_agent does, so the download/stream endpoints exercise the
    full remote proxy path without a live agent."""

    def __init__(self, files):
        self.files = files

    def get(self, url, params=None, headers=None, stream=False, timeout=None):
        if url.endswith("/health"):
            return _FakeAgentResponse(200)
        data = self.files.get((params or {}).get("path"))
        if data is None:
            return _FakeAgentResponse(404)
        rng = (headers or {}).get("Range")
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)$", rng)
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else len(data) - 1
            return _FakeAgentResponse(206, data[start:end + 1])
        return _FakeAgentResponse(200, data)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class RemoteCollectionTest(_RouteFixture):
    """End-to-end remote mode: listings come from the DB manifest and bytes
    stream through the (faked) agent. Proves the endpoint -> RemoteStorage ->
    agent wiring, Range pass-through for audition, and the download_log audit
    across the proxy boundary."""

    def setUp(self):
        super().setUp()
        self._saved_mode = storage._MODE
        storage.configure("remote")
        self.db.set_setting("config.SEEKR_COLLECTION_URL", "http://agent:8266")
        self.db.set_setting("config.SEEKR_COLLECTION_KEY", "k")
        self.aid = self._artist("Portishead")
        self.db.upsert_albums(self.aid, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]
        self.db.set_owned(self.album_id, True, path="Portishead/Dummy (1994)")
        self.db.set_album_files_bulk([(self.album_id, [
            ("01 one.mp3", 10, 1_000_000_000.0),
            ("cover.jpg", 3, 1_000_000_000.0),
        ])])
        base = "Portishead/Dummy (1994)"
        self.agent = _FakeAgentSession({
            f"{base}/01 one.mp3": b"0123456789",
            f"{base}/cover.jpg": b"\xff\xd8\xff",
        })
        self._sess_patch = patch.object(
            storage, "_get_session", return_value=self.agent)
        self._sess_patch.start()

    def tearDown(self):
        self._sess_patch.stop()
        storage.configure(self._saved_mode)
        super().tearDown()

    def test_album_download_streams_through_agent(self):
        r = self.client.get(
            f"/ui/albums/{self.album_id}/download", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            self.assertEqual(sorted(zf.namelist()),
                             ["Dummy (1994)/01 one.mp3", "Dummy (1994)/cover.jpg"])
            self.assertEqual(zf.read("Dummy (1994)/01 one.mp3"), b"0123456789")
        # The audit row still lands with the manifest-derived planned size.
        rows = self.db.list_download_log()
        self.assertEqual(rows[0]["kind"], "album")
        self.assertEqual(rows[0]["planned_bytes"], 13)

    def test_loose_file_download_through_agent(self):
        r = self.client.get(
            f"/ui/albums/{self.album_id}/download/file?index=0", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"0123456789")
        self.assertEqual(r.headers["content-length"], "10")

    def test_audition_stream_range_passes_through(self):
        r = self.client.get(
            f"/ui/albums/{self.album_id}/stream?index=0",
            headers={**_HEADERS, "Range": "bytes=2-5"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"2345")
        self.assertEqual(r.headers["content-range"], "bytes 2-5/10")

    def test_preview_size_from_manifest_no_agent_call(self):
        # The size preview reads the manifest only — the agent is never hit for
        # listing/sizes (its map has no /read for a preview).
        r = self.client.get(
            f"/ui/albums/{self.album_id}/download/preview", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("13 bytes", r.text)
        self.assertIn("2 files", r.text)

    def test_offline_agent_degrades_availability(self):
        # An unreachable agent reads as unavailable (so _downloads_enabled hides
        # the links), while the metadata page still renders — listings are
        # DB-side. available() must never raise.
        import requests
        storage._health.clear()
        with patch.object(self.agent, "get",
                          side_effect=requests.ConnectionError("x")):
            store = storage.get_storage(self.db)
            self.assertFalse(store.available())
        # The artist page still renders despite the collection host being down.
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)


class DownloadPlanCacheTest(unittest.TestCase):
    """Direct coverage of the _stash_plan/_take_plan TTL + eviction semantics
    that the end-to-end DownloadTest can't easily force (no httpx needed)."""

    def _app(self):
        return SimpleNamespace(state=SimpleNamespace(download_plans={}))

    def _members(self, tag):
        return [(f"{tag}/01.mp3", Path(f"/music/{tag}/01.mp3"))]

    def test_take_returns_stashed_members_then_single_use(self):
        app = self._app()
        members = self._members("a")
        tok = web._stash_plan(app, "album", 7, members)
        self.assertEqual(web._take_plan(app, tok, "album", 7), members)
        # Popped on first take: a second take misses (caller walks fresh).
        self.assertIsNone(web._take_plan(app, tok, "album", 7))

    def test_take_none_token_is_a_miss(self):
        app = self._app()
        self.assertIsNone(web._take_plan(app, None, "album", 7))

    def test_take_rejects_kind_or_id_mismatch(self):
        app = self._app()
        tok = web._stash_plan(app, "album", 7, self._members("a"))
        # Wrong kind/id is a miss — and consumes the token, since _take_plan
        # pops before it validates.
        self.assertIsNone(web._take_plan(app, tok, "artist", 7))
        self.assertIsNone(web._take_plan(app, tok, "album", 7))

    def test_take_expires_after_ttl(self):
        app = self._app()
        members = self._members("a")
        clock = {"t": 500.0}
        with patch.object(web.time, "monotonic", side_effect=lambda: clock["t"]):
            tok = web._stash_plan(app, "album", 7, members)
            # Just inside the window: still a hit.
            clock["t"] = 500.0 + web._PLAN_TTL - 1
            self.assertEqual(web._take_plan(app, tok, "album", 7), members)
            # A fresh plan, now aged past the TTL: miss.
            tok2 = web._stash_plan(app, "album", 7, members)
            clock["t"] += web._PLAN_TTL + 1
            self.assertIsNone(web._take_plan(app, tok2, "album", 7))

    def test_stash_prunes_expired_entries(self):
        app = self._app()
        clock = {"t": 0.0}
        with patch.object(web.time, "monotonic", side_effect=lambda: clock["t"]):
            stale = web._stash_plan(app, "album", 1, self._members("old"))
            # A later stash, past the first one's TTL, prunes the stale entry.
            clock["t"] = web._PLAN_TTL + 1
            web._stash_plan(app, "album", 2, self._members("new"))
            self.assertNotIn(stale, app.state.download_plans)
            self.assertEqual(len(app.state.download_plans), 1)

    def test_stash_evicts_oldest_over_cap(self):
        app = self._app()
        clock = {"t": 1000.0}
        with patch.object(web.time, "monotonic", side_effect=lambda: clock["t"]):
            tokens = []
            for i in range(web._PLAN_MAX):
                clock["t"] = 1000.0 + i
                tokens.append(
                    web._stash_plan(app, "album", i, self._members(str(i))))
            self.assertEqual(len(app.state.download_plans), web._PLAN_MAX)
            # One more over the cap evicts the oldest (i=0), not the newest.
            clock["t"] = 1000.0 + web._PLAN_MAX
            newtok = web._stash_plan(app, "album", 999, self._members("new"))
            self.assertEqual(len(app.state.download_plans), web._PLAN_MAX)
            self.assertIsNone(web._take_plan(app, tokens[0], "album", 0))
            self.assertIsNotNone(web._take_plan(app, newtok, "album", 999))


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class DisabledAccountTest(_RouteFixture):
    """Disabling an account: login is refused with the generic message, a live
    session is revoked on its next request, and the last enabled admin is
    protected from being suspended. UI toggle + JSON API both covered."""

    def setUp(self):
        super().setUp()
        # Session cookies are Secure; serve over https so they replay.
        self.client.base_url = "https://testserver"
        self.admin_id = self.db.create_user(
            "admin", webauth.hash_password("adminpass1"), "admin", "Admin"
        )
        self.user_id = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "user", "Bob"
        )

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def _login(self, username, password):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )

    # --- login gate -------------------------------------------------------

    def test_disabled_user_cannot_log_in(self):
        self.db.set_user_disabled(self.user_id, True)
        r = self._login("bob", "bobpass1234")
        self.assertEqual(r.status_code, 401)
        # Generic message — does not reveal the account is merely disabled.
        self.assertIn("Incorrect username or password", r.text)
        self.assertNotIn("disabled", r.text.lower())

    def test_reenabled_user_can_log_in_again(self):
        self.db.set_user_disabled(self.user_id, True)
        self.assertEqual(self._login("bob", "bobpass1234").status_code, 401)
        self.db.set_user_disabled(self.user_id, False)
        self.assertEqual(self._login("bob", "bobpass1234").status_code, 303)

    # --- live-session revocation -----------------------------------------

    def test_live_session_revoked_on_next_request_after_disable(self):
        self.assertEqual(self._login("bob", "bobpass1234").status_code, 303)
        # Session is live before the disable.
        self.assertEqual(self.client.get("/ui").status_code, 200)
        self.db.set_user_disabled(self.user_id, True)
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    # --- UI toggle --------------------------------------------------------

    def test_ui_toggle_disables_and_enables(self):
        with self._no_csrf():
            r = self.client.post(
                f"/ui/users/{self.user_id}/disabled",
                headers=_HEADERS, data={"disabled": "1"},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user(self.user_id)["disabled"], 1)
        with self._no_csrf():
            self.client.post(
                f"/ui/users/{self.user_id}/disabled",
                headers=_HEADERS, data={"disabled": "0"},
                follow_redirects=False,
            )
        self.assertEqual(self.db.get_user(self.user_id)["disabled"], 0)

    def test_ui_cannot_disable_only_enabled_admin(self):
        with self._no_csrf():
            r = self.client.post(
                f"/ui/users/{self.admin_id}/disabled",
                headers=_HEADERS, data={"disabled": "1"},
            )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.get_user(self.admin_id)["disabled"], 0)

    def test_ui_can_disable_admin_when_another_enabled_admin_exists(self):
        other = self.db.create_user(
            "admin2", webauth.hash_password("adminpass2"), "admin", "Admin2"
        )
        with self._no_csrf():
            r = self.client.post(
                f"/ui/users/{self.admin_id}/disabled",
                headers=_HEADERS, data={"disabled": "1"},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user(self.admin_id)["disabled"], 1)
        self.assertEqual(self.db.get_user(other)["disabled"], 0)

    # --- JSON API ---------------------------------------------------------

    def test_api_disable_and_clean_user_exposes_state(self):
        r = self.client.put(
            f"/users/{self.user_id}/disabled",
            headers=_HEADERS, json={"disabled": True},
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["disabled"])
        listed = {u["username"]: u for u in
                  self.client.get("/users", headers=_HEADERS).json()}
        self.assertTrue(listed["bob"]["disabled"])
        self.assertFalse(listed["admin"]["disabled"])

    def test_api_cannot_disable_only_enabled_admin(self):
        r = self.client.put(
            f"/users/{self.admin_id}/disabled",
            headers=_HEADERS, json={"disabled": True},
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.db.get_user(self.admin_id)["disabled"], 0)

    def test_api_delete_guard_uses_enabled_admin_count(self):
        # One enabled + one disabled admin: deleting the enabled one would
        # strand the instance with zero usable admins, so it must be refused.
        other = self.db.create_user(
            "admin2", webauth.hash_password("adminpass2"), "admin", "Admin2"
        )
        self.db.set_user_disabled(other, True)
        r = self.client.delete(f"/users/{self.admin_id}", headers=_HEADERS)
        self.assertEqual(r.status_code, 409)
        self.assertIsNotNone(self.db.get_user(self.admin_id))


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ForcedPasswordChangeTest(_RouteFixture):
    """Temporary passwords: an account an admin set up (or reset) must choose
    its own password before it can reach anything else, and a temporary
    password that sat unused too long stops working at sign-in."""

    _SET = "/ui/account/set-password"

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"
        self.admin_id = self.db.create_user(
            "admin", webauth.hash_password("adminpass1"), "admin", "Admin"
        )
        self.dl_id = self.db.create_user(
            "dl", webauth.hash_password("temppass1"), "downloader", "Downie",
            temporary=True,
        )

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def _login(self, username, password):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )

    def _csrf(self):
        r = self.client.get(self._SET)
        self.assertEqual(r.status_code, 200)
        m = re.search(r'name="csrf" value="([^"]+)"', r.text)
        self.assertIsNotNone(m, "set-password page carries no CSRF field")
        return m.group(1)

    def _set(self, password, confirm, csrf=None):
        return self.client.post(
            self._SET,
            data={"password": password, "confirm": confirm,
                  "csrf": csrf if csrf is not None else self._csrf()},
            follow_redirects=False,
        )

    def test_login_with_temp_redirects_to_set_password(self):
        r = self._login("dl", "temppass1")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui/account/set-password")

    def test_must_change_session_blocked_everywhere(self):
        self.db.create_user("u", webauth.hash_password("temppass2"), "user",
                            "You", temporary=True)
        self.db.create_user("a2", webauth.hash_password("temppass3"), "admin",
                            "Admin2", temporary=True)
        for username, password in (("dl", "temppass1"), ("u", "temppass2"),
                                   ("a2", "temppass3")):
            self.client.cookies.clear()
            self.assertEqual(self._login(username, password).status_code, 303,
                             username)
            r = self.client.get("/ui", follow_redirects=False)
            self.assertEqual(r.status_code, 303, username)
            self.assertEqual(r.headers["location"], self._SET, username)
            # A polling fragment must never get a 303 (htmx would paste the
            # set-password page into the fragment and poll again).
            r = self.client.get("/ui/partials/artists",
                                headers={"HX-Request": "true"},
                                follow_redirects=False)
            self.assertEqual(r.status_code, 401, username)
            self.assertEqual(r.headers.get("HX-Redirect"), self._SET, username)
            with self._no_csrf():
                r = self.client.post("/ui/account/email",
                                     data={"email": "x@example.com"},
                                     follow_redirects=False)
            self.assertEqual(r.status_code, 403, username)
            # The JSON API with a session is refused too.
            r = self.client.get("/artists", follow_redirects=False)
            self.assertEqual(r.status_code, 403, username)
            # The page itself stays reachable.
            self.assertEqual(self.client.get(self._SET).status_code, 200,
                             username)

    def test_logout_allowed_while_must_change(self):
        self._login("dl", "temppass1")
        csrf = self._csrf()
        r = self.client.post("/logout", data={"csrf": csrf},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/login")
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    def test_set_password_page_offers_sign_out(self):
        self._login("dl", "temppass1")
        body = self.client.get(self._SET).text
        self.assertIn('action="/logout"', body)

    def test_set_password_rejects_same_as_temp_short_and_mismatch(self):
        self._login("dl", "temppass1")
        r = self._set("temppass1", "temppass1")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Choose a password different from the temporary one.",
                      r.text)
        r = self._set("short", "short")
        self.assertEqual(r.status_code, 400)
        r = self._set("newpass123", "newpass124")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.get_user(self.dl_id)["must_change_password"], 1)

    def test_set_password_bad_csrf_refused(self):
        self._login("dl", "temppass1")
        r = self._set("newpass123", "newpass123", csrf="nope")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.db.get_user(self.dl_id)["must_change_password"], 1)

    def test_set_password_success_clears_flag_and_unlocks(self):
        self._login("dl", "temppass1")
        r = self._set("newpass123", "newpass123")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")
        row = self.db.get_user(self.dl_id)
        self.assertEqual(row["must_change_password"], 0)
        self.assertIsNone(row["temp_password_set_at"])
        self.assertTrue(webauth.verify_password("newpass123",
                                                row["password_hash"]))
        # Same session, still signed in (its fingerprint was refreshed).
        self.assertEqual(self.client.get("/ui").status_code, 200)
        # And the page now just bounces to the Library.
        r = self.client.get(self._SET, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")

    def test_set_password_success_sends_notice_when_mail_and_email(self):
        self.db.update_user_email(self.dl_id, "dl@example.com")
        self._login("dl", "temppass1")
        cfg = object()
        with patch.object(web.mailer, "load_config", return_value=cfg), \
                patch.object(web.mailer, "send_in_background") as send:
            r = self._set("newpass123", "newpass123")
        self.assertEqual(r.status_code, 303)
        send.assert_called_once()
        args = send.call_args.args
        self.assertIs(args[0], cfg)
        self.assertEqual(args[1], "dl@example.com")
        self.assertEqual(args[2], "Your Seekr password was changed")

    def test_set_password_no_notice_without_email(self):
        self._login("dl", "temppass1")
        with patch.object(web.mailer, "load_config", return_value=object()), \
                patch.object(web.mailer, "send_in_background") as send:
            self._set("newpass123", "newpass123")
        send.assert_not_called()

    def test_expired_temp_password_generic_401(self):
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with self.db._tx() as conn:
            conn.execute("UPDATE users SET temp_password_set_at = ? WHERE id = ?",
                         (old, self.dl_id))
        r = self._login("dl", "temppass1")
        self.assertEqual(r.status_code, 401)
        self.assertIn("Incorrect username or password", r.text)
        # base.html's script comments say "expired" (the session one), so
        # check the visible error, and that the whole page is byte-for-byte
        # the wrong-password page.
        errors = re.findall(r'<p class="error">(.*?)</p>', r.text, re.S)
        self.assertEqual(errors, ["Incorrect username or password."])
        self.assertNotIn("expired", errors[0].lower())
        wrong = self._login("dl", "wrongpass1")
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(r.text, wrong.text)

    def test_admin_create_and_set_password_mark_temporary(self):
        with self._no_csrf():
            r = self.client.post(
                "/ui/users/create", headers=_HEADERS,
                data={"username": "newbie", "name": "Newbie",
                      "password": "startpass1", "role": "downloader"},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        row = self.db.get_user_by_username("newbie")
        self.assertEqual(row["must_change_password"], 1)
        self.assertIsNotNone(row["temp_password_set_at"])
        bob = self.db.create_user("bob", webauth.hash_password("bobpass123"),
                                  "user", "Bob")
        self.assertEqual(self.db.get_user(bob)["must_change_password"], 0)
        with self._no_csrf():
            r = self.client.post(
                f"/ui/users/{bob}/password", headers=_HEADERS,
                data={"password": "resetpass1"}, follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user(bob)["must_change_password"], 1)

    def test_admin_set_own_password_not_temporary(self):
        self.assertEqual(self._login("admin", "adminpass1").status_code, 303)
        with self._no_csrf():
            r = self.client.post(
                f"/ui/users/{self.admin_id}/password",
                data={"password": "adminpass2"}, follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        row = self.db.get_user(self.admin_id)
        self.assertEqual(row["must_change_password"], 0)
        self.assertTrue(webauth.verify_password("adminpass2",
                                                row["password_hash"]))
        # Still signed in, and not gated.
        self.assertEqual(self.client.get("/ui").status_code, 200)

    def test_api_create_temporary_default_and_opt_out(self):
        r = self.client.post("/users", headers=_HEADERS, json={
            "username": "apitemp", "password": "apipass12",
            "role": "downloader", "name": "Api Temp"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(
            self.db.get_user_by_username("apitemp")["must_change_password"], 1)
        r = self.client.post("/users", headers=_HEADERS, json={
            "username": "apiperm", "password": "apipass12",
            "role": "downloader", "name": "Api Perm", "temporary": False})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(
            self.db.get_user_by_username("apiperm")["must_change_password"], 0)

    def test_api_set_password_temporary_default_and_opt_out(self):
        r = self.client.put(f"/users/{self.admin_id}/password",
                            headers=_HEADERS, json={"password": "apipass12"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_user(self.admin_id)["must_change_password"], 1)
        r = self.client.put(f"/users/{self.admin_id}/password",
                            headers=_HEADERS,
                            json={"password": "apipass13", "temporary": False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_user(self.admin_id)["must_change_password"], 0)

    def test_api_set_own_password_from_session_not_temporary(self):
        self.assertEqual(self._login("admin", "adminpass1").status_code, 303)
        r = self.client.put(f"/users/{self.admin_id}/password",
                            json={"password": "apipass12"})
        self.assertEqual(r.status_code, 200, r.text)
        row = self.db.get_user(self.admin_id)
        self.assertEqual(row["must_change_password"], 0)
        self.assertTrue(webauth.verify_password("apipass12",
                                                row["password_hash"]))
        # Fingerprint refreshed: same session, still in and not gated.
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 200)

    def test_api_set_other_password_from_session_stays_temporary(self):
        self.assertEqual(self._login("admin", "adminpass1").status_code, 303)
        r = self.client.put(f"/users/{self.dl_id}/password",
                            json={"password": "apipass12", "temporary": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.db.get_user(self.dl_id)["must_change_password"],
                         0)
        r = self.client.put(f"/users/{self.dl_id}/password",
                            json={"password": "apipass13"})
        self.assertEqual(self.db.get_user(self.dl_id)["must_change_password"],
                         1)

    def test_set_password_throttled(self):
        with patch.object(web, "_account_pw_throttle",
                          webauth.LoginThrottle(per_user=2)):
            self._login("dl", "temppass1")
            for _ in range(2):
                self.assertEqual(self._set("temppass1", "temppass1")
                                 .status_code, 400)
            r = self._set("temppass1", "temppass1")
            self.assertEqual(r.status_code, 429)
            self.assertTrue(r.headers.get("retry-after", "").isdigit())
            self.assertRegex(html.unescape(r.text),
                             r"Too many attempts — try again in \d+ seconds\.")
            # A good new password is refused while blocked.
            r = self._set("newpass123", "newpass123")
            self.assertEqual(r.status_code, 429)
        self.assertEqual(self.db.get_user(self.dl_id)["must_change_password"], 1)

    def test_api_key_without_session_unaffected(self):
        # The flag is on a row, not on a key caller: keyed API calls carry on.
        r = self.client.get("/artists", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)

    def test_existing_user_without_flag_unaffected(self):
        r = self._login("admin", "adminpass1")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")
        self.assertEqual(self.client.get("/ui").status_code, 200)
        r = self.client.get("/ui/partials/artists",
                            headers={"HX-Request": "true"},
                            follow_redirects=False)
        self.assertEqual(r.status_code, 200)
        r = self.client.get(self._SET, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class RoleAccessTest(_RouteFixture):
    """End-to-end role gating: a downloader session reaches only the Library
    and artist/download surface; admin pages bounce and mutations 403. Uses a
    real session login (no API key) so request.session.role drives the gate."""

    def setUp(self):
        super().setUp()
        # Session cookies are Secure (https-only); serve over https so the
        # TestClient stores and replays them. API-key tests don't need this.
        self.client.base_url = "https://testserver"
        self.db.create_user("admin", webauth.hash_password("adminpass1"), "admin", "Admin")
        self.db.create_user("dl", webauth.hash_password("dlpass1234"), "downloader", "Downie")

    def _login(self, username, password):
        r = self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def _owned_and_missing_artist(self):
        aid = self._artist("Pink Floyd")
        self.db.upsert_albums(aid, [
            {"title": "Animals", "year": 1977, "thumb": None,
             "release_type": "Album", "source": "discogs", "source_priority": 0,
             "discogs_master_id": 1, "mb_release_group_id": None,
             "deezer_album_id": None},
            {"title": "The Wall", "year": 1979, "thumb": None,
             "release_type": "Album", "source": "discogs", "source_priority": 0,
             "discogs_master_id": 2, "mb_release_group_id": None,
             "deezer_album_id": None},
        ])
        albums = self.db.get_albums_for_artist(aid)
        self.db.set_owned(albums[0]["id"], True)  # own exactly one
        return aid, albums

    def test_downloader_can_view_library(self):
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui")  # no API key — session is the auth
        self.assertEqual(r.status_code, 200)

    # --- forbidden GETs: who gets the bounce and who gets a 403 ------------
    #
    # A redirect is right for a navigation: the browser lands on the Library.
    # It is wrong for an htmx partial: htmx follows it and swaps a whole
    # Library page into the fragment's target -- and a load-triggered fragment
    # inside that page fires again. A downloader's Library did exactly that
    # with the status strip, ~11 requests a second, which is also enough for
    # CrowdSec's crawl scenario to ban the user's IP at the edge.

    def test_a_forbidden_htmx_partial_gets_403_not_a_bounce(self):
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui/partials/status-strip",
                            headers={"HX-Request": "true"},
                            follow_redirects=False)
        self.assertEqual(r.status_code, 403)

    def test_a_boosted_navigation_to_a_forbidden_page_still_bounces(self):
        # hx-boost sends HX-Request too; it is a navigation, and base.html's
        # beforeSwap follows wherever it lands.
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui/settings",
                            headers={"HX-Request": "true",
                                     "HX-Boosted": "true"},
                            follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")

    # --- no (or no longer a) session: the same partial-vs-navigation split --
    #
    # A 303 to /login is right for a navigation. For an htmx partial, htmx
    # follows it and pastes the sign-in page into the fragment -- a polling
    # fragment on every poll. HX-Redirect makes htmx navigate instead.

    def test_an_unauthenticated_htmx_partial_is_sent_to_sign_in(self):
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                r = self.client.request(method, "/ui/partials/status-strip",
                                        headers={"HX-Request": "true"},
                                        follow_redirects=False)
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.headers.get("HX-Redirect"), "/login")

    def test_an_unauthenticated_boosted_navigation_still_redirects(self):
        r = self.client.get("/ui/genres",
                            headers={"HX-Request": "true", "HX-Boosted": "true"},
                            follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    def test_a_revoked_session_htmx_partial_is_sent_to_sign_in(self):
        self._login("dl", "dlpass1234")
        self.db.delete_user(self.db.get_user_by_username("dl")["id"])
        r = self.client.get("/ui/partials/search", params={"q": "x"},
                            headers={"HX-Request": "true"},
                            follow_redirects=False)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.headers.get("HX-Redirect"), "/login")

    def test_a_plain_navigation_to_a_forbidden_page_still_bounces(self):
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui/settings", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")

    def test_downloader_blocked_from_admin_page_redirects(self):
        self._login("dl", "dlpass1234")
        for path in ("/ui/settings", "/ui/add", "/ui/sync", "/ui/users",
                     "/ui/download-log", "/ui/imports"):
            with self.subTest(path=path):
                r = self.client.get(path, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                self.assertIn("/ui", r.headers["location"])

    def test_admin_can_view_download_log(self):
        self._login("admin", "adminpass1")
        r = self.client.get("/ui/download-log")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Download log", r.text)

    def test_downloader_stats_forwards_selected_window(self):
        self._login("admin", "adminpass1")
        seen = {}

        def _fake_stats(base_url, api_key, *, window=None, **kw):
            seen["window"] = window
            # A full exists=True payload so the window tabs + overview render
            # (catches template errors in the new markup).
            return {
                "configured": True, "reachable": True, "ok": True, "exists": True,
                "window": window,
                "totals": {"imported": 3, "failed": 1, "needs_review": 0,
                           "bytes_downloaded": 1234},
                "quality": [], "peers": [], "imports": [], "review": [],
                "failures": [],
            }

        with patch.object(web.downloader, "stats", _fake_stats):
            r = self.client.get("/ui/partials/downloader-stats?window=30d")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen["window"], "30d")
        # The active tab is marked and the poll URL carries the window forward.
        self.assertIn('aria-selected="true"', r.text)
        self.assertIn("last 30 days", r.text)
        self.assertIn("downloader-stats?window=30d", r.text)
        # The retired run-centric UI is gone.
        self.assertNotIn("Recent runs", r.text)

    def test_needs_review_count_is_the_whole_queue_not_the_listed_page(self):
        # review_dir.albums is capped at the depth the caller asked for; the
        # panel's counter must read review_dir.total instead, or a backlog of
        # 900 parked albums reports as whatever the cap happened to be.
        self._login("admin", "adminpass1")

        def _fake_stats(base_url, api_key, *, window=None, **kw):
            return {
                "configured": True, "reachable": True, "ok": True,
                "exists": True, "window": window,
                "totals": {"imported": 3, "failed": 1, "needs_review": 5,
                           "bytes_downloaded": 1234},
                "quality": [], "peers": [], "imports": [], "review": [],
                "failures": [],
                "review_dir": {"configured": True, "total": 900, "albums": [
                    {"folder": f"Parked {i}", "files": 1, "audio_files": 1,
                     "bytes": 1, "parked_at": "2026-07-01T09:00:00"}
                    for i in range(25)]},
            }

        with patch.object(web.downloader, "stats", _fake_stats):
            r = self.client.get("/ui/partials/downloader-stats")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<strong>900</strong>", r.text)
        self.assertNotIn("<strong>25</strong>", r.text)

    def test_needs_review_count_falls_back_for_an_older_payload(self):
        # An older Soularr sends review_dir without `total`; the listing itself
        # is then the whole queue.
        self._login("admin", "adminpass1")

        def _fake_stats(base_url, api_key, *, window=None, **kw):
            return {
                "configured": True, "reachable": True, "ok": True,
                "exists": True, "window": window,
                "totals": {"imported": 3, "failed": 1, "needs_review": 5,
                           "bytes_downloaded": 1234},
                "quality": [], "peers": [], "imports": [], "review": [],
                "failures": [],
                "review_dir": {"configured": True, "albums": [
                    {"folder": "Parked", "files": 1, "audio_files": 1,
                     "bytes": 1, "parked_at": "2026-07-01T09:00:00"}]},
            }

        with patch.object(web.downloader, "stats", _fake_stats):
            r = self.client.get("/ui/partials/downloader-stats")
        self.assertIn("<strong>1</strong>", r.text)

    def _stats_with_totals(self, totals):
        def _fake_stats(base_url, api_key, *, window=None, **kw):
            return {
                "configured": True, "reachable": True, "ok": True,
                "exists": True, "window": window, "totals": totals,
                "quality": [], "peers": [], "imports": [], "review": [],
                "failures": [],
            }
        return _fake_stats

    def test_corrupt_downloads_shown_when_nonzero(self):
        self._login("admin", "adminpass1")
        totals = {"imported": 3, "failed": 1, "corrupt": 4, "bytes_downloaded": 1}
        with patch.object(web.downloader, "stats", self._stats_with_totals(totals)):
            r = self.client.get("/ui/partials/downloader-stats")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Corrupt downloads", r.text)
        self.assertIn("<strong>4</strong>", r.text)

    def test_corrupt_downloads_hidden_when_zero_or_absent(self):
        self._login("admin", "adminpass1")
        for totals in ({"imported": 3, "failed": 1, "corrupt": 0, "bytes_downloaded": 1},
                       {"imported": 3, "failed": 1, "bytes_downloaded": 1}):
            with patch.object(web.downloader, "stats", self._stats_with_totals(totals)):
                r = self.client.get("/ui/partials/downloader-stats")
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("Corrupt downloads", r.text)

    def test_downloader_stats_rejects_invalid_window(self):
        self._login("admin", "adminpass1")
        seen = {}

        def _fake_stats(base_url, api_key, *, window=None, **kw):
            seen["window"] = window
            return {"configured": False}

        with patch.object(web.downloader, "stats", _fake_stats):
            self.client.get("/ui/partials/downloader-stats?window=; DROP TABLE")
        # A bogus window never reaches the downloader — it falls back to default.
        self.assertEqual(seen["window"], "7d")

    def test_downloader_mutation_forbidden(self):
        aid, albums = self._owned_and_missing_artist()
        self._login("dl", "dlpass1234")
        r = self.client.post(
            f"/ui/albums/{albums[0]['id']}/own", data={"owned": "all"},
        )
        self.assertEqual(r.status_code, 403)
        # The mutation did not take effect.
        self.assertEqual(self.db.get_album(albums[0]["id"])["owned"], 1)

    def test_downloader_artist_page_owned_only_no_controls(self):
        aid, _ = self._owned_and_missing_artist()
        self._login("dl", "dlpass1234")
        r = self.client.get(f"/ui/artists/{aid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Animals", r.text)          # owned -> shown
        self.assertNotIn("The Wall", r.text)       # missing -> hidden
        self.assertNotIn("Want all missing", r.text)  # admin control hidden
        self.assertNotIn(">own<", r.text)             # own button hidden

    def test_downloader_albums_fragment_forces_owned(self):
        aid, _ = self._owned_and_missing_artist()
        self._login("dl", "dlpass1234")
        # Even explicitly asking for missing albums returns only owned ones.
        r = self.client.get(f"/ui/artists/{aid}/albums?owned=missing")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Animals", r.text)
        self.assertNotIn("The Wall", r.text)

    def test_downloader_non_owned_tracks_and_art_404(self):
        # ID enumeration must not reveal listings or covers of albums the
        # downloader can't see (the artist page forces the owned filter).
        aid, albums = self._owned_and_missing_artist()
        self._login("dl", "dlpass1234")
        owned_id, missing_id = albums[0]["id"], albums[1]["id"]
        self.assertEqual(
            self.client.get(f"/ui/albums/{owned_id}/tracks").status_code, 200
        )
        self.assertEqual(
            self.client.get(f"/ui/albums/{missing_id}/tracks").status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/ui/art/album/{missing_id}").status_code, 404
        )

    def test_downloader_download_route_not_role_blocked(self):
        aid, albums = self._owned_and_missing_artist()
        self._login("dl", "dlpass1234")
        # No music root configured -> 404, but crucially not a 403 role block.
        r = self.client.get(f"/ui/albums/{albums[0]['id']}/download")
        self.assertNotEqual(r.status_code, 403)

    def test_downloader_tracks_and_stream_not_role_blocked(self):
        # Auditioning owned albums is part of the downloader surface; the
        # default-deny allowlist must carry both audition routes.
        aid, albums = self._owned_and_missing_artist()
        self._login("dl", "dlpass1234")
        for path in (f"/ui/albums/{albums[0]['id']}/tracks",
                     f"/ui/albums/{albums[0]['id']}/stream?index=0",
                     f"/ui/albums/{albums[0]['id']}/download/track/preview"
                     "?index=0"):
            with self.subTest(path=path):
                r = self.client.get(path, follow_redirects=False)
                self.assertNotIn(r.status_code, (303, 403))

    def test_admin_can_reach_users_page(self):
        self._login("admin", "adminpass1")
        r = self.client.get("/ui/users")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Users", r.text)

    def test_empty_delete_removes_posted_ids_admin(self):
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")   # _RouteFixture helper; 0 albums
        with patch.object(web, "_csrf_value_ok", lambda request, token: True):
            r = self.client.post(
                "/ui/empty-artists/delete",
                data={"csrf": "x", "ids": [aid]},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_artist(aid))

    def test_empty_delete_takes_more_than_a_thousand_ids(self):
        # Every row posts its own `ids` checkbox, so a bucket past ~1,000 rows
        # tripped Starlette's default 1,000-field form cap: a 400 before the
        # handler ran, and nothing deleted.
        self._login("admin", "adminpass1")
        ids = [self._artist("Ghost %d" % n) for n in range(1500)]
        with patch.object(web, "_csrf_value_ok", lambda request, token: True):
            r = self.client.post(
                "/ui/empty-artists/delete",
                data={"csrf": "x", "ids": ids},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_artist(ids[0]))
        self.assertIsNone(self.db.get_artist(ids[-1]))

    def test_empty_sweeps_take_more_than_a_thousand_ids(self):
        # The shells form carries the same per-row checkboxes into its
        # add-to-Wanted button, and the Re-syncable form into its sweep.
        self._login("admin", "adminpass1")
        ids = list(range(1, 1501))
        for path in ("/ui/empty-artists/want", "/ui/empty-artists/sync-sweep"):
            with self.subTest(path=path):
                seen = []
                r = self._post_sweep(path, seen, ids=ids)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(seen[0][2], ids)

    def test_empty_delete_blocked_for_downloader(self):
        self._login("dl", "dlpass1234")
        r = self.client.post(
            "/ui/empty-artists/delete",
            data={"csrf": "x", "ids": [1]},
            follow_redirects=False,
        )
        # Default-deny allowlist bars the downloader before the route body.
        self.assertIn(r.status_code, (303, 403))

    @staticmethod
    def _sweep_stub(seen):
        """Stand-in for _run_empty_sweep recording the axes it was started
        with, so route tests can assert on the wiring alone."""
        def fake_run(sources, db, ids, *, resync, want_scope, popular_top_n):
            seen.append((resync, want_scope, list(ids), popular_top_n))
            return {"resync": resync, "want_scope": want_scope,
                    "popular_top_n": popular_top_n,
                    "processed": len(ids), "albums_synced": 0,
                    "albums_wanted": 0, "no_popularity": 0, "errors": 0,
                    "error_names": []}
        return fake_run

    def _post_sweep(self, path, seen, **fields):
        with patch.object(web, "_csrf_value_ok", lambda request, token: True), \
             patch.object(web, "_run_empty_sweep", self._sweep_stub(seen)):
            return self.client.post(path, data={"csrf": "x", **fields})

    def _default_top_n(self):
        """What the routes resolve when the form posts no usable top-N.
        Read from the setting rather than hardcoded, so changing the default
        doesn't silently rewrite what the assertions below mean."""
        return web._popular_default(self.db)

    def test_sync_sweep_starts_and_reports_admin(self):
        # The Re-syncable bucket has no controls: both axes are fixed.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep("/ui/empty-artists/sync-sweep", seen, ids=[aid])
        self.assertEqual(r.status_code, 200)
        # The BackgroundTask runs after the response is sent by TestClient.
        self.assertEqual(seen, [(True, "popular", [aid], self._default_top_n())])

    def test_want_defaults_to_popular_without_resync(self):
        # The shells bucket is a cheap metadata pass by default: no discography
        # pull and no whole-discography flood unless asked for.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep("/ui/empty-artists/want", seen, ids=[aid])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, [(False, "popular", [aid], self._default_top_n())])

    def test_want_resync_checkbox_opts_into_sync(self):
        # Ticked, the shells sweep runs the same path as the Re-syncable
        # bucket: sync_artist first, then the want step.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], resync="on")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, [(True, "popular", [aid], self._default_top_n())])

    def test_want_scope_all_reaches_the_runner(self):
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], want_scope="all")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, [(False, "all", [aid], self._default_top_n())])

    def test_want_scope_and_resync_are_independent(self):
        # The two controls are orthogonal — both set at once must both land.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep(
            "/ui/empty-artists/want", seen,
            ids=[aid], want_scope="all", resync="on")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, [(True, "all", [aid], self._default_top_n())])

    def test_unknown_want_scope_falls_back_to_popular(self):
        # A stale form or hand-rolled POST must not flood the Wanted page;
        # an unrecognised scope degrades to the cheaper one.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], want_scope="everything")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, [(False, "popular", [aid], self._default_top_n())])

    def test_shells_bucket_offers_scope_dropdown_and_unticked_resync(self):
        self._login("admin", "adminpass1")
        aid = self._artist("Shell")
        # A shell: lists a release, owns none.
        self.db.upsert_albums(aid, [{
            "title": "Unowned", "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        r = self.client.get("/ui/empty-artists")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Empty shells", r.text)
        self.assertIn("Shell", r.text)
        tag = re.search(r'<input[^>]*name="resync"[^>]*>', r.text)
        self.assertIsNotNone(tag, "shells bucket has no resync checkbox")
        self.assertIn('type="checkbox"', tag.group(0))
        # Opt-in, not opt-out: a resync costs minutes per artist through the
        # rate-limited proxy, so the box must never ship pre-ticked.
        self.assertNotIn("checked", tag.group(0))
        # The scope dropdown offers both scopes, defaulting to the cheaper.
        select = re.search(
            r'<select[^>]*name="want_scope"[^>]*>.*?</select>', r.text, re.S)
        self.assertIsNotNone(select, "shells bucket has no want_scope select")
        self.assertIn('<option value="popular" selected>', select.group(0))
        self.assertIn('<option value="all">', select.group(0))
        # Top-N rides alongside, prefilled from the setting like the importers'.
        num = re.search(r'<input[^>]*name="popular_top_n"[^>]*>', r.text, re.S)
        self.assertIsNotNone(num, "shells bucket has no popular_top_n input")
        self.assertIn('type="number"', num.group(0))
        self.assertIn('min="1"', num.group(0))
        self.assertIn('max="100"', num.group(0))
        self.assertIn('value="%d"' % self._default_top_n(), num.group(0))

    def test_buckets_render_collapsed_with_a_toggle_and_tally(self):
        # Hundreds of rows per bucket: the page opens as headers, and every
        # list — table and its action buttons — is behind its own toggle.
        self._login("admin", "adminpass1")
        self._artist("Ghost")   # phantom: 0 albums, no xref
        r = self.client.get("/ui/empty-artists")
        self.assertEqual(r.status_code, 200)
        section = re.search(
            r'<section class="env-section bucket collapsed">'
            r'(?:(?!</section>).)*?Phantom \(1\).*?</section>', r.text, re.S)
        self.assertIsNotNone(section, "phantom bucket is not a collapsed bucket")
        body = section.group(0)
        self.assertIn('class="link bucket-toggle"', body)
        self.assertIn('aria-expanded="false"', body)
        # The tally is the only pre-expansion answer to "how many will Delete
        # selected touch?", since every row ships checked.
        self.assertIn("1 selected", body)
        # The form sits inside the collapsible body, buttons included.
        self.assertLess(body.index('class="bucket__body"'),
                        body.index("Delete selected"))

    def test_top_n_reaches_the_runner(self):
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        r = self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], popular_top_n=25)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, [(False, "popular", [aid], 25)])
        self.assertIn("top 25 tracks", r.text)

    def test_out_of_range_top_n_falls_back_to_the_setting_default(self):
        # The importers' convention: anything outside 1-100 means "use the
        # default". 0 is what an absent field posts as — and the field IS
        # absent whenever the scope select has disabled it.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        default = self._default_top_n()
        for bad in (0, -5, 101):
            seen = []
            self._post_sweep(
                "/ui/empty-artists/want", seen, ids=[aid], popular_top_n=bad)
            self.assertEqual(
                seen, [(False, "popular", [aid], default)],
                "top_n=%r should have degraded to the default" % bad)

    def test_all_scope_summary_omits_the_top_n_sentence(self):
        # Nothing consults popularity under the whole-discography scope, so
        # reporting a top-N there would describe work that never happened.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        self._post_sweep(
            "/ui/empty-artists/want", seen,
            ids=[aid], want_scope="all", popular_top_n=25)
        done = self.client.get("/ui/empty-artists/sweep-status")
        self.assertNotIn("top 25 tracks", done.text)

        self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], popular_top_n=25)
        done = self.client.get("/ui/empty-artists/sweep-status")
        self.assertIn("top 25 tracks", done.text)

    def test_sweep_running_copy_matches_both_axes(self):
        # The running panel must describe the sweep actually in flight, not a
        # hardcoded one — it once announced a re-sync for want-only runs.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        popular = self._post_sweep("/ui/empty-artists/want", seen, ids=[aid])
        whole = self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], want_scope="all")
        resynced = self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], resync="on")
        both = self._post_sweep(
            "/ui/empty-artists/want", seen,
            ids=[aid], resync="on", want_scope="all")
        self.assertIn("Gathering popular releases", popular.text)
        self.assertNotIn("Re-syncing", popular.text)
        self.assertIn("Marking every unowned release wanted", whole.text)
        self.assertNotIn("popular", whole.text)
        self.assertIn("Re-syncing discographies and gathering popular releases",
                      resynced.text)
        self.assertIn(
            "Re-syncing discographies and marking every unowned release wanted",
            both.text)

    def test_finished_summary_drops_popularity_tally_for_all_scope(self):
        # "N with no popularity data" means nothing when no popularity step
        # ran, so the whole-discography summary must omit it.
        self._login("admin", "adminpass1")
        aid = self._artist("Ghost")
        seen = []
        self._post_sweep(
            "/ui/empty-artists/want", seen, ids=[aid], want_scope="all")
        # TestClient has run the background sweep by now, so the status route
        # renders the finished summary rather than the running panel.
        done = self.client.get("/ui/empty-artists/sweep-status")
        self.assertIn("release", done.text)
        self.assertNotIn("no popularity data", done.text)

        self._post_sweep("/ui/empty-artists/want", seen, ids=[aid])
        done = self.client.get("/ui/empty-artists/sweep-status")
        self.assertIn("no popularity data", done.text)

    def test_sweep_status_blocked_for_downloader(self):
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui/empty-artists/sweep-status", follow_redirects=False)
        self.assertIn(r.status_code, (303, 403))

    def test_empty_artists_page_admin_200(self):
        self._login("admin", "adminpass1")
        self._artist("Ghost")  # a phantom (0 albums, no xref)
        r = self.client.get("/ui/empty-artists")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Empty artists", r.text)
        self.assertIn("Ghost", r.text)

    def test_empty_artists_page_downloader_redirects(self):
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui/empty-artists", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/ui", r.headers["location"])

    def test_empty_artists_page_shows_dead_bucket(self):
        self._login("admin", "adminpass1")
        aid = self._artist("Barker", sid="mb-barker", mb_id="mb-barker")
        self.db.update_artist_synced_at(aid)   # completed sync, still 0 albums -> dead
        r = self.client.get("/ui/empty-artists")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dead at source", r.text)
        self.assertIn("Barker", r.text)

    def test_last_synced_renders_a_date_not_a_raw_timestamp(self):
        # The stored value is a full ISO timestamp; a column scanned for
        # "when" shouldn't carry microseconds and a UTC offset.
        self._login("admin", "adminpass1")
        aid = self._artist("Barker", sid="mb-barker", mb_id="mb-barker")
        self.db.update_artist_synced_at(aid)
        stored = self.db.get_artist(aid)["synced_at"]
        r = self.client.get("/ui/empty-artists")
        cell = re.search(r'<td class="muted date"[^>]*>([^<]*)</td>', r.text)
        self.assertIsNotNone(cell, "no formatted last-synced cell")
        self.assertEqual(cell.group(1).strip(), stored[:10])
        # Exactly a date: four-digit year, two-digit month and day.
        self.assertRegex(cell.group(1).strip(), r"^\d{4}-\d{2}-\d{2}$")
        # The full timestamp survives as the cell's tooltip.
        self.assertIn('title="%s"' % stored, r.text)

    def test_never_synced_artist_shows_a_dash(self):
        # Re-syncable artists have no sync to date — the slice must not run
        # against None.
        self._login("admin", "adminpass1")
        self._artist("Ghost", sid="d-ghost", discogs_id="d-ghost")
        r = self.client.get("/ui/empty-artists")
        self.assertEqual(r.status_code, 200)
        cell = re.search(r'<td class="muted date"[^>]*>([^<]*)</td>', r.text)
        self.assertIsNotNone(cell, "no last-synced cell")
        self.assertEqual(cell.group(1).strip(), "—")


def _route_album(title, **kw):
    """An upsert_albums record. _RouteFixture has no album helper of its own
    (the one at line 276 belongs to a subclass)."""
    return {
        "title": title, "year": 2000, "thumb": None, "release_type": "Album",
        "source": "musicbrainz", "source_priority": 1,
        "discogs_master_id": None, "mb_release_group_id": None,
        "deezer_album_id": None, **kw,
    }


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class MergeSplitArtistsMergeRouteTest(_RouteFixture):
    """/ui/merge-split-artists's merge half: the page, its preview and the
    merge itself.

    merge_artists/build_plan are covered by test_artistmerge.py and
    test_merge_artists_db.py; these tests are about the ROUTE and TEMPLATE
    wiring — in particular the per-column "which row's id is pre-checked"
    logic and the guessed-id markers in _merge_preview.html, which live
    entirely in the template and are guarded by nothing: Jinja renders a
    missing/wrong key as a blank rather than raising, so a template edit that
    broke them would pass every other test in this suite silently.

    The page itself is asserted to name NO artist. B5 retired the ranked
    /ui/duplicate-artists because deciding identity by comparing two Seekr
    rows to each other is the question that failed four times; a later edit
    that helpfully listed same-named rows here would reinstate it."""

    def setUp(self):
        super().setUp()
        # The outcome banner rides in the session cookie, which is Secure by
        # default (main.py:838) — as it is wherever this page actually runs.
        # TestClient drops a Secure cookie over plain http, so drive the whole
        # class over https rather than relaxing the cookie.
        self.client.base_url = "https://testserver"

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def _preview(self, artist_ids, survivor_id=""):
        """The preview fragment for a typed id list, CSRF patched off."""
        with self._no_csrf():
            return self.client.post(
                "/ui/merge-split-artists/merge-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_ids": artist_ids,
                      "survivor_id": survivor_id},
            )

    def _banner(self, kind):
        """The page's outcome banner, fetched the way the browser gets it —
        by following the redirect. The message lives in the signed session,
        so it can only be read by rendering the page; the redirect target
        itself carries nothing. Unescaped on the way out — these messages can
        quote operator-supplied input, so what lands in the HTML is escaped
        (test_merge_error_banner_is_escaped pins that separately)."""
        r = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        m = re.search(
            rf'<p class="{kind}"[^>]*>(.*?)</p>', r.text, re.S,
        )
        if not m:
            return None
        # The success banner nests an <a> to the merged artist, so the tags
        # come out before the text is compared.
        return html.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip()

    @staticmethod
    def _radio_tag(html, name, value):
        """The full `<input type="radio" name=... value=...>` tag, so a test
        can check whether `checked` landed inside THIS tag rather than merely
        appearing somewhere else on the page."""
        m = re.search(
            rf'<input type="radio" name="{name}" value="{value}"[\s\S]*?>',
            html,
        )
        return m.group(0) if m else None

    def _id_label(self, fragment, column, value):
        """The one <label> holding this id's radio, sliced out of the
        preview.

        Sliced rather than searched for fragment-wide, because the whole
        question the marker tests ask is WHICH id carries it: a fragment-wide
        assertIn would pass on a marker attached to the other row's id, which
        is the exact mistake those tests exist to catch.
        """
        wanted = f'name="{column}" value="{value}"'
        # Split rather than regex: a non-greedy `<label>...</label>` still
        # starts at the FIRST label on the fragment and swallows every one in
        # between, which passes the marker test whichever id carries it.
        labels = [chunk for chunk in fragment.split("<label>")
                  if wanted in chunk.split("</label>")[0]]
        self.assertEqual(len(labels), 1,
                         f"{column}={value} is not in the preview exactly once")
        return labels[0].split("</label>")[0]

    # -- the page suggests nothing ----------------------------------------

    def test_the_page_names_no_artist(self):
        # The rule B5 exists to enforce. Two same-named rows, one of them a
        # textbook duplicate — and the page must still be a pair of empty
        # forms. Nothing ranks, nothing suggests, no id is offered for
        # copying: the operator brings the decision from evidence Seekr's own
        # rows cannot supply.
        big = self._artist("Culture Shock", sid="cs-big", deezer_id=410770)
        small = self._artist("Culture Shock", sid="cs-small")
        self.db.upsert_albums(big, [_route_album("One")])
        r = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Culture Shock", r.text)
        for artist_id in (big, small):
            with self.subTest(artist_id=artist_id):
                self.assertNotRegex(r.text, rf'value="{artist_id}"')

    def test_the_id_field_is_required(self):
        # Nothing is pre-filled, so without `required` the operator's first
        # submit is an empty preview rather than a browser telling them to
        # type something.
        r = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertRegex(
            r.text, r'<input type="text" name="artist_ids"[^>]*required')

    # -- the preview -------------------------------------------------------

    def test_preview_prechecks_victim_id_when_survivor_has_none(self):
        # The shape where exactly one row carries the side cross-ref id, and
        # it is the VICTIM. An unchecked radio here would mean keep_ids gets
        # no "deezer_id" entry and build_plan falls back to the survivor's
        # NULL, silently dropping the id for good.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist(
            "Culture Shock", sid="cs-victim", deezer_id=42,
        )
        r = self._preview(f"{survivor_id}, {victim_id}", survivor_id)
        self.assertEqual(r.status_code, 200)
        tag = self._radio_tag(r.text, "deezer_id", 42)
        self.assertIsNotNone(tag, "no deezer_id radio rendered")
        self.assertIn("checked", tag)

    def test_preview_prechecks_survivor_id_on_a_genuine_conflict(self):
        # Both rows carry a value: a real conflict, which the spec says
        # defaults to the survivor's — the operator picks per id from there.
        # Distinct from the case above, where the survivor has no value at
        # all and pre-checking it would silently drop the victim's.
        survivor_id = self._artist(
            "Culture Shock", sid="cs-survivor", discogs_id=100,
        )
        victim_id = self._artist(
            "Culture Shock", sid="cs-victim", discogs_id=200,
        )
        r = self._preview(f"{survivor_id} {victim_id}", survivor_id)
        self.assertEqual(r.status_code, 200)
        survivor_tag = self._radio_tag(r.text, "discogs_id", 100)
        victim_tag = self._radio_tag(r.text, "discogs_id", 200)
        self.assertIsNotNone(survivor_tag)
        self.assertIsNotNone(victim_tag)
        self.assertIn("checked", survivor_tag)
        self.assertNotIn("checked", victim_tag)

    def test_preview_defaults_the_survivor_to_the_row_holding_the_catalogue(
            self):
        # The only thing left that is computed for the operator, and it is
        # not a claim about identity — they have already ruled on that by
        # naming the rows. It exists so the default does not depend on the
        # order the ids were typed in, which is why the id holding the
        # albums is typed SECOND here.
        small = self._artist("Culture Shock", sid="cs-small")
        big = self._artist("Culture Shock", sid="cs-big")
        self.db.upsert_albums(
            big, [_route_album("One"), _route_album("Two")])
        self.db.upsert_albums(small, [_route_album("Three")])
        r = self._preview(f"{small},{big}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'name="survivor_id" value="{big}"', r.text)
        self.assertIn(f'name="victim_ids" value="{small}"', r.text)

    def test_operator_can_keep_a_row_other_than_the_default(self):
        # The row worth keeping is often the sparse one: the surviving row's
        # source/source_artist_id anchor is what future syncs resolve
        # through, and unlike the cross-ref ids the preview cannot steer it.
        big = self._artist("Culture Shock", sid="cs-big")
        small = self._artist("Culture Shock", sid="cs-small")
        self.db.upsert_albums(
            big, [_route_album("One"), _route_album("Two")])
        self.db.upsert_albums(small, [_route_album("Three")])
        r = self._preview(f"{big},{small}", small)
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'name="survivor_id" value="{small}"', r.text)

        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={"csrf": "x", "survivor_id": small,
                      "victim_ids": [big]},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_artist(big))
        self.assertIsNotNone(self.db.get_artist(small))
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(small)),
            ["One", "Three", "Two"])

    def test_merge_takes_more_than_a_thousand_victims(self):
        # One victim_ids hidden field per merged row: past ~1,000 the form
        # tripped Starlette's default field cap and 400'd before the handler.
        survivor = self._artist("Culture Shock", sid="cs-keep")
        victims = [self._artist("Culture Shock", sid="cs-%d" % n)
                   for n in range(1100)]
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={"csrf": "x", "survivor_id": survivor,
                      "victim_ids": victims},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_artist(victims[0]))
        self.assertIsNone(self.db.get_artist(victims[-1]))
        self.assertIsNotNone(self.db.get_artist(survivor))

    def test_only_the_ids_typed_reach_the_merge(self):
        # A third same-named row that is a genuine namesake. It is not typed,
        # so nothing must carry it into the plan — the page has no notion of
        # a "group" any more, and this is what that has to mean in practice.
        keep = self._artist("Culture Shock", sid="cs-keep")
        merge = self._artist("Culture Shock", sid="cs-merge")
        namesake = self._artist("Culture Shock", sid="cs-namesake")
        self.db.upsert_albums(merge, [_route_album("Sequence")])
        self.db.upsert_albums(namesake, [_route_album("Punk Song")])

        r = self._preview(f"{keep},{merge}", keep)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(f'name="victim_ids" value="{namesake}"', r.text)
        self.assertIn(f'name="victim_ids" value="{merge}"', r.text)

        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={"csrf": "x", "survivor_id": keep,
                      "victim_ids": [merge]},
                follow_redirects=False,
            )
        self.assertIsNone(self.db.get_artist(merge))
        self.assertIsNotNone(self.db.get_artist(namesake))
        self.assertEqual(
            [a["title"] for a in self.db.get_albums_for_artist(namesake)],
            ["Punk Song"])

    def test_preview_refuses_fewer_than_two_ids(self):
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        r = self._preview(str(survivor_id))
        self.assertEqual(r.status_code, 200)
        self.assertIn("at least two artist ids", r.text)
        self.assertNotIn("<button", r.text)

    def test_preview_refuses_a_repeated_id_as_one_row(self):
        # "12, 12" is a typo, not a merge. Deduplicating and then refusing is
        # the readable outcome; passing it through would reach build_plan's
        # "cannot be both survivor and victim" instead.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        r = self._preview(f"{survivor_id}, {survivor_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("at least two artist ids", r.text)

    def test_preview_refuses_a_token_that_is_not_a_number(self):
        # Typed by hand, so a typo is the expected input and has to come back
        # as a sentence rather than FastAPI's 422.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        r = self._preview(f"{survivor_id}, tewnty")
        self.assertEqual(r.status_code, 200)
        self.assertIn("not an artist id", r.text)
        self.assertNotIn("<button", r.text)

    def test_preview_refuses_an_id_no_row_holds(self):
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        r = self._preview(f"{survivor_id}, 999999")
        self.assertEqual(r.status_code, 200)
        self.assertIn("There is no artist 999999", r.text)

    def test_preview_refuses_a_survivor_outside_the_list(self):
        a = self._artist("Culture Shock", sid="cs-a")
        b = self._artist("Culture Shock", sid="cs-b")
        other = self._artist("Someone Else", sid="cs-other")
        r = self._preview(f"{a},{b}", str(other))
        self.assertEqual(r.status_code, 200)
        self.assertIn("is not one of the rows being merged", r.text)

    # -- the merge --------------------------------------------------------

    def test_merge_runtime_error_redirects_with_mapped_message(self):
        # merge_artists refuses (RuntimeError) when albums appear under a
        # victim after the plan was built — an ordinary concurrent-sync race.
        # Patched directly rather than engineered via real timing, since the
        # route's job is just to map the exception.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        msg = (
            "3 album(s) appeared under the merged rows after the merge was "
            "planned; nothing was changed — re-run it"
        )
        with self._no_csrf(), patch.object(
                self.db, "merge_artists", side_effect=RuntimeError(msg)):
            r = self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={
                    "csrf": "x", "survivor_id": survivor_id,
                    "victim_ids": [victim_id],
                },
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        # The banner rides in the signed session, so the redirect target
        # carries no query string at all; the message has to be read off the
        # page it lands on.
        self.assertEqual(r.headers["location"], "/ui/merge-split-artists")
        self.assertEqual(
            self._banner("error"), f"Merge refused: {msg}",
        )
        # The lock is acquired before merge_artists runs; an exception out of
        # the patched call must not leave it held for the next request.
        self.assertFalse(web._artist_sync_lock.locked())

    def test_merge_is_refused_while_a_full_library_sync_runs(self):
        # The page used to take only _artist_sync_lock, which the whole-library
        # sync never holds -- so a merge ran straight through one.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        full = main.app.state.full_sync_lock
        self.assertTrue(full.acquire(blocking=False))
        try:
            with self._no_csrf():
                r = self.client.post(
                    "/ui/merge-split-artists/merge", headers=_HEADERS,
                    data={"csrf": "x", "survivor_id": survivor_id,
                          "victim_ids": [victim_id]},
                    follow_redirects=False)
        finally:
            full.release()
        self.assertEqual(r.status_code, 303)
        self.assertIn("An artist sync is running", self._banner("error"))
        self.assertIsNotNone(self.db.get_artist(victim_id))
        # Refused on the second lock: the first must not be left behind.
        self.assertFalse(web._artist_sync_lock.locked())

    def test_merge_integrity_error_redirects_readably(self):
        # A writer outside the sync locks (an importer) can land a colliding
        # album between the plan and the write; the transaction rolls back
        # whole, so this is a refusal to re-run, not a 500.
        import sqlite3
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        with self._no_csrf(), patch.object(
                self.db, "merge_artists",
                side_effect=sqlite3.IntegrityError("UNIQUE constraint")):
            r = self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={"csrf": "x", "survivor_id": survivor_id,
                      "victim_ids": [victim_id]},
                follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("Merge refused: the library changed while it ran",
                      self._banner("error"))
        self.assertFalse(web._artist_sync_lock.locked())
        self.assertFalse(main.app.state.full_sync_lock.locked())

    def test_merge_non_numeric_deezer_id_redirects_readably(self):
        # Not reachable from the rendered form (radio values come from
        # INTEGER columns), but it's still caller-supplied POST input, and an
        # unguarded int() turned it into a 500 rather than the readable
        # redirect every other bad input on this route produces.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={
                    "csrf": "x", "survivor_id": survivor_id,
                    "victim_ids": [victim_id], "deezer_id": "not-a-number",
                },
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui/merge-split-artists")
        self.assertEqual(
            self._banner("error"),
            "Merge refused: deezer_id 'not-a-number' is not a number.",
        )
        self.assertFalse(web._artist_sync_lock.locked())

    def test_success_banner_links_to_the_merged_artist(self):
        # merge_artists deliberately leaves meta_synced_at unset, so the
        # merged row refetches its image and bio on the next sync; the banner
        # puts that one click away.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={"csrf": "x", "survivor_id": survivor_id,
                      "victim_ids": [victim_id]},
                follow_redirects=False,
            )
        r = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertRegex(
            r.text,
            rf'<p class="notice">[\s\S]*?'
            rf'<a href="/ui/artists/{survivor_id}">',
        )

    def test_full_merge_through_a_real_session_and_csrf(self):
        # Every other test in this class patches the CSRF helpers off or rides
        # the API key, so none of them prove the page's own token round-trips.
        # That wiring is invisible to the rest of the suite: _ctx supplies
        # `csrf`, and if it stopped doing so Jinja would render value="" and
        # every button on this page would 403 with no test failing.
        # So: log in for real, read the token off the rendered page the way a
        # browser would, and complete a merge with it and nothing patched.
        self.db.create_user(
            "root", webauth.hash_password("rootpass1234"), "admin", "Root",
        )
        login = self.client.post(
            "/login", data={"username": "root", "password": "rootpass1234"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 303)

        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist(
            "Culture Shock", sid="cs-victim", deezer_id=410770,
        )
        self.db.upsert_albums(survivor_id, [_route_album("Sequence")])
        self.db.upsert_albums(victim_id, [_route_album("Troubled Mind")])

        page = self.client.get("/ui/merge-split-artists")
        self.assertEqual(page.status_code, 200)
        token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        self.assertTrue(token, "the page rendered a blank CSRF token")

        preview = self.client.post(
            "/ui/merge-split-artists/merge-preview",
            data={"csrf": token,
                  "artist_ids": f"{survivor_id}, {victim_id}",
                  "survivor_id": str(survivor_id)},
        )
        self.assertEqual(preview.status_code, 200)
        # Submit exactly what the browser would: the fragment's own hidden
        # fields plus only the radios that came back `checked`.
        form = {"csrf": token}
        radio = self._radio_tag(preview.text, "deezer_id", 410770)
        self.assertIn("checked", radio)
        form["deezer_id"] = "410770"
        form["survivor_id"] = str(survivor_id)
        form["victim_ids"] = [str(victim_id)]

        merged = self.client.post(
            "/ui/merge-split-artists/merge", data=form,
            follow_redirects=False,
        )
        self.assertEqual(merged.status_code, 303)
        self.assertIsNone(self.db.get_artist(victim_id))
        survivor = self.db.get_artist(survivor_id)
        self.assertEqual(survivor["deezer_id"], 410770)
        self.assertEqual(
            sorted(a["title"] for a in
                   self.db.get_albums_for_artist(survivor_id)),
            ["Sequence", "Troubled Mind"],
        )

    # -- access control ----------------------------------------------------

    POST_ROUTES = (
        "/ui/merge-split-artists/merge-preview",
        "/ui/merge-split-artists/merge",
        "/ui/merge-split-artists/split-preview",
        "/ui/merge-split-artists/split",
    )

    def test_non_admin_refused_on_every_post_route(self):
        self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "user", "Bob",
        )
        login = self.client.post(
            "/login", data={"username": "bob", "password": "bobpass1234"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 303)
        for path in self.POST_ROUTES:
            with self.subTest(path=path):
                r = self.client.post(
                    path, data={
                        "csrf": "x", "artist_ids": "1 2", "artist_id": "1",
                        "survivor_id": "1", "victim_ids": ["2"],
                        "move_source": "musicbrainz",
                    },
                )
                # Default-deny allowlist bars a "user" session before either
                # route's own _require_admin check ever runs.
                self.assertEqual(r.status_code, 403)

    def test_non_admin_refused_on_the_page(self):
        self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "user", "Bob",
        )
        self.client.post(
            "/login", data={"username": "bob", "password": "bobpass1234"},
            follow_redirects=False,
        )
        # Denied by the default-deny role allowlist before _require_admin
        # runs. A browser navigation to a forbidden page bounces to the
        # Library rather than 403ing (main.py:885), so this is unfollowed —
        # following it would land on /ui and read as a 200.
        r = self.client.get(
            "/ui/merge-split-artists", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")

    def test_bad_or_missing_csrf_refused_on_every_post_route(self):
        body = {
            "artist_ids": "1 2", "artist_id": "1", "survivor_id": "1",
            "victim_ids": ["2"], "move_source": "musicbrainz",
        }
        for path in self.POST_ROUTES:
            with self.subTest(path=path, csrf="missing"):
                r = self.client.post(path, headers=_HEADERS, data=body)
                self.assertEqual(r.status_code, 403)
            with self.subTest(path=path, csrf="wrong"):
                r = self.client.post(
                    path, headers=_HEADERS,
                    data={**body, "csrf": "wrong-token"},
                )
                self.assertEqual(r.status_code, 403)

    # -- provenance in the preview ----------------------------------------

    # The marker's markup, not its word. Asserting on "guessed" alone is how
    # the first draft of these tests passed with the template mutated: an id
    # of "mb-guessed" contains the word, so the assertion held whether or not
    # the marker rendered at all.
    MARKER = 'class="badge guess"'

    def test_a_name_resolved_id_is_marked_and_a_supplied_one_is_not(self):
        # Layer 4, and all that is left of it. Jinja renders a missing key as
        # an empty string rather than raising, so nothing but a rendered
        # assertion guards this: reading r.mb_id_orgin, or dropping the column
        # from the row, would leave every other test on this page green and
        # the marker silently gone.
        guessed = self._artist(
            "Culture Shock", sid="cs-guess", mb_id="mb-1111",
            origins={"mb_id": "name"},
        )
        supplied = self._artist(
            "Culture Shock", sid="cs-supplied", mb_id="mb-2222",
            origins={"mb_id": "supplied"},
        )
        text = self._preview(f"{guessed},{supplied}").text
        self.assertIn(
            self.MARKER, self._id_label(text, "mb_id", "mb-1111"))
        self.assertNotIn(
            self.MARKER, self._id_label(text, "mb_id", "mb-2222"))

    def test_an_unknown_origin_is_not_marked_a_guess(self):
        # Every row added before m023 has a NULL origin. Absence of provenance
        # is not evidence of a guess, and marking it would make the one signal
        # this preview adds meaningless on a library that is almost all NULL.
        legacy = self._artist("Culture Shock", sid="cs-legacy", mb_id="mb-old")
        other = self._artist("Culture Shock", sid="cs-other", mb_id="mb-other")
        text = self._preview(f"{legacy},{other}").text
        label = self._id_label(text, "mb_id", "mb-old")
        self.assertIn("mb-old", label)
        self.assertNotIn(self.MARKER, label)

    def test_each_id_column_carries_its_own_origin(self):
        # Three columns, three origins — a macro called with the wrong pairing
        # (deezer's id against mb's origin) renders a preview that still looks
        # right in a one-column test.
        mixed = self._artist(
            "Culture Shock", sid="cs-mixed", mb_id="mb-fact",
            deezer_id=410770, discogs_id=6197,
            origins={"mb_id": "supplied", "deezer_id": "name",
                     "discogs_id": "overlap"},
        )
        other = self._artist(
            "Culture Shock", sid="cs-other2", mb_id="mb-other")
        text = self._preview(f"{mixed},{other}", str(mixed)).text
        self.assertNotIn(
            self.MARKER, self._id_label(text, "mb_id", "mb-fact"))
        self.assertIn(
            self.MARKER, self._id_label(text, "deezer_id", 410770))
        # 'overlap' is name-resolved but catalogue-confirmed — evidence, so
        # not a guess.
        self.assertNotIn(
            self.MARKER, self._id_label(text, "discogs_id", 6197))

    # -- the outcome banner ------------------------------------------------

    def test_merge_error_banner_is_escaped(self):
        # The refusal message quotes the operator's own input back, so the
        # banner is the one place on this page where caller-controlled text
        # reaches the HTML. Jinja's autoescaping is what makes that safe.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={
                    "csrf": "x", "survivor_id": survivor_id,
                    "victim_ids": [victim_id],
                    "deezer_id": "<script>alert(1)</script>",
                },
                follow_redirects=False,
            )
        r = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertIn("&lt;script&gt;", r.text)
        self.assertNotIn("<script>alert(1)</script>", r.text)

    def test_outcome_banner_cannot_be_forged_from_the_query_string(self):
        # The page authorises an irreversible merge, so a crafted link must
        # not be able to show an admin a fake "Merged ... " success — the
        # reassurance that stops them checking. The banner comes from the
        # signed session and nowhere else.
        r = self.client.get(
            "/ui/merge-split-artists?notice=Merged+3+row(s)+into+Culture+Shock"
            "&error=Merge+refused:+fake",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Merged 3 row(s)", r.text)
        self.assertNotIn("Merge refused: fake", r.text)

    def test_outcome_banner_is_one_shot(self):
        # A flash that outlives its one render would re-announce a completed
        # merge on every later visit to the page.
        survivor_id = self._artist("Culture Shock", sid="cs-survivor")
        victim_id = self._artist("Culture Shock", sid="cs-victim")
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/merge", headers=_HEADERS,
                data={
                    "csrf": "x", "survivor_id": survivor_id,
                    "victim_ids": [victim_id],
                },
                follow_redirects=False,
            )
        self.assertIn("Merged 1 row(s)", self._banner("notice"))
        self.assertIsNone(self._banner("notice"))


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class UsersGroupAccessTest(_RouteFixture):
    """The 'user' permission group: sees the whole discography and may mark
    things wanted + use Add/Last.fm/Wanted, but can't own/un-want/monitor/
    sync or reach Settings/Users."""

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"  # Secure session cookie
        self.db.create_user("usr", webauth.hash_password("usrpass1234"), "user", "Regular User")
        self.aid = self._artist("Pink Floyd")
        self.db.upsert_albums(self.aid, [
            {"title": "Animals", "year": 1977, "thumb": None,
             "release_type": "Album", "source": "discogs", "source_priority": 0,
             "discogs_master_id": 1, "mb_release_group_id": None,
             "deezer_album_id": None},
            {"title": "The Wall", "year": 1979, "thumb": None,
             "release_type": "Album", "source": "discogs", "source_priority": 0,
             "discogs_master_id": 2, "mb_release_group_id": None,
             "deezer_album_id": None},
        ])
        self.albums = self.db.get_albums_for_artist(self.aid)
        self.db.set_owned(self.albums[0]["id"], True)  # own one, leave one missing
        r = self.client.post(
            "/login", data={"username": "usr", "password": "usrpass1234"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def _csrf(self):
        m = re.search(r'X-CSRF-Token": "([^"]+)"', self.client.get("/ui").text)
        self.assertIsNotNone(m)
        return m.group(1)

    def test_sees_all_albums_but_no_admin_controls(self):
        r = self.client.get(f"/ui/artists/{self.aid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Animals", r.text)          # owned
        self.assertIn("The Wall", r.text)          # missing -> visible to users
        self.assertIn("Want all missing", r.text)  # marking wanted is allowed
        self.assertIn("Want popular", r.text)      # same can_want gate
        self.assertIn('name="popular_top_n"', r.text)
        self.assertNotIn("Un-want all", r.text)    # un-want is admin only
        self.assertNotIn("Sync now", r.text)
        self.assertNotIn('name="monitor_mode"', r.text)
        self.assertNotIn(">own<", r.text)
        self.assertNotIn(">un-own<", r.text)

    def test_can_reach_member_pages(self):
        for path in ("/ui/add", "/ui/lastfm", "/ui/wanted", "/ui/imports"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_can_view_import_activity_partial(self):
        # The activity poll target fetches Soularr stats server-side and renders
        # the moved Recently-imported / Recent-failures sections.
        stats = {
            "configured": True, "reachable": True, "ok": True, "exists": True,
            "imports": [{"artist": "Pink Floyd", "title": "Animals",
                         "year": 1977, "filetype": "flac", "bytes": 1024,
                         "recorded_at": "2026-06-25T12:00:00"}],
            "failures": [{"artist": "Genesis", "title": "Foxtrot",
                          "outcome": "no_match",
                          "recorded_at": "2026-06-25T11:00:00"}],
        }
        with patch.object(web.downloader, "stats", return_value=stats):
            r = self.client.get("/ui/partials/import-activity")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Recently imported", r.text)
        self.assertIn("Recent failures", r.text)
        self.assertIn("Animals", r.text)
        self.assertIn("Foxtrot", r.text)
        # Payload has no "review" key (older Soularr) — section stays hidden.
        self.assertNotIn("Needs review", r.text)

    def test_import_activity_shows_beets_review_queue(self):
        # Albums beets parked for a manual `beet import` render as their own
        # "Needs review" section between imports and failures.
        stats = {
            "configured": True, "reachable": True, "ok": True, "exists": True,
            "imports": [],
            "review": [{"artist": "Aphex Twin", "title": "Drukqs",
                        "year": "2001", "filetype": "flac", "bytes": 2048,
                        "file_count": 30,
                        "recorded_at": "2026-07-01T09:00:00"}],
            "failures": [],
        }
        with patch.object(web.downloader, "stats", return_value=stats):
            r = self.client.get("/ui/partials/import-activity")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Needs review", r.text)
        self.assertIn("Drukqs", r.text)
        self.assertIn("beet import", r.text)
        # A populated review queue is activity — the empty-state text must not show.
        self.assertNotIn("No imports or failures recorded yet", r.text)

    def test_import_activity_prefers_live_review_queue(self):
        # When the payload carries the live review_dir listing (actual
        # needs_review_dir contents), it is authoritative: the folders render
        # and the stats-history review list — which still contains albums the
        # operator has since imported — does not.
        stats = {
            "configured": True, "reachable": True, "ok": True, "exists": True,
            "imports": [], "failures": [],
            "review": [{"artist": "Old History", "title": "Gone Already",
                        "year": "1999", "filetype": "flac", "bytes": 1,
                        "recorded_at": "2026-06-01T00:00:00"}],
            "review_dir": {"configured": True, "albums": [
                {"folder": "Aphex Twin - Drukqs (2001)", "files": 30,
                 "audio_files": 30, "bytes": 2048,
                 "parked_at": "2026-07-01T09:00:00"},
            ]},
        }
        with patch.object(web.downloader, "stats", return_value=stats):
            r = self.client.get("/ui/partials/import-activity")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Needs review", r.text)
        self.assertIn("Aphex Twin - Drukqs (2001)", r.text)
        self.assertNotIn("Gone Already", r.text)

    def test_import_activity_live_queue_empty_clears_section(self):
        # Live queue configured and empty = everything has been manually
        # imported: no review section at all, even though history has entries.
        stats = {
            "configured": True, "reachable": True, "ok": True, "exists": True,
            "imports": [], "failures": [],
            "review": [{"artist": "Old History", "title": "Gone Already",
                        "year": "1999", "filetype": "flac", "bytes": 1,
                        "recorded_at": "2026-06-01T00:00:00"}],
            "review_dir": {"configured": True, "albums": []},
        }
        with patch.object(web.downloader, "stats", return_value=stats):
            r = self.client.get("/ui/partials/import-activity")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Needs review", r.text)
        self.assertNotIn("Gone Already", r.text)
        self.assertIn("No imports or failures recorded yet", r.text)

    def test_add_page_hides_monitor_control(self):
        for path in ("/ui/add", "/ui/lastfm"):
            with self.subTest(page=path):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 200)
                self.assertIn("<form", r.text)
                self.assertNotIn('name="monitor_mode"', r.text)

    def test_member_pages_show_want_scope_with_prefilled_default(self):
        # The 'user' group can want, so the scope select and the top-N input
        # (prefilled from SEEKR_POPULAR_TRACKS_DEFAULT, built-in 10) render on
        # every add/import surface.
        for path in ("/ui/add", "/ui/lastfm", "/ui/lastfm-similar",
                     "/ui/listenbrainz", "/ui/spotify"):
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertIn('name="want_scope"', r.text)
                self.assertIn('name="popular_top_n"', r.text)
                self.assertIn('value="10"', r.text)

    def test_admin_pages_redirect(self):
        for path in ("/ui/sync", "/ui/settings", "/ui/users"):
            with self.subTest(path=path):
                r = self.client.get(path, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                self.assertIn("/ui", r.headers["location"])

    def test_can_mark_album_wanted(self):
        missing = self.albums[1]["id"]
        r = self.client.post(
            f"/ui/albums/{missing}/wanted",
            headers={"X-CSRF-Token": self._csrf()}, data={"owned": "all"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_album(missing)["wanted"], 1)

    def test_can_want_all_missing(self):
        r = self.client.post(
            f"/ui/artists/{self.aid}/wanted",
            headers={"X-CSRF-Token": self._csrf()}, data={"owned": "all"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.db.get_album(self.albums[1]["id"])["wanted"], 1)

    def test_cannot_unwant_all(self):
        r = self.client.post(
            f"/ui/artists/{self.aid}/unwanted",
            headers={"X-CSRF-Token": self._csrf()}, data={"owned": "all"},
        )
        self.assertEqual(r.status_code, 403)

    def test_cannot_change_monitoring(self):
        r = self.client.post(
            f"/ui/artists/{self.aid}/monitor-mode",
            headers={"X-CSRF-Token": self._csrf()},
            data={"monitor_mode": "none"},
        )
        self.assertEqual(r.status_code, 403)

    def test_cannot_own(self):
        r = self.client.post(
            f"/ui/albums/{self.albums[1]['id']}/own",
            headers={"X-CSRF-Token": self._csrf()}, data={"owned": "all"},
        )
        self.assertEqual(r.status_code, 403)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class UserManagementTest(_RouteFixture):
    """The admin-only /ui/users CRUD and its guard rails."""

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"  # see RoleAccessTest
        self.admin_id = self.db.create_user(
            "admin", webauth.hash_password("adminpass1"), "admin", "Admin"
        )

    def _login_admin(self):
        r = self.client.post(
            "/login",
            data={"username": "admin", "password": "adminpass1"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        # Pull the CSRF token the session now carries for form posts.
        page = self.client.get("/ui/users")
        m = re.search(r'name="csrf" value="([^"]+)"', page.text)
        self.assertIsNotNone(m)
        return m.group(1)

    def _session(self) -> dict:
        """Decode the client's current signed session cookie. Mirrors how
        Starlette's SessionMiddleware serializes it (base64 of JSON behind an
        itsdangerous timestamp signature)."""
        import base64
        import json

        import itsdangerous

        cookie = self.client.cookies.get("session")
        self.assertIsNotNone(cookie, "no session cookie set")
        signer = itsdangerous.TimestampSigner(str(main._SESSION_SECRET))
        data = signer.unsign(cookie, max_age=main._SESSION_MAX_AGE)
        return json.loads(base64.b64decode(data))

    def test_create_user(self):
        csrf = self._login_admin()
        r = self.client.post(
            "/ui/users/create",
            data={"csrf": csrf, "username": "bob", "name": "Bob Jones",
                  "password": "bobpass1234", "role": "downloader"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        u = self.db.get_user_by_username("bob")
        self.assertIsNotNone(u)
        self.assertEqual(u["role"], "downloader")
        self.assertEqual(u["name"], "Bob Jones")
        self.assertTrue(webauth.verify_password("bobpass1234", u["password_hash"]))

    def test_create_rejects_blank_name(self):
        csrf = self._login_admin()
        r = self.client.post(
            "/ui/users/create",
            data={"csrf": csrf, "username": "bob", "name": "  ",
                  "password": "bobpass1234", "role": "downloader"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.db.get_user_by_username("bob"))

    def _post_email(self, csrf, uid, email):
        return self.client.post(
            f"/ui/users/{uid}/email", data={"csrf": csrf, "email": email},
            follow_redirects=False)

    def test_admin_sets_and_clears_user_email(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob")
        r = self._post_email(csrf, uid, " Bob@Example.COM ")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui/users")
        self.assertEqual(self.db.get_user(uid)["email"], "Bob@Example.COM")
        self.assertIn("Bob@Example.COM", self.client.get("/ui/users").text)
        r = self._post_email(csrf, uid, "   ")
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_user(uid)["email"])
        # Invalid: error shown, nothing saved.
        r = self._post_email(csrf, uid, "not-an-email")
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.db.get_user(uid)["email"])
        # Bad CSRF refused.
        self.assertEqual(self._post_email("nope", uid, "a@b.co").status_code, 403)
        # Unknown user.
        self.assertEqual(self._post_email(csrf, 9999, "a@b.co").status_code, 404)

    def test_admin_email_duplicate_shows_error(self):
        csrf = self._login_admin()
        self.db.create_user("other", webauth.hash_password("pw123456"),
                            "user", "Other", email="Bob@Example.com")
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob")
        r = self._post_email(csrf, uid, "bob@EXAMPLE.com")
        self.assertEqual(r.status_code, 400)
        self.assertIn("That email is already used by another account.", r.text)
        self.assertIsNone(self.db.get_user(uid)["email"])

    def test_create_with_optional_email(self):
        csrf = self._login_admin()
        base = {"csrf": csrf, "name": "Bob", "password": "bobpass1234",
                "role": "downloader"}
        r = self.client.post("/ui/users/create", follow_redirects=False,
                             data={**base, "username": "bob",
                                   "email": " Bob@Example.com "})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user_by_username("bob")["email"],
                         "Bob@Example.com")
        r = self.client.post("/ui/users/create", follow_redirects=False,
                             data={**base, "username": "carol"})
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_user_by_username("carol")["email"])
        r = self.client.post("/ui/users/create", follow_redirects=False,
                             data={**base, "username": "dave", "email": "bad"})
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.db.get_user_by_username("dave"))
        r = self.client.post("/ui/users/create", follow_redirects=False,
                             data={**base, "username": "erin",
                                   "email": "bob@example.COM"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("That email is already used by another account.", r.text)
        self.assertIsNone(self.db.get_user_by_username("erin"))

    def test_users_page_shows_must_change_and_expired_badges(self):
        self._login_admin()
        fresh = self.db.create_user(
            "fresh", webauth.hash_password("pw123456"), "user", "Fresh",
            temporary=True)
        stale = self.db.create_user(
            "stale", webauth.hash_password("pw123456"), "user", "Stale",
            temporary=True)
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        with self.db._tx() as conn:
            conn.execute("UPDATE users SET temp_password_set_at = ? "
                         "WHERE id = ?", (old, stale))
        page = self.client.get("/ui/users").text
        self.assertIn("must change password", page)
        self.assertIn("temporary password expired", page)
        self.assertEqual(page.count("must change password"), 1)
        self.assertEqual(page.count("temporary password expired"), 1)

    def test_admin_email_change_notifies_old_address(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob",
            email="old@example.com")
        cfg = object()
        with patch.object(mailer, "load_config", return_value=cfg), \
                patch.object(mailer, "send_in_background") as send:
            r = self._post_email(csrf, uid, "new@example.com")
            self.assertEqual(r.status_code, 303)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], cfg)
        self.assertEqual(send.call_args.args[1], "old@example.com")

    def test_set_name(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob"
        )
        r = self.client.post(
            f"/ui/users/{uid}/name",
            data={"csrf": csrf, "name": "Robert Jones"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user(uid)["name"], "Robert Jones")

    def test_set_name_self_updates_session(self):
        csrf = self._login_admin()
        self.assertEqual(self._session()["name"], "Admin")
        r = self.client.post(
            f"/ui/users/{self.admin_id}/name",
            data={"csrf": csrf, "name": "The Boss"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        # Renaming yourself refreshes the live session without re-login (the
        # name was dropped from the nav in 29cfb70, so assert the session
        # rather than the rendered header).
        self.assertEqual(self._session()["name"], "The Boss")

    def test_set_name_other_user_leaves_session(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob"
        )
        r = self.client.post(
            f"/ui/users/{uid}/name",
            data={"csrf": csrf, "name": "Robert"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        # Renaming someone else must not touch the admin's own session name.
        self.assertEqual(self._session()["name"], "Admin")

    def test_set_username(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob"
        )
        r = self.client.post(
            f"/ui/users/{uid}/username",
            data={"csrf": csrf, "username": "bob@example.com"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user(uid)["username"], "bob@example.com")

    def test_set_username_rejects_invalid(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob"
        )
        r = self.client.post(
            f"/ui/users/{uid}/username",
            data={"csrf": csrf, "username": "bob smith"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.get_user(uid)["username"], "bob")

    def test_set_username_rejects_duplicate(self):
        csrf = self._login_admin()
        uid = self.db.create_user(
            "bob", webauth.hash_password("bobpass1234"), "downloader", "Bob"
        )
        r = self.client.post(
            f"/ui/users/{uid}/username",
            data={"csrf": csrf, "username": "Admin"},  # case-insensitive clash
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.get_user(uid)["username"], "bob")

    def test_create_rejects_short_password(self):
        csrf = self._login_admin()
        r = self.client.post(
            "/ui/users/create",
            data={"csrf": csrf, "username": "bob",
                  "password": "short", "role": "downloader"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.db.get_user_by_username("bob"))

    def test_create_rejects_duplicate_username(self):
        csrf = self._login_admin()
        r = self.client.post(
            "/ui/users/create",
            data={"csrf": csrf, "username": "Admin",  # case-insensitive clash
                  "password": "whateverlong", "role": "admin"},
        )
        self.assertEqual(r.status_code, 400)

    def test_cannot_delete_last_admin(self):
        csrf = self._login_admin()
        r = self.client.post(
            f"/ui/users/{self.admin_id}/delete",
            data={"csrf": csrf}, follow_redirects=False,
        )
        # Refused as self-delete (and it's also the only admin).
        self.assertEqual(r.status_code, 400)
        self.assertIsNotNone(self.db.get_user(self.admin_id))

    def test_a_disabled_admin_can_be_deleted_and_demoted(self):
        # The signed-in admin is the only ENABLED admin, but the target is a
        # disabled one. The old guard fired for any admin target and refused
        # both with "the only admin".
        csrf = self._login_admin()
        ghost = self.db.create_user(
            "ghost", webauth.hash_password("ghostpass1234"), "admin", "Ghost")
        self.db.set_user_disabled(ghost, True)
        r = self.client.post(f"/ui/users/{ghost}/role",
                             data={"csrf": csrf, "role": "user"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.get_user(ghost)["role"], "user")
        self.db.update_user_role(ghost, "admin")
        r = self.client.post(f"/ui/users/{ghost}/delete",
                             data={"csrf": csrf}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_user(ghost))

    def test_cannot_demote_only_admin(self):
        csrf = self._login_admin()
        r = self.client.post(
            f"/ui/users/{self.admin_id}/role",
            data={"csrf": csrf, "role": "downloader"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.get_user(self.admin_id)["role"], "admin")

    def test_reset_password(self):
        csrf = self._login_admin()
        uid = self.db.create_user("bob", webauth.hash_password("oldpass1234"), "downloader", "Bob")
        r = self.client.post(
            f"/ui/users/{uid}/password",
            data={"csrf": csrf, "password": "newpass1234"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        u = self.db.get_user(uid)
        self.assertTrue(webauth.verify_password("newpass1234", u["password_hash"]))

    def test_create_rejects_invalid_username(self):
        csrf = self._login_admin()
        for bad in ("o'brien", "bob smith", "<script>"):
            with self.subTest(username=bad):
                r = self.client.post(
                    "/ui/users/create",
                    data={"csrf": csrf, "username": bad,
                          "password": "longenough1", "role": "downloader"},
                )
                self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.count_users(), 1)  # only the admin


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class SessionRevalidationTest(_RouteFixture):
    """Sessions are revalidated against the users table on every request:
    deleting a user, changing their role, or resetting their password takes
    effect on their next request, not when the cookie expires."""

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"  # Secure session cookie
        self.uid = self.db.create_user(
            "boss", webauth.hash_password("bosspass1234"), "admin", "Boss"
        )
        # A second admin, so deleting/demoting "boss" is not removing the
        # last one -- which db now refuses inside the write (LastAdminError).
        self.db.create_user(
            "deputy", webauth.hash_password("deputypass1234"), "admin", "Deputy"
        )
        r = self.client.post(
            "/login",
            data={"username": "boss", "password": "bosspass1234"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def test_deleted_user_is_logged_out(self):
        self.assertEqual(self.client.get("/ui").status_code, 200)
        self.db.delete_user(self.uid)
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    def test_deleted_user_api_request_gets_401(self):
        self.db.delete_user(self.uid)
        r = self.client.get("/artists")  # session was the auth -> revoked
        self.assertEqual(r.status_code, 401)

    def test_demotion_takes_effect_on_next_request(self):
        self.assertEqual(self.client.get("/ui/settings").status_code, 200)
        self.db.update_user_role(self.uid, "downloader")
        r = self.client.get("/ui/settings", follow_redirects=False)
        self.assertEqual(r.status_code, 303)  # bounced to the Library
        self.assertIn("/ui", r.headers["location"])
        # ...while the downloader surface keeps working with the same cookie.
        self.assertEqual(self.client.get("/ui").status_code, 200)

    def test_password_reset_revokes_other_sessions(self):
        self.db.update_user_password(
            self.uid, webauth.hash_password("rotated-pass99")
        )
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    def test_changing_own_password_keeps_this_session(self):
        page = self.client.get("/ui/users")
        m = re.search(r'name="csrf" value="([^"]+)"', page.text)
        self.assertIsNotNone(m)
        r = self.client.post(
            f"/ui/users/{self.uid}/password",
            data={"csrf": m.group(1), "password": "renewedpass99"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        # The acting session got its fingerprint refreshed, so it lives on.
        self.assertEqual(self.client.get("/ui/users").status_code, 200)

    def test_legacy_session_without_user_id_is_revoked(self):
        # Mint a cookie exactly like SessionMiddleware would, shaped like a
        # session from before accounts existed: authed, but no user_id/pwfp
        # to validate against. It must be revoked, not granted full access.
        import json
        from base64 import b64encode
        from itsdangerous import TimestampSigner
        payload = b64encode(json.dumps({"authed": True, "csrf": "x"}).encode())
        cookie = TimestampSigner(str(main._SESSION_SECRET)).sign(payload).decode()
        self.client.cookies.clear()  # only the legacy cookie may be sent
        self.client.cookies.set("session", cookie)
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    def test_unknown_db_role_is_logged_out_not_redirect_looped(self):
        # A role this build doesn't recognise (e.g. renamed by a later
        # migration) maps to no surface; the session must be logged out
        # rather than bounced to /ui (which would be denied again, forever).
        self.db.create_user("odd", webauth.hash_password("oddpass1234"), "wheel", "Odd")
        r = self.client.post(
            "/login",
            data={"username": "odd", "password": "oddpass1234"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])
        # The session was cleared, so following the redirect settles on the
        # login page instead of looping.
        self.assertEqual(self.client.get("/login").status_code, 200)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ProtectedUsersApiTest(_RouteFixture):
    """With no SEEKR_API_KEY configured the JSON API is open — but /users is
    not, so the open API can't be used to mint UI accounts."""

    def setUp(self):
        super().setUp()
        main.SEEKR_API_KEY = ""  # fixture tearDown restores it

    def test_open_api_still_serves_data(self):
        self.assertEqual(self.client.get("/artists").status_code, 200)

    def test_users_email_not_on_open_api(self):
        self.assertTrue(webauth.is_protected_api("/users/2/email"))
        r = self.client.put("/users/1/email", json={"email": "a@b.co"})
        self.assertEqual(r.status_code, 403)

    def test_users_endpoints_refused_anonymously(self):
        self.assertEqual(self.client.get("/users").status_code, 403)
        r = self.client.post(
            "/users",
            json={"username": "evil", "password": "longenough1", "role": "admin"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(self.db.get_user_by_username("evil"))


class RedactUrlTest(unittest.TestCase):
    def test_password_masked_user_kept(self):
        self.assertEqual(
            web._redact_url("http://user:pw@host:3128"),
            "http://user:••••@host:3128",
        )

    def test_no_credentials_untouched(self):
        self.assertEqual(
            web._redact_url("http://host:3128"), "http://host:3128",
        )

    def test_user_only_untouched(self):
        self.assertEqual(
            web._redact_url("socks5://user@host"), "socks5://user@host",
        )


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class RelatedArtistsRouteTest(_RouteFixture):
    def test_related_fragment_lists_owned_neighbour(self):
        seed = self._artist("Radiohead", sid="1", mb_id="mbid-radiohead")
        owned = self._artist("Thom Yorke", sid="2", mb_id="mbid-thom")
        self.db.replace_artist_similar(seed, [
            {"name": "Thom Yorke", "mbid": "mbid-thom"},
            {"name": "Unowned Neighbour", "mbid": "mbid-x"},
        ])
        r = self.client.get(f"/ui/artists/{seed}/related", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Thom Yorke", r.text)
        self.assertIn(f"/ui/artists/{owned}", r.text)
        # Only owned neighbours appear.
        self.assertNotIn("Unowned Neighbour", r.text)

    def test_related_fragment_empty_when_none(self):
        seed = self._artist("Solo", sid="1")
        r = self.client.get(f"/ui/artists/{seed}/related", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Related Artists", r.text)

    def test_related_fragment_404_for_unknown_artist(self):
        r = self.client.get("/ui/artists/999999/related", headers=_HEADERS)
        self.assertEqual(r.status_code, 404)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class RecommendationsRouteTest(_RouteFixture):
    def _seed_recommendation(self):
        # Two owned artists both point at one unowned neighbour.
        a1 = self._artist("A1", sid="1", mb_id="mbid-a1")
        a2 = self._artist("A2", sid="2", mb_id="mbid-a2")
        for a in (a1, a2):
            self.db.replace_artist_similar(a, [
                {"name": "Rising Star", "mbid": "mbid-rising"},
            ])

    def test_page_lists_recommendation(self):
        self._seed_recommendation()
        r = self.client.get("/ui/recommendations", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Rising Star", r.text)
        self.assertIn("2 of your artists", r.text)

    def test_partial_pagination(self):
        self._seed_recommendation()
        r = self.client.get(
            "/ui/partials/recommendations?offset=0", headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Rising Star", r.text)

    def test_empty_state(self):
        r = self.client.get("/ui/recommendations", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("No recommendations yet", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class SimilarBackfillEndpointTest(_RouteFixture):
    def test_passes_batch_ttl_and_cursor(self):
        with patch.object(
            main, "backfill_similar_graph",
            return_value={"processed": 3, "stored": 9, "remaining": 0,
                          "last_id": 12},
        ) as bf:
            r = self.client.post(
                "/import/similar-backfill", headers=_HEADERS,
                json={"batch": 50, "ttl_days": 7, "after_id": 12},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["processed"], 3)
        self.assertEqual(bf.call_args.kwargs["batch"], 50)
        self.assertEqual(bf.call_args.kwargs["ttl_days"], 7)
        self.assertEqual(bf.call_args.kwargs["after_id"], 12)

    def test_defaults(self):
        with patch.object(
            main, "backfill_similar_graph",
            return_value={"processed": 0, "stored": 0, "remaining": 0,
                          "last_id": None},
        ) as bf:
            self.client.post(
                "/import/similar-backfill", headers=_HEADERS, json={},
            )
        self.assertEqual(bf.call_args.kwargs["batch"], 200)
        self.assertIsNone(bf.call_args.kwargs["ttl_days"])
        self.assertEqual(bf.call_args.kwargs["after_id"], 0)


class EmptySweepRunnerTest(unittest.TestCase):
    def _db(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        db = Database(os.path.join(tmp, "t.db"))
        db.init()
        self.addCleanup(db.close)
        return db

    def _artist(self, db, name):
        aid, _ = db.add_artist(source="discogs", source_artist_id=name, name=name)
        return aid

    def _album(self, db, aid, title, master_id):
        db.upsert_albums(aid, [{
            "title": title, "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": master_id,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return next(a["id"] for a in db.get_albums_for_artist(aid)
                    if a["title"] == title)

    def test_resync_mode_calls_both_and_tallies(self):
        db = self._db()
        a1 = self._artist(db, "A1")
        a2 = self._artist(db, "A2")

        class _Rep:
            def __init__(self, n): self.albums_synced = n; self.errors = []; self.artist_name = "x"

        calls = []

        def fake_sync(sources, d, aid):
            calls.append(("sync", aid))
            return _Rep(3)

        def fake_want(sources, d, aid, top_n=None):
            calls.append(("want", aid, top_n))
            return {"albums_marked": 2, "top_tracks_found": 5}

        with patch.object(web, "sync_artist", fake_sync), \
             patch.object(web, "want_popular_for_artist", fake_want):
            out = web._run_empty_sweep(
                None, db, [a1, a2], resync=True, want_scope="popular",
                popular_top_n=25)

        self.assertEqual(out["processed"], 2)
        self.assertEqual(out["albums_synced"], 6)
        self.assertEqual(out["albums_wanted"], 4)
        self.assertEqual(out["no_popularity"], 0)
        self.assertEqual(out["errors"], 0)
        # sync precedes want for each artist
        self.assertEqual(calls[0], ("sync", a1))
        # ...and the sweep's top-N reaches every want call, not just the first.
        self.assertEqual(calls[1], ("want", a1, 25))
        self.assertEqual(calls[3], ("want", a2, 25))
        self.assertEqual(out["popular_top_n"], 25)

    def test_want_mode_counts_no_popularity(self):
        db = self._db()
        a1 = self._artist(db, "A1")

        def fake_want(sources, d, aid, top_n=None):
            return {"albums_marked": 0, "top_tracks_found": 0}

        with patch.object(web, "want_popular_for_artist", fake_want):
            out = web._run_empty_sweep(
                None, db, [a1], resync=False, want_scope="popular",
                popular_top_n=10)
        self.assertEqual(out["processed"], 1)
        self.assertEqual(out["no_popularity"], 1)
        self.assertEqual(out["albums_wanted"], 0)

    def test_one_artist_error_does_not_abort(self):
        db = self._db()
        a1 = self._artist(db, "A1")
        a2 = self._artist(db, "A2")

        def fake_want(sources, d, aid, top_n=None):
            if aid == a1:
                raise RuntimeError("boom")
            return {"albums_marked": 1, "top_tracks_found": 3}

        with patch.object(web, "want_popular_for_artist", fake_want):
            out = web._run_empty_sweep(
                None, db, [a1, a2], resync=False, want_scope="popular",
                popular_top_n=10)
        self.assertEqual(out["errors"], 1)
        self.assertEqual(out["processed"], 2)
        self.assertEqual(out["albums_wanted"], 1)
        self.assertIn("A1", out["error_names"])

    def test_all_scope_wants_whole_discography(self):
        db = self._db()
        a1 = self._artist(db, "A1")
        self._album(db, a1, "One", 1)
        self._album(db, a1, "Two", 2)

        called = []

        def fake_want(sources, d, aid, top_n=None):
            called.append(aid)
            return {"albums_marked": 0, "top_tracks_found": 0}

        with patch.object(web, "want_popular_for_artist", fake_want), \
             patch.object(web, "fetch_tracks_only_for_artist", lambda *a: None):
            out = web._run_empty_sweep(
                None, db, [a1], resync=False, want_scope="all",
                popular_top_n=10)

        # The whole-discography branch bypasses the popularity matcher.
        self.assertEqual(called, [])
        self.assertEqual(out["albums_wanted"], 2)
        self.assertEqual(out["no_popularity"], 0)
        self.assertTrue(all(a["wanted"] for a in db.get_albums_for_artist(a1)))

    def test_all_scope_respects_monitor_mode(self):
        # Unlike the importers, this sweep does not force monitor-all: an
        # artist narrowed on purpose stays narrowed, and the tally says so.
        db = self._db()
        a1 = self._artist(db, "A1")
        self._album(db, a1, "One", 1)
        db.set_monitor_mode(a1, "none")

        with patch.object(web, "fetch_tracks_only_for_artist", lambda *a: None):
            out = web._run_empty_sweep(
                None, db, [a1], resync=False, want_scope="all",
                popular_top_n=10)

        self.assertEqual(out["albums_wanted"], 0)
        self.assertFalse(any(a["wanted"] for a in db.get_albums_for_artist(a1)))
        self.assertEqual(db.get_artist(a1)["monitor_mode"], "none")

    def test_all_scope_counts_only_newly_wanted(self):
        # albums_wanted means "newly put on the Wanted page", so an album
        # already wanted must not be tallied again.
        db = self._db()
        a1 = self._artist(db, "A1")
        already = self._album(db, a1, "One", 1)
        self._album(db, a1, "Two", 2)
        db.set_album_wanted(already, True)

        with patch.object(web, "fetch_tracks_only_for_artist", lambda *a: None):
            out = web._run_empty_sweep(
                None, db, [a1], resync=False, want_scope="all",
                popular_top_n=10)

        self.assertEqual(out["albums_wanted"], 1)

    def test_resync_with_all_scope_syncs_before_wanting(self):
        db = self._db()
        a1 = self._artist(db, "A1")
        calls = []

        class _Rep:
            def __init__(self, n): self.albums_synced = n; self.errors = []

        def fake_sync(sources, d, aid):
            calls.append("sync")
            # The sync is what discovers the release, so the want step must
            # run after it to see anything at all.
            self._album(db, a1, "Discovered", 1)
            return _Rep(1)

        with patch.object(web, "sync_artist", fake_sync), \
             patch.object(web, "fetch_tracks_only_for_artist", lambda *a: None):
            out = web._run_empty_sweep(
                None, db, [a1], resync=True, want_scope="all",
                popular_top_n=10)

        self.assertEqual(calls, ["sync"])
        self.assertEqual(out["albums_synced"], 1)
        self.assertEqual(out["albums_wanted"], 1)


@unittest.skipUnless(_HAS_TESTCLIENT, "starlette TestClient unavailable")
class ArtistAlbumPagingTest(_RouteFixture):
    """The artist album table pages via a revealed sentinel, the same idiom the
    library index uses. Seeds more albums than one page holds so the sentinel
    and the cap are both exercised."""

    def setUp(self):
        super().setUp()
        self.artist_id = self._artist("Prolific")
        self.db.upsert_albums(self.artist_id, [
            {
                "title": f"Release {i:03d}", "year": 1970 + i, "thumb": None,
                "release_type": "Album", "source": "discogs",
                "source_priority": 0, "discogs_master_id": i,
                "mb_release_group_id": None, "deezer_album_id": None,
            }
            for i in range(web._ALBUM_PAGE + 20)
        ])

    def _rows(self, text):
        return text.count('class="album-group"')

    def test_first_load_renders_the_table_chrome(self):
        r = self.client.get(f"/ui/artists/{self.artist_id}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("<table", r.text)

    def test_first_page_is_capped(self):
        r = self.client.get(f"/ui/artists/{self.artist_id}", headers=_HEADERS)
        self.assertEqual(self._rows(r.text), web._ALBUM_PAGE)

    def test_first_page_carries_a_sentinel(self):
        r = self.client.get(f"/ui/artists/{self.artist_id}", headers=_HEADERS)
        self.assertIn("album-sentinel", r.text)

    def test_scroll_in_page_returns_rows_without_table_chrome(self):
        r = self.client.get(
            f"/ui/artists/{self.artist_id}/albums?offset={web._ALBUM_PAGE}",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<table", r.text)
        self.assertEqual(self._rows(r.text), 20)

    def test_last_page_has_no_sentinel(self):
        r = self.client.get(
            f"/ui/artists/{self.artist_id}/albums?offset={web._ALBUM_PAGE}",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn('class="album-group"', r.text)  # the last page's rows
        self.assertNotIn("album-sentinel", r.text)

    def test_sort_change_restarts_from_the_first_page(self):
        r = self.client.get(
            f"/ui/artists/{self.artist_id}/albums?sort=title&dir=desc",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("<table", r.text)
        self.assertEqual(self._rows(r.text), web._ALBUM_PAGE)

    def test_title_filter_narrows_the_table(self):
        r = self.client.get(
            f"/ui/artists/{self.artist_id}/albums?q=Release+005",
            headers=_HEADERS,
        )
        self.assertEqual(self._rows(r.text), 1)
        self.assertIn("Release 005", r.text)

    def test_title_filter_no_match_names_the_term(self):
        r = self.client.get(
            f"/ui/artists/{self.artist_id}/albums?q=zzzznothing&owned=all",
            headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("zzzznothing", r.text)

    def test_negative_offset_does_not_error(self):
        r = self.client.get(
            f"/ui/artists/{self.artist_id}/albums?offset=-5", headers=_HEADERS,
        )
        self.assertEqual(r.status_code, 200)

    def test_hero_counts_the_discography_not_the_page(self):
        # The hero describes the artist. Counting `albums` (one page) made it
        # claim "100 releases" for a 120-release artist.
        r = self.client.get(f"/ui/artists/{self.artist_id}", headers=_HEADERS)
        total = web._ALBUM_PAGE + 20
        self.assertIn(f"{total:,} releases", r.text)
        self.assertNotIn(f"{web._ALBUM_PAGE} releases", r.text)

    def test_hero_counts_survive_a_filter(self):
        # A filtered view must not shrink the hero's description of the artist.
        r = self.client.get(
            f"/ui/artists/{self.artist_id}?q=Release+005", headers=_HEADERS,
        )
        self.assertIn(f"{web._ALBUM_PAGE + 20:,} releases", r.text)

    def test_downloader_role_still_pinned_to_owned(self):
        # The role gate must survive the paging rewrite: a downloader never
        # sees an unowned release, whatever ?owned= the URL asks for.
        with patch.object(web, "_is_member", return_value=False):
            r = self.client.get(
                f"/ui/artists/{self.artist_id}/albums?owned=all",
                headers=_HEADERS,
            )
        self.assertEqual(r.status_code, 200)
        # Nothing is owned in this fixture, so an owned-pinned view is empty.
        self.assertEqual(self._rows(r.text), 0)


@unittest.skipUnless(_HAS_TESTCLIENT, "starlette TestClient unavailable")
class SearchPartialTest(_RouteFixture):
    """GET /ui/partials/search — the topbar search fragment."""

    def setUp(self):
        super().setUp()
        self.artist_id = self._artist("Radiohead")
        self.db.upsert_albums(self.artist_id, [{
            "title": "Kid A", "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])

    def test_requires_auth(self):
        r = self.client.get("/ui/partials/search?q=kid",
                            follow_redirects=False)
        self.assertIn(r.status_code, (303, 401, 403))

    def test_blank_query_renders_the_prompt_state(self):
        r = self.client.get("/ui/partials/search?q=", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Search artists and albums", r.text)

    def test_no_match_renders_an_empty_state_naming_the_term(self):
        r = self.client.get("/ui/partials/search?q=zzzznothing",
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("zzzznothing", r.text)
        self.assertIn("No matches", r.text)

    def test_match_renders_the_album_and_links_to_its_artist(self):
        r = self.client.get("/ui/partials/search?q=kid", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Kid A", r.text)
        self.assertIn(f"/ui/artists/{self.artist_id}", r.text)

    def test_artist_hit_is_rendered(self):
        r = self.client.get("/ui/partials/search?q=radio", headers=_HEADERS)
        self.assertIn("Radiohead", r.text)

    def test_punctuation_does_not_500(self):
        for term in ['kid"', "kid (", "AND", "*", "-kid"]:
            with self.subTest(term=term):
                r = self.client.get("/ui/partials/search",
                                    params={"q": term}, headers=_HEADERS)
                self.assertEqual(r.status_code, 200)

    def test_html_in_the_term_is_escaped(self):
        # The term is echoed back in the no-match state, so it must not be
        # able to inject markup into the panel.
        r = self.client.get("/ui/partials/search",
                            params={"q": "<script>x</script>"},
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<script>x</script>", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FleetPanelTest(_RouteFixture):
    """The downloader panel's per-worker table (fleet phase 2). Every
    registered stack appears, including the ones fleet.status cannot query --
    a row that silently vanishes is worse than one reading "no URL set"."""

    def setUp(self):
        super().setUp()
        # The fixture workers have hostnames like http://a:8265, so an
        # unpatched fleet.status spent seconds per test resolving names that
        # do not exist. This returns exactly what the failed lookup returned,
        # instantly. Tests below that need a different reachability picture
        # patch it again inside the test.
        def _unreachable(base_url, **kw):
            # Mirrors downloader.status's own two failure shapes rather than
            # collapsing them: `configured` is what the template reads to say
            # "no URL set", so a stub that always claimed True would quietly
            # rewrite the assertion in
            # test_a_worker_that_claimed_before_being_registered_is_shown.
            if not base_url:
                return {"configured": False, "reachable": False,
                        "error": "downloader not configured: set SOULARR_URL"}
            return {"configured": True, "reachable": False,
                    "error": "connection failed"}

        patcher = patch.object(web.downloader, "status", _unreachable)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_panel_lists_each_worker(self):
        self.db.upsert_worker("stack-alpha", base_url="http://a:8265")
        self.db.upsert_worker("stack-beta", base_url="http://b:8265")
        html = self.client.get("/ui/partials/downloader-status",
                               headers=_HEADERS).text
        self.assertIn("stack-alpha", html)
        self.assertIn("stack-beta", html)

    def test_a_disabled_worker_is_shown_but_marked(self):
        """It must not simply disappear -- an operator who disabled a stack
        needs to see that it is disabled, not wonder where it went."""
        self.db.upsert_worker("paused-stack", base_url="http://a:8265",
                              enabled=False)
        html = self.client.get("/ui/partials/downloader-status",
                               headers=_HEADERS).text
        self.assertIn("paused-stack", html)
        self.assertIn("disabled", html)

    def test_a_worker_that_claimed_before_being_registered_is_shown(self):
        """touch_worker creates it with no base_url, so fleet.status never
        queries it. An unexpected stack is exactly what an operator needs to
        see."""
        self.db.touch_worker("surprise")
        html = self.client.get("/ui/partials/downloader-status",
                               headers=_HEADERS).text
        self.assertIn("surprise", html)
        self.assertIn("no URL set", html)

    def test_the_api_key_never_reaches_the_page(self):
        self.db.upsert_worker("s1", base_url="http://a:8265",
                              api_key="supersecret")
        r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("<td>s1</td>", r.text)  # the worker IS on the page; its key is not
        self.assertNotIn("supersecret", r.text)

    def test_a_workers_claim_count_is_shown(self):
        """"How much work is this stack holding" is the fleet question the
        wanted list cannot answer once there is more than one."""
        artist_id = self._artist("Radiohead")
        self.db.upsert_albums(artist_id, [{
            "title": "Kid A", "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(artist_id)[0]["id"]
        self.db.set_album_wanted(album_id, True)
        self.db.upsert_worker("s1", base_url="http://a:8265")
        self.db.claim_wanted_albums("s1", 1)
        rows = web._fleet_worker_rows(self.db, {"workers": {}})
        self.assertEqual(rows[0]["claims"], 1)

    def test_a_single_stack_deployment_grows_no_worker_table(self):
        """With nothing registered the fleet resolves from SOULARR_URL alone.
        The panel must read exactly as it did before phase 2 rather than
        sprouting a one-row table about a stack the operator never named."""
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        with patch.object(web.downloader, "status",
                          return_value={"configured": True, "reachable": True,
                                        "exists": True, "state": "running",
                                        "heartbeat_age": 4.0, "stale": False}):
            r = self.client.get("/ui/partials/downloader-status",
                                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="downloader-status"', r.text)
        self.assertNotIn("fleet-workers", r.text)

    _LIVE = {"configured": True, "reachable": True, "exists": True,
             "state": "running", "heartbeat_age": 4.0, "stale": False,
             "admitted": 1, "transferring": 1, "pending": 2}

    def _two_stacks(self, **per_worker):
        """Two registered stacks; `per_worker` overrides one stack's payload."""
        self.db.upsert_worker("alpha", base_url="http://a:8265")
        self.db.upsert_worker("beta", base_url="http://b:8265")

        def fn(base_url, **kw):
            over = per_worker.get(
                "alpha" if base_url == "http://a:8265" else "beta", {})
            return dict(self._LIVE, **over)
        return patch.object(web.downloader, "status", fn)

    def test_the_headline_reports_capacity_not_one_stacks_state(self):
        """A POOL has no single state. "Running" taken from whichever stack
        answered first reads as healthy while half the fleet is gone."""
        with self._two_stacks(beta={"reachable": False, "error": "refused"}):
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn("1 of 2 stacks up", html)

    def test_a_single_stack_keeps_its_state_headline(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        with patch.object(web.downloader, "status",
                          return_value=dict(self._LIVE)):
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn("Running", html)
        self.assertNotIn("stacks up", html)

    def test_the_switcher_offers_every_queried_stack(self):
        with self._two_stacks():
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn("dl-switcher", html)
        self.assertIn("All stacks", html)
        self.assertIn("worker=alpha", html)
        self.assertIn("worker=beta", html)

    def test_an_unreachable_stack_is_still_selectable(self):
        """Scoping to a down stack is HOW an operator reads its error and
        tries a Run against it. Hiding it would leave the switcher unable to
        reach the one stack anybody needs to look at."""
        with self._two_stacks(beta={"reachable": False, "error": "refused"}):
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn("worker=beta", html)

    def test_each_switcher_option_is_a_real_page_url(self):
        """href="#" would make the options dead without JS and unshareable.
        /ui/downloader?worker= is a real URL a plain navigation honours."""
        with self._two_stacks():
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn('href="/ui/downloader?worker=beta"', html)
        self.assertIn('href="/ui/downloader"', html)
        self.assertNotIn('href="#"', html)

    def test_the_page_preselects_the_worker_from_its_url(self):
        """Otherwise a shared link renders the pool view and the selection is
        lost on the very first fetch."""
        html = self.client.get("/ui/downloader?worker=beta",
                               headers=_HEADERS).text
        self.assertIn(
            'hx-get="/ui/partials/downloader-status?worker=beta"', html)

    def test_the_page_without_a_worker_asks_for_the_pool(self):
        html = self.client.get("/ui/downloader", headers=_HEADERS).text
        self.assertIn('hx-get="/ui/partials/downloader-status"', html)

    def test_a_single_stack_deployment_has_no_switcher(self):
        """Nothing to switch between; the row would be pure chrome."""
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        with patch.object(web.downloader, "status",
                          return_value=dict(self._LIVE)):
            r = self.client.get("/ui/partials/downloader-status",
                                headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="downloader-status"', r.text)
        self.assertNotIn("dl-switcher", r.text)

    def test_scoping_shows_that_stacks_own_state(self):
        with self._two_stacks(beta={"state": "paused", "pending": 99}):
            html = self.client.get(
                "/ui/partials/downloader-status?worker=beta",
                headers=_HEADERS).text
        self.assertIn("Paused", html)
        self.assertIn("99", html)
        # The table still lists everybody: the point of scoping is to act on
        # one stack while still seeing the rest.
        self.assertIn("alpha", html)

    def test_a_stray_soularr_key_cannot_replace_the_fleet_view(self):
        """downloader.status spreads Soularr's body VERBATIM, so a stack whose
        payload happened to carry `workers` or `stale_workers` would, on a
        scoped panel, overwrite seekr's own. Same rule downloader.py states for
        its transport envelope: seekr's answer wins over the upstream body."""
        hostile = {"workers": "not a mapping", "worker_count": 99,
                   "stale_workers": [{"name": "invented"}],
                   "selectable_workers": [], "worker_rows": []}
        with self._two_stacks(beta=hostile):
            html = self.client.get(
                "/ui/partials/downloader-status?worker=beta",
                headers=_HEADERS).text
        # The switcher and the table survive; the invented warning does not.
        self.assertIn("worker=alpha", html)
        self.assertIn("<td>beta</td>", html)
        self.assertNotIn("invented", html)

    def test_a_scoped_panel_keeps_its_scope_on_every_url_it_emits(self):
        """The 5s poll and the control buttons must carry the selection, or
        the panel snaps back to the pool and the buttons silently widen from
        one stack to the whole fleet."""
        with self._two_stacks(), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            html = self.client.get(
                "/ui/partials/downloader-status?worker=beta",
                headers=_HEADERS).text
        self.assertIn('hx-get="/ui/partials/downloader-status?worker=beta"',
                      html)
        self.assertIn('hx-post="/ui/downloader/run?worker=beta"', html)
        self.assertIn('data-selected-worker="beta"', html)

    def test_an_unscoped_panel_emits_pool_wide_urls(self):
        with self._two_stacks(), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn('hx-post="/ui/downloader/run"', html)
        self.assertIn('data-selected-worker=""', html)

    def test_the_panel_shows_the_overflow_backlog(self):
        off = {"state": "idle", "key": "K1", "held_albums": 7, "held_gb": 3.2}
        with self._two_stacks(alpha={"offload": off}):
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn("Overflow backlog", html)
        self.assertIn("7 album(s)", html)

    def test_the_row_names_an_offload_in_progress(self):
        off = {"state": "offloading", "pass_moved_gb": 4.0,
               "pass_target_gb": 20.0, "key": "K1", "held_albums": 1,
               "held_gb": 4.0}
        with self._two_stacks(alpha={"state": "paused",
                                     "pause_reason": "disk",
                                     "offload": off}):
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertIn("offloading 4.0/20.0GB", html)

    def test_a_panel_with_no_offload_anywhere_says_nothing_about_it(self):
        with self._two_stacks():
            html = self.client.get("/ui/partials/downloader-status",
                                   headers=_HEADERS).text
        self.assertNotIn("Overflow backlog", html)

    def test_a_scoped_command_targets_only_that_stack(self):
        seen = []

        def fake_command(base_url, api_key, action, **kw):
            seen.append(base_url)
            return 200, {"ok": True}

        with self._two_stacks(), self._no_csrf(), \
             patch.object(web.downloader, "command", fake_command), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            r = self.client.post("/ui/downloader/pause?worker=beta",
                                 headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, ["http://b:8265"])
        # And the re-render stays scoped rather than snapping to the pool.
        self.assertIn('data-selected-worker="beta"', r.text)

    def test_an_unscoped_command_reaches_every_stack(self):
        seen = []

        def fake_command(base_url, api_key, action, **kw):
            seen.append(base_url)
            return 200, {"ok": True}

        with self._two_stacks(), self._no_csrf(), \
             patch.object(web.downloader, "command", fake_command), \
             patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            self.client.post("/ui/downloader/pause", headers=_HEADERS)
        self.assertEqual(sorted(seen), ["http://a:8265", "http://b:8265"])

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_a_stack_that_stopped_taking_work_is_warned_about(self):
        """The silent half-capacity failure: the API answers, the daemon does
        not claim. Only last_seen shows it, so only this warning can."""
        self.db.upsert_worker("gone-quiet", base_url="http://a:8265")
        with self.db._tx() as conn:
            conn.execute("UPDATE download_workers "
                         "SET last_seen = '2000-01-01T00:00:00+00:00'")
        html = self.client.get("/ui/partials/downloader-status",
                               headers=_HEADERS).text
        self.assertIn("stopped", html)
        self.assertIn("gone-quiet", html)

    def test_a_freshly_seen_stack_is_not_warned_about(self):
        self.db.upsert_worker("busy", base_url="http://a:8265")
        r = self.client.get("/ui/partials/downloader-status", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("<td>busy</td>", r.text)  # listed, just not warned about
        self.assertNotIn("stopped taking work", r.text)

    def test_the_stream_route_accepts_a_worker(self):
        """Per-worker, not merged: interleaving N stacks' logs creates an
        ordering problem worth more than the convenience (spec 7.2)."""
        self.db.upsert_worker("s1", base_url="http://a:8265")
        r = self.client.get("/ui/downloader/stream?worker=s1",
                            headers=_HEADERS)
        self.assertIn(r.status_code, (200, 502))

    def test_the_stream_route_404s_an_unknown_worker(self):
        """An empty stream would read as 'this stack is quiet'."""
        self.db.upsert_worker("s1", base_url="http://a:8265")
        r = self.client.get("/ui/downloader/stream?worker=nope",
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 404)


class DownloaderViewAllowlistTest(unittest.TestCase):
    """`_downloader_view` is an ALLOWLIST, and Jinja's default Undefined is
    SILENT for the two things this template does with it: `{{ x }}` renders ''
    and `{% if x %}` is False. So a key the template reads but the view forgets
    to copy does not error -- it quietly renders the idle/absent branch for
    ever. That is not a hypothetical: the phase 2 fan-out would have rendered
    every fleet as "No daemon" for exactly this reason.

    This asserts the two halves stay in step by reading the template itself,
    so a key added to the markup without a matching copy fails here rather
    than in production."""

    _TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "_downloader_status.html"

    # Names bound inside the template rather than supplied by the view: Jinja
    # `{% set %}` locals, and the loop variable of the worker table.
    _TEMPLATE_LOCALS = {"scope", "meta", "fi", "w"}

    def test_the_view_copies_every_key_the_template_reads(self):
        markup = self._TEMPLATE.read_text(encoding="utf-8")
        read = set(re.findall(r"\bdl\.([a-zA-Z_][a-zA-Z0-9_]*)", markup))
        read -= self._TEMPLATE_LOCALS
        # A rich payload, so nothing is omitted merely because it was falsy.
        supplied = set(web._downloader_view(
            {"configured": True, "reachable": True, "exists": True,
             "state": "running", "heartbeat_age": 4.0, "stale": False,
             "admitted": 1, "transferring": 1, "pending": 1, "importing": 1,
             "version": "v", "cycle": 1, "slskd_healthy": True,
             "last_cycle_outcome": "ok", "force_import": {"state": "idle"},
             "workers": {}, "worker_rows": [], "workers_up": 1,
             "workers_down": 0, "worker_count": 1, "stale_workers": [],
             "selected_worker": None, "selectable_workers": []},
            has_key=True))
        missing = read - supplied
        self.assertEqual(
            missing, set(),
            f"_downloader_status.html reads dl.{{{sorted(missing)}}} but "
            "_downloader_view does not copy it; Jinja renders that silently "
            "as empty/false rather than erroring")


class DownloaderDiskPauseViewTest(unittest.TestCase):
    """Soularr reports state="paused" for BOTH an operator pause and its own
    disk-headroom pause, so the panel has to read `pause_reason` to tell them
    apart. It matters for one button: Resume clears only the operator's pause,
    so offering it for a disk pause is a control that visibly does nothing while
    the disk stays full."""

    def _view(self, **status):
        payload = {"configured": True, "reachable": True, "exists": True,
                   "stale": False, "heartbeat_age": 4.0, "state": "paused"}
        payload.update(status)
        return web._downloader_view(payload, has_key=True)

    def test_a_disk_pause_does_not_offer_resume(self):
        v = self._view(pause_reason="disk", disk_free_gb=8.2)
        self.assertFalse(v["paused"])
        self.assertTrue(v["disk_paused"])

    def test_a_disk_pause_is_named_in_the_label(self):
        v = self._view(pause_reason="disk", disk_free_gb=8.2)
        self.assertIn("disk", v["label"].lower())

    def test_an_operator_pause_still_offers_resume(self):
        v = self._view(pause_reason="operator")
        self.assertTrue(v["paused"])
        self.assertFalse(v["disk_paused"])

    def test_a_pause_with_no_reason_reads_as_an_operator_pause(self):
        # Backwards compatibility: a Soularr predating the gate sends no reason,
        # and the only pause it has is the operator's. Without this the Resume
        # button would vanish from every older stack in the fleet.
        v = self._view()
        self.assertTrue(v["paused"])
        self.assertFalse(v["disk_paused"])

    def test_both_pauses_offer_resume_and_report_the_disk(self):
        # The operator paused during a disk pause: Resume is still theirs to
        # press (it clears their half), and the disk notice must still show.
        v = self._view(pause_reason="operator+disk", disk_free_gb=8.2)
        self.assertTrue(v["paused"])
        self.assertTrue(v["disk_paused"])

    def test_free_space_is_passed_through(self):
        self.assertEqual(self._view(pause_reason="disk",
                                    disk_free_gb=8.2)["disk_free_gb"], 8.2)

    def test_a_running_daemon_is_neither(self):
        v = self._view(state="running")
        self.assertFalse(v["paused"])
        self.assertFalse(v["disk_paused"])

    def test_a_pool_does_not_inherit_one_stacks_disk_pause(self):
        """fleet.status builds the pool payload by COPYING one representative
        worker's whole result, so scalar fields like pause_reason belong to that
        stack alone. Measured live on the two-stack test environment: stack 1
        disk-paused, stack 2 running, and the pool payload carried
        pause_reason='disk'. Rendering the panel's "admission paused, N GB free"
        notice off that would tell an operator the whole fleet had stopped when
        half of it was downloading normally. The per-stack rows are where this
        belongs once there is more than one."""
        v = self._view(pause_reason="disk", disk_free_gb=8.2,
                       worker_count=2, workers_up=2)
        self.assertFalse(v["disk_paused"])

    def test_scoping_the_panel_to_one_stack_shows_its_disk_pause(self):
        v = self._view(pause_reason="disk", disk_free_gb=8.2,
                       worker_count=2, workers_up=2, selected_worker="soularr")
        self.assertTrue(v["disk_paused"])

    def test_a_single_stack_deployment_still_shows_it(self):
        # The common case, and the pre-fleet one: nothing to misattribute.
        v = self._view(pause_reason="disk", disk_free_gb=8.2, worker_count=1)
        self.assertTrue(v["disk_paused"])

    def test_a_pause_held_for_the_offload_says_so(self):
        # [Offload] mode = rclone keeps the disk pause until its move has
        # finished, with free space already past the resume threshold: "low
        # disk, 40GB free" would read as a contradiction.
        v = self._view(pause_reason="disk", disk_free_gb=40.0, offload_hold=True)
        self.assertTrue(v["disk_paused"])
        self.assertTrue(v["offload_hold"])
        self.assertIn("offload", v["label"].lower())
        self.assertNotIn("low disk", v["label"].lower())

    def test_an_operator_pause_during_the_hold_names_both(self):
        v = self._view(pause_reason="operator+disk", disk_free_gb=40.0,
                       offload_hold=True)
        self.assertIn("operator", v["label"].lower())
        self.assertIn("offload", v["label"].lower())

    def test_a_build_without_the_hold_field_reads_as_low_disk(self):
        v = self._view(pause_reason="disk", disk_free_gb=8.2)
        self.assertFalse(v["offload_hold"])
        self.assertIn("low disk", v["label"].lower())

    def test_a_pool_does_not_inherit_one_stacks_offload_hold(self):
        v = self._view(pause_reason="disk", disk_free_gb=40.0, offload_hold=True,
                       worker_count=2, workers_up=2)
        self.assertFalse(v["offload_hold"])

    def test_the_notice_names_the_offload_not_the_space(self):
        env = web.templates.env
        html = env.get_template("_downloader_status.html").render(
            dl=self._view(pause_reason="disk", disk_free_gb=40.0, offload_hold=True,
                          offload={"state": "offloading", "pass_moved_gb": 12.0,
                                   "pass_target_gb": 30.0}),
            flash=None)
        self.assertIn("until the offload", html)
        self.assertNotIn("only <strong>40.0GB</strong>", html)

    def _render_offload(self, offload):
        return web.templates.env.get_template("_downloader_status.html").render(
            dl=self._view(pause_reason="disk", disk_free_gb=8.0, offload=offload),
            flash=None)

    def test_a_full_box_shows_its_free_space(self):
        html = self._render_offload({"state": "overflow_full", "remote_free_gb": 48.5})
        self.assertIn("overflow full (48.5GB free on the box)", html)

    def test_a_full_box_without_a_figure_says_only_that(self):
        # An older Soularr, or no measurement yet: no "(GB free)" with a blank.
        html = self._render_offload({"state": "overflow_full"})
        self.assertIn("overflow full", html)
        self.assertNotIn("GB free on the box", html)


class DownloaderWorkerRowDiskPauseTest(unittest.TestCase):
    """With a fleet, WHICH stack is disk-paused is the useful fact, and the rows
    are the only place it can be said."""

    class _DB:
        def list_workers(self):
            # departed_at is present and None: db.list_workers returns real
            # rows, so every column exists. _fleet_worker_rows reads it
            # directly rather than with .get(), so a genuinely missing column
            # stays a loud migration failure instead of rendering as "present".
            return [{"name": "soularr", "enabled": 1,
                     "base_url": "http://soularr:8265", "last_seen": "t",
                     "departed_at": None},
                    {"name": "soularr2", "enabled": 1,
                     "base_url": "http://soularr2:8265", "last_seen": "t",
                     "departed_at": None}]

        def claim_counts_by_worker(self):
            return {"soularr": 1, "soularr2": 30}

    def _rows(self):
        result = {"workers": {
            "soularr": {"reachable": True, "state": "paused",
                        "pause_reason": "disk", "disk_free_gb": 17.3,
                        "heartbeat_age": 3.0,
                        "offload": {"state": "offloading", "pass_moved_gb": 4.0,
                                    "pass_target_gb": 20.0}},
            "soularr2": {"reachable": True, "state": "running",
                         "heartbeat_age": 2.0},
        }}
        return {r["name"]: r for r in web._fleet_worker_rows(self._DB(), result)}

    def test_the_row_carries_the_stacks_offload(self):
        rows = self._rows()
        self.assertEqual(rows["soularr"]["offload"]["state"], "offloading")
        self.assertIsNone(rows["soularr2"]["offload"])

    def test_the_disk_paused_stack_is_marked(self):
        rows = self._rows()
        self.assertTrue(rows["soularr"]["paused"])
        self.assertTrue(rows["soularr"]["disk_paused"])
        self.assertEqual(rows["soularr"]["disk_free_gb"], 17.3)

    def test_the_healthy_stack_is_not(self):
        rows = self._rows()
        self.assertFalse(rows["soularr2"]["paused"])
        self.assertFalse(rows["soularr2"]["disk_paused"])

    def test_the_row_carries_an_offload_hold(self):
        result = {"workers": {
            "soularr": {"reachable": True, "state": "paused",
                        "pause_reason": "disk", "disk_free_gb": 40.0,
                        "offload_hold": True, "heartbeat_age": 3.0}}}
        rows = {r["name"]: r for r in web._fleet_worker_rows(self._DB(), result)}
        self.assertTrue(rows["soularr"]["offload_hold"])
        self.assertFalse(rows["soularr2"]["offload_hold"])


class OverflowBacklogTest(unittest.TestCase):
    """The O10 figure: a wanted-list batch is done only when the stacks are
    idle AND this is 0. A box shared by two stacks must count ONCE."""

    def _src(self, key, albums, gb):
        return {"offload": {"state": "idle", "key": key,
                            "held_albums": albums, "held_gb": gb}}

    def test_sums_distinct_boxes(self):
        b = web._overflow_backlog([self._src("K1", 3, 1.5),
                                   self._src("K2", 2, 1.0)])
        self.assertEqual(b, {"albums": 5, "gb": 2.5, "boxes": 2})

    def test_a_shared_box_counts_once(self):
        b = web._overflow_backlog([self._src("K1", 3, 1.5),
                                   self._src("K1", 3, 1.5)])
        self.assertEqual(b, {"albums": 3, "gb": 1.5, "boxes": 1})

    def test_none_when_nobody_reports_figures(self):
        self.assertIsNone(web._overflow_backlog([{}, {"offload": None},
                                                 {"offload": {"state": "off"}}]))

    def test_zero_is_reported_not_hidden(self):
        # 0 is the answer an operator is waiting for before loading the next
        # batch; hiding it would read the same as "not configured".
        b = web._overflow_backlog([self._src("K1", 0, 0.0)])
        self.assertEqual(b["albums"], 0)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class QueueWorkerColumnTest(_RouteFixture):
    """"Which stack is pulling this album" — the question the Queue page
    exists to answer once there is more than one (spec §7.3)."""

    def setUp(self):
        super().setUp()
        artist_id = self._artist("Radiohead")
        self.db.upsert_albums(artist_id, [{
            "title": "Kid A", "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(artist_id)[0]["id"]
        self.db.set_album_wanted(self.album_id, True)

    def _live(self):
        return {"configured": True, "reachable": True, "supported": True,
                "error": None, "updated_at": "2026-08-31T00:00:00+00:00",
                "albums": [{"album_id": self.album_id, "state": "downloading",
                            "artist": "Radiohead", "title": "Kid A",
                            "files": 9, "bytes_done": 50, "bytes_total": 100}]}

    def test_a_fleet_labels_the_row_with_its_worker(self):
        self.db.upsert_worker("stack-alpha", base_url="http://a:8265")
        self.db.upsert_worker("stack-beta", base_url="http://b:8265")
        with patch.object(downloader, "queue", return_value=self._live()):
            # Rows render in a group's fragment; expand=all has them all.
            html = self.client.get("/ui/partials/queue?expand=all",
                                   headers=_HEADERS).text
        self.assertIn("queue-worker", html)
        self.assertIn("stack-beta", html)

    def test_a_single_stack_deployment_grows_no_worker_label(self):
        """It would be a column of "default" answering a question nobody can
        ask yet."""
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        with patch.object(downloader, "queue", return_value=self._live()):
            # Rows render in a group's fragment; expand=all has them all.
            html = self.client.get("/ui/partials/queue?expand=all",
                                   headers=_HEADERS).text
        self.assertIn("Downloading", html)          # the row still renders
        self.assertNotIn("queue-worker", html)

    def test_the_15s_tick_agrees_with_the_full_render(self):
        """The poll patches badges into rows the full render produced. If the
        two disagreed about which stacks exist, a row would be repainted with
        another worker's state."""
        self.db.upsert_worker("stack-alpha", base_url="http://a:8265")
        self.db.upsert_worker("stack-beta", base_url="http://b:8265")
        with patch.object(downloader, "queue", return_value=self._live()):
            states = self.client.get("/ui/partials/queue-states",
                                     headers=_HEADERS).json()["states"]
        self.assertEqual(states[str(self.album_id)]["worker"], "stack-beta")


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class QueuePageTest(_RouteFixture):
    """/ui/queue — seekr's wanted rows joined to Soularr's live per-album state
    by album id. The page is seekr data first: a downloader that is missing,
    unreachable or too old degrades to a banner, never a blank page or a 500."""

    _UNREACHABLE = {"configured": True, "reachable": False, "supported": False,
                    "albums": [],
                    "error": "connection refused or host unreachable"}
    _UNCONFIGURED = {"configured": False, "reachable": False,
                     "supported": False, "albums": [],
                     "error": "downloader not configured: set SOULARR_URL"}
    _OLD_SOULARR = {"configured": True, "reachable": True, "supported": False,
                    "albums": [],
                    "error": "this Soularr has no /api/queue — live state "
                             "needs a newer downloader"}

    def setUp(self):
        super().setUp()
        self.artist_id = self._artist("Radiohead")
        self.db.upsert_albums(self.artist_id, [{
            "title": "Kid A", "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.db.set_album_wanted(self.album_id, True)

    def _live(self, **over):
        """A supported, reachable queue carrying this album in `state`."""
        album = {"album_id": self.album_id, "state": "downloading",
                 "artist": "Radiohead", "title": "Kid A", "files": 9,
                 "bytes_done": 50, "bytes_total": 100}
        album.update(over)
        return {"configured": True, "reachable": True, "supported": True,
                "albums": [album], "error": None,
                "updated_at": "2026-07-30T00:00:00+00:00"}

    def _get(self, live, path="/ui/queue"):
        with patch.object(downloader, "queue", return_value=live):
            return self.client.get(path, headers=_HEADERS)

    # --- access ------------------------------------------------------------
    def test_downloader_role_cannot_reach_the_queue(self):
        # The enforced boundary is webauth's default-deny allowlist (the
        # handler's _is_member check is defence in depth) — the queue exposes
        # the whole wanted list, which a downloader never sees.
        self.assertFalse(webauth.can_access("downloader", "GET", "/ui/queue"))
        self.assertFalse(
            webauth.can_access("downloader", "GET", "/ui/partials/queue"))

    def test_user_role_can_reach_the_queue(self):
        self.assertTrue(webauth.can_access("user", "GET", "/ui/queue"))
        self.assertTrue(
            webauth.can_access("user", "GET", "/ui/partials/queue"))

    # --- degraded downloader ----------------------------------------------
    def test_renders_wanted_rows_when_downloader_is_unreachable(self):
        # The whole point: a dead Soularr must not blank the page. The
        # operator's own wanted list is seekr data and always renders.
        r = self._get(self._UNREACHABLE)
        self.assertEqual(r.status_code, 200)
        self.assertIn("connection refused", r.text)
        self.assertIn("Radiohead", r.text)
        self.assertIn("Kid A", self._get(self._UNREACHABLE, path="/ui/partials/queue?expand=all").text)

    def test_renders_wanted_rows_when_downloader_is_unconfigured(self):
        r = self._get(self._UNCONFIGURED)
        self.assertEqual(r.status_code, 200)
        self.assertIn("SOULARR_URL", r.text)
        self.assertIn("Kid A", self._get(self._UNCONFIGURED, path="/ui/partials/queue?expand=all").text)

    def test_older_soularr_renders_without_live_state(self):
        r = self._get(self._OLD_SOULARR, path="/ui/partials/queue?expand=all")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Kid A", r.text)
        self.assertIn("newer downloader", r.text)
        # A missing endpoint is not a fault, so no error box.
        self.assertNotIn("error-box", r.text)

    # --- the join ----------------------------------------------------------
    def test_live_state_is_joined_by_album_id(self):
        r = self._get(self._live(), path="/ui/partials/queue?expand=all")
        self.assertIn("Downloading", r.text)

    def test_unknown_album_id_does_not_label_a_row(self):
        # Soularr may be downloading an album seekr no longer wants; that row
        # simply isn't on this page, and the wanted row stays "Waiting".
        r = self._get(self._live(album_id=self.album_id + 9999), path="/ui/partials/queue?expand=all")
        self.assertIn("Kid A", r.text)
        self.assertIn("Waiting", r.text)
        self.assertNotIn("Downloading", r.text)

    def test_null_state_falls_through_to_waiting(self):
        # Soularr publishes state=null for an album it couldn't classify.
        r = self._get(self._live(state=None), path="/ui/partials/queue?expand=all")
        self.assertIn("Waiting", r.text)

    def test_unrecognised_state_falls_through_to_waiting(self):
        # A future Soularr state must not blank a row.
        r = self._get(self._live(state="teleporting"), path="/ui/partials/queue?expand=all")
        self.assertIn("Waiting", r.text)
        self.assertEqual(r.status_code, 200)

    def test_state_labels_cover_every_soularr_state(self):
        for state, label in (("downloading", "Downloading"),
                             ("not_started", "Queued"),
                             ("stalled", "Stalled")):
            with self.subTest(state=state):
                r = self._get(self._live(state=state), path="/ui/partials/queue?expand=all")
                self.assertIn(label, r.text)

    def test_stalled_state_index_is_keyed_by_album_id(self):
        index = web._queue_state_index(self._live(state="stalled"))
        self.assertEqual(index[self.album_id]["label"], "Stalled")
        self.assertEqual(index[self.album_id]["percent"], 50)

    def test_state_index_skips_rows_without_an_album_id(self):
        # A snapshot row whose album_id never resolved (None) has nothing to
        # join to and must not become a key.
        index = web._queue_state_index(
            {"albums": [{"album_id": None, "state": "downloading"}]})
        self.assertEqual(index, {})

    def test_percent_is_none_without_a_known_total(self):
        index = web._queue_state_index(self._live(bytes_total=0))
        self.assertIsNone(index[self.album_id]["percent"])

    # --- the list itself ---------------------------------------------------
    def test_empty_queue_renders_the_empty_state(self):
        self.db.set_album_wanted(self.album_id, False)
        r = self._get(self._live())
        self.assertIn("Nothing wanted yet", r.text)

    def test_every_wanted_control_survived_the_move(self):
        page = self._get(self._live()).text
        rows = self._get(self._live(), path="/ui/partials/queue?expand=all").text
        for text, needle in (
            (page, 'id="select-all-wanted"'),        # select all
            (page, 'id="toggle-all-wanted"'),        # collapse/expand all
            (page, 'id="remove-selected-wanted"'),   # select-and-remove
            (page, 'class="wanted-export"'),         # Export .txt
            (page, 'wanted-group__drag'),            # drag-to-reorder handle
            (page, 'data-artist-id='),               # what Sortable posts back
            (page, 'wanted-group__toggle'),          # per-artist collapse
            (page, 'name="group_album_ids"'),        # a whole group's selection
            (page, '/ui/wanted/remove'),             # the remove form's action
            (rows, 'tracks-toggle'),                 # per-album tracks toggle
            (rows, 'name="album_ids"'),              # per-album selection
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    # --- the page renders headers; a group's rows load when it opens ----------
    # 3,000 wanted albums rendered every row into collapsed groups: 3.4 MB of
    # HTML, 37,091 DOM nodes, 4.3 s to DOMContentLoaded, all of it hidden.

    def test_the_page_renders_group_headers_not_rows(self):
        r = self._get(self._live())
        self.assertIn("Radiohead", r.text)
        self.assertIn(f'hx-get="/ui/partials/queue-group/{self.artist_id}"',
                      r.text)
        self.assertNotIn("Kid A", r.text)
        # The element, not the string: the page's script names the selector.
        self.assertIsNone(re.search(r'<input[^>]*name="album_ids"', r.text))

    def test_nothing_in_the_remove_form_inherits_its_confirm_or_target(self):
        # htmx attributes are inherited, and everything inside the remove
        # <form> that talks to the server -- the group loaders, "tracks",
        # "view artist" (a request too, under <body hx-boost>) -- asked
        # "Remove the selected releases?" first, and a loader swapped its rows
        # over the whole list. The form opts its descendants out, once, so a
        # control added later is covered without remembering an unset.
        for path in ("/ui/queue", "/ui/partials/queue?expand=all"):
            text = self._get(self._live(), path=path).text
            form = re.search(r'<form class="wanted-form".*?</form>', text,
                             re.S).group(0)
            opening = re.match(r'<form[^>]*>', form).group(0)
            with self.subTest(path=path):
                disinherit = re.search(r'hx-disinherit="([^"]*)"', opening)
                self.assertIsNotNone(disinherit)
                self.assertTrue({"hx-confirm", "hx-target"}
                                <= set(disinherit.group(1).split()))
                # The form's own request still asks, and still targets the list.
                self.assertIn('hx-confirm="Remove the selected', opening)
                self.assertIn('hx-target="#queue-list"', opening)

    def test_the_group_fragment_renders_that_artists_rows_with_live_state(self):
        other = self._artist("Portishead", sid="98")
        self.db.upsert_albums(other, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 3, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        self.db.set_album_wanted(self.db.get_albums_for_artist(other)[0]["id"],
                                 True)
        r = self._get(self._live(),
                      path=f"/ui/partials/queue-group/{self.artist_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Kid A", r.text)
        self.assertIn("Downloading", r.text)
        self.assertIn('name="album_ids"', r.text)
        self.assertNotIn("Dummy", r.text)
        self.assertNotIn("<html", r.text)

    def test_expand_all_renders_every_row_open(self):
        r = self._get(self._live(), path="/ui/partials/queue?expand=all")
        self.assertIn("Kid A", r.text)
        self.assertNotIn("wanted-group collapsed", r.text)

    def test_the_group_partial_is_for_members_only(self):
        self.assertTrue(webauth.can_access(
            "user", "GET", f"/ui/partials/queue-group/{self.artist_id}"))
        self.assertFalse(webauth.can_access(
            "downloader", "GET", f"/ui/partials/queue-group/{self.artist_id}"))

    def _second_wanted_album(self):
        self.db.upsert_albums(self.artist_id, [{
            "title": "Amnesiac", "year": 2001, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 2, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        other = [a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                 if a["id"] != self.album_id][0]
        self.db.set_album_wanted(other, True)
        return other

    def _remove(self, data):
        with patch.multiple(web, _csrf_header_ok=lambda r: True), \
             patch.object(downloader, "queue", return_value=self._live()):
            return self.client.post("/ui/wanted/remove", headers=_HEADERS,
                                    data=data)

    def test_a_group_box_posts_the_albums_its_group_showed(self):
        # Its rows may never have been loaded, so the header carries them.
        other = self._second_wanted_album()
        page = self._get(self._live()).text
        m = re.search(r'name="group_album_ids"\s+value="([^"]*)"', page)
        self.assertIsNotNone(m)
        self.assertEqual(sorted(int(x) for x in m.group(1).split()),
                         sorted([self.album_id, other]))

    def test_removing_a_group_unwants_exactly_what_it_showed(self):
        # Not "every wanted album of the artist as of the click": an import
        # can mark more wanted while the page sits open, and those were never
        # on screen. The group box posts the ids it rendered.
        other = self._second_wanted_album()           # wanted after render
        r = self._remove({"group_album_ids": [str(self.album_id)]})
        self.assertEqual(r.status_code, 200)
        still = [a["id"] for a in
                 self.db.get_all_wanted_missing(with_tracks=False)]
        self.assertEqual(still, [other])

    def test_opening_a_group_reuses_the_page_s_live_state(self):
        # The fleet call crosses the tailnet to every stack; the page render
        # and the 15 s poll already made it. A group open must not wait on it
        # again -- with a stack down, every open waited out its timeout.
        self._get(self._live())                       # the page: fetches
        with patch.object(downloader, "queue",
                          side_effect=AssertionError("fleet called")) as q:
            r = self.client.get(
                f"/ui/partials/queue-group/{self.artist_id}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(q.call_count, 0)
        self.assertIn("Kid A", r.text)
        self.assertIn("queue-state", r.text)          # live badges rendered

    def test_a_group_opened_long_after_the_last_fetch_fetches(self):
        self._get(self._live())
        with patch.object(web, "_QUEUE_LIVE_TTL", -1), \
             patch.object(downloader, "queue",
                          return_value=self._live()) as q:
            self.client.get(
                f"/ui/partials/queue-group/{self.artist_id}", headers=_HEADERS)
        self.assertEqual(q.call_count, 1)

    def test_a_malformed_group_value_removes_nothing_and_is_not_a_500(self):
        r = self._remove({"group_album_ids": ["x 9" + "9" * 30 + " -3"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            len(self.db.get_all_wanted_missing(with_tracks=False)), 1)

    def test_links_to_import_history(self):
        r = self._get(self._live())
        self.assertIn("/ui/imports", r.text)

    # --- the polling fragment ---------------------------------------------
    def test_partial_renders_the_list_alone(self):
        r = self._get(self._live(), path="/ui/partials/queue")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Radiohead", r.text)
        self.assertIn("in flight", r.text)   # the group's live rollup
        self.assertNotIn("<html", r.text)   # a fragment, not a page

    def test_a_stale_snapshot_is_shown_as_such_not_as_live_state(self):
        # downloader.queue() drops the albums of a stale snapshot, so the page
        # must not then render a badge column of "Waiting" rows implying the
        # downloader said so. It reports why instead.
        stale = {"configured": True, "reachable": True, "supported": True,
                 "albums": [], "stale": True,
                 "error": "the downloader stopped reporting its queue — "
                          "showing no live state"}
        r = self._get(stale, path="/ui/partials/queue?expand=all")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Kid A", r.text)                  # seekr's own data stands
        self.assertIn("stopped reporting", r.text)
        # No badge column: without this every row would render "Waiting",
        # implying the downloader had told us so. (Matching on the rendered
        # label, not the class — the poll script mentions .queue-state too.)
        self.assertNotIn(">Waiting<", r.text)
        self.assertNotIn("in flight", r.text)           # nor the group rollup
        # Not a fault of the transport, so not an error box.
        self.assertNotIn("error-box", r.text)

    def test_unknown_staleness_still_shows_live_state(self):
        # stale=None means "cannot tell", which must not cost the operator the
        # live column they would otherwise have.
        live = self._live()
        live["stale"] = None
        r = self._get(live, path="/ui/partials/queue?expand=all")
        self.assertIn("Downloading", r.text)

    def test_in_flight_counts_only_rows_the_page_shows(self):
        # The downloader's grab list is not the wanted list: it can still be
        # holding an album that has been downloaded, un-wanted or removed since.
        # Counting those made the summary contradict the rows underneath it —
        # "2 with the downloader now" above a single visible row.
        live = self._live()
        live["albums"].append({"album_id": self.album_id + 9999,
                               "state": "downloading", "artist": "Ghost",
                               "title": "Not wanted", "files": 1,
                               "bytes_done": 1, "bytes_total": 2})
        r = self._get(live)
        self.assertIn("<strong>1</strong> with the downloader now", r.text)
        self.assertNotIn("<strong>2</strong> with the downloader", r.text)

    def test_the_in_flight_figure_carries_every_wanted_id_for_the_poll(self):
        # A collapsed group's rows are not in the DOM, so the 15s poll counts
        # against these ids -- counting rendered rows said "none" as soon as
        # it ran on a page of closed groups.
        r = self._get(self._live())
        m = re.search(r'class="queue-inflight" data-album-ids="([^"]*)"',
                      r.text)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1).split(), [str(self.album_id)])

    def test_page_polls_on_two_cadences(self):
        # The frequent tick must be the cheap states endpoint, and the full
        # list — which re-runs the unpaged wanted query and rebuilds every row
        # — must be the slow one. Getting these the wrong way round is the
        # regression this pins: it is invisible on a short wanted list and
        # expensive on a long one.
        r = self._get(self._live())
        self.assertIn("/ui/partials/queue-states", r.text)
        self.assertIn("every 300s", r.text)
        self.assertNotIn("every 15s", r.text)
        # ...and the cheap tick is driven from script, not an hx-trigger, so it
        # keeps running while a selection suppresses the full refresh.
        self.assertIn("setInterval(pollStates, 15000)", r.text)

    def test_remove_re_renders_the_queue_list_with_live_state(self):
        # The remove action swaps the same container the poll does, so its
        # response has to be the queue list — not the retired wanted list.
        second = self._artist("Portishead", sid="99")
        self.db.upsert_albums(second, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 2, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        other = self.db.get_albums_for_artist(second)[0]["id"]
        self.db.set_album_wanted(other, True)
        with patch.multiple(web, _csrf_header_ok=lambda r: True), \
             patch.object(downloader, "queue", return_value=self._live()):
            r = self.client.post("/ui/wanted/remove", headers=_HEADERS,
                                 data={"album_ids": [other]})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Portishead", r.text)  # its only wanted album went
        self.assertIn("Radiohead", r.text)
        self.assertIn("in flight", r.text)     # live state survives the swap


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class QueueStatePollTest(_RouteFixture):
    """/ui/partials/queue-states — the cheap poll that advances the badges.

    The page used to re-render the entire, unpaged wanted list every 15s. This
    endpoint exists so the frequent poll costs one downloader call and nothing
    else: live states are bounded by the downloader's admit window, not by how
    many albums the operator has marked wanted.
    """

    _UNREACHABLE = QueuePageTest._UNREACHABLE
    _OLD_SOULARR = QueuePageTest._OLD_SOULARR

    def setUp(self):
        super().setUp()
        self.artist_id = self._artist("Radiohead")
        self.db.upsert_albums(self.artist_id, [{
            "title": "Kid A", "year": 2000, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        self.db.set_album_wanted(self.album_id, True)

    def _live(self):
        return {"configured": True, "reachable": True, "supported": True,
                "albums": [{"album_id": self.album_id, "state": "downloading",
                            "artist": "Radiohead", "title": "Kid A",
                            "files": 9, "bytes_done": 50, "bytes_total": 100}],
                "error": None}

    def _poll(self, live):
        with patch.object(downloader, "queue", return_value=live):
            return self.client.get("/ui/partials/queue-states", headers=_HEADERS)

    def test_never_touches_the_database(self):
        # The whole reason this endpoint exists. get_all_wanted_missing() is an
        # unindexed scan over every album; running it every 15s is what this
        # replaces, so a regression that reintroduces it must fail loudly.
        with patch.object(downloader, "queue", return_value=self._live()):
            with patch.object(self.db, "get_all_wanted_missing") as q:
                r = self.client.get("/ui/partials/queue-states",
                                    headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("states", r.json())  # it answered, without the scan
        q.assert_not_called()

    def test_returns_states_keyed_by_album_id(self):
        body = self._poll(self._live()).json()
        self.assertIn(str(self.album_id), body["states"])
        entry = body["states"][str(self.album_id)]
        self.assertEqual(entry["label"], "Downloading")
        self.assertEqual(entry["percent"], 50)

    def test_does_not_claim_a_page_scoped_count(self):
        # The in-flight figure is "rows on THIS page the downloader holds", and
        # only the page knows its own rows. Answering it here would mean
        # re-running the wanted query — the cost this endpoint exists to avoid.
        self.assertNotIn("in_flight", self._poll(self._live()).json())

    def test_is_not_cacheable(self):
        # Nothing sets validators on this response, and a browser will
        # heuristically cache a bare 200 — which would freeze every badge at
        # whatever the first tick returned.
        r = self._poll(self._live())
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_states_are_bounded_by_the_downloader_not_the_wanted_list(self):
        # An album the downloader is not holding contributes nothing to the
        # payload, which is what keeps this poll cheap for a large wanted list.
        body = self._poll({"configured": True, "reachable": True,
                           "supported": True, "albums": [], "error": None})
        self.assertEqual(body.json()["states"], {})

    def test_supported_flag_lets_the_page_leave_badges_alone(self):
        # Against an older or unreachable downloader the page renders no badge
        # column at all, so the poll must say so rather than blanking rows.
        body = self._poll(self._OLD_SOULARR).json()
        self.assertFalse(body["supported"])
        self.assertEqual(body["states"], {})

    def test_unreachable_downloader_is_not_an_error(self):
        r = self._poll(self._UNREACHABLE)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["supported"])

    def test_downloader_role_cannot_poll_it(self):
        self.assertFalse(webauth.can_access(
            "downloader", "GET", "/ui/partials/queue-states"))

    def test_user_role_can_poll_it(self):
        self.assertTrue(webauth.can_access(
            "user", "GET", "/ui/partials/queue-states"))


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class QueueNavigationTest(_RouteFixture):
    """The Wanted and Activity nav entries collapse into one Queue entry, and
    the old URLs keep working."""

    def test_wanted_redirects_to_queue(self):
        # Bookmarks and the Soularr docs both point at /ui/wanted; a 303 keeps
        # them working rather than 404ing an operator mid-task.
        r = self.client.get("/ui/wanted", headers=_HEADERS,
                            follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui/queue")

    def test_wanted_stays_reachable_for_the_user_role(self):
        # The redirect only helps if the middleware still lets a non-admin
        # session reach the old URL.
        self.assertTrue(webauth.can_access("user", "GET", "/ui/wanted"))

    def test_nav_shows_queue_not_wanted(self):
        with patch.object(downloader, "queue", return_value={
                "configured": False, "reachable": False, "supported": False,
                "albums": [], "error": "x"}):
            r = self.client.get("/ui/queue", headers=_HEADERS)
        self.assertIn(">Queue<", r.text)
        self.assertNotIn(">Wanted<", r.text)
        # Activity is back in the nav, but inside the Import menu -- not as
        # a top-level slot beside Queue.
        top_level = re.sub(r"<details.*?</details>", "", self._nav(r.text),
                           flags=re.S)
        self.assertNotIn(">Activity<", top_level)

    def _nav(self, html_text):
        return re.search(r'<nav class="nav" id="topnav">.*?</nav>', html_text,
                         re.S).group(0)

    def _import_menu(self, html_text):
        return re.search(
            r'<details class="nav-group">\s*<summary[^>]*>Import</summary>'
            r'.*?</details>', self._nav(html_text), re.S).group(0)

    def test_the_import_menu_links_the_activity_page(self):
        # Used constantly, and three clicks deep behind Queue before this.
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertRegex(self._import_menu(r.text),
                         r'<a href="/ui/imports"[^>]*>Activity</a>')

    def test_on_the_activity_page_import_is_highlighted_not_queue(self):
        r = self.client.get("/ui/imports", headers=_HEADERS)
        menu = self._import_menu(r.text)
        self.assertRegex(menu, r'<summary class="active">Import</summary>')
        self.assertRegex(menu, r'<a href="/ui/imports" class="active">Activity</a>')
        self.assertRegex(self._nav(r.text), r'<a href="/ui/queue" class="">Queue</a>')

    def test_wanted_txt_export_still_works(self):
        r = self.client.get("/ui/wanted.txt", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["content-disposition"])

    def test_imports_page_survives_without_a_nav_slot(self):
        r = self.client.get("/ui/imports", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)


@unittest.skipUnless(_HAS_TESTCLIENT, "starlette TestClient unavailable")
class StatusStripTest(_RouteFixture):
    """The library's attention strip. It must never be the reason the page
    fails: every source it reads is optional, and it renders nothing at all
    when there is nothing to say."""

    def _get(self, live):
        with patch.object(downloader, "queue", return_value=live):
            return self.client.get("/ui/partials/status-strip",
                                   headers=_HEADERS)

    def _healthy(self, **over):
        out = {"configured": True, "reachable": True, "supported": True,
               "albums": [], "error": None}
        out.update(over)
        return out

    def test_renders_nothing_when_all_is_well(self):
        r = self._get(self._healthy())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.strip(), "")

    def test_reports_a_stalled_album(self):
        r = self._get(self._healthy(
            albums=[{"album_id": 1, "state": "stalled"}]))
        self.assertIn("stalled", r.text)
        # An alert you cannot act on from where it appears is noise, so it
        # links to the page that can fix it.
        self.assertIn("/ui/queue", r.text)

    def test_downloader_unreachable_is_worth_reporting(self):
        r = self._get(self._healthy(
            reachable=False, supported=False,
            error="connection refused or host unreachable"))
        self.assertIn("Downloader unreachable", r.text)

    def test_a_downloader_that_stopped_reporting_is_an_alert(self):
        # Reachable but not reporting is a real fault and a silent one: the
        # queue simply stops advancing. The stalled-album alert cannot fire for
        # it either, because a stale snapshot carries no albums.
        r = self._get(self._healthy(
            stale=True, albums=[],
            error="the downloader stopped reporting its queue"))
        self.assertIn("stopped reporting", r.text)
        self.assertIn("/ui/downloader", r.text)

    def test_unknown_staleness_is_not_an_alert(self):
        r = self._get(self._healthy(stale=None))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.strip(), "")

    def test_renders_without_phase3(self):
        # An older Soularr with no /api/queue must not produce a warning strip
        # of its own — that is a deployment fact, not an alert.
        r = self._get(self._healthy(supported=False, error="no /api/queue"))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("no /api/queue", r.text)

    def test_unconfigured_downloader_is_not_an_alert(self):
        # Never setting SOULARR_URL is a choice, not a fault.
        r = self._get(self._healthy(
            configured=False, reachable=False, supported=False,
            error="downloader not configured: set SOULARR_URL"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.strip(), "")

    def test_reports_dead_at_source_artists(self):
        # Affordable only because of m022's partial index; before it this count
        # was a 65-88ms scan of `artists` and the alert was left out.
        # Needs a cross-ref id: `source_artist_id` is not `discogs_id`, and an
        # artist with no source id at all is a phantom, which is not an alert.
        aid = self._artist("Ghost", mb_id="mb-ghost")
        self.db.update_artist_synced_at(aid)
        r = self._get(self._healthy())
        self.assertIn("no releases", r.text)
        self.assertIn("/ui/empty-artists", r.text)

    def test_phantom_artist_is_not_reported(self):
        # Zero albums and no source id: the Empty Artists page's phantom
        # bucket. A re-sync cannot help it, so it is maintenance, not an alert.
        aid = self._artist("Nameless")
        self.db.update_artist_synced_at(aid)
        r = self._get(self._healthy())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.strip(), "")

    def test_every_alert_renders_not_just_the_first(self):
        aid = self._artist("Ghost", mb_id="mb-ghost")
        self.db.update_artist_synced_at(aid)
        r = self._get(self._healthy(
            reachable=False, supported=False, error="connection refused",
            albums=[{"album_id": 1, "state": "stalled"}]))
        self.assertIn("Downloader unreachable", r.text)
        self.assertIn("stalled in the queue", r.text)
        self.assertIn("no releases", r.text)
        # One modifier class per item, so this counts items rather than class
        # tokens: all three, in worst-first order.
        self.assertEqual(r.text.count("status-strip__item--"), 3)
        self.assertLess(r.text.index("Downloader unreachable"),
                        r.text.index("no releases"))

    def test_downloader_role_cannot_reach_the_strip(self):
        self.assertFalse(
            webauth.can_access("downloader", "GET",
                               "/ui/partials/status-strip"))

    def test_user_role_can_reach_the_strip(self):
        self.assertTrue(
            webauth.can_access("user", "GET", "/ui/partials/status-strip"))

    def test_a_broken_downloader_probe_does_not_break_the_page(self):
        # The strip is decoration on the library index. If anything it reads
        # raises, the page must still render — so the route swallows and
        # returns empty rather than 500ing the fragment.
        with patch.object(downloader, "queue",
                          side_effect=RuntimeError("boom")):
            r = self.client.get("/ui/partials/status-strip", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.strip(), "")


_SPLIT_PUNK = "11111111-1111-4111-8111-111111111111"
_SPLIT_OTHER = "33333333-3333-4333-8333-333333333333"


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class MergeSplitArtistsSplitRouteTest(_RouteFixture):
    """/ui/merge-split-artists's split half: its preview and the split.

    artistsplit and db.split_artist are covered by their own modules; these
    tests are about ROUTE and TEMPLATE wiring. Jinja renders a missing key as
    a blank rather than raising, so the template assertions here are the only
    thing guarding the preview's panels.

    The row is typed in, not offered: B5 retired the page that listed rows
    whose sources returned disjoint catalogues, because that ranked one row's
    sources against each other to decide identity."""

    def setUp(self):
        super().setUp()
        # The outcome banner rides in the session cookie, Secure by default
        # (main.py:838); TestClient drops a Secure cookie over plain http.
        self.client.base_url = "https://testserver"
        # _RouteFixture provides self.db and self.client, but NOT _login or
        # any user rows — those are per-class throughout this module (see
        # RoleAccessTest). The admin-path tests below authenticate with
        # _HEADERS; only the negative test needs a real non-admin session.
        self.db.create_user(
            "dl", webauth.hash_password("dlpass1234"), "downloader", "Downie")
        self.artist_id, _ = self.db.add_artist(
            source="deezer", source_artist_id="410770", name="Culture Shock",
            deezer_id=410770, mb_id=_SPLIT_PUNK, monitor_mode="all")

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_preview_refuses_a_token_that_is_not_an_id(self):
        # The id is typed by hand now, so a typo is expected input. An `int`
        # form parameter would answer FastAPI's 422 and a 404 Response would
        # swap an empty panel; neither tells the operator anything.
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_id": "tewnty",
                      "move_source": "musicbrainz"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("not an artist id", r.text)
        self.assertNotIn("<button", r.text)

    def test_preview_refuses_an_id_no_row_holds(self):
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_id": "999999",
                      "move_source": "musicbrainz"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("There is no artist 999999", r.text)
        self.assertNotIn("<button", r.text)

    def test_page_is_denied_to_a_downloader(self):
        # A real downloader session, and deliberately NO _HEADERS: the API key
        # satisfies _require_admin, so sending it would test nothing.
        #
        # webauth's downloader allowlist is default-deny, so a new admin page
        # is protected the moment it exists — the middleware bounces the GET
        # with a 303 to /ui rather than 403ing it (403 is for mutations; see
        # RoleAccessTest). follow_redirects MUST be off: following the bounce
        # lands on /ui and returns 200, which is what a careless version of
        # this test asserts against and passes for the wrong reason.
        r = self.client.post(
            "/login", data={"username": "dl", "password": "dlpass1234"},
            follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = self.client.get("/ui/merge-split-artists", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/ui", r.headers["location"])
        # And the handler's own gate refuses too, independently of the
        # middleware — defense in depth, the way _require_admin is meant.
        self.assertNotIn("Merge / split artists", self.client.get(
            "/ui", follow_redirects=False).text)

    def test_preview_renders_the_proposal(self):
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1"),
            _route_album("Whatever", source="deezer", deezer_album_id=5001),
        ])
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_source": "musicbrainz"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Time Flies", r.text)
        # The Deezer-only album is not offered as moving.
        self.assertNotIn("Whatever", r.text)

    def test_preview_surfaces_an_album_carrying_both_sides(self):
        self.db.upsert_albums(self.artist_id, [
            _route_album("Sequence", mb_release_group_id="rg3",
                         deezer_album_id=88123),
        ])
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_source": "musicbrainz"})
        self.assertIn("Sequence", r.text)
        # Literal template text is not autoescaped (only interpolation is),
        # so the apostrophe reaches the page as itself.
        self.assertIn("can't settle", r.text)
        self.assertIn("deezer + musicbrainz", r.text)
        # It is offered UNTICKED: an album the evidence cannot place must not
        # move by default.
        self.assertRegex(
            r.text, r'name="album_ids" value="\d+">\s*\n\s*Sequence')

    def test_split_refusal_reaches_the_banner_as_a_sentence(self):
        # Moving everything is refused by db.split_artist; the operator must
        # get a sentence, not a 500.
        self.db.upsert_albums(
            self.artist_id, [_route_album("Time Flies",
                                          mb_release_group_id="rg1")])
        albums = self.db.get_albums_for_artist(self.artist_id)
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id", "deezer_id"],
                      "album_ids": [a["id"] for a in albums],
                      "target_kind": "new", "target_mb_id": _SPLIT_PUNK,
                      "target_name": "Culture Shock"},
                follow_redirects=False)
        page = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertIn("nothing behind", html.unescape(page.text))

    def test_split_is_refused_while_a_full_library_sync_runs(self):
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1"),
            _route_album("Whatever", source="deezer", deezer_album_id=5001),
        ])
        moving = [a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                  if a["title"] == "Time Flies"]
        full = main.app.state.full_sync_lock
        self.assertTrue(full.acquire(blocking=False))
        try:
            with self._no_csrf():
                self.client.post(
                    "/ui/merge-split-artists/split", headers=_HEADERS,
                    data={"csrf": "x", "artist_id": self.artist_id,
                          "move_xrefs": ["mb_id"], "album_ids": moving,
                          "target_kind": "new", "target_mb_id": _SPLIT_PUNK,
                          "target_name": "Culture Shock"},
                    follow_redirects=False)
        finally:
            full.release()
        page = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertIn("An artist sync is running", html.unescape(page.text))
        self.assertEqual(
            len(self.db.get_albums_for_artist(self.artist_id)), 2)
        self.assertFalse(web._artist_sync_lock.locked())

    def test_split_integrity_error_redirects_readably(self):
        import sqlite3
        with self._no_csrf(), patch.object(
                self.db, "split_artist",
                side_effect=sqlite3.IntegrityError("UNIQUE constraint")):
            r = self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id"], "album_ids": [],
                      "target_kind": "new", "target_mb_id": _SPLIT_PUNK,
                      "target_name": "Culture Shock"},
                follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        page = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertIn("Split refused: the library changed while it ran",
                      html.unescape(page.text))
        self.assertFalse(web._artist_sync_lock.locked())

    def test_split_moves_the_albums_and_reports_it(self):
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1"),
            _route_album("Whatever", source="deezer", deezer_album_id=5001),
        ])
        moving = [a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                  if a["title"] == "Time Flies"]
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id"], "album_ids": moving,
                      "target_kind": "new", "target_mb_id": _SPLIT_PUNK,
                      "target_name": "Culture Shock"},
                follow_redirects=False)
        page = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertIn("Moved 1 release", html.unescape(page.text))
        self.assertEqual(
            [a["title"] for a in self.db.get_albums_for_artist(self.artist_id)],
            ["Whatever"])

    def test_split_takes_more_than_a_thousand_albums(self):
        # The preview posts one album_ids checkbox per album, so an artist
        # past ~1,000 albums tripped Starlette's default 1,000-field form cap:
        # a 400 before the handler ran, and nothing moved.
        self.db.upsert_albums(self.artist_id, [
            _route_album("Moving %d" % n, mb_release_group_id="rg%d" % n)
            for n in range(1200)
        ] + [_route_album("Whatever", source="deezer", deezer_album_id=5001)])
        moving = [a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                  if a["title"] != "Whatever"]
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id"], "album_ids": moving,
                      "target_kind": "new", "target_mb_id": _SPLIT_PUNK,
                      "target_name": "Culture Shock"},
                follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(
            [a["title"] for a in self.db.get_albums_for_artist(self.artist_id)],
            ["Whatever"])

    def test_split_needs_a_musicbrainz_choice_for_a_new_row(self):
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id"], "album_ids": [],
                      "target_kind": "new", "target_mb_id": "",
                      "target_name": ""},
                follow_redirects=False)
        page = self.client.get("/ui/merge-split-artists", headers=_HEADERS)
        self.assertIn("choose the MusicBrainz artist",
                      html.unescape(page.text))

    def test_split_without_csrf_is_refused(self):
        r = self.client.post(
            "/ui/merge-split-artists/split", headers=_HEADERS,
            data={"csrf": "wrong", "artist_id": self.artist_id,
                  "move_xrefs": ["mb_id"], "album_ids": [],
                  "target_kind": "new", "target_mb_id": _SPLIT_PUNK,
                  "target_name": "Culture Shock"},
            follow_redirects=False)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.db.get_artist(self.artist_id)["mb_id"],
                         _SPLIT_PUNK)

    # --- Splitting INTO AN EXISTING ROW ------------------------------------
    #
    # The destructive path, and the one the tests above never walk. A moving
    # title the target already holds is not moved: db.split_artist collapses
    # it into the target's twin (_merge_album_group) so the UPDATE cannot
    # violate UNIQUE(artist_id, normalized_title). Nothing is lost -- files,
    # ids and genres are absorbed and the victim's title becomes an alias --
    # but an album ROW disappears, and this page's whole promise is that a
    # split deletes nothing. The operator has to be told, before and after.

    def _existing_twin(self, *, titles=("Time Flies",)):
        """A second same-named row already holding `titles`."""
        twin_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=_SPLIT_OTHER,
            name="Culture Shock", monitor_mode="none")
        self.db.upsert_albums(twin_id, [
            _route_album(t, mb_release_group_id=f"rg-twin-{i}")
            for i, t in enumerate(titles)])
        return twin_id

    def test_preview_names_the_titles_an_existing_row_already_holds(self):
        self._existing_twin(titles=("Time Flies",))
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1"),
            _route_album("Go Wild", mb_release_group_id="rg2"),
        ])
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_source": "musicbrainz"})
        self.assertEqual(r.status_code, 200)
        page = html.unescape(r.text)
        self.assertIn("already has", page)
        # The colliding title is named; the one that moves cleanly is not
        # dragged into the warning with it.
        self.assertRegex(page, r"already has[^<]*Time Flies")
        self.assertNotRegex(page, r"already has[^<]*Go Wild")

    def test_preview_warns_that_owned_releases_are_moving(self):
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1")])
        album = self.db.get_albums_for_artist(self.artist_id)[0]
        self.db.set_owned(album["id"], True)
        with self._no_csrf():
            r = self.client.post(
                "/ui/merge-split-artists/split-preview", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_source": "musicbrainz"})
        self.assertIn("you own", html.unescape(r.text))

    def test_split_into_an_existing_row_reports_what_collapsed(self):
        twin_id = self._existing_twin(titles=("Time Flies",))
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1"),
            _route_album("Go Wild", mb_release_group_id="rg2"),
            _route_album("Sequence", source="deezer", deezer_album_id=5001),
        ])
        moving = [a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                  if a["title"] in ("Time Flies", "Go Wild")]
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id"], "album_ids": moving,
                      "target_kind": "existing", "target_artist_id": twin_id},
                follow_redirects=False)
        page = html.unescape(
            self.client.get("/ui/merge-split-artists", headers=_HEADERS).text)
        # One relocated, one absorbed. "Moved 2" is the lie this test exists
        # to prevent -- only one album row actually arrived.
        self.assertIn("Moved 1 release", page)
        self.assertIn("merged into", page)
        self.assertEqual(
            sorted(a["title"] for a in self.db.get_albums_for_artist(twin_id)),
            ["Go Wild", "Time Flies"])

    def test_split_refuses_a_candidate_that_contradicts_the_moving_id(self):
        # The candidate radio anchors the NEW row; mb_id moving across sets
        # the same row's mb_id. If they disagree the row would claim one
        # MusicBrainz artist and sync another, silently.
        self.db.upsert_albums(self.artist_id, [
            _route_album("Time Flies", mb_release_group_id="rg1"),
            _route_album("Sequence", source="deezer", deezer_album_id=5001),
        ])
        moving = [a["id"] for a in self.db.get_albums_for_artist(self.artist_id)
                  if a["title"] == "Time Flies"]
        with self._no_csrf():
            self.client.post(
                "/ui/merge-split-artists/split", headers=_HEADERS,
                data={"csrf": "x", "artist_id": self.artist_id,
                      "move_xrefs": ["mb_id"], "album_ids": moving,
                      "target_kind": "new", "target_mb_id": _SPLIT_OTHER,
                      "target_name": "Culture Shock"},
                follow_redirects=False)
        page = html.unescape(
            self.client.get("/ui/merge-split-artists", headers=_HEADERS).text)
        self.assertIn("Split refused", page)
        # And nothing moved.
        self.assertEqual(self.db.get_artist(self.artist_id)["mb_id"],
                         _SPLIT_PUNK)
        self.assertEqual(
            sorted(a["title"]
                   for a in self.db.get_albums_for_artist(self.artist_id)),
            ["Sequence", "Time Flies"])


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class ArtistBlocksPageTest(_RouteFixture):
    """The admin page for the operator-controlled blocklist (m032)."""

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def test_page_renders_the_seeded_list(self):
        r = self.client.get("/ui/artist-blocks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Various Artists", r.text)
        self.assertIn("Non-Album", r.text)

    def test_page_is_linked_from_the_admin_nav(self):
        r = self.client.get("/ui", headers=_HEADERS)
        self.assertIn("/ui/artist-blocks", r.text)

    def test_add_and_remove_a_block(self):
        with self._no_csrf():
            r = self.client.post(
                "/ui/artist-blocks/add", headers=_HEADERS,
                data={"name": "Nickelback", "mb_id": "", "note": "no"},
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 303)
        keys, _ = self.db.blocked_artist_keys()
        self.assertIn("nickelback", keys)

        block_id = next(b["id"] for b in self.db.artist_blocks()
                        if b["name"] == "Nickelback")
        with self._no_csrf():
            self.client.post(f"/ui/artist-blocks/{block_id}/delete",
                             headers=_HEADERS, follow_redirects=False)
        keys, _ = self.db.blocked_artist_keys()
        self.assertNotIn("nickelback", keys)

    def test_an_empty_submission_is_refused_with_a_message(self):
        with self._no_csrf():
            r = self.client.post(
                "/ui/artist-blocks/add", headers=_HEADERS,
                data={"name": "", "mb_id": "", "note": ""},
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Enter a name", r.text)

    def test_a_malformed_musicbrainz_id_is_refused(self):
        """Storing a non-UUID would create a row that can never match, which
        looks blocked on the page and is not."""
        with self._no_csrf():
            r = self.client.post(
                "/ui/artist-blocks/add", headers=_HEADERS,
                data={"name": "", "mb_id": "not-a-uuid", "note": ""},
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("not a MusicBrainz id", r.text)

    def test_the_costly_rows_carry_a_warning_on_delete(self):
        """Unblocking 'Various Artists' re-admits a 289,533-release-group
        entry. The operator is allowed to; they are not allowed to do it
        without being told."""
        r = self.client.get("/ui/artist-blocks", headers=_HEADERS)
        self.assertIn("289,533", r.text)

    def test_the_page_reports_matching_library_artists(self):
        self._artist("Various Artists")
        r = self.client.get("/ui/artist-blocks", headers=_HEADERS)
        self.assertIn("1 artist", r.text)

    def test_the_api_serves_the_list_for_the_cli(self):
        r = self.client.get("/artist-blocks", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        keys = {row["match_key"] for row in r.json() if row["match_key"]}
        self.assertIn("various artists", keys)

    def test_csrf_is_enforced_on_the_write_routes(self):
        r = self.client.post(
            "/ui/artist-blocks/add", headers=_HEADERS,
            data={"name": "Nickelback"}, follow_redirects=False,
        )
        self.assertEqual(r.status_code, 403)
        keys, _ = self.db.blocked_artist_keys()
        self.assertNotIn("nickelback", keys)


class DownloaderImportActionTest(unittest.TestCase):
    def test_ui_downloader_import_is_accepted(self):
        # /ui/downloader/{action} is allowlisted, so "import" must be added or
        # the panel's Force import button 404s.
        self.assertIn("import", web._DOWNLOADER_ACTIONS)


class LocalArtistRouteTest(_RouteFixture):
    """POST /artists/local -- the door the scan uses for a blocked folder."""

    _FOLDER = {
        "name": "Various Artists",
        "albums": [{
            "title": "Now 42", "year": 2001,
            "path": "Various Artists/Now 42 (2001)",
            "release_type": "Compilation",
            "genres": ["Pop"],
            "files": [{"relpath": "01 track.flac", "size": 5, "mtime": 1.5}],
        }],
    }

    def test_creates_the_placeholder_and_its_albums(self):
        r = self.client.post("/artists/local", headers=_HEADERS,
                             json=self._FOLDER)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["created"])
        self.assertEqual(len(body["albums"]), 1)
        album_id = body["albums"][0]["id"]
        album = self.db.get_album(album_id)
        self.assertEqual(album["owned"], 1)
        self.assertEqual(album["monitored"], 0)
        self.assertEqual(album["path"], "Various Artists/Now 42 (2001)")
        self.assertEqual(
            [f["relpath"] for f in self.db.get_album_files(album_id)],
            ["01 track.flac"])
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_album(album_id)],
            ["Pop"])

    def test_is_idempotent(self):
        self.client.post("/artists/local", headers=_HEADERS, json=self._FOLDER)
        r = self.client.post("/artists/local", headers=_HEADERS,
                             json=self._FOLDER)
        self.assertFalse(r.json()["created"])
        self.assertFalse(r.json()["albums"][0]["created"])
        self.assertEqual(len(self.db.get_artists(with_genres=False)), 1)

    def test_refuses_a_name_that_is_not_blocked(self):
        r = self.client.post("/artists/local", headers=_HEADERS,
                             json={"name": "Portishead", "albums": []})
        self.assertEqual(r.status_code, 409)

    def test_track_fetch_is_refused_for_a_blocked_artist(self):
        r = self.client.post("/artists/local", headers=_HEADERS,
                             json=self._FOLDER)
        album_id = r.json()["albums"][0]["id"]
        got = self.client.post(f"/albums/{album_id}/tracks", headers=_HEADERS)
        self.assertEqual(got.json()["status"], "blocked")

    def test_wanting_a_blocked_artist_over_the_api_is_refused(self):
        r = self.client.post("/artists/local", headers=_HEADERS,
                             json=self._FOLDER)
        aid = r.json()["artist_id"]
        got = self.client.post(f"/artists/{aid}/wanted", headers=_HEADERS)
        self.assertEqual(got.status_code, 409)


class BlockedArtistUiTest(_RouteFixture):
    """A blocked artist is visible in the library, and frozen inside it."""

    def setUp(self):
        super().setUp()
        self.aid, _ = self.db.add_local_artist("Various Artists")
        self.db.upsert_local_albums(self.aid, [
            {"title": "Now 42", "year": 2001, "path": "VA/Now 42",
             "release_type": "Compilation"}])
        self.other = self._artist("Portishead", sid="2")
        self.db.upsert_albums(self.other, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])

    def test_the_library_index_still_lists_it(self):
        body = self.client.get("/ui", headers=_HEADERS).text
        self.assertIn("Various Artists", body)

    def test_the_row_is_badged_blocked(self):
        body = self.client.get("/ui/partials/artists", headers=_HEADERS).text
        self.assertIn("blocked", body.lower())

    def test_the_artist_page_offers_no_sync_or_want(self):
        body = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS).text
        self.assertNotIn(f"/ui/artists/{self.aid}/sync", body)
        self.assertNotIn(f"/ui/artists/{self.aid}/wanted", body)
        self.assertNotIn(f"/ui/artists/{self.aid}/monitor-mode", body)
        self.assertIn("Now 42", body)

    def test_an_ordinary_artist_still_offers_them(self):
        body = self.client.get(f"/ui/artists/{self.other}",
                               headers=_HEADERS).text
        self.assertIn(f"/ui/artists/{self.other}/sync", body)

    def test_the_page_hides_the_unowned_discography(self):
        # Plant an unowned row under the blocked artist the way a sync from
        # before the block was added would have left one.
        self.db.upsert_albums(self.aid, [{
            "title": "Ghost Release", "year": 1999, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 5,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        body = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS).text
        self.assertNotIn("Ghost Release", body)
        self.assertIn("Now 42", body)

    def test_posting_a_want_anyway_changes_nothing(self):
        with patch.multiple(web, _csrf_header_ok=lambda request: True,
                            _csrf_value_ok=lambda request, token: True):
            r = self.client.post(f"/ui/artists/{self.aid}/wanted",
                                 headers=_HEADERS)
        self.assertEqual(r.status_code, 200)  # answered, not crashed
        self.assertEqual(self.db.get_all_wanted_missing(), [])

    def test_the_add_search_never_offers_a_blocked_name(self):
        fake = SimpleNamespace(search_artists=lambda q: [
            {"discogs_id": 5, "name": "Various Artists", "thumb": None},
            {"discogs_id": 6, "name": "Various Cruelties", "thumb": None},
        ])
        with patch.object(main.app.state.sources, "discogs", fake):
            r = self.client.get("/ui/partials/artist-search?q=various",
                                headers=_HEADERS)
        self.assertNotIn("Various Artists", r.text)
        self.assertIn("Various Cruelties", r.text)

    def test_the_add_search_never_offers_a_blocked_name_by_id_either(self):
        # How the row was found doesn't change what Add would do with it:
        # mint a placeholder, which is not what the button means. What it
        # changes is what the operator is TOLD: an id that resolved cleanly
        # and was then withheld must say so, not read as "No matches" — the
        # source answered, the id was right, and the shrug sends the operator
        # hunting for a problem that isn't there.
        with patch.object(sourcelookup, "deezer_artist", return_value={
            "id": 1424, "name": "Various Artists", "thumb": None,
            "detail_parts": [],
        }):
            r = self.client.get("/ui/partials/artist-search?q=deezer:1424",
                                headers=_HEADERS)
        self.assertNotIn("No matches", r.text)
        self.assertIn("blocked list", r.text)
        # Named, but not offered: no Add form is rendered for it.
        self.assertNotIn('hx-post="/ui/add"', r.text)

    def test_a_name_matching_only_blocked_artists_still_says_no_matches(self):
        # The shrug is right here: "nothing to offer you" is the whole truth
        # for a name, and the operator asserted nothing that was refused.
        sources = main.app.state.sources
        with patch.object(sources.discogs, "search_artists", return_value=[
            {"discogs_id": 1, "name": "Various Artists", "thumb": None},
        ]):
            r = self.client.get("/ui/partials/artist-search?q=various+artists",
                                headers=_HEADERS)
        self.assertIn("No matches", r.text)
        self.assertNotIn('hx-post="/ui/add"', r.text)


    def test_the_actions_menu_is_not_rendered_empty(self):
        """Every capability inside it is withdrawn for a blocked artist, so
        the menu itself must go. Testing is_admin on the wrapper left an admin
        opening an empty panel."""
        r = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="albums-wrap"', r.text)  # the artist page rendered
        self.assertNotIn("Artist actions", r.text)

    def test_an_ordinary_artist_still_has_the_menu(self):
        body = self.client.get(f"/ui/artists/{self.other}",
                               headers=_HEADERS).text
        self.assertIn("Artist actions", body)

    def test_un_want_all_is_withdrawn_but_its_route_still_works(self):
        """The button acts on nothing a frozen page shows, so it is not drawn.
        The route stays unguarded: un-wanting is the repair action for rows
        wanted before the block landed."""
        self.db.upsert_albums(self.aid, [{
            "title": "Stale Want", "year": 1999, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": 6,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album = [a for a in self.db.get_albums_for_artist(self.aid)
                 if a["title"] == "Stale Want"][0]
        # monitored=1 as well: that is what a row wanted BEFORE the block
        # looks like, and it is the only shape the wanted queries (and this
        # route's clear, which touches monitored/unowned rows) act on.
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE albums SET wanted = 1, monitored = 1 WHERE id = ?",
                (album["id"],))
        body = self.client.get(f"/ui/artists/{self.aid}", headers=_HEADERS).text
        self.assertNotIn(f"/ui/artists/{self.aid}/unwanted", body)
        with patch.multiple(web, _csrf_header_ok=lambda request: True,
                            _csrf_value_ok=lambda request, token: True):
            r = self.client.post(f"/ui/artists/{self.aid}/unwanted",
                                 headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        with self.db._ro() as conn:
            self.assertEqual(conn.execute(
                "SELECT wanted FROM albums WHERE id = ?",
                (album["id"],)).fetchone()["wanted"], 0)




class ScanPageTest(_RouteFixture):
    """/ui/scan — the page, its start POST, and its polling partial.

    The runner is tested in test_collectionscan.py and the API surface in
    test_main.py. What is covered here is the page: admin gating, the CSRF
    path, and that the panel's poll contract behaves like every other
    importer's, because it IS every other importer's -- _ImportPanel.
    """

    def setUp(self):
        super().setUp()
        # A fresh panel per test: the lock and last-run state are module-level
        # -- and SHARED with main.py's POST /scan -- so one test's run would
        # otherwise be the next test's "already running". A private ScanRun
        # keeps the cancel path exercisable without touching the real one.
        #
        # RESTORED afterwards, and that is not tidiness. Leaving the private
        # panel in place rebinds web._scan_panel for the rest of the process,
        # so test_scan_wiring's "both surfaces share one lock" then compares
        # this panel's lock against the real collectionscan.SCAN_RUN's and
        # fails. A full run only passed because pytest walks files
        # alphabetically and test_scan_wiring sorts before test_web_routes --
        # any subset, -k selection or xdist split that reverses them broke.
        real_panel = web._scan_panel
        self.addCleanup(setattr, web, "_scan_panel", real_panel)
        # web.py's factory over a private run, not a hand-rebuilt panel:
        # everything except the run must match the shipped one, and a copy
        # is where that stops being true without anything failing.
        web._scan_panel = web._new_scan_panel(web.collectionscan.ScanRun())

    def _no_csrf(self):
        return patch.multiple(
            web,
            _csrf_header_ok=lambda request: True,
            _csrf_value_ok=lambda request, token: True,
        )

    def _ran(self, summary=None, side_effect=None):
        return patch.object(
            web.collectionscan, "run_scan",
            return_value=summary if summary is not None else {
                "dry_run": False, "artist_dirs": 1, "stats": {},
                "degraded": {}, "degraded_counts": {},
                "unmatched": [], "unmatched_total": 0},
            side_effect=side_effect)

    # --- the page ----------------------------------------------------------

    def test_the_page_renders_for_an_admin(self):
        r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Scan collection", r.text)

    def test_the_page_offers_the_options_the_api_takes(self):
        r = self.client.get("/ui/scan", headers=_HEADERS)
        for field in ("dry_run", "incremental", "add_artists", "tag_first",
                      "diagnose", "monitor_mode", "workers"):
            self.assertIn(f'name="{field}"', r.text)

    def test_the_form_ticks_the_two_boxes_a_normal_scan_wants(self):
        """Incremental and Add missing artists are what an operator wants
        almost every time, so the form arrives with them on."""
        r = self.client.get("/ui/scan", headers=_HEADERS)
        for field in ("incremental", "add_artists"):
            with self.subTest(field=field):
                self.assertIn(f'name="{field}" checked', r.text)
        # And the expensive/rare ones are NOT pre-ticked.
        for field in ("dry_run", "tag_first", "album_id_tier", "diagnose"):
            with self.subTest(field=field):
                self.assertIn(f'name="{field}">', r.text)

    def test_the_worker_ceiling_on_the_form_is_the_real_one(self):
        """A form that offers a value the server clamps is a form that lies."""
        r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertIn(f'max="{web.collectionscan.MAX_SCAN_WORKERS}"', r.text)

    def test_it_warns_when_the_collection_is_unreachable(self):
        """Better said on the form than in a failed run's error box."""
        backend = SimpleNamespace(available=lambda: False)
        with patch.object(web.storage, "get_storage", return_value=backend):
            r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertIn("not reachable", r.text)

    def test_the_page_shows_nothing_before_any_run(self):
        r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="scan-result"', r.text)
        self.assertNotIn("scan-summary", r.text)

    # --- starting ----------------------------------------------------------

    def test_a_start_returns_the_panel_and_runs_the_scan(self):
        with self._no_csrf(), self._ran() as run:
            r = self.client.post("/ui/scan", headers=_HEADERS,
                                 data={"csrf": "x", "add_artists": ""})
        self.assertEqual(r.status_code, 200)
        self.assertIn("scan-result", r.text)
        self.assertTrue(run.called)

    def test_the_checkboxes_reach_the_runner(self):
        """An unchecked box is not posted at all; a checked one sends "on"."""
        with self._no_csrf(), self._ran() as run:
            self.client.post("/ui/scan", headers=_HEADERS, data={
                "csrf": "x", "dry_run": "on", "incremental": "on",
                "workers": 4, "monitor_mode": "none"})
        kwargs = run.call_args.kwargs
        self.assertTrue(kwargs["dry_run"])
        self.assertTrue(kwargs["incremental"])
        self.assertFalse(kwargs["add_artists"])   # absent = unchecked
        self.assertEqual(kwargs["workers"], 4)
        self.assertEqual(kwargs["monitor_mode"], "none")

    def test_there_is_no_index_tracks_box_to_forget(self):
        """Every scan maintains the track index. The box existed, and a
        scan run with it unticked left the albums it imported unindexed for
        good."""
        r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertNotIn('name="index_tracks"', r.text)

    def test_a_stale_page_posting_index_tracks_still_scans(self):
        # A tab opened before the deploy still has the box.
        with self._no_csrf(), self._ran() as run:
            self.client.post("/ui/scan", headers=_HEADERS,
                             data={"csrf": "x", "index_tracks": "on"})
        self.assertTrue(run.called)
        self.assertNotIn("index_tracks", run.call_args.kwargs)

    def test_workers_are_clamped_rather_than_rejected(self):
        """The form is not the API. A page posting a silly number should get a
        scan, not a validation error -- the API model is where the bound is
        published."""
        with self._no_csrf(), self._ran() as run:
            self.client.post("/ui/scan", headers=_HEADERS,
                             data={"csrf": "x", "workers": 99_999})
        self.assertEqual(run.call_args.kwargs["workers"],
                         web.collectionscan.MAX_SCAN_WORKERS)

    def test_an_unknown_monitor_mode_falls_back_rather_than_erroring(self):
        with self._no_csrf(), self._ran() as run:
            self.client.post("/ui/scan", headers=_HEADERS,
                             data={"csrf": "x", "monitor_mode": "sideways"})
        self.assertEqual(run.call_args.kwargs["monitor_mode"], "all")

    # --- gating ------------------------------------------------------------

    def test_a_stale_csrf_is_rejected(self):
        with patch.multiple(web, _csrf_header_ok=lambda request: True,
                            _csrf_value_ok=lambda request, token: False):
            r = self.client.post("/ui/scan", headers=_HEADERS,
                                 data={"csrf": "stale"})
        self.assertIn("expired", r.text.lower())

    def test_a_stale_csrf_does_not_start_a_scan(self):
        with patch.multiple(web, _csrf_header_ok=lambda request: True,
                            _csrf_value_ok=lambda request, token: False), \
                self._ran() as run:
            r = self.client.post("/ui/scan", headers=_HEADERS,
                                 data={"csrf": "stale"})
        self.assertIn("Session expired", r.text)  # refused, not crashed
        self.assertFalse(run.called)

    def test_a_non_admin_cannot_reach_the_page(self):
        with patch.object(web, "_require_admin", return_value=False):
            r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertEqual(r.status_code, 403)

    def test_a_non_admin_cannot_start_a_scan(self):
        """Checked in the handler, not only in the nav: one run rewrites
        ownership library-wide."""
        with patch.object(web, "_require_admin", return_value=False), \
                self._ran() as run:
            r = self.client.post("/ui/scan", headers=_HEADERS,
                                 data={"csrf": "x"})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(run.called)

    def test_a_non_admin_cannot_read_the_scan_panel(self):
        """The third scan route. No scan path is in any role allowlist, so
        the middleware already denies a non-admin session — but this was the
        only one of the three relying on that alone, and the panel it
        renders names collection paths and the folders a run failed on."""
        with patch.object(web, "_require_admin", return_value=False):
            r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertEqual(r.status_code, 403)

    # --- the panel ---------------------------------------------------------

    def test_the_poll_204s_when_the_counter_has_not_moved(self):
        """The panel's whole polling contract, inherited from _ImportPanel."""
        web._scan_panel.lock.acquire()
        try:
            web._scan_panel.state = {
                "summary": None, "error": None,
                "progress": {"done": 5, "total": 10}}
            r = self.client.get("/ui/partials/scan-status",
                                params={"poll": 1, "seen": 5}, headers=_HEADERS)
        finally:
            web._scan_panel.lock.release()
        self.assertEqual(r.status_code, 204)

    def test_the_poll_renders_when_the_counter_moved(self):
        web._scan_panel.lock.acquire()
        try:
            web._scan_panel.state = {
                "summary": None, "error": None,
                "progress": {"done": 6, "total": 10}}
            r = self.client.get("/ui/partials/scan-status",
                                params={"poll": 1, "seen": 5}, headers=_HEADERS)
        finally:
            web._scan_panel.lock.release()
        self.assertEqual(r.status_code, 200)
        self.assertIn("Scanning the collection", r.text)

    # --- stopping a run -----------------------------------------------------

    def test_a_running_panel_offers_a_stop_button(self):
        web._scan_panel.lock.acquire()
        try:
            r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        finally:
            web._scan_panel.lock.release()
        self.assertIn("/ui/scan/cancel", r.text)

    def test_the_cancel_post_asks_the_run_to_stop(self):
        web._scan_panel.lock.acquire()
        try:
            with self._no_csrf():
                r = self.client.post("/ui/scan/cancel", headers=_HEADERS,
                                     data={"csrf": "x"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(web._scan_panel.should_stop())
            self.assertIn("Stopping", r.text)
        finally:
            web._scan_panel.lock.release()

    def test_cancelling_while_idle_renders_the_panel_rather_than_failing(self):
        """A cancel that arrives just as the run finishes is not an error, and
        re-rendering is what tells the operator which of the two happened."""
        with self._no_csrf():
            r = self.client.post("/ui/scan/cancel", headers=_HEADERS,
                                 data={"csrf": "x"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(web._scan_panel.should_stop())

    def test_the_cancel_post_is_admin_only(self):
        with patch.object(web, "_require_admin", return_value=False):
            r = self.client.post("/ui/scan/cancel", headers=_HEADERS,
                                 data={"csrf": "x"})
        self.assertEqual(r.status_code, 403)

    def test_a_stale_csrf_cannot_stop_a_run(self):
        web._scan_panel.lock.acquire()
        try:
            r = self.client.post("/ui/scan/cancel", headers=_HEADERS,
                                 data={"csrf": "wrong"})
            self.assertFalse(web._scan_panel.should_stop())
        finally:
            web._scan_panel.lock.release()
        self.assertEqual(r.status_code, 200)
        self.assertIn("Session expired", r.text)

    def test_a_cancelled_result_says_what_was_left_undone(self):
        summary = {"dry_run": False, "cancelled": True, "artist_dirs": 40,
                   "stats": {"artist_dirs_cancelled": 31},
                   "degraded": {}, "degraded_counts": {},
                   "unmatched": [], "unmatched_total": 0}
        with self._no_csrf(), self._ran(summary=summary):
            self.client.post("/ui/scan", headers=_HEADERS, data={"csrf": "x"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("Stopped early", r.text)
        self.assertIn("31 of", r.text)

    def test_the_result_panel_reports_the_headline_numbers(self):
        summary = {"dry_run": False, "artist_dirs": 12,
                   "stats": {"albums_marked_owned": 7,
                             "albums_matched_via_title": 7},
                   "degraded": {}, "degraded_counts": {},
                   "unmatched": [], "unmatched_total": 0}
        with self._no_csrf(), self._ran(summary=summary):
            self.client.post("/ui/scan", headers=_HEADERS, data={"csrf": "x"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("Albums marked owned", r.text)
        self.assertIn("12 artist folders", r.text)

    def test_a_dry_run_says_so_in_the_result(self):
        summary = {"dry_run": True, "artist_dirs": 1, "stats": {},
                   "degraded": {}, "degraded_counts": {},
                   "unmatched": [], "unmatched_total": 0}
        with self._no_csrf(), self._ran(summary=summary):
            self.client.post("/ui/scan", headers=_HEADERS,
                             data={"csrf": "x", "dry_run": "on"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("Dry run", r.text)

    def test_an_unreachable_collection_gets_its_own_message(self):
        """Not "check the server logs": nothing was scanned and nothing was
        written, so the operator's next move is the collection host."""
        with self._no_csrf(), self._ran(
                side_effect=web.collectionscan.ScanAborted("agent down")):
            self.client.post("/ui/scan", headers=_HEADERS, data={"csrf": "x"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("could not be read", r.text)
        self.assertIn("nothing was changed", r.text)

    def test_a_generic_failure_does_not_leak_the_exception(self):
        with self._no_csrf(), self._ran(
                side_effect=RuntimeError("connect to http://100.64.0.38 failed")):
            self.client.post("/ui/scan", headers=_HEADERS, data={"csrf": "x"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("Scan failed", r.text)  # the failure IS reported...
        self.assertNotIn("100.64.0.38", r.text)  # ...without its detail

    def test_the_panel_shows_WHY_albums_matched_nothing(self):
        """The breakdown is the point of --diagnose. A list of 300 album names
        is noise; "312 digit-mismatch" is a fix."""
        summary = {"dry_run": False, "artist_dirs": 3,
                   "stats": {"no_match__digit-mismatch": 12},
                   "no_match_causes": {"digit-mismatch": 12},
                   "degraded": {}, "degraded_counts": {},
                   "unmatched": [["A", "Vol 7", 1999, "digit-mismatch",
                                  "Vol 8", 0.95]],
                   "unmatched_total": 12,
                   "fallback": [], "fallback_total": 0}
        with self._no_csrf(), self._ran(summary=summary):
            self.client.post("/ui/scan", headers=_HEADERS,
                             data={"csrf": "x", "diagnose": "on"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("Why 12 album(s) matched nothing", r.text)
        self.assertIn("digit mismatch", r.text)
        self.assertIn("closest Vol 8", r.text)

    def test_the_panel_shows_the_fallback_reasons(self):
        """The old `import-collection --fallback-report` TSV, on the page."""
        summary = {"dry_run": False, "artist_dirs": 1, "stats": {},
                   "no_match_causes": {},
                   "degraded": {}, "degraded_counts": {},
                   "unmatched": [], "unmatched_total": 0,
                   "fallback": [["Some Artist", ["abc:mb_404"]]],
                   "fallback_total": 1}
        with self._no_csrf(), self._ran(summary=summary):
            self.client.post("/ui/scan", headers=_HEADERS, data={"csrf": "x"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertIn("whose tags did not resolve", r.text)
        self.assertIn("mb_404", r.text)

    def test_an_old_style_unmatched_row_still_renders(self):
        """A summary from before the classifier landed carries 3-tuples. The
        panel must not 500 on one -- a stored last-run state survives a
        restart, and a deploy is exactly when it would be read."""
        summary = {"dry_run": False, "artist_dirs": 1, "stats": {},
                   "no_match_causes": {},
                   "degraded": {}, "degraded_counts": {},
                   "unmatched": [["A", "Album", 1999]], "unmatched_total": 1,
                   "fallback": [], "fallback_total": 0}
        with self._no_csrf(), self._ran(summary=summary):
            self.client.post("/ui/scan", headers=_HEADERS, data={"csrf": "x"})
        r = self.client.get("/ui/partials/scan-status", headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Album", r.text)

    def test_the_nav_links_the_page_for_an_admin(self):
        r = self.client.get("/ui/scan", headers=_HEADERS)
        self.assertIn('href="/ui/scan"', r.text)


class SweepProgressTest(unittest.TestCase):
    """_run_empty_sweep's progress callback — what turns "Sweep running…"
    into "3 of 40". A slow sweep and a wedged one are indistinguishable
    without it, and this loop can run for hours."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.ids = []
        for name in ("Alpha", "Beta", "Gamma"):
            aid, _ = self.db.add_artist(
                source="discogs", source_artist_id=name.lower(),
                name=name, monitor_mode="all",
            )
            self.ids.append(aid)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _run(self, **kw):
        seen = []
        with patch.object(web, "_want_whole_discography", return_value=2):
            summary = web._run_empty_sweep(
                _FakeSources(), self.db, self.ids,
                resync=False, want_scope="all", popular_top_n=10,
                progress=lambda done, total, label=None:
                    seen.append((done, total, label)),
                **kw,
            )
        return summary, seen

    def test_it_reports_each_artist_as_it_starts_it(self):
        _summary, seen = self._run()
        self.assertEqual(
            [(0, 3, "Alpha"), (1, 3, "Beta"), (2, 3, "Gamma"), (3, 3, None)],
            seen,
        )

    def test_the_final_call_shows_the_run_complete(self):
        """The loop's last progress call is made with done == total, so the
        panel never freezes one short of finished while the summary is
        being stored."""
        _summary, seen = self._run()
        done, total, label = seen[-1]
        self.assertEqual(total, done)
        self.assertIsNone(label)

    def test_a_failing_artist_still_advances_the_count(self):
        """One bad artist must not make the counter look stuck — the loop
        already tallies and skips, and the count has to agree."""
        seen = []
        boom = [RuntimeError("source exploded"), 2, 2]

        def _flaky(*_a, **_kw):
            outcome = boom.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(web, "_want_whole_discography", side_effect=_flaky):
            summary = web._run_empty_sweep(
                _FakeSources(), self.db, self.ids,
                resync=False, want_scope="all", popular_top_n=10,
                progress=lambda done, total, label=None:
                    seen.append((done, total, label)),
            )
        self.assertEqual(1, summary["errors"])
        self.assertEqual(3, summary["processed"])
        self.assertEqual((3, 3, None), seen[-1])

    def test_it_still_runs_without_a_progress_callback(self):
        """The empty-artists page calls this with no progress argument and
        must keep working."""
        with patch.object(web, "_want_whole_discography", return_value=1):
            summary = web._run_empty_sweep(
                _FakeSources(), self.db, self.ids,
                resync=False, want_scope="all", popular_top_n=10,
            )
        self.assertEqual(3, summary["processed"])
        self.assertEqual(3, summary["albums_wanted"])


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FillDiscographiesSweepTest(_RouteFixture):
    """POST /ui/thin-artists — resolve the filters to a concrete artist list,
    then hand that list to the shared sweep loop through an import panel."""

    def setUp(self):
        super().setUp()
        self.thin = []
        for i in range(3):
            aid = self._artist(f"Thin {i}", sid=f"thin-{i}")
            self.db.upsert_albums(aid, [
                {"title": f"Kept {i}", "year": 2000, "thumb": None,
                 "release_type": "Album", "source": "discogs",
                 "source_priority": 0, "discogs_master_id": None,
                 "mb_release_group_id": None, "deezer_album_id": None},
                {"title": f"Gap {i}", "year": 2001, "thumb": None,
                 "release_type": "Album", "source": "discogs",
                 "source_priority": 0, "discogs_master_id": None,
                 "mb_release_group_id": None, "deezer_album_id": None},
            ])
            kept = next(r["id"] for r in self.db.get_albums_for_artist(aid)
                        if r["title"] == f"Kept {i}")
            self.db.set_owned(kept, True)
            self.thin.append(aid)
        # An artist with two owned albums: above the default threshold.
        fat = self._artist("Fat", sid="fat")
        self.db.upsert_albums(fat, [
            {"title": t, "year": 2000, "thumb": None, "release_type": "Album",
             "source": "discogs", "source_priority": 0,
             "discogs_master_id": None, "mb_release_group_id": None,
             "deezer_album_id": None}
            for t in ("A", "B", "C")
        ])
        for title in ("A", "B"):
            album = next(r["id"] for r in self.db.get_albums_for_artist(fat)
                         if r["title"] == title)
            self.db.set_owned(album, True)
        self.fat = fat
        # A fresh panel per test: the lock and last-run state are module
        # globals, and a run left behind by one test would make the next
        # one's start() refuse.
        #
        # Through web.py's own factory, never a hand-rebuilt _ImportPanel.
        # Each argument is load-bearing and a copy drops them silently:
        # `cancellable=True` had already gone missing here, handing every
        # test in this class a panel whose should_stop was a constant False.
        # And restored afterwards -- this writes a module global, so a panel
        # left behind is a panel every later test in the process sees.
        self._real_fill_panel = web._fill_panel
        self.addCleanup(
            lambda: setattr(web, "_fill_panel", self._real_fill_panel))
        web._fill_panel = web._new_fill_panel()

    def _post(self, **form):
        body = {"csrf": "x", "max_owned": 1, "want_scope": "popular",
                "popular_top_n": 5, "batch": 0, **form}
        with patch.object(web, "_csrf_value_ok", return_value=True):
            return self.client.post("/ui/thin-artists", data=body,
                                    headers=_HEADERS)

    def test_it_sweeps_exactly_the_artists_the_filters_match(self):
        seen = {}

        def _fake(sources, db, ids, **kw):
            seen["ids"] = list(ids)
            seen["kw"] = kw
            return {"resync": False, "want_scope": "popular",
                    "popular_top_n": 5, "processed": len(ids),
                    "albums_synced": 0, "albums_wanted": 0,
                    "no_popularity": 0, "errors": 0, "error_names": []}

        with patch.object(web, "_run_empty_sweep", side_effect=_fake):
            r = self._post()
        self.assertEqual(200, r.status_code)
        self.assertEqual(sorted(self.thin), sorted(seen["ids"]))
        self.assertNotIn(self.fat, seen["ids"])
        self.assertFalse(seen["kw"]["resync"])

    def test_a_random_batch_takes_a_subset_of_the_matches(self):
        seen = {}

        def _fake(sources, db, ids, **kw):
            seen["ids"] = list(ids)
            return {"resync": False, "want_scope": "popular",
                    "popular_top_n": 5, "processed": len(ids),
                    "albums_synced": 0, "albums_wanted": 0,
                    "no_popularity": 0, "errors": 0, "error_names": []}

        with patch.object(web, "_run_empty_sweep", side_effect=_fake):
            self._post(batch=2)
        self.assertEqual(2, len(seen["ids"]))
        for aid in seen["ids"]:
            self.assertIn(aid, self.thin)

    def test_a_crashed_sweep_does_not_report_a_failed_import(self):
        """Nothing is imported here — the rows are already in the library
        and the sweep flips albums.wanted. Telling a member their import
        failed points them at a page that was never involved."""
        with patch.object(web, "_run_empty_sweep",
                          side_effect=RuntimeError("boom")):
            self._post()
        r = self.client.get("/ui/partials/thin-artists-status",
                            headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        self.assertNotIn("Import failed", r.text)
        self.assertIn("Sweep failed", r.text)

    def test_a_second_submit_while_running_does_not_rescan(self):
        """Resolving the filters is a full grouped scan of `albums`. A
        double-clicked submit used to pay for a whole one and then be told a
        sweep was already running."""
        web._fill_panel.lock.acquire()
        try:
            with patch.object(self.db, "thin_artists") as scan:
                r = self._post()
            self.assertEqual(200, r.status_code)
            scan.assert_not_called()
        finally:
            web._fill_panel.lock.release()

    def test_a_junk_want_scope_falls_back_to_popular(self):
        """A stale form or a hand-rolled POST must not flood the Wanted page
        with every single and compilation in the library."""
        seen = {}
        with patch.object(web, "_run_empty_sweep",
                          side_effect=lambda s, d, i, **kw: seen.update(kw)
                          or {"resync": False, "want_scope": "popular",
                              "popular_top_n": 5, "processed": 0,
                              "albums_synced": 0, "albums_wanted": 0,
                              "no_popularity": 0, "errors": 0,
                              "error_names": []}):
            self._post(want_scope="everything")
        self.assertEqual("popular", seen["want_scope"])

    def test_an_out_of_range_threshold_falls_back_to_one(self):
        seen = {}

        def _fake(sources, db, ids, **kw):
            seen["ids"] = list(ids)
            return {"resync": False, "want_scope": "popular",
                    "popular_top_n": 5, "processed": 0, "albums_synced": 0,
                    "albums_wanted": 0, "no_popularity": 0, "errors": 0,
                    "error_names": []}

        with patch.object(web, "_run_empty_sweep", side_effect=_fake):
            self._post(max_owned=999)
        # Clamped to 1, so the two-owned artist is still out.
        self.assertNotIn(self.fat, seen["ids"])

    def test_an_unticked_exclude_wanted_reads_as_false(self):
        """An unchecked box posts nothing at all; the absent field must not
        be read as 'on'."""
        gap = next(r["id"] for r in self.db.get_albums_for_artist(self.thin[0])
                   if r["title"] == "Gap 0")
        self.db.set_album_wanted(gap, True)
        seen = {}

        def _fake(sources, db, ids, **kw):
            seen["ids"] = list(ids)
            return {"resync": False, "want_scope": "popular",
                    "popular_top_n": 5, "processed": 0, "albums_synced": 0,
                    "albums_wanted": 0, "no_popularity": 0, "errors": 0,
                    "error_names": []}

        with patch.object(web, "_run_empty_sweep", side_effect=_fake):
            self._post()
        self.assertIn(self.thin[0], seen["ids"])

        with patch.object(web, "_run_empty_sweep", side_effect=_fake):
            self._post(exclude_wanted="on")
        self.assertNotIn(self.thin[0], seen["ids"])

    def test_a_stale_csrf_token_starts_nothing(self):
        with patch.object(web, "_csrf_value_ok", return_value=False):
            with patch.object(web, "_run_empty_sweep") as sweep:
                r = self.client.post(
                    "/ui/thin-artists",
                    data={"csrf": "stale", "max_owned": 1,
                          "want_scope": "popular"},
                    headers=_HEADERS,
                )
        sweep.assert_not_called()
        self.assertIn("Session expired", r.text)

    def test_matching_nothing_reports_it_instead_of_starting_a_run(self):
        """Zero matches is a normal outcome of a narrow filter. Starting a
        run over an empty list would render a 'sweep finished, 0 artists'
        panel that reads like the filters were wrong rather than empty."""
        with patch.object(web, "_run_empty_sweep") as sweep:
            r = self._post(max_owned=1, genre_id=424242)
        sweep.assert_not_called()
        self.assertEqual(200, r.status_code)
        self.assertIn("No artists match", r.text)

    def test_a_second_submit_while_running_does_not_start_a_second_sweep(self):
        web._fill_panel.lock.acquire()
        try:
            with patch.object(web, "_run_empty_sweep") as sweep:
                r = self._post()
            sweep.assert_not_called()
            self.assertEqual(200, r.status_code)
        finally:
            web._fill_panel.lock.release()

    def test_the_status_poll_204s_while_the_count_has_not_moved(self):
        web._fill_panel.state = {
            "summary": None, "error": None, "total": 3, "max_owned": 1,
            "progress": {"done": 2, "total": 3, "label": "Beta"},
        }
        web._fill_panel.lock.acquire()
        try:
            same = self.client.get(
                "/ui/partials/thin-artists-status?poll=1&seen=2",
                headers=_HEADERS)
            moved = self.client.get(
                "/ui/partials/thin-artists-status?poll=1&seen=1",
                headers=_HEADERS)
        finally:
            web._fill_panel.lock.release()
        self.assertEqual(204, same.status_code)
        self.assertEqual(200, moved.status_code)
        self.assertIn("2 of 3", moved.text)
        self.assertIn("Beta", moved.text)

    def test_an_idle_panel_renders_the_last_run(self):
        web._fill_panel.state = {
            "summary": {"resync": False, "want_scope": "popular",
                        "popular_top_n": 5, "processed": 12,
                        "albums_synced": 0, "albums_wanted": 34,
                        "no_popularity": 2, "errors": 0, "error_names": []},
            "error": None, "total": 12, "max_owned": 1,
        }
        r = self.client.get("/ui/partials/thin-artists-status",
                            headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        self.assertIn("12", r.text)
        self.assertIn("34", r.text)
        self.assertIn("no popularity data", r.text)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FillDiscographiesPageTest(_RouteFixture):
    """GET /ui/thin-artists and its live preview. The preview is the only
    thing that tells the operator how big a run they are about to start."""

    def setUp(self):
        super().setUp()
        for i in range(3):
            aid = self._artist(f"Thin {i}", sid=f"thin-{i}")
            self.db.upsert_albums(aid, [
                {"title": f"Kept {i}", "year": 2000, "thumb": None,
                 "release_type": "Album", "source": "discogs",
                 "source_priority": 0, "discogs_master_id": None,
                 "mb_release_group_id": None, "deezer_album_id": None},
                {"title": f"Gap {i}", "year": 2001, "thumb": None,
                 "release_type": "Album", "source": "discogs",
                 "source_priority": 0, "discogs_master_id": None,
                 "mb_release_group_id": None, "deezer_album_id": None},
            ])
            kept = next(r["id"] for r in self.db.get_albums_for_artist(aid)
                        if r["title"] == f"Kept {i}")
            self.db.set_owned(kept, True)

    def test_the_page_renders_with_the_form_and_the_nav_entry(self):
        r = self.client.get("/ui/thin-artists", headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        self.assertIn("Fill discographies", r.text)
        self.assertIn('name="max_owned"', r.text)
        self.assertIn('name="want_scope"', r.text)
        self.assertIn('name="batch"', r.text)
        self.assertIn('name="exclude_wanted"', r.text)
        self.assertIn('name="genre_id"', r.text)

    def test_the_preview_reports_the_match_count(self):
        r = self.client.get(
            "/ui/partials/thin-artists-preview?max_owned=1", headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        self.assertIn("3", r.text)
        self.assertIn("Thin 0", r.text)

    def test_the_preview_follows_the_threshold(self):
        fat = self._artist("Fat", sid="fat")
        self.db.upsert_albums(fat, [
            {"title": t, "year": 2000, "thumb": None, "release_type": "Album",
             "source": "discogs", "source_priority": 0,
             "discogs_master_id": None, "mb_release_group_id": None,
             "deezer_album_id": None}
            for t in ("A", "B", "C")
        ])
        for title in ("A", "B"):
            album = next(r["id"] for r in self.db.get_albums_for_artist(fat)
                         if r["title"] == title)
            self.db.set_owned(album, True)

        one = self.client.get(
            "/ui/partials/thin-artists-preview?max_owned=1", headers=_HEADERS)
        two = self.client.get(
            "/ui/partials/thin-artists-preview?max_owned=2", headers=_HEADERS)
        self.assertNotIn("Fat", one.text)
        self.assertIn("Fat", two.text)

    def test_the_preview_says_the_list_is_a_sample_when_it_is(self):
        """The count is the whole set; the list is capped. Reading "50
        artists" off a page about to sweep 1,800 is the failure this
        sentence exists to prevent."""
        for i in range(web._FILL_PREVIEW_ROWS + 5):
            aid = self._artist(f"Many {i:03d}", sid=f"many-{i}")
            self.db.upsert_albums(aid, [
                {"title": f"K{i}", "year": 2000, "thumb": None,
                 "release_type": "Album", "source": "discogs",
                 "source_priority": 0, "discogs_master_id": None,
                 "mb_release_group_id": None, "deezer_album_id": None},
                {"title": f"G{i}", "year": 2001, "thumb": None,
                 "release_type": "Album", "source": "discogs",
                 "source_priority": 0, "discogs_master_id": None,
                 "mb_release_group_id": None, "deezer_album_id": None},
            ])
            kept = next(r["id"] for r in self.db.get_albums_for_artist(aid)
                        if r["title"] == f"K{i}")
            self.db.set_owned(kept, True)
        r = self.client.get(
            "/ui/partials/thin-artists-preview?max_owned=1", headers=_HEADERS)
        self.assertIn("showing the first", r.text.lower())

    def test_the_preview_reports_an_empty_match_set_plainly(self):
        r = self.client.get(
            "/ui/partials/thin-artists-preview?max_owned=1&genre_id=424242",
            headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        self.assertIn("No artists match", r.text)

    def test_unparseable_query_params_fall_back_instead_of_422ing(self):
        """The route's docstring promises every parameter falls back, and
        these arrive from a URL a person may have hand-edited. Declaring
        them `int` made FastAPI reject a stray letter with 422 before the
        handler ran, so the panel that exists to say how big the run will
        be rendered an htmx error toast instead.

        422 is not 500, which is why the numeric-junk test above passed
        while this case was broken.
        """
        for query in ("max_owned=abc", "genre_id=x", "max_owned=1.5",
                      "max_owned=", "genre_id=", "max_owned=%20",
                      "genre_id=1;drop"):
            with self.subTest(query=query):
                r = self.client.get(
                    f"/ui/partials/thin-artists-preview?{query}",
                    headers=_HEADERS)
                self.assertEqual(200, r.status_code)
                # And it falls back to the default view, not an empty one.
                self.assertIn("match", r.text)

    def test_the_import_menu_carries_the_entry_and_highlights_it(self):
        """The page is unreachable without this link — there is nothing else
        pointing at /ui/thin-artists anywhere in the UI."""
        r = self.client.get("/ui/thin-artists", headers=_HEADERS)
        self.assertIn('href="/ui/thin-artists"', r.text)
        # The Import group is marked active while one of its pages is open.
        self.assertRegex(
            r.text,
            r'<summary class="active">\s*Import\s*</summary>',
        )

    def test_the_entry_appears_on_the_other_import_pages_too(self):
        """A nav entry conditional on the wrong capability flag is invisible
        from everywhere except the page it links to, which is exactly the
        bug that hides it in production."""
        r = self.client.get("/ui/spotify", headers=_HEADERS)
        self.assertIn('href="/ui/thin-artists"', r.text)

    def test_junk_query_params_do_not_500_a_read_only_panel(self):
        """Every filter arrives from a URL an operator may have edited or
        kept in a tab. Junk must fall back, never fail the render."""
        for query in ("max_owned=0", "max_owned=-3", "max_owned=999",
                      "genre_id=-1", "exclude_wanted=maybe"):
            with self.subTest(query=query):
                r = self.client.get(
                    f"/ui/partials/thin-artists-preview?{query}",
                    headers=_HEADERS)
                self.assertEqual(200, r.status_code)

    def test_the_preview_states_the_run_size_when_a_batch_narrows_it(self):
        """The count sits directly above "Add to wanted", so it is read as
        the size of the run. The form sends `batch` to the preview already
        (hx-include names the whole form) but the route ignored it, so a
        batch of 2 against 3 matches still promised 3 -- and at the scale
        this page is for, 25 against 4,000."""
        r = self.client.get(
            "/ui/partials/thin-artists-preview?max_owned=1&batch=2",
            headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        self.assertIn("3", r.text)            # the match count, still shown
        self.assertIn("random 2", r.text)     # ...and the run size beside it

    def test_a_batch_at_or_above_the_match_count_is_not_called_a_batch(self):
        """The sweep applies it as a LIMIT, so a batch wider than the set is
        every row. "A random 50 of 3" would be a narrowing the run does not
        actually make."""
        for query in ("batch=0", "batch=3", "batch=50", "batch=-4",
                      "batch=abc", "batch="):
            with self.subTest(query=query):
                r = self.client.get(
                    f"/ui/partials/thin-artists-preview?max_owned=1&{query}",
                    headers=_HEADERS)
                self.assertEqual(200, r.status_code)
                self.assertNotIn("random", r.text.lower())

    def test_the_batch_field_drives_the_preview(self):
        """Wiring the route to read `batch` is only half of it: without a
        trigger on the field, the run-size line stays stale until some
        other filter happens to move."""
        r = self.client.get("/ui/thin-artists", headers=_HEADERS)
        batch_input = next(
            line for line in r.text.splitlines() if 'name="batch"' in line)
        # The attribute may sit on a continuation line; check the element's
        # whole tag rather than that one line.
        tag_start = r.text.index('name="batch"')
        tag = r.text[r.text.rindex("<input", 0, tag_start):
                     r.text.index(">", tag_start)]
        self.assertIn("thin-artists-preview", tag, batch_input)


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FillDiscographiesMarkupTest(_RouteFixture):
    """Structural checks on the rendered page that no route test can make.

    Both of these were live defects found by driving the page in a real
    browser after every unit test passed:

    1. `hx-include="closest form"` on a node with no <form> ancestor makes
       htmx 1.9.12 throw `Cannot read properties of null (reading
       'matches')` while it walks the initial DOM. Processing stops there,
       so EVERY hx-trigger="load" after that node silently never fires and
       the page opens blank.
    2. An `hx-include` that pulls in a form holding the CSRF hidden input
       puts the session's token in the query string of a GET, where it
       lands in the access log, the proxy log and browser history.
    3. The status panel sat BELOW a preview of up to fifty rows, so
       submitting swapped a panel about two thousand pixels under the
       button that was clicked -- nothing appeared to happen, and the
       running badge, the progress counter and the Stop button were
       off-screen for the whole run.
    4. Four controls outerHTML-swapping one #thin-preview with no hx-sync:
       two changes close together and the second response lands on a node
       the first already replaced, so htmx throws and the preview is left
       disagreeing with the filters.
    """

    class _Scan(HTMLParser):
        """Collect (tag, attrs, open-ancestor-tags) for every element."""

        VOID = {"input", "img", "br", "hr", "meta", "link", "source"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.stack = []
            self.seen = []

        def handle_starttag(self, tag, attrs):
            d = dict(attrs)
            self.seen.append((tag, d, list(self.stack)))
            if tag not in self.VOID:
                self.stack.append(tag)

        def handle_startendtag(self, tag, attrs):
            self.seen.append((tag, dict(attrs), list(self.stack)))

        def handle_endtag(self, tag):
            if tag in self.stack:
                while self.stack and self.stack.pop() != tag:
                    pass

    def _scan(self):
        r = self.client.get("/ui/thin-artists", headers=_HEADERS)
        self.assertEqual(200, r.status_code)
        p = self._Scan()
        p.feed(r.text)
        return r.text, p.seen

    def test_no_closest_include_without_that_ancestor(self):
        text, seen = self._scan()
        self.assertIn("hx-include", text, "page should still use hx-include")
        for tag, attrs, ancestors in seen:
            inc = attrs.get("hx-include", "")
            if inc.startswith("closest "):
                want = inc.split(None, 1)[1].strip()
                with self.subTest(tag=tag, id=attrs.get("id"), include=inc):
                    self.assertIn(
                        want, ancestors,
                        f"<{tag} id={attrs.get('id')!r}> asks htmx for "
                        f"'{inc}' but has no <{want}> ancestor; htmx "
                        f"dereferences null and aborts DOM processing, "
                        f"killing every load trigger after it",
                    )

    def test_the_status_panel_sits_above_the_preview(self):
        """The submit button swaps #fill-result. With the preview's fifty
        rows between the two, that swap happened far below the fold: the
        operator pressed "Add to wanted" and saw nothing move, and the
        running badge, the progress counter and the Stop button stayed
        off-screen for the length of a run that can last hours.

        Order in the document is the whole fix, which is why it is asserted
        here -- a route test reads both panels and cannot tell that one is
        unreachable from the other.
        """
        text, _seen = self._scan()
        result = text.index('id="fill-result"')
        preview = text.index('id="thin-preview"')
        self.assertLess(
            result, preview,
            "the status panel must render before the preview, or the POST's "
            "swap target is a screenful (or ten) below the submit button",
        )

    def test_the_preview_triggers_share_one_request_queue(self):
        """Four controls GET the preview and each outerHTML-swaps the same
        #thin-preview. Two changes close together and the second response
        swaps a node the first already replaced: htmx 1.9.12 dereferences
        null and throws, and the count on screen stops matching the filters
        beside it -- the one thing this panel exists not to do.

        Reproduced in a real browser: two filter changes 1500ms apart are
        clean, the same two back-to-back throw. Not exotic at scale either,
        since the grouped scan behind the preview takes most of a second on
        a real library and the album-count field fires on a 400ms keyup.

        The anchor must be the form: #thin-preview is replaced by every
        swap, so a queue held there is a queue thrown away each time.
        """
        _text, seen = self._scan()
        triggers = [(t, a) for t, a, _anc in seen
                    if "thin-artists-preview" in a.get("hx-get", "")]
        self.assertGreaterEqual(len(triggers), 4,
                                "expected the filter controls plus the "
                                "load-triggered preview div")
        for tag, attrs in triggers:
            with self.subTest(tag=tag, name=attrs.get("name")):
                self.assertEqual(
                    "#thin-filters:replace", attrs.get("hx-sync"),
                    f"<{tag} name={attrs.get('name')!r}> GETs the preview "
                    f"without joining the form's sync queue",
                )

    def test_the_submit_is_not_in_that_queue(self):
        """`replace` aborts whatever is in flight. Putting the POST in the
        same queue would let a stray keyup cancel the sweep the operator
        just started."""
        _text, seen = self._scan()
        posts = [a for t, a, _anc in seen
                 if a.get("hx-post") == "/ui/thin-artists"]
        self.assertTrue(posts, "expected the sweep form")
        for attrs in posts:
            self.assertIsNone(attrs.get("hx-sync"),
                              "the sweep POST must not be abortable by a "
                              "preview request")

    def test_every_hx_include_selector_resolves(self):
        """An id/class selector that matches nothing is the same class of
        bug, just quieter: the request goes out with no filters."""
        text, seen = self._scan()
        ids = {a.get("id") for _t, a, _anc in seen if a.get("id")}
        for tag, attrs, _anc in seen:
            inc = attrs.get("hx-include", "")
            if inc.startswith("#"):
                with self.subTest(tag=tag, include=inc):
                    self.assertIn(inc[1:], ids,
                                  f"hx-include='{inc}' matches no element")

    def test_no_get_partial_carries_the_csrf_token(self):
        """A GET that serializes the form would put the token in the URL."""
        _text, seen = self._scan()
        csrf_forms = {
            anc[-1] if anc else None
            for tag, a, anc in seen
            if tag == "input" and a.get("name") == "csrf"
        }
        self.assertTrue(csrf_forms, "expected a csrf hidden input on the page")
        for tag, attrs, _anc in seen:
            if "hx-get" not in attrs or "hx-include" not in attrs:
                continue
            with self.subTest(tag=tag, get=attrs["hx-get"]):
                params = attrs.get("hx-params", "")
                self.assertTrue(
                    params.startswith("not ") and "csrf" in params,
                    f"{attrs['hx-get']} includes a form holding the CSRF "
                    f"token; it needs hx-params=\"not csrf\" or the token "
                    f"is written to the query string on every keystroke",
                )


class PanelCancelFlagTest(unittest.TestCase):
    """The cancel flag has to be cleared when a run STARTS, not when it ends.

    ScanRun.begin() does that, but only main.py's JSON `POST /scan` calls it
    — the UI goes through _ImportPanel.start, which acquires the lock
    directly. So a scan cancelled from /ui/scan left the Event set, and the
    next scan started from the page saw should_stop() true on its first
    folder and stopped immediately, reporting a cancelled run nobody asked
    to cancel.

    Clearing on the way IN rather than OUT is deliberate, and is the reason
    ScanRun.begin() does it there: a cancel that lands in the gap between a
    run finishing and the next one starting must not stop a run the operator
    never saw.
    """

    def _panel(self):
        return web._ImportPanel("_fill_status.html", cancellable=True)

    def test_a_cancel_does_not_leak_into_the_next_run(self):
        panel = self._panel()
        panel.lock.acquire(blocking=False)
        self.assertFalse(panel.should_stop())
        self.assertTrue(panel.request_cancel())
        self.assertTrue(panel.should_stop())
        panel.lock.release()

        # Start again exactly as _ImportPanel.start does.
        panel._claim()
        try:
            self.assertFalse(
                panel.should_stop(),
                "the previous run's cancel is still set, so this run would "
                "stop on its first artist",
            )
        finally:
            panel.lock.release()

    def test_the_scan_panel_has_the_same_guarantee(self):
        """The bug was found on the scan; it must be fixed there too, not
        only on the new panel."""
        panel = web._ImportPanel("_scan_status.html",
                                 run=collectionscan.SCAN_RUN)
        panel.lock.acquire(blocking=False)
        panel.request_cancel()
        panel.lock.release()
        panel._claim()
        try:
            self.assertFalse(panel.should_stop())
        finally:
            panel.lock.release()

    def test_a_non_cancellable_panel_is_unchanged(self):
        """The six importer panels have nothing to interrupt and must keep
        reporting so."""
        panel = web._ImportPanel("_spotify_status.html")
        self.assertFalse(panel.request_cancel())
        self.assertFalse(panel.should_stop())
        panel._claim()
        try:
            self.assertFalse(panel.request_cancel())
            self.assertFalse(panel.should_stop())
        finally:
            panel.lock.release()

    def test_cancel_is_refused_when_nothing_is_running(self):
        panel = self._panel()
        self.assertFalse(panel.request_cancel())
        self.assertFalse(panel.should_stop())

    def test_both_kinds_of_run_own_the_clear_themselves(self):
        """_claim() delegates to the run's begin() rather than carrying its
        own copy of the clear-on-the-way-in rule. ScanRun.begin() is also
        main.py's door onto the same runner, so a second statement of the
        rule inside the panel is one that can drift from the door beside
        it. Both kinds must answer begin() identically."""
        for run in (web._PanelRun(cancellable=True), collectionscan.ScanRun()):
            with self.subTest(run=type(run).__name__):
                self.assertTrue(run.begin())
                self.assertFalse(run.begin(), "begin() double-claimed")
                run.cancelled.set()
                run.lock.release()
                self.assertTrue(run.begin())
                self.assertFalse(run.cancelled.is_set())
                run.lock.release()

    def test_a_non_cancellable_run_still_begins(self):
        """The six importers have no Event to clear; begin() is still how
        start() claims them, so it must not trip over the None."""
        run = web._PanelRun()
        self.assertIsNone(run.cancelled)
        self.assertTrue(run.begin())
        self.assertFalse(run.begin())
        run.lock.release()


class PanelFailureMessageTest(unittest.TestCase):
    """What a crashed run tells the operator.

    Every panel said "Import failed" because every panel used to be an
    importer. The scan and the Fill discographies sweep are not — the sweep
    marks rows already in the library wanted and imports nothing at all — so
    the default sent whoever pressed the button looking for an import that
    never ran.
    """

    def test_an_importer_keeps_the_default(self):
        self.assertIn("Import failed",
                      web._ImportPanel("_spotify_status.html")._fail_message)

    def test_the_shipped_non_import_panels_say_what_they_are(self):
        """web.py's own construction, not a copy of it: the point of the
        test is that the real panels were given the argument."""
        self.assertNotIn("Import", web._fill_panel._fail_message)
        self.assertIn("Sweep failed", web._fill_panel._fail_message)
        self.assertNotIn("Import", web._scan_panel._fail_message)
        self.assertIn("Scan failed", web._scan_panel._fail_message)


class SweepCancelTest(unittest.TestCase):
    """_run_empty_sweep's stop check. The sweep is a member-facing job with
    no upper bound on length, so 'stop' has to mean something."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.ids = []
        for name in ("Alpha", "Beta", "Gamma", "Delta"):
            aid, _ = self.db.add_artist(
                source="discogs", source_artist_id=name.lower(),
                name=name, monitor_mode="all",
            )
            self.ids.append(aid)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _sweep(self, should_stop=None, progress=None):
        with patch.object(web, "_want_whole_discography", return_value=1):
            return web._run_empty_sweep(
                _FakeSources(), self.db, self.ids,
                resync=False, want_scope="all", popular_top_n=10,
                should_stop=should_stop, progress=progress,
            )

    def test_it_stops_at_the_next_artist_boundary(self):
        """Granularity is deliberate: an artist in flight is a network call
        that cannot be abandoned, so the stop lands between artists and what
        was already marked wanted stays marked."""
        calls = {"n": 0}

        def _stop():
            calls["n"] += 1
            return calls["n"] > 2

        summary = self._sweep(should_stop=_stop)
        self.assertTrue(summary["cancelled"])
        self.assertEqual(2, summary["processed"])
        self.assertEqual(2, summary["albums_wanted"])

    def test_an_uncancelled_run_reports_cancelled_false(self):
        summary = self._sweep(should_stop=lambda: False)
        self.assertFalse(summary["cancelled"])
        self.assertEqual(4, summary["processed"])

    def test_no_stop_predicate_still_works(self):
        """The empty-artists sweep passes none."""
        summary = self._sweep()
        self.assertFalse(summary["cancelled"])
        self.assertEqual(4, summary["processed"])

    def test_a_cancelled_run_lands_the_counter_on_what_it_did(self):
        """Not on total/total — a stopped run that renders 4 of 4 claims it
        finished."""
        seen = []
        self._sweep(
            should_stop=lambda: len(seen) > 2,
            progress=lambda d, t, label=None: seen.append((d, t, label)),
        )
        done, total, label = seen[-1]
        self.assertEqual(4, total)
        self.assertLess(done, total)
        self.assertIsNone(label)

    def test_stopping_before_the_first_artist_does_nothing(self):
        summary = self._sweep(should_stop=lambda: True)
        self.assertTrue(summary["cancelled"])
        self.assertEqual(0, summary["processed"])
        self.assertEqual(0, summary["albums_wanted"])


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class FillDiscographiesCancelTest(_RouteFixture):
    """POST /ui/thin-artists/cancel. Without it a member could start a
    sweep over every match and the only way to stop it was restarting the
    container."""

    def setUp(self):
        super().setUp()
        # web.py's factory, and put back afterwards, for the reasons
        # FillDiscographiesSweepTest.setUp gives.
        self._real_fill_panel = web._fill_panel
        self.addCleanup(
            lambda: setattr(web, "_fill_panel", self._real_fill_panel))
        web._fill_panel = web._new_fill_panel()

    def _cancel(self, token="x"):
        with patch.object(web, "_csrf_value_ok", return_value=token == "x"):
            return self.client.post("/ui/thin-artists/cancel",
                                    data={"csrf": token}, headers=_HEADERS)

    def test_it_asks_a_running_sweep_to_stop(self):
        web._fill_panel.lock.acquire()
        try:
            self.assertFalse(web._fill_panel.should_stop())
            r = self._cancel()
            self.assertEqual(200, r.status_code)
            self.assertTrue(web._fill_panel.should_stop())
        finally:
            web._fill_panel.lock.release()

    def test_the_panel_says_it_is_stopping(self):
        web._fill_panel.lock.acquire()
        try:
            r = self._cancel()
            self.assertIn("Stopping", r.text)
        finally:
            web._fill_panel.lock.release()

    def test_cancelling_an_idle_panel_is_not_an_error(self):
        """A stop that arrives just as the run ends is a race, not a
        mistake; answering with the panel is what tells the operator which
        of the two happened."""
        r = self._cancel()
        self.assertEqual(200, r.status_code)

    def test_a_stale_csrf_token_cancels_nothing(self):
        web._fill_panel.lock.acquire()
        try:
            r = self._cancel(token="stale")
            self.assertFalse(web._fill_panel.should_stop())
            self.assertIn("Session expired", r.text)
        finally:
            web._fill_panel.lock.release()

    def test_the_running_panel_offers_a_stop_button(self):
        web._fill_panel.lock.acquire()
        try:
            r = self.client.get("/ui/partials/thin-artists-status",
                                headers=_HEADERS)
            self.assertIn("/ui/thin-artists/cancel", r.text)
            self.assertIn("Stop", r.text)
        finally:
            web._fill_panel.lock.release()

    def test_an_idle_panel_offers_no_stop_button(self):
        r = self.client.get("/ui/partials/thin-artists-status",
                            headers=_HEADERS)
        self.assertEqual(r.status_code, 200)
        self.assertIn('id="fill-result"', r.text)
        self.assertNotIn("/ui/thin-artists/cancel", r.text)

    def test_a_stopped_run_is_reported_as_stopped_not_finished(self):
        """The summary must not read like a completed sweep — an operator
        who stopped a run at 12 of 400 needs to see that."""
        web._fill_panel.state = {
            "summary": {"resync": False, "want_scope": "popular",
                        "popular_top_n": 5, "processed": 12,
                        "albums_synced": 0, "albums_wanted": 30,
                        "no_popularity": 0, "errors": 0, "error_names": [],
                        "cancelled": True},
            "error": None, "total": 400, "max_owned": 1,
        }
        r = self.client.get("/ui/partials/thin-artists-status",
                            headers=_HEADERS)
        self.assertIn("Stopped", r.text)
        self.assertIn("12", r.text)
        self.assertIn("400", r.text)
        self.assertIn("30", r.text)

    def test_a_completed_run_does_not_say_stopped(self):
        web._fill_panel.state = {
            "summary": {"resync": False, "want_scope": "popular",
                        "popular_top_n": 5, "processed": 12,
                        "albums_synced": 0, "albums_wanted": 30,
                        "no_popularity": 0, "errors": 0, "error_names": [],
                        "cancelled": False},
            "error": None, "total": 12, "max_owned": 1,
        }
        r = self.client.get("/ui/partials/thin-artists-status",
                            headers=_HEADERS)
        self.assertNotIn("Stopped", r.text)
        self.assertIn("Processed", r.text)

    def test_the_sweep_is_handed_the_stop_predicate(self):
        """Wiring the button to a job that never reads it would look
        identical from the outside until someone pressed it."""
        seen = {}

        def _fake(sources, db, ids, **kw):
            seen.update(kw)
            return {"resync": False, "want_scope": "popular",
                    "popular_top_n": 5, "processed": 0, "albums_synced": 0,
                    "albums_wanted": 0, "no_popularity": 0, "errors": 0,
                    "error_names": [], "cancelled": False}

        aid = self._artist("Thin", sid="thin")
        self.db.upsert_albums(aid, [
            {"title": t, "year": 2000, "thumb": None, "release_type": "Album",
             "source": "discogs", "source_priority": 0,
             "discogs_master_id": None, "mb_release_group_id": None,
             "deezer_album_id": None} for t in ("Kept", "Gap")])
        kept = next(r["id"] for r in self.db.get_albums_for_artist(aid)
                    if r["title"] == "Kept")
        self.db.set_owned(kept, True)

        with patch.object(web, "_csrf_value_ok", return_value=True), \
             patch.object(web, "_run_empty_sweep", side_effect=_fake):
            self.client.post("/ui/thin-artists",
                             data={"csrf": "x", "max_owned": 1,
                                   "want_scope": "popular",
                                   "popular_top_n": 5, "batch": 0},
                             headers=_HEADERS)
        self.assertIn("should_stop", seen)
        self.assertTrue(callable(seen["should_stop"]))


class ArtistRewriteGuardTest(unittest.TestCase):
    """Both artist-sync locks, or neither, and never left held."""

    def setUp(self):
        self.full = threading.Lock()
        self.state = SimpleNamespace(full_sync_lock=self.full)

    def test_takes_both_and_releases_both(self):
        with web.artist_rewrite_guard(self.state) as held:
            self.assertTrue(held)
            self.assertTrue(web._artist_sync_lock.locked())
            self.assertTrue(self.full.locked())
        self.assertFalse(web._artist_sync_lock.locked())
        self.assertFalse(self.full.locked())

    def test_refuses_while_the_full_sync_runs_and_leaves_nothing_held(self):
        self.full.acquire()
        try:
            with web.artist_rewrite_guard(self.state) as held:
                self.assertFalse(held)
            self.assertFalse(web._artist_sync_lock.locked())
        finally:
            self.full.release()

    def test_refuses_while_a_per_artist_sync_runs(self):
        self.assertTrue(web._artist_sync_lock.acquire(blocking=False))
        try:
            with web.artist_rewrite_guard(self.state) as held:
                self.assertFalse(held)
            self.assertFalse(self.full.locked())
        finally:
            web._artist_sync_lock.release()

    def test_an_exception_inside_releases_both(self):
        with self.assertRaises(KeyError):
            with web.artist_rewrite_guard(self.state):
                raise KeyError("boom")
        self.assertFalse(web._artist_sync_lock.locked())
        self.assertFalse(self.full.locked())


class AbandonedStreamLoggingTest(unittest.TestCase):
    """An aborted stream must not write its download-log row from its own
    `finally` -- GeneratorExit can arrive from the garbage collector on a thread
    that holds db._write_lock. See the comment on _stream_done_queue."""

    def test_an_aborted_stream_never_logs_on_the_thread_that_closes_it(self):
        calls = []

        def on_done(sent, final, ended_at):
            calls.append((threading.current_thread(), sent, final, ended_at))

        stream = web._counting_stream(iter([b"ab", b"cd"]), on_done)
        next(stream)
        with db_module._write_lock:   # a finalizer can fire in here
            stream.close()
        closed = datetime.now(timezone.utc).isoformat()
        self.assertTrue(web._flush_stream_logs(timeout=5))
        self.assertEqual(len(calls), 1)
        thread, sent, final, ended_at = calls[0]
        self.assertEqual((sent, final), (2, "aborted"))
        self.assertIsNot(thread, threading.current_thread())
        # When the stream ENDED, not when the writer got round to it: the
        # row's status is ordered by this (add_download_log_bytes).
        self.assertLessEqual(ended_at, closed)

    def test_a_completed_stream_still_logs_before_it_returns(self):
        calls = []
        list(web._counting_stream(iter([b"ab"]),
                                  lambda s, f, _t: calls.append((s, f))))
        self.assertEqual(calls, [(2, "completed")])

    def test_a_failed_stream_still_logs_before_it_raises(self):
        calls = []

        def boom():
            yield b"abc"
            raise OSError("disk gone")

        with self.assertRaises(OSError):
            list(web._counting_stream(boom(),
                                      lambda s, f, _t: calls.append((s, f))))
        self.assertEqual(calls, [(3, "error")])

    def test_a_late_write_to_a_pruned_row_keeps_the_newer_row_s_key(self):
        # Writes land late now (the writer thread). One for a row
        # prune_download_log already swept must not drop the key when it
        # has since been pointed at a NEWER row: the next request would then
        # open a third row instead of adding to the second.
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(str(Path(tmp.name) / "t.db"))
        db.init()
        self.addCleanup(db.close)
        web._stream_logs.clear()
        self.addCleanup(web._stream_logs.clear)
        req = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(db=db)),
            headers={}, session={"user_id": None, "name": "x"},
            client=SimpleNamespace(host="127.0.0.1"))
        key = ("u", 7, "01.flac")
        old = web._start_download_log(
            req, kind="album-stream", target_id=7, title="t", file_count=1,
            planned_bytes=10, detail="", coalesce_key=key)
        with db._tx() as conn:
            conn.execute("DELETE FROM download_log")     # pruned
        web._remember_stream_log(key, 999)             # a newer row since
        with self.assertLogs(web.log, level="WARNING"):
            old(10, "aborted", None)                   # its late write
        self.assertEqual(web._stream_logs[key][0], 999)

    def test_a_coalesced_row_totals_right_whichever_request_finishes_last(self):
        # The opener's aborted write is deferred, so a seek's later request
        # can finish first. The opener used to SET bytes_sent and so wiped
        # out whatever had been added before it landed.
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Database(str(Path(tmp.name) / "t.db"))
        db.init()
        self.addCleanup(db.close)
        web._stream_logs.clear()
        self.addCleanup(web._stream_logs.clear)
        req = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(db=db)),
            headers={}, session={"user_id": None, "name": "x"},
            client=SimpleNamespace(host="127.0.0.1"))
        key = ("u", 7, "01.flac")

        def start():
            return web._start_download_log(
                req, kind="album-stream", target_id=7, title="t",
                file_count=1, planned_bytes=10, detail="", coalesce_key=key)

        opener, seek = start(), start()
        # The seek's request ends later and writes first; the opener's
        # deferred write lands after it, carrying its own, earlier end.
        seek(4, "completed", "2026-09-24T10:00:05.000000+00:00")
        opener(10, "aborted", "2026-09-24T10:00:01.000000+00:00")
        rows = db.list_download_log()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["bytes_sent"], 14)
        # The row says how the LAST request to end ended, as it always has:
        # a late write of an earlier end does not overwrite it.
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["finished_at"],
                         "2026-09-24T10:00:05.000000+00:00")

    def test_a_deferred_write_that_raises_does_not_stop_the_writer(self):
        def bad(sent, final, ended_at):
            raise RuntimeError("db gone")

        calls = []
        with self.assertLogs(web.log, level="ERROR"):
            for cb in (bad, lambda s, f, _t: calls.append((s, f))):
                stream = web._counting_stream(iter([b"x", b"y"]), cb)
                next(stream)
                stream.close()
            self.assertTrue(web._flush_stream_logs(timeout=5))
        self.assertEqual(calls, [(1, "aborted")])


class MyAccountTest(_RouteFixture):
    """The My account page: any signed-in role can set or remove its email
    and change its own password, each behind the current password."""

    _PAGE = "/ui/account"

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"
        self.uid = self.db.create_user(
            "bob", webauth.hash_password("oldpass123"), "downloader", "Bob")
        p = patch.object(web, "_account_pw_throttle",
                         webauth.LoginThrottle(per_user=3))
        self.throttle = p.start()
        self.addCleanup(p.stop)

    def _login(self, username="bob", password="oldpass123", client=None):
        c = client or self.client
        r = c.post("/login", data={"username": username, "password": password},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        return c

    def _csrf(self, client=None):
        r = (client or self.client).get(self._PAGE)
        self.assertEqual(r.status_code, 200)
        m = re.search(r'name="csrf" value="([^"]+)"', r.text)
        self.assertIsNotNone(m)
        return m.group(1)

    def _email(self, email, current="oldpass123", csrf=None, client=None):
        c = client or self.client
        return c.post(
            self._PAGE + "/email",
            data={"email": email, "current_password": current,
                  "csrf": csrf if csrf is not None else self._csrf(c)},
            follow_redirects=False)

    def _password(self, new="newpass123", confirm=None, current="oldpass123",
                  client=None):
        c = client or self.client
        return c.post(
            self._PAGE + "/password",
            data={"current_password": current, "password": new,
                  "confirm": new if confirm is None else confirm,
                  "csrf": self._csrf(c)},
            follow_redirects=False)

    def test_account_page_reachable_by_each_role(self):
        for role in ("downloader", "user", "admin"):
            self.client.cookies.clear()
            self.db.create_user(f"u_{role}", webauth.hash_password("pw123456"),
                                role, f"Name {role}")
            self._login(f"u_{role}", "pw123456")
            r = self.client.get(self._PAGE)
            self.assertEqual(r.status_code, 200, role)
            self.assertIn(f"u_{role}", r.text)
            self.assertIn("/ui/account", self.client.get("/ui").text, role)

    def test_set_email_requires_current_password(self):
        self._login()
        r = self._email("bob@example.com", current="wrong-password")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Current password is incorrect.", r.text)
        self.assertIsNone(self.db.get_user(self.uid)["email"])

    def test_set_email_bad_csrf_refused(self):
        self._login()
        r = self._email("bob@example.com", csrf="nope")
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(self.db.get_user(self.uid)["email"])

    def test_set_email_invalid_400(self):
        self._login()
        r = self._email("not-an-email")
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.db.get_user(self.uid)["email"])

    def test_set_email_normalised_and_saved(self):
        self._login()
        r = self._email(" Bob@Example.COM ")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui/account?saved=email")
        self.assertEqual(self.db.get_user(self.uid)["email"], "Bob@Example.COM")
        page = self.client.get("/ui/account?saved=email").text
        self.assertIn("Email saved.", page)

    def test_duplicate_email_case_insensitive_409(self):
        self.db.create_user("other", webauth.hash_password("pw123456"),
                            "user", "Other", email="Bob@Example.com")
        self._login()
        r = self._email("bob@EXAMPLE.com")
        self.assertEqual(r.status_code, 409)
        self.assertIn("That email is already used by another account.", r.text)
        self.assertIsNone(self.db.get_user(self.uid)["email"])

    def test_remove_email_with_blank(self):
        self.db.update_user_email(self.uid, "bob@example.com")
        self._login()
        r = self._email("   ")
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(self.db.get_user(self.uid)["email"])

    def test_email_change_notifies_old_address(self):
        self.db.update_user_email(self.uid, "old@example.com")
        self._login()
        cfg = object()
        with patch.object(mailer, "load_config", return_value=cfg), \
                patch.object(mailer, "send_in_background") as send:
            r = self._email("new@example.com")
            self.assertEqual(r.status_code, 303)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], cfg)
        self.assertEqual(send.call_args.args[1], "old@example.com")

    def test_email_change_no_notice_without_old_address_or_same(self):
        self._login()
        with patch.object(mailer, "load_config", return_value=object()), \
                patch.object(mailer, "send_in_background") as send:
            self.assertEqual(self._email("new@example.com").status_code, 303)
            send.assert_not_called()
            # Same address, different case: nothing changed, nobody told.
            self.assertEqual(self._email("NEW@example.com").status_code, 303)
            send.assert_not_called()

    def test_change_password_keeps_session_and_revokes_others(self):
        self._login()
        other = TestClient(main.app, base_url="https://testserver")
        other.__enter__()
        try:
            self._login(client=other)
            self.assertEqual(other.get(self._PAGE).status_code, 200)
            r = self._password()
            self.assertEqual(r.status_code, 303)
            self.assertEqual(r.headers["location"], "/ui/account?saved=password")
            row = self.db.get_user(self.uid)
            self.assertTrue(webauth.verify_password("newpass123",
                                                    row["password_hash"]))
            self.assertEqual(self.client.get(self._PAGE).status_code, 200)
            r2 = other.get(self._PAGE, follow_redirects=False)
            self.assertIn(r2.status_code, (303, 401))
        finally:
            other.__exit__(None, None, None)

    def test_change_password_wrong_current_400(self):
        self._login()
        r = self._password(current="wrong-password")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Current password is incorrect.", r.text)
        self.assertTrue(webauth.verify_password(
            "oldpass123", self.db.get_user(self.uid)["password_hash"]))

    def test_change_password_short_and_mismatch_400(self):
        self._login()
        self.assertEqual(self._password(new="short").status_code, 400)
        r = self._password(new="newpass123", confirm="newpass124")
        self.assertEqual(r.status_code, 400)
        self.assertTrue(webauth.verify_password(
            "oldpass123", self.db.get_user(self.uid)["password_hash"]))

    def test_change_password_invalidates_reset_tokens(self):
        raw = "raw-reset-token"
        th = webauth.hash_reset_token(raw)
        self.assertTrue(self.db.issue_reset_token(self.uid, th))
        self.assertIsNotNone(self.db.get_valid_reset_token(th))
        self._login()
        self.assertEqual(self._password().status_code, 303)
        self.assertIsNone(self.db.get_valid_reset_token(th))

    # --- current-password throttle ---------------------------------------

    def _assert_throttled(self, r):
        self.assertEqual(r.status_code, 429)
        self.assertTrue(r.headers.get("retry-after", "").isdigit(), r.headers)
        self.assertGreater(int(r.headers["retry-after"]), 0)
        self.assertRegex(html.unescape(r.text),
                         r"Too many attempts — try again in \d+ seconds\.")

    def test_password_form_throttles_wrong_current_password(self):
        self._login()
        for _ in range(3):
            self.assertEqual(
                self._password(current="wrong-password").status_code, 400)
        self._assert_throttled(self._password(current="wrong-password"))
        # The right password is refused too while blocked.
        self._assert_throttled(self._password())
        self.assertTrue(webauth.verify_password(
            "oldpass123", self.db.get_user(self.uid)["password_hash"]))

    def test_email_form_throttles_wrong_current_password(self):
        self._login()
        for _ in range(3):
            self.assertEqual(
                self._email("x@example.com", current="nope").status_code, 400)
        self._assert_throttled(self._email("x@example.com"))
        self.assertIsNone(self.db.get_user(self.uid)["email"])

    def test_throttle_shared_between_email_and_password_forms(self):
        self._login()
        self._email("x@example.com", current="nope")
        self._email("x@example.com", current="nope")
        self._password(current="nope")
        self._assert_throttled(self._email("x@example.com"))

    def test_throttle_blocked_skips_verify(self):
        self._login()
        for _ in range(3):
            self._password(current="wrong-password")
        csrf = self._csrf()
        with patch.object(web.webauth, "verify_password") as verify:
            r = self.client.post(
                self._PAGE + "/password",
                data={"current_password": "oldpass123",
                      "password": "newpass123", "confirm": "newpass123",
                      "csrf": csrf},
                follow_redirects=False)
        self.assertEqual(r.status_code, 429)
        verify.assert_not_called()

    def test_correct_password_clears_failures(self):
        self._login()
        self._password(current="wrong-password")
        self._password(current="wrong-password")
        self.assertEqual(self._email("x@example.com").status_code, 303)
        # History cleared: two more wrong ones are still allowed through.
        self.assertEqual(self._password(current="nope").status_code, 400)
        self.assertEqual(self._password(current="nope").status_code, 400)

    def test_throttle_is_not_the_sign_in_throttle(self):
        self.assertIsNot(web._account_pw_throttle, web._login_throttle)
        self.assertIsNot(web._account_pw_throttle, web._public_login_throttle)
        self._login()
        for _ in range(3):
            self._password(current="wrong-password")
        # Sign-in is unaffected by the account-page block.
        self.client.cookies.clear()
        self._login()

    # --- email hint -------------------------------------------------------

    _RESET_HINT = "Used to reset your password."
    _NOTICE_HINT = "account-change notices"

    def test_email_hint_reset_for_downloader_with_mail(self):
        self._login()
        with patch.object(mailer, "load_config", return_value=object()):
            page = self.client.get(self._PAGE).text
        self.assertIn(self._RESET_HINT, page)
        self.assertNotIn(self._NOTICE_HINT, page)

    def test_email_hint_notices_without_mail(self):
        self._login()
        with patch.object(mailer, "load_config", return_value=None):
            page = self.client.get(self._PAGE).text
        self.assertNotIn(self._RESET_HINT, page)
        self.assertIn(self._NOTICE_HINT, page)

    def test_email_hint_notices_for_non_public_role(self):
        self.db.create_user("adm", webauth.hash_password("pw123456"),
                            "admin", "Adm")
        self._login("adm", "pw123456")
        with patch.object(mailer, "load_config", return_value=object()):
            page = self.client.get(self._PAGE).text
        self.assertNotIn(self._RESET_HINT, page)
        self.assertIn(self._NOTICE_HINT, page)


class ResetTokenAccessLogRedactionTest(unittest.TestCase):
    """GET /reset-password?token=<raw> must not put a usable token in the
    access log: a GET never spends it, so a logged one stays live for an
    hour for anyone who can read (or was handed) the container log."""

    RAW = "Abc-_123xyzRAWTOKENvalue0987654321abcdefghij"

    def _access_record(self, path):
        # Exactly the shape uvicorn's h11/httptools protocols log.
        return logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1,
            '%s - "%s %s HTTP/%s" %d',
            ("172.18.0.1:5555", "GET", path, "1.1", 200), None)

    def _emit(self, path):
        lg = logging.getLogger("uvicorn.access")
        with self.assertLogs("uvicorn.access", level="INFO") as cm:
            lg.handle(self._access_record(path))
        return "\n".join(r.getMessage() for r in cm.records)

    def test_token_redacted_from_access_line(self):
        out = self._emit(f"/reset-password?token={self.RAW}")
        self.assertNotIn(self.RAW, out)
        self.assertIn("/reset-password?token=REDACTED", out)
        self.assertIn('"GET', out)

    def test_other_query_params_kept(self):
        out = self._emit(f"/reset-password?a=1&token={self.RAW}&b=2")
        self.assertNotIn(self.RAW, out)
        self.assertIn("a=1&token=REDACTED&b=2", out)

    def test_preformatted_message_redacted(self):
        lg = logging.getLogger("uvicorn.access")
        rec = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1,
            f'1.2.3.4 - "GET /reset-password?token={self.RAW} HTTP/1.1" 200',
            None, None)
        with self.assertLogs("uvicorn.access", level="INFO") as cm:
            lg.handle(rec)
        out = cm.records[0].getMessage()
        self.assertNotIn(self.RAW, out)
        self.assertIn("token=REDACTED", out)

    def test_filter_survives_uvicorn_logging_config(self):
        # serve.py builds uvicorn.Config, which runs uvicorn's dictConfig; the
        # filter installed by main must still be on the logger afterwards.
        import uvicorn
        uvicorn.Config("main:app", access_log=True, log_level="info")
        main._propagate_to_root("uvicorn.access")
        out = self._emit(f"/reset-password?token={self.RAW}")
        self.assertNotIn(self.RAW, out)


class PasswordResetFlowTest(_RouteFixture):
    """Forgot password -> emailed one-time link -> new password. The flow is
    unauthenticated and internet-facing, so the anti-goals are the contract:
    no account enumeration (same body, same status, no lookup on the request
    thread), single-use tokens a GET never spends, and no Referer/caching
    leak of the token.

    The background work runs synchronously here: web._run_in_background is
    replaced by a runner that calls the same exception guard the real one
    uses. Mail is captured by replacing web.mailer.send (the reset link,
    sent inline on that worker) and send_in_background (the notices)."""

    GENERIC = ("If that account has an email address on file, a reset link "
               "is on its way. It works for 60 minutes.")
    SMTP_PW = "s3cret-smtp-pw"

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"
        web._reset_limiter = webauth.ResetRequestLimiter()
        web._public_reset_limiter = webauth.ResetRequestLimiter()
        self.cfg = mailer.MailConfig(
            host="smtp.test", port=587, security="starttls", username="u",
            password=self.SMTP_PW, sender="Seekr <seekr@test>",
            base_url="https://seekr.example")
        self.sent = []
        self._mail_patches = [
            patch.object(web.mailer, "load_config", return_value=self.cfg),
            patch.object(web.mailer, "send_in_background",
                         side_effect=self._capture),
            patch.object(web.mailer, "send", side_effect=self._capture),
            patch.object(web, "_run_in_background",
                         side_effect=lambda fn: web._guarded(fn)()),
        ]
        for p in self._mail_patches:
            p.start()
        self.dl_id = self.db.create_user(
            "dl", webauth.hash_password("oldpass123"), "downloader", "DL",
            email="dl@example.com")

    def tearDown(self):
        for p in reversed(self._mail_patches):
            p.stop()
        super().tearDown()

    def _capture(self, cfg, to, subject, body):
        self.sent.append((to, subject, body))

    def _forgot(self, identifier, client=None):
        return (client or self.client).post(
            "/forgot-password", data={"identifier": identifier},
            follow_redirects=False)

    def _token_from_mail(self, index=-1):
        body = self.sent[index][2]
        m = re.search(r"https://seekr\.example/reset-password\?token=(\S+)",
                      body)
        self.assertIsNotNone(m, body)
        return m.group(1)

    def _reset(self, token, new="newpass123", confirm=None):
        return self.client.post(
            "/reset-password",
            data={"token": token, "password": new,
                  "confirm": new if confirm is None else confirm},
            follow_redirects=False)

    def _login(self, username, password, client=None):
        return (client or self.client).post(
            "/login", data={"username": username, "password": password},
            follow_redirects=False)

    def _request_link(self, identifier="dl"):
        self.assertEqual(self._forgot(identifier).status_code, 200)
        return self._token_from_mail()

    @staticmethod
    def _is_invalid_page(r):
        return "This link is invalid or has expired." in r.text

    # --- visibility ------------------------------------------------------

    def test_routes_404_and_no_link_when_mail_unconfigured(self):
        with patch.object(web.mailer, "load_config", return_value=None):
            self.assertEqual(self.client.get("/forgot-password").status_code,
                             404)
            self.assertEqual(self._forgot("dl").status_code, 404)
            self.assertEqual(
                self.client.get("/reset-password?token=x").status_code, 404)
            self.assertEqual(self._reset("x").status_code, 404)
            self.assertNotIn("/forgot-password",
                             self.client.get("/login").text)
        self.assertEqual(self.sent, [])
        # And with mail configured the link appears.
        self.assertIn('href="/forgot-password"', self.client.get("/login").text)

    # --- forgot: no enumeration -----------------------------------------

    def test_forgot_response_identical_for_all_cases(self):
        self.db.create_user("noemail", webauth.hash_password("pw123456"),
                            "downloader", "NoEmail")
        off = self.db.create_user("off", webauth.hash_password("pw123456"),
                                  "downloader", "Off", email="off@example.com")
        self.db.set_user_disabled(off, True)
        self.db.create_user("usr", webauth.hash_password("pw123456"),
                            "user", "Usr", email="usr@example.com")
        responses = {}
        for ident in ("nobody-here", "noemail", "off", "usr", "dl"):
            r = self._forgot(ident)
            responses[ident] = (r.status_code, r.text)
        first = responses["nobody-here"]
        self.assertEqual(first[0], 200)
        self.assertIn(self.GENERIC, first[1])
        for ident, resp in responses.items():
            self.assertEqual(resp, first, ident)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "dl@example.com")
        self.assertEqual(self.sent[0][1], "Reset your Seekr password")

    def test_forgot_does_no_lookup_on_request_thread(self):
        deferred = []
        with patch.object(web, "_run_in_background",
                          side_effect=deferred.append), \
                patch.object(self.db, "get_user_by_login") as lookup, \
                patch.object(self.db, "issue_reset_token") as issue:
            r = self._forgot("dl")
            self.assertEqual(r.status_code, 200)
            lookup.assert_not_called()
            issue.assert_not_called()
        self.assertEqual(len(deferred), 1)
        self.assertEqual(self.sent, [])

    def test_forgot_by_email_case_insensitive(self):
        uid = self.db.create_user("bob", webauth.hash_password("pw123456"),
                                  "downloader", "Bob")
        self.db.update_user_email(uid, webauth.normalize_email(
            " Bob@Example.COM "))
        r = self._forgot("bob@example.com")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "Bob@Example.COM")
        # Surrounding whitespace in the form field is ignored too.
        self._forgot("  BOB@EXAMPLE.COM  ")
        self.assertEqual(len(self.sent), 2)

    def test_forgot_get_renders_form(self):
        r = self.client.get("/forgot-password")
        self.assertEqual(r.status_code, 200)
        self.assertIn('name="identifier"', r.text)

    # --- the link --------------------------------------------------------

    def test_link_flow_end_to_end(self):
        token = self._request_link()
        r = self.client.get(f"/reset-password?token={token}")
        self.assertEqual(r.status_code, 200)
        self.assertIn('name="token"', r.text)
        self.assertIn(token, r.text)
        r = self._reset(token)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/login?reset=done")
        # Not signed in by the reset.
        self.assertIsNone(self.client.cookies.get("session"))
        page = self.client.get("/login?reset=done").text
        self.assertIn("Password changed, please sign in", page)
        self.assertEqual(self._login("dl", "oldpass123").status_code, 401)
        self.assertEqual(self._login("dl", "newpass123").status_code, 303)
        # The password-changed notice followed the reset mail.
        self.assertEqual(self.sent[-1][1], "Your Seekr password was changed")

    def test_get_does_not_consume_token(self):
        token = self._request_link()
        for _ in range(3):
            r = self.client.get(f"/reset-password?token={token}")
            self.assertEqual(r.status_code, 200)
            self.assertFalse(self._is_invalid_page(r))
        self.assertEqual(self._reset(token).status_code, 303)

    def test_get_without_or_with_bad_token_is_invalid_page(self):
        for url in ("/reset-password", "/reset-password?token=",
                    "/reset-password?token=not-a-real-token"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 400, url)
            self.assertTrue(self._is_invalid_page(r), url)
            self.assertIn('href="/forgot-password"', r.text)

    def test_token_single_use(self):
        token = self._request_link()
        self.assertEqual(self._reset(token).status_code, 303)
        r = self._reset(token, new="another123")
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self._is_invalid_page(r))
        self.assertTrue(webauth.verify_password(
            "newpass123", self.db.get_user(self.dl_id)["password_hash"]))

    def test_password_rules_rerender_form(self):
        token = self._request_link()
        r = self._reset(token, new="short")
        self.assertEqual(r.status_code, 400)
        self.assertIn("at least", r.text)
        self.assertIn('name="token"', r.text)
        r = self._reset(token, new="newpass123", confirm="newpass124")
        self.assertEqual(r.status_code, 400)
        self.assertIn("The two passwords don't match.", html.unescape(r.text))
        # Neither attempt spent the token.
        self.assertEqual(self._reset(token).status_code, 303)

    def test_reset_signs_out_existing_sessions(self):
        other = TestClient(main.app, base_url="https://testserver")
        other.__enter__()
        try:
            self.assertEqual(self._login("dl", "oldpass123", other)
                             .status_code, 303)
            self.assertEqual(other.get("/ui/account").status_code, 200)
            token = self._request_link()
            self.assertEqual(self._reset(token).status_code, 303)
            r = other.get("/ui/account", follow_redirects=False)
            self.assertEqual(r.status_code, 303)
            self.assertIn("/login", r.headers["location"])
        finally:
            other.__exit__(None, None, None)

    def test_reset_from_own_signed_in_browser_signs_it_out(self):
        self.assertEqual(self._login("dl", "oldpass123").status_code, 303)
        token = self._request_link()
        self.assertEqual(self._reset(token).status_code, 303)
        r = self.client.get("/ui/account", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])

    def test_reset_clears_must_change_and_works_with_expired_temp(self):
        uid = self.db.create_user(
            "tmp", webauth.hash_password("temppass1"), "downloader", "Tmp",
            email="tmp@example.com", temporary=True)
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with self.db._tx() as conn:
            conn.execute(
                "UPDATE users SET temp_password_set_at = ? WHERE id = ?",
                (old, uid))
        self.assertEqual(self._login("tmp", "temppass1").status_code, 401)
        token = self._request_link("tmp")
        self.assertEqual(self.sent[-1][0], "tmp@example.com")
        self.assertEqual(self._reset(token, new="mychoice123").status_code,
                         303)
        row = self.db.get_user(uid)
        self.assertEqual(row["must_change_password"], 0)
        self.assertIsNone(row["temp_password_set_at"])
        r = self._login("tmp", "mychoice123")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/ui")

    def test_old_link_dead_after_admin_sets_password(self):
        token = self._request_link()
        with patch.multiple(web, _csrf_header_ok=lambda request: True,
                            _csrf_value_ok=lambda request, token: True):
            r = self.client.post(
                f"/ui/users/{self.dl_id}/password", headers=_HEADERS,
                data={"password": "adminset123"}, follow_redirects=False)
        self.assertIn(r.status_code, (200, 303))
        r = self.client.get(f"/reset-password?token={token}")
        self.assertTrue(self._is_invalid_page(r))
        r = self._reset(token)
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self._is_invalid_page(r))
        self.assertTrue(webauth.verify_password(
            "adminset123", self.db.get_user(self.dl_id)["password_hash"]))

    def test_promoted_after_issue_refused(self):
        token = self._request_link()
        self.db.update_user_role(self.dl_id, "user")
        r = self._reset(token)
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self._is_invalid_page(r))
        self.assertTrue(webauth.verify_password(
            "oldpass123", self.db.get_user(self.dl_id)["password_hash"]))

    def test_disabled_after_issue_refused(self):
        token = self._request_link()
        self.db.set_user_disabled(self.dl_id, True)
        r = self._reset(token)
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self._is_invalid_page(r))

    def test_disable_then_reenable_link_stays_dead(self):
        token = self._request_link()
        self.db.set_user_disabled(self.dl_id, True)
        self.db.set_user_disabled(self.dl_id, False)
        self.assertTrue(self._is_invalid_page(
            self.client.get(f"/reset-password?token={token}")))
        r = self._reset(token)
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self._is_invalid_page(r))
        self.assertTrue(webauth.verify_password(
            "oldpass123", self.db.get_user(self.dl_id)["password_hash"]))

    def test_email_change_kills_pending_link(self):
        token = self._request_link()
        self.db.update_user_email(self.dl_id, "elsewhere@example.com")
        self.assertTrue(self._is_invalid_page(
            self.client.get(f"/reset-password?token={token}")))
        self.assertEqual(self._reset(token).status_code, 400)

    def test_role_change_kills_pending_link(self):
        token = self._request_link()
        self.db.update_user_role(self.dl_id, "user")
        self.db.update_user_role(self.dl_id, "downloader")
        self.assertTrue(self._is_invalid_page(
            self.client.get(f"/reset-password?token={token}")))
        self.assertEqual(self._reset(token).status_code, 400)

    def test_get_shows_invalid_when_account_cannot_reset(self):
        # Row edited behind the helpers' backs: the token is still live in
        # the table, but the account may no longer reset by email.
        for column, value in (("role", "user"), ("disabled", 1)):
            token = self._request_link()
            with self.db._tx() as conn:
                conn.execute(f"UPDATE users SET {column} = ? WHERE id = ?",
                             (value, self.dl_id))
            r = self.client.get(f"/reset-password?token={token}")
            self.assertEqual(r.status_code, 400, column)
            self.assertTrue(self._is_invalid_page(r), column)
            self.assertEqual(self._reset(token).status_code, 400, column)
            with self.db._tx() as conn:
                conn.execute("UPDATE users SET role = 'downloader', "
                             "disabled = 0 WHERE id = ?", (self.dl_id,))

    def test_submit_passes_public_roles_to_consume(self):
        token = self._request_link()
        with patch.object(self.db, "consume_reset_token",
                          wraps=self.db.consume_reset_token) as consume:
            self.assertEqual(self._reset(token).status_code, 303)
        self.assertEqual(consume.call_args.kwargs["allowed_roles"],
                         webauth.PUBLIC_LISTENER_ROLES)

    def test_reset_link_log_says_sent_only_after_send(self):
        # The link is sent inline on the worker, so "sent" is logged only
        # once mailer.send returned; a failed send must not log it.
        with self.assertLogs(web.log, level="INFO") as logs:
            self._forgot("dl")
        self.assertIn("reset link sent for 'dl'", "\n".join(logs.output))

        def boom(cfg, to, subject, body):
            raise RuntimeError("relay down")
        with patch.object(web.mailer, "send", side_effect=boom), \
                self.assertLogs(web.log, level="INFO") as logs:
            self._forgot("dl")
        self.assertNotIn("reset link sent", "\n".join(logs.output))

    def test_reset_page_headers(self):
        token = self._request_link()
        responses = [
            self.client.get(f"/reset-password?token={token}"),
            self.client.get("/reset-password?token=bogus"),
            self._reset(token, new="short"),
            self._reset("bogus"),
            self._reset(token),
            self.client.get("/forgot-password"),
            self._forgot("dl"),
        ]
        for r in responses:
            self.assertEqual(r.headers.get("referrer-policy"), "no-referrer",
                             r.request.url)
            self.assertIn("no-store", r.headers.get("cache-control", ""),
                          r.request.url)

    def test_reset_pages_load_nothing_third_party(self):
        token = self._request_link()
        for r in (self.client.get(f"/reset-password?token={token}"),
                  self.client.get("/forgot-password")):
            for url in re.findall(r'(?:src|href)="([^"]+)"', r.text):
                self.assertFalse(url.startswith(("http:", "https:", "//")),
                                 url)

    # --- limits and failures --------------------------------------------

    def test_forgot_limiter_429(self):
        web._reset_limiter = webauth.ResetRequestLimiter(global_max=1)
        self.assertEqual(self._forgot("dl").status_code, 200)
        r = self._forgot("dl")
        self.assertEqual(r.status_code, 429)
        self.assertIn("Too many requests, try again in a few minutes.", r.text)
        self.assertEqual(len(self.sent), 1)

    def test_per_account_cap_is_silent(self):
        for _ in range(5):
            r = self._forgot("dl")
            self.assertEqual(r.status_code, 200)
            self.assertIn(self.GENERIC, r.text)
        self.assertEqual(len(self.sent), 3)

    def test_smtp_failure_still_generic(self):
        def boom(cfg, to, subject, body):
            raise RuntimeError("smtp relay down")
        with patch.object(web.mailer, "send", side_effect=boom), \
                self.assertLogs(web.log, level="ERROR") as logs:
            r = self._forgot("dl")
        self.assertEqual(r.status_code, 200)
        self.assertIn(self.GENERIC, r.text)
        joined = "\n".join(logs.output)
        self.assertIn("smtp relay down", joined)
        self.assertNotIn(self.SMTP_PW, joined)

    def test_public_listener_paths_reachable(self):
        saved = main.app.state.public_port
        main.app.state.public_port = 8080
        try:
            self.client.base_url = "https://testserver:8080"
            self.assertEqual(self.client.get("/forgot-password").status_code,
                             200)
            r = self._forgot("dl")
            self.assertEqual(r.status_code, 200)
            token = self._token_from_mail()
            self.assertEqual(
                self.client.get(f"/reset-password?token={token}").status_code,
                200)
            self.assertEqual(self._reset(token).status_code, 303)
            self.assertEqual(self._login("dl", "newpass123").status_code, 303)
        finally:
            main.app.state.public_port = saved

    def test_public_listener_has_its_own_limiter(self):
        saved = main.app.state.public_port
        main.app.state.public_port = 8080
        web._public_reset_limiter = webauth.ResetRequestLimiter(global_max=1)
        try:
            self.client.base_url = "https://testserver:8080"
            self.assertEqual(self._forgot("dl").status_code, 200)
            self.assertEqual(self._forgot("dl").status_code, 429)
            # The tailnet listener is unaffected by the public spray.
            self.client.base_url = "https://testserver"
            self.assertEqual(self._forgot("dl").status_code, 200)
        finally:
            main.app.state.public_port = saved


class SettingsTestEmailTest(_RouteFixture):
    """Settings -> "Send test email": an admin-only htmx POST that sends one
    message synchronously to the admin's own address and reports the outcome
    inline, so a mail misconfiguration shows up before a reset is needed."""

    _URL = "/ui/settings/test-email"
    SMTP_PW = "s3cret-smtp-pw"

    def setUp(self):
        super().setUp()
        self.client.base_url = "https://testserver"
        self.admin_id = self.db.create_user(
            "boss", webauth.hash_password("adminpass123"), "admin", "Boss",
            email="boss@example.com")
        self.cfg = mailer.MailConfig(
            host="smtp.test", port=587, security="starttls", username="u",
            password=self.SMTP_PW, sender="Seekr <seekr@test>",
            base_url="https://seekr.example")

    def _login(self, username="boss", password="adminpass123"):
        r = self.client.post(
            "/login", data={"username": username, "password": password},
            follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def _csrf(self):
        m = re.search(r'X-CSRF-Token": "([^"]+)"',
                      self.client.get("/ui/account").text)
        self.assertIsNotNone(m)
        return m.group(1)

    def _post(self, csrf=None):
        return self.client.post(
            self._URL,
            headers={"X-CSRF-Token": csrf if csrf is not None
                     else self._csrf(), "HX-Request": "true"},
            follow_redirects=False)

    def test_test_email_unconfigured_message(self):
        self._login()
        with patch.object(web.mailer, "load_config", return_value=None), \
                patch.object(web.mailer, "send") as send:
            r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertIn("Mail is not configured. Set SEEKR_SMTP_HOST, "
                      "SEEKR_SMTP_FROM and SEEKR_BASE_URL in .env.", r.text)
        send.assert_not_called()

    def test_test_email_needs_admin_email(self):
        self.db.update_user_email(self.admin_id, None)
        self._login()
        with patch.object(web.mailer, "load_config", return_value=self.cfg), \
                patch.object(web.mailer, "send") as send:
            r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertIn("Add an email on My account first.", r.text)
        send.assert_not_called()

    def test_test_email_success_and_failure_shown(self):
        self._login()
        csrf = self._csrf()
        with patch.object(web.mailer, "load_config", return_value=self.cfg), \
                patch.object(web.mailer, "send") as send:
            r = self._post(csrf)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Sent to boss@example.com.", r.text)
        send.assert_called_once()
        cfg, to, subject, body = send.call_args.args
        self.assertIs(cfg, self.cfg)
        self.assertEqual(to, "boss@example.com")
        self.assertEqual(subject, "Seekr test email")
        self.assertTrue(body.strip())

        # A failure names the exception, and never echoes the SMTP password
        # even when the exception text happens to contain it.
        boom = smtplib.SMTPAuthenticationError(
            535, f"bad credentials for {self.SMTP_PW}".encode())
        with patch.object(web.mailer, "load_config", return_value=self.cfg), \
                patch.object(web.mailer, "send", side_effect=boom):
            r = self._post(csrf)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Failed: SMTPAuthenticationError:", r.text)
        self.assertNotIn(self.SMTP_PW, r.text)
        self.assertNotIn("Sent to", r.text)

    def test_test_email_needs_csrf_header(self):
        self._login()
        self._csrf()
        with patch.object(web.mailer, "load_config", return_value=self.cfg), \
                patch.object(web.mailer, "send") as send:
            r = self._post(csrf="wrong")
        self.assertEqual(r.status_code, 403)
        send.assert_not_called()

    def test_test_email_forbidden_for_downloader(self):
        self.db.create_user(
            "dl", webauth.hash_password("dlpass1234"), "downloader", "DL",
            email="dl@example.com")
        self._login("dl", "dlpass1234")
        with patch.object(web.mailer, "load_config", return_value=self.cfg), \
                patch.object(web.mailer, "send") as send:
            r = self.client.post(self._URL, headers={"HX-Request": "true"},
                                 follow_redirects=False)
        self.assertEqual(r.status_code, 403)
        send.assert_not_called()

    def test_settings_page_has_test_email_button(self):
        self._login()
        r = self.client.get("/ui/settings")
        self.assertEqual(r.status_code, 200)
        self.assertIn('hx-post="/ui/settings/test-email"', r.text)
        self.assertIn("Send test email", r.text)


if __name__ == "__main__":
    unittest.main()
