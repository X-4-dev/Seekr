"""Tests for the streaming ZIP builder behind the album download endpoints:
archives round-trip through zipfile, entries are STORED, big files actually
stream in multiple chunks, and unreadable members are skipped."""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

import zipstream


class ZipStreamTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _file(self, name: str, data: bytes) -> Path:
        p = self.root / name
        p.write_bytes(data)
        return p

    def test_round_trip(self):
        a = self._file("a.mp3", b"alpha-bytes")
        b = self._file("b.mp3", b"beta-bytes")
        blob = b"".join(zipstream.zip_stream(
            [("Album/a.mp3", a), ("Album/b.mp3", b)]))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.namelist(), ["Album/a.mp3", "Album/b.mp3"])
            self.assertEqual(zf.read("Album/a.mp3"), b"alpha-bytes")
            self.assertEqual(zf.read("Album/b.mp3"), b"beta-bytes")
            for info in zf.infolist():
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)

    def test_large_file_yields_multiple_chunks(self):
        big = self._file("big.mp3", b"\x5a" * (256 * 1024))
        chunks = list(zipstream.zip_stream(
            [("big.mp3", big)], chunk_size=64 * 1024))
        # One yield per 64 KiB read plus header/trailer flushes.
        self.assertGreaterEqual(len(chunks), 4)
        with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
            self.assertEqual(len(zf.read("big.mp3")), 256 * 1024)

    def test_empty_members_yield_valid_empty_zip(self):
        blob = b"".join(zipstream.zip_stream([]))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.namelist(), [])

    def test_unreadable_member_skipped(self):
        a = self._file("a.mp3", b"alpha")
        missing = self.root / "gone.mp3"
        blob = b"".join(zipstream.zip_stream(
            [("gone.mp3", missing), ("a.mp3", a)]))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.namelist(), ["a.mp3"])


if __name__ == "__main__":
    unittest.main()
