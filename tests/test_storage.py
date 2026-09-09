"""Tests for the storage backends' remote path: RemoteStorage builds listings
from the DB manifest and streams bytes from the collection agent (Range
headers, error -> OSError), and get_storage selects the backend by the pinned
mode. LocalStorage is exercised end-to-end by the web route tests."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collectioninv
import storage
from db import Database


class _FakeResponse:
    def __init__(self, status_code=200, chunks=(b"data",)):
        self.status_code = status_code
        self._chunks = chunks
        self.closed = False

    def iter_content(self, _n):
        for c in self._chunks:
            yield c

    def close(self):
        self.closed = True


class _FakeSession:
    """Records the last GET and returns queued responses (or raises)."""

    def __init__(self):
        self.calls = []
        self.next_response = _FakeResponse()
        self.raise_exc = None

    def get(self, url, params=None, headers=None, stream=False, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers,
                           "stream": stream})
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.next_response


class _DBBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Portishead")
        self.db.upsert_albums(self.aid, [{
            "title": "Dummy", "year": 1994, "thumb": None,
            "release_type": "Album", "source": "discogs", "source_priority": 0,
            "discogs_master_id": 1, "mb_release_group_id": None,
            "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]
        self.db.set_owned(self.album_id, True, path="Portishead/Dummy (1994)")
        self.db.set_album_files_bulk([(self.album_id, [
            ("01 track.flac", 2000, 1.0),
            ("CD1/02.flac", 3000, 2.0),
            ("cover.jpg", 10, 3.0),
        ])])

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _album(self):
        return self.db.get_album(self.album_id)


class RemoteListingTest(_DBBase):
    def test_list_album_from_manifest(self):
        rs = storage.RemoteStorage(self.db, "http://agent:8266", "k")
        members = rs.list_album(self._album())
        # arcname prefixed with the album dir name; relpath root-relative;
        # sizes from the manifest; sorted by within-album relpath.
        self.assertEqual(
            [(m.arcname, m.relpath, m.size) for m in members],
            [
                ("Dummy (1994)/01 track.flac",
                 "Portishead/Dummy (1994)/01 track.flac", 2000),
                ("Dummy (1994)/CD1/02.flac",
                 "Portishead/Dummy (1994)/CD1/02.flac", 3000),
                ("Dummy (1994)/cover.jpg",
                 "Portishead/Dummy (1994)/cover.jpg", 10),
            ],
        )

    def test_list_album_unowned_is_empty(self):
        self.db.set_owned(self.album_id, False)
        rs = storage.RemoteStorage(self.db, "http://agent:8266", "k")
        self.assertEqual(rs.list_album(self._album()), [])

    def test_list_artist_prefixes_full_path_and_dedups(self):
        rs = storage.RemoteStorage(self.db, "http://agent:8266", "k")
        members, count = rs.list_artist(self.db.get_albums_for_artist(self.aid))
        self.assertEqual(count, 1)
        # Discography arcnames carry the artist folder (full stored path).
        self.assertEqual(members[0].arcname,
                         "Portishead/Dummy (1994)/01 track.flac")


class RemoteOpenTest(_DBBase):
    def _remote(self):
        rs = storage.RemoteStorage(self.db, "http://agent:8266", "secret")
        self.fake = _FakeSession()
        rs._session = self.fake
        return rs

    def test_open_sends_range_and_key_and_streams(self):
        rs = self._remote()
        self.fake.next_response = _FakeResponse(206, (b"AB", b"CD"))
        out = b"".join(rs.open("Portishead/Dummy (1994)/01 track.flac", 5, 4))
        self.assertEqual(out, b"ABCD")
        call = self.fake.calls[-1]
        self.assertEqual(call["url"], "http://agent:8266/read")
        self.assertEqual(call["params"],
                         {"path": "Portishead/Dummy (1994)/01 track.flac"})
        self.assertEqual(call["headers"]["Range"], "bytes=5-8")
        self.assertEqual(call["headers"]["X-API-Key"], "secret")
        self.assertTrue(call["stream"])
        self.assertTrue(self.fake.next_response.closed)

    def test_open_whole_file_range_is_zero_based(self):
        rs = self._remote()
        list(rs.open("a/b.flac", 0, 10))
        self.assertEqual(self.fake.calls[-1]["headers"]["Range"], "bytes=0-9")

    def test_open_zero_length_yields_nothing_without_a_request(self):
        # A zero-size manifest entry needs no bytes; a request would carry the
        # malformed "bytes=0--1" and stream the whole file against a declared
        # Content-Length of 0.
        rs = self._remote()
        self.assertEqual(b"".join(rs.open("a/b.flac", 0, 0)), b"")
        self.assertEqual(self.fake.calls, [])

    def test_open_offset_only_open_ended_range(self):
        rs = self._remote()
        list(rs.open("a/b.flac", 7, None))
        self.assertEqual(self.fake.calls[-1]["headers"]["Range"], "bytes=7-")

    def test_open_bad_status_raises_oserror(self):
        rs = self._remote()
        self.fake.next_response = _FakeResponse(404)
        with self.assertRaises(OSError):
            rs.open("missing.flac", 0, 5)
        self.assertTrue(self.fake.next_response.closed)

    def test_open_connection_error_raises_scrubbed_oserror(self):
        import requests
        rs = self._remote()
        self.fake.raise_exc = requests.ConnectionError(
            "HTTPConnectionPool(host='agent', port=8266): boom")
        with self.assertRaises(OSError) as cm:
            rs.open("a.flac", 0, 5)
        # The scrubbed reason must not leak the tailnet host/URL.
        self.assertNotIn("agent", str(cm.exception))
        self.assertIn("unreachable", str(cm.exception))


class RemoteAvailableTest(_DBBase):
    def setUp(self):
        super().setUp()
        storage._health.clear()

    def test_available_caches_health_probe(self):
        rs = storage.RemoteStorage(self.db, "http://agent:8266", "k")
        fake = _FakeSession()
        rs._session = fake
        fake.next_response = _FakeResponse(200)
        self.assertTrue(rs.available())
        self.assertTrue(rs.available())  # cached; no second probe
        self.assertEqual(len([c for c in fake.calls if "/health" in c["url"]]), 1)

    def test_available_false_on_error(self):
        import requests
        storage._health.clear()
        rs = storage.RemoteStorage(self.db, "http://down:8266", "k")
        fake = _FakeSession()
        fake.raise_exc = requests.ConnectionError("nope")
        rs._session = fake
        self.assertFalse(rs.available())


class GetStorageModeTest(_DBBase):
    def tearDown(self):
        storage.configure(None)  # reset the module-global mode
        super().tearDown()

    def test_remote_mode_returns_remote_when_url_set(self):
        storage.configure("remote")
        self.db.set_setting("config.SEEKR_COLLECTION_URL", "http://agent:8266")
        self.db.set_setting("config.SEEKR_COLLECTION_KEY", "k")
        store = storage.get_storage(self.db)
        self.assertIsInstance(store, storage.RemoteStorage)

    def test_remote_mode_disabled_without_url(self):
        storage.configure("remote")
        self.assertIsNone(storage.get_storage(self.db))

    def test_local_mode_reads_music_root(self):
        storage.configure("local")
        root = Path(self._tmp.name) / "music"
        root.mkdir()
        self.db.set_setting("config.SEEKR_MUSIC_ROOT", str(root))
        store = storage.get_storage(self.db)
        self.assertIsInstance(store, storage.LocalStorage)

    def test_default_mode_is_local(self):
        storage.configure(None)  # unpinned -> resolve live -> default local
        root = Path(self._tmp.name) / "music"
        root.mkdir()
        self.db.set_setting("config.SEEKR_MUSIC_ROOT", str(root))
        self.assertIsInstance(storage.get_storage(self.db), storage.LocalStorage)


class LocalInventoryTest(unittest.TestCase):
    """LocalStorage answers the two describe-the-collection questions in
    process, against the mount.

    The distinction that matters throughout: collectioninv returns [] when it
    cannot see something, because it is the observer. The BACKEND raises,
    because a scan that cannot tell an empty collection from an unreachable one
    records signatures for folders it never looked at, and that miss is
    permanent.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.storage = storage.LocalStorage(self.root)

    def _album(self, rel: str) -> None:
        p = self.root / rel / "01.mp3"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"0123456789")

    def test_it_lists_artist_dirs(self):
        self._album("Artist/Album")
        (self.root / "Other").mkdir()
        self.assertEqual(self.storage.list_artist_dirs(), ["Artist", "Other"])

    def test_a_missing_root_raises_rather_than_listing_nothing(self):
        gone = storage.LocalStorage(self.root / "not-mounted")
        with self.assertRaises(OSError):
            gone.list_artist_dirs()

    def test_it_builds_an_inventory_in_process(self):
        self._album("Artist/Album (1997)")
        inv = self.storage.inventory("Artist")
        self.assertEqual(inv.version, collectioninv.INVENTORY_VERSION)
        self.assertEqual(inv.albums[0].title, "Album")
        self.assertEqual(inv.albums[0].year, 1997)
        self.assertEqual(inv.albums[0].reldir, "Artist/Album (1997)")

    def test_a_missing_artist_dir_raises_rather_than_returning_empty(self):
        with self.assertRaises(OSError):
            self.storage.inventory("Nobody")

    def test_a_traversal_reldir_is_refused(self):
        outside = self.root.parent / "storage-traversal-target"
        (outside / "Album").mkdir(parents=True, exist_ok=True)
        (outside / "Album" / "01.mp3").write_bytes(b"0123456789")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        self.assertTrue((self.root / ".." / outside.name).resolve().is_dir())
        with self.assertRaises(OSError):
            self.storage.inventory(f"../{outside.name}")

    def test_an_artist_dir_with_no_albums_is_an_empty_inventory_not_an_error(self):
        """An artist folder holding only scans or a stray text file is a real,
        readable directory that happens to contain no albums. That is data, not
        a failure -- unlike a directory that is not there at all."""
        (self.root / "Artist").mkdir()
        (self.root / "Artist" / "notes.txt").write_bytes(b"x")
        self.assertEqual(self.storage.inventory("Artist").albums, [])


if __name__ == "__main__":
    unittest.main()
