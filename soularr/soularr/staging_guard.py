"""
Pre-beets staging guard: remove surplus audio files from a staged album folder.

move_files_to_import_folder enforces only that every EXPECTED file is present
(importer.py's completeness check). It never checks that nothing UNEXPECTED is
there. Several paths put extra audio in a staging folder:

  - slskd renames on write-conflict rather than overwriting, leaving
    "<stem>_<DateTime.Ticks><ext>" orphans in the download dir;
  - source folders are keyed on only the LAST segment of the remote path, so two
    peers' folders (or two albums) with the same basename merge into one local dir
    -- and that dir can BE the staging dir, which is why cleanup_source_dirs
    carries an explicit `rm_dir == import_folder_fullpath` guard;
  - a rolled-back attempt can leave files behind when its rmdir finds the folder
    non-empty, and the staging path is deterministic and reused (exist_ok=True).

beets weights unmatched_tracks at 99.0 against a strong_rec_thresh of 0.18, so a
single surplus file is enough to force quiet_fallback: skip and park the whole
album in needs-review for manual cleanup.

The guard is deliberately conservative. album_data["files"] carries the exact
tracked set, so a surplus file is identified EXACTLY rather than heuristically;
hashing and name normalisation only decide whether it is safe to remove. A file is
quarantined only when it is provably redundant -- its name normalises onto a kept
file, or its bytes are identical to one. Anything else is logged and left in place,
so the album behaves exactly as it does today. Non-audio files are never touched:
beets ignores them and they carry no unmatched-track penalty.
"""
import os
import re
import shutil
import hashlib
import logging

import soularr
from soularr.beets_import import _is_audio
from soularr.importer import TICKS_PATTERN

logger = logging.getLogger("soularr")

# slskd's write-conflict rename ("<stem>_<DateTime.Ticks><ext>", see importer) and
# the generic "<stem> (N)<ext>" copy suffix.
_TICKS_SUFFIX_RE = re.compile("_" + TICKS_PATTERN + "$")
_COPY_SUFFIX_RE = re.compile(r" \(\d+\)$")

_HASH_CHUNK = 1024 * 1024


def _normalise(basename):
    """Strip collision/copy suffixes so 'song_639...flac' normalises to 'song.flac'."""
    stem, dot, ext = basename.rpartition(".")
    if not dot:
        stem, ext = basename, ""
    stem = _TICKS_SUFFIX_RE.sub("", stem)
    stem = _COPY_SUFFIX_RE.sub("", stem)
    return stem + ("." + ext if ext else "")


def _digest(path):
    """SHA-256 of a file, or None if it cannot be read."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _quarantine(path, staging_folder, quarantine_dir):
    """
    Move `path` under quarantine_dir/<album folder>/, never overwriting an existing
    file there (two albums can produce the same orphan basename). Returns True on a
    completed move. Best-effort: any OS error leaves the file in place.
    """
    album = os.path.basename(os.path.normpath(staging_folder))
    dest_dir = os.path.join(quarantine_dir, album)
    name = os.path.basename(path)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, name)
        if os.path.exists(dest):
            stem, dot, ext = name.rpartition(".")
            if not dot:
                stem, ext = name, ""
            n = 1
            while os.path.exists(dest):
                dest = os.path.join(dest_dir, f"{stem}.{n}" + ("." + ext if ext else ""))
                n += 1
        shutil.move(path, dest)
        return True
    except OSError:
        logger.exception("Could not quarantine %s; leaving it in the staging folder.", path)
        return False


def sweep_staging_folder(album_data, staging_folder, quarantine_dir):
    """
    Remove provably-redundant surplus audio from `staging_folder` before beets runs.

    Returns (removed, left_alone): lists of paths that were quarantined and of
    surplus files the guard was not confident enough to touch. An empty/falsy
    `quarantine_dir` is log-only mode -- surplus is still detected and reported, but
    nothing is moved.

    Never raises. This runs on a successfully staged album; a guard that was only
    meant to tidy the folder must never be the reason an album fails to import.
    """
    removed, left_alone = [], []
    try:
        entries = os.listdir(staging_folder)
    except OSError:
        return removed, left_alone

    # The exact tracked set, including files a prior beets run already consumed --
    # those are still part of this album, so a variant of one is a dupe, not an
    # unknown extra.
    expected = {os.path.basename(f["import_path"])
                for f in album_data.get("files", []) if f.get("import_path")}
    expected_norm = {_normalise(n) for n in expected}

    surplus = sorted(
        n for n in entries
        if n not in expected
        and _is_audio(n)
        and os.path.isfile(os.path.join(staging_folder, n))
    )
    if not surplus:
        return removed, left_alone

    # Sizes of the kept files, for the byte-identical check. Hash only when a size
    # matches, so the common case costs a stat and nothing more.
    kept_by_size = {}
    for name in expected:
        path = os.path.join(staging_folder, name)
        try:
            kept_by_size.setdefault(os.path.getsize(path), []).append(path)
        except OSError:
            continue

    # Digests of KEPT files, computed at most once each. Several surplus files can
    # collide on the same size (a multi-disc rip of identical-length tracks, or one
    # track left behind by several rolled-back attempts), and without this the same
    # kept track is re-hashed in full for every one of them.
    kept_digests = {}

    def _kept_digest(path):
        if path not in kept_digests:
            kept_digests[path] = _digest(path)
        return kept_digests[path]

    for name in surplus:
        path = os.path.join(staging_folder, name)
        reason = None
        if _normalise(name) in expected_norm:
            # _normalise strips two different suffixes, so name the one that
            # actually matched — an operator reading this log is trying to work
            # out where the file came from, and "slskd write-conflict rename" for
            # a " (2)" copy suffix sends them looking at the wrong thing.
            stem = name.rpartition(".")[0] or name
            reason = (
                "name collides with a tracked track (slskd write-conflict rename)"
                if _TICKS_SUFFIX_RE.search(stem)
                else "name collides with a tracked track (copy suffix)"
            )
        else:
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size in kept_by_size:
                digest = _digest(path)
                if digest is not None and any(
                    _kept_digest(k) == digest for k in kept_by_size[size]
                ):
                    reason = "byte-identical to a tracked track"
        if reason is None:
            logger.warning(
                "Unexpected extra file in staging folder, leaving it in place: %s "
                "(album will import or park exactly as it would have)", path,
            )
            left_alone.append(path)
            continue
        if not quarantine_dir:
            logger.info("Surplus file detected (quarantine disabled): %s - %s", path, reason)
            removed.append(path)
            continue
        if _quarantine(path, staging_folder, quarantine_dir):
            logger.info("Quarantined surplus file: %s - %s", path, reason)
            removed.append(path)

    if removed or left_alone:
        logger.info(
            "Staging guard on %s: %d surplus file(s) removed, %d left in place.",
            staging_folder, len(removed), len(left_alone),
        )
    return removed, left_alone
