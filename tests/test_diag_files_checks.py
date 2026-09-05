"""Tests for the seekr-diag files sweep (diagnostics/checks/files.py).

Fixture trees follow the collection layout (root/Artist/Album/track.ext).
The sweep is stat-based (no per-file opens) so it stays feasible on
600k-track libraries; unreadable here means stat fails, not open fails.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

import migrations
from diagnostics.checks import close_ctx
from diagnostics.checks import files as files_checks

NOW = datetime.now(timezone.utc).isoformat()


class FilesSweepBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def add_track(self, artist, album, name="01 track.mp3", size=100):
        folder = os.path.join(self.root, artist, album)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(b"x" * size)
        return path

    def run_sweep(self, role="agent", root=..., db_path=None) -> dict:
        ctx = files_checks.build_ctx(
            root=self.root if root is ... else root, db_path=db_path)
        try:
            results = files_checks.REGISTRY.run(role=role, ctx=ctx)
        finally:
            close_ctx(ctx)
        return {r.name: r for r in results}


class RootMountTest(FilesSweepBase):
    def test_clean_tree_is_all_ok_for_agent(self):
        self.add_track("Massive Attack", "Mezzanine")
        results = self.run_sweep()
        self.assertEqual(
            set(results),
            {"root-mount", "zero-byte-audio", "empty-album-folders",
             "root-junk"})
        for name, r in results.items():
            self.assertEqual(r.status, "OK", f"{name}: {r.summary}")

    def test_unset_root_skips_everything(self):
        results = self.run_sweep(root=None)
        for name, r in results.items():
            self.assertEqual(r.status, "SKIP", name)

    def test_missing_root_fails_mount_and_skips_walk_checks(self):
        results = self.run_sweep(root=os.path.join(self.root, "nope"))
        self.assertEqual(results["root-mount"].status, "FAIL")
        self.assertEqual(results["zero-byte-audio"].status, "SKIP")

    def test_empty_root_warns(self):
        results = self.run_sweep()
        self.assertEqual(results["root-mount"].status, "WARN")


class ZeroByteTest(FilesSweepBase):
    def test_zero_byte_audio_warns_with_relative_path(self):
        self.add_track("Portishead", "Dummy")
        self.add_track("Portishead", "Dummy", name="02 broken.flac", size=0)
        results = self.run_sweep()
        self.assertEqual(results["zero-byte-audio"].status, "WARN")
        self.assertIn("02 broken.flac",
                      " ".join(results["zero-byte-audio"].details))

    def test_zero_byte_non_audio_is_ignored(self):
        self.add_track("Portishead", "Dummy")
        self.add_track("Portishead", "Dummy", name="folder.jpg", size=0)
        results = self.run_sweep()
        self.assertEqual(results["zero-byte-audio"].status, "OK")


class EmptyAlbumTest(FilesSweepBase):
    def test_album_folder_without_audio_warns(self):
        self.add_track("Portishead", "Dummy")
        os.makedirs(os.path.join(self.root, "Portishead", "Third"))
        results = self.run_sweep()
        self.assertEqual(results["empty-album-folders"].status, "WARN")
        self.assertIn("Third",
                      " ".join(results["empty-album-folders"].details))

    def test_album_with_only_artwork_warns(self):
        self.add_track("Portishead", "Dummy", name="cover.jpg")
        results = self.run_sweep()
        self.assertEqual(results["empty-album-folders"].status, "WARN")


class RootJunkTest(FilesSweepBase):
    def test_stray_file_at_root_warns(self):
        self.add_track("Portishead", "Dummy")
        with open(os.path.join(self.root, "notes.txt"), "w") as fh:
            fh.write("junk")
        results = self.run_sweep()
        self.assertEqual(results["root-junk"].status, "WARN")
        self.assertIn("notes.txt", " ".join(results["root-junk"].details))


class ManifestDriftTest(FilesSweepBase):
    def _make_db(self, relpath="01 track.mp3", size=100):
        db_path = os.path.join(self.tmp.name, "seekr.db")
        conn = sqlite3.connect(db_path)
        # See test_diag_db_checks: WAL + no durability turns a ~1.8s fixture
        # build into ~0.10s. Nothing here outlives the temp directory.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        migrations.run(conn)
        cur = conn.execute(
            "INSERT INTO artists (source, source_artist_id, name, "
            "normalized_name, added_at) "
            "VALUES ('discogs', 'a1', 'Portishead', 'portishead', ?)",
            (NOW,))
        artist = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO albums (artist_id, title, normalized_title, "
            "release_type, source, source_priority, owned, path, added_at) "
            "VALUES (?, 'Dummy', 'dummy', 'Album', 'discogs', 1, 1, "
            "'Portishead/Dummy', ?)", (artist, NOW))
        album = cur.lastrowid
        conn.execute(
            "INSERT INTO album_files (album_id, relpath, size, mtime) "
            "VALUES (?, ?, ?, 0)", (album, relpath, size))
        conn.commit()
        conn.close()
        return db_path

    def test_manifest_matching_disk_is_ok(self):
        self.add_track("Portishead", "Dummy")
        db_path = self._make_db()
        results = self.run_sweep(role="server", db_path=db_path)
        self.assertEqual(results["manifest-drift"].status, "OK")

    def test_size_mismatch_warns(self):
        self.add_track("Portishead", "Dummy")
        db_path = self._make_db(size=999)
        results = self.run_sweep(role="server", db_path=db_path)
        self.assertEqual(results["manifest-drift"].status, "WARN")

    def test_missing_file_warns(self):
        self.add_track("Portishead", "Dummy")
        db_path = self._make_db(relpath="02 gone.mp3")
        results = self.run_sweep(role="server", db_path=db_path)
        self.assertEqual(results["manifest-drift"].status, "WARN")

    def test_agent_role_excludes_manifest_check(self):
        self.add_track("Portishead", "Dummy")
        results = self.run_sweep(role="agent")
        self.assertNotIn("manifest-drift", results)

    def test_no_db_skips_manifest_check(self):
        self.add_track("Portishead", "Dummy")
        results = self.run_sweep(
            role="server",
            db_path=os.path.join(self.tmp.name, "absent.db"))
        self.assertEqual(results["manifest-drift"].status, "SKIP")


if __name__ == "__main__":
    unittest.main()
