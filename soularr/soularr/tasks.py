"""
Exclusive daemon maintenance tasks.

The daemon normally runs one long-lived download stream. Some operations need
that stream to stop admitting work and go quiet first — this module owns them:
the request, the state machine that gets the daemon quiet, the worker that does
the job, and the restoration afterwards. Force import is the only such task
today.

`service()` is deliberately NON-BLOCKING. It advances the state machine and
returns, and the actual work runs on a worker thread this module owns, so the
monitor's 5s poll keeps running for the whole pass. That matters: the poll is
what observes transfers finishing, and wedging it for the length of a beets run
would stall everything the daemon does.

Like the rest of the package this is best-effort — a maintenance task must never
raise into the download pipeline.
"""
import os
import time
import copy
import functools
import json
import logging
import threading

import soularr
# orphans is NOT re-exported by soularr/__init__.py (unlike monitor, importer and
# beets_import), so it has to be imported by name or `soularr.orphans` raises
# AttributeError at the first sweep.
from soularr import orphans

logger = logging.getLogger("soularr")

# State machine. `queued` means the request is accepted and the daemon is going
# quiet (the pause is already imposed); `running` means the worker has the work.
IDLE = "idle"
QUEUED = "queued"
RUNNING = "running"

# Guards every module global below. Held only for in-memory bookkeeping — never
# across the beets run, the disk sweep, or a status write.
_lock = threading.Lock()

_state = IDLE
# Nonce of the request in flight, so completion can be recorded durably against
# the command that asked for it (see tasks.record_completed).
_nonce = None
# Whether pause_event was ALREADY set when the request arrived. The force import
# restores what it found: it clears the pause only if it imposed it.
_pause_was_set = False
_requested_at = None
_started_at = None
_drain_deadline_at = None
_last_result = None
_worker = None
# One-slot handoff from the worker thread to the servicing thread. A list rather
# than a plain global so the worker's assignment needs no `global` declaration.
_result_holder = []


def _zero_counters():
    return {
        "journal_total": 0, "journal_done": 0,
        "sweep_total": 0, "sweep_done": 0,
        "imported": 0, "parked": 0, "duplicates": 0, "discarded": 0,
        "failed": 0,
    }


_counters = _zero_counters()


def reset():
    """
    Drop all state back to idle. For the test suite's per-test reset — the
    daemon never calls this (a pass in flight would be abandoned silently).
    """
    global _state, _nonce, _pause_was_set, _requested_at, _started_at
    global _drain_deadline_at, _last_result, _worker, _counters
    with _lock:
        _state = IDLE
        _nonce = None
        _pause_was_set = False
        _requested_at = None
        _started_at = None
        _drain_deadline_at = None
        _last_result = None
        _worker = None
        _counters = _zero_counters()
        _result_holder.clear()


def snapshot():
    """The force-import block published in status.json. Always a complete dict."""
    with _lock:
        snap = {
            "state": _state,
            "requested_at": _requested_at,
            "started_at": _started_at,
            "drain_deadline_at": _drain_deadline_at,
            "last_result": _last_result,
        }
        snap.update(_counters)
        return snap


def request_force_import(nonce=None):
    """
    Accept a force-import request, imposing the pause and starting the drain.

    Returns True when the request was accepted, False when one is already queued
    or running — single-flight, so a double-click in the UI is a no-op rather
    than a second pass. The caller reports the existing state instead of an error.
    """
    global _state, _nonce, _pause_was_set, _requested_at, _drain_deadline_at
    global _counters, _started_at, _last_result
    if already_completed(nonce):
        logger.info(
            "Force import %s already completed; ignoring the replayed command.",
            nonce,
        )
        return False
    with _lock:
        if _state != IDLE:
            logger.info(
                "Force import already %s; ignoring the new request.", _state
            )
            return False
        # Read BEFORE we set it: an operator who paused deliberately must still
        # be paused when the pass finishes.
        _pause_was_set = soularr.pause_event.is_set()
        _state = QUEUED
        _nonce = nonce
        _requested_at = time.time()
        _started_at = None
        _last_result = None
        _drain_deadline_at = _requested_at + (soularr.force_import_drain_timeout or 0)
        _counters = _zero_counters()
    soularr.pause_event.set()
    logger.info(
        "Force import requested: admission suspended; waiting for in-flight "
        "transfers to finish (up to %ss).", soularr.force_import_drain_timeout,
    )
    # Publish immediately: service() returns early for the whole drain, so
    # without this the status payload would jump straight from idle to running
    # and an operator would see nothing for up to force_import_drain_timeout
    # seconds. A no-op unless the daemon enabled reporting.
    soularr.update_status(force_import=snapshot())
    return True


def record_completed(nonce):
    """
    Durably record that the force import identified by `nonce` has FINISHED.

    This is what stops a completed pass re-running on every restart. run_daemon
    resets soularr._last_control_nonce to None so a level-held "pause" left in
    control.json is re-applied on start; an edge-triggered "import" inherits that
    reset, so without this record the same command would fire a fresh pass every
    time the daemon came up.

    A pass abandoned by shutdown deliberately records NOTHING, so it resumes on
    the next start — that is the resume path, not a bug.

    Best-effort like every other state file: returns True on success, False on a
    falsy nonce, an unconfigured path, or a write failure. Never raises.
    """
    if nonce is None or not soularr.force_import_file_path:
        return False
    payload = {"completed_nonce": nonce, "completed_at": time.time()}
    try:
        soularr.persistence._atomic_write(
            soularr.force_import_file_path,
            lambda f: json.dump(payload, f),
        )
        return True
    except Exception:
        logger.debug("Failed to record force-import completion", exc_info=True)
        return False


def already_completed(nonce):
    """
    True when `nonce` names a force import that has already finished.

    Tolerates a missing, unreadable or half-written record by answering False:
    the cost of a forgotten completion is one redundant pass (which is
    idempotent), while the cost of a false True is an operator's request being
    silently dropped.
    """
    if nonce is None or not soularr.force_import_file_path:
        return False
    try:
        with open(soularr.force_import_file_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return data.get("completed_nonce") == nonce


def drained(grab_list, import_threads=None, pending_enqueues=None):
    """
    True when nothing is left for the download side to finish, so the force
    import can start.

    Three conditions, all of which the monitor's poll loop already has to hand:

      - every grab_list entry is gone or journaled import_state="importing".
        An "importing" album has finished all its transfers and IS the force
        import's work, so waiting on it would deadlock the pass against itself;
      - no normal import thread is still running;
      - no admit task is in flight (an album popped for admission but not yet
        inserted into grab_list would otherwise be invisible to the first check).

    Read under grab_list_lock: a background admit worker may be inserting an
    entry concurrently, exactly as monitor._poll_cycle guards.
    """
    with soularr.grab_list_lock:
        entries = list((grab_list or {}).values())
    if any(e.get("import_state") != "importing" for e in entries):
        return False
    if import_threads is not None and import_threads.prune_and_any_alive():
        return False
    if pending_enqueues is not None and pending_enqueues[0] > 0:
        return False
    return True


def deadline_expired(now=None):
    """
    True when the drain wait has run out and the pass should proceed anyway.

    The wait MUST be bounded. A single stalled peer would otherwise hold a queued
    force import forever — the unbounded-wait shape this codebase keeps
    producing. Proceeding is safe: the pass is idempotent, the ownership set
    (see run_journal_half) stops it double-driving a straggler, and any transfer
    that completes during the pass queues its own import behind _beets_lock.
    """
    with _lock:
        deadline = _drain_deadline_at
    if deadline is None:
        return False
    return (now if now is not None else time.time()) >= deadline


def _bump(counter, by=1):
    """Increment one status counter under the lock."""
    with _lock:
        _counters[counter] = _counters.get(counter, 0) + by


def run_journal_half(grab_list):
    """
    Re-drive every album journaled import_state="importing".

    The windowed driver's orphan pass (monitor._redrive_orphaned_imports) already
    retries these on its own every ORPHAN_IMPORT_RETRY_SECONDS; this is the
    operator's "now", and the only way back for a PARKED album. It is NOT a call to
    importer.recover_pending_imports, for two reasons: it must skip albums an
    import thread owns (recover_pending_imports assumes a fresh process where none
    exist), and it counts outcomes into the status payload.

    Runs on the force-import worker thread while the poll loop keeps running, so
    it follows the same two rules as the driver's import threads:

      * it OWNS each album in _import_owned while importing it, claimed under
        grab_list_lock in the same step that checks nobody else has -- so the
        orphan pass and this pass can never import one album twice;
      * it imports a COPY of the journal entry. process_completed_album writes to
        the entry and its file dicts without a lock, and the poll loop's
        save_grab_list_locked deep-copies the journal under grab_list_lock --
        a live entry changing size mid-copy is the "dictionary changed size
        during iteration" crash that killed the continuous daemon once already.

    process_completed_album is idempotent under recovering=True — an
    already-staged file reads as moved, and a file missing from both source and
    staging as consumed by the prior run's `beet import` — so a partially or
    fully imported album completes rather than erroring.

    On normal return (import success OR a clean, rolled-back, accounted failure)
    the entry is dropped from grab_list. Only an unexpected raise leaves it
    marked "importing", which is exactly what makes it retryable.
    """
    # A force import is the operator saying "I fixed the cause, try again", so it
    # is also the UN-PARK button: albums the failure ceiling parked come back into
    # the journal with a clean attempt count. Without this the only way back from a
    # park is hand-editing JSON, which is the situation the ceiling was added to
    # end, not to relocate.
    unparked = soularr.load_parked_imports(soularr.parked_imports_file_path)
    if unparked:
        with soularr.grab_list_lock:
            live = set(grab_list or {}) | set(soularr._import_owned)
            for aid, entry in unparked.items():
                if aid in live:
                    # A parked album stays WANTED, so a later cycle can legitimately
                    # re-claim, re-download and re-journal it. That live entry
                    # describes the NEW download; restoring the parked copy over it
                    # would hand the importer stale file records, and would clobber
                    # an import thread's own state if one owns the id. The live copy
                    # supersedes the park.
                    logger.info(
                        "Force import: album %s is in flight again; discarding "
                        "its superseded parked entry.",
                        soularr.album_label(entry, aid))
                    continue
                entry["import_state"] = "importing"
                entry.pop("import_attempts", None)
                entry.pop("import_error", None)
                entry.pop("parked_at", None)
                grab_list[aid] = entry
                logger.info("Force import: un-parking album %s for another try.",
                            soularr.album_label(entry, aid))
        # Cleared only after they are back in the journal, so a crash in between
        # leaves them parked (recoverable) rather than in neither store (lost).
        soularr.save_parked_imports(soularr.parked_imports_file_path, {})
    with soularr.grab_list_lock:
        pending = [
            aid for aid, entry in (grab_list or {}).items()
            if isinstance(entry, dict)
            and entry.get("import_state") == "importing"
            and aid not in soularr._import_owned
        ]
    with _lock:
        _counters["journal_total"] = len(pending)
    if not pending:
        return
    logger.info("Force import: re-driving %d journaled import(s).", len(pending))
    for album_id in pending:
        with soularr.grab_list_lock:
            entry = grab_list.get(album_id)
            if (not isinstance(entry, dict)
                    or entry.get("import_state") != "importing"
                    or album_id in soularr._import_owned):
                # Finished, or picked up by the orphan pass, since `pending`
                # was read.
                continue
            # Copy BEFORE taking ownership (both under the lock, so still one
            # step to every other lock holder). The release is the try/finally
            # below, which a raise here would never reach: owning first left
            # the album in _import_owned with no thread, skipped by every import
            # path until a restart.
            working = copy.deepcopy(entry)
            soularr._import_owned.add(album_id)
        try:
            # album_id is needed by process_completed_album (delete_from_wanted/stats).
            working["album_id"] = album_id
            try:
                # `working` is a copy; this writes the flag into the journal.
                soularr.process_completed_album(
                    working, [], recovering=True,
                    on_beets_start=functools.partial(
                        soularr.journal_beets_started, grab_list, album_id))
            except soularr.claims.ClaimUnavailable as ex:
                # Seekr unreachable: nothing learned, so no attempt is counted and
                # no album is parked. Every remaining one would pay the same
                # connect timeout for the same non-answer, so stop the pass.
                logger.warning(
                    "Force import: Seekr is unreachable (%s); stopping after album "
                    "%s with the rest left journaled.",
                    ex, soularr.album_label(working, album_id),
                )
                _bump("failed")
                return
            except Exception as ex:                      # noqa: BLE001
                soularr._count_redrive_failure(
                    grab_list, album_id, ex, where="force import")
                _bump("failed")
                continue
            with soularr.grab_list_lock:
                grab_list.pop(album_id, None)
            _bump("journal_done")
        finally:
            with soularr.grab_list_lock:
                soularr._import_owned.discard(album_id)
    soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)


# How recently a folder may have been written and still be swept. A guard against
# a transfer slskd has not reported in its index yet: the index is authoritative,
# this is the belt to its braces. Not configurable — it is a safety margin, not a
# tuning knob.
_QUIET_SECONDS = 60


def _claimed_folders(grab_list):
    """
    The download-dir folders the live grab_list already owns.

    Mirrors importer.move_files_to_import_folder's derivation exactly: a tracked
    file's local folder is slskd_download_dir/<last segment of its file_dir>.
    Deriving it any other way would let the sweep hand beets an album the normal
    import path is about to stage.
    """
    claimed = set()
    with soularr.grab_list_lock:
        entries = list((grab_list or {}).values())
    for entry in entries:
        for file in (entry.get("files") or []):
            file_dir = file.get("file_dir") or ""
            leaf = file_dir.split("\\")[-1]
            if leaf:
                claimed.add(os.path.normcase(os.path.normpath(
                    os.path.join(soularr.slskd_download_dir, leaf))))
    return claimed


def _busy_folders(index):
    """
    Folders holding a transfer slskd does not report as completed.

    `index` is fetch_downloads_index()'s map, keyed by **(username, file id)** —
    NOT by filename — so this walks its VALUES. Each value is the transfer dict
    slskd returns, carrying `filename` (the full remote path) and `state`.

    slskd downloads into slskd_download_dir/<last component of the remote
    folder> (see importer.move_files_to_import_folder), so the local folder is
    named by the second-to-last segment of that remote path. Any transfer whose
    state does not contain "Completed" is still live, so its folder is off
    limits.
    """
    busy = set()
    for transfer in (index or {}).values():
        state = (transfer or {}).get("state") or ""
        if "Completed" in state:
            continue
        remote = str((transfer or {}).get("filename") or "").replace("/", "\\")
        parts = [p for p in remote.split("\\") if p]
        if len(parts) < 2:
            continue
        busy.add(os.path.normcase(os.path.normpath(
            os.path.join(soularr.slskd_download_dir, parts[-2]))))
    return busy


def _has_audio(folder):
    try:
        return any(soularr.beets_import._is_audio(n) for n in os.listdir(folder))
    except OSError:
        return False


def _newest_mtime(folder):
    newest = 0
    try:
        newest = os.path.getmtime(folder)
        for name in os.listdir(folder):
            try:
                newest = max(newest, os.path.getmtime(os.path.join(folder, name)))
            except OSError:
                continue
    except OSError:
        pass
    return newest


def discover_untracked_folders(grab_list, now=None):
    """
    Album folders in the download dir that no grab_list entry claims.

    These are the albums nothing else will ever import: a crash before the
    journal write, slskd's "_<Ticks>" write-conflict rename leaving a second
    folder, leftovers from an abandoned run. orphans.py finds redundant FILES
    within a folder; nothing looks for the folders themselves.

    Excluded: anything under .staging (owned by an in-flight normal import),
    needs_review_dir / processed_dir / duplicates_dir / dupe_quarantine_dir if
    they sit inside the download dir, folders a grab_list entry claims, folders
    with a live transfer, folders with no audio, and folders written within
    _QUIET_SECONDS.

    Returns [] — sweeping nothing — when slskd's download index cannot be read.
    Without the index there is no way to tell a finished folder from one being
    written into, and handing beets a half-downloaded album is worse than
    deferring the sweep to the next request.
    """
    root = soularr.slskd_download_dir
    if not root or not os.path.isdir(root):
        return []
    index = soularr.fetch_downloads_index()
    if index is None:
        logger.warning(
            "Force import: slskd's download list could not be read, so the disk "
            "sweep is skipped this pass. Journaled imports still ran."
        )
        return []
    claimed = _claimed_folders(grab_list)
    busy = _busy_folders(index)
    excluded_roots = [
        os.path.join(root, soularr.importer.STAGING_SUBDIR),
        soularr.needs_review_dir, soularr.processed_dir,
        soularr.duplicates_dir, soularr.dupe_quarantine_dir,
    ]
    excluded = {os.path.normcase(os.path.normpath(p)) for p in excluded_roots if p}
    cutoff = (now if now is not None else time.time()) - _QUIET_SECONDS
    found = []
    for name in sorted(os.listdir(root)):
        folder = os.path.join(root, name)
        if not os.path.isdir(folder):
            continue
        key = os.path.normcase(os.path.normpath(folder))
        if key in excluded or key in claimed or key in busy:
            continue
        if not _has_audio(folder):
            continue
        if _newest_mtime(folder) > cutoff:
            logger.debug("Force import: %s was written recently; skipping.", folder)
            continue
        found.append(folder)
    return found


def import_untracked_folder(folder):
    """
    Hand one unclaimed album folder to beets and file the outcome.

    Returns "imported", "parked", "duplicate", "discarded", or "failed".

    Two differences from the normal import path, both forced by the folder being
    untracked:

    1. It is swept for redundant audio FIRST, via orphans.find_redundant (behind
       sweep_folders). This is not a nicety. beets weights unmatched_tracks at
       99.0 against a strong_rec_thresh of 0.18, so one surplus "_<Ticks>" file —
       slskd's write-conflict rename, and a common cause of these folders
       existing at all — forces quiet_fallback: skip and parks the whole album.
       staging_guard cannot be used here: it identifies surplus files EXACTLY by
       diffing against album_data["files"], the tracked set an untracked folder
       by definition does not have. orphans' heuristic is the one built for this.
    2. Nothing is accounted back to Seekr. There is no album id, so no
       delete_from_wanted, no stats_record_grab, no denylist clear. The album
       reaches the library (or the review queue) but the wanted list never learns
       — a deliberate, documented limitation of the disk half.

    A hard beets failure leaves the folder exactly where it was, to be retried by
    the next pass.
    """
    if soularr.dupe_quarantine_dir:
        try:
            report = orphans.sweep_folders(
                [folder], soularr.dupe_quarantine_dir, apply=True)
            if report.get("moved"):
                logger.info(
                    "Force import: quarantined %d redundant file(s) from %s "
                    "before importing.", report["moved"], folder,
                )
        except Exception:
            # A sweep failure is not a reason to skip the album — beets may
            # still match it. Log and carry on.
            logger.exception("Force import: redundant-file sweep failed for %s", folder)
    # With the surplus copies gone, whatever still carries slskd's suffix is the
    # only copy of its track: give it back the name the peer shared.
    try:
        stripped = orphans.strip_ticks_suffixes(folder)
        if stripped:
            logger.info("Force import: stripped slskd's ticks suffix from %d "
                        "file(s) in %s.", stripped, folder)
    except Exception:
        logger.exception("Force import: ticks-suffix strip failed for %s", folder)
    try:
        outcome = soularr.beets_import_album(folder)
    except Exception:
        logger.exception(
            "Force import: beets failed on %s; leaving it in place to retry.", folder
        )
        return "failed"
    if outcome == "imported":
        logger.info("Force import: imported %s into the library.", folder)
        return "imported"
    if outcome == "duplicate":
        # beets matched it confidently and found the library already has it. Not
        # a metadata problem, so it never reaches the review queue: it is deleted,
        # or (with delete_duplicates off) filed in duplicates_dir. Shared with the
        # normal import path so the two cannot drift on what a duplicate costs.
        action, dest = soularr.dispose_duplicate_album(folder)
        if action == "stranded":
            logger.warning(
                "Force import: %s is already in the library but could not be "
                "cleared out of the download dir; the reaper retries it.", folder,
            )
            return "failed"
        # Every other outcome of this function writes a line, and this one now
        # DELETES by default -- the log is the only record that these bytes were
        # ever here, so a silent success is the one case an operator watching the
        # log would most need and least get.
        logger.info(
            "Force import: %s is already in the beets library; %s.", folder,
            "it was deleted" if action == "deleted" else f"it was filed in {dest}",
        )
        return "duplicate"
    if outcome == "discarded":
        # The discard_weak plugin disposed of this folder during the run, so
        # there is nothing left to park. Without this branch it falls into the
        # needs-review relocation below, which fails on the missing source and
        # reports "failed" — and "failed" here means the MACHINERY broke (see
        # reaper.reap_untracked_downloads), which this is not.
        logger.warning(
            "Force import: %s was DISCARDED (not worth reviewing) and its audio "
            "has been %s. Nothing was parked.", folder,
            "deleted" if soularr.delete_discards
            else f"moved to {soularr.discard_dir}",
        )
        return "discarded"
    # needs_review: beets could not confidently match it.
    if soularr._relocate_album_folder(
            folder, soularr.needs_review_dir, "needs-review") is None:
        logger.warning(
            "Force import: %s could not be parked for review; it is still in "
            "the download dir.", folder,
        )
        return "failed"
    return "parked"


def run_pass(grab_list):
    """
    Do the force import: journaled albums first, then the disk sweep.

    Journal first because those albums carry full metadata and account correctly
    against the wanted list, so an interrupted pass loses the half that matters
    least. Every beets invocation — here and on the normal path — serialises on
    beets_import._beets_lock, so this interleaves with a straggler's import
    rather than racing it on the one SQLite library.

    Do NOT take _beets_lock here. It is a plain threading.Lock, not an RLock, and
    beets_import_album acquires it internally on every call, so wrapping the pass
    in it would deadlock on the first folder. The serialisation is already there;
    the pass gets it for free by going through beets_import_album like every
    other caller.

    Checks shutdown_event between folders and stops cleanly. An interrupted pass
    reports interrupted=True, and its caller deliberately does NOT record the
    nonce, so the request survives to the next start.
    """
    if not soularr.use_beets:
        logger.warning(
            "Force import requested but [Import] use_beets is off; there is no "
            "beets pass to run. Nothing was changed."
        )
        return dict(snapshot(), skipped="beets disabled", interrupted=False)

    run_journal_half(grab_list)

    folders = discover_untracked_folders(grab_list)
    with _lock:
        _counters["sweep_total"] = len(folders)
    if folders:
        logger.info(
            "Force import: %d untracked album folder(s) to import.", len(folders)
        )
    interrupted = False
    for folder in folders:
        if soularr.shutdown_event.is_set():
            logger.info(
                "Force import: shutting down with %d folder(s) left; the request "
                "is left outstanding and resumes on the next start.",
                len(folders) - _counters["sweep_done"],
            )
            interrupted = True
            break
        outcome = import_untracked_folder(folder)
        _bump({"imported": "imported", "parked": "parked",
               "duplicate": "duplicates",
               "discarded": "discarded"}.get(outcome, "failed"))
        _bump("sweep_done")

    result = dict(snapshot(), interrupted=interrupted)
    logger.info(
        "Force import finished: %d imported, %d parked for review, %d already "
        "in the library, %d discarded, %d failed.",
        result["imported"], result["parked"], result["duplicates"],
        result["discarded"], result["failed"],
    )
    return result


def join(timeout=None):
    """Wait for the worker thread, if any. For the test suite and shutdown."""
    with _lock:
        worker = _worker
    if worker is not None:
        worker.join(timeout)


def _finish(result):
    """
    Retire a finished pass: restore the pause, record completion, publish.

    Runs on the servicing thread, not the worker, so a worker that died still
    gets its state cleaned up (see service's _worker.is_alive check). A pause
    left set here would silently stop the downloader forever, so this must run
    on EVERY exit path.
    """
    global _state, _worker, _last_result, _nonce
    with _lock:
        pause_was_set = _pause_was_set
        nonce = _nonce
    if not pause_was_set:
        # Intended: this resumes over a pause or stop sent DURING the pass too;
        # only the pause found at request time is restored. A resume clears an
        # owed stop pass as well, as control's "resume" does -- left set, it
        # would cancel every album the resumed stack admits.
        soularr.pause_event.clear()
        soularr.stop_event.clear()
        logger.info("Force import complete; admission of new albums resumed.")
    else:
        # control.json holds ONE command, so the "import" we acted on
        # overwrote the operator's level-held "pause". Restoring the in-memory
        # event is not enough — write the pause back, or it dies at the next
        # restart when apply_control replays the file.
        soularr.write_control(soularr.control_file_path, "pause")
        logger.info(
            "Force import complete; the daemon stays paused as it was before."
        )
    if result is not None and not result.get("interrupted"):
        record_completed(nonce)
    with _lock:
        _state = IDLE
        _worker = None
        _nonce = None
        _last_result = result
    soularr.update_status(force_import=snapshot())


def service(grab_list=None, import_threads=None, pending_enqueues=None):
    """
    Advance the force-import state machine. Non-blocking; call it from a poll.

    queued  -> starts the worker once the download side is drained, or once the
               drain deadline expires.
    running -> retires the pass when the worker has exited.

    Never blocks: the caller is the monitor's 5s poll, which is what observes
    transfers finishing. Blocking here would stall the very thing the drain is
    waiting for.
    """
    global _state, _started_at, _worker
    with _lock:
        state = _state
        worker = _worker
    if state == IDLE:
        return
    if state == QUEUED:
        if not (drained(grab_list, import_threads, pending_enqueues)
                or deadline_expired()):
            return
        if deadline_expired() and not drained(grab_list, import_threads,
                                              pending_enqueues):
            logger.warning(
                "Force import: in-flight transfers did not finish within %ss; "
                "importing anyway. Stragglers import normally afterwards.",
                soularr.force_import_drain_timeout,
            )
        captured = grab_list if grab_list is not None else {}

        def _work():
            try:
                result = run_pass(captured)
            except Exception:
                logger.exception("Force import failed; the daemon is unaffected.")
                result = dict(snapshot(), interrupted=False, error=True)
            with _lock:
                _result_holder.append(result)

        with _lock:
            _state = RUNNING
            _started_at = time.time()
            _result_holder.clear()
            _worker = threading.Thread(
                target=_work, name="force-import", daemon=True)
            worker = _worker
        soularr.update_status(force_import=snapshot())
        worker.start()
        return
    # RUNNING: retire the pass once the worker has exited.
    if worker is not None and worker.is_alive():
        # Republish first. The counters live in module globals the WORKER
        # mutates, and no other writer carries the force_import key, so without
        # this the payload stays frozen at the running-transition snapshot for
        # the whole pass — showing sweep_total 0, which reads as "nothing to do"
        # rather than "not published yet". This poll is the only thread that can
        # publish them, and progress is the one thing an operator watches during
        # a run that can last hours.
        soularr.update_status(force_import=snapshot())
        return
    with _lock:
        result = _result_holder[-1] if _result_holder else None
    _finish(result)
