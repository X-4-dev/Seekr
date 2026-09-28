"""
Periodic reclamation of the storage the import pipeline leaves behind.

Seven things accumulate for ever without an operator emptying them by hand:

  1. `duplicates_dir` — whole albums beets refused because the library ALREADY
     holds the release. Nothing reviews these, and nothing ever deletes them.
  2. `discard_dir` — whole albums the `discard_weak` beets plugin judged not
     worth a human's review and filed here instead of deleting outright. Swept
     on its OWN, longer window ([Import] discard_retention_days, default 14
     days), not the shared reap_min_age: that window is the only thing standing
     between a wrong discard threshold and permanently lost albums, and a day
     is not a safety net. Unlike `needs_review_dir` below this IS in scope —
     one is a human work queue, the other is a bin with a retention window.
  3. `dupe_quarantine_dir` — surplus audio the staging guard and orphans.py pull
     out of an album before importing it. Moved rather than deleted so a wrong
     call is recoverable; recoverable for ever is a leak.
  4. Album folders sitting untracked in the slskd download dir — a crash before
     the journal write, slskd's "_<Ticks>" write-conflict rename, leftovers from
     an abandoned run. `tasks.discover_untracked_folders` finds them, but only
     when an operator asks for a force import.
  5. slskd's INCOMPLETE dir: partial files no live transfer is writing, and the
     empty `<peer>/<remote folder>` directories slskd leaves behind for ever.
     Swept only where the operator has mounted that volume in and set
     `[Slskd] incomplete_dir`; it is not visible to Soularr by default.
  6. Audio-free `.staging/<album_id>/` dirs nothing claims — the cover/nfo/cue/log
     an import left when its own clean-up did not run.
  7. `.staging/<album_id>/` dirs that still hold AUDIO but that nothing owns.
     Salvaged through beets like an untracked download, never deleted outright.

This module is the ONLY code in Soularr that deletes audio without an operator
asking, so it is built to refuse rather than to guess:

  - every deletion goes through `utils._safe_to_delete`, which will not remove a
    configured directory, anything containing one, a mount point, or a root;
  - an entry whose age cannot be read is KEPT and counted as an error. Unknown
    must never become a plausible value, and here the plausible value ("mtime 0,
    so ancient") deletes an album;
  - `needs_review_dir` is deliberately out of scope. Those albums are NOT in the
    library — deleting them is data loss, not cleanup;
  - the download dir is swept only when beets is available to salvage first, and
    only a folder beets actually refused is removed;
  - a directory that cannot be listed is an ERROR, never a clean zero. Absent
    (FileNotFoundError) is the only real empty answer.

Like `tasks`, `service()` is non-blocking: the work runs on a thread this module
owns, because the caller is the daemon's poll loop and a pass can last hours.
"""
import os
import time
import shutil
import logging
import threading

import soularr

logger = logging.getLogger("soularr")

_lock = threading.Lock()
_worker = None
# Wall clock of the last pass STARTED, or None when none has run in this process.
# None means the first service() call sweeps: an operator restarting a stack that
# has been filling up should not wait a whole interval for the first clean-up.
_last_reap_at = None
_last_result = None


def reset():
    """Clear module state. For the test suite and a fresh daemon start."""
    global _worker, _last_reap_at, _last_result
    with _lock:
        _worker = None
        _last_reap_at = None
        _last_result = None


def _visible(names):
    """Sorted entry names, minus dotfiles.

    A dot-named entry is not this pipeline's to delete: the repo's `.gitkeep`
    placeholders, a `.nomedia`, a Syncthing `.stfolder` marker. The reaper used
    to remove them once they aged past reap_min_age, and count a 0-byte
    `.gitkeep` as "1 duplicate album" in the pass summary (config drive
    2026-09-28, F-17). `.staging`, the one dot-dir the pipeline owns, has its own
    passes (reap_staging_residue, salvage_staged_orphans) that list INSIDE it.

    Soularr's own folder names never start with a dot (sanitize_folder_name
    strips it), but slskd's download folders are named by the PEER, so a
    ".38 Special - ..." download left as residue is skipped too. That is the
    safe direction -- kept, never deleted -- and costs only its disk space.
    """
    return sorted(name for name in names if not name.startswith("."))


def _newest_mtime(path):
    """
    Newest mtime anywhere in `path`, or **None when it could not be read**.

    None is not zero. Zero reads as "the epoch", i.e. older than any cutoff, so a
    stat we could not perform would authorise the deletion of the very entry we
    know least about. Callers keep a None and count an error instead.

    Whole-tree rather than the top level: a multi-disc album's audio sits in
    CD1/CD2 subfolders, and the parent's own mtime stops changing once the last
    subfolder is created — which would age a still-downloading album out early.
    """
    newest = None
    try:
        newest = os.path.getmtime(path)
    except OSError:
        return None
    if not os.path.isdir(path):
        return newest
    try:
        for root, dirs, files in os.walk(path, onerror=_raise):
            for name in dirs + files:
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(root, name)))
                except FileNotFoundError:
                    # Vanished between the listing and the stat. Nothing about
                    # the entry's age is unknowable because of it.
                    continue
                except OSError:
                    return None
    except OSError:
        return None
    return newest


def _raise(error):
    """os.walk swallows errors by default; this turns them back into failures."""
    raise error


def _tree_size(path):
    """
    Bytes `path` occupies, best-effort. Reported to the operator only, so a file
    that cannot be stat'ed is skipped rather than failing the deletion — an
    under-count in a log line is not a reason to leave crud on disk.
    """
    total = 0
    try:
        if not os.path.isdir(path):
            return os.path.getsize(path)
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _remove(path, purpose):
    """
    Delete one entry. Returns the bytes reclaimed, or None if nothing was removed.

    The size is measured BEFORE the delete for the obvious reason, and the guard
    is consulted before that: `_safe_to_delete` logs its own refusal, so a None
    here is always already explained in the log.
    """
    if not soularr._safe_to_delete(path):
        return None
    size = _tree_size(path)
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except FileNotFoundError:
        # Already gone — the outcome we wanted, and not something to report as
        # reclaimed space that never existed.
        return 0
    except OSError:
        logger.exception("Reaper: could not remove the %s entry %s.", purpose, path)
        return None
    logger.info("Reaper: removed the %s entry %s (%.1f MB).",
                purpose, path, size / 1_000_000)
    return size


def reap_directory_contents(root, cutoff, purpose):
    """
    Delete every entry directly inside `root` whose newest mtime predates `cutoff`.

    The CONTENTS only: `root` itself is a configured directory the pipeline keeps
    filing into, so it survives even a sweep that empties it. Handles files as
    well as folders — duplicates_dir holds albums, dupe_quarantine_dir holds
    loose surplus tracks.

    Returns {"removed", "bytes", "errors"}. An unset or absent root is a clean
    zero; a root that exists but cannot be listed is one error and no deletions,
    because "[] — nothing to reap" is otherwise indistinguishable from "this
    directory was never actually looked at".
    """
    report = {"removed": 0, "bytes": 0, "errors": 0}
    if not root:
        return report
    try:
        names = _visible(os.listdir(root))
    except FileNotFoundError:
        return report
    except OSError:
        logger.exception(
            "Reaper: could not list the %s directory %s; nothing was reclaimed "
            "from it this pass.", purpose, root)
        report["errors"] += 1
        return report
    for name in names:
        path = os.path.join(root, name)
        newest = _newest_mtime(path)
        if newest is None:
            logger.warning(
                "Reaper: could not read the age of the %s entry %s; keeping it. "
                "An entry we cannot assess is never one we delete.", purpose, path)
            report["errors"] += 1
            continue
        if newest > cutoff:
            continue
        size = _remove(path, purpose)
        if size is None:
            report["errors"] += 1
            continue
        report["removed"] += 1
        report["bytes"] += size
    return report


def reap_empty_dirs(root, cutoff):
    """
    Delete every directory under `root` that holds no files at all and whose
    newest mtime predates `cutoff`. Returns {"removed", "errors"}.

    Written for slskd's incomplete dir. slskd puts a partial transfer in
    `<incomplete>/<peer>/<remote folder>/` and moves the finished file out to the
    download dir, but never removes the two directories it made — they are still
    there years later, one pair per album this stack has ever downloaded.

    Two things make this the mildest sweep in the module. It only ever considers
    a directory holding NO FILES anywhere beneath it, so there is nothing in one
    to lose; and it removes them with **`os.rmdir`, never `shutil.rmtree`**.
    rmdir fails on a directory that is not empty, which means the OS re-checks
    the emptiness claim at the instant of deletion rather than trusting a walk
    that finished some time earlier. slskd is writing into this tree the whole
    time a pass runs, so that claim genuinely does expire — and with rmdir the
    sweep is structurally incapable of destroying a byte, however wrong the walk.

    `root` itself is never removed, however empty the pass leaves it: slskd goes
    on writing into it, so removing it is an outage rather than a clean-up. No
    bytes are reported because there are none — this reclaims inodes and tidiness,
    and a "0.00 GB" column would only mislead.

    An unset root is a clean zero — the shipped default, and what every install
    that has not been given the mount looks like. A root that was SET and is not
    there is a zero too, but a warned one: nothing failed, yet a path the
    operator named and that does not exist means the mount was never added, and
    the sweep would otherwise do nothing for ever while looking healthy. A root
    that exists and cannot be read is an ERROR: reported as a zero it would be
    indistinguishable from a directory that is actually tidy, which is how a
    leak stays invisible.
    """
    report = {"removed": 0, "errors": 0}
    if not root:
        return report
    if not os.path.exists(root):
        # Not an error — nothing failed — but not silence either. Unlike the
        # other roots, this one is only ever set deliberately, and a path that
        # was named and is not there means the bind mount was never added. The
        # sweep would then do nothing whatsoever, for ever, looking healthy.
        logger.warning(
            "Reaper: the configured incomplete dir %s does not exist, so its "
            "empty directories are not being cleared. It is a separate volume "
            "from the download dir — check that it is mounted into this "
            "container at that path.", root)
        return report
    _sweep_empty(root, cutoff, soularr.protected_dirs(), report)
    return report


def _sweep_empty(path, cutoff, protected, report):
    """
    Depth first, one directory. Removes every file-free directory INSIDE `path`
    and returns `(file_free, newest)` for `path` itself, so its caller can decide
    about it in turn.

    `file_free` is True only when nothing under `path` is a file — and **None
    when that could not be established**, which the caller treats exactly as
    False. Same rule as `_holds_audio`: "we could not look inside" must never
    come back wearing the clothes of "there is nothing inside", because here that
    is the reading that deletes it.

    `newest` is read BEFORE anything below is touched, and that ordering is the
    whole reason this returns it rather than letting the caller stat the child
    itself. Removing an entry from a directory updates that directory's own
    mtime to now, so a parent emptied by this very pass would read as brand new,
    fail its own cutoff, and survive — and so would its parent, one retention
    window per level. The peer directories, which are the ones that actually
    accumulate, would essentially never be collected.

    Depth-first for the same reason: a top-down walk sees `<peer>` while it still
    contains `<remote folder>` and can only ever free the deepest level per pass.

    A configured directory somebody has nested in this tree is skipped SILENTLY
    and makes its parent ineligible too. It is an odd layout, not a broken one,
    and refusing it loudly would bill the operator an error on every pass for ever.
    """
    newest = _newest_mtime(path)
    try:
        names = sorted(os.listdir(path))
    except FileNotFoundError:
        # Never created, or vanished under us. A real empty answer, and there is
        # nothing left to delete either way.
        return None, newest
    except OSError:
        logger.exception(
            "Reaper: could not list %s, so whether it is empty is unknown; "
            "keeping it and everything above it.", path)
        report["errors"] += 1
        return None, newest
    file_free = True
    for name in names:
        full = os.path.join(path, name)
        if not os.path.isdir(full) or os.path.islink(full):
            # A file — somebody's bytes, whatever its age, and reclaiming those
            # is a different decision from removing an empty shell. Or a symlink,
            # which is not followed: a link inside this tree would otherwise aim
            # the sweep at a directory that is none of its business.
            file_free = False
            continue
        if soularr._path_key(full) in protected:
            file_free = False
            continue
        child_free, child_newest = _sweep_empty(full, cutoff, protected, report)
        if not child_free:
            file_free = False
            continue
        if not _remove_empty_dir(full, child_newest, cutoff, report):
            file_free = False
    return file_free, newest


def _remove_empty_dir(path, newest, cutoff, report):
    """
    Remove one directory already known to hold no files. True when it is gone.

    False leaves the caller holding a directory that still exists, which is why
    the caller stops calling itself file-free on a False: a parent is only empty
    once every child actually went.
    """
    if newest is None:
        logger.warning(
            "Reaper: could not read the age of the empty directory %s; keeping "
            "it. An entry we cannot assess is never one we delete.", path)
        report["errors"] += 1
        return False
    if newest > cutoff:
        # slskd makes the folder before the first byte of the transfer lands, so
        # inside the window a starting download and a leftover shell look alike.
        return False
    if not soularr._safe_to_delete(path):
        # _safe_to_delete logs its own refusal, so this count is already explained.
        report["errors"] += 1
        return False
    try:
        os.rmdir(path)
    except FileNotFoundError:
        # Already gone: the outcome we wanted, and not ours to count.
        return True
    except OSError as error:
        # Reached most plausibly because something landed in the directory
        # between the walk and this call — which is exactly what rmdir is here to
        # refuse. Counted, because a directory that reports this every pass is
        # something the operator should see.
        logger.warning("Reaper: could not remove the empty directory %s: %s",
                       path, error)
        report["errors"] += 1
        return False
    logger.info("Reaper: removed the empty directory %s.", path)
    report["removed"] += 1
    return True


def _still_disposable(folders):
    """
    Of `folders`, the ones nothing has claimed or begun writing to SINCE the
    sweep discovered them. **None** when that cannot be established.

    Discovery happens once at the top of a pass that can then run for hours
    while the stack goes on claiming albums, so "nothing claimed this folder"
    is a fact with a shelf life. slskd downloads into
    `<download_dir>/<remote folder basename>`, and peers name folders the same
    way Soularr does, so a newly claimed album genuinely can land in the folder
    a stale one left behind — this codebase has been bitten by that collision
    before. Re-confirming immediately before the deletions closes the window.

    One query for the whole pass rather than one per folder: the sweep can face
    hundreds of folders and slskd is already the busiest thing in the stack.

    None rather than an empty set for a failure, and the caller deletes nothing
    on a None. Same rule discovery uses: without slskd's index there is no way
    to tell a finished folder from one being written into, and an empty set
    would be indistinguishable from "we checked and everything is safe".
    """
    index = soularr.fetch_downloads_index()
    if index is None:
        return None
    try:
        grab_list = soularr.load_grab_list(soularr.grab_list_file_path)
    except Exception:
        logger.exception("Reaper: the grab list could not be re-read.")
        return None
    busy = soularr.tasks._busy_folders(index)
    claimed = soularr.tasks._claimed_folders(grab_list)
    # The same key form tasks builds its two sets with, so the comparison is
    # between like and like.
    return {f for f in folders
            if os.path.normcase(os.path.normpath(f)) not in busy
            and os.path.normcase(os.path.normpath(f)) not in claimed}


def _holds_audio(path):
    """
    True if `path` contains audio, False if it provably does not, **None if that
    could not be established**.

    `tasks._has_audio` answers False on an OSError, which is right there — a
    folder it cannot read is one it skips. Here the same answer would mean "no
    audio, therefore disposable", so the failure has to be its own value. This is
    the same rule as `_newest_mtime` returning None: not-looked-at must never
    wear the clothes of a looked-at answer.
    """
    if not os.path.isdir(path):
        return soularr.beets_import._is_audio(os.path.basename(path))
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    for name in names:
        full = os.path.join(path, name)
        if os.path.isdir(full):
            nested = _holds_audio(full)
            if nested is None:
                return None
            if nested:
                return True
        elif soularr.beets_import._is_audio(name):
            return True
    return False


def discover_residue(cutoff):
    """
    Entries in the download dir that hold no audio at all and are older than
    `cutoff`. Returns (paths, errors).

    This is what is actually left to reclaim. `discover_untracked_folders`
    REQUIRES audio — deliberately, so it never hands beets an empty folder —
    which means nothing in Soularr ever looks at these again: the cue/log/jpg an
    import leaves behind once beets has moved the tracks out, and the folder an
    abandoned download left with nothing in it worth having.

    Configured directories nested inside the download dir (some installs put
    processed_dir and needs_review_dir there) and `.staging` are skipped
    SILENTLY rather than refused, or the operator would carry a permanent error
    count for a layout that is perfectly fine.
    """
    root = soularr.slskd_download_dir
    if not root:
        return [], 0
    protected = soularr.protected_dirs()
    try:
        names = _visible(os.listdir(root))
    except FileNotFoundError:
        return [], 0
    except OSError:
        logger.exception(
            "Reaper: could not list the download dir %s; no residue was "
            "reclaimed this pass.", root)
        return [], 1
    found, errors = [], 0
    for name in names:
        path = os.path.join(root, name)
        if soularr._path_key(path) in protected:
            continue
        audio = _holds_audio(path)
        if audio is None:
            logger.warning(
                "Reaper: could not read %s, so whether it still holds audio is "
                "unknown; keeping it.", path)
            errors += 1
            continue
        if audio:
            # Somebody's album — the salvage phase's business, not this one.
            continue
        newest = _newest_mtime(path)
        if newest is None:
            logger.warning(
                "Reaper: could not read the age of %s; keeping it.", path)
            errors += 1
            continue
        if newest > cutoff:
            # A download that has made its folder but not yet written a track
            # looks exactly like residue.
            continue
        found.append(path)
    return found, errors


def reap_untracked_downloads(grab_list, cutoff):
    """
    Two phases over the slskd download dir: salvage, then reclaim.

    **Phase 1 — salvage.** Every untracked album folder is offered to
    `tasks.import_untracked_folder`, exactly the path a force import uses.
    Discovery is `tasks.discover_untracked_folders`, deliberately not
    reimplemented: it is what excludes `.staging`, folders a grab_list entry
    claims, folders with a live transfer, folders with no audio, and folders
    written inside the quiet window — and what sweeps nothing at all when
    slskd's download index cannot be read.

    Nothing is deleted on the strength of an outcome here, and the reason is the
    outcome vocabulary. `import_untracked_folder` returns **"failed" only when
    the machinery broke** — beets crashed, or a relocation failed. An album beets
    genuinely REFUSED comes back "parked", by which point it is in
    needs_review_dir. So "failed" is the we-could-not-try case, and deleting on
    it would turn a missing `beet` binary into a verdict on every album in the
    download dir. It is left to be retried, which is also what the force-import
    path does with it.

    **Phase 2 — residue.** The entries `discover_residue` finds: no audio in
    them at all. Those are deleted once older than `cutoff`, behind one
    end-of-pass re-confirmation (see `_still_disposable`) that nothing has
    claimed or started writing to them while phase 1 was running — which can be
    hours.

    Residue is swept even with beets off: there is no audio in it, so there was
    never anything to salvage. `skipped` describes the SALVAGE phase only.
    """
    report = {"imported": 0, "parked": 0, "duplicate": 0, "discarded": 0,
              "failed": 0,
              "removed": 0, "bytes": 0, "errors": 0, "interrupted": False,
              "skipped": None}
    if soularr.tasks.snapshot()["state"] != soularr.tasks.IDLE:
        # Both sweeps work the same directory. Running them together means one
        # deletes what the other is midway through.
        logger.info("Reaper: a force import is in flight; leaving the download "
                    "dir to it this pass.")
        report["skipped"] = "force import in flight"
        return report

    if not soularr.use_beets:
        # No salvage attempt is possible, so no album folder may be touched.
        report["skipped"] = "beets disabled"
    else:
        folders = soularr.tasks.discover_untracked_folders(grab_list)
        if folders:
            logger.info(
                "Reaper: %d untracked album folder(s) to offer to beets.",
                len(folders))
        for folder in folders:
            if soularr.shutdown_event.is_set():
                report["interrupted"] = True
                return report
            # Re-confirm immediately before beets touches it. Discovery was a
            # snapshot, each import before this one can take minutes, and a
            # continuous stream keeps claiming the whole time -- a new album can
            # download into a folder of the same name. Force import never needed
            # this because it waits for a drained window; the reaper does not.
            still = _still_disposable([folder])
            if still is None:
                logger.warning(
                    "Reaper: could not confirm %s is still untracked; no more "
                    "folders are offered to beets this pass.", folder)
                report["errors"] += 1
                break
            if folder not in still:
                logger.info(
                    "Reaper: %s was claimed or written to since discovery; "
                    "leaving it.", folder)
                continue
            try:
                outcome = soularr.tasks.import_untracked_folder(folder)
            except Exception:
                logger.exception(
                    "Reaper: the import attempt for %s raised; leaving it in "
                    "place to retry.", folder)
                report["errors"] += 1
                continue
            report[outcome if outcome in report else "failed"] += 1

    if soularr.shutdown_event.is_set():
        report["interrupted"] = True
        return report

    residue, errors = discover_residue(cutoff)
    report["errors"] += errors
    if not residue:
        return report
    logger.info("Reaper: %d entr(ies) in the download dir hold no audio.",
                len(residue))
    disposable = _still_disposable(residue)
    if disposable is None:
        logger.warning(
            "Reaper: could not confirm that the %d leftover entr(ies) are still "
            "unclaimed, so none were removed this pass.", len(residue))
        report["errors"] += 1
        return report
    for path in residue:
        if path not in disposable:
            logger.info(
                "Reaper: %s was claimed or written to during this pass; leaving "
                "it. It is looked at again next time.", path)
            continue
        size = _remove(path, "download")
        if size is None:
            report["errors"] += 1
            continue
        report["removed"] += 1
        report["bytes"] += size
    return report


def _staging_claims(grab_list):
    """Album ids (as the str .staging names them by) the journal or a live import
    thread still holds. Everything under .staging/<id>/ for these is in use."""
    ids = {str(aid) for aid in (grab_list or {})}
    with soularr.grab_list_lock:
        ids |= {str(aid) for aid in soularr._import_owned}
    return ids


def reap_staging_residue(grab_list, cutoff):
    """
    Delete .staging/<album_id>/ dirs that hold no audio and nothing claims.

    What a finished import leaves behind when its own clean-up
    (importer._discard_import_leftovers) could not run or did not finish: the
    cover art, .nfo, .cue and .log beets did not claim, and the empty scope dir
    around them. Litter from before that clean-up existed lands here too.
    `discover_residue` skips .staging, and nothing else looks inside it.

    A scope dir is removed only when ALL of these hold, and each is a refusal
    rather than a guess:

      - no journal entry and no live import thread names its album id -- an
        import that has made its staging folder but not yet moved a track looks
        exactly like residue;
      - it provably holds no audio (`_holds_audio` is False, not None). A staged
        album with audio is an import's business, or the review queue's;
      - its newest mtime predates `cutoff`;
      - the journal, RE-READ immediately before deleting, still does not name it.
        A pass runs for minutes after discovery while the stack keeps importing.

    Returns {"removed", "bytes", "errors"}.
    """
    report = {"removed": 0, "bytes": 0, "errors": 0}
    if not soularr.slskd_download_dir:
        return report
    root = os.path.join(soularr.slskd_download_dir, soularr.importer.STAGING_SUBDIR)
    try:
        names = _visible(os.listdir(root))
    except FileNotFoundError:
        return report
    except OSError:
        logger.exception("Reaper: could not list the staging dir %s.", root)
        report["errors"] += 1
        return report
    protected = soularr.protected_dirs()
    claimed = _staging_claims(grab_list)
    found = []
    for name in names:
        path = os.path.join(root, name)
        if name in claimed or soularr._path_key(path) in protected:
            continue
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        audio = _holds_audio(path)
        if audio is None:
            logger.warning(
                "Reaper: could not read %s, so whether it still holds audio is "
                "unknown; keeping it.", path)
            report["errors"] += 1
            continue
        if audio:
            continue
        newest = _newest_mtime(path)
        if newest is None:
            logger.warning("Reaper: could not read the age of %s; keeping it.", path)
            report["errors"] += 1
            continue
        if newest > cutoff:
            continue
        found.append(path)
    if not found:
        return report
    try:
        # Raises on a corrupt journal rather than returning {} -- see run_pass.
        claimed = _staging_claims(
            soularr.load_grab_list(soularr.grab_list_file_path))
    except Exception:
        logger.exception(
            "Reaper: the grab list could not be re-read, so none of the %d "
            "leftover staging dir(s) were removed this pass.", len(found))
        report["errors"] += 1
        return report
    for path in found:
        if os.path.basename(path) in claimed:
            logger.info(
                "Reaper: %s was claimed by an import during this pass; leaving it.",
                path)
            continue
        size = _remove(path, "staging")
        if size is None:
            report["errors"] += 1
            continue
        report["removed"] += 1
        report["bytes"] += size
    return report


def salvage_staged_orphans(grab_list, cutoff):
    """
    Offer to beets every `.staging/<album_id>/` album that still holds audio but
    that no journal entry or live import owns.

    Nothing else ever looks at these: the untracked-download salvage skips
    .staging, and reap_staging_residue only takes dirs with NO audio. They are
    albums whose journal entry went away while their audio was staged -- 0.88 GB
    of them sat 14 days on one stack. Each inner album folder goes through
    `tasks.import_untracked_folder`, the force-import path, so it is deduplicated,
    suffix-stripped, and then imported, deleted as a duplicate, or parked in
    needs_review under its "Artist - Title" name. As with the download dir,
    nothing is deleted on a "failed" -- that is the could-not-try case.

    Before each album, the journal is RE-READ and the album id is taken into
    `_import_owned` for the length of the import, so a re-claimed album that
    reaches its own import meanwhile cannot race this one on the same folder.

    Returns {"imported", "parked", "duplicate", "failed", "errors"}.
    """
    report = {"imported": 0, "parked": 0, "duplicate": 0, "discarded": 0,
              "failed": 0, "errors": 0}
    if not soularr.use_beets or not soularr.slskd_download_dir:
        return report
    if soularr.tasks.snapshot()["state"] != soularr.tasks.IDLE:
        return report
    root = os.path.join(soularr.slskd_download_dir, soularr.importer.STAGING_SUBDIR)
    try:
        names = _visible(os.listdir(root))
    except FileNotFoundError:
        return report
    except OSError:
        logger.exception("Reaper: could not list the staging dir %s.", root)
        report["errors"] += 1
        return report
    protected = soularr.protected_dirs()
    claimed = _staging_claims(grab_list)
    found = []
    for name in names:
        path = os.path.join(root, name)
        if name in claimed or soularr._path_key(path) in protected:
            continue
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        if _holds_audio(path) is not True:
            # False is reap_staging_residue's; None is kept, and that sweep
            # already counts the error for it.
            continue
        newest = _newest_mtime(path)
        if newest is None or newest > cutoff:
            continue
        found.append(name)

    for name in found:
        if soularr.shutdown_event.is_set():
            break
        try:
            journaled = {str(aid) for aid in
                         soularr.load_grab_list(soularr.grab_list_file_path)}
        except Exception:
            logger.exception(
                "Reaper: the grab list could not be re-read, so no more staged "
                "albums are offered to beets this pass.")
            report["errors"] += 1
            break
        if name in journaled:
            continue
        # Live imports: check-and-take under the lock, the same atomic step
        # monitor._launch_import uses, so exactly one of us imports this album.
        owner = int(name) if name.isdigit() else name
        with soularr.grab_list_lock:
            if owner in soularr._import_owned:
                continue
            soularr._import_owned.add(owner)
        try:
            scope = os.path.join(root, name)
            # Normally one "Artist - Title" folder; audio sitting directly in the
            # scope dir is offered as the scope dir itself.
            folders = [os.path.join(scope, n) for n in sorted(os.listdir(scope))
                       if os.path.isdir(os.path.join(scope, n))
                       and _holds_audio(os.path.join(scope, n))]
            if not folders or any(soularr.beets_import._is_audio(n)
                                  for n in os.listdir(scope)):
                folders = [scope]
            logger.info("Reaper: offering the unowned staged album %s to beets.",
                        scope)
            for folder in folders:
                outcome = soularr.tasks.import_untracked_folder(folder)
                report[outcome if outcome in report else "failed"] += 1
        except Exception:
            logger.exception(
                "Reaper: salvaging the staged album %s raised; leaving it to "
                "retry.", name)
            report["errors"] += 1
        finally:
            with soularr.grab_list_lock:
                soularr._import_owned.discard(owner)
    return report


def reap_incomplete_files(root, cutoff):
    """
    Delete the partial files in slskd's incomplete dir that no live transfer is
    writing and that are older than `cutoff`. Returns {"removed", "bytes",
    "errors"}.

    A partial can never be imported, and slskd writes a fresh one if the
    transfer is ever retried, so an abandoned one is pure waste: 0.84 GB of them
    on one stack, untouched for over a day. reap_empty_dirs clears the emptied
    `<peer>/<folder>` shells a window later (removing a file bumps its dir's
    mtime), and it alone ever removes a directory here.

    A file is kept when slskd holds any NON-completed transfer for a folder of
    the same name -- matched on the folder alone, never the peer, because the
    peer dir on disk need not spell the username the API reports, and matching
    less only ever keeps more. "Queued, Remotely" is non-completed, so a
    transfer waiting on a peer keeps its partial however old it is. Checked
    twice: at discovery, and again immediately before the deletions. Without
    slskd's index nothing is deleted at all.
    """
    report = {"removed": 0, "bytes": 0, "errors": 0}
    if not root or not os.path.isdir(root):
        # Unset, or set-but-absent (reap_empty_dirs already warns about that).
        return report
    live = _live_transfer_folders()
    if live is None:
        logger.warning("Reaper: slskd's transfer list could not be read, so no "
                       "partial files were removed from %s this pass.", root)
        report["errors"] += 1
        return report
    found = []
    protected = soularr.protected_dirs()
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        if dirpath != root and soularr._path_key(dirpath) in protected:
            dirs[:] = []
            continue
        # A cheap filter only: the re-confirm below is what guarantees it.
        folder = os.path.normcase(os.path.basename(dirpath))
        if folder in live:
            continue
        for name in files:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                report["errors"] += 1
                continue
            if mtime <= cutoff:
                found.append(path)
    if not found:
        return report
    live = _live_transfer_folders()
    if live is None:
        logger.warning("Reaper: could not re-confirm slskd's transfers, so none "
                       "of %d partial file(s) were removed.", len(found))
        report["errors"] += 1
        return report
    for path in found:
        if os.path.normcase(os.path.basename(os.path.dirname(path))) in live:
            continue
        size = _remove(path, "incomplete")
        if size is None:
            report["errors"] += 1
            continue
        report["removed"] += 1
        report["bytes"] += size
    return report


def _live_transfer_folders():
    """normcase'd remote-folder names slskd holds a non-completed transfer for,
    or None when the transfer list cannot be read."""
    index = soularr.fetch_downloads_index()
    if index is None:
        return None
    # Same state rule and folder derivation as tasks._busy_folders, without its
    # join onto the download dir.
    live = set()
    for transfer in index.values():
        if "Completed" in ((transfer or {}).get("state") or ""):
            continue
        remote = str((transfer or {}).get("filename") or "").replace("/", "\\")
        parts = [p for p in remote.split("\\") if p]
        if len(parts) >= 2:
            live.add(os.path.normcase(parts[-2]))
    return live


def run_pass(grab_list=None, now=None):
    """
    One full sweep: duplicates, then quarantine, then the download dir.

    Each location is an independent claim on disk space, so each runs inside its
    own try — a permission problem on one must not silently stop the other two
    reclaiming anything. Cheapest first: the two directory sweeps are pure disk
    work, while the download sweep runs beets and can last hours.

    `grab_list` is READ HERE by default rather than handed in by the caller. The
    pass runs on a worker thread, potentially minutes after service() scheduled
    it, and the caller's copy is a snapshot from the top of a daemon cycle — it
    would not name albums admitted since, and "no grab_list entry claims this
    folder" is one of the guards that stops the sweep deleting an album that is
    actively downloading. Tests pass one explicitly.
    """
    now = now if now is not None else time.time()
    cutoff = now - (soularr.reap_min_age or 0)
    report = {
        "duplicates_removed": 0, "duplicates_bytes": 0,
        "quarantine_removed": 0, "quarantine_bytes": 0,
        "discarded_removed": 0, "discarded_bytes": 0,
        # No _bytes twin: this one reclaims empty directories, and a byte count
        # that is always zero reads as a sweep that never works.
        "incomplete_removed": 0,
        "incomplete_files_removed": 0, "incomplete_files_bytes": 0,
        "staged_imported": 0, "staged_parked": 0,
        "staged_duplicate": 0, "staged_discarded": 0, "staged_failed": 0,
        "downloads_imported": 0, "downloads_parked": 0,
        "downloads_duplicate": 0, "downloads_discarded": 0,
        "downloads_failed": 0,
        "downloads_removed": 0, "downloads_bytes": 0,
        "staging_removed": 0, "staging_bytes": 0,
        "errors": 0, "interrupted": False, "skipped": None,
        "finished_at": now,
    }
    # Each root carries its OWN cutoff. duplicates and quarantine share the
    # general reap_min_age (24h by default); discard_dir does not, because that
    # window is the only thing standing between a wrong discard threshold and
    # permanently lost albums -- a day is not a safety net. 0 days disables the
    # discard sweep entirely rather than deleting everything instantly, which is
    # the reading that makes a retention window do the opposite of its job.
    #
    # The window is time-since-DISPOSAL even though the sweep ages an entry by
    # `_newest_mtime`: discard_weak stamps a fresh `.discarded-at` inside every
    # album it files here, and the newest mtime in the tree is therefore the
    # moment it landed. Without that stamp shutil.move would carry the album's
    # original timestamps across, and an album the reaper salvaged long after it
    # was downloaded would arrive already past the cutoff.
    discard_cutoff = (
        now - (soularr.discard_retention_days * 86400)
        if soularr.discard_retention_days else None
    )
    for key, root, purpose, root_cutoff in (
            ("duplicates", soularr.duplicates_dir, "duplicates", cutoff),
            ("quarantine", soularr.dupe_quarantine_dir, "quarantine", cutoff),
            ("discarded", soularr.discard_dir, "discarded", discard_cutoff)):
        if root_cutoff is None:
            continue
        try:
            part = soularr.reaper.reap_directory_contents(root, root_cutoff, purpose)
        except Exception:
            logger.exception("Reaper: the %s sweep failed.", purpose)
            report["errors"] += 1
            continue
        report[f"{key}_removed"] = part["removed"]
        report[f"{key}_bytes"] = part["bytes"]
        report["errors"] += part["errors"]

    # slskd's incomplete dir: abandoned partial files first, then empty dirs.
    # The files step leaves every directory in place; the dirs step is the only
    # thing that removes one, with its rmdir-only guarantee intact.
    try:
        part = soularr.reaper.reap_incomplete_files(
            soularr.slskd_incomplete_dir, cutoff)
    except Exception:
        logger.exception("Reaper: the incomplete-files sweep failed.")
        report["errors"] += 1
    else:
        report["incomplete_files_removed"] = part["removed"]
        report["incomplete_files_bytes"] = part["bytes"]
        report["errors"] += part["errors"]
    try:
        part = soularr.reaper.reap_empty_dirs(soularr.slskd_incomplete_dir, cutoff)
    except Exception:
        logger.exception("Reaper: the incomplete-dir sweep failed.")
        report["errors"] += 1
    else:
        report["incomplete_removed"] = part["removed"]
        report["errors"] += part["errors"]

    if grab_list is None:
        try:
            # Raises on a corrupt/unreadable journal rather than returning {} —
            # see persistence.load_grab_list. {} would read as "nothing is
            # claimed", which is exactly the premise that authorises deleting
            # every album currently in flight. A MISSING journal does return {},
            # and that is a real empty answer.
            grab_list = soularr.load_grab_list(soularr.grab_list_file_path)
        except Exception:
            logger.exception(
                "Reaper: the grab list could not be read, so the download-dir "
                "sweep is skipped this pass. An unreadable journal is not an "
                "empty one.")
            report["errors"] += 1
            report["skipped"] = "grab list unreadable"

    if grab_list is not None:
        # Before the download-dir sweep: this one is cheap, and that one can last
        # hours and be interrupted by shutdown.
        try:
            part = soularr.reaper.reap_staging_residue(grab_list, cutoff)
        except Exception:
            logger.exception("Reaper: the staging sweep failed.")
            report["errors"] += 1
        else:
            report["staging_removed"] = part["removed"]
            report["staging_bytes"] = part["bytes"]
            report["errors"] += part["errors"]
        try:
            part = soularr.reaper.salvage_staged_orphans(grab_list, cutoff)
        except Exception:
            logger.exception("Reaper: the staged-album salvage failed.")
            report["errors"] += 1
        else:
            for name in ("imported", "parked", "duplicate", "discarded",
                         "failed"):
                report[f"staged_{name}"] = part[name]
            report["errors"] += part["errors"]
        try:
            part = soularr.reaper.reap_untracked_downloads(grab_list, cutoff)
        except Exception:
            logger.exception("Reaper: the download-dir sweep failed.")
            report["errors"] += 1
        else:
            for name in ("imported", "parked", "duplicate", "discarded",
                         "failed", "removed", "bytes"):
                report[f"downloads_{name}"] = part[name]
            report["errors"] += part["errors"]
            report["interrupted"] = part["interrupted"]
            report["skipped"] = part["skipped"]

    reclaimed = (report["duplicates_bytes"] + report["quarantine_bytes"]
                 + report["discarded_bytes"]
                 + report["downloads_bytes"] + report["staging_bytes"]
                 + report["incomplete_files_bytes"])
    logger.info(
        "Reaper finished: %d duplicate album(s), %d discarded album(s), %d "
        "quarantined file(s), %d "
        "untracked download(s), %d staging leftover(s), %d partial file(s), %d "
        "empty incomplete dir(s) removed; %d salvaged into the library, %d "
        "parked for review, %d already owned and deleted, %d discarded as not "
        "worth reviewing. %.2f GB reclaimed "
        "(not counting duplicates beets deleted), %d error(s).",
        report["duplicates_removed"], report["discarded_removed"],
        report["quarantine_removed"],
        report["downloads_removed"], report["staging_removed"],
        report["incomplete_files_removed"], report["incomplete_removed"],
        report["downloads_imported"] + report["staged_imported"],
        report["downloads_parked"] + report["staged_parked"],
        report["downloads_duplicate"] + report["staged_duplicate"],
        report["downloads_discarded"] + report["staged_discarded"],
        reclaimed / 1_000_000_000, report["errors"],
    )
    report["bytes_reclaimed"] = reclaimed
    return report


def join(timeout=None):
    """Wait for the worker thread, if any. For the test suite and shutdown."""
    with _lock:
        worker = _worker
    if worker is not None:
        worker.join(timeout)


def service(grab_list=None, now=None):
    """
    Start a sweep if one is due. Non-blocking; call it from the daemon's poll.

    Returns True when this call started a pass. Never raises: the caller is the
    download pipeline's own loop, and a maintenance task must not be able to
    stop it.

    `grab_list` defaults to None, and None means "the pass reads the journal
    itself when it actually starts" — see run_pass. Callers should leave it that
    way; it exists for the tests.

    The clock is stamped BEFORE the pass rather than after, for two reasons: a
    pass that raises immediately would otherwise re-run on every poll — a hot
    loop over the whole download directory — and a pass that legitimately runs
    longer than the interval would start again the instant it finished.
    """
    global _last_reap_at, _worker
    if not soularr.reap_interval:
        return False
    now = now if now is not None else time.time()
    with _lock:
        if _worker is not None and _worker.is_alive():
            return False
        if (_last_reap_at is not None
                and (now - _last_reap_at) < soularr.reap_interval):
            return False
        _last_reap_at = now
        _worker = threading.Thread(
            target=_work, args=(grab_list,), name="reaper", daemon=True)
        worker = _worker
    worker.start()
    return True


def _work(grab_list):
    """The worker body. Publishes whatever it managed to do, including nothing."""
    global _last_result
    try:
        result = soularr.reaper.run_pass(grab_list)
    except Exception:
        logger.exception("Reaper pass failed; the daemon is unaffected.")
        result = {"errors": 1, "failed": True}
    with _lock:
        _last_result = result
    try:
        soularr.update_status(reaper=result)
    except Exception:
        logger.exception("Reaper: could not publish the pass result to status.")
