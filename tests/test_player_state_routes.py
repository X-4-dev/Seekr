"""The per-user player state routes (spec 2026-09-24 §4.2).

These need a REAL signed-in session -- the state is keyed on the session's
user_id -- so, unlike most of test_web_routes.py, they sign in through
/login and read the CSRF token off the page the way player.js does.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

import main
import web
import webauth
from db import Database

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False

_PW = "correct-horse-1"


def _state(n=2, index=0, **over):
    s = {"v": 1, "index": index, "loop": "off", "closed": False,
         "queue": [{"albumId": 7, "path": f"{i:02d}.flac", "title": f"T{i}",
                    "artist": "A", "album": "B", "durationS": 200.5,
                    "artUrl": "/ui/art/album/7", "auto": False}
                   for i in range(n)]}
    s.update(over)
    return s


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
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
        # Session cookies are Secure, so the TestClient only replays them
        # over https.
        self.client.base_url = "https://testserver"
        for username, role in (("admin", "admin"), ("dl", "downloader"),
                               ("pix", "user")):
            self.db.create_user(username, webauth.hash_password(_PW), role,
                                username.title())

    def tearDown(self):
        self.client.__exit__(None, None, None)
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
        self.db.close()
        self._tmp.cleanup()

    def _login(self, username="admin") -> str:
        """Sign in and return the session's CSRF token, read off the page
        exactly where player.js reads it (<body hx-headers>)."""
        self.client.cookies.clear()
        r = self.client.post("/login",
                             data={"username": username, "password": _PW},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        page = self.client.get("/ui")
        m = re.search(r'"X-CSRF-Token": "([^"]+)"', page.text)
        self.assertIsNotNone(m, "no CSRF token on /ui")
        return m.group(1)

    def _post_state(self, token, body):
        return self.client.post("/ui/player/state", json=body,
                                headers={"X-CSRF-Token": token})

    def _post_position(self, token, body):
        return self.client.post("/ui/player/position", json=body,
                                headers={"X-CSRF-Token": token})


class PlayerStateRouteTest(_Fixture):
    def test_a_new_user_has_no_state(self):
        self._login()
        r = self.client.get("/ui/player/state")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(),
                         {"state": None, "position_s": 0, "revision": 0})

    def test_a_saved_state_round_trips(self):
        token = self._login()
        r = self._post_state(token, {"state": _state(), "position_s": 31.5})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"revision": 1})
        got = self.client.get("/ui/player/state").json()
        self.assertEqual(got["state"], _state())
        self.assertEqual(got["position_s"], 31.5)
        self.assertEqual(got["revision"], 1)

    def test_every_playing_role_can_save_and_load(self):
        # Review Focus 4.
        for username in ("dl", "pix"):
            with self.subTest(user=username):
                token = self._login(username)
                self.assertEqual(
                    self._post_state(token, {"state": _state()}).status_code,
                    200)
                self.assertEqual(
                    self.client.get("/ui/player/state").json()["state"],
                    _state())

    def test_a_save_without_csrf_is_refused_and_stores_nothing(self):
        self._login()
        r = self.client.post("/ui/player/state", json={"state": _state()})
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(self.client.get("/ui/player/state").json()["state"])

    def test_an_api_key_caller_without_a_session_gets_401(self):
        headers = {"X-API-Key": "test-key"}
        self.assertEqual(
            self.client.get("/ui/player/state", headers=headers).status_code,
            401)
        self.assertEqual(
            self.client.post("/ui/player/state", json={"state": _state()},
                             headers=headers).status_code, 401)
        self.assertEqual(
            self.client.post("/ui/player/position",
                             json={"revision": 1, "index": 0,
                                   "position_s": 1},
                             headers=headers).status_code, 401)

    def test_one_user_never_sees_anothers_state(self):
        token = self._login("admin")
        self._post_state(token, {"state": _state()})
        self._login("dl")
        self.assertIsNone(self.client.get("/ui/player/state").json()["state"])

    def test_an_oversized_body_is_413(self):
        token = self._login()
        r = self.client.post(
            "/ui/player/state", content=b"{" + b" " * 1_000_001 + b"}",
            headers={"X-CSRF-Token": token,
                     "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_a_malformed_state_is_400_and_keeps_the_stored_one(self):
        token = self._login()
        self._post_state(token, {"state": _state()})
        r = self._post_state(token, {"state": _state(index=9)})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get("/ui/player/state").json()["state"],
                         _state())

    def test_invalid_json_is_400(self):
        token = self._login()
        r = self.client.post(
            "/ui/player/state", content=b"not json",
            headers={"X-CSRF-Token": token,
                     "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 400)

    def test_the_art_url_is_rebuilt_not_trusted(self):
        token = self._login()
        s = _state(n=1)
        s["queue"][0]["artUrl"] = 'javascript:alert(1)")'
        self._post_state(token, {"state": s})
        got = self.client.get("/ui/player/state").json()["state"]
        self.assertEqual(got["queue"][0]["artUrl"], "/ui/art/album/7")


class PlayerPositionRouteTest(_Fixture):
    def test_a_position_with_the_current_revision_lands(self):
        token = self._login()
        rev = self._post_state(token, {"state": _state()}).json()["revision"]
        r = self._post_position(token, {"revision": rev, "index": 1,
                                        "position_s": 42.0})
        self.assertEqual(r.status_code, 204)
        got = self.client.get("/ui/player/state").json()
        self.assertEqual(got["position_s"], 42.0)
        self.assertEqual(got["state"]["index"], 1)

    def test_a_stale_position_post_is_204_and_ignored(self):
        # Review Focus 1.
        token = self._login()
        old = self._post_state(token, {"state": _state()}).json()["revision"]
        self._post_state(token, {"state": _state(n=3, index=2)})
        r = self._post_position(token, {"revision": old, "index": 0,
                                        "position_s": 99.0})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(
            self.client.get("/ui/player/state").json()["state"]["index"], 2)

    def test_a_position_without_csrf_is_refused(self):
        self._login()
        r = self.client.post("/ui/player/position",
                             json={"revision": 1, "index": 0,
                                   "position_s": 1})
        self.assertEqual(r.status_code, 403)

    def test_a_malformed_position_is_400(self):
        token = self._login()
        for body in ({"revision": "1", "index": 0, "position_s": 1},
                     {"revision": 1, "index": True, "position_s": 1},
                     {"revision": 1, "index": 0, "position_s": -1},
                     {"revision": 1, "index": 0, "position_s": "nan"},
                     ["not", "an", "object"]):
            with self.subTest(body=body):
                self.assertEqual(
                    self._post_position(token, body).status_code, 400)

    def test_a_huge_integer_position_is_400_not_500(self):
        # JSON allows an integer literal float() cannot hold; OverflowError
        # used to escape as a 500.
        token = self._login()
        rev = self._post_state(token, {"state": _state()}).json()["revision"]
        body = ('{"revision": %d, "index": 0, "position_s": 1%s}'
                % (rev, "0" * 400)).encode()
        r = self.client.post("/ui/player/position", content=body,
                             headers={"X-CSRF-Token": token,
                                      "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 400)

    def test_a_huge_integer_duration_is_dropped_not_500(self):
        token = self._login()
        s = _state(n=1)
        raw = __import__("json").dumps({"state": s}).replace(
            '"durationS": 200.5', '"durationS": 1' + "0" * 400)
        r = self.client.post("/ui/player/state", content=raw.encode(),
                             headers={"X-CSRF-Token": token,
                                      "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(
            self.client.get("/ui/player/state").json()["state"]["queue"][0]["durationS"])

    def test_an_oversized_position_body_is_413(self):
        token = self._login()
        r = self.client.post(
            "/ui/player/position", content=b"{" + b" " * 5000 + b"}",
            headers={"X-CSRF-Token": token,
                     "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_the_writes_never_run_on_the_event_loop(self):
        # A write on the loop holds db._write_lock on the one thread every
        # request needs; when a GC finalizer deadlocked it there, /health
        # froze too (2026-09-24). A threadpool worker has no running loop.
        import asyncio
        seen = []

        def spy(real):
            def call(*a, **kw):
                try:
                    asyncio.get_running_loop()
                    seen.append((real.__name__, "event loop"))
                except RuntimeError:
                    seen.append((real.__name__, "worker"))
                return real(*a, **kw)
            return call

        self.db.save_player_state = spy(self.db.save_player_state)
        self.db.save_player_position = spy(self.db.save_player_position)
        token = self._login()
        rev = self._post_state(token, {"state": _state()}).json()["revision"]
        self._post_position(token, {"revision": rev, "index": 1,
                                    "position_s": 3.0})
        self.assertEqual(seen, [("save_player_state", "worker"),
                                ("save_player_position", "worker")])


class LibraryStatusStripRoleTest(_Fixture):
    """The Library's status strip is a user-tier fragment, so a downloader's
    page must not ask for it.

    It did, and the middleware answers any forbidden GET on a /ui path with a
    303 to /ui -- which htmx follows and swaps in: a whole Library page, with
    its own load-triggered strip, inside the strip. That recursed forever,
    ~11 Library fetches a second for as long as a downloader had the page
    open, and every nested copy re-ran player.js. Found by the player v2
    browser drive (test_player_v2.py downloader), which hung on it.
    """

    _STRIP = 'hx-get="/ui/partials/status-strip"'

    def test_a_downloader_library_does_not_request_the_strip(self):
        self._login("dl")
        self.assertNotIn(self._STRIP, self.client.get("/ui").text)

    def test_a_user_library_still_requests_it(self):
        self._login("pix")
        self.assertIn(self._STRIP, self.client.get("/ui").text)


class CleanPlayerStateTest(unittest.TestCase):
    """web._clean_player_state keeps the blob well-formed. It is not an
    authorisation check: the stream route authorises every request on its
    own, so a forged entry grants nothing."""

    def test_a_valid_state_passes_with_art_rebuilt(self):
        s = _state()
        s["queue"][0]["artUrl"] = "elsewhere"
        got = web._clean_player_state(s)
        self.assertEqual(got["queue"][0]["artUrl"], "/ui/art/album/7")
        self.assertEqual(got["index"], 0)

    def test_an_empty_queue_needs_index_minus_one(self):
        self.assertIsNotNone(web._clean_player_state(
            {"v": 1, "queue": [], "index": -1, "loop": "off",
             "closed": False}))
        self.assertIsNone(web._clean_player_state(
            {"v": 1, "queue": [], "index": 0, "loop": "off",
             "closed": False}))

    def test_unknown_entry_keys_are_dropped(self):
        s = _state(n=1)
        s["queue"][0]["evil"] = "x"
        self.assertNotIn("evil", web._clean_player_state(s)["queue"][0])

    def test_rejects(self):
        cases = {
            "not a dict": [],
            "wrong version": _state(v=2),
            "queue not a list": _state(queue={}),
            "index out of range": _state(index=2),
            "index -1 with entries": _state(index=-1),
            "bad loop": _state(loop="forever"),
            "closed not bool": _state(closed="yes"),
            "bool album id": _state(queue=[{"albumId": True, "path": "a"}]),
            "empty path": _state(queue=[{"albumId": 1, "path": ""}]),
            "too many entries": _state(
                n=0, queue=[{"albumId": 1, "path": "a"}] * 2001),
        }
        for name, raw in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(web._clean_player_state(raw))

    def test_clean_position(self):
        self.assertEqual(web._clean_position(3), 3.0)
        for bad in (True, -0.5, float("inf"), float("nan"), "1", None):
            with self.subTest(value=bad):
                self.assertIsNone(web._clean_position(bad))
