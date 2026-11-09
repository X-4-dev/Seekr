"""Unit tests for settings.py — the editable-configuration catalog.

Covers the precedence chain (DB override > environment > built-in
default), reset semantics (deleting the row reverts), every validator's
accept/reject cases, and URL redaction. These are the guarantees the
settings page sells: a UI edit must actually win, and an invalid value
must never be written."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import settings
from db import Database


class _SettingsFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()


class CatalogTest(unittest.TestCase):
    def test_editable_keys_match_the_plan(self):
        self.assertEqual(
            sorted(settings.EDITABLE_NAMES),
            sorted([
                "SOURCE_PRIORITY", "TRACK_SOURCE_PRIORITY",
                "DURATION_SOURCE_PRIORITY", "MB_LOCAL_LANES",
                "USER_AGENT", "MB_USER_AGENT",
                "SEEKR_GENRE_MIN_SHARE", "SEEKR_GENRE_MIN_ALBUMS_FOR_AGG",
                "SEEKR_GENRE_MAX_PER_ARTIST", "RATE_LIMIT_PROFILE",
                "PROXY_IP_COUNT", "PROXY_VERIFY_LANES",
                "PROXY_VERIFY_ECHO_URL", "MAX_WORKERS",
                "DEEZER_DIRECT", "DEEZER_DIRECT_LANES",
                "RATE_FLOOR_DEEZER", "RATE_FLOOR_DEEZER_DIRECT",
                "RATE_FLOOR_DISCOGS",
                "RATE_FLOOR_MUSICBRAINZ", "RATE_FLOOR_MUSICBRAINZ_LOCAL",
                "RATE_FLOOR_LASTFM", "RATE_FLOOR_LISTENBRAINZ",
                "HTTP_CONNECT_TIMEOUT", "HTTP_READ_TIMEOUT",
                "SEEKR_BIO_SOURCE", "SEEKR_META_REFRESH_DAYS",
                "SEEKR_ART_CACHE", "SEEKR_MUSIC_ROOT",
                "SEEKR_DEDUPE_ALBUMS", "SEEKR_DEDUPE_ACROSS_SAME_NAMED",
                "SEEKR_PROVE_IDENTITY", "SEEKR_B2_REPORT_NAME_ORIGIN",
                "SEEKR_POPULAR_TRACKS_DEFAULT",
                "SEEKR_BUILD_SIMILAR_GRAPH", "SEEKR_SIMILAR_TTL_DAYS",
                "SEEKR_SIMILAR_COUNT",
                "SEEKR_DOWNLOAD_LOG_RETENTION_DAYS", "SOULARR_URL",
                "SEEKR_COLLECTION_MODE", "SEEKR_COLLECTION_URL",
                "SEEKR_NTFY_URL", "SEEKR_ALERT_ON_WORKER_DOWN",
                "SEEKR_CHECKIN_HOST_ALLOWLIST",
                "SEEKR_EXPIRE_STALE_CHECKINS",
            ]),
        )

    def test_sensitive_keys_are_never_editable(self):
        for section in settings.SECTIONS:
            for s in section["vars"]:
                if s.sensitive:
                    self.assertFalse(
                        s.editable, f"{s.name} is sensitive yet editable",
                    )

    def test_mail_keys_are_env_only(self):
        names = ("SEEKR_SMTP_HOST", "SEEKR_SMTP_PORT", "SEEKR_SMTP_SECURITY",
                 "SEEKR_SMTP_USERNAME", "SEEKR_SMTP_PASSWORD",
                 "SEEKR_SMTP_FROM", "SEEKR_BASE_URL",
                 "SEEKR_TEMP_PASSWORD_DAYS")
        for name in names:
            self.assertFalse(settings.get(name).editable, name)
            self.assertNotIn(name, settings.EDITABLE_NAMES)
        pw = settings.get("SEEKR_SMTP_PASSWORD")
        self.assertEqual(pw.kind, settings.KIND_SECRET)
        self.assertTrue(pw.sensitive)
        self.assertEqual(settings.get("SEEKR_BASE_URL").kind, settings.KIND_URL)
        self.assertIn("public", settings.get("SEEKR_BASE_URL").desc.lower())

    def test_live_keys_are_not_restart_flagged(self):
        for name in (
            "SEEKR_GENRE_MIN_SHARE", "SEEKR_GENRE_MIN_ALBUMS_FOR_AGG",
            "SEEKR_GENRE_MAX_PER_ARTIST", "MAX_WORKERS",
            "SEEKR_BIO_SOURCE", "SEEKR_META_REFRESH_DAYS",
            "SEEKR_ART_CACHE", "SEEKR_MUSIC_ROOT",
        ):
            self.assertFalse(settings.get(name).restart_required, name)

    def test_art_cache_dir_is_display_only(self):
        # The cache directory is structural (read at first use, ties to the
        # /data mount) — listed for visibility, never editable from the UI.
        self.assertFalse(settings.get("SEEKR_ART_CACHE_DIR").editable)

    def test_bio_source_validation(self):
        self.assertEqual(settings.validate("SEEKR_BIO_SOURCE", "Lastfm"), "lastfm")
        with self.assertRaises(ValueError):
            settings.validate("SEEKR_BIO_SOURCE", "wikipedia")

    def test_meta_refresh_days_validation(self):
        self.assertEqual(settings.validate("SEEKR_META_REFRESH_DAYS", "14"), "14")
        with self.assertRaises(ValueError):
            settings.validate("SEEKR_META_REFRESH_DAYS", "0")  # min 1

    def test_popular_tracks_default_validation_and_default(self):
        # Read per-operation (resolve_typed), so no restart flag; DB writes
        # are validated to 1–100.
        self.assertFalse(
            settings.get("SEEKR_POPULAR_TRACKS_DEFAULT").restart_required,
        )
        self.assertEqual(
            settings.validate("SEEKR_POPULAR_TRACKS_DEFAULT", "25"), "25",
        )
        for bad in ("0", "101"):
            with self.assertRaises(ValueError):
                settings.validate("SEEKR_POPULAR_TRACKS_DEFAULT", bad)


class ProveIdentityDefaultTest(_SettingsFixture):
    """The A5 identity gate is ON by default, and that is a decision.

    It shipped off — deliberately, so the change could land dark while B2's
    diff was taken both ways — and was turned on by default for v2, which is
    the release whose point is that a cross-reference id is proved rather than
    guessed. A fresh install with this off still has §1's defect: a name
    search decides identity and one artist's discography lands under a
    same-named artist's row.

    Pinned here because the default is one character and nothing else would
    notice it moving back. Asserted at BOTH levels on purpose: the catalog
    entry is what the settings page renders, and `resolve_typed` is what the
    add path actually consults — they have drifted apart before.
    """

    def test_the_catalog_default_is_on(self):
        gate = settings.get("SEEKR_PROVE_IDENTITY")
        self.assertEqual(gate.default, "1")
        # The label the settings page shows for an unset value has to agree
        # with the value resolution actually falls back to, or the page tells
        # the operator the opposite of what the server is doing.
        self.assertEqual(gate.default_label, "on")

    def test_it_resolves_on_with_no_override(self):
        self.assertTrue(
            settings.resolve_typed(self.db, "SEEKR_PROVE_IDENTITY"))

    def test_an_operator_can_still_turn_it_off(self):
        # The escape hatch has to keep working: it is what the name-resolution
        # path in test_sync.py and test_guard_layers.py is pinned to, and what
        # an operator falls back to if the gate refuses too much of their
        # library.
        self.db.set_setting("config.SEEKR_PROVE_IDENTITY", "0")
        self.assertFalse(
            settings.resolve_typed(self.db, "SEEKR_PROVE_IDENTITY"))

    def test_it_applies_live(self):
        # No restart flag: the add path reads it per operation, so an operator
        # who turns it off to get an artist in does not have to bounce the
        # container to do it.
        self.assertFalse(
            settings.get("SEEKR_PROVE_IDENTITY").restart_required)


class PrecedenceTest(_SettingsFixture):
    def test_db_override_beats_env(self):
        self.db.set_setting("config.PROXY_IP_COUNT", "7")
        with patch.dict(os.environ, {"PROXY_IP_COUNT": "2"}):
            value, source = settings.resolve(self.db, "PROXY_IP_COUNT")
        self.assertEqual((value, source), ("7", "custom"))

    def test_env_beats_default(self):
        with patch.dict(os.environ, {"PROXY_IP_COUNT": "2"}):
            value, source = settings.resolve(self.db, "PROXY_IP_COUNT")
            effective = settings.resolve_effective(self.db, "PROXY_IP_COUNT")
        self.assertEqual((value, source), ("2", "env"))
        self.assertEqual(effective, "2")

    def test_default_when_nothing_set(self):
        with patch.dict(os.environ, {"PROXY_IP_COUNT": ""}):
            value, source = settings.resolve(self.db, "PROXY_IP_COUNT")
            effective = settings.resolve_effective(self.db, "PROXY_IP_COUNT")
        self.assertEqual((value, source), (None, ""))
        self.assertEqual(effective, "1")

    def test_file_value_is_display_only(self):
        with patch.dict(os.environ, {"USER_AGENT": ""}):
            value, source = settings.resolve(
                self.db, "USER_AGENT", {"USER_AGENT": "from-file/1.0"},
            )
            effective = settings.resolve_effective(self.db, "USER_AGENT")
        self.assertEqual((value, source), ("from-file/1.0", "file"))
        # The effective chain never reads the file.
        self.assertEqual(effective, settings.get("USER_AGENT").default)

    def test_reset_reverts_to_env(self):
        self.db.set_setting("config.PROXY_IP_COUNT", "7")
        self.db.delete_setting("config.PROXY_IP_COUNT")
        with patch.dict(os.environ, {"PROXY_IP_COUNT": "2"}):
            value, source = settings.resolve(self.db, "PROXY_IP_COUNT")
        self.assertEqual((value, source), ("2", "env"))

    def test_sensitive_key_ignores_smuggled_db_row(self):
        # A row written behind the API's back must not take effect: secrets
        # are env-only by construction.
        self.db.set_setting("config.DISCOGS_TOKEN", "evil")
        with patch.dict(os.environ, {"DISCOGS_TOKEN": "real"}):
            value, source = settings.resolve(self.db, "DISCOGS_TOKEN")
        self.assertEqual((value, source), ("real", "env"))

    def test_resolve_overrides_returns_only_stored_keys(self):
        self.db.set_setting("config.PROXY_IP_COUNT", "7")
        self.db.set_setting("config.DISCOGS_TOKEN", "evil")  # non-editable
        self.assertEqual(
            settings.resolve_overrides(self.db), {"PROXY_IP_COUNT": "7"},
        )

    def test_resolve_typed_falls_back_on_junk_env(self):
        with patch.dict(os.environ, {"SEEKR_GENRE_MAX_PER_ARTIST": "lots"}):
            self.assertEqual(
                settings.resolve_typed(self.db, "SEEKR_GENRE_MAX_PER_ARTIST"),
                5,
            )

    def test_boot_snapshot_covers_restart_keys_only(self):
        snap = settings.boot_snapshot(self.db)
        self.assertEqual(sorted(snap), sorted(settings.RESTART_NAMES))
        self.assertNotIn("MAX_WORKERS", snap)  # live key

    def test_values_differ_compares_typed(self):
        self.assertFalse(settings.values_differ("HTTP_READ_TIMEOUT", "30", "30.0"))
        self.assertTrue(settings.values_differ("HTTP_READ_TIMEOUT", "30", "31"))
        self.assertFalse(settings.values_differ("PROXY_VERIFY_LANES", "on", "1"))


class ValidateTest(unittest.TestCase):
    def _ok(self, name, raw, expected):
        self.assertEqual(settings.validate(name, raw), expected)

    def _bad(self, name, raw):
        with self.assertRaises(ValueError, msg=f"{name}={raw!r}"):
            settings.validate(name, raw)

    def test_source_priority(self):
        self._ok("SOURCE_PRIORITY", "deezer, Discogs", "deezer,discogs")
        self._ok(
            "SOURCE_PRIORITY", "musicbrainz,deezer,discogs",
            "musicbrainz,deezer,discogs",
        )
        self._bad("SOURCE_PRIORITY", "deezer,deezer")        # dup
        self._bad("SOURCE_PRIORITY", "spotify")              # unknown
        self._bad("SOURCE_PRIORITY", ",,")                   # empty tokens

    def test_user_agents_must_be_non_empty(self):
        self._ok("USER_AGENT", " my-agent/1.0 ", "my-agent/1.0")
        self._bad("USER_AGENT", "   ")
        self._ok("MB_USER_AGENT", "app/1 ( a@b.c )", "app/1 ( a@b.c )")

    def test_genre_min_share(self):
        self._ok("SEEKR_GENRE_MIN_SHARE", "0.45", "0.45")
        self._ok("SEEKR_GENRE_MIN_SHARE", "0", "0.0")
        self._ok("SEEKR_GENRE_MIN_SHARE", "1", "1.0")
        self._bad("SEEKR_GENRE_MIN_SHARE", "1.1")
        self._bad("SEEKR_GENRE_MIN_SHARE", "-0.1")
        self._bad("SEEKR_GENRE_MIN_SHARE", "third")
        self._bad("SEEKR_GENRE_MIN_SHARE", "nan")

    def test_genre_min_albums(self):
        self._ok("SEEKR_GENRE_MIN_ALBUMS_FOR_AGG", "0", "0")
        self._ok("SEEKR_GENRE_MIN_ALBUMS_FOR_AGG", "3", "3")
        self._bad("SEEKR_GENRE_MIN_ALBUMS_FOR_AGG", "-1")
        self._bad("SEEKR_GENRE_MIN_ALBUMS_FOR_AGG", "2.5")

    def test_genre_max_per_artist(self):
        self._ok("SEEKR_GENRE_MAX_PER_ARTIST", "1", "1")
        self._bad("SEEKR_GENRE_MAX_PER_ARTIST", "0")

    def test_rate_limit_profile(self):
        self._ok("RATE_LIMIT_PROFILE", "Proxy", "proxy")
        self._ok("RATE_LIMIT_PROFILE", "default", "default")
        self._bad("RATE_LIMIT_PROFILE", "turbo")

    def test_proxy_ip_count(self):
        self._ok("PROXY_IP_COUNT", "6", "6")
        self._bad("PROXY_IP_COUNT", "0")
        self._bad("PROXY_IP_COUNT", "six")

    def test_proxy_verify_lanes_bool(self):
        for raw in ("1", "true", "YES", "on"):
            self._ok("PROXY_VERIFY_LANES", raw, "1")
        for raw in ("0", "false", "No", "off"):
            self._ok("PROXY_VERIFY_LANES", raw, "0")
        self._bad("PROXY_VERIFY_LANES", "maybe")

    def test_echo_url(self):
        self._ok(
            "PROXY_VERIFY_ECHO_URL", "https://api.ipify.org?format=json",
            "https://api.ipify.org?format=json",
        )
        self._bad("PROXY_VERIFY_ECHO_URL", "ftp://host")
        self._bad("PROXY_VERIFY_ECHO_URL", "not a url")

    def test_max_workers(self):
        self._ok("MAX_WORKERS", "1", "1")
        self._ok("MAX_WORKERS", str(settings.MAX_PARALLEL_ARTISTS),
                 str(settings.MAX_PARALLEL_ARTISTS))
        self._bad("MAX_WORKERS", "0")
        self._bad("MAX_WORKERS", str(settings.MAX_PARALLEL_ARTISTS + 1))

    def test_http_timeouts_strictly_positive(self):
        self._ok("HTTP_CONNECT_TIMEOUT", "2.5", "2.5")
        self._bad("HTTP_CONNECT_TIMEOUT", "0")
        self._bad("HTTP_READ_TIMEOUT", "-1")
        self._bad("HTTP_READ_TIMEOUT", "inf")

    def test_blank_is_rejected(self):
        # Blank means "reset" and is handled by the caller, never stored.
        self._bad("USER_AGENT", "")
        self._bad("PROXY_IP_COUNT", None)

    def test_non_editable_key_is_rejected(self):
        self._bad("DISCOGS_TOKEN", "tok")
        self._bad("NO_SUCH_KEY", "x")


class SoularrSettingsTest(_SettingsFixture):
    """The downloader-control settings: SOULARR_URL is an editable URL that
    round-trips through the DB override; SOULARR_API_KEY is an env-only
    secret that never consults the DB (so a smuggled row can't take effect)."""

    def test_url_round_trips_db_override(self):
        self.db.set_setting("config.SOULARR_URL", "http://100.64.0.5:8265")
        self.assertEqual(
            settings.resolve_effective(self.db, "SOULARR_URL"),
            "http://100.64.0.5:8265",
        )
        value, source = settings.resolve(self.db, "SOULARR_URL")
        self.assertEqual((value, source), ("http://100.64.0.5:8265", "custom"))

    def test_url_validation(self):
        self.assertEqual(
            settings.validate("SOULARR_URL", "http://host:8265"),
            "http://host:8265",
        )
        with self.assertRaises(ValueError):
            settings.validate("SOULARR_URL", "not a url")
        with self.assertRaises(ValueError):
            settings.validate("SOULARR_URL", "ftp://host")

    def test_url_unset_resolves_none(self):
        with patch.dict(os.environ, {"SOULARR_URL": ""}):
            self.assertIsNone(settings.resolve_effective(self.db, "SOULARR_URL"))

    def test_api_key_is_sensitive_and_env_only(self):
        s = settings.get("SOULARR_API_KEY")
        self.assertTrue(s.sensitive)
        self.assertFalse(s.editable)
        # A smuggled DB row is ignored; only the env value resolves.
        self.db.set_setting("config.SOULARR_API_KEY", "from-db")
        with patch.dict(os.environ, {"SOULARR_API_KEY": "from-env"}):
            self.assertEqual(
                settings.resolve_effective(self.db, "SOULARR_API_KEY"),
                "from-env",
            )


class RedactUrlTest(unittest.TestCase):
    def test_password_masked_user_kept(self):
        self.assertEqual(
            settings.redact_url("http://user:pw@host:3128"),
            "http://user:••••@host:3128",
        )

    def test_no_credentials_untouched(self):
        self.assertEqual(
            settings.redact_url("http://host:3128"), "http://host:3128",
        )

    def test_user_only_untouched(self):
        self.assertEqual(
            settings.redact_url("socks5://user@host"), "socks5://user@host",
        )

    def test_later_at_or_double_slash_cannot_expose_the_password(self):
        # Splitting on the LAST '@' used to skip past the credential here.
        for url, want in (
            ("http://u:secret@proxy:8080/a?next=http://b@c",
             "http://u:••••@proxy:8080/a?next=http://b@c"),
            ("http://u:secret@proxy:8080//x@y",
             "http://u:••••@proxy:8080//x@y"),
        ):
            self.assertEqual(settings.redact_url(url), want)

    def test_password_containing_at_is_masked_whole(self):
        self.assertEqual(
            settings.redact_url("http://u:p@ss@proxy:8080"),
            "http://u:••••@proxy:8080")

    def test_at_in_query_without_credentials_untouched(self):
        url = "http://proxy:8080/?who=me@example"
        self.assertEqual(settings.redact_url(url), url)

    def test_empty_or_at_bearing_username_still_masks_the_password(self):
        for url, want in (
                ("http://:secret@proxy:3128", "http://:••••@proxy:3128"),
                ("http://me@corp.com:secret@proxy:3128",
                 "http://me@corp.com:••••@proxy:3128")):
            with self.subTest(url=url):
                self.assertEqual(settings.redact_url(url), want)

    def test_url_inside_an_exception_message(self):
        msg = ("ProxyError: Unable to connect to proxy "
               "'http://u:secret@10.0.0.1:3128' (retries exhausted)")
        self.assertNotIn("secret", settings.redact_url(msg))
        self.assertIn("http://u:••••@10.0.0.1:3128", settings.redact_url(msg))




class EnvExampleContractTest(unittest.TestCase):
    """settings.py's catalog claims to mirror env.example. Nothing enforced
    that, and it drifted: SEEKR_PROVE_IDENTITY and
    SEEKR_DEDUPE_ACROSS_SAME_NAMED shipped in the catalog (and so on the
    settings page) while env.example never mentioned them, so an operator
    reading the documented file could not discover them at all.

    env.example is host-side documentation and is NOT in the Docker image,
    which is exactly why the catalog is hardcoded rather than parsed from it --
    and exactly why the two can drift silently."""

    _ASSIGN = re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]{2,})\s*=", re.M)

    #: Read straight from os.environ at import time (main.py:_env_flag) rather
    #: than through the catalog, deliberately: a DB override for these would be
    #: a security hole -- SEEKR_ALLOW_OPEN_API is what stands between a keyless
    #: deployment and an open API. SEEKR_PUBLIC_PORT likewise: serve.py binds
    #: it before any DB exists, and a DB override that moved it would move the
    #: downloader-only restriction off the port the internet reaches.
    BOOT_ONLY = {"SEEKR_ALLOW_OPEN_API", "SEEKR_ENABLE_DOCS",
                 "SEEKR_SESSION_MAX_AGE", "SEEKR_PUBLIC_PORT"}

    #: Read by seekr-diag (diagnostics/), not by the server: a thresholds knob
    #: for an operator's check run, with nothing for the settings page to apply.
    DIAG_ONLY = {"SEEKR_DIAG_WANTED_STALE_DAYS"}

    @classmethod
    def _env_names(cls):
        path = Path(__file__).resolve().parent.parent / "env.example"
        return set(cls._ASSIGN.findall(path.read_text(encoding="utf-8")))

    def test_every_catalog_entry_is_documented(self):
        catalog = {s.name for sec in settings.SECTIONS for s in sec["vars"]}
        missing = sorted(catalog - self._env_names())
        self.assertEqual(
            missing, [],
            f"in settings.SECTIONS but absent from env.example: {missing}. "
            f"Add them there, with the default and whether they apply live.")

    def test_env_example_has_no_undocumented_extras(self):
        catalog = {s.name for sec in settings.SECTIONS for s in sec["vars"]}
        extra = sorted(self._env_names() - catalog - self.BOOT_ONLY - self.DIAG_ONLY)
        self.assertEqual(
            extra, [],
            f"in env.example but in no catalog section: {extra}. Either add a "
            f"Setting for it or, if it is read at boot from os.environ, list "
            f"it in BOOT_ONLY with the reason.")


if __name__ == "__main__":
    unittest.main()
