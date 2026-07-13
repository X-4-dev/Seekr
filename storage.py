"""Storage backends for the owned music collection.

The web serving layer (album/discography downloads and in-browser audition)
reads the collection through a Storage backend instead of touching the
filesystem directly. Today the only backend is :class:`LocalStorage`, which
serves a local read-only mount exactly as the code always has; a later
``RemoteStorage`` will proxy a collection host reached over the tailnet
without any change to the routes. A backend answers two questions:

* **what files make up an album / discography** — the listing, returned as
  :class:`Member` tuples that already carry each file's size (and mtime), so
  size previews and Range responses never need a separate ``stat`` (and a
  remote backend never needs a per-file round-trip); and
* **how to read a byte range of one file** — :meth:`Storage.open`, the single
  choke point every download and stream funnels its bytes through.

The DB stores album paths **root-relative** (``albums.path``), so a member's
``relpath`` is the stable locator both backends share; only the byte source
differs.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple, Optional, Protocol

import pathsafe
import settings as settings_catalog

log = logging.getLogger("seekr.storage")

_CHUNK = 64 * 1024


class Member(NamedTuple):
    """One file of an owned album, resolved for serving.

    ``arcname`` is the download/zip entry name (its prefix depends on whether
    the file is served as part of a single album or a whole discography);
    ``relpath`` is the POSIX path relative to the collection root that locates
    the bytes; ``size``/``mtime`` are captured at listing time so no ``stat``
    is needed at serve time.
    """

    arcname: str
    relpath: str
    size: int
    mtime: float


class Storage(Protocol):
    """Read access to the owned collection, backend-agnostic."""

    def list_album(self, album: dict) -> list[Member]:
        """Members of one owned album, or ``[]`` when it isn't downloadable."""
        ...

    def list_artist(
        self, albums: Iterable[dict]
    ) -> tuple[list[Member], int]:
        """(members, located-album-count) across an artist's owned albums,
        deduping collaboration rows that share a directory."""
        ...

    def open(
        self, relpath: str, offset: int = 0, length: Optional[int] = None
    ) -> Iterator[bytes]:
        """Yield up to ``length`` bytes of ``relpath`` starting at ``offset``
        (``length=None`` reads to EOF). Raises ``OSError`` if the file can't
        be opened, so a ZIP stream can skip a vanished member."""
        ...


class LocalStorage:
    """Serves the collection from a local directory tree (the read-only mount
    at ``SEEKR_MUSIC_ROOT``). This is the historical behavior, unchanged."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def album_dir(self, album: dict) -> Optional[Path]:
        """Resolve an album row to its directory under the root, or ``None``
        when it isn't downloadable (not owned, no scan-reported path, the dir
        vanished, or a traversal attempt). The traversal checks repeat the
        API's write-time validation as defense in depth — a hostile value here
        means a tampered DB row, hence the warning."""
        rel = album.get("path")
        if not (album.get("owned") and rel):
            return None
        if not pathsafe.is_safe_rel(rel):
            log.warning("refusing suspicious album path: %r", rel)
            return None
        resolved = pathsafe.resolve_under(self.root, rel)
        if resolved is None:
            log.warning("album path escapes music root: %r", rel)
            return None
        if not resolved.is_dir():
            return None
        return resolved

    def list_album(self, album: dict) -> list[Member]:
        album_dir = self.album_dir(album)
        if album_dir is None:
            return []
        # The album's own directory name is the arc prefix (year intact),
        # e.g. 'Animals (1977)/01 Pigs.flac'.
        prefix = album["path"].rsplit("/", 1)[-1]
        return _walk(self.root, album_dir, prefix)

    def list_artist(
        self, albums: Iterable[dict]
    ) -> tuple[list[Member], int]:
        members: list[Member] = []
        seen: set[Path] = set()
        count = 0
        for album in albums:
            album_dir = self.album_dir(album)
            if album_dir is None or album_dir in seen:
                continue
            seen.add(album_dir)
            count += 1
            # Discography arcnames carry the artist folder too, so the prefix
            # is the album's full stored path, e.g. 'Pink Floyd/Animals (1977)'.
            members.extend(_walk(self.root, album_dir, album["path"]))
        return members, count

    def open(
        self, relpath: str, offset: int = 0, length: Optional[int] = None
    ) -> Iterator[bytes]:
        path = pathsafe.resolve_under(self.root, relpath)
        if path is None:
            raise FileNotFoundError(relpath)
        # Open eagerly so an unreadable file raises here (letting a ZIP stream
        # skip it before the entry is started) rather than mid-iteration.
        fh = open(path, "rb")
        return _read_chunks(fh, offset, length)


def _walk(root: Path, album_dir: Path, prefix: str) -> list[Member]:
    """All regular files under ``album_dir`` as sorted :class:`Member`s.

    Everything in the folder rides along (cover art, cues, logs) — it's the
    user's own album dir. Symlinks are skipped so a planted link can't pull in
    files from outside the root. ``relpath`` is taken relative to ``root`` so
    it locates the bytes regardless of the arc ``prefix``."""
    members: list[Member] = []
    for dirpath, dirnames, filenames in os.walk(album_dir, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            within = p.relative_to(album_dir).as_posix()
            members.append(Member(
                arcname=f"{prefix}/{within}",
                relpath=p.relative_to(root).as_posix(),
                size=st.st_size,
                mtime=st.st_mtime,
            ))
    return members


def _read_chunks(fh, offset: int, length: Optional[int]) -> Iterator[bytes]:
    """Yield up to ``length`` bytes from ``fh`` starting at ``offset``.

    The ``length`` cap matches the Content-Length advertised from the listed
    size, so a file still being written to (a concurrent import/re-tag) can't
    overrun the declared length and kill the response mid-stream."""
    with fh:
        if offset:
            fh.seek(offset)
        remaining = length
        while remaining is None or remaining > 0:
            want = _CHUNK if remaining is None else min(_CHUNK, remaining)
            chunk = fh.read(want)
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


def get_storage(db) -> Optional[Storage]:
    """The active collection backend, or ``None`` when serving is disabled
    (no valid source configured — downloads/audition hidden, as when
    ``SEEKR_MUSIC_ROOT`` is blank). Resolved per request like the setting it
    reads, so a settings-page edit applies live.

    Phase 4 adds the ``SEEKR_COLLECTION_MODE`` branch selecting a remote
    backend; today this only ever returns a :class:`LocalStorage`.
    """
    raw = settings_catalog.resolve_typed(db, "SEEKR_MUSIC_ROOT")
    if not raw:
        return None
    root = Path(raw)
    if not (root.is_absolute() and root.is_dir()):
        return None
    return LocalStorage(root)
