"""Every htmx request a page renders for a role is one that role may make.

A restricted role (downloader, user) reaches only its allowlist
(webauth.can_access); templates are supposed to hide what it cannot use.
When a template forgets, the result is worse than a dead control:

* A load- or poll-triggered fragment the role cannot fetch used to be
  answered with a 303 to /ui, which htmx swapped in -- a whole Library, with
  its own fragment, inside the fragment. A downloader's Library recursed on
  the status strip ~11 times a second.
* Since the role gate answers a forbidden htmx partial with a 403, the same
  mistake on a POLLING fragment is one 403 every few seconds, which is
  enough for CrowdSec's http-probing scenario to ban the user's IP at the
  edge.

So this renders every HTML page each restricted role's allowlist grants,
as that role, with a signed-in session, and checks every hx-get/-post/...
URL in the result against the same allowlist the middleware enforces.
"""

from __future__ import annotations

import html
import re
import tempfile
import unittest
from pathlib import Path

import main
import web
import webauth
from db import Database
from webauth import ROLE_DOWNLOADER, ROLE_USER, can_access

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False

_PW = "correct-horse-1"
_HX = re.compile(r'\bhx-(get|post|put|patch|delete)\s*=\s*"([^"]*)"')


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class RolePartialsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.db = Database(str(root / "test.db"))
        self.db.init()
        self._saved = {
            "db": main.db,
            "state_db": getattr(main.app.state, "db", None),
            "api_key": main.SEEKR_API_KEY,
        }
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = "test-key"
        web._login_throttle = webauth.LoginThrottle()
        self.client = TestClient(main.app)
        self.client.__enter__()
        self.client.base_url = "https://testserver"   # Secure cookies
        for username, role in (("dl", ROLE_DOWNLOADER), ("pix", ROLE_USER)):
            self.db.create_user(username, webauth.hash_password(_PW), role,
                                username.title())
        self._seed(root)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
        self.db.close()
        self._tmp.cleanup()

    def _seed(self, root: Path) -> None:
        """A library with something on every surface: an artist with one
        owned album on disk (so downloads, the tracks panel and the player
        seeds render) and one missing album with no tracklist (so the
        want/fetch controls render), a genre, and an owned similar artist."""
        music = root / "music"
        rel = "Portishead/Dummy (1994)"
        (music / rel).mkdir(parents=True)
        (music / rel / "01 one.mp3").write_bytes(b"\x00\x01")
        self.db.set_setting("config.SEEKR_MUSIC_ROOT", str(music))

        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead",
            monitor_mode="all")
        self.db.upsert_albums(self.aid, [
            {"title": t, "year": y, "thumb": None, "release_type": "Album",
             "source": "discogs", "source_priority": 0,
             "discogs_master_id": m, "mb_release_group_id": None,
             "deezer_album_id": None}
            for t, y, m in (("Dummy", 1994, 1), ("Third", 2008, 2))])
        albums = {a["title"]: a for a in self.db.get_albums_for_artist(self.aid)}
        self.owned = albums["Dummy"]["id"]
        self.missing = albums["Third"]["id"]
        self.db.set_owned(self.owned, True, path=rel)
        # Wanted, so the Queue page lists something and the album row's
        # wanted branch renders.
        self.db.set_album_wanted(self.missing, True)
        self.db.set_album_files_bulk([(self.owned, [("01 one.mp3", 2, 1.0)])])
        self.db.set_album_genres_bulk([(self.owned, ["Trip Hop"])])

        other, _ = self.db.add_artist(
            source="discogs", source_artist_id="2", name="Massive Attack",
            monitor_mode="all")
        self.db.replace_artist_similar(
            self.aid, [{"name": "Massive Attack", "mbid": None}])

    def _login(self, username: str) -> None:
        self.client.cookies.clear()
        r = self.client.post("/login",
                             data={"username": username, "password": _PW},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def _pages(self, role: str) -> list[str]:
        """Every GET the role's allowlist grants, ids filled in, that renders
        HTML. Derived from the allowlist itself, so a page added to it is
        covered the moment it exists."""
        ids = {"artists": self.aid, "albums": self.owned}
        out = []
        for method, rx in webauth._ROLE_ALLOW[role]:
            if method != "GET":
                continue
            pattern = rx.pattern.strip("^$")
            # Fill each {id} slot from the collection it belongs to.
            def fill(m, _p=pattern):
                coll = _p[:m.start()].rstrip("/").rsplit("/", 1)[-1]
                return str(ids.get(coll, self.aid))
            path = re.sub(r"\[0-9\]\+", fill, pattern)
            if "[" in path or "(" in path:   # a non-id pattern (art kinds)
                continue
            out.append(path)
        # The missing album's tracks panel renders the fetch control.
        out.append(f"/ui/albums/{self.missing}/tracks")
        out.append("/ui/partials/search?q=portishead")
        return out

    # Pages that MUST render for each role. The audit skips anything that is
    # not a 200 of HTML (downloads, streams, JSON), so without this a fixture
    # regression that 404'd the artist page would leave it green, having
    # checked nothing.
    _CORE = {
        ROLE_DOWNLOADER: ("/ui", "/ui/genres", "/ui/artists/{aid}",
                          "/ui/artists/{aid}/albums",
                          "/ui/albums/{owned}/tracks"),
        ROLE_USER: ("/ui", "/ui/genres", "/ui/artists/{aid}",
                    "/ui/artists/{aid}/albums", "/ui/albums/{owned}/tracks",
                    "/ui/albums/{missing}/tracks", "/ui/add", "/ui/queue",
                    "/ui/imports", "/ui/recommendations", "/ui/lastfm",
                    "/ui/lastfm-similar", "/ui/listenbrainz", "/ui/spotify",
                    "/ui/thin-artists"),
    }

    def _violations(self, role: str, username: str) -> list[str]:
        self._login(username)
        bad = []
        rendered = set()
        for path in self._pages(role):
            r = self.client.get(path, follow_redirects=False)
            if r.status_code != 200 or "text/html" not in r.headers.get(
                    "content-type", ""):
                continue
            rendered.add(path)
            for method, raw in _HX.findall(r.text):
                url = html.unescape(raw).split("?", 1)[0]
                if not url.startswith("/"):
                    continue
                if not can_access(role, method.upper(), url):
                    bad.append(f"{path} renders hx-{method}={url}")
        core = {p.format(aid=self.aid, owned=self.owned, missing=self.missing)
                for p in self._CORE[role]}
        self.assertEqual(core - rendered, set(),
                         f"core pages that did not render for {role}")
        return sorted(set(bad))

    def test_a_downloader_page_never_asks_for_what_a_downloader_cannot_get(self):
        self.assertEqual(self._violations(ROLE_DOWNLOADER, "dl"), [])

    def test_a_user_page_never_asks_for_what_a_user_cannot_get(self):
        self.assertEqual(self._violations(ROLE_USER, "pix"), [])

    def test_a_downloader_search_never_shows_an_unowned_album(self):
        # "Third" is in the catalogue but not owned. The artist page hides it
        # from a downloader; the topbar search, on the same role's allowlist,
        # used to list it anyway.
        self._login("dl")
        r = self.client.get("/ui/partials/search", params={"q": "third"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Third", r.text)
        r = self.client.get("/ui/partials/search", params={"q": "dummy"})
        self.assertIn("Dummy", r.text)

    def test_a_user_search_still_shows_the_whole_catalogue(self):
        self._login("pix")
        r = self.client.get("/ui/partials/search", params={"q": "third"})
        self.assertIn("Third", r.text)
