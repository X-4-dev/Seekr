"""Unit tests for webauth.auth_outcome - the request-gating decision.

Pure and dependency-free (no app, no network), matching the project's
stdlib-unittest convention. Covers the matrix the HTTP middleware relies
on: public paths, UI redirects, API-key gating, and the open-API
fallback when no key is configured. The full HTTP/session flow is
covered by the manual smoke test, not here.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

import webauth
from webauth import (
    ROLE_ADMIN,
    ROLE_DOWNLOADER,
    ROLE_USER,
    LoginThrottle,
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

    def test_downloader_api_never_open(self):
        # The control proxy forwards a secret and drives the downloader, so
        # it is closed to anonymous callers even with no SEEKR_API_KEY set.
        for path in ("/downloader/status", "/downloader/run",
                     "/downloader/pause", "/downloader/resume"):
            with self.subTest(path=path):
                self.assertEqual(
                    auth_outcome(path, authed=False, api_key="", provided_key=""),
                    "deny",
                )

    def test_downloader_api_reachable_with_key_or_session(self):
        self.assertEqual(
            auth_outcome("/downloader/status", authed=False,
                         api_key=_KEY, provided_key=_KEY),
            "allow",
        )
        self.assertEqual(
            auth_outcome("/downloader/run", authed=True,
                         api_key="", provided_key=""),
            "allow",
        )

    def test_is_protected_api_covers_downloader_not_lookalikes(self):
        self.assertTrue(is_protected_api("/downloader"))
        self.assertTrue(is_protected_api("/downloader/status"))
        self.assertFalse(is_protected_api("/downloaders"))


class HelperTest(unittest.TestCase):
    def test_key_ok(self):
        self.assertTrue(key_ok(_KEY, _KEY))
        self.assertFalse(key_ok(_KEY, "wrong"))
        self.assertFalse(key_ok("", ""))  # no key configured -> never ok

    def test_key_ok_non_ascii_denies_not_raises(self):
        # Header values can carry latin-1 bytes; compare_digest on str raises
        # TypeError for non-ASCII, which would 500 the auth middleware.
        self.assertFalse(key_ok(_KEY, "caf\xe9"))
        self.assertTrue(key_ok("caf\xe9", "caf\xe9"))  # non-ASCII key still works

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
    def test_the_shipped_module_hashes_at_the_owasp_floor(self):
        """tests/conftest.py rewrites `webauth._hash_iterations` to a token
        value so the ~3,800 tests that only need a session cookie don't each
        spend seconds on key stretching. That override must never be able to
        hide a weakened default, so this loads a PRISTINE copy of the module
        from source -- untouched by conftest -- and checks what it ships with.
        """
        spec = importlib.util.spec_from_file_location(
            "_webauth_pristine", webauth.__file__)
        pristine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pristine)
        self.assertGreaterEqual(pristine._PBKDF2_ITERATIONS, 600_000,
                                "the shipped work factor is below the OWASP "
                                "2023 floor for PBKDF2-HMAC-SHA256")
        self.assertEqual(pristine._hash_iterations,
                         pristine._PBKDF2_ITERATIONS,
                         "hash_password's default work factor must be the "
                         "shipped constant, not something weaker")

    def test_hash_password_reads_the_work_factor_at_call_time(self):
        """The override in conftest only works because the default is resolved
        per call rather than bound to the function at import."""
        saved = webauth._hash_iterations
        webauth._hash_iterations = 12_345
        try:
            stored = hash_password("hunter2longenough")
        finally:
            webauth._hash_iterations = saved
        self.assertEqual(stored.split("$")[1], "12345")

    def test_a_hash_carries_the_work_factor_it_was_made_with(self):
        """Why lowering the factor for tests is safe at all: verification
        reads the count out of the stored string rather than a constant, so
        hashes made at different factors all keep verifying."""
        for iterations in (1_000, 4_321, 9_999):
            with self.subTest(iterations=iterations):
                stored = hash_password("hunter2longenough",
                                       iterations=iterations)
                self.assertEqual(stored.split("$")[1], str(iterations))
                self.assertTrue(verify_password("hunter2longenough", stored))
                self.assertFalse(verify_password("wrong", stored))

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
        for name in ("admin", "bob", "Bob.Smith", "a", "user-2", "x_y", "A" * 64):
            with self.subTest(name=name):
                self.assertTrue(valid_username(name))

    def test_accepts_email_addresses(self):
        for name in ("alex@example.com", "alex+tag@example.com",
                     "j&j@example.com", "100%@example.com"):
            with self.subTest(name=name):
                self.assertTrue(valid_username(name))

    def test_rejects_quotes_spaces_and_extremes(self):
        for name in ("", "o'brien", 'a"b', "bob smith", ".dot", "-lead",
                     "@lead", "A" * 65, "<script>", "a\nb"):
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
            ("GET", "/ui/artists/42/related"),
            ("GET", "/ui/albums/7/tracks"),
            ("GET", "/ui/albums/7/download"),
            ("GET", "/ui/albums/7/download/preview"),
            ("GET", "/ui/albums/7/download/file"),
            ("GET", "/ui/artists/42/download"),
            ("GET", "/ui/artists/42/download/preview"),
            ("GET", "/ui/artists/42/download/file"),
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
            ("GET", "/ui/spotify"),
            ("POST", "/ui/spotify"),
            ("GET", "/ui/wanted"),
            ("GET", "/ui/sync"),
            ("GET", "/ui/settings"),
            ("GET", "/ui/users"),
            ("POST", "/ui/users/create"),
            ("GET", "/downloader/status"),
            ("POST", "/downloader/run"),
            ("POST", "/downloader/pause"),
            ("POST", "/downloader/resume"),
            ("GET", "/ui/downloader"),
            ("GET", "/ui/partials/downloader-status"),
            ("POST", "/ui/downloader/run"),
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
            ("GET", "/downloader/status"), ("POST", "/downloader/run"),
            ("GET", "/ui/downloader"), ("POST", "/ui/downloader/run"),
        ]:
            with self.subTest(path=path):
                self.assertTrue(can_access(ROLE_ADMIN, method, path))

    def test_users_group_extra_allowed(self):
        allowed = [
            ("POST", "/ui/artists/7/wanted"),     # want all missing
            ("POST", "/ui/albums/9/wanted"),      # mark album wanted
            ("GET", "/ui/add"),
            ("POST", "/ui/add"),
            ("GET", "/ui/partials/artist-search"),
            ("GET", "/ui/partials/add-status"),
            ("GET", "/ui/lastfm"),
            ("POST", "/ui/lastfm"),
            ("GET", "/ui/partials/lastfm-status"),
            ("GET", "/ui/lastfm-similar"),
            ("POST", "/ui/lastfm-similar"),
            ("GET", "/ui/partials/lastfm-similar-status"),
            ("POST", "/ui/listenbrainz-library"),
            ("GET", "/ui/partials/listenbrainz-library-status"),
            ("GET", "/ui/listenbrainz"),
            ("POST", "/ui/listenbrainz-chart"),
            ("GET", "/ui/partials/listenbrainz-chart-status"),
            ("POST", "/ui/listenbrainz-releases-chart"),
            ("GET", "/ui/partials/listenbrainz-releases-chart-status"),
            ("POST", "/ui/listenbrainz-fresh"),
            ("GET", "/ui/partials/listenbrainz-fresh-status"),
            ("GET", "/ui/spotify"),
            ("POST", "/ui/spotify"),
            ("GET", "/ui/partials/spotify-status"),
            ("GET", "/ui/wanted"),
            ("GET", "/ui/wanted.txt"),
            ("POST", "/ui/wanted/remove"),
            ("POST", "/ui/wanted/reorder"),
            ("GET", "/ui/imports"),
            ("GET", "/ui/partials/import-activity"),
            ("GET", "/ui/recommendations"),
            ("GET", "/ui/partials/recommendations"),
            # plus everything a downloader can do
            ("GET", "/ui/artists/7"),
            ("GET", "/ui/artists/7/related"),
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
            ("GET", "/downloader/status"),
            ("POST", "/downloader/run"),
            ("GET", "/ui/downloader"),
            ("POST", "/ui/downloader/run"),
            ("POST", "/ui/listenbrainz-genres"),
            ("GET", "/ui/partials/listenbrainz-genres-status"),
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
            ("GET", "/ui/imports"),
            ("GET", "/ui/partials/import-activity"),
            ("GET", "/ui/listenbrainz"),
            ("POST", "/ui/listenbrainz-chart"),
            ("POST", "/ui/listenbrainz-releases-chart"),
            ("GET", "/ui/recommendations"),
            ("GET", "/ui/partials/recommendations"),
        ]:
            with self.subTest(path=path):
                self.assertFalse(can_access(ROLE_DOWNLOADER, method, path))

    def test_unknown_role_only_public(self):
        self.assertTrue(can_access("wheel", "GET", "/login"))
        self.assertFalse(can_access("wheel", "GET", "/ui"))


class LoginThrottleTest(unittest.TestCase):
    """LoginThrottle: per-username and global sliding windows over failed
    logins, driven here by a fake clock."""

    def setUp(self):
        self.now = 1000.0
        self.throttle = LoginThrottle(
            per_user=3, global_max=5, window=60.0, clock=lambda: self.now
        )

    def _fail(self, username, times=1):
        for _ in range(times):
            self.throttle.record_failure(username)

    def test_allowed_with_no_history(self):
        self.assertEqual(self.throttle.retry_after("alice"), 0)

    def test_blocked_after_per_user_failures(self):
        self._fail("alice", 2)
        self.assertEqual(self.throttle.retry_after("alice"), 0)
        self._fail("alice")
        self.assertGreater(self.throttle.retry_after("alice"), 0)

    def test_case_variants_share_one_bucket(self):
        # users.username is NOCASE, so these are one account. Keyed as typed,
        # each spelling had its own allowance and the per-user cap was moot.
        self._fail("alice")
        self._fail("Alice")
        self.assertEqual(self.throttle.retry_after("ALICE"), 0)
        self._fail("aLiCe")
        self.assertGreater(self.throttle.retry_after("alice"), 0)
        self.throttle.record_success("ALICE")
        self.assertEqual(self.throttle.retry_after("alice"), 0)

    def test_other_usernames_unaffected_below_global_cap(self):
        self._fail("alice", 3)
        self.assertEqual(self.throttle.retry_after("bob"), 0)

    def test_unblocks_when_window_drains(self):
        self._fail("alice", 3)
        retry = self.throttle.retry_after("alice")
        self.assertGreater(retry, 0)
        self.assertLessEqual(retry, 61)
        self.now += retry
        self.assertEqual(self.throttle.retry_after("alice"), 0)

    def test_success_clears_username_history(self):
        self._fail("alice", 2)
        self.throttle.record_success("alice")
        self._fail("alice", 2)  # would block if the first two still counted
        self.assertEqual(self.throttle.retry_after("alice"), 0)

    def test_global_cap_blocks_every_username(self):
        # Five failures spread across distinct usernames (none hits the
        # per-user limit) trip the global window for everyone.
        for i in range(5):
            self._fail(f"user{i}")
        self.assertGreater(self.throttle.retry_after("someone-new"), 0)

    def test_success_does_not_clear_global_window(self):
        for i in range(5):
            self._fail(f"user{i}")
        self.throttle.record_success("user0")
        self.assertGreater(self.throttle.retry_after("someone-new"), 0)

    def test_old_failures_age_out_of_global_window(self):
        for i in range(5):
            self._fail(f"user{i}")
        self.now += 61.0
        self.assertEqual(self.throttle.retry_after("someone-new"), 0)


class FillDiscographiesAllowlistTest(unittest.TestCase):
    """The Fill discographies page is member-facing, so it has to be in the
    user allowlist — that list, not the handler's _is_member check, is what
    the middleware enforces. A missing entry is invisible to an admin
    (can_access short-circuits True for them) and a hard denial for everyone
    else."""

    _PATHS = [
        ("GET", "/ui/thin-artists"),
        ("POST", "/ui/thin-artists"),
        ("GET", "/ui/partials/thin-artists-preview"),
        ("GET", "/ui/partials/thin-artists-status"),
    ]

    def test_the_user_role_may_reach_every_fill_path(self):
        for method, path in self._PATHS:
            with self.subTest(method=method, path=path):
                self.assertTrue(
                    webauth.can_access(webauth.ROLE_USER, method, path))

    def test_the_downloader_role_may_reach_none_of_them(self):
        """A downloader is pinned to owned albums and never sees the wanted
        list, so a page whose whole purpose is adding to it is not theirs."""
        for method, path in self._PATHS:
            with self.subTest(method=method, path=path):
                self.assertFalse(
                    webauth.can_access(webauth.ROLE_DOWNLOADER, method, path))

    def test_the_sweep_is_a_post_only_door(self):
        """GET /ui/thin-artists renders the form; starting a run must not be
        reachable by a GET, or a prefetched link could launch one."""
        self.assertFalse(
            webauth.can_access(webauth.ROLE_USER, "POST",
                               "/ui/partials/thin-artists-status"))
        self.assertFalse(
            webauth.can_access(webauth.ROLE_USER, "POST",
                               "/ui/partials/thin-artists-preview"))


class FillDiscographiesCancelAllowlistTest(unittest.TestCase):
    """The stop button is useless to the role it exists for if the
    middleware denies it. Same default-deny trap as the four paths above,
    and equally invisible to an admin."""

    def test_the_user_role_may_stop_its_own_sweep(self):
        self.assertTrue(webauth.can_access(
            webauth.ROLE_USER, "POST", "/ui/thin-artists/cancel"))

    def test_the_downloader_role_may_not(self):
        self.assertFalse(webauth.can_access(
            webauth.ROLE_DOWNLOADER, "POST", "/ui/thin-artists/cancel"))

    def test_stopping_is_a_post_only_door(self):
        self.assertFalse(webauth.can_access(
            webauth.ROLE_USER, "GET", "/ui/thin-artists/cancel"))


if __name__ == "__main__":
    unittest.main()


class PlayerQueueAccessTest(unittest.TestCase):
    """One route for every player seed, so one allowlist entry. A downloader
    can already stream and download every owned album, so seeding a queue
    grants nothing new."""

    def test_a_downloader_may_seed_a_player_queue(self):
        self.assertTrue(
            can_access(ROLE_DOWNLOADER, "GET", "/ui/player/queue"))

    def test_a_user_may_seed_a_player_queue(self):
        self.assertTrue(can_access(ROLE_USER, "GET", "/ui/player/queue"))

    def test_an_unknown_role_may_not(self):
        self.assertFalse(can_access("nobody", "GET", "/ui/player/queue"))

    def test_it_is_read_only(self):
        self.assertFalse(
            can_access(ROLE_DOWNLOADER, "POST", "/ui/player/queue"))


class PlayerStateAccessTest(unittest.TestCase):
    """The per-user queue (spec 2026-09-24 §4). Every role that can play
    must be able to save, or the player 403s for exactly the users the
    admin never tests as -- the GET /ui/partials/search class of bug."""

    def test_every_playing_role_may_load_and_save(self):
        for role in (ROLE_DOWNLOADER, ROLE_USER):
            with self.subTest(role=role):
                self.assertTrue(can_access(role, "GET", "/ui/player/state"))
                self.assertTrue(can_access(role, "POST", "/ui/player/state"))
                self.assertTrue(
                    can_access(role, "POST", "/ui/player/position"))

    def test_the_position_route_is_write_only(self):
        self.assertFalse(
            can_access(ROLE_DOWNLOADER, "GET", "/ui/player/position"))

    def test_an_unknown_role_may_not(self):
        self.assertFalse(can_access("nobody", "GET", "/ui/player/state"))
        self.assertFalse(can_access("nobody", "POST", "/ui/player/state"))


class UserControlsReachTheirRoutesTest(unittest.TestCase):
    """Controls the templates show the "user" group, whose routes were
    missing from its allowlist -- every click was refused with a 403. Found
    by tests/test_role_partials.py ("Want popular") and by reading the
    importers' ambiguous-name results. None grants more than the group
    already has: "Want all missing" and "Add artist" are on its list."""

    GRANTED = (
        ("POST", "/ui/artists/7/wanted-popular"),       # Want popular
        ("POST", "/ui/imports/add-candidate"),          # one-click add
        ("POST", "/ui/imports/dismiss-candidate"),      # ...Hide
        # The poll the one-click add starts. Without it every Add would be
        # followed by a 403 every 2 s -- enough for CrowdSec's http-probing.
        ("GET", "/ui/partials/ambiguous-add-status"),
    )

    def test_the_user_group_may_use_them(self):
        for method, path in self.GRANTED:
            with self.subTest(path=path):
                self.assertTrue(can_access(ROLE_USER, method, path))

    def test_a_downloader_still_may_not(self):
        for method, path in self.GRANTED:
            with self.subTest(path=path):
                self.assertFalse(can_access(ROLE_DOWNLOADER, method, path))


class TopbarSearchAccessTest(unittest.TestCase):
    """A pre-existing gap, closed with the Tracks section.

    base.html renders the topbar search box for every role that has a nav,
    but /ui/partials/search was in neither non-admin allowlist — the box was
    on screen and 403'd for downloader and user. It exposes album and artist
    names both roles already reach through the Library, and now also
    playable tracks, which they can already stream.
    """

    def test_a_downloader_may_use_the_topbar_search(self):
        self.assertTrue(
            can_access(ROLE_DOWNLOADER, "GET", "/ui/partials/search"))

    def test_a_user_may_use_the_topbar_search(self):
        self.assertTrue(can_access(ROLE_USER, "GET", "/ui/partials/search"))

    def test_an_unknown_role_still_may_not(self):
        self.assertFalse(can_access("nobody", "GET", "/ui/partials/search"))


class StreamProbeMethodTest(unittest.TestCase):
    """The player probes a failed stream to tell 404 from 401.

    The allowlist is per (method, path) and lists only GET, so a HEAD
    probe is refused with a 403 that the player would report as "signed
    out". Admins bypass the allowlist, so that would have shown up only
    for downloader and user sessions — which is exactly the kind of bug
    that reaches production. player.js uses a one-byte ranged GET; this
    pins why.
    """

    def test_head_is_not_allowed_on_the_stream_route(self):
        self.assertFalse(
            can_access(ROLE_DOWNLOADER, "HEAD", "/ui/albums/1/stream"))
        self.assertFalse(
            can_access(ROLE_USER, "HEAD", "/ui/albums/1/stream"))

    def test_get_is_what_the_probe_must_use(self):
        self.assertTrue(
            can_access(ROLE_DOWNLOADER, "GET", "/ui/albums/1/stream"))
        self.assertTrue(
            can_access(ROLE_USER, "GET", "/ui/albums/1/stream"))

    def test_the_player_probes_with_a_ranged_get_not_a_head(self):
        js = Path("static", "player.js").read_text(encoding="utf-8")
        self.assertNotIn('method: "HEAD"', js)
        self.assertIn('"Range": "bytes=0-0"', js)


class PasswordResetRulesTest(unittest.TestCase):
    def test_valid_email(self):
        self.assertTrue(webauth.valid_email("a@b.co"))
        for bad in ("", "a@b", "a@@b.co", "a b@c.co", "a@b.co\n", "@b.co",
                    "a@.co", "a@b.", "a" * 250 + "@b.co",
                    # Address-list syntax: one stored value, several recipients.
                    "a,b@c.co", "a;b@c.co", "<a@b.co>", "a@b.co>"):
            with self.subTest(bad=bad):
                self.assertFalse(webauth.valid_email(bad))
        self.assertEqual(webauth.EMAIL_MAX_LEN, 254)

    def test_normalize_email(self):
        self.assertEqual(webauth.normalize_email(" Bob@X.COM "), "Bob@X.COM")
        self.assertIsNone(webauth.normalize_email("  "))

    def test_temp_password_expired(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 11, 9, tzinfo=timezone.utc)

        def user(days, flag=1):
            return {"must_change_password": flag,
                    "temp_password_set_at": (now - timedelta(days=days)).isoformat()}
        self.assertFalse(webauth.temp_password_expired(user(6), 7, now))
        self.assertTrue(webauth.temp_password_expired(user(8), 7, now))
        self.assertFalse(webauth.temp_password_expired(user(8, 0), 7, now))
        self.assertFalse(webauth.temp_password_expired(
            {"must_change_password": 1, "temp_password_set_at": None}, 7, now))

    def test_hash_reset_token(self):
        import hashlib
        self.assertEqual(webauth.hash_reset_token("x"),
                         hashlib.sha256(b"x").hexdigest())

    def test_must_change_allows(self):
        p = webauth.MUST_CHANGE_PATH
        self.assertEqual(p, "/ui/account/set-password")
        self.assertFalse(webauth.must_change_allows("GET", "/ui"))
        self.assertTrue(webauth.must_change_allows("GET", p))
        self.assertTrue(webauth.must_change_allows("POST", p))
        self.assertTrue(webauth.must_change_allows("POST", "/logout"))
        self.assertTrue(webauth.must_change_allows("GET", "/static/app.css"))
        self.assertTrue(webauth.must_change_allows("GET", "/forgot-password"))
        self.assertFalse(webauth.must_change_allows("POST", "/ui/account/email"))

    def test_reset_request_limiter(self):
        t = [0.0]
        lim = webauth.ResetRequestLimiter(
            global_max=2, window=10, clock=lambda: t[0])
        self.assertTrue(lim.allow())
        self.assertTrue(lim.allow())
        self.assertFalse(lim.allow())
        t[0] = 11.0
        self.assertTrue(lim.allow())

    def test_account_routes_open_to_non_admin_roles(self):
        routes = [("GET", "/ui/account"), ("POST", "/ui/account/email"),
                  ("POST", "/ui/account/password"),
                  ("GET", "/ui/account/set-password"),
                  ("POST", "/ui/account/set-password")]
        for role in ("downloader", "user"):
            for m, p in routes:
                with self.subTest(role=role, m=m, p=p):
                    self.assertTrue(webauth.can_access(role, m, p))

    def test_public_and_ui_paths(self):
        for p in ("/forgot-password", "/reset-password"):
            self.assertTrue(webauth.is_public(p))
            self.assertTrue(webauth.is_ui_path(p))
        self.assertTrue(webauth.is_ui_path("/ui/account"))
