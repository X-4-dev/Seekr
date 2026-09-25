"""Tests for the streaming ZIP builder behind the album download endpoints:
archives round-trip through zipfile, entries are STORED, big files actually
stream in multiple chunks, and members whose opener raises are skipped.

The builder is backend-agnostic: it takes storage.Member tuples plus an
`opener(member) -> byte iterator`, so these tests drive it with an in-memory
opener rather than the filesystem."""

from __future__ import annotations

import io
import unittest
import unittest.mock
import zipfile

import storage
import zipstream


def _member(arcname: str, data: bytes, mtime: float = 1_000_000_000.0):
    return storage.Member(
        arcname=arcname, relpath=arcname, size=len(data), mtime=mtime)


def _opener(blobs: dict):
    """An opener backed by an in-memory {relpath: bytes} map; a missing
    relpath raises OSError so the builder skips it (as a vanished file would)."""
    def _open(member):
        try:
            data = blobs[member.relpath]
        except KeyError as exc:
            raise FileNotFoundError(member.relpath) from exc
        return iter([data])
    return _open


class ZipStreamTest(unittest.TestCase):
    def test_round_trip(self):
        blobs = {"Album/a.mp3": b"alpha-bytes", "Album/b.mp3": b"beta-bytes"}
        members = [_member(k, v) for k, v in blobs.items()]
        blob = b"".join(zipstream.zip_stream(members, _opener(blobs)))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.namelist(), ["Album/a.mp3", "Album/b.mp3"])
            self.assertEqual(zf.read("Album/a.mp3"), b"alpha-bytes")
            self.assertEqual(zf.read("Album/b.mp3"), b"beta-bytes")
            for info in zf.infolist():
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)

    def test_large_file_yields_multiple_chunks(self):
        data = b"\x5a" * (256 * 1024)
        blobs = {"big.mp3": data}

        def _chunked_opener(member):
            # Emulate a backend that yields the file in 64 KiB reads.
            return (data[i:i + 64 * 1024] for i in range(0, len(data), 64 * 1024))

        members = [_member("big.mp3", data)]
        chunks = list(zipstream.zip_stream(
            members, _chunked_opener, chunk_size=64 * 1024))
        # One yield per 64 KiB read plus header/trailer flushes.
        self.assertGreaterEqual(len(chunks), 4)
        with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
            self.assertEqual(len(zf.read("big.mp3")), 256 * 1024)

    def test_pre_1980_mtime_clamped_not_crashed(self):
        # ZIP can't store timestamps before 1980; a member with an epoch (1970)
        # mtime must clamp rather than raise.
        blobs = {"a.mp3": b"x"}
        members = [_member("a.mp3", b"x", mtime=0.0)]
        blob = b"".join(zipstream.zip_stream(members, _opener(blobs)))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.namelist(), ["a.mp3"])
            self.assertEqual(zf.getinfo("a.mp3").date_time[0], 1980)

    def test_far_future_mtime_clamped_not_crashed(self):
        # ZIP timestamps top out at 2107; a bogus future mtime (broken FS
        # clock, corrupt manifest) must clamp rather than abort the archive
        # with a struct error.
        blobs = {"a.mp3": b"x", "b.mp3": b"y"}
        members = [
            _member("a.mp3", b"x", mtime=8_000_000_000.0),   # year ~2223
            _member("b.mp3", b"y", mtime=float(2 ** 40)),    # absurd
        ]
        blob = b"".join(zipstream.zip_stream(members, _opener(blobs)))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.namelist(), ["a.mp3", "b.mp3"])
            self.assertEqual(zf.getinfo("a.mp3").date_time[0], 2107)
            # 2**40 is where the two clamps meet, and WHICH one fires is a
            # property of the platform's libc, not of this code: Windows'
            # localtime raises on it (-> the 1980 fallback), glibc returns
            # year ~36812 (-> clamped to 2107 by range). Asserting either one
            # pins an accident — this test ran green on Windows and errored on
            # CI's Linux the first time it met one. What zipstream promises is
            # that the archive survives and the year is a legal ZIP year, so
            # that is what is asserted; the 1980 path gets its own
            # deterministic test below.
            self.assertIn(zf.getinfo("b.mp3").date_time[0], (1980, 2107))
            self.assertEqual(zf.read("b.mp3"), b"y")

    def test_an_mtime_localtime_cannot_convert_falls_back_to_1980(self):
        # The 1980 fallback, forced rather than hoped for: whether any real
        # mtime makes localtime raise is libc's business, so the branch is
        # driven directly. Without this, the platform that does NOT raise has
        # no coverage of the except arm at all.
        blobs = {"a.mp3": b"x"}
        members = [_member("a.mp3", b"x", mtime=1_000_000_000.0)]
        with unittest.mock.patch.object(
                zipstream.time, "localtime", side_effect=OverflowError("boom")):
            blob = b"".join(zipstream.zip_stream(members, _opener(blobs)))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.getinfo("a.mp3").date_time,
                             (1980, 1, 1, 0, 0, 0))
            self.assertEqual(zf.read("a.mp3"), b"x")

    def test_empty_members_yield_valid_empty_zip(self):
        blob = b"".join(zipstream.zip_stream([], _opener({})))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.namelist(), [])

    def test_unreadable_member_skipped(self):
        blobs = {"a.mp3": b"alpha"}
        members = [_member("gone.mp3", b""), _member("a.mp3", b"alpha")]
        blob = b"".join(zipstream.zip_stream(members, _opener(blobs)))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.namelist(), ["a.mp3"])


class Zip64Test(unittest.TestCase):
    """A member past zipfile's ZIP64_LIMIT (2 GiB) used to raise
    RuntimeError("File size too large") after its bytes were streamed, so the
    client got a truncated archive. The limit is shrunk here so the test does
    not have to stream 2 GiB; zipfile reads the module global at run time."""

    def _stream(self, listed_size: int, data: bytes) -> bytes:
        member = storage.Member(arcname="big.flac", relpath="big.flac",
                                size=listed_size, mtime=1_000_000_000.0)
        with unittest.mock.patch.object(zipfile, "ZIP64_LIMIT", 1000), \
                unittest.mock.patch.object(zipstream, "_ZIP64_MARGIN", 500):
            return b"".join(zipstream.zip_stream(
                [member], lambda m: iter([data])))

    def test_member_over_the_limit_streams_a_valid_archive(self):
        data = b"\x01" * 4000
        blob = self._stream(len(data), data)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.read("big.flac"), data)

    def test_member_that_grew_past_the_limit_since_listing(self):
        # Listed at 600 (over the margin, under the limit), then read at 4000.
        data = b"\x02" * 4000
        blob = self._stream(600, data)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertEqual(zf.read("big.flac"), data)


if __name__ == "__main__":
    unittest.main()
