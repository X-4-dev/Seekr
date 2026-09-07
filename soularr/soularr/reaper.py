"""
Periodic reclamation of the storage the import pipeline leaves behind.

Three things accumulate for ever without an operator emptying them by hand:

  1. `duplicates_dir` — whole albums beets refused because the library ALREADY
     holds the release. Nothing reviews these, and nothing ever deletes them.
  2. `dupe_quarantine_dir` — surplus audio the staging guard and orphans.py pull
     out of an album before importing it. Moved rather than deleted so a wrong
     call is recoverable; recoverable for ever is a leak.
  3. Album folders sitting untracked in the slskd download dir — a crash before
     the journal write, slskd's "_<Ticks>" write-conflict rename, leftovers from
     an abandoned run. `tasks.discover_untracked_folders` finds them, but only
     when an operator asks for a force import.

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
        names = sorted(os.listdir(root))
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
        names = sorted(os.listdir(root))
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
    report = {"imported": 0, "parked": 0, "duplicate": 0, "failed": 0,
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
        "downloads_imported": 0, "downloads_parked": 0,
        "downloads_duplicate": 0, "downloads_failed": 0,
        "downloads_removed": 0, "downloads_bytes": 0,
        "errors": 0, "interrupted": False, "skipped": None,
        "finished_at": now,
    }
    for key, root, purpose in (
            ("duplicates", soularr.duplicates_dir, "duplicates"),
            ("quarantine", soularr.dupe_quarantine_dir, "quarantine")):
        try:
            part = soularr.reaper.reap_directory_contents(root, cutoff, purpose)
        except Exception:
            logger.exception("Reaper: the %s sweep failed.", purpose)
            report["errors"] += 1
            continue
        report[f"{key}_removed"] = part["removed"]
        report[f"{key}_bytes"] = part["bytes"]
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
        try:
            part = soularr.reaper.reap_untracked_downloads(grab_list, cutoff)
        except Exception:
            logger.exception("Reaper: the download-dir sweep failed.")
            report["errors"] += 1
        else:
            for name in ("imported", "parked", "duplicate", "failed",
                         "removed", "bytes"):
                report[f"downloads_{name}"] = part[name]
            report["errors"] += part["errors"]
            report["interrupted"] = part["interrupted"]
            report["skipped"] = part["skipped"]

    reclaimed = (report["duplicates_bytes"] + report["quarantine_bytes"]
                 + report["downloads_bytes"])
    logger.info(
        "Reaper finished: %d duplicate album(s), %d quarantined file(s), %d "
        "untracked download(s) removed; %d salvaged into the library, %d parked "
        "for review. %.2f GB reclaimed, %d error(s).",
        report["duplicates_removed"], report["quarantine_removed"],
        report["downloads_removed"], report["downloads_imported"],
        report["downloads_parked"], reclaimed / 1_000_000_000, report["errors"],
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
