"""An incremental scan that finds nothing changed reads no tags. End to end.

Real audio files on disk, a real Database, the real run_scan -- and, for the
remote case, the real collection-agent app served by uvicorn on loopback,
read over real HTTP by the real RemoteStorage. Nothing is faked except the
COUNTING: read_file_tags and read_track_tags are wrapped (not replaced) so
the test can say how many albums each run actually parsed.

This used to be checked by hand, outside pytest (2026-09-29 handoff, §4). A
check that lives outside the suite stops being run, and the regression it
guards against -- an unchanged album parsed only for the result to be thrown
away -- is silent: every run still succeeds, it just costs hours more.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import collectioninv
import collectionscan
import storage
from db import Database

try:
    import mutagen  # noqa: F401
    from mutagen.id3 import ID3, TIT2, TPE1, TRCK
    _HAS_MUTAGEN = True
except ImportError:  # pragma: no cover - the dev venv and both images have it
    _HAS_MUTAGEN = False

try:
    import uvicorn
    import collection_agent
    _HAS_SERVER = True
except ImportError:  # pragma: no cover
    _HAS_SERVER = False

_FIXTURE = (Path(__file__).resolve().parent.parent
            / "soularr" / "tests" / "fixtures" / "sine_10s_128k.mp3")
_KEY = "e2e-key"
_AGENT_ENV = ("SEEKR_COLLECTION_ROOT", "SEEKR_COLLECTION_KEY",
              "SEEKR_COLLECTION_ALLOW_OPEN")


class _Counts:
    """Wraps the two parses and the payload builder, and counts them."""

    def __init__(self):
        self.sample = 0
        self.track_tags = 0
        self.payload_bytes = 0
        self._lock = threading.Lock()

    def patches(self):
        real_sample = collectioninv.read_file_tags
        real_tags = collectioninv.read_track_tags
        real_json = collectioninv.inventory_to_json

        def sample(*a, **kw):
            with self._lock:
                self.sample += 1
            return real_sample(*a, **kw)

        def tags(*a, **kw):
            with self._lock:
                self.track_tags += 1
            return real_tags(*a, **kw)

        def to_json(inv):
            payload = real_json(inv)
            with self._lock:
                self.payload_bytes += len(json.dumps(payload))
            return payload

        return (patch.object(collectioninv, "read_file_tags", sample),
                patch.object(collectioninv, "read_track_tags", tags),
                patch.object(collectioninv, "inventory_to_json", to_json))


@unittest.skipUnless(_HAS_MUTAGEN and _FIXTURE.is_file(),
                     "needs mutagen and the soularr mp3 fixture")
class _LeanIncrementalE2E:
    """The scenario, run once per storage backend by the subclasses."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "music"
        for album, n in (("Kid A (2000)", 3), ("Amnesiac (2001)", 2)):
            for t in range(1, n + 1):
                p = self.root / "Radiohead" / album / f"{t:02d}.mp3"
                p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(_FIXTURE, p)
                tags = ID3()
                tags.add(TIT2(encoding=3, text=f"Track {t}"))
                tags.add(TPE1(encoding=3, text="Radiohead"))
                tags.add(TRCK(encoding=3, text=str(t)))
                tags.save(p)
            (self.root / "Radiohead" / album / "cover.jpg").write_bytes(b"jpg")

        self.db = Database(str(base / "t.db"))
        self.db.init()
        self.addCleanup(self.db.close)
        artist_id, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="Radiohead")
        self.db.upsert_albums(artist_id, [
            {"title": title, "year": year, "thumb": None,
             "release_type": "Album", "source": "discogs",
             "source_priority": 0, "discogs_master_id": None,
             "mb_release_group_id": None, "deezer_album_id": None}
            for title, year in (("Kid A", 2000), ("Amnesiac", 2001))])
        self.ids = {a["title"]: a["id"]
                    for a in self.db.get_albums_for_artist(artist_id)}
        self.backend = self.make_backend()

    def make_backend(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def _scan(self, **kw) -> tuple:
        counts = _Counts()
        p1, p2, p3 = counts.patches()
        with p1, p2, p3:
            summary = collectionscan.run_scan(
                None, self.db, self.backend, add_artists=False, **kw)
        return counts, summary

    def _state(self) -> dict:
        """Everything the scan writes for each album."""
        out = {}
        for title, aid in self.ids.items():
            row = self.db.get_album(aid)
            out[title] = (
                row["owned"], row["path"],
                [(f["relpath"], f["size"]) for f in
                 self.db.get_album_files(aid)],
                sorted(self.db.get_album_track_tags(aid)),
            )
        return out

    def test_a_no_change_incremental_run_reads_no_tags_and_erases_nothing(self):
        full, summary = self._scan()
        self.assertEqual((full.sample, full.track_tags), (2, 2))
        self.assertEqual(summary["stats"].get("albums_marked_owned"), 2)
        after_full = self._state()
        for title, (owned, path, files, tags) in after_full.items():
            self.assertTrue(owned, title)
            self.assertTrue(files, title)
            self.assertTrue(tags, title)

        noop, summary = self._scan(incremental=True)
        self.assertEqual((noop.sample, noop.track_tags), (0, 0))
        self.assertEqual(summary["stats"].get("albums_skipped_unchanged"), 2)
        self.assertNotIn("albums_skipped_stub_mismatch", summary["stats"])
        # A stub must not have erased anything the full run wrote.
        self.assertEqual(self._state(), after_full)
        # And it must be smaller on the wire than the full read was. Only the
        # remote backend has a wire; the local one never builds the JSON.
        if self.ships_json:
            self.assertGreater(full.payload_bytes, 0)
            self.assertLess(noop.payload_bytes, full.payload_bytes / 2)
        else:
            self.assertEqual(full.payload_bytes, 0)

    def test_one_rewritten_file_costs_exactly_its_album(self):
        self._scan()
        track = self.root / "Radiohead" / "Kid A (2000)" / "02.mp3"
        st = track.stat()
        os.utime(track, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))

        changed, summary = self._scan(incremental=True)
        self.assertEqual((changed.sample, changed.track_tags), (1, 1))
        self.assertEqual(summary["stats"].get("albums_skipped_unchanged"), 1)

        # And the run after that is a no-op again: the changed album's new
        # signature was cached.
        again, _summary = self._scan(incremental=True)
        self.assertEqual((again.sample, again.track_tags), (0, 0))

    def test_a_full_scan_after_incrementals_reads_everything_again(self):
        """The rebuild lever: omitting --incremental re-reads every album."""
        self._scan()
        self._scan(incremental=True)
        full, _summary = self._scan()
        self.assertEqual((full.sample, full.track_tags), (2, 2))


class LocalLeanIncrementalE2ETest(_LeanIncrementalE2E, unittest.TestCase):
    ships_json = False

    def make_backend(self):
        return storage.LocalStorage(self.root)


@unittest.skipUnless(_HAS_SERVER, "needs uvicorn and the collection agent")
class RemoteLeanIncrementalE2ETest(_LeanIncrementalE2E, unittest.TestCase):
    """Through the agent app over real HTTP: the POST body, the JSON round
    trip of the stub and the version check are all on the path."""

    ships_json = True

    def make_backend(self):
        saved = {k: os.environ.get(k) for k in _AGENT_ENV}

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        os.environ["SEEKR_COLLECTION_ROOT"] = str(self.root)
        os.environ["SEEKR_COLLECTION_KEY"] = _KEY
        os.environ.pop("SEEKR_COLLECTION_ALLOW_OPEN", None)

        # 127.0.0.1, never "localhost": on Windows a localhost connection
        # tries ::1 first and pays ~2s per refused attempt.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            collection_agent.app, log_level="warning", lifespan="off"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
        self.addCleanup(stop)
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline:
                self.fail("the agent did not start")
            time.sleep(0.02)

        # A fresh pooled session per test; _sessions is keyed by base URL.
        sessions = patch.dict(storage._sessions, {}, clear=True)
        sessions.start()
        self.addCleanup(sessions.stop)
        return storage.RemoteStorage(
            self.db, f"http://127.0.0.1:{port}", _KEY)


if __name__ == "__main__":
    unittest.main()
