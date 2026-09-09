"""Tests for collectioninv — the observation half of the collection scan.

Everything here is filesystem-level: no HTTP, no database, no matching. The
tag-parsing tests live alongside in TagReadTest and the parity test that keeps
the local and agent paths honest is InventoryParityTest.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import collectioninv


class _TreeTest(unittest.TestCase):
    """Builds a throwaway album directory. No audio content is needed for the
    filesystem primitives — only the extension and the stat() results matter."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, rel: str, data: bytes = b"x") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p


class AlbumSignatureTest(_TreeTest):
    def test_a_directory_with_no_audio_has_no_signature(self):
        self._write("Album/cover.jpg")
        self.assertIsNone(collectioninv.album_signature(self.root / "Album"))

    def test_the_signature_counts_audio_and_sums_size(self):
        self._write("Album/01.flac", b"abcd")
        self._write("Album/02.flac", b"ef")
        self._write("Album/cover.jpg", b"ignored-but-large")
        count, total, _mtime = collectioninv.album_signature(self.root / "Album")
        self.assertEqual(count, 2)
        self.assertEqual(total, 6)

    def test_the_signature_recurses_into_disc_subdirectories(self):
        self._write("Album/CD1/01.flac", b"abcd")
        self._write("Album/CD2/01.flac", b"ef")
        count, total, _ = collectioninv.album_signature(self.root / "Album")
        self.assertEqual(count, 2)
        self.assertEqual(total, 6)

    def test_retagging_changes_the_signature(self):
        p = self._write("Album/01.flac", b"abcd")
        before = collectioninv.album_signature(self.root / "Album")
        os.utime(p, (1_600_000_000, 1_600_000_000))
        after = collectioninv.album_signature(self.root / "Album")
        self.assertNotEqual(before, after)


class FirstAudioFileTest(_TreeTest):
    def test_the_first_audio_file_is_the_sorted_first(self):
        self._write("Album/02.flac")
        self._write("Album/01.flac")
        self.assertEqual(
            collectioninv.first_audio_file(self.root / "Album").name, "01.flac")

    def test_non_audio_is_never_the_sample(self):
        self._write("Album/00-cover.jpg")
        self._write("Album/01.flac")
        self.assertEqual(
            collectioninv.first_audio_file(self.root / "Album").name, "01.flac")

    def test_a_directory_with_no_audio_has_no_sample(self):
        self._write("Album/notes.txt")
        self.assertIsNone(collectioninv.first_audio_file(self.root / "Album"))


class ReadAlbumFilesTest(_TreeTest):
    def test_every_file_rides_along_not_only_audio(self):
        self._write("Album/01.flac", b"abcd")
        self._write("Album/cover.jpg", b"jpg")
        rels = [r for r, _s, _m in
                collectioninv.read_album_files(self.root / "Album")]
        self.assertEqual(rels, ["01.flac", "cover.jpg"])

    def test_relpaths_are_posix_and_dir_relative(self):
        self._write("Album/CD1/01.flac", b"abcd")
        rels = [r for r, _s, _m in
                collectioninv.read_album_files(self.root / "Album")]
        self.assertEqual(rels, ["CD1/01.flac"])

    def test_symlinks_are_skipped_so_outside_files_cannot_be_smuggled_in(self):
        outside = self._write("outside.flac", b"secret")
        (self.root / "Album").mkdir()
        try:
            (self.root / "Album" / "link.flac").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")
        rels = [r for r, _s, _m in
                collectioninv.read_album_files(self.root / "Album")]
        self.assertEqual(rels, [])


class ContainsAudioFilesTest(_TreeTest):
    def test_audio_in_a_subdirectory_still_counts(self):
        self._write("Album/CD1/01.flac")
        self.assertTrue(
            collectioninv.contains_audio_files(self.root / "Album"))

    def test_a_folder_of_artwork_holds_no_audio(self):
        self._write("Album/cover.jpg")
        self.assertFalse(
            collectioninv.contains_audio_files(self.root / "Album"))


if __name__ == "__main__":
    unittest.main()
