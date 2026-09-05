"""Provider contract tests for diagnose_resolution's data layer.

SqliteProvider (direct DB, server image / host checkout) and ApiProvider
(Seekr HTTP API, collection agent) must expose identical lookup surfaces
from equivalent data — same indexes, same album rows, same tag-id
resolution — so a resolution run classifies folders the same way no matter
which side of the tailnet it runs on. The ApiProvider is tested against a
stdlib stub HTTP server, which also asserts the X-API-Key header.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import migrations
import diagnostics.diagnose_resolution as dr

NOW = datetime.now(timezone.utc).isoformat()

ARTISTS = [
    {"id": 1, "name": "Vini Vici", "mb_id": "974781ac-0f7d-4922-a537-ac1f611ea247",
     "discogs_id": 7, "deezer_id": None},
    {"id": 2, "name": "McCoy Tyner", "mb_id": None,
     "discogs_id": None, "deezer_id": 5119},
]

ALBUMS = {
    1: [{"title": "Future Classics", "year": 2015, "owned": 1,
         "mb_release_group_id": "rg-fc"}],
    2: [{"title": "The Real McCoy", "year": 1967, "owned": 0,
         "mb_release_group_id": None}],
}


def _make_sqlite_fixture(tmpdir) -> str:
    path = os.path.join(tmpdir, "seekr.db")
    conn = sqlite3.connect(path)
    # See test_diag_db_checks: WAL + no durability turns a ~1.8s fixture build
    # into ~0.10s. Nothing here outlives the temp directory.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=OFF")
    migrations.run(conn)
    for a in ARTISTS:
        conn.execute(
            "INSERT INTO artists (id, source, source_artist_id, name, "
            "normalized_name, mb_id, discogs_id, deezer_id, added_at) "
            "VALUES (?, 'discogs', ?, ?, ?, ?, ?, ?, ?)",
            (a["id"], f"src-{a['id']}", a["name"], a["name"].lower(),
             a["mb_id"], a["discogs_id"], a["deezer_id"], NOW))
        for al in ALBUMS[a["id"]]:
            conn.execute(
                "INSERT INTO albums (artist_id, title, normalized_title, "
                "year, owned, release_type, source, source_priority, "
                "mb_release_group_id, added_at) "
                "VALUES (?, ?, ?, ?, ?, 'Album', 'discogs', 1, ?, ?)",
                (a["id"], al["title"], al["title"].lower(), al["year"],
                 al["owned"], al["mb_release_group_id"], NOW))
    conn.commit()
    conn.close()
    return path


class _StubHandler(BaseHTTPRequestHandler):
    server_version = "SeekrStub/1"
    seen_headers: list[dict] = []

    def do_GET(self):
        _StubHandler.seen_headers.append(dict(self.headers))
        if self.path.startswith("/artists/") and self.path.endswith("/albums"):
            artist_id = int(self.path.split("/")[2])
            body = json.dumps(ALBUMS.get(artist_id, []))
        elif self.path.startswith("/artists"):
            body = json.dumps(ARTISTS)
        else:
            self.send_response(404)
            self.end_headers()
            return
        payload = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class ProviderContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = _make_sqlite_fixture(cls.tmp.name)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        # shutdown() only stops serve_forever; without this the listening
        # socket stays bound for the rest of the session. Confirmed on a full
        # run: the port was still in LISTEN while test_web_routes ran.
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def providers(self):
        sqlite_p = dr.SqliteProvider(self.db_path)
        self.addCleanup(sqlite_p.close)
        api_p = dr.ApiProvider(self.base_url, api_key="sekrit")
        return sqlite_p, api_p

    def test_indexes_agree(self):
        sqlite_p, api_p = self.providers()
        for provider in (sqlite_p, api_p):
            self.assertEqual(set(provider.artist), {1, 2})
            self.assertEqual(
                provider.by_mb["974781ac-0f7d-4922-a537-ac1f611ea247"]["id"],
                1)
            self.assertEqual(provider.by_discogs[7]["id"], 1)
            self.assertEqual(provider.by_deezer[5119]["id"], 2)
            self.assertIn(dr.artist_lookup_key("Vini Vici"),
                          provider.by_name)

    def test_albums_agree(self):
        sqlite_p, api_p = self.providers()
        self.assertEqual(sqlite_p.albums(1), api_p.albums(1))
        self.assertEqual(sqlite_p.albums(2), api_p.albums(2))

    def test_rows_for_tag_ids_agree(self):
        sqlite_p, api_p = self.providers()
        for tag_ids, credit in (
            (["974781ac-0f7d-4922-a537-ac1f611ea247"], "whatever"),
            (["7"], "Armin van Buuren, Vini Vici"),
            (["5119"], "Armin van Buuren, Vini Vici"),  # collision: rejected
        ):
            self.assertEqual(
                [r["id"] for r in sqlite_p.rows_for_tag_ids(tag_ids, credit)],
                [r["id"] for r in api_p.rows_for_tag_ids(tag_ids, credit)],
                f"{tag_ids} / {credit}")

    def test_api_provider_sends_api_key_header(self):
        _StubHandler.seen_headers = []
        dr.ApiProvider(self.base_url, api_key="sekrit")
        self.assertTrue(_StubHandler.seen_headers)
        for headers in _StubHandler.seen_headers:
            self.assertEqual(headers.get("X-Api-Key"), "sekrit")


class ProviderSelectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_db_file_present_selects_sqlite(self):
        db_path = _make_sqlite_fixture(self.tmp.name)
        provider = dr.select_provider(
            via=None, db_path=db_path, api_url=None, api_key="")
        self.addCleanup(provider.close)
        self.assertIsInstance(provider, dr.SqliteProvider)

    def test_no_db_but_api_url_selects_api(self):
        provider_cls = dr.provider_class_for(
            via=None, db_path=os.path.join(self.tmp.name, "absent.db"),
            api_url="http://server:8000")
        self.assertIs(provider_cls, dr.ApiProvider)

    def test_via_overrides_autoselection(self):
        db_path = _make_sqlite_fixture(self.tmp.name)
        provider_cls = dr.provider_class_for(
            via="api", db_path=db_path, api_url="http://server:8000")
        self.assertIs(provider_cls, dr.ApiProvider)

    def test_neither_available_raises(self):
        with self.assertRaises(dr.ProviderUnavailable):
            dr.provider_class_for(
                via=None, db_path=os.path.join(self.tmp.name, "absent.db"),
                api_url=None)


if __name__ == "__main__":
    unittest.main()
