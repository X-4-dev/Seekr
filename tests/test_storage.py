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


class _JsonResponse(_FakeResponse):
    """A _FakeResponse that also answers .json(), which the describe methods
    use and the byte-serving ones never did."""

    def __init__(self, payload, status_code=200):
        super().__init__(status_code=status_code)
        self._payload = payload

    def json(self):
        return self._payload


class RemoteInventoryTest(unittest.TestCase):
    """RemoteStorage turns the agent's two describe endpoints into the same
    answers LocalStorage gives in process.

    Every failure becomes OSError. Returning a default would let an unreachable
    agent read as an empty collection, and the scan would then record
    signatures for folders it never looked at -- poisoning --incremental for
    every run after.
    """

    def setUp(self):
        self.session = _FakeSession()
        patcher = patch.object(storage, "_get_session",
                               return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.storage = storage.RemoteStorage(
            db=None, base_url="http://agent:8266", key="k")

    def _serve(self, payload, status_code=200):
        self.session.next_response = _JsonResponse(payload, status_code)

    def _ok_list(self, dirs):
        return {"version": collectioninv.INVENTORY_VERSION, "dirs": dirs}

    # --- list_artist_dirs ---------------------------------------------------

    def test_it_lists_artist_dirs_from_the_agent(self):
        self._serve(self._ok_list(["Aphex Twin", "Portishead"]))
        self.assertEqual(self.storage.list_artist_dirs(),
                         ["Aphex Twin", "Portishead"])

    def test_it_sends_the_api_key(self):
        self._serve(self._ok_list([]))
        self.storage.list_artist_dirs()
        self.assertEqual(
            self.session.calls[-1]["headers"].get("X-API-Key"), "k")

    def test_it_calls_the_list_endpoint(self):
        self._serve(self._ok_list([]))
        self.storage.list_artist_dirs()
        self.assertEqual(self.session.calls[-1]["url"],
                         "http://agent:8266/list")

    # --- the version gate ---------------------------------------------------

    def test_a_newer_agent_is_refused_not_half_read(self):
        """A version we do not know means the payload may be shaped
        differently. Reading it anyway would drop albums silently, and the scan
        would record signatures for folders it mis-parsed."""
        self._serve({"version": collectioninv.INVENTORY_VERSION + 1,
                     "dirs": ["A"]})
        with self.assertRaises(OSError) as ctx:
            self.storage.list_artist_dirs()
        self.assertIn(str(collectioninv.INVENTORY_VERSION), str(ctx.exception))

    def test_an_older_agent_is_refused_too(self):
        self._serve({"version": collectioninv.INVENTORY_VERSION - 1,
                     "dirs": ["A"]})
        with self.assertRaises(OSError):
            self.storage.list_artist_dirs()

    def test_a_payload_with_no_version_at_all_is_refused(self):
        """An agent old enough to predate /list answers 404, but a proxy or a
        stub could return a bare 200. Absent must not read as compatible."""
        self._serve({"dirs": ["A"]})
        with self.assertRaises(OSError):
            self.storage.list_artist_dirs()

    def test_the_refusal_names_both_versions(self):
        self._serve({"version": 99, "dirs": []})
        with self.assertRaises(OSError) as ctx:
            self.storage.list_artist_dirs()
        self.assertIn("99", str(ctx.exception))

    # --- transport failure --------------------------------------------------

    def test_a_non_200_raises_rather_than_returning_empty(self):
        self._serve({}, status_code=503)
        with self.assertRaises(OSError):
            self.storage.list_artist_dirs()

    def test_a_403_raises_rather_than_returning_empty(self):
        """A transposed key is the single most likely misconfiguration here,
        and it must not look like an empty collection."""
        self._serve({}, status_code=403)
        with self.assertRaises(OSError):
            self.storage.list_artist_dirs()

    def test_a_transport_failure_raises(self):
        self.session.raise_exc = RuntimeError("connection reset")
        with self.assertRaises(OSError):
            self.storage.list_artist_dirs()

    # --- transient vs permanent ---------------------------------------------
    #
    # The scan retries an unreachable agent for minutes. That is only correct
    # for failures another attempt could fix: burning the budget on a bad API
    # key or a version mismatch just delays a verdict that will never change,
    # once per artist folder.

    def test_a_transport_failure_is_transient(self):
        self.session.raise_exc = RuntimeError("connection reset")
        with self.assertRaises(storage.CollectionUnavailable):
            self.storage.list_artist_dirs()

    def test_a_5xx_is_transient(self):
        self._serve({}, status_code=503)
        with self.assertRaises(storage.CollectionUnavailable):
            self.storage.list_artist_dirs()

    def test_an_unreadable_body_is_transient(self):
        # A truncated response or a proxy interstitial, not a broken agent.
        class _Unreadable(_FakeResponse):
            def json(self):
                raise ValueError("not json")

        self.session.next_response = _Unreadable(status_code=200)
        with self.assertRaises(storage.CollectionUnavailable):
            self.storage.list_artist_dirs()

    def test_a_403_is_permanent(self):
        self._serve({}, status_code=403)
        with self.assertRaises(OSError) as ctx:
            self.storage.list_artist_dirs()
        self.assertNotIsInstance(ctx.exception, storage.CollectionUnavailable)

    def test_a_404_is_permanent(self):
        self._serve({}, status_code=404)
        with self.assertRaises(OSError) as ctx:
            self.storage.list_artist_dirs()
        self.assertNotIsInstance(ctx.exception, storage.CollectionUnavailable)

    def test_a_version_mismatch_is_permanent(self):
        # Separately-deployed containers WILL be out of step; waiting 5
        # minutes per folder for that to resolve itself helps nobody.
        self._serve({"version": collectioninv.INVENTORY_VERSION + 1,
                     "dirs": ["A"]})
        with self.assertRaises(OSError) as ctx:
            self.storage.list_artist_dirs()
        self.assertNotIsInstance(ctx.exception, storage.CollectionUnavailable)

    def test_transient_is_still_an_oserror(self):
        # Every existing caller catches OSError; the new type must not slip
        # past them into a 500.
        self.assertTrue(issubclass(storage.CollectionUnavailable, OSError))

    def test_the_tailnet_url_is_scrubbed_from_the_error(self):
        """_describe exists so an agent URL never reaches the logs. The new
        paths have to go through it too, or the scan's degraded report becomes
        the leak the byte paths were careful to avoid."""
        self.session.raise_exc = RuntimeError(
            "connection to http://agent:8266 reset")
        with self.assertRaises(OSError) as ctx:
            self.storage.list_artist_dirs()
        self.assertNotIn("agent:8266", str(ctx.exception))

    # --- inventory ----------------------------------------------------------

    def _inv_payload(self):
        return {
            "version": collectioninv.INVENTORY_VERSION,
            "reldir": "Artist", "name": "Artist",
            "albums": [{
                "title": "Album", "year": 1997,
                "reldir": "Artist/Album (1997)",
                "signature": [1, 4, 100],
                "files": [["01.flac", 4, 1.0]],
            }],
        }

    def test_inventory_round_trips_the_payload(self):
        self._serve(self._inv_payload())
        inv = self.storage.inventory("Artist")
        self.assertEqual(inv.albums[0].title, "Album")
        self.assertEqual(inv.albums[0].year, 1997)

    def test_inventory_passes_the_path_as_a_query_param(self):
        self._serve(self._inv_payload())
        self.storage.inventory("Artist")
        self.assertEqual(self.session.calls[-1]["url"],
                         "http://agent:8266/inventory")
        self.assertEqual(
            self.session.calls[-1]["params"],
            {"path": "Artist", "track_signal": "1", "track_tags": "0"})

    def test_suppressing_the_track_signal_reaches_the_agent(self):
        """87% of the cost of the call, and the ONLY way the server can
        decline it is to say so on the wire — the parse happens on the
        agent."""
        self._serve(self._inv_payload())
        self.storage.inventory("Artist", with_track_signal=False)
        self.assertEqual(self.session.calls[-1]["params"]["track_signal"], "0")

    def test_the_parameter_is_sent_even_when_asking_for_it(self):
        """Always sent, so the wire format does not depend on the value. An
        older agent ignores it and returns the signal, which is correct and
        merely slow; an older server never sends it and a newer agent defaults
        to including it. Neither direction needs an INVENTORY_VERSION bump."""
        self._serve(self._inv_payload())
        self.storage.inventory("Artist", with_track_signal=True)
        self.assertIn("track_signal", self.session.calls[-1]["params"])

    def test_the_track_index_is_a_separate_parameter(self):
        """Its own switch, because it is its own full parse of every audio
        file. Sharing track_signal's flag meant asking for either paid for
        both."""
        self._serve(self._inv_payload())
        self.storage.inventory("Artist", with_track_signal=True,
                               with_track_tags=True)
        params = self.session.calls[-1]["params"]
        self.assertEqual(params["track_signal"], "1")
        self.assertEqual(params["track_tags"], "1")

    def test_the_track_index_defaults_to_off_on_the_wire(self):
        """Unlike track_signal, which defaults ON so an older server keeps
        the old payload. An older AGENT ignores track_tags and returns none,
        so indexing is a no-op until both containers are new — the safe
        direction, since the alternative is an empty index the scan would
        record as "read, and there is nothing there"."""
        self._serve(self._inv_payload())
        self.storage.inventory("Artist")
        self.assertEqual(self.session.calls[-1]["params"]["track_tags"], "0")

    def test_the_signature_arrives_as_a_tuple(self):
        """A list would never compare equal to the cached signature, so
        --incremental would silently never skip anything on a remote scan."""
        self._serve(self._inv_payload())
        inv = self.storage.inventory("Artist")
        self.assertIsInstance(inv.albums[0].signature, tuple)

    def test_manifest_entries_arrive_as_tuples(self):
        self._serve(self._inv_payload())
        inv = self.storage.inventory("Artist")
        self.assertIsInstance(inv.albums[0].files[0], tuple)

    def test_a_404_inventory_raises(self):
        """The agent 404s a directory that is not there. That is a real answer
        about a folder the listing named, so it is an error, not emptiness."""
        self._serve({}, status_code=404)
        with self.assertRaises(OSError):
            self.storage.inventory("Nobody")

    def test_inventory_checks_the_version_too(self):
        payload = self._inv_payload()
        payload["version"] = collectioninv.INVENTORY_VERSION + 1
        self._serve(payload)
        with self.assertRaises(OSError):
            self.storage.inventory("Artist")

    def test_one_request_per_artist_directory(self):
        """The whole point of the inventory shape: not one per album, and not
        one per file."""
        self._serve(self._inv_payload())
        before = len(self.session.calls)
        self.storage.inventory("Artist")
        self.assertEqual(len(self.session.calls) - before, 1)


class BothBackendsAgreeTest(unittest.TestCase):
    """The local and remote paths must produce the SAME inventory for the same
    tree. This is the guard that keeps the two images honest once the CLI is
    gone -- and the direct replacement for the comparison the duplicated
    matcher never had.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        p = self.root / "Portishead" / "Dummy (1994)" / "01 one.mp3"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"0123456789")

    def test_the_same_tree_yields_the_same_inventory_either_way(self):
        local = storage.LocalStorage(self.root).inventory("Portishead")

        # The remote path, fed the agent's own serialisation of that tree.
        wire = collectioninv.inventory_to_json(
            collectioninv.inventory_for_artist_dir(self.root, "Portishead"))
        session = _FakeSession()
        session.next_response = _JsonResponse(wire)
        with patch.object(storage, "_get_session", return_value=session):
            remote = storage.RemoteStorage(
                db=None, base_url="http://agent:8266", key="k",
            ).inventory("Portishead")

        self.assertEqual(local, remote)

    def test_both_list_the_same_artist_dirs(self):
        local = storage.LocalStorage(self.root).list_artist_dirs()
        session = _FakeSession()
        session.next_response = _JsonResponse(
            {"version": collectioninv.INVENTORY_VERSION, "dirs": local})
        with patch.object(storage, "_get_session", return_value=session):
            remote = storage.RemoteStorage(
                db=None, base_url="http://agent:8266", key="k",
            ).list_artist_dirs()
        self.assertEqual(local, remote)


if __name__ == "__main__":
    unittest.main()
