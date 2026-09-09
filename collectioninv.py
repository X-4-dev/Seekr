"""collectioninv.py - observing the music collection, and nothing else.

Walks one artist directory and reports what is on disk: the album folders, the
tags on a sample file from each, a cheap change signature, and the file
manifest. It makes no HTTP calls, touches no database, and does no matching —
those are `collectionscan.py`'s job, server-side.

That split is the point. This module is COPIED INTO BOTH IMAGES by the
Dockerfiles (the pattern `pathsafe.py` and `matching.py` already use), because
the parse has to happen next to the files: duration comes from the decoded
audio header rather than a tag, and ID3v1/APEv2 live at the file *tail*, so
reading a file head over HTTP would parse some albums wrong in silence — and
would cost one request per file rather than one per artist directory.

Everything here was moved verbatim out of the `seekr` CLI. Do not "tidy" it:
the behaviour is load-bearing and was validated against the real collection.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

#: Audio the collection may hold. The scanner's definition of "this directory
#: is an album" rests on it: a folder with none of these is not an album, no
#: matter what else it contains.
MUSIC_EXTENSIONS = frozenset({
    ".mp3", ".flac", ".m4a", ".ogg", ".opus",
    ".wav", ".aiff", ".wv", ".ape",
})


def contains_audio_files(path: Path) -> bool:
    try:
        for candidate in path.rglob("*"):
            if candidate.is_file() and candidate.suffix.lower() in MUSIC_EXTENSIONS:
                return True
    except (PermissionError, OSError):
        pass
    return False


def first_audio_file(album_dir: Path) -> Optional[Path]:
    try:
        candidates = sorted(
            p for p in album_dir.iterdir()
            if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS
        )
        return candidates[0] if candidates else None
    except (PermissionError, OSError):
        return None


def album_signature(album_dir: Path) -> Optional[tuple[int, int, int]]:
    """A cheap content signature for an album directory: the (count, total
    size, newest mtime-ns) of the audio files under it, recursing into disc
    subdirectories the same way contains_audio_files does. Returns None when
    the directory holds no audio — which doubles as the "skip this directory"
    signal, so it replaces a separate contains_audio_files check.

    Catches what the incremental scan cares about: re-tagging bumps a file's
    mtime (and usually its size), and adding/removing/replacing tracks moves
    the count or total size. Only a same-count/same-size/same-mtime swap slips
    through, which is negligible in practice."""
    count = 0
    total_size = 0
    max_mtime = 0
    try:
        for candidate in album_dir.rglob("*"):
            if not (candidate.is_file()
                    and candidate.suffix.lower() in MUSIC_EXTENSIONS):
                continue
            try:
                st = candidate.stat()
            except (PermissionError, OSError):
                continue
            count += 1
            total_size += st.st_size
            if st.st_mtime_ns > max_mtime:
                max_mtime = st.st_mtime_ns
    except (PermissionError, OSError):
        pass
    if count == 0:
        return None
    return (count, total_size, max_mtime)


def read_album_files(album_dir: Path) -> list:
    """Every regular file under album_dir as (relpath, size, mtime), relpath
    POSIX and relative to album_dir, sorted by relpath. This is the twin of the
    server's storage._walk: all files ride along (not just audio), symlinks are
    skipped so a planted link can't smuggle in outside files, and the sort fixes
    the member order the audition/loose-file endpoints index."""
    out: list = []
    for dirpath, dirnames, filenames in os.walk(album_dir, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            out.append((
                p.relative_to(album_dir).as_posix(), st.st_size, st.st_mtime,
            ))
    out.sort(key=lambda t: t[0])
    return out
