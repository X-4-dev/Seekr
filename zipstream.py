"""On-the-fly ZIP streaming for the album download endpoints.

Builds a ZIP archive incrementally and yields it as byte chunks, so a
multi-gigabyte discography download starts immediately and never touches
the disk or holds more than ~one chunk in memory. Entries are STORED
(uncompressed): audio files are already compressed, and skipping deflate
keeps the stream CPU-free.

Relies on zipfile's native support for non-seekable sinks: writing to a
stream that reports seekable() == False makes it emit data descriptors
after each member instead of seeking back to patch local headers, which
is exactly the layout a one-pass HTTP response needs. allowZip64 stays on
because a discography easily exceeds the 4 GiB classic-ZIP limits.
"""

from __future__ import annotations

import io
import logging
import time
import zipfile
from typing import Callable, Iterable, Iterator

from storage import Member

log = logging.getLogger("seekr.zipstream")

CHUNK_SIZE = 64 * 1024

# Half of zipfile's ZIP64_LIMIT (2 GiB - 1): a member listed above this is
# opened as ZIP64 outright. See the note in zip_stream.
_ZIP64_MARGIN = zipfile.ZIP64_LIMIT // 2


class _StreamBuffer(io.RawIOBase):
    """File-like sink zipfile writes into; the generator drains it between
    writes. Reporting non-seekable is what switches zipfile into its
    streaming (data-descriptor) mode."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, b) -> int:
        self._buf += b
        return len(b)

    def drain(self) -> bytes:
        out = bytes(self._buf)
        self._buf.clear()
        return out


def zip_stream(
    members: Iterable[Member],
    opener: Callable[[Member], Iterator[bytes]],
    chunk_size: int = CHUNK_SIZE,
) -> Iterator[bytes]:
    """Yield a ZIP archive of ``members`` as byte chunks.

    ``members`` is an iterable of :class:`storage.Member` (arcname + size +
    mtime); ``opener(member)`` returns a byte iterator for that member's
    contents — the storage backend that owns the bytes (local file or remote
    proxy). A member whose opener raises ``OSError`` is skipped (logged) — the
    open happens before the entry is started, because a member can't be
    cleanly abandoned mid-archive. An empty member list still yields a valid
    (empty) archive.
    """
    buf = _StreamBuffer()
    with zipfile.ZipFile(
        buf, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True,
    ) as zf:
        for member in members:
            try:
                src = opener(member)
            except OSError as exc:
                log.warning(
                    "skipping unreadable file %s: %s", member.relpath, exc)
                continue
            # ZIP timestamps only span 1980–2107; clamp both ends (and swallow
            # a localtime failure on an absurd value) so a stray mtime — an odd
            # manifest value, a pre-1980 or far-future file — can't abort the
            # archive mid-stream with a struct/overflow error.
            try:
                dt = time.localtime(member.mtime)[:6]
            except (OverflowError, OSError, ValueError):
                dt = (1980, 1, 1, 0, 0, 0)
            if dt[0] < 1980:
                dt = (1980, 1, 1, 0, 0, 0)
            elif dt[0] > 2107:
                dt = (2107, 12, 31, 23, 59, 59)
            info = zipfile.ZipInfo(member.arcname, date_time=dt)
            info.compress_type = zipfile.ZIP_STORED
            # A streamed entry is sized only after it is written, and zipfile
            # then refuses one past 2 GiB that was not opened as ZIP64 -- a
            # RuntimeError mid-stream, so the client got a truncated archive.
            # The size hint lets zipfile choose ZIP64 itself; forcing it well
            # below the limit covers a file that grew since it was listed.
            info.file_size = member.size or 0
            force_zip64 = (member.size or 0) > _ZIP64_MARGIN
            # Match a regular file's mode bits (rw-r--r--) so extractors don't
            # treat entries as having no permissions.
            info.external_attr = 0o644 << 16
            with zf.open(info, mode="w", force_zip64=force_zip64) as dest:
                for chunk in src:
                    dest.write(chunk)
                    out = buf.drain()
                    if out:
                        yield out
            out = buf.drain()
            if out:
                yield out
    # Closing the ZipFile wrote the central directory.
    out = buf.drain()
    if out:
        yield out
