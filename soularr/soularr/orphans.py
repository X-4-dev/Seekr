#!/usr/bin/env python
"""
On-demand cleanup of slskd write-conflict orphans and duplicate tracks.

Run INSIDE the Soularr container, while it is idle:

    docker exec -it soularr python -m soularr.orphans              # scan (read-only)
    docker exec -it soularr python -m soularr.orphans --clean      # quarantine dupes
    docker exec -it soularr python -m soularr.orphans --needs-review-only --clean

slskd (C#) never overwrites: when the destination path already exists it writes
"<stem>_<DateTime.Ticks><ext>" instead. Soularr used to address downloads only by
their exact remote basename, so those renames went unnoticed -- the album failed to
stage, was re-downloaded into the same folder, and collided again, leaving another
orphan each pass. The live fixes (adoption at staging, orphan removal on failure
cleanup, and the pre-import staging guard) stop new litter accumulating, but they do
nothing about what is already on disk.

This tool sweeps that backlog:

  - the slskd download dir, where orphans sit beside the tracked files;
  - needs_review_dir, where albums already parked for manual import carry the
    surplus tracks that got them parked -- clean them here, then re-drive them
    through `python -m soularr.review`.

Unlike the staging guard this has no tracked file set to compare against, so
redundancy is judged strictly WITHIN a folder: two audio files are redundant when
their names normalise to the same thing (after stripping slskd's ticks suffix and a
"(N)" copy suffix) or when their bytes are identical. A lone ticks-renamed file with
no sibling is NOT redundant -- it is the only copy of that track, and the import path
adopts it anyway.

This tool never deletes. Files are moved into the quarantine dir ([Import]
dupe_quarantine_dir) so a wrong call is always recoverable. Scanning is the default;
removal requires an explicit --clean. (The quarantine is not permanent: reaper.py
clears entries older than [Maintenance] reap_min_age, so "recoverable" means
recoverable for that long, not for ever.)
"""
import os
import sys
import shutil
import logging
import argparse

import soularr
from soularr.staging_guard import _normalise, _is_audio, _digest, _TICKS_SUFFIX_RE

logger = logging.getLogger("soularr")


def _keeper_rank(path):
    """
    Sort key picking the best file to keep from a redundant group: prefer a name with
    no collision suffix (i.e. one that normalises to itself), then a file whose age
    we could actually read, then the oldest copy -- the original download, before the
    retries that collided with it. The group's first entry is kept; every other entry
    is quarantined.

    An unreadable mtime used to be recorded as float("inf"), which sorted the file
    LAST and so made it the one quarantined -- moving the file we know least about,
    on the strength of a stat we could not perform. It ranks first now: keep what
    cannot be assessed, move what can. (Quarantine is recoverable, so this was never
    destructive, only backwards.)

    `known` is a separate component rather than a sentinel mtime deliberately.
    Writing float("-inf") would rank it the same way, but by claiming the file is
    the oldest -- encoding "unknown" as a plausible value, which is the shape of
    every real defect found in this codebase. Unknown-ness outranking age is the
    actual rule, so the tuple says so.
    """
    name = os.path.basename(path)
    try:
        mtime, known = os.path.getmtime(path), True
    except OSError:
        mtime, known = 0.0, False
    # Ascending sort: False (0) before True (1), so unassessable files rank first
    # within their suffix class; among assessable ones, mtime still decides.
    return (_normalise(name) != name, known, mtime, name)


def find_redundant(folder):
    """
    Group the redundant audio files in `folder`.

    Returns [(keeper, [loser, ...]), ...] -- one entry per group that actually has
    something to remove. Groups are formed by normalised name first, then by content
    digest, so two copies under unrelated names are still caught. Folders with
    nothing redundant yield an empty list.

    Raises OSError when the folder exists but cannot be listed; a folder that is
    simply absent yields []. sweep_folders converts the former into a visible
    count, because "[] — nothing redundant here" is otherwise indistinguishable
    from "this folder was never actually looked at".
    """
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    paths = [os.path.join(folder, n) for n in sorted(names)
             if _is_audio(n) and os.path.isfile(os.path.join(folder, n))]
    if len(paths) < 2:
        return []

    # Pass 1: normalised name. "song_639....flac" and "song.flac" collapse together.
    by_key = {}
    for path in paths:
        by_key.setdefault(_normalise(os.path.basename(path)), []).append(path)

    # Pass 2: identical bytes under unrelated names. Only files that are still alone
    # after pass 1 are considered, and only when a size collision makes it plausible,
    # so the hashing cost stays proportional to genuine suspicion.
    singles = [group[0] for group in by_key.values() if len(group) == 1]
    by_size = {}
    for path in singles:
        try:
            by_size.setdefault(os.path.getsize(path), []).append(path)
        except OSError:
            continue
    for same_size in by_size.values():
        if len(same_size) < 2:
            continue
        by_digest = {}
        for path in same_size:
            digest = _digest(path)
            if digest is not None:
                by_digest.setdefault(digest, []).append(path)
        for digest, dupes in by_digest.items():
            if len(dupes) < 2:
                continue
            # Fold these into one group and drop their singleton entries.
            for path in dupes:
                by_key.pop(_normalise(os.path.basename(path)), None)
            by_key["digest:" + digest] = dupes

    groups = []
    for group in by_key.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=_keeper_rank)
        groups.append((ordered[0], ordered[1:]))
    return groups


def _quarantine(path, folder, quarantine_dir):
    """Move `path` under quarantine_dir/<folder name>/, never overwriting."""
    dest_dir = os.path.join(quarantine_dir, os.path.basename(os.path.normpath(folder)))
    name = os.path.basename(path)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, name)
        n = 1
        while os.path.exists(dest):
            stem, dot, ext = name.rpartition(".")
            if not dot:
                stem, ext = name, ""
            dest = os.path.join(dest_dir, f"{stem}.{n}" + ("." + ext if ext else ""))
            n += 1
        shutil.move(path, dest)
        return True
    except OSError:
        logger.exception("Could not quarantine %s", path)
        return False


def strip_ticks_suffixes(folder):
    """
    Rename every "<stem>_<Ticks><ext>" under `folder` back to "<stem><ext>".
    Returns how many files were renamed.

    Run AFTER the redundant copies have been quarantined: what is left carrying
    the suffix is then the only copy of its track, and the name the peer shared
    is what beets and the review queue should see. A clean name that is already
    taken is never overwritten -- that file stays suffixed, and it is the
    redundancy sweep's business, not this one's. Only the ticks suffix is
    stripped: a " (N)" copy suffix can be part of a real title.
    """
    renamed = 0
    for root, _dirs, files in os.walk(folder):
        for name in sorted(files):
            stem, dot, ext = name.rpartition(".")
            if not dot:
                stem, ext = name, ""
            clean_stem = _TICKS_SUFFIX_RE.sub("", stem)
            if clean_stem == stem or not clean_stem:
                continue
            clean = clean_stem + ("." + ext if ext else "")
            src, dst = os.path.join(root, name), os.path.join(root, clean)
            if os.path.lexists(dst):
                continue
            try:
                # os.rename, not os.replace: on POSIX both overwrite, so the
                # lexists check above is the guard; rename at least refuses on
                # Windows if something lands in the gap.
                os.rename(src, dst)
            except OSError:
                logger.warning("Could not strip the ticks suffix from %s", src,
                               exc_info=True)
                continue
            renamed += 1
    return renamed


def sweep_folders(roots, quarantine_dir, apply=False):
    """
    Walk each root's album folders and report (optionally quarantine) redundant audio.

    `roots` are directories whose immediate children are album folders (the slskd
    download dir, needs_review_dir); each root is also scanned itself, since loose
    downloads land directly in the download dir. Returns a report dict with
    "folders", "redundant" (files identified), "moved" (files actually
    quarantined -- always 0 when apply is False) and "unreadable" (folders that
    could not be listed, so were never examined).

    A folder that cannot be read is counted, logged and skipped rather than
    silently treated as clean: the whole output of this tool is "here is what is
    left to clean up", and a folder nobody could look at must not be reported as
    having nothing in it.
    """
    report = {"folders": 0, "redundant": 0, "moved": 0, "unreadable": 0}
    seen = set()
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        candidates = [root]
        try:
            candidates += [os.path.join(root, n) for n in sorted(os.listdir(root))
                           if os.path.isdir(os.path.join(root, n))]
        except OSError:
            # Not counted here: `candidates` still holds the root itself, and
            # find_redundant(root) below fails on the same os.listdir, which is
            # where this root gets its single entry in the tally.
            logger.warning("Could not list %s; its album folders were not swept.",
                           root, exc_info=True)
        for folder in candidates:
            real = os.path.realpath(folder)
            if real in seen:
                continue
            seen.add(real)
            try:
                groups = find_redundant(folder)
            except OSError:
                logger.warning("Could not read %s; skipping it.", folder, exc_info=True)
                report["unreadable"] += 1
                continue
            if not groups:
                continue
            report["folders"] += 1
            for keeper, losers in groups:
                report["redundant"] += len(losers)
                logger.info("%s", folder)
                logger.info("    keep    %s", os.path.basename(keeper))
                for loser in losers:
                    logger.info("    %s %s",
                                "MOVE   " if apply else "would  ", os.path.basename(loser))
                    if apply and _quarantine(loser, folder, quarantine_dir):
                        report["moved"] += 1
    return report


def main():
    """Entry point for `python -m soularr.orphans`. Loads config.ini exactly as the
    daemon does, so the directories cannot drift from the running instance."""
    parser = argparse.ArgumentParser(
        description="Find (and optionally quarantine) slskd write-conflict orphans "
                    "and duplicate tracks left in the download / needs-review dirs.")
    parser.add_argument("--clean", action="store_true",
                        help="actually move redundant files to the quarantine dir "
                             "(default is a read-only scan)")
    parser.add_argument("--needs-review-only", action="store_true",
                        help="restrict the sweep to needs_review_dir, so the manual "
                             "backlog can be cleaned and re-driven through "
                             "`python -m soularr.review`")
    args, _ = parser.parse_known_args()

    cli = soularr.parse_args()
    soularr.setup_file_paths(cli)
    cfg = soularr.load_and_validate_config()
    soularr.load_settings(cfg)

    roots = [soularr.needs_review_dir]
    if not args.needs_review_only:
        # Both the peer folders and the staging area below them: sweep_folders only
        # descends one level, and staged albums sit two levels under download_dir.
        roots.insert(0, soularr.slskd_download_dir)
        roots.insert(1, os.path.join(soularr.slskd_download_dir,
                                     soularr.importer.STAGING_SUBDIR))
    quarantine_dir = soularr.dupe_quarantine_dir or "/data/dupes"

    if args.clean:
        logger.info("Quarantining redundant files into %s", quarantine_dir)
    else:
        logger.info("Scan only - re-run with --clean to quarantine what it finds.")

    report = sweep_folders(roots, quarantine_dir, apply=args.clean)
    logger.info(
        "%d folder(s) with redundant audio, %d file(s) identified, %d moved.",
        report["folders"], report["redundant"], report["moved"],
    )
    if report["unreadable"]:
        # Not an all-clear: these were never examined, so the counts above are a
        # lower bound, not the answer.
        logger.warning(
            "%d folder(s) could not be read and were NOT swept — the counts above "
            "are a lower bound. See the warnings for which.", report["unreadable"],
        )
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
