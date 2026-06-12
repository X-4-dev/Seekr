"""Tests for art_migrate.py — the one-off cache recompression/prune pass.

The guarantees under test: files referenced by the DB are shrunk to their
size class (artist vs cover) and re-encoded as WebP under the same key,
orphans are only deleted when --prune says so, undecodable files survive
untouched, stale tmp leftovers are swept, and a second run is a no-op.
The DB is a minimal real SQLite file — only the columns build_expected
reads — so the URL→class mapping is exercised for real.
"""

from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

import art_migrate
from art_cache import ArtCache, caa_release_group_url


def _img_bytes(width, height, fmt="JPEG"):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "purple").save(buf, fmt)
    return buf.getvalue()


ARTIST_IMAGE_URL = "http://cdn/artist-xl.jpg"
COVER_URL = "http://cdn/cover.jpg"
CAA_RGID = "ab-cd"


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.db_path = str(base / "seekr.db")
        self.root = base / "art-cache"
        self.root.mkdir()
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE artists (id INTEGER PRIMARY KEY, "
                     "thumb TEXT, image TEXT)")
        conn.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, "
                     "thumb TEXT, mb_release_group_id TEXT)")
        conn.execute("INSERT INTO artists (thumb, image) VALUES (NULL, ?)",
                     (ARTIST_IMAGE_URL,))
        conn.execute("INSERT INTO albums (thumb, mb_release_group_id) "
                     "VALUES (?, ?)", (COVER_URL, CAA_RGID))
        conn.commit()
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _put(self, url, body, ext="jpg"):
        path = self.root / f"{ArtCache._key(url)}.{ext}"
        path.write_bytes(body)
        return path

    def _run(self, **kwargs):
        return art_migrate.run(self.db_path, self.root, **kwargs)

    def test_known_files_shrunk_to_their_class(self):
        artist_file = self._put(ARTIST_IMAGE_URL, _img_bytes(1000, 1000))
        cover_file = self._put(COVER_URL, _img_bytes(250, 250))
        stats = self._run()
        self.assertEqual(stats.recompressed, 2)
        # Old extensions replaced by .webp under the same key.
        self.assertFalse(artist_file.exists())
        self.assertFalse(cover_file.exists())
        with Image.open(artist_file.with_suffix(".webp")) as img:
            self.assertEqual(img.format, "WEBP")
            self.assertLessEqual(max(img.size), art_migrate.ARTIST_MAX_EDGE)
        with Image.open(cover_file.with_suffix(".webp")) as img:
            self.assertLessEqual(max(img.size), art_migrate.COVER_MAX_EDGE)

    def test_caa_url_classified_as_cover(self):
        url = caa_release_group_url(CAA_RGID)
        caa_file = self._put(url, _img_bytes(250, 250))
        stats = self._run()
        self.assertEqual(stats.recompressed, 1)
        with Image.open(caa_file.with_suffix(".webp")) as img:
            self.assertLessEqual(max(img.size), art_migrate.COVER_MAX_EDGE)

    def test_second_run_is_noop(self):
        self._put(COVER_URL, _img_bytes(250, 250))
        self._run()
        stats = self._run()
        self.assertEqual(stats.recompressed, 0)
        self.assertEqual(stats.skipped, 1)

    def test_orphan_kept_without_prune_deleted_with(self):
        orphan = self._put("http://cdn/gone.jpg", _img_bytes(100, 100))
        stats = self._run()
        self.assertEqual(stats.orphans, 1)
        self.assertEqual(stats.orphans_deleted, 0)
        self.assertTrue(orphan.exists())
        stats = self._run(prune=True)
        self.assertEqual(stats.orphans_deleted, 1)
        self.assertFalse(orphan.exists())

    def test_undecodable_file_left_untouched(self):
        bad = self._put(COVER_URL, b"\xff\xd8not-a-jpeg")
        stats = self._run()
        self.assertEqual(stats.unprocessable, 1)
        self.assertEqual(bad.read_bytes(), b"\xff\xd8not-a-jpeg")

    def test_stale_tmp_swept_fresh_tmp_spared(self):
        stale = self.root / "deadbeef.tmp-migrate-1-2"
        stale.write_bytes(b"junk")
        old = time.time() - 7200
        os.utime(stale, (old, old))
        # A young tmp file may be a live download mid-write — left alone.
        fresh = self.root / "cafebabe.tmp-4-5"
        fresh.write_bytes(b"junk")
        stats = self._run()
        self.assertEqual(stats.stale, 1)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_miss_markers_kept_for_known_urls(self):
        marker = self.root / f"{ArtCache._key(COVER_URL)}.miss"
        marker.touch()
        orphan_marker = self.root / f"{ArtCache._key('http://cdn/gone')}.miss"
        orphan_marker.touch()
        stats = self._run(prune=True)
        self.assertEqual(stats.markers, 1)
        self.assertTrue(marker.exists())
        self.assertFalse(orphan_marker.exists())

    def test_dry_run_touches_nothing(self):
        oversized = self._put(ARTIST_IMAGE_URL, _img_bytes(1000, 1000))
        orphan = self._put("http://cdn/gone.jpg", _img_bytes(100, 100))
        before = oversized.read_bytes()
        stats = self._run(prune=True, dry_run=True)
        self.assertEqual(stats.recompressed, 1)   # counted, not written
        self.assertGreater(stats.bytes_before, stats.bytes_after)
        self.assertEqual(oversized.read_bytes(), before)
        self.assertTrue(orphan.exists())
        self.assertEqual(stats.orphans_deleted, 0)


if __name__ == "__main__":
    unittest.main()
