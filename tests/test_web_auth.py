"""Unit tests for webauth.auth_outcome - the request-gating decision.

Pure and dependency-free (no app, no network), matching the project's
stdlib-unittest convention. Covers the matrix the HTTP middleware relies
on: public paths, UI redirects, API-key gating, and the open-API
fallback when no key is configured. The full HTTP/session flow is
covered by the manual smoke test, not here.
"""

from __future__ import annotations

import unittest

from webauth import auth_outcome, is_public, is_ui_path, key_ok

_KEY = "s3cret-key"


class PublicPathTest(unittest.TestCase):
    def test_health_always_allowed(self):
        self.assertEqual(
            auth_outcome("/health", authed=False, api_key=_KEY, provided_key=""),
            "allow",
        )

    def test_login_always_allowed(self):
        self.assertEqual(
            auth_outcome("/login", authed=False, api_key=_KEY, provided_key=""),
            "allow",
        )

    def test_static_prefix_allowed(self):
        self.assertEqual(
            auth_outcome(
                "/static/app.css", authed=False, api_key=_KEY, provided_key=""
            ),
            "allow",
        )


class SessionTest(unittest.TestCase):
    def test_session_allows_ui(self):
        self.assertEqual(
            auth_outcome("/ui", authed=True, api_key=_KEY, provided_key=""),
            "allow",
        )

    def test_session_allows_api(self):
        self.assertEqual(
            auth_outcome("/artists", authed=True, api_key=_KEY, provided_key=""),
            "allow",
        )


class ApiKeyTest(unittest.TestCase):
    def test_valid_key_allows_api(self):
        self.assertEqual(
            auth_outcome("/artists", authed=False, api_key=_KEY, provided_key=_KEY),
            "allow",
        )

    def test_invalid_key_denies_api(self):
        self.assertEqual(
            auth_outcome("/artists", authed=False, api_key=_KEY, provided_key="nope"),
            "deny",
        )

    def test_missing_key_denies_api_when_configured(self):
        self.assertEqual(
            auth_outcome("/artists", authed=False, api_key=_KEY, provided_key=""),
            "deny",
        )


class UiRedirectTest(unittest.TestCase):
    def test_unauthed_ui_redirects(self):
        for path in ("/", "/ui", "/ui/artists/5", "/logout"):
            with self.subTest(path=path):
                self.assertEqual(
                    auth_outcome(
                        path, authed=False, api_key=_KEY, provided_key=""
                    ),
                    "login",
                )

    def test_unauthed_ui_redirects_even_without_key(self):
        self.assertEqual(
            auth_outcome("/ui", authed=False, api_key="", provided_key=""),
            "login",
        )


class OpenApiFallbackTest(unittest.TestCase):
    """When no SEEKR_API_KEY is configured the JSON API stays open — the
    pre-UI behaviour we must preserve for the CLI and curl users."""

    def test_api_open_when_no_key(self):
        self.assertEqual(
            auth_outcome("/artists", authed=False, api_key="", provided_key=""),
            "allow",
        )


class HelperTest(unittest.TestCase):
    def test_key_ok(self):
        self.assertTrue(key_ok(_KEY, _KEY))
        self.assertFalse(key_ok(_KEY, "wrong"))
        self.assertFalse(key_ok("", ""))  # no key configured -> never ok

    def test_is_ui_path(self):
        self.assertTrue(is_ui_path("/"))
        self.assertTrue(is_ui_path("/ui"))
        self.assertTrue(is_ui_path("/ui/wanted"))
        self.assertTrue(is_ui_path("/logout"))
        self.assertFalse(is_ui_path("/artists"))
        self.assertFalse(is_ui_path("/uixyz"))  # not under /ui/

    def test_is_public(self):
        self.assertTrue(is_public("/health"))
        self.assertTrue(is_public("/static/x.js"))
        self.assertFalse(is_public("/ui"))


if __name__ == "__main__":
    unittest.main()
