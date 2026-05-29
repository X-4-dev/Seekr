"""Tests for the pure helpers in web.py — the album sort/filter logic and
the CSRF / config predicates. The Jinja-rendering route handlers need a
full Request + template stack and are out of scope here; this covers the
decision logic those routes delegate to."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import web
from db import Database


class PrepareAlbumsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            self._rec("Beta", 2001, "Album"),
            self._rec("Alpha", 2000, "EP"),
            self._rec("NoYear", None, "Album"),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        # Own one so the owned/missing filters have something to split on.
        owned_id = next(r["id"] for r in rows if r["title"] == "Beta")
        self.db.set_owned(owned_id, True)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    @staticmethod
    def _rec(title, year, rtype):
        return {
            "title": title, "year": year, "thumb": None, "release_type": rtype,
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }

    def _titles(self, **kw):
        params = dict(sort="year", direction="asc", owned="all")
        params.update(kw)
        albums, *_ = web._prepare_albums(self.db, self.aid, **params)
        return [a["title"] for a in albums]

    def test_year_sort_puts_null_year_last(self):
        self.assertEqual(self._titles(sort="year"), ["Alpha", "Beta", "NoYear"])

    def test_title_sort(self):
        self.assertEqual(
            self._titles(sort="title"), ["Alpha", "Beta", "NoYear"],
        )

    def test_descending_direction(self):
        self.assertEqual(
            self._titles(sort="title", direction="desc"),
            ["NoYear", "Beta", "Alpha"],
        )

    def test_owned_filter(self):
        self.assertEqual(self._titles(owned="owned"), ["Beta"])

    def test_missing_filter(self):
        self.assertEqual(set(self._titles(owned="missing")), {"Alpha", "NoYear"})

    def test_invalid_params_normalised(self):
        albums, sort, direction, owned = web._prepare_albums(
            self.db, self.aid, sort="bogus", direction="sideways", owned="weird",
        )
        self.assertEqual((sort, direction, owned), ("year", "asc", "all"))


class CsrfHelperTest(unittest.TestCase):
    @staticmethod
    def _req(session=None, headers=None):
        return SimpleNamespace(
            session=session or {},
            headers=headers or {},
        )

    def test_value_ok_matches_session_token(self):
        req = self._req(session={"csrf": "tok"})
        self.assertTrue(web._csrf_value_ok(req, "tok"))

    def test_value_rejects_mismatch(self):
        req = self._req(session={"csrf": "tok"})
        self.assertFalse(web._csrf_value_ok(req, "other"))

    def test_value_rejects_when_no_session_token(self):
        req = self._req(session={})
        self.assertFalse(web._csrf_value_ok(req, "anything"))

    def test_header_ok_reads_header(self):
        req = self._req(session={"csrf": "tok"}, headers={"X-CSRF-Token": "tok"})
        self.assertTrue(web._csrf_header_ok(req))

    def test_ctx_includes_csrf(self):
        req = self._req(session={"csrf": "tok"})
        ctx = web._ctx(req, extra="value")
        self.assertEqual(ctx["csrf"], "tok")
        self.assertEqual(ctx["extra"], "value")


class ConfigPredicateTest(unittest.TestCase):
    def test_ui_enabled_tracks_password(self):
        with patch.object(web, "SEEKR_UI_PASSWORD", ""):
            self.assertFalse(web._ui_enabled())
        with patch.object(web, "SEEKR_UI_PASSWORD", "secret"):
            self.assertTrue(web._ui_enabled())

    def test_spotify_configured_requires_both(self):
        with patch.object(web, "SPOTIFY_CLIENT_ID", "id"), \
             patch.object(web, "SPOTIFY_CLIENT_SECRET", ""):
            self.assertFalse(web._spotify_configured())
        with patch.object(web, "SPOTIFY_CLIENT_ID", "id"), \
             patch.object(web, "SPOTIFY_CLIENT_SECRET", "secret"):
            self.assertTrue(web._spotify_configured())

    def test_redirect_uri_built_from_public_url(self):
        with patch.object(web, "SEEKR_PUBLIC_URL", "https://seekr.example"):
            self.assertEqual(
                web._spotify_redirect_uri(),
                "https://seekr.example/ui/settings/spotify/callback",
            )


if __name__ == "__main__":
    unittest.main()
