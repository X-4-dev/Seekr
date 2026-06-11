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
import zipfile
from pathlib import Path
from typing import Iterable, Iterator, Tuple

log = logging.getLogger("seekr.zipstream")

CHUNK_SIZE = 64 * 1024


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
    members: Iterable[Tuple[str, Path]],
    chunk_size: int = CHUNK_SIZE,
) -> Iterator[bytes]:
    """Yield a ZIP archive of ``members`` as byte chunks.

    ``members`` is an iterable of (arcname, source_path). Files that can't
    be opened are skipped (logged) — the check happens before the entry is
    started, because a member can't be cleanly abandoned mid-archive.
    An empty member list still yields a valid (empty) archive.
    """
    buf = _StreamBuffer()
    with zipfile.ZipFile(
        buf, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True,
    ) as zf:
        for arcname, path in members:
            try:
                src = open(path, "rb")
            except OSError as exc:
                log.warning("skipping unreadable file %s: %s", path, exc)
                continue
            with src:
                info = zipfile.ZipInfo.from_file(path, arcname)
                with zf.open(info, mode="w") as dest:
                    while True:
                        chunk = src.read(chunk_size)
                        if not chunk:
                            break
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
