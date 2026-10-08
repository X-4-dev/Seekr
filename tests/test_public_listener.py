"""The public listener (SEEKR_PUBLIC_PORT): only downloader sessions get in.

The listener is told apart by the LOCAL port the request arrived on, which the
TestClient takes from the URL -- so `https://testserver:8080` is a request on
the public listener and `https://testserver` (port 443) one on the private
listener, against the same app.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import main
import web
import webauth
from db import Database

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False

PUBLIC = "https://testserver:8080"
PRIVATE = "https://testserver"
KEY = "test-key"


class PublicPortFromEnvTest(unittest.TestCase):
    def test_unset_or_blank_is_none(self):
        self.assertIsNone(webauth.public_port_from_env({}))
        self.assertIsNone(
            webauth.public_port_from_env({"SEEKR_PUBLIC_PORT": "  "}))

    def test_port_parsed(self):
        self.assertEqual(
            webauth.public_port_from_env({"SEEKR_PUBLIC_PORT": "8080"}), 8080)

    def test_malformed_refuses(self):
        for bad in ("80a", "0", "65536", "-1", "8080.0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                webauth.public_port_from_env({"SEEKR_PUBLIC_PORT": bad})


class IsPublicListenerTest(unittest.TestCase):
    @staticmethod
    def _req(public_port, server):
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(public_port=public_port)),
            scope={"server": server})

    def test_decided_by_local_port(self):
        self.assertTrue(webauth.is_public_listener(
            self._req(8080, ("0.0.0.0", 8080))))
        self.assertFalse(webauth.is_public_listener(
            self._req(8080, ("0.0.0.0", 8000))))

    def test_no_public_port_is_always_private(self):
        self.assertFalse(webauth.is_public_listener(self._req(None, None)))

    def test_unknown_server_address_fails_closed(self):
        # scope["server"] is optional in ASGI; an unreported address must not
        # earn the private listener's full surface.
        for server in (None, ("/run/seekr.sock", None)):
            with self.subTest(server=server):
                self.assertTrue(webauth.is_public_listener(
                    self._req(8080, server)))


class AuthOutcomePublicTest(unittest.TestCase):
    def _o(self, path, **kw):
        args = dict(authed=False, api_key=KEY, provided_key="",
                    public_listener=True)
        args.update(kw)
        return webauth.auth_outcome(path, **args)

    def test_api_key_not_honoured(self):
        self.assertEqual(self._o("/artists", provided_key=KEY), "deny")

    def test_open_api_closed(self):
        self.assertEqual(self._o("/artists", api_key=""), "deny")

    def test_ui_goes_to_login(self):
        self.assertEqual(self._o("/ui", provided_key=KEY), "login")

    def test_public_paths_and_sessions_still_allowed(self):
        self.assertEqual(self._o("/login"), "allow")
        self.assertEqual(self._o("/artists", authed=True), "allow")


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class PublicListenerRoutesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self._saved = {
            "db": main.db,
            "state_db": getattr(main.app.state, "db", None),
            "api_key": main.SEEKR_API_KEY,
            "public_port": main.app.state.public_port,
        }
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = KEY
        web._login_throttle = webauth.LoginThrottle()
        web._public_login_throttle = webauth.LoginThrottle()
        self.client = TestClient(main.app)
        self.client.__enter__()
        # After the lifespan, which may re-read the environment.
        main.app.state.public_port = 8080
        for username, role in (("admin", "admin"), ("usr", "user"),
                               ("dl", "downloader")):
            self.db.create_user(username, webauth.hash_password("pass12345"),
                                role, username)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
        main.app.state.public_port = self._saved["public_port"]
        self.db.close()
        self._tmp.cleanup()

    def _login(self, base, username, password="pass12345"):
        self.client.base_url = base
        return self.client.post(
            "/login", data={"username": username, "password": password},
            follow_redirects=False)

    def test_downloader_signs_in_publicly(self):
        r = self._login(PUBLIC, "dl")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.client.get("/ui", follow_redirects=False)
                         .status_code, 200)

    def test_admin_and_user_refused_publicly_with_generic_error(self):
        for username in ("admin", "usr"):
            with self.subTest(username=username):
                self.client.cookies.clear()
                r = self._login(PUBLIC, username)
                self.assertEqual(r.status_code, 401)
                self.assertIn("Incorrect username or password", r.text)
                self.assertIsNone(self.client.cookies.get("session"))
                r = self.client.get("/ui", follow_redirects=False)
                self.assertEqual(r.headers["location"], "/login")

    def test_admin_and_user_sign_in_privately(self):
        for username in ("admin", "usr", "dl"):
            with self.subTest(username=username):
                self.client.cookies.clear()
                self.assertEqual(self._login(PRIVATE, username).status_code,
                                 303)

    def test_private_admin_cookie_replayed_publicly_is_dropped(self):
        self.assertEqual(self._login(PRIVATE, "admin").status_code, 303)
        self.client.base_url = PUBLIC
        r = self.client.get("/ui/settings", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/login")
        # Session-authorised API calls are refused too, not just pages.
        self.client.cookies.clear()
        self._login(PRIVATE, "admin")
        self.client.base_url = PUBLIC
        self.assertEqual(self.client.get("/artists").status_code, 403)

    def test_login_page_with_admin_cookie_does_not_loop(self):
        self._login(PRIVATE, "admin")
        self.client.base_url = PUBLIC
        r = self.client.get("/login", follow_redirects=False)
        self.assertEqual(r.status_code, 200)

    def test_promoted_downloader_session_revoked_publicly(self):
        self.assertEqual(self._login(PUBLIC, "dl").status_code, 303)
        uid = self.db.get_user_by_username("dl")["id"]
        self.db.update_user_role(uid, "admin")
        r = self.client.get("/ui", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/login")

    def test_api_key_refused_publicly_honoured_privately(self):
        self.client.base_url = PUBLIC
        self.assertEqual(
            self.client.get("/artists", headers={"X-API-Key": KEY})
            .status_code, 403)
        self.client.base_url = PRIVATE
        self.assertEqual(
            self.client.get("/artists", headers={"X-API-Key": KEY})
            .status_code, 200)

    def test_open_api_closed_publicly(self):
        main.SEEKR_API_KEY = ""
        self.client.base_url = PUBLIC
        self.assertEqual(self.client.get("/artists").status_code, 403)
        self.client.base_url = PRIVATE
        self.assertEqual(self.client.get("/artists").status_code, 200)

    def test_health_open_publicly(self):
        self.client.base_url = PUBLIC
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_public_failures_do_not_throttle_private_login(self):
        for _ in range(6):
            self._login(PUBLIC, "admin", "wrong-password")
        self.client.cookies.clear()
        self.assertEqual(self._login(PRIVATE, "admin").status_code, 303)

    def test_correct_admin_password_publicly_counts_as_a_failure(self):
        # The refusal must cost the same throttle budget as a wrong password,
        # or the 429/401 pattern would tell a guesser which one they hit.
        web._public_login_throttle = webauth.LoginThrottle(per_user=1)
        self.assertEqual(self._login(PUBLIC, "admin").status_code, 401)
        self.assertEqual(self._login(PUBLIC, "admin").status_code, 429)

    def test_no_public_port_means_no_restriction(self):
        main.app.state.public_port = None
        self.assertEqual(self._login(PUBLIC, "admin").status_code, 303)


if __name__ == "__main__":
    unittest.main()
