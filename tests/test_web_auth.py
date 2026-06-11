"""Unit tests for webauth.auth_outcome - the request-gating decision.

Pure and dependency-free (no app, no network), matching the project's
stdlib-unittest convention. Covers the matrix the HTTP middleware relies
on: public paths, UI redirects, API-key gating, and the open-API
fallback when no key is configured. The full HTTP/session flow is
covered by the manual smoke test, not here.
"""

from __future__ import annotations

import unittest

from webauth import (
    ROLE_ADMIN,
    ROLE_DOWNLOADER,
    ROLE_USER,
    auth_outcome,
    can_access,
    hash_fingerprint,
    hash_password,
    is_protected_api,
    is_public,
    is_ui_path,
    key_ok,
    valid_username,
    verify_password,
)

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
    pre-UI behaviour we must preserve for the CLI and curl users. The /users
    account-management surface is the exception: it can mint UI-admin
    credentials, so it is never served to anonymous callers."""

    def test_api_open_when_no_key(self):
        self.assertEqual(
            auth_outcome("/artists", authed=False, api_key="", provided_key=""),
            "allow",
        )

    def test_users_api_never_open(self):
        for path in ("/users", "/users/2/role", "/users/2/password", "/users/2"):
            with self.subTest(path=path):
                self.assertEqual(
                    auth_outcome(path, authed=False, api_key="", provided_key=""),
                    "deny",
                )

    def test_users_api_reachable_with_key_or_session(self):
        self.assertEqual(
            auth_outcome("/users", authed=False, api_key=_KEY, provided_key=_KEY),
            "allow",
        )
        self.assertEqual(
            auth_outcome("/users", authed=True, api_key="", provided_key=""),
            "allow",
        )

    def test_is_protected_api_matches_prefix_not_lookalikes(self):
        self.assertTrue(is_protected_api("/users"))
        self.assertTrue(is_protected_api("/users/2"))
        self.assertFalse(is_protected_api("/usersearch"))
        self.assertFalse(is_protected_api("/artists"))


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


class PasswordHashTest(unittest.TestCase):
    def test_roundtrip_accepts_correct_password(self):
        stored = hash_password("hunter2longenough")
        self.assertTrue(verify_password("hunter2longenough", stored))

    def test_rejects_wrong_password(self):
        stored = hash_password("hunter2longenough")
        self.assertFalse(verify_password("wrong", stored))

    def test_hash_is_salted_and_self_describing(self):
        a = hash_password("samepassword123")
        b = hash_password("samepassword123")
        self.assertNotEqual(a, b)  # distinct salts
        self.assertTrue(a.startswith("pbkdf2_sha256$"))
        self.assertEqual(len(a.split("$")), 4)

    def test_malformed_hash_is_rejected_not_raised(self):
        for bad in ("", "notahash", "pbkdf2_sha256$x$y", "md5$1$aa$bb"):
            with self.subTest(stored=bad):
                self.assertFalse(verify_password("whatever", bad))

    def test_fingerprint_is_stable_and_tracks_the_hash(self):
        a = hash_password("samepassword123")
        b = hash_password("samepassword123")  # different salt -> different hash
        self.assertEqual(hash_fingerprint(a), hash_fingerprint(a))
        self.assertNotEqual(hash_fingerprint(a), hash_fingerprint(b))
        self.assertEqual(len(hash_fingerprint(a)), 16)


class UsernameValidationTest(unittest.TestCase):
    def test_accepts_ordinary_names(self):
        for name in ("admin", "bob", "Bob.Smith", "a", "user-2", "x_y", "A" * 32):
            with self.subTest(name=name):
                self.assertTrue(valid_username(name))

    def test_rejects_quotes_spaces_and_extremes(self):
        for name in ("", "o'brien", 'a"b', "bob smith", ".dot", "-lead",
                     "A" * 33, "<script>", "a\nb"):
            with self.subTest(name=name):
                self.assertFalse(valid_username(name))


class DownloaderAccessTest(unittest.TestCase):
    def test_allows_library_and_artist_surface(self):
        allowed = [
            ("GET", "/ui"),
            ("GET", "/ui/partials/artists"),
            ("GET", "/ui/genres"),
            ("GET", "/ui/artists/42"),
            ("GET", "/ui/artists/42/albums"),
            ("GET", "/ui/albums/7/tracks"),
            ("GET", "/ui/albums/7/download"),
            ("GET", "/ui/artists/42/download"),
            ("GET", "/ui/art/artist/42/image"),
            ("GET", "/ui/art/album/7"),
            ("POST", "/logout"),
        ]
        for method, path in allowed:
            with self.subTest(method=method, path=path):
                self.assertTrue(can_access(ROLE_DOWNLOADER, method, path))

    def test_public_paths_always_allowed(self):
        self.assertTrue(can_access(ROLE_DOWNLOADER, "GET", "/login"))
        self.assertTrue(can_access(ROLE_DOWNLOADER, "GET", "/static/app.css"))

    def test_denies_admin_and_mutating_routes(self):
        denied = [
            ("POST", "/ui/albums/7/own"),
            ("POST", "/ui/albums/7/wanted"),
            ("POST", "/ui/albums/7/tracks/fetch"),
            ("POST", "/ui/artists/42/sync"),
            ("POST", "/ui/artists/42/delete"),
            ("POST", "/ui/artists/42/monitor-mode"),
            ("GET", "/ui/add"),
            ("GET", "/ui/lastfm"),
            ("GET", "/ui/wanted"),
            ("GET", "/ui/sync"),
            ("GET", "/ui/settings"),
            ("GET", "/ui/users"),
            ("POST", "/ui/users/create"),
        ]
        for method, path in denied:
            with self.subTest(method=method, path=path):
                self.assertFalse(can_access(ROLE_DOWNLOADER, method, path))

    def test_method_matters(self):
        # The album-table fragment is a GET; a POST to the same path is denied.
        self.assertTrue(can_access(ROLE_DOWNLOADER, "GET", "/ui/artists/42/albums"))
        self.assertFalse(can_access(ROLE_DOWNLOADER, "POST", "/ui/artists/42/albums"))


class CanAccessRoleTest(unittest.TestCase):
    def test_admin_unrestricted(self):
        for method, path in [
            ("GET", "/ui/settings"), ("POST", "/ui/artists/1/sync"),
            ("DELETE", "/users/2"), ("POST", "/ui/albums/3/own"),
        ]:
            with self.subTest(path=path):
                self.assertTrue(can_access(ROLE_ADMIN, method, path))

    def test_users_group_extra_allowed(self):
        allowed = [
            ("POST", "/ui/artists/7/wanted"),     # want all missing
            ("POST", "/ui/albums/9/wanted"),      # mark album wanted
            ("GET", "/ui/add"),
            ("POST", "/ui/add"),
            ("GET", "/ui/partials/discogs-search"),
            ("GET", "/ui/partials/add-status"),
            ("GET", "/ui/lastfm"),
            ("POST", "/ui/lastfm"),
            ("GET", "/ui/partials/lastfm-status"),
            ("GET", "/ui/wanted"),
            ("GET", "/ui/wanted.txt"),
            ("POST", "/ui/wanted/remove"),
            # plus everything a downloader can do
            ("GET", "/ui/artists/7"),
            ("GET", "/ui/albums/9/download"),
        ]
        for method, path in allowed:
            with self.subTest(path=path):
                self.assertTrue(can_access(ROLE_USER, method, path))

    def test_users_group_still_denied(self):
        denied = [
            ("POST", "/ui/artists/7/unwanted"),    # un-want all (admin only)
            ("POST", "/ui/artists/7/monitor-mode"),
            ("POST", "/ui/artists/7/sync"),
            ("POST", "/ui/albums/9/own"),
            ("POST", "/ui/albums/9/tracks/fetch"),
            ("POST", "/ui/artists/7/delete"),
            ("GET", "/ui/sync"),
            ("GET", "/ui/settings"),
            ("GET", "/ui/users"),
            ("POST", "/ui/users/create"),
        ]
        for method, path in denied:
            with self.subTest(path=path):
                self.assertFalse(can_access(ROLE_USER, method, path))

    def test_downloader_denied_user_extras(self):
        # The users-only extras are NOT granted to a downloader.
        for method, path in [
            ("POST", "/ui/albums/9/wanted"),
            ("GET", "/ui/add"),
            ("GET", "/ui/wanted"),
        ]:
            with self.subTest(path=path):
                self.assertFalse(can_access(ROLE_DOWNLOADER, method, path))

    def test_unknown_role_only_public(self):
        self.assertTrue(can_access("wheel", "GET", "/login"))
        self.assertFalse(can_access("wheel", "GET", "/ui"))


if __name__ == "__main__":
    unittest.main()
