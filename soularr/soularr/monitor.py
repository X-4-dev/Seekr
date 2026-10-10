"""
Download monitoring: classifying per-album download state (stalled/started) and
the main polling loop that retries, requeues, imports and removes albums.
"""
import copy
import time
import threading
import logging
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, CancelledError

import soularr

logger = logging.getLogger("soularr")


def classify_album_state(album_entry):
    """
    Classifies the current download state of an album into one of three states:
    - "not_started": no file has any bytes transferred and none is InProgress.
      The album is queued locally or remotely. Defer to the next run.
    - "downloading": at least one InProgress file is transferring bytes faster
      than stalled_speed_threshold, or the stall poll counter hasn't been
      exceeded yet. Keep monitoring.
    - "stalled": all InProgress files have transferred bytes slower than
      stalled_speed_threshold for stalled_speed_polls consecutive poll cycles.
      Cancel and remove the album.
    Progress is measured as the delta of bytesTransferred between poll cycles
    (tracked via "last_bytes"/"last_bytes_time" on each file) rather than
    slskd's averageSpeed, which is a lifetime average: a download that started
    fast and then froze keeps a high averageSpeed forever and would never be
    flagged as stalled.
    The stall counter ("stall_polls") is stored directly on album_entry and
    incremented each poll cycle where no file is making sufficient progress.
    It is reset to zero as soon as any file is making progress. The first
    sighting of an InProgress file only records a baseline — no judgement is
    made until a second sample exists.
    """
    files = album_entry["files"]
    # Determine whether any file has progressed beyond being purely queued.
    # A file counts as "started" if it has transferred bytes, is InProgress, or
    # has reached a terminal "Completed, ..." state. The terminal case matters
    # for failures that never transfer a byte — most importantly "Completed,
    # Rejected", where a peer denies the queue request before any transfer. Such
    # files have bytesTransferred == 0 and are not InProgress, so without the
    # terminal check the album would be misclassified as "not_started" and the
    # monitor loop would defer it forever, never running the rejection / error
    # handlers (and never blocking a repeatedly-rejecting user).
    any_started = any(
        f.get("status") and (
            f["status"].get("bytesTransferred", 0) > 0
            or "InProgress" in f["status"].get("state", "")
            or "Completed" in f["status"].get("state", "")
        )
        for f in files
    )
    if not any_started:
        return "not_started"
    # Check whether any InProgress file is making sufficient progress
    in_progress_files = [
        f for f in files
        if f.get("status") and "InProgress" in f["status"].get("state", "")
    ]
    if not in_progress_files:
        # Nothing is moving bytes, so there is no rate to judge and this is not a
        # stall. Every remaining file is either terminal (done/failed — the
        # completion and problem handlers deal with it) or still waiting in a
        # peer's queue. That second case is NOT self-limiting: a queued file has
        # no byte rate, so it can sit here for the process's whole life while the
        # album reports "downloading" every poll. It is bounded separately, by
        # _mark_queue_wedged's per-file queued_polls counter — deliberately not
        # here, because the stall counter's meaning (consecutive polls of
        # measured no-progress) does not extend to a file that was never measured.
        return "downloading"
    now = time.time()
    any_measurable = False
    making_progress = False
    for f in in_progress_files:
        bytes_now = f["status"].get("bytesTransferred", 0)
        last_bytes = f.get("last_bytes")
        last_time = f.get("last_bytes_time")
        f["last_bytes"] = bytes_now
        f["last_bytes_time"] = now
        if last_bytes is None or last_time is None:
            # First sighting of this file in progress — baseline recorded,
            # nothing to compare against yet.
            continue
        any_measurable = True
        elapsed = max(now - last_time, 1e-9)
        if (bytes_now - last_bytes) / elapsed >= soularr.stalled_speed_threshold:
            making_progress = True
    if not any_measurable:
        # Can't judge progress until a second sample exists; leave the stall
        # counter untouched either way.
        return "downloading"
    if making_progress:
        album_entry["stall_polls"] = 0
        return "downloading"
    album_entry["stall_polls"] = album_entry.get("stall_polls", 0) + 1
    if album_entry["stall_polls"] >= soularr.stalled_speed_polls:
        return "stalled"
    logger.debug(
        f"Slow/stalled poll {album_entry['stall_polls']}/{soularr.stalled_speed_polls} "
        f"for: {album_entry['title']} - {album_entry['artist']}"
    )
    return "downloading"


# Consecutive polls a window gate may hold admission shut over an UNCHANGED set of
# in-flight albums before the driver warns. At the 5s poll this is ~10 minutes —
# comfortably longer than every per-album bound that frees a slot on its own
# (stalled_speed_polls ~1min, not_started_grace_polls and queued_grace_polls
# ~5min each), so a healthy window always turns over well inside it.
_STUCK_WINDOW_POLLS = 120

# Seconds between monitoring polls, in both the batch loop and the windowed
# driver. Read through the package namespace at the sleep itself, like
# _STUCK_WINDOW_POLLS above, so it is patchable rather than frozen at import time
# — a driver test otherwise pays five real seconds per iteration, which is why
# the ones that need several polls used to reach for stdlib time.sleep instead.
POLL_INTERVAL_SECONDS = 5

# Wall-clock budget for file requeues within ONE poll. A requeue runs on the
# driver thread and costs 3-7 s (a download-folder scan, the enqueue, and
# _enqueue_and_register's registration wait, which sleeps 2 s before its first
# look), more while beets saturates the box. When a peer stalls a whole album,
# queued_grace_polls fails every track in the same poll and all their retries
# fall due together, so the driver used to requeue them back to back: MEASURED
# 2026-09-28, 17 requeues in 52 s with no heartbeat, operator pause/stop
# unapplied and the graces not counting (config drive F-16; up to 323 s in the
# original drive). Past the budget, due retries wait for the next poll (their
# back-off has already elapsed, so they are simply next). At least one requeue
# runs per poll, so a slow poll can delay retries but never starve them.
REQUEUE_BUDGET_SECONDS = 10

# Seconds between the windowed driver's passes over albums journaled "importing"
# that no thread owns (see _redrive_orphaned_imports). Long enough that a
# transient cause (a full disk, an unmounted review dir) gets time to clear before
# the next attempt is spent against MAX_IMPORT_RECOVERY_ATTEMPTS; short enough
# that staged audio doesn't sit out of every pipeline's reach for hours.
ORPHAN_IMPORT_RETRY_SECONDS = 600

# How long the driver's published window numbers stay usable.
#
# _claim_limit reads them to answer "how many albums can I START right now" with
# the SAME arithmetic the driver uses to admit. That is only safe while the
# numbers describe the live window: a stream that exited, or a poll wedged in a
# long admit, leaves a snapshot that would otherwise go on authorising claims
# against a window nobody is draining. Generous next to the 5s poll and short
# next to Seekr's 600s lease, so a stalled driver stops claiming long before
# anything it already holds could expire.
WINDOW_SNAPSHOT_MAX_AGE_SECONDS = 120

# The fewest admit workers a CONTINUOUS stream may run with.
#
# enqueue_workers == 1 means no pool: _refill runs inline and the driver blocks
# on the whole batch's search -> match -> enqueue before it can poll again. In a
# run-once cycle that is harmless (there is no cadence to protect, and _refill
# parallelises internally with search_workers). In a continuous stream it stops
# everything the poll does -- completion detection, imports, the not-started
# grace, the status heartbeat -- for as long as a batch of searches takes.
# MEASURED on the live fleet: 73.4s and 74.1s consecutive poll cycles against a
# nominal 5s.
#
# 2 is the correctness floor, not a throughput recommendation: it is the
# smallest value that keeps admission OFF the driver thread. config.ini carries
# the throughput advice.
CONTINUOUS_MIN_ENQUEUE_WORKERS = 2


def effective_enqueue_workers(configured, *, continuous):
    """How many albums this run will admit concurrently.

    Raises a continuous stream to the floor above; never LOWERS a configured
    value, and leaves the discrete path exactly as configured.
    """
    workers = max(1, configured or 1)
    if continuous:
        workers = max(workers, CONTINUOUS_MIN_ENQUEUE_WORKERS)
    return workers

# The driver's most recent view of its own window, or None. Written once per
# poll by monitor_downloads_windowed, read by cli._claim_limit.
_window_snapshot = None


def publish_window_snapshot(*, admitted, transferring, pending, importing,
                            import_backlogged, admission_open=True):
    """Publish what the driver just decided about its own window.

    The driver is the only thing that knows `transferring` (it comes out of the
    poll) and `pending` (the backlog it owns), and it already computes
    `admitted` as total-minus-the-import-tail. Recomputing any of that in
    _claim_limit is what let the two answers drift apart, so they are handed
    over instead.
    """
    global _window_snapshot
    _window_snapshot = {
        # False whenever the driver is refusing to admit for a reason
        # _claim_limit cannot see for itself -- an slskd outage or a shutdown.
        # (A pause it does check, but publishing it here keeps one answer.)
        "admission_open": admission_open,
        "admitted": admitted,
        "transferring": transferring,
        "pending": pending,
        "importing": importing,
        "import_backlogged": import_backlogged,
        # Through the package namespace, like the read below: the two must use
        # ONE clock or a test that patches it sees an age computed from both.
        "at": soularr.time.monotonic(),
    }


def clear_window_snapshot():
    """Forget the published window. Called when the stream ends, and by tests."""
    global _window_snapshot
    _window_snapshot = None


def window_snapshot():
    """The driver's window numbers, or None when stale or never published."""
    snapshot = _window_snapshot
    if snapshot is None:
        return None
    if soularr.time.monotonic() - snapshot["at"] > WINDOW_SNAPSHOT_MAX_AGE_SECONDS:
        return None
    return snapshot


def _album_bytes_landed(album_id, album_entry):
    """
    True when every tracked file of an album whose transfers all report
    "Completed, Succeeded" is actually whole in the slskd download dir -- or when
    it has waited files_settle_grace for that and must now proceed regardless.

    slskd flips a transfer to "Completed, Succeeded" when it STARTS moving the
    finished file from its incomplete dir to the downloads dir, not when that move
    lands; on the separate mounts the shipped compose uses, the move is a
    cross-device copy taking a second or two. Importing inside that window is what
    produced all 114 staging rollbacks in the test environment -- "Source file
    missing at import" when the file was not there yet, "Completeness check
    failed" when it was there but partial -- each of which handed the album back
    to the wanted list while the now-complete bytes stayed in the download folder,
    waiting for the re-search to collide with them. See
    docs/handoff-2026-09-19-soularr-double-downloads.md §7.

    Waiting is strictly better than that: the poll loop simply re-checks the album
    next cycle, with no sleeping and no change to the import path.

    Bounded, though, because "slskd says done but the bytes never appear" is also
    the shape of a genuinely lost file. Past the grace the album goes to the
    importer exactly as it does today, so it ends in the existing, visible failure
    rather than holding a window slot forever. The grace (default 120s) is
    generous against the 0.6-1.8s actually measured; its only cost when it fires
    is the delay before a failure that was going to happen anyway.

    The one exception is a file found STRANDED in slskd's incomplete dir: the peer
    delivered it and slskd never moved it. That file is marked `stranded` and
    re-downloaded on its own through the poll loop's per-file retry ladder
    (downloads_all_done reports it as a problem), rather than importing a short
    album and re-downloading all of it.

    The wait clock lives on the grab-list entry, and is cleared in three places,
    all of them necessary:

      - here, once the bytes land;
      - by the caller, the moment the album stops being all-succeeded -- an
        adopted re-enqueued copy can put a file back to InProgress, and an album
        that is legitimately transferring again must not burn its settle grace;
      - by reconcile_in_flight on resume. The stamp is wall-clock and is
        persisted with the entry, so a resumed album would otherwise carry a
        clock from before the restart -- already expired for any downtime longer
        than the grace -- and skip the wait on exactly the albums a restart makes
        riskiest.
    """
    if not soularr.files_settle_grace:
        # Wait switched off in config: pre-fix behaviour, byte-for-byte.
        album_entry.pop("all_succeeded_at", None)
        return True
    pending = soularr.unlanded_files(album_entry["files"])
    started = album_entry.get("all_succeeded_at")
    if not pending:
        if started is not None:
            album_entry.pop("all_succeeded_at", None)
            logger.debug(
                f"Waited {time.time() - started:.1f}s for slskd to finish writing "
                f"{soularr.album_label(album_entry, album_id)} to the download dir."
            )
        return True
    if started is None:
        album_entry["all_succeeded_at"] = time.time()
        logger.debug(
            f"All transfers succeeded for {soularr.album_label(album_entry, album_id)} "
            f"but {len(pending)} file(s) are not yet whole on disk "
            f"({', '.join(pending[:3])}); waiting up to {soularr.files_settle_grace}s "
            f"for slskd to finish writing them."
        )
        return False
    waited = time.time() - started
    if waited < soularr.files_settle_grace:
        return False
    album_entry.pop("all_succeeded_at", None)
    # Where did the bytes actually go? slskd reporting a transfer it never
    # delivered leaves them in its incomplete dir, and naming that here is the
    # whole difference between a diagnosis and "Source file missing at import".
    # Unset incomplete_dir (the default) yields nothing and the clause is omitted.
    # Judged per FILE, not by basename: a multi-disc album repeats basenames
    # across its disc folders, and marking a landed twin stranded would make the
    # retry ladder delete its good copy and download it again.
    unlanded = [f for f in album_entry["files"] if soularr.unlanded_files([f])]
    stranded = soularr.find_in_incomplete(unlanded)
    if stranded:
        # slskd reported these transfers succeeded and never moved the bytes out
        # of its incomplete dir. The PEER delivered -- so fetch just these files
        # again through the per-file retry ladder (downloads_all_done now reports
        # them as problems) instead of importing a short album. Importing it
        # rolled the album back, the re-search went straight back to the same
        # peer, and the whole album downloaded a second time on top of the first
        # copy (downloader1, 2026-09-25: Hemp Gru, Andre Nickatina). Bounded by
        # max_file_retries like any other file retry.
        name, (path, size) = sorted(stranded.items())[0]
        for file in unlanded:
            if file["filename"].split("\\")[-1] in stranded:
                file["stranded"] = True
        logger.warning(
            f"{len(stranded)} file(s) of {soularr.album_label(album_entry, album_id)} "
            f"were still in slskd's incomplete dir {waited:.0f}s after slskd reported "
            f"every transfer succeeded (e.g. {path}, {size / 1048576:.1f} MB): slskd "
            f"never finished moving them. Downloading just those file(s) again; "
            f"the rest of the album stays where it is."
        )
        return False
    logger.warning(
        f"{len(pending)} file(s) of {soularr.album_label(album_entry, album_id)} were "
        f"still not whole in the download dir {waited:.0f}s after slskd reported every "
        f"transfer succeeded ({', '.join(pending[:3])}); importing anyway, which will "
        f"fail the album for re-search if they really are gone."
    )
    return True


def _mark_queue_wedged(album_entry):
    """
    Per-file counter for tracks sitting in a peer's upload queue without ever
    starting. Returns the files whose wait has passed queued_grace_polls.

    Closes the one gap between the two bounds that already exist. An album with
    NO started file is "not_started" and is reclaimed by not_started_grace_polls;
    an album with an InProgress file that stops moving bytes is caught by the
    byte-rate detector (stalled_speed_polls). An album that is PARTLY complete
    with its remainder queued is in neither bucket: the first completed track
    makes any_started true (so it leaves not_started for good), while a queued
    track has no byte rate for the stall detector to measure — classify_album_state
    returns "downloading" and never touches the stall counter. Such an album was
    never imported (not done), never failed (a queued file is not a problem
    state) and never re-searched, so it held a window slot for the process's whole
    life; enough of them pinned `transferring` at max_transferring_albums and
    admission stopped for good.

    Only counting is done here. The escalation is deliberately NOT a new failure
    path: a wedged file is handed to handle_failed_file, the same ladder an
    operator's manual cancel triggers — retry that one file (leaving the album's
    completed siblings enqueued and on disk) up to max_file_retries, then fail
    the whole album so it returns to the wanted list and is re-searched.

    A track that starts transferring or reaches any terminal state clears its
    counter, so the grace only ever counts CONSECUTIVE queued polls.
    """
    wedged = []
    for tracked in album_entry["files"]:
        status = tracked.get("status") or {}
        state = status.get("state") or ""
        # InProgress = moving (the stall detector's job from here). "Completed,
        # ..." = terminal, success or failure (the completion / problem handlers'
        # job). Everything else — Queued, Requested, Initializing — is waiting on
        # the peer, which is what this bound exists for.
        if "InProgress" in state or "Completed" in state:
            tracked.pop("queued_polls", None)
            continue
        tracked["queued_polls"] = tracked.get("queued_polls", 0) + 1
        if tracked["queued_polls"] >= soularr.queued_grace_polls:
            wedged.append(tracked)
    return wedged


def _release_album_load(album_entry, album_id=None):
    """
    Decrement user_load for each username this album reserved at enqueue time
    (stored as reserved_users by enqueue_plan and find_download), exactly once
    per reservation. Called whenever an album leaves grab_list so a long-running
    windowed/daemon stream doesn't see user_load grow monotonically and skew
    least-loaded peer selection. An entry without reserved_users (a resumed
    album persisted by an older version) is a no-op.

    Also drops the album's download-folder claims (H4). Both reservations are
    taken together at candidate selection, so they are given back together --
    keeping them in one function is what stops a new exit path releasing one and
    leaking the other. album_id is optional only for callers that predate the
    folder claim; without it the folders stay claimed until a resume rebuilds.
    """
    if album_id is not None:
        soularr.release_folder_claims(album_id)
    reserved = album_entry.get("reserved_users")
    if not reserved:
        return
    with soularr.enqueue_lock:
        for username in reserved:
            soularr.user_load[username] = max(0, soularr.user_load.get(username, 0) - 1)


def _count_redrive_failure(grab_list, album_id, exc, where="re-drive"):
    """Charge one failed re-drive to the journaled entry; park it at the ceiling.

    The count lands on the LIVE journal entry, so it is written under
    grab_list_lock -- save_grab_list_locked deep-copies that entry under the same
    lock, and inserting a key while it iterates is the "dictionary changed size"
    crash _poll_cycle's copy-to-the-worker exists to prevent. The ceiling check
    itself (which writes the parked store) runs on a copy, outside the lock.
    """
    with soularr.grab_list_lock:
        journaled = grab_list.get(album_id)
        working = dict(journaled) if journaled is not None else None
    if working is None:
        return
    parked = soularr.count_failed_import_attempt(working, album_id, where, exc)
    with soularr.grab_list_lock:
        if parked:
            entry = grab_list.pop(album_id, None)
        else:
            entry = None
            if album_id in grab_list:
                # Both fields the ceiling reads back on the next failure.
                for key in ("import_attempts", "import_failure_mark"):
                    if key in working:
                        grab_list[album_id][key] = working[key]
    if entry is not None:
        soularr._release_album_load(entry, album_id)
    soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)


def _launch_import(album_data, grab_list, failed_grab, import_threads,
                   failed_grab_lock, recovering=False, owned=False):
    """Start an import worker for `album_data`, owning the album BEFORE it runs.

    Ownership used to be taken by the worker itself, once scheduled. The album is
    already journaled "importing" by then, so in that gap a re-drive pass or a
    force import saw an "importing" album nobody owned and imported it again.

    Ownership is check-and-take in ONE locked step, the same rule
    tasks.run_journal_half follows: the album is journaled "importing" before this
    runs, so a force import can claim it in between, and an unconditional add
    would then import it twice. Returns False (nothing launched) when another
    importer already owns it. `owned=True` means the caller already took
    ownership under the lock (the orphan pass does, in its snapshot).
    """
    album_id = album_data.get("album_id")
    if not owned:
        with soularr.grab_list_lock:
            if album_id in soularr._import_owned:
                logger.info(
                    f"Import of album {soularr.album_label(album_data, album_id)} "
                    f"not launched: another importer already owns it."
                )
                return False
            soularr._import_owned.add(album_id)
    t = threading.Thread(
        target=soularr._run_threaded_import,
        args=(copy.deepcopy(album_data), grab_list, failed_grab, failed_grab_lock,
              recovering),
        daemon=True,
    )
    try:
        t.start()
    except BaseException:
        with soularr.grab_list_lock:
            soularr._import_owned.discard(album_id)
        raise
    import_threads.append(t)
    return True


def _redrive_orphaned_imports(grab_list, failed_grab, import_threads, failed_grab_lock):
    """Re-drive every album journaled "importing" that no import thread owns.

    Such an album's import thread raised, a prior run left it, or recovery stopped
    short on an unreachable Seekr -- leaving its audio staged under
    .staging/<album_id>/. _poll_cycle skips "importing" entries and
    recover_pending_imports runs only at stream start, so in continuous mode
    nothing retried it until the process restarted: the staged bytes sat out of
    every pipeline's reach, and counted against the disk gate's resume threshold,
    for the life of the daemon.

    Re-driven in recovery mode, exactly as a restart would: process_completed_album
    is idempotent under recovering=True. A continuous stream also relies on this
    for the residuals a PRIOR run left, instead of re-driving them one at a time
    before the driver starts (see daemon._run_continuous). Each failure counts
    against MAX_IMPORT_RECOVERY_ATTEMPTS and parks the album at the ceiling.
    Returns the ids launched.
    """
    now = soularr.time.time()
    with soularr.grab_list_lock:
        orphans = [
            (aid, copy.deepcopy(entry)) for aid, entry in grab_list.items()
            if isinstance(entry, dict)
            and entry.get("import_state") == "importing"
            and aid not in soularr._import_owned
        ]
        # Put to work now, so the backpressure valve meters it as live
        # (_importing_counts): a prior run's residual carries an old stamp.
        for aid, _ in orphans:
            grab_list[aid]["import_started_at"] = now
        # Owned in the SAME locked step that saw them unowned. Taking ownership
        # later, per launch, left a window in which a force import
        # (tasks.run_journal_half) could claim one of these too, and both would
        # import it.
        for aid, _ in orphans:
            soularr._import_owned.add(aid)
    if not orphans:
        return []
    logger.info(
        f"Re-driving {len(orphans)} import(s) left journaled with no import "
        f"thread: {', '.join(soularr.album_label(e, aid) for aid, e in orphans)}"
    )
    launched = 0
    try:
        for aid, entry in orphans:
            entry["album_id"] = aid
            _launch_import(entry, grab_list, failed_grab, import_threads,
                           failed_grab_lock, recovering=True, owned=True)
            launched += 1
    finally:
        # The launch that raised, and every one never reached, has no thread: none
        # may stay owned by nobody, or every later pass would skip it.
        if launched < len(orphans):
            with soularr.grab_list_lock:
                for aid, _ in orphans[launched:]:
                    soularr._import_owned.discard(aid)
    return [aid for aid, _ in orphans]


def _run_threaded_import(album_data, grab_list, failed_grab, failed_grab_lock,
                         recovering=False):
    """
    Import one completed album, then retire it from grab_list and slskd.

    album_data is the calling thread's PRIVATE copy of the journaled entry, never
    the object in grab_list — the importer mutates it without holding
    grab_list_lock, which would race the journal snapshot. See the call site.

    Module-level (rather than a closure in _poll_cycle) so the ownership bracket
    below is directly testable. Phase 4.8: the album is still in grab_list marked
    import_state="importing" when this starts — it is removed only once the import
    FINISHES, so a crash/shutdown mid-move leaves it journaled for recovery
    instead of lost. On a normal return (import success OR a clean rolled-back
    failure) we remove it here, under grab_list_lock (the contract changed from
    Phase 1, where the import thread never touched grab_list — this is why 4.8
    needs 4.4's lock). An unexpected crash leaves it marked "importing", and the
    windowed driver's next orphan pass re-drives it (_redrive_orphaned_imports).

    The album id is published in soularr._import_owned for the whole run, so a
    force import (tasks.run_journal_half) can tell an album whose import is
    genuinely in flight from one merely wearing the "importing" label after a
    crash. Released in a finally: an id left owned by a dead thread would be
    skipped by every later pass.

    `recovering` marks a re-drive (_redrive_orphaned_imports): the files are
    already staged, and a failure is counted toward the park ceiling. A crash on
    the normal path is not counted -- the re-drives that follow it are.
    """
    album_id = album_data.get("album_id")
    with soularr.grab_list_lock:
        soularr._import_owned.add(album_id)
    try:
        thread_failed = []

        def on_beets_start():
            # album_data is this worker's copy; the flag has to reach the journal.
            soularr.journal_beets_started(grab_list, album_id)

        try:
            if recovering:
                soularr.process_completed_album(
                    album_data, thread_failed, recovering=True,
                    on_beets_start=on_beets_start)
            else:
                soularr.process_completed_album(
                    album_data, thread_failed, on_beets_start=on_beets_start)
        except Exception as ex:                      # noqa: BLE001
            if isinstance(ex, soularr.claims.ClaimUnavailable):
                # Seekr unreachable: nothing learned about the album, so it is
                # never charged against the park ceiling.
                logger.warning(
                    f"Import of album {soularr.album_label(album_data, album_id)} "
                    f"deferred: {ex}. It stays marked importing and is re-driven "
                    f"automatically."
                )
            elif recovering:
                # count_failed_import_attempt logs the traceback itself.
                _count_redrive_failure(grab_list, album_id, ex)
            else:
                logger.exception(
                    f"Import crashed for album "
                    f"{soularr.album_label(album_data, album_id)}; left marked "
                    f"importing and re-driven automatically."
                )
            if thread_failed:
                with failed_grab_lock:
                    failed_grab.extend(thread_failed)
            return
        if thread_failed:
            with failed_grab_lock:
                failed_grab.extend(thread_failed)
        with soularr.grab_list_lock:
            entry = grab_list.pop(album_id, None)
        # Release the album's user_load reservation exactly once, outside the lock
        # (it takes enqueue_lock). A resumed/recovered album carries no reservation,
        # so this is a no-op there.
        if entry is not None:
            soularr._release_album_load(entry, album_id)
        soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
        # Clear this album's now-finished transfers from slskd, scoped to its own
        # files so still-in-flight albums keep their succeeded tracks (a global
        # remove_completed_downloads here would wipe those). Done after the import
        # completes, so a crash leaves the album "importing" for recovery instead.
        soularr._remove_album_downloads(album_data["files"])
        # Its cover image: cleared when it was staged, cancelled (and its partial
        # deleted) when it had not arrived by import time.
        soularr.clear_artwork_transfers(album_data)
    finally:
        with soularr.grab_list_lock:
            soularr._import_owned.discard(album_id)


def _poll_cycle(grab_list, failed_grab, import_threads, failed_grab_lock):
    """
    Run one monitoring poll over every album in grab_list: read statuses, handle
    vanished transfers, classify state, drive per-file recovery / rejection /
    completion, and launch import threads for finished albums. Extracted from
    monitor_downloads so the batch loop and the windowed driver share identical
    per-album handling.

    failed_grab_lock guards threaded_import's failed_grab.extend across import
    threads; it is created once per monitor run and passed in (not per cycle) so
    threads from different cycles serialize on the same lock.

    Returns (any_downloading, read_failed_ids, state_by_id):
      any_downloading - True if at least one album is still actively downloading
                        (or in its vanished-transfer grace), so the loop must keep
                        cycling.
      read_failed_ids - album ids whose status couldn't be read this cycle (so the
                        caller doesn't mis-record them as "deferred").
      state_by_id     - {album_id: classified state} for albums whose status read
                        cleanly this cycle. Lets the windowed grace handler act on
                        the not_started state without re-classifying (classify_album_state
                        mutates the stall counter and must run exactly once per
                        album per cycle).
    """
    requeue_budget = {"deadline": time.monotonic() + REQUEUE_BUDGET_SECONDS,
                      "started": 0, "deferred": 0}

    def block_failing_peers(usernames, failures=1):
        """
        Temporarily block the given peer(s) for the current album so they aren't
        retried for it until the block decays. Recorded immediately on the first
        failed transfer — a failed download is a per-peer problem, so the album
        itself stays wanted and is re-searched against other peers next run rather
        than being counted toward the album-level search denylist.

        `failures` is how many failures this one event counts for. It stays at 1
        for an ordinary failed transfer, which is transient — a peer that went
        offline mid-album deserves another go at it. Callers pass the threshold
        only for a DETERMINISTIC failure, one that will repeat identically on
        every retry; see the re-enqueue exhaustion in handle_failed_file.
        """
        if not soularr.enable_download_blocklist:
            return
        recorded = False
        for username in {u for u in usernames if u}:
            soularr.block_album_user(
                soularr.download_blocklist, album_id, username,
                soularr.max_peer_download_failures, failures=failures,
            )
            recorded = True
        if recorded:
            soularr.save_download_blocklist(soularr.download_blocklist_path, soularr.download_blocklist)

    def delete_album(reason, block_users=None, block_failures=1):
        if block_users:
            block_failing_peers(block_users, failures=block_failures)
        soularr.cancel_and_delete(grab_list[album_id]["files"]
                                  + (grab_list[album_id].get("extras") or []))
        logger.info(f"{reason} Album: {grab_list[album_id]['title']} Artist: {grab_list[album_id]['artist']}")
        failed_grab.append({
            "id": album_id,
            "title": grab_list[album_id]["title"],
            "artistName": grab_list[album_id]["artist"],
        })
        soularr.stats_record_grab(grab_list[album_id], "download_failed", album_id=album_id)
        soularr._release_album_load(grab_list[album_id], album_id)
        # GIVE THE LEASE BACK. This album stays WANTED -- the whole point of the
        # per-peer blocklist is that it is "retried from another peer next run"
        # -- and that sentence is only true if some stack can claim it. The
        # holder never can: Seekr's claim SELECT excludes every live lease
        # including the caller's own, and the heartbeat renews for the life of
        # the daemon, so an album failed here and kept was wanted, leased and
        # unreachable by the whole fleet for ever, at the cost of one permanent
        # claim slot.
        #
        # In a fleet the release is better than a local retry as well: another
        # stack is a different Soulseek account with a different view of the
        # peers, which is exactly what "from another peer" wants.
        soularr.claims.release_if_held([album_id])
        # Phase 4.4: del + serialize while a background admit pool may be inserting
        # into grab_list. The del is an atomic single-key op (safe vs. a concurrent
        # insert of a different key under the GIL); save_grab_list_locked deep-copies
        # under grab_list_lock so the serialization never races an insert.
        del grab_list[album_id]
        soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)

    def handle_failed_file(file, problems):
        """
        Recovery path for a single file that ended in a non-terminal-success
        state — TimedOut, Errored, Cancelled or Aborted. Retries the file up to
        max_file_retries times before giving up; if it can't be recovered the
        *whole* album is failed (delete_album) so it returns to the wanted list
        and is re-searched next run. Crucially, the file is never dropped from
        tracking on its own: a partially-successful album must never be imported
        truncated.

        Cancelled/Aborted are treated identically to TimedOut/Errored. A peer (or
        slskd) killing one transfer mid-album is transient — often the peer went
        offline — so it deserves the same retry, and on permanent failure the
        album fails as a unit rather than importing short.

        Uses a non-blocking exponential back-off: on first detection the file is
        given a "retry_after" timestamp (file_retry_base_delay * 2^attempt seconds
        from now) and we return immediately so the monitor loop keeps polling every
        other album. The actual requeue happens on a later poll cycle once the
        back-off has elapsed.
        Returns True if the album was deleted and the outer loop should break.
        """
        # Every file failing reads as a peer that went away -- but a stranded file
        # (slskd never moved bytes the peer DID deliver) says nothing about the
        # peer, and a single is one file, so it would never reach the retry below.
        if (len(problems) == len(grab_list[album_id]["files"])
                and not any(p.get("stranded") for p in problems)):
            delete_album("Failed grab of", block_users=[p["username"] for p in problems])
            return True
        max_retries = soularr.max_file_retries
        base_delay = soularr.file_retry_base_delay
        for download_file in grab_list[album_id]["files"]:
            if file["filename"] != download_file["filename"]:
                continue
            now = time.time()
            attempt = download_file.get("retry", 0)
            if "retry_after" in download_file:
                # Back-off not elapsed yet — leave it for a future poll cycle.
                if now < download_file["retry_after"]:
                    return False
                # Back-off elapsed, but this poll's requeue budget may be spent
                # (see REQUEUE_BUDGET_SECONDS): then it goes next poll.
                if (requeue_budget["started"]
                        and time.monotonic() >= requeue_budget["deadline"]):
                    requeue_budget["deferred"] += 1
                    return False
                requeue_budget["started"] += 1
                # Back-off elapsed: perform the requeue.
                del download_file["retry_after"]
                size = file["size"]
                data_dict = [{"filename": file["filename"], "size": size}]
                logger.info(f"Requeueing file (attempt {attempt}/{max_retries}): {file['filename']}")
                # Drop the failed transfer instead of just overwriting its id below,
                # which left an orphaned row in slskd for every retry.
                try:
                    soularr.slskd.transfers.cancel_download(
                        username=file["username"], id=download_file["id"], remove=True)
                except Exception:
                    logger.debug(
                        f"Could not remove the failed transfer for {file['filename']} "
                        f"before requeueing", exc_info=True)
                # Clear the path the retry will write to. slskd renames rather than
                # overwrites, so a leftover from the previous attempt would make the
                # retry land as "<stem>_<ticks><ext>" -- surplus that parks the album
                # once it reaches a staging folder. Scoped to this file's own name,
                # so the album's sibling transfers are untouched.
                soularr.remove_local_file_and_orphans(
                    soularr.local_download_path(file),
                    file["filename"].split("\\")[-1])
                # keep_filenames: the album's other tracked transfers live in the
                # same slskd directory, and slskd_do_enqueue's unrequested-file
                # sweep would otherwise cancel-and-remove them all on every retry.
                requeue = soularr.slskd_do_enqueue(
                    file["username"], data_dict, file["file_dir"],
                    keep_filenames={f["filename"] for f in grab_list[album_id]["files"]
                                    + (grab_list[album_id].get("extras") or [])},
                )
                if requeue is not None:
                    download_file["id"] = requeue[0]["id"]
                    # A fresh transfer: whatever stranded the old one, this one
                    # is judged on its own state from here.
                    download_file.pop("stranded", None)
                    _ = soularr.slskd_download_status(grab_list[album_id]["files"])
                else:
                    # Re-enqueue failed (e.g. slskd timed out surfacing the new
                    # transfer). Treat this as one spent retry rather than giving
                    # up immediately — a transient slskd timeout under load is not
                    # the same as a peer permanently failing to deliver the file.
                    if attempt >= max_retries:
                        # Every attempt of the ladder was refused, so this is no
                        # longer plausibly transient: slskd would not take the file
                        # back however often we ask. The usual cause is a ghosted
                        # transfer — held in slskd's Soulseek client but not its own
                        # store — which keeps refusing until slskd restarts. Charge
                        # the threshold so the re-search takes this peer out of the
                        # album rather than handing it straight back and running the
                        # same doomed ladder again. Contrast the download-error
                        # exhaustion below, which stays at one failure because a peer
                        # going offline mid-album is genuinely transient.
                        delete_album("Failed grab of", block_users=[file["username"]],
                                     block_failures=soularr.max_peer_download_failures)
                        return True
                    delay = base_delay * (2 ** attempt)
                    download_file["retry_after"] = now + delay
                    download_file["retry"] = attempt + 1
                    logger.warning(
                        f"Re-enqueue failed (attempt {attempt + 1}/{max_retries}), "
                        f"retrying in {delay:.0f}s: {file['filename']}"
                    )
                return False
            # First detection of this error (no retry_after). Give up if retries
            # are exhausted; otherwise schedule the next attempt.
            if attempt >= max_retries:
                delete_album("Failed grab of", block_users=[file["username"]])
                return True
            delay = base_delay * (2 ** attempt)
            download_file["retry_after"] = now + delay
            download_file["retry"] = attempt + 1
            logger.info(
                f"Download error (attempt {attempt + 1}/{max_retries}), "
                f"scheduling requeue in {delay:.0f}s: {file['filename']}"
            )
            return False
        return False

    def handle_status_read_failure(album_id):
        """
        Called when slskd_download_status couldn't read every file's status for
        the album. Two cases:
          - At least one file is flagged status_missing (slskd 404'd it): the
            transfer vanished from slskd and the album can never complete. Count
            it; once it persists for vanished_transfer_polls consecutive cycles,
            fail the album (cancel any survivors, drop it, record the failure) so
            it returns to the wanted list and is re-searched next run. Without
            this an album whose transfers disappeared would be skipped every cycle
            and carried in grab_list.json forever, never re-downloaded.
          - No file is missing (purely transient read failure, e.g. slskd briefly
            unreachable): reset the counter and defer the album to the next run, so
            a momentary blip never fails it.
        Returns True while the album is still pending in its vanished-transfer
        grace window — the monitor loop must keep cycling so the grace can elapse
        and the album be failed within this run (a missing transfer otherwise
        leaves nothing "downloading", and the loop would exit before the grace
        counter ever reached the threshold). Returns False once the album is
        failed/deleted, or for a transient failure (deferred like any other
        unreadable album).
        """
        files = grab_list[album_id]["files"]
        if not any(f.get("status_missing") for f in files):
            grab_list[album_id].pop("vanished_polls", None)
            return False
        grab_list[album_id]["vanished_polls"] = grab_list[album_id].get("vanished_polls", 0) + 1
        if grab_list[album_id]["vanished_polls"] >= soularr.vanished_transfer_polls:
            delete_album(
                "Transfers vanished from slskd for",
                block_users=[f.get("username") for f in files if f.get("status_missing")],
            )
            return False
        logger.warning(
            f"Transfer(s) missing from slskd "
            f"{grab_list[album_id]['vanished_polls']}/{soularr.vanished_transfer_polls} "
            f"for: {grab_list[album_id]['title']} - {grab_list[album_id]['artist']} — "
            f"will fail the album if they don't reappear."
        )
        return True

    def _rejection_already_noted(entry, username):
        """
        True when `username`'s refusal of THIS album has already been counted.

        The tally feeds a GLOBAL auto-block (ignored_users, persisted to
        rejected_users.txt) that skips the peer for every album, so it must count
        one refusal per album+peer — not one per rejected file. A peer whose
        upload queue is full typically rejects several of an album's tracks at
        once, frequently within a single poll cycle: counting each file separately
        let one album alone trip max_user_rejections and sideline an otherwise-good
        peer. (Observed in production: two tracks of the same album rejected in the
        same second were counted as rejections 4/5 and 5/5, banning the peer — back
        when the ban was also permanent; it now decays via
        rejection_ban_decay_hours.)

        The marker is recorded on the album entry, so it also survives being
        persisted to grab_list.json and reloaded — a peer that refuses the same
        album across poll cycles is still counted once for that album.

        Legacy: before album-level tracking the marker lived on each file as
        "rejection_noted". Seed from any such flags so an album already in flight
        across an upgrade isn't re-counted once.
        """
        noted = entry.get("noted_rejections")
        if noted is None:
            noted = []
            for tracked in entry.get("files", []):
                previous = tracked.get("username")
                if tracked.get("rejection_noted") and previous and previous not in noted:
                    noted.append(previous)
            entry["noted_rejections"] = noted
        return username in noted

    def handle_rejected(file, problems):
        """
        On any rejection, increments the rejecting user's rejection count and
        blocks them if the threshold is reached. Then deletes the album so it
        will be re-searched on the next run and a different user can be tried.

        If other files in the album are still InProgress or Queued at the time
        of the rejection, the album deletion is deferred: those transfers are
        allowed to complete or fail on their own rather than being cancelled
        mid-download. The user-blocking logic runs at most once per album+peer
        (see _rejection_already_noted), no matter how many of the album's files
        that peer rejects. Once all files have reached terminal states, the album
        is cleaned up.

        Returns True if the album was deleted; False if deletion was deferred.
        """
        rejecting_user = file["username"]
        entry = grab_list[album_id]
        already_noted = _rejection_already_noted(entry, rejecting_user)
        if not already_noted:
            # Mark before counting so every later rejected file of this album
            # from the same peer — including ones in this same poll cycle — is
            # recognised as the same refusal.
            entry["noted_rejections"].append(rejecting_user)
            # First detection: record the rejection count and apply user blocking.
            # Drop rejections that have aged out of the decay window, then record
            # this one. The effective tally is the number of recent timestamps.
            recent = soularr.prune_old_rejections(soularr.user_rejections.get(rejecting_user, []), soularr.rejection_decay_hours)
            recent.append(datetime.now().strftime(soularr.REJECTION_TS_FORMAT))
            soularr.user_rejections[rejecting_user] = recent
            rejection_count = len(recent)
            # Persist immediately so the tally survives across runs (and a mid-run
            # crash) rather than only living in memory for this invocation.
            soularr.save_rejections(soularr.rejections_path, soularr.user_rejections)
            logger.info(
                f"User {rejecting_user} rejected a download "
                f"({rejection_count}/{soularr.max_user_rejections}): {file['filename']}"
            )
            if rejection_count >= soularr.max_user_rejections:
                if rejecting_user not in soularr.ignored_users:
                    soularr.ignored_users.append(rejecting_user)
                    # Stamp the ban with its start time so it decays
                    # (rejection_ban_decay_hours) instead of lasting forever.
                    # Reload first so a ban recorded by another process — and any
                    # ban that has since decayed — is reconciled, not clobbered.
                    bans = soularr.load_rejected_users(
                        soularr.rejected_users_path, soularr.rejection_ban_decay_hours)
                    bans[rejecting_user] = datetime.now().strftime(
                        soularr.REJECTED_USER_TS_FORMAT)
                    soularr.save_rejected_users(soularr.rejected_users_path, bans)
                    decay = soularr.rejection_ban_decay_hours
                    logger.warning(
                        f"User {rejecting_user} has been auto-added to ignored_users "
                        f"after {rejection_count} rejected download(s); "
                        + (f"the ban lifts after {decay}h" if decay and decay > 0
                           else "the ban is permanent (rejection_ban_decay_hours = 0)")
                    )
        # Check whether any file is still actively transferring. If so, defer
        # the album deletion so in-flight tracks can complete or fail on their
        # own instead of being cancelled mid-download.
        #
        # What still justifies keeping the album alive after this refusal?
        #
        #   - any file actually moving bytes, from any peer: real progress.
        #   - any file still pending at a DIFFERENT peer: a multi-disk release
        #     can be spread across peers, and one peer's full queue says nothing
        #     about another's. Killing the album here cancelled that peer's
        #     perfectly good transfer and re-searched the whole release.
        #
        # A file still pending at the REJECTING peer is not a reason to wait: a
        # refusal means that peer's upload queue is full, so its other queued
        # tracks are going nowhere either — which is what the original
        # InProgress-only rule was reaching for.
        #
        # That rule was written this narrowly for a second reason, now fixed:
        # deferring on a queued sibling used to hang the album forever, because
        # nothing bounded a permanently-queued file. _mark_queue_wedged now does,
        # unconditionally — including for albums carrying a problem file like
        # this one — so a deferral here is always bounded.
        still_active = any(
            f.get("status") and (
                "InProgress" in (f["status"].get("state") or "")
                or ("Completed" not in (f["status"].get("state") or "")
                    and f.get("username") != rejecting_user)
            )
            for f in grab_list[album_id]["files"]
        )
        if still_active:
            return False
        delete_album("Rejected download, re-queuing for next search run:", block_users=[rejecting_user])
        return True

    # classify_album_state mutates the stall counter as a side effect, so it must
    # be called exactly once per album per cycle. any_downloading tracks whether
    # any album is still actively downloading (or in vanished-transfer grace) and
    # still tracked after its handlers ran.
    any_downloading = False
    # Albums whose status couldn't be read this cycle (transient slskd error). They
    # survive in grab_list but their real state is unknown this cycle, so they must
    # not be recorded as "deferred" (not-yet-started) if the loop exits now.
    read_failed_ids = set()
    # Classified state per album (cleanly-read albums only) so the windowed grace
    # handler can act on not_started without re-classifying.
    state_by_id = {}
    # Phase 4.4: snapshot the keys under grab_list_lock so a background admit worker
    # inserting a new entry can't raise "dictionary changed size during iteration"
    # here. We then iterate the snapshot lock-free — the slow per-album work (status
    # reads, requeues, the import launch) must NOT hold the lock. Admit workers only
    # INSERT new keys (never touch existing entries), so reading grab_list[album_id]
    # below is safe against them; the lock is needed only for the iteration/serialize.
    with soularr.grab_list_lock:
        album_ids = list(grab_list.keys())
    # ONE bulk transfer read per poll cycle instead of one HTTP GET per tracked
    # file: per-file reads sustain ~N_files/5 requests per second (a full
    # 50-album window is ~100 req/s around the clock), which dominated idle CPU
    # in both the Soularr and slskd containers. bulk_failed = slskd couldn't be
    # queried at all — every album is then deferred as a transient unknown this
    # cycle (mark_statuses_unreadable) without falling back to hammering
    # per-file requests against an slskd that is already struggling. Skipped
    # entirely when nothing needs polling (empty window / everything importing).
    downloads_index = None
    bulk_failed = False
    if any(
        (entry := grab_list.get(aid)) is not None
        and entry.get("import_state") != "importing"
        for aid in album_ids
    ):
        downloads_index = soularr.fetch_downloads_index()
        bulk_failed = downloads_index is None
    for album_id in album_ids:
        # An "importing" entry may be popped by its import thread at any moment, so
        # a `in grab_list` check followed by a subscript could still KeyError in the
        # gap; take one .get() snapshot instead. Past the importing check below the
        # entry is owned by this thread and can't vanish.
        entry = grab_list.get(album_id)
        if entry is None:
            continue
        # Phase 4.8: an album whose import is in flight (marked "importing") is owned
        # by its import thread (which removes it on completion) or by startup
        # recovery — don't re-poll/re-classify/re-import it. It keeps grab_list
        # non-empty (so the windowed driver waits for the import) but is excluded from
        # any_downloading and state_by_id so it neither hangs the loop nor counts as
        # transferring.
        if entry.get("import_state") == "importing":
            continue
        read_ok = (
            soularr.mark_statuses_unreadable(grab_list[album_id]["files"])
            if bulk_failed
            else soularr.slskd_download_status(grab_list[album_id]["files"], index=downloads_index)
        )
        if not read_ok:
            # Couldn't read every file's status. Either the transfers vanished from
            # slskd (absent from the bulk read — fail the album after a grace
            # period) or the bulk read itself failed (transient — defer this
            # cycle). Don't fall through to classification.
            # While an album sits in its vanished-transfer grace window, keep the
            # loop alive so the grace can elapse and the album be failed this run.
            read_failed_ids.add(album_id)
            if handle_status_read_failure(album_id):
                any_downloading = True
            continue
        # All statuses read cleanly — clear any pending vanished-transfer grace.
        grab_list[album_id].pop("vanished_polls", None)
        album_done, problems = soularr.downloads_all_done(grab_list[album_id]["files"])
        if not album_done:
            # Drop any settle clock: whatever it was waiting for, this album is
            # transferring again (an adopted re-enqueued copy puts a succeeded file
            # back to InProgress) and must get a full grace when it next completes.
            grab_list[album_id].pop("all_succeeded_at", None)
        state = soularr.classify_album_state(grab_list[album_id])
        state_by_id[album_id] = state
        if state == "not_started":
            logger.debug(
                f"Album not yet started, deferring: "
                f"{grab_list[album_id]['title']} - {grab_list[album_id]['artist']}"
            )
            continue
        if state == "stalled":
            # Block the peer(s) we were still waiting on — the ones whose transfers
            # never finished — not any disk that already succeeded.
            delete_album(
                "Stalled (no transfer progress) for",
                block_users=[
                    f.get("username") for f in grab_list[album_id]["files"]
                    if not (f.get("status") and "Completed, Succeeded" in f["status"].get("state", ""))
                ],
            )
            continue
        # state == "downloading": handle problems or completion normally
        if problems is not None:
            logger.debug(
                f"Download problems detected for album "
                f"{soularr.album_label(grab_list.get(album_id), album_id)}")
            for file in problems:
                logger.debug(f"Checking {file['filename']}")
                if file.get("stranded"):
                    # Its transfer reads Succeeded; the retry ladder is how the
                    # file gets fetched again (see _album_bytes_landed).
                    if handle_failed_file(file, problems):
                        break
                    continue
                match file["status"]["state"]:
                    case ("Completed, Cancelled" | "Completed, Aborted"
                          | "Completed, TimedOut" | "Completed, Errored"):
                        if handle_failed_file(file, problems):
                            break
                    case "Completed, Rejected":
                        if handle_rejected(file, problems):
                            break
        else:
            if album_done:
                if not soularr._album_bytes_landed(album_id, grab_list[album_id]):
                    # slskd is still copying the last file(s) out of its incomplete
                    # dir. Leave the album tracked and keep the driver awake so this
                    # cycle re-checks it, instead of staging bytes that aren't there
                    # yet and rolling the whole album back.
                    any_downloading = True
                    continue
                album_data = grab_list[album_id]
                album_data["album_id"] = album_id
                logger.info(f"Completed download of Album: {album_data['title']} Artist: {album_data['artist']}")
                # Phase 4.8: journal the import as in-flight and PERSIST it BEFORE
                # launching the import thread; the album is removed from grab_list
                # only when the import finishes (in threaded_import). So a crash or a
                # shutdown-drain timeout mid-move leaves the album in the persisted
                # grab_list marked "importing" — reconcile keeps it and the next
                # re-drive (the driver's orphan pass, or a discrete run's startup
                # recovery) repeats the idempotent import, instead of the album being
                # silently lost (the orphan-album race).
                #
                # Under the lock, and both keys in ONE step: the instant
                # import_state reads "importing", force import
                # (tasks.run_journal_half) may claim and copy this entry under the
                # same lock. Added outside it, import_started_at could land
                # mid-copy -- "dictionary changed size during iteration", raised
                # after force import took ownership and before its release, which
                # stranded the album owned by nobody until a restart.
                with soularr.grab_list_lock:
                    album_data["import_state"] = "importing"
                    album_data["import_started_at"] = soularr.time.time()
                soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
                # Hand the worker its OWN copy, never the journaled object. The
                # importer adds keys to the entry (import_folder) and to every file
                # dict (import_path, beets_consumed) as it runs, and it holds no
                # lock while doing so — grab_list_lock only ever excluded the admit
                # path (Phase 4.4, which predates this journaling and assumes admit
                # workers "only INSERT new keys, never touch existing entries").
                # Sharing the live entry broke that assumption: a poll-thread
                # save_grab_list_locked deep-copying the journal would iterate a file
                # dict while the import thread inserted into it, raising
                # "dictionary changed size during iteration" out of the snapshot and
                # killing the continuous daemon. With a copy the journaled entry is
                # changed from here until threaded_import's pop only under
                # grab_list_lock, so nothing can change size underneath the snapshot.
                #
                # Nothing is lost by not journaling the worker's writes: import_path
                # and beets_consumed are recomputed from scratch on every recovery
                # pass, and import_folder is read back only at the legacy-staging
                # branch in process_completed_album — a migration shim for entries
                # written before staging became album-id-scoped. The one worker
                # write a restart DOES need, beets_import_started, is written into
                # this entry under the lock by journal_beets_started, never through
                # the copy. Freezing the entry
                # also stops the importer's LATE import_folder rewrites (the
                # processed / needs-review / duplicates destination, and for a beets
                # import the processed_dir ROOT) from reaching the journal, where a
                # crash in that window would have pointed the next recovery pass's
                # staging folder at an already-relocated album.
                soularr._launch_import(album_data, grab_list, failed_grab,
                                       import_threads, failed_grab_lock)
                # Marked importing this cycle and skipped from here on; it doesn't
                # count as "downloading".
                continue
        # Bound tracks left waiting in a peer's upload queue. Runs whether or
        # not the album also has problem files: the two sets are disjoint (a
        # problem file is terminal, a wedged one is not), and an album carrying a
        # rejected or errored file across polls still needs its queued siblings
        # bounded. That unconditional guarantee is what lets handle_rejected
        # defer on a promising sibling instead of killing the album outright —
        # without it, deferring would hang the album forever, which is exactly
        # why that deferral was originally bounded to InProgress files.
        if album_id in grab_list:
            wedged = soularr._mark_queue_wedged(grab_list[album_id])
            for wedged_file in wedged:
                # Log the crossing only. A wedged file has no error state of its
                # own, so — unlike a genuinely errored one, which reappears in
                # `problems` every poll — it must be re-offered to the handler on
                # every poll for the retry back-off to elapse and the requeue to
                # fire. The counter climbs monotonically while it waits, so `==`
                # reports each wedge episode exactly once instead of every poll.
                if wedged_file["queued_polls"] == soularr.queued_grace_polls:
                    logger.info(
                        f"Track queued at {wedged_file['username']} for "
                        f"{wedged_file['queued_polls']} poll(s) without "
                        f"starting; treating as failed: {wedged_file['filename']}"
                    )
                previous_id = wedged_file.get("id")
                # Pass the whole wedged set as `problems` so the handler's
                # "every file failed" guard sees the album accurately: if the
                # peer has stalled the entire album there is nothing to retry
                # around, and it is failed as a unit rather than one file at a
                # time.
                if handle_failed_file(wedged_file, wedged):
                    break
                if wedged_file.get("id") != previous_id:
                    # The retry was actually re-enqueued (new transfer id). Give
                    # the fresh transfer a full grace to start before judging it
                    # wedged again — otherwise the next attempt would be spaced
                    # only by the retry back-off, which starts at seconds and is
                    # far too short to conclude a peer's queue is not moving.
                    wedged_file["queued_polls"] = 0
        # Deleted/imported albums are gone from grab_list by now; anything still
        # tracked here was "downloading" and needs another cycle.
        if album_id in grab_list:
            any_downloading = True
    if requeue_budget["deferred"]:
        logger.info(
            f"Requeued {requeue_budget['started']} file(s) this poll; "
            f"{requeue_budget['deferred']} more due wait for the next poll "
            f"(requeue budget {REQUEUE_BUDGET_SECONDS}s per poll).")
    return any_downloading, read_failed_ids, state_by_id


class ImportThreads:
    """
    The import worker threads a monitor run has launched.

    Stands in for the plain list this used to be (_poll_cycle appends to it, the
    join iterates it), and exists to make pruning safe: a continuous daemon
    appends one thread per completed album and never exits, so an unpruned list
    holds a Thread object per album for the process's entire life, and the exit
    check walks it every poll.

    It also carried a `launched` counter, because the end-of-run slskd sweep used
    to ask "did this run import anything" off the same list and pruning it to
    empty would have silently disabled the sweep. That guard is gone — an empty
    grab_list is the sweep's only condition now, see
    _remove_completed_downloads — and the counter went with it rather than
    lingering as state nothing reads.
    """

    __slots__ = ("_threads",)

    def __init__(self):
        self._threads = []

    def append(self, thread):
        self._threads.append(thread)

    def prune_and_any_alive(self):
        """Drop finished threads; True if any are still running."""
        self._threads = [t for t in self._threads if t.is_alive()]
        return bool(self._threads)

    def __iter__(self):
        return iter(self._threads)

    def __len__(self):
        return len(self._threads)


def _join_import_threads(import_threads, timeout=None):
    """
    Join import workers before returning OR propagating an exception.
    threaded_import runs record_album on daemon threads; a fatal error mid-monitor
    must not let the caller's except-handler run stats_finish_run while a worker is
    still writing (which would drop/under-count that album or race the run-row
    finalize).

    timeout (graceful-shutdown drain) bounds the TOTAL wait across all threads; any
    still running when it elapses are left to finish in the background (they're
    daemon threads, and their albums resume via reconcile next start). None = wait
    for every import to finish (the normal end-of-run path).
    """
    if not import_threads:
        return
    logger.info(f"Waiting for {len(import_threads)} import(s) to finish...")
    deadline = (soularr.time.time() + timeout) if timeout else None
    for t in import_threads:
        if deadline is not None:
            remaining = deadline - soularr.time.time()
            if remaining <= 0:
                logger.warning(
                    "Shutdown drain deadline reached; leaving remaining import(s) "
                    "to finish in the background."
                )
                return
            t.join(timeout=remaining)
        else:
            t.join()
    logger.info("All imports complete.")


def _remove_completed_downloads(grab_list=None):
    """
    Best-effort bulk clear of finished transfers from slskd at a fully-drained exit.

    An empty grab_list is the ONLY condition, and it is a safety one. slskd's
    remove_completed_downloads deletes EVERY "Completed, *" transfer, including the
    individual finished tracks of albums that are still downloading their remaining
    ones — so it must never run mid-stream, or on a shutdown that left in-flight
    albums in slskd to resume, or their succeeded partial files would be wiped and
    the next poll would 404 them and fail the album.

    There USED to be a second condition: that this run had actually imported
    something. It gated on the wrong thing. Every path that ends an album already
    removes that album's own transfers as it goes — delete_album and the
    not-started reclaim through cancel_and_delete, a requeue by dropping the failed
    transfer first, a finished album through _remove_album_downloads — all with
    remove=True. So what this blunt sweep is left to catch is the removals that
    FAILED, and whether one failed is unrelated to whether an import ran. A run
    that failed every album imports nothing and is the likeliest to have left
    something behind, which is precisely the run the old guard skipped.
    """
    if grab_list:
        # Say what is true. This line used to read "All downloads complete."
        # unconditionally, above the guard, so a shutdown that left albums
        # mid-download announced the opposite of what had happened — at exactly
        # the moment an operator reads the log to find out what was still running.
        logger.info(
            "Monitor stopping with %d album(s) still in flight; leaving their "
            "transfers in slskd to resume next start.", len(grab_list),
        )
        return
    logger.info("All downloads complete.")
    _final_untracked_sweep(grab_list)
    _sweep_completed_downloads("run finished")


def _final_untracked_sweep(grab_list):
    """
    An untracked-transfer sweep just before slskd's finished records are cleared:
    after that a leftover an untracked download wrote can no longer be traced to it
    (untracked.py). Off with the periodic sweep (untracked_sweep_interval = 0).
    """
    if soularr.untracked_sweep_interval:
        soularr.sweep_untracked_transfers(grab_list=grab_list)


def _sweep_completed_downloads(why):
    """
    Ask slskd to drop every terminal transfer. Best-effort; never raises.

    The one place that makes this call, because it is unconditional destruction:
    slskd removes every "Completed, *" transfer it holds, succeeded ones included.
    Each caller owns the proof that the stack has drained first — see
    _remove_completed_downloads for the exit path and the paused sweep in
    monitor_downloads_windowed for the mid-stream one — and `why` is what tells
    the two apart in a log.

    A failed removal leaves a stale record in slskd, never a lost file, so it is
    warned about and swallowed rather than propagated into a poll loop.
    """
    try:
        soularr.slskd.transfers.remove_completed_downloads()
        logger.info("Removed completed downloads from SLSKD (%s).", why)
    except Exception:
        logger.warning("Failed to remove completed downloads from SLSKD.", exc_info=True)


def _remove_album_downloads(files):
    """
    Remove just one finished album's transfers from slskd, scoped to its own files.

    Called when an album finishes importing so its completed transfers don't pile up
    in slskd for the daemon's whole life (the daemon-mode regression), WITHOUT the
    collateral damage of the global remove_completed_downloads: an album that is
    still downloading may already have some tracks "Completed, Succeeded" in slskd,
    and a global sweep would delete those out from under it. Deleting only this
    album's transfer ids leaves every other album's downloads untouched.

    Best-effort: each transfer is already terminal (the album fully downloaded before
    import), so a failed removal just leaves a stale completed entry in slskd — never
    a lost file. Errors are swallowed per file so one failure can't strand the rest.
    """
    files = list(files)
    if any(f.get("id") is None for f in files):
        soularr.resolve_transfer_ids(files)  # a cover tracked by name (slskd_do_enqueue)
    for file in files:
        if file.get("id") is None:
            continue  # never registered in slskd: no record to remove
        try:
            soularr.slskd.transfers.cancel_download(
                username=file["username"], id=file["id"], remove=True
            )
        except Exception:
            logger.debug(
                f"Failed to remove completed transfer {file.get('filename')} "
                f"from slskd.", exc_info=True
            )


def monitor_downloads(grab_list, failed_grab):
    # Fall back to the process-wide shutdown signal (set by the daemon's signal
    # handlers) so SIGTERM/SIGINT stops the batch poll loop at the next boundary
    # too — not just the windowed driver. In run-once mode this global is never
    # set, so the loop behaves exactly as before (Invariant A).
    event = soularr.shutdown_event
    # Phase 4.8: import threads now remove their album from grab_list on completion
    # (deferred import journaling), so grab_list saves/iteration in this path must be
    # lock-aware too — use the locked save and snapshot keys under the lock below.
    soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
    import_threads = ImportThreads()
    failed_grab_lock = threading.Lock()
    poll_count = 0
    shutting_down = False
    # The untracked-transfer sweep (and the pre-enqueue folder check) tell tracked
    # from untracked by this grab_list; registered only while this loop owns it.
    soularr.set_active_grab_list(grab_list)
    try:
        while True:
            # A graceful-shutdown request stops the poll loop without cancelling
            # anything: the still-in-flight downloads stay in slskd, grab_list is
            # persisted below, and they resume via reconcile on the next start.
            if event.is_set():
                shutting_down = True
                logger.info("Shutdown requested — monitor stopping; downloads left in slskd.")
            # Heap freed by completed imports and status polling otherwise stays
            # resident for the rest of this (potentially hours-long) loop; trim it
            # back to the OS every ~5 minutes of polling.
            poll_count += 1
            if poll_count % 60 == 0:
                soularr.trim_memory()
            any_downloading, read_failed_ids, state_by_id = soularr._poll_cycle(
                grab_list, failed_grab, import_threads, failed_grab_lock
            )
            # Same reason as the trim above: a daemon batch run can sit here for
            # hours, and every completed album adds an import worker to the list.
            # Only finished threads are dropped, and nothing downstream reads the
            # list's length as a decision, so this is purely a memory bound.
            import_threads.prune_and_any_alive()
            soularr.maybe_sweep_untracked_transfers()
            # Refresh the status heartbeat each poll (a no-op outside daemon mode).
            # A daemon running the batch path can sit in this loop for hours; the
            # windowed driver publishes per-poll, and without this the heartbeat
            # would go stale here and a staleness healthcheck would flag a live
            # daemon as hung.
            soularr.update_status(admitted=len(grab_list))
            # Publish the per-album view alongside the aggregate count, so Seekr's
            # Queue page can show which album is doing what rather than only how
            # many are admitted. A no-op outside daemon mode. This cycle's
            # classifications are reused rather than recomputed: classify_album_state
            # mutates each album's stall counter and must run exactly once per album
            # per cycle.
            soularr.update_queue(grab_list, state_by_id)
            # Exit once no album is actively downloading, OR a shutdown was
            # requested. not_started/still-queued albums that survived are persisted
            # to grab_list.json and resumed on the next run.
            if shutting_down or not any_downloading:
                # Snapshot under the lock: an import thread may concurrently remove a
                # just-finished album (Phase 4.8).
                with soularr.grab_list_lock:
                    remaining_ids = list(grab_list.keys())
                if remaining_ids:
                    logger.info(
                        f"{len(remaining_ids)} album(s) deferred (queued but not yet started) — "
                        "persisting for next run."
                    )
                    for album_id in remaining_ids:
                        # Skip albums we couldn't read this cycle: "deferred" means
                        # not-yet-started, and we genuinely don't know their state.
                        if album_id in read_failed_ids:
                            continue
                        entry = grab_list.get(album_id)
                        # Skip an album whose import is still in flight (4.8): it
                        # finished downloading and is owned by its import thread, so
                        # it's neither "deferred" nor ours to remove here.
                        if entry is None or entry.get("import_state") == "importing":
                            continue
                        soularr.stats_record_grab(entry, "deferred", album_id=album_id)
                    soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
                break
            time.sleep(soularr.POLL_INTERVAL_SECONDS)
    finally:
        # On graceful shutdown, bound the import join so a wedged import can't pin
        # the process past shutdown_drain_seconds; otherwise wait for every import.
        drain = soularr.shutdown_drain_seconds if event.is_set() else None
        _join_import_threads(import_threads, timeout=drain)
        soularr.set_active_grab_list(None)
    _remove_completed_downloads(grab_list)


def _apply_not_started_grace(grab_list, backlog_pending, failed_grab, no_match_ids,
                             albums_by_id, admit_retries_by_id, state_by_id):
    """
    Windowed-only reclaim of admitted albums that never start transferring. For
    each album still classified not_started this cycle, bump its not_started_polls;
    reset to 0 once it starts. Past not_started_grace_polls the album is holding a
    window slot without making progress, so cancel it, release its reserved load,
    drop it from grab_list, and either re-admit it (re-queued to the back of
    backlog_pending with its retry count bumped) up to max_admit_retries, or —
    retries exhausted — account it as a miss. The miss is treated like a no_match
    (account_failed_album, added to no_match_ids): nothing ever transferred, so
    there is no peer to block — the per-peer download path can't account for it.
    """
    # Phase 4.4: snapshot keys under grab_list_lock (a background admit worker may be
    # inserting concurrently); the reclaim work below mutates only existing entries
    # and deletes by key, which is safe against concurrent inserts of other keys.
    with soularr.grab_list_lock:
        album_ids = list(grab_list.keys())
    for album_id in album_ids:
        # One .get() snapshot: an import thread can pop an "importing" entry between
        # a membership check and a subscript, so never do them separately.
        entry = grab_list.get(album_id)
        if entry is None:
            continue
        if state_by_id.get(album_id) != "not_started":
            # Started, stalled, completed, or unreadable this cycle — reset so the
            # grace only ever counts *consecutive* not_started cycles.
            if "not_started_polls" in entry:
                entry["not_started_polls"] = 0
            continue
        entry["not_started_polls"] = entry.get("not_started_polls", 0) + 1
        if entry["not_started_polls"] < soularr.not_started_grace_polls:
            continue
        # Grace exceeded: reclaim the slot.
        soularr.cancel_and_delete(entry["files"] + (entry.get("extras") or []))
        soularr._release_album_load(entry, album_id)
        retries = entry.get("admit_retries", 0)
        # albums_by_id is the canonical Seekr record; in-flight-resumed albums
        # aren't in it, so fall back to the record enqueue_plan stored on the entry.
        album = albums_by_id.get(album_id) or entry.get("album")
        if album is None:
            # No record to re-search or account (e.g. a resumed in-flight album with
            # no stored record). Cancelled + dropped above; it stays wanted in Seekr
            # and is re-searched on the next run.
            del grab_list[album_id]
            # Stays wanted, so the lease goes back -- see delete_album. This
            # branch is the resumed-in-flight album, which usually carries no
            # claim at all; release_if_held makes that case free.
            soularr.claims.release_if_held([album_id])
            logger.info(
                f"Admitted album {soularr.album_label(entry, album_id)} never "
                f"started and has no record to re-admit; dropped (stays wanted, "
                f"re-searched next run)."
            )
            continue
        if retries < soularr.max_admit_retries:
            admit_retries_by_id[album_id] = retries + 1
            # Re-admit BEFORE dropping from grab_list so the album is never absent
            # from both grab_list and the backlog at once — otherwise a continuous-
            # mode refresher snapshotting in that gap would see it as newly wanted
            # and re-queue it, duplicating the download.
            backlog_pending.append(album)
            del grab_list[album_id]
            logger.info(
                f"Admitted album {soularr.album_label(album, album_id)} never "
                f"started after {soularr.not_started_grace_polls} poll(s); "
                f"re-admitting (retry {retries + 1}/{soularr.max_admit_retries})."
            )
        else:
            # Account BEFORE dropping from grab_list for the same reason: no_match_ids
            # must cover the album before it leaves grab_list so the refresher's
            # exclusion never has a gap.
            no_match_ids.add(album_id)
            failed_grab.append(album)
            del grab_list[album_id]
            # Record the miss like every other no_match (search/match misses pair
            # stats_record_wanted with account_failed_album); without this the
            # album would hit the denylist but never appear in the stats at all.
            soularr.stats_record_wanted(album, "no_match")
            soularr.account_failed_album(album)
            logger.info(
                f"Admitted album {soularr.album_label(album, album_id)} never "
                f"started and exhausted {soularr.max_admit_retries} re-admit(s); "
                f"accounting as a miss."
            )


def _importing_counts(grab_list, since):
    """
    (total, journaled_importing, active_importing), read atomically.

    `journaled_importing` is every entry wearing the "importing" label; total minus
    it is what still occupies an slskd slot, which is what the admit ceiling meters.

    `active_importing` is the subset that is genuinely in progress, and is what the
    backpressure valve meters. It excludes entries a PRIOR run left journaled and
    nothing has re-driven yet: they are owned by no thread, so metering them would
    let a handful of stale residuals stop admission until they cleared. Every launch
    stamps import_started_at -- _poll_cycle's, and each re-drive by
    _redrive_orphaned_imports -- so "stamped at or after this run began" is exactly
    the set this run has put to work. An entry orphaned by a crash WITHIN this run
    still counts, deliberately: something is going wrong and backpressure is the
    right response, and the orphan pass retries it until it resolves or parks.

    Callers must re-read this whenever they need it rather than reusing an earlier
    result — an import batch resolves all of its albums at once, so these counts can
    go from "at the ceiling" to zero inside a single poll.
    """
    with soularr.grab_list_lock:
        total = len(grab_list)
        stamps = [
            entry.get("import_started_at") or 0
            for entry in grab_list.values()
            if entry.get("import_state") == "importing"
        ]
    return total, len(stamps), sum(1 for stamp in stamps if stamp >= since)


def _window_counts(grab_list, since, state_by_id):
    """_importing_counts plus `transferring`, all from ONE read of grab_list.

    transferring = albums this poll classified "downloading" that are still in
    grab_list and not yet importing. Counting them from a separate read let an
    album finish between the two and be counted as transferring but not admitted,
    so /api/status showed `transferring > admitted` for a poll (config drive
    2026-09-28, F-07). One snapshot keeps transferring <= admitted, which the
    window arithmetic in _resolve_window relies on.
    """
    with soularr.grab_list_lock:
        total = len(grab_list)
        stamps = [
            entry.get("import_started_at") or 0
            for entry in grab_list.values()
            if entry.get("import_state") == "importing"
        ]
        transferring = sum(
            1 for aid, st in state_by_id.items()
            if st == "downloading" and aid in grab_list
            and grab_list[aid].get("import_state") != "importing"
        )
    return total, len(stamps), sum(1 for stamp in stamps if stamp >= since), transferring


def _import_backlogged(active_importing, ceiling):
    """
    True when the import tail is at its bound and admission must pause.

    `ceiling <= 0` means windowing is off (a live config reload can turn it off
    mid-run), where `active_importing >= ceiling` would otherwise be vacuously true
    and report a nonsensical "backlog at 0 albums (>= the 0 admit ceiling)".
    """
    return ceiling > 0 and active_importing >= ceiling


def _resolve_window():
    """
    Resolve the windowed-admission control numbers (Phase 4.1).

    ALWAYS returns a (ceiling, target) pair — never None:
      ceiling - hard cap on albums admitted to slskd at once (downloading OR
                slskd-queued); the anti-overwhelm backstop.
      target  - desired number of albums actively transferring bytes; the driver
                pauses refill once this many are "downloading".
    (0, 0) means windowing is off entirely.

    It used to return None in that last case, which made every caller write
    `window if window is not None else (0, 0)` — both production call sites did
    exactly that — and any caller that forgot got a TypeError on unpacking
    instead of a usable answer. (0, 0) loses no information (both ceilings ARE
    zero when windowing is off), so the shape is now constant and callers just
    test `ceiling > 0`.

    Resolution:
      - max_admitted_albums > 0: ceiling = max_admitted_albums; target =
        max_transferring_albums if set else the ceiling (so an unset transferring
        target just means "fill to the ceiling").
      - else max_active_albums > 0: ceiling = target = max_active_albums. This is
        the Phase 1 back-compat mapping: target == ceiling reproduces Phase 1
        exactly because transferring <= admitted <= ceiling, so the transferring
        constraint never binds tighter than the ceiling.
      - else: None (off).
    """
    if soularr.max_admitted_albums > 0:
        ceiling = soularr.max_admitted_albums
        target = soularr.max_transferring_albums if soularr.max_transferring_albums > 0 else ceiling
        return ceiling, target
    if soularr.max_active_albums > 0:
        return soularr.max_active_albums, soularr.max_active_albums
    return 0, 0


def monitor_downloads_windowed(grab_list, backlog_pending, failed_grab, failed_search,
                               no_match_ids, albums_by_id, shutdown_event=None,
                               continuous=False):
    """
    Demand-driven windowed monitor. Keeps at most the resolved admit ceiling
    (see _resolve_window) albums admitted to slskd at once: each poll cycle tops up
    the window from
    backlog_pending (searching+matching+enqueueing just-in-time so a peer is fresh),
    polls all in-flight albums (shared _poll_cycle), then reclaims any admitted
    album stuck not_started. Exits once backlog_pending and grab_list are both empty.

    continuous (Phase 4.2) keeps the driver alive when the backlog AND grab_list
    momentarily drain, instead of exiting — so a background refresher thread can top
    the backlog up mid-stream. In continuous mode the loop only exits on shutdown.
    Default False reproduces Phase 1 (exit when fully drained).

    backlog_pending may be a plain deque (single-threaded callers/tests) or a
    thread-safe soularr.Backlog (the continuous daemon stream, shared with the
    refresher). It is normalised to a Backlog here so the driver always uses the
    atomic popleft_batch; a deque is wrapped, an existing Backlog is used as-is so
    the refresher and driver share one instance.

    shutdown_event (Phase 3) stops admitting and breaks at the next poll boundary,
    after which in-flight imports are joined (bounded by shutdown_drain_seconds) and
    the remaining downloads are left in slskd to resume via reconcile. When None it
    falls back to the process-wide soularr.shutdown_event (set by the daemon's signal
    handlers); in run-once mode that global is never set. Returns the number of
    albums admitted this run.
    """
    # Fall back to the process-wide shutdown signal so daemon SIGTERM/SIGINT is
    # honoured without threading the event through every caller.
    event = shutdown_event if shutdown_event is not None else soularr.shutdown_event
    # Normalise the backlog to a thread-safe Backlog (a deque is wrapped; an
    # existing Backlog — shared with the refresher in continuous mode — is reused).
    backlog = (backlog_pending if isinstance(backlog_pending, soularr.Backlog)
               else soularr.Backlog(backlog_pending))
    soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
    import_threads = ImportThreads()
    failed_grab_lock = threading.Lock()
    # Maps album_id -> retry count for albums reclaimed by the not-started grace and
    # re-queued; _refill reads it so the re-admitted plan carries the bumped count.
    admit_retries_by_id = {}
    admitted_count = 0
    poll_count = 0
    # Phase 4.4: optional background admit pool. enqueue_workers == 1 keeps the
    # literal Phase 1 inline path (no pool; _refill runs synchronously below). >1
    # submits one admit task per album to a persistent ThreadPoolExecutor so the slow
    # search→match→enqueue overlaps polling instead of stalling the 5s cadence.
    # pending_enqueues counts admit tasks in flight — an album popped for admission but
    # not yet inserted into grab_list nor accounted — so the ceiling check counts them
    # and the window never over-admits while background enqueues are outstanding.
    admit_workers = soularr.effective_enqueue_workers(
        soularr.enqueue_workers, continuous=continuous)
    if continuous and admit_workers != (soularr.enqueue_workers or 1):
        logger.warning(
            "enqueue_workers is %s, which runs admission INLINE and blocks the "
            "poll loop for the length of every batch of searches; using %s for "
            "this continuous stream. Set enqueue_workers explicitly -- it, not "
            "search_workers, is what decides how many albums a windowed stream "
            "searches at once.",
            soularr.enqueue_workers, admit_workers,
        )
    logger.info(
        "Admitting up to %s album(s) at a time (enqueue_workers; search_workers "
        "= %s applies to the batch path, not this one).",
        admit_workers, soularr.search_workers,
    )
    pooled = admit_workers > 1
    admit_pool = ThreadPoolExecutor(max_workers=admit_workers) if pooled else None
    admit_futures = []
    pending_enqueues = [0]  # mutated only under grab_list_lock

    def _live_work():
        """Every album this stack currently has in hand.

        The union of the two structures the driver owns:
          - backlog.snapshot_ids(): queued for admission PLUS checked out
            mid-admission (popped, being searched/matched/enqueued),
          - grab_list: admitted -- downloading, stalled, or in the beets tail,
            which stays in grab_list until the import finishes.

        Anything held but absent from both is an album no part of this stack is
        working, and claims._stale_claims hands it back. So this set must err
        WIDE: a missed id is a live download given away, while a spurious extra
        only delays a release by one heartbeat.
        """
        with soularr.grab_list_lock:
            admitted_ids = set(grab_list)
            # Imports genuinely in flight. Normally a subset of grab_list (the
            # entry stays journaled "importing" until the import finishes), but
            # it is maintained independently and is the authority on "a thread
            # is publishing this album right now" -- and releasing THAT lease
            # makes claims.may_import refuse to publish files this stack has
            # already downloaded. Union, so the two can only widen each other.
            importing_ids = set(soularr._import_owned)
        return backlog.snapshot_ids() | admitted_ids | importing_ids

    soularr.claims.set_activity_source(_live_work)

    def _admit_task(album):
        try:
            return soularr._admit_one(album, grab_list, failed_grab, admit_retries_by_id)
        finally:
            with soularr.grab_list_lock:
                pending_enqueues[0] -= 1

    def _drain_admit_futures(block=False):
        # Apply accounting for finished admit tasks on THIS (driver) thread so the
        # outcome→list mapping stays single-threaded (Invariant C). For each resolved
        # future record its outcome and release its backlog checkout (the id is by now
        # in grab_list or no_match_ids/failed_grab, so the refresher's other exclusion
        # sources cover it). block=True waits for every outstanding task (shutdown/exit).
        nonlocal admitted_count
        if not admit_futures:
            return
        remaining = []
        newly_admitted = False
        for fut in admit_futures:
            if not block and not fut.done():
                remaining.append(fut)
                continue
            try:
                outcome, album = fut.result()
            except CancelledError:
                # Cancelled at shutdown before it ran: the album was popped but never
                # admitted, so it stays wanted in Seekr and is re-searched next start.
                # Nothing to account or release — we're exiting.
                continue
            gained = soularr._record_admit_outcome(
                outcome, album, failed_grab, failed_search, no_match_ids
            )
            admitted_count += gained
            newly_admitted = newly_admitted or bool(gained)
            backlog.release([album["id"]])
        admit_futures[:] = remaining
        if newly_admitted:
            # Persist newly-admitted transfers so a crash before the next poll can't
            # leave enqueued downloads untracked in grab_list.json.
            soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
    # Albums actively moving bytes, carried over from the most recent poll. The
    # top-up runs before the poll, so it uses the previous cycle's count (a one-cycle
    # lag — acceptable for a soft refill goal). Starts at 0 so the first cycle fills
    # up to the ceiling, then self-corrects as polls report real transferring counts.
    transferring = 0
    # Latch so the import-backlog valve logs its transitions, not every 5s poll.
    import_backlog_warned = False
    # Same, for the slskd availability gate below.
    slskd_down_warned = False
    # Tracks the pause across polls so the resume EDGE can wake the refresher. A
    # pause gives the pending backlog away (release_unstarted), so on resume this
    # stack has nothing to admit until the refresher re-claims — up to
    # wanted_refresh_interval (30 min by default) of an idle stack on a healthy
    # disk. Starts False: a driver that starts paused has nothing to resume from.
    was_paused = False
    # Whether the paused-and-drained slskd sweep has already run for the CURRENT
    # drain. Re-armed the moment the stack has work again, so it is once per drain
    # rather than once per pause — a pause outliving several albums sweeps after
    # each of them, and a pause that never sees another album sweeps exactly once.
    pause_swept = False
    # Visibility for the window gates (transferring target / admit ceiling).
    # Deliberately NOT a transition latch like the two above: those gates closing
    # means something is wrong, but a full window is this one's whole purpose —
    # it opens and shuts constantly in normal operation, so logging transitions
    # would bury the signal in noise. What is genuinely wrong is the SAME albums
    # holding the window shut, because healthy saturation always turns over as
    # albums finish and free their slots. So we track how long the gate has been
    # closed over an UNCHANGED set of in-flight album ids and warn once that
    # passes _STUCK_WINDOW_POLLS, naming the albums to look at. Without this a
    # wedged window is completely silent: admission simply stops, the refresher
    # thread keeps logging its wanted-list fetches, and the daemon looks healthy.
    gate_held_ids = None
    gate_held_polls = 0
    gate_stuck_warned = False
    # Separates imports THIS run launched from residuals a prior run left journaled
    # (see the valve below). Read before the first poll so every launch this run
    # stamps a later import_started_at.
    run_started_at = time.time()
    # A continuous stream skips startup recovery and hands prior-run residuals to
    # this driver instead, so its first orphan pass runs on the first poll. Every
    # other caller has just run recover_pending_imports, so it waits an interval.
    last_orphan_redrive = None if continuous else run_started_at
    # See monitor_downloads: the untracked-transfer sweep's view of what is tracked.
    soularr.set_active_grab_list(grab_list)
    try:
        while True:
            shutting_down = event.is_set()
            # Seekr integration Phase 2: pick up pause/resume/run from control.json
            # each poll so a long-lived continuous stream (which blocks here until
            # shutdown) and in-progress discrete cycles honour operator commands
            # within one poll. Gated to daemon mode (_status_enabled) so a run-once
            # invocation never reads a stale control file and pauses itself. SIGUSR1
            # sets wake_event directly for the low-latency run-now path; this is the
            # portable file fallback and the only path for pause/resume.
            if soularr._status_enabled:
                soularr.apply_control(soularr.control_file_path)
                # Advance any queued maintenance task (force import). Non-blocking:
                # it starts the worker once this poll shows the window drained, and
                # retires it once the worker exits. This is the ONLY site that runs
                # during a continuous stream, which blocks here until shutdown.
                soularr.tasks.service(
                    grab_list, import_threads=import_threads,
                    pending_enqueues=pending_enqueues,
                )
                # Periodic storage reclamation. run_daemon's discrete loop calls
                # this too, but a continuous stream never returns to that loop,
                # so without this call the reaper never ran on a continuous stack
                # at all. Interval-gated and non-blocking (the pass runs on the
                # reaper's own thread), so a second caller costs nothing. No
                # grab_list on purpose: the pass reads the journal when it starts.
                try:
                    soularr.reaper.service()
                except Exception:
                    logger.exception("Reaper service failed; the stream is unaffected.")
                # Overflow offload: same shape, its own thread, never blocks.
                try:
                    soularr.offload.service()
                except Exception:
                    logger.exception("Offload service failed; the stream is unaffected.")
            # Disk-headroom gate: re-evaluated every poll like the slskd probe
            # below, so a disk that fills mid-stream stops admission within one poll
            # and one that frees up starts it again without a restart. ORed with the
            # operator's pause rather than folded into it — see diskguard — so from
            # here down a pause is a pause however it was imposed: admission is
            # skipped, in-flight downloads keep being polled and imported, and the
            # discrete cycle exits rather than wedging on a backlog it may not admit.
            disk_paused = soularr.check_disk_gate()
            paused = soularr.pause_event.is_set() or disk_paused
            if was_paused and not paused:
                # wake_event is the existing run-now primitive _interruptible_sleep
                # already waits on (SIGUSR1 / the "run" control command), and the
                # refresher clears it at the top of each iteration — so this simply
                # collapses its idle sleep and it re-claims at once.
                soularr.wake_event.set()
                logger.info(
                    "Admission resumed; waking the wanted-list refresher to "
                    "re-claim work."
                )
            was_paused = paused
            # Albums journaled "importing" with no thread behind them: a crashed
            # import, a residual a prior run left, or startup recovery cut short by
            # an unreachable Seekr. Without this they were retried only at the next
            # process start. Paused or not: a disk pause is exactly when their
            # staged audio most needs to reach the pipelines. Before the top-up, so
            # the re-drive's fresh stamps reach the backpressure valve this poll.
            now = time.time()
            if not shutting_down and (
                    last_orphan_redrive is None
                    or now - last_orphan_redrive >= ORPHAN_IMPORT_RETRY_SECONDS):
                last_orphan_redrive = now
                _redrive_orphaned_imports(
                    grab_list, failed_grab, import_threads, failed_grab_lock)
            # Phase 4.1: split the window into a transferring target + an admit
            # ceiling (a lone max_active_albums maps to ceiling == target,
            # reproducing Phase 1). Re-resolved every poll so a daemon config reload
            # (maybe_reload_config) that changes the window sizes takes effect on the
            # running continuous stream rather than only on a restart.
            ceiling, target = soularr._resolve_window()
            # Does slskd answer? Re-checked every poll (cached for
            # slskd_health_interval), so a continuous stream keeps polling for slskd
            # to come back rather than grinding the backlog through a dead service.
            # Admission is what has to stop: a search against a dead slskd returns
            # nothing, which is indistinguishable from an album with no results, and
            # that is what used to drop albums from the wanted list. In-flight
            # downloads keep being polled below — _poll_cycle already treats an
            # unreadable transfer as transient and defers the album.
            slskd_down = not soularr.slskd_available()
            if slskd_down and not slskd_down_warned:
                logger.warning(
                    "slskd is not answering; pausing admission of new albums until "
                    "it returns. Nothing is being removed from the wanted list."
                )
                slskd_down_warned = True
            elif not slskd_down and slskd_down_warned:
                logger.info("slskd is answering again; resuming admission.")
                slskd_down_warned = False
            # Account for any pooled admit tasks that finished since last cycle before
            # computing free slots, so a completed miss frees its window slot promptly.
            _drain_admit_futures()
            # --- STOP: cancel what is in flight, then it is an ordinary pause ---
            # Before the poll, so an album cannot finish downloading and be handed
            # to beets in the same poll the stop arrived in. Repeated each poll
            # rather than once on the edge: an admit in flight when the stop landed
            # cannot be interrupted, and inserts into grab_list later.
            if soularr.stop_event.is_set() and not shutting_down:
                soularr.stop_all(backlog, grab_list)
                if soularr.stop_is_drained(backlog, grab_list, pending_enqueues,
                                           admit_futures):
                    soularr.stop_event.clear()
                    logger.info("Stop complete: nothing left in progress but "
                                "imports beets had already started. Paused.")
            if shutting_down or paused or slskd_down:
                # Admission is deliberately off, and each of these already reports
                # itself. Clear the window-gate tracking so the stall it causes is
                # not later attributed to the transferring target or the ceiling —
                # the in-flight set does not change while admission is off, so
                # without this an outage of more than _STUCK_WINDOW_POLLS would
                # surface as a spurious "the same albums are holding the window"
                # warning the moment slskd came back.
                gate_held_ids, gate_held_polls = None, 0
                gate_stuck_warned = False
            # --- TOP-UP (just-in-time, fresh) ---
            # Skip admission while paused (as well as while shutting down): no new
            # albums are admitted, but in-flight downloads below keep polling to
            # completion — mirroring how shutdown_event stops admission yet lets
            # transfers finish.
            if not shutting_down and not paused and not slskd_down:
                # Admitted = albums already in grab_list PLUS admit tasks in flight
                # (popped, not yet inserted/accounted), read atomically under the lock
                # so the ceiling never over-admits while background enqueues run.
                #
                # Albums journaled "importing" are EXCLUDED: the ceiling caps what is
                # admitted to slskd at once (downloading OR queued) — it is the
                # anti-overwhelm backstop for slskd, and an importing album has already
                # finished every one of its transfers. Its bytes are on disk and it is
                # waiting on the (serialised) beets tail, contributing nothing to
                # slskd's load. Counting it held a download slot for the whole import,
                # so a burst of completions queued behind beets shrank the live window
                # by exactly the number of albums waiting to be tagged.
                #
                # They are still BOUNDED (see _import_backlogged): excluding them
                # outright would let downloads run away from a stalled/wedged beets and
                # fill the disk, because nothing else applies backpressure once the
                # import tail stops draining.
                total, journaled_importing, importing = soularr._importing_counts(
                    grab_list, run_started_at)
                admitted = total - journaled_importing + pending_enqueues[0]
                # Admit up to the ceiling, but only while fewer than `target` albums
                # are actively transferring — so a window full of slow, queued-but-
                # idle albums doesn't waste the ceiling on stalled slots.
                ceiling_room = max(0, ceiling - admitted)
                # Backpressure valve for the import tail. The beets import is
                # serialised process-wide, so its throughput is independent of (and
                # much lower than) the download rate; if it stalls entirely, nothing
                # else would stop the window admitting forever. Admission pauses once
                # the import backlog reaches a full window — deep enough that ordinary
                # bursts never touch it, shallow enough that a wedged beets stops the
                # downloads rather than the disk. A stop condition, not a per-cycle
                # quota: below it the ceiling alone decides how many to admit.
                import_backlogged = soularr._import_backlogged(importing, ceiling)
                free = ceiling_room if (transferring < target and not import_backlogged) else 0
                # Log the transitions only — this is evaluated every 5s poll.
                if import_backlogged and not import_backlog_warned:
                    logger.warning(
                        "Import backlog at %d album(s) (>= the %d admit ceiling); "
                        "pausing admission until beets drains it.", importing, ceiling,
                    )
                    import_backlog_warned = True
                elif not import_backlogged and import_backlog_warned:
                    logger.info(
                        "Import backlog drained to %d album(s); resuming admission.",
                        importing,
                    )
                    import_backlog_warned = False
                # Which gate is actually holding admission shut this poll? The
                # import backlog reports itself above, so only the two window
                # gates are named here. Order matters: transferring is checked
                # first because it binds at or below the ceiling.
                gate = None
                if not import_backlogged and free == 0:
                    gate = (f"{transferring}/{target} albums transferring"
                            if transferring >= target
                            else f"{admitted}/{ceiling} albums admitted")
                if gate is None:
                    gate_held_ids, gate_held_polls = None, 0
                    gate_stuck_warned = False
                else:
                    with soularr.grab_list_lock:
                        current_ids = frozenset(grab_list)
                    if current_ids == gate_held_ids:
                        gate_held_polls += 1
                    else:
                        # Turnover: some album finished or was admitted, so the
                        # window is moving even if it is full. Start over.
                        gate_held_ids = current_ids
                        gate_held_polls = 1
                        gate_stuck_warned = False
                    # Read through the package namespace, like every tunable in
                    # this file, so it is patchable in tests rather than frozen at
                    # import time.
                    if (gate_held_polls >= soularr._STUCK_WINDOW_POLLS
                            and not gate_stuck_warned):
                        with soularr.grab_list_lock:
                            held = [
                                f"{entry.get('artist')} - {entry.get('title')}"
                                for entry in list(grab_list.values())[:10]
                            ]
                        logger.warning(
                            "Admission has been gated on %s for %d consecutive "
                            "poll(s) with no change to the in-flight set — the "
                            "same album(s) are holding the window open-ended, so "
                            "nothing new is being downloaded (%d album(s) still "
                            "pending). Holding: %s",
                            gate, gate_held_polls, len(backlog), "; ".join(held),
                        )
                        gate_stuck_warned = True
                if free > 0:
                    # popleft_batch pops up to `free` atomically, so a concurrent
                    # refresher remove can't race a separate len()/popleft().
                    batch = backlog.popleft_batch(free)
                    if len(batch) < free:
                        # STARVED: the window has room this backlog cannot fill,
                        # so ask for more NOW rather than at the next refresh
                        # interval. This is the signal the whole demand-driven
                        # claim path exists to carry -- without it the backlog is
                        # refilled on a timer and the stack's throughput is one
                        # window per interval however fast albums complete.
                        #
                        # Set unconditionally rather than only on an empty
                        # backlog: partial room is still room, and the claim
                        # loop's own limit and backoff decide whether asking is
                        # worth it. Cheap (an already-set Event is a no-op).
                        soularr.claim_wake_event.set()
                    if batch and admit_pool is None:
                        # Inline (enqueue_workers == 1): the literal Phase 1 path —
                        # _refill runs synchronously and the driver blocks on the whole
                        # batch's enqueues before the next poll.
                        try:
                            admitted_count += soularr._refill(
                                batch, grab_list, failed_grab, failed_search,
                                no_match_ids, admit_retries_by_id,
                            )
                        finally:
                            # Resolve the checked-out batch: by now each id is in
                            # grab_list (queued) or no_match_ids/failed_grab
                            # (accounted), so the refresher's other exclusion sources
                            # cover it. Release in a finally so a _refill crash can't
                            # strand ids as permanently checked out.
                            backlog.release(album["id"] for album in batch)
                        # Persist after admitting so a crash before the next poll
                        # doesn't leave enqueued transfers untracked in grab_list.json.
                        soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
                    elif batch:
                        # Pooled (enqueue_workers > 1): submit one admit task per album
                        # and continue straight to the poll. pending_enqueues is bumped
                        # under the lock BEFORE submit so the ceiling read above can
                        # never observe the album as neither pending nor admitted. The
                        # task accounts + releases via _drain_admit_futures next cycle.
                        for album in batch:
                            with soularr.grab_list_lock:
                                pending_enqueues[0] += 1
                            admit_futures.append(admit_pool.submit(_admit_task, album))
            # --- POLL ---
            _any_downloading, _read_failed_ids, state_by_id = soularr._poll_cycle(
                grab_list, failed_grab, import_threads, failed_grab_lock
            )
            soularr.maybe_sweep_untracked_transfers()
            # Refresh the transferring count from this cycle's classifications for the
            # next top-up. Only cleanly-read albums appear in state_by_id. An album
            # that finished this cycle is classified "downloading" (no InProgress
            # files left) yet is imported and removed from grab_list before _poll_cycle
            # returns, so it lingers in state_by_id; exclude anything no longer in
            # grab_list so a just-completed album doesn't inflate the transferring
            # count and wrongly pause refill.
            #
            # Counted in the same grab_list read as admitted/importing below
            # (_window_counts), so the two can never disagree (F-07).
            # Phase 4.3: publish the live window counts + heartbeat (a no-op outside
            # daemon mode). Reflects this cycle's admitted/transferring/pending.
            # `admitted` counts only albums still occupying an slskd slot, matching
            # what the ceiling above meters, so a reader comparing it against
            # max_admitted_albums sees the same number the driver decided on;
            # `importing` reports the beets tail's backlog separately (its own bound
            # is the same ceiling — see _import_backlogged). It is the JOURNALED
            # count, not the active one: an album stuck in the tail is exactly what an
            # operator needs to see, so residuals are shown rather than filtered out.
            total_now, importing_now, active_importing_now, transferring = (
                soularr._window_counts(grab_list, run_started_at, state_by_id))
            admitted_now = total_now - importing_now
            # Publish the same numbers to _claim_limit, every poll -- including
            # the polls that skipped the top-up. A pause, a shutdown or an slskd
            # outage all mean this stack can start nothing, and the claim limit
            # has to hear that: if it only heard from the top-up block the
            # snapshot would go stale mid-outage, fall back to ceiling-minus-held
            # and lease albums into a stack that cannot search for them.
            #
            # `import_backlogged` is recomputed here from the ACTIVE tail, which
            # is what the valve meters -- residuals a prior run journaled must
            # not stop admission for good.
            soularr.publish_window_snapshot(
                admission_open=not (paused or shutting_down or slskd_down),
                # PLUS the admits in flight, matching the top-up's own
                # `admitted` exactly. An album submitted to the pool is in
                # neither grab_list nor the backlog, so without this the
                # snapshot reports an empty window while it is full of albums
                # being searched, and _claim_limit offers the whole ceiling
                # again on every poll. MEASURED on the test fleet: a 50-album
                # ceiling reached 56 live leases in ten minutes.
                #
                # Deliberately NOT folded into update_status's `admitted`,
                # which is the operator-facing "occupying an slskd slot" count
                # and has its own defined meaning (phase 4.3); `checked_out`
                # below is what tells a reader about this set.
                admitted=admitted_now + pending_enqueues[0],
                transferring=transferring, pending=len(backlog),
                importing=importing_now,
                import_backlogged=soularr._import_backlogged(
                    active_importing_now, ceiling),
            )
            soularr.update_status(
                state="paused" if paused else "running", admitted=admitted_now,
                transferring=transferring, pending=len(backlog),
                importing=importing_now,
                # Albums mid-admission: claimed and popped, but not yet in
                # grab_list. See Backlog.checked_out_count -- without this the
                # three published counts can all be zero on a stack that is
                # busy searching a whole claimed batch, which is exactly what a
                # leaked lease looks like.
                checked_out=backlog.checked_out_count(),
                # Which pause, and how much room is left. `state` stays "paused" for
                # either kind so every existing reader is unaffected; without the
                # reason a disk pause is indistinguishable from an operator one and
                # the panel offers a Resume that cannot help.
                **soularr.disk_pause_fields(),
                # Overflow offload state and the box's backlog, for the panel.
                **soularr.offload.status_fields(),
                # Republished every poll, not just at daemon startup. A continuous
                # stream never returns to run_daemon's loop, so without this the
                # startup's slskd_healthy=True stands for the life of the process —
                # and Seekr's downloader panel renders this field verbatim as
                # "slskd up"/"slskd down", so an outage showed as "up" while
                # admission was in fact paused for it.
                slskd_healthy=not slskd_down,
            )
            # Publish the per-album view alongside the aggregate counts, so Seekr's
            # Queue page can show which album is doing what rather than only how
            # many are admitted. This cycle's classifications are reused rather than
            # recomputed: classify_album_state mutates each album's stall counter and
            # must run exactly once per album per cycle.
            soularr.update_queue(grab_list, state_by_id)
            # Completed albums clear their own transfers from slskd as they import
            # (threaded_import -> _remove_album_downloads), so the running stream
            # needs no unconditional mid-loop bulk sweep — and never risks wiping the
            # succeeded tracks of an album still downloading its remaining ones. The
            # one bulk sweep that does run mid-stream is the paused-and-drained one
            # below, which carries that same safety argument as its gate.
            # --- GIVE BACK WHAT WE ARE NOT WORKING (windowed only) ---
            # A paused stack holds leases it is not acting on, and it renews them
            # itself for as long as it lives, so nothing else frees them. Hand back
            # everything not already with slskd; what is in flight stays ours. Runs
            # every poll rather than on the pause edge because the not-started grace
            # below re-queues reclaimed albums into the backlog mid-pause. Costs one
            # lock acquisition once the backlog is empty.
            if paused:
                soularr.release_unstarted(backlog, grab_list, state_by_id)
            # --- SWEEP slskd ONCE THE PAUSED STACK HAS DRAINED ---
            # Albums clear their own transfers as they import, and the global mop-up
            # of what that leaves behind — cancelled and errored transfers, including
            # the ones release_unstarted above creates by handing albums back — runs
            # at stream exit. In continuous mode that is process shutdown, so a stack
            # paused for days (the disk gate's normal duration) accumulated terminal
            # transfers in slskd with nothing sweeping them.
            #
            # DRAINED IS THE WHOLE SAFETY ARGUMENT, because the sweep deletes every
            # terminal transfer slskd holds — including the already-succeeded tracks
            # of an album still downloading its remaining ones, which the next poll
            # would then 404 and fail the album over. So: nothing in grab_list,
            # nothing mid-admission, no live import worker. The backlog is
            # deliberately NOT part of it; those albums were never handed to slskd.
            #
            # Latched on that condition rather than on the pause edge, so a pause
            # whose last album finishes importing an hour in still gets swept, while
            # a multi-day pause costs one DELETE instead of one every 5s poll.
            # Skipped while shutting down: the exit sweep below is about to run.
            #
            # The force-import pass sets pause_event too, and once its drain
            # completes this can fire underneath it. That is deliberate and
            # harmless — it removes transfer RECORDS, never files, and nothing reads
            # an album's transfer records once it is out of grab_list.
            if paused and not shutting_down:
                # tasks.drained() rather than a second definition of the same
                # thing: it already answers "has the download side finished" from
                # these exact three inputs, under the same lock, and it is what
                # the force-import pass waits on. Two drained predicates that can
                # drift is how the pause sweep and the force import end up
                # disagreeing about when a stack is idle.
                #
                # It counts an album journaled "importing" as drained. That is
                # right here too: with a LIVE worker prune_and_any_alive holds the
                # gate shut anyway, so the only album this admits is an orphaned
                # residual no thread will finish this run — and its transfers are
                # all terminal, so there is no succeeded-partial to wipe.
                #
                # admit_futures is the one condition tasks.drained does not carry.
                # pending_enqueues is decremented in _admit_task's finally, after
                # _admit_one has already inserted into grab_list, so it is belt and
                # braces — but the sweep is destructive and the check is free.
                stack_busy = not soularr.tasks.drained(
                    grab_list, import_threads, pending_enqueues
                ) or bool(admit_futures)
                if stack_busy:
                    pause_swept = False
                elif not pause_swept:
                    _final_untracked_sweep(grab_list)
                    _sweep_completed_downloads("paused and drained")
                    pause_swept = True
            # --- NOT-STARTED GRACE (windowed only) ---
            if not shutting_down:
                soularr._apply_not_started_grace(
                    grab_list, backlog, failed_grab, no_match_ids,
                    albums_by_id, admit_retries_by_id, state_by_id,
                )
            # --- EXIT ---
            if shutting_down:
                # Stop admitting; in-flight imports are joined in the finally below.
                # Persist the current grab_list before breaking: _poll_cycle only
                # writes grab_list.json when it deletes an album, so in-place state
                # mutated this cycle (a requeued file's new slskd transfer id, retry
                # counters, vanished_polls) would otherwise not reach disk. Without
                # this, reconcile on the next start indexes live transfers by a stale
                # file id and can drop/re-download an album that was actually fine.
                logger.info("Shutdown requested — windowed monitor stopping admission.")
                soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
                # Phase 4.3: the bounded import drain runs in the finally below;
                # surface "draining" (with the residual counts) while it does.
                soularr.update_status(
                    state="draining", admitted=admitted_now,
                    transferring=transferring, pending=len(backlog),
                    importing=importing_now,
                )
                break
            # Exit when fully drained — unless in continuous mode, where the
            # refresher may still top the backlog up, so we keep polling until
            # shutdown (idle cycles are cheap: a poll over an empty grab_list).
            # admit_futures must be empty too (pooled path): an album mid-admission is
            # in neither backlog nor grab_list yet, so exiting on those alone would
            # abandon an in-flight admit.
            # Phase 4.8: count only NON-importing albums as "still in flight" for the
            # exit. An importing album is either owned by a live import thread launched
            # this run (joined in the finally below) or is an orphaned residual that
            # survived startup recovery (no thread will ever remove it this run). Either
            # way it must not keep the driver polling forever — without this exclusion a
            # residual importing entry wedges a discrete (non-continuous) cycle for good.
            with soularr.grab_list_lock:
                active = any(
                    e.get("import_state") != "importing" for e in grab_list.values()
                )
            # ...but an import thread THIS run launched is still real work in
            # progress, and it will free window slots when it finishes. Keep polling
            # for it, so the import-backlog valve below reads as a temporary pause
            # rather than an empty window that exits with the backlog unadmitted.
            # Prunes finished workers as it goes, so a continuous daemon doesn't
            # accumulate a Thread object per completed album for its whole life.
            active = import_threads.prune_and_any_alive() or active
            # A non-empty backlog normally keeps a discrete cycle polling until it
            # drains — but while paused the backlog is never admitted, so it must not
            # wedge the cycle open. When paused, exit once in-flight work (active
            # grab_list + pending admit futures) finishes; the un-admitted backlog
            # stays wanted in Seekr and is re-fetched next cycle (and admitted once
            # resumed). Continuous mode never exits on drain regardless.
            #
            # The import-backlog valve is the same kind of "admission is stopped"
            # condition: with it engaged and no import thread left to drain it (only
            # orphaned residuals that survived startup recovery), nothing this cycle
            # can ever admit the backlog, so it must not hold the cycle open either.
            # An unavailable slskd is a third: without it a discrete cycle would spin
            # at 5s forever on a backlog it is never allowed to admit. The backlog is
            # left un-admitted and still wanted in Seekr, and the next cycle's health
            # gate decides whether to try again. Continuous mode still never exits on
            # drain, so it is the one that keeps polling for slskd to come back.
            #
            # Re-evaluated from POST-poll counts, never from the top-up's
            # `import_backlogged`. That was computed before the poll, and a batched
            # `beet import` resolves every album it carries at once — so the very
            # cycle in which the tail drains is one where the pre-poll value says
            # "backlogged" while the window is now completely free. Reusing it there
            # exits the cycle with the backlog unadmitted and nothing in flight.
            exit_blocked_by_imports = soularr._import_backlogged(
                active_importing_now, ceiling)
            backlog_blocks_exit = (
                bool(backlog) and not paused and not exit_blocked_by_imports
                and not slskd_down
            )
            if not continuous and not backlog_blocks_exit and not active and not admit_futures:
                break
            poll_count += 1
            if poll_count % 60 == 0:
                soularr.trim_memory()
            time.sleep(soularr.POLL_INTERVAL_SECONDS)
    finally:
        # Unregister BEFORE the drain below. This closure answers for a
        # grab_list and a backlog that stop being the live ones the moment this
        # stream ends, and a WRONG activity set does not merely go stale -- it
        # releases claims the next run is working. Cleared first so nothing can
        # consult it during the drain.
        soularr.claims.set_activity_source(None)
        # Same reasoning for the window numbers: they describe a window that no
        # longer exists, and _claim_limit would go on authorising claims
        # against it until the staleness age elapsed.
        soularr.clear_window_snapshot()
        # Phase 4.4: stop the admit pool and account for any in-flight admits before
        # joining imports. On graceful shutdown cancel admit tasks that haven't started
        # (bounding the wait to the running ones). slskd_do_enqueue no longer has a
        # flat wall-clock deadline: it waits out ENQUEUE_STALL_POLLS idle polls and
        # every newly registered file buys a fresh budget, so a running admit is
        # bounded but can legitimately take minutes on a large grab before this
        # returns. On a normal drain let every admit finish so no enqueued transfer
        # is lost. Then record their outcomes (block) so grab_list.json reflects
        # every admitted album.
        if admit_pool is not None:
            admit_pool.shutdown(wait=True, cancel_futures=event.is_set())
            _drain_admit_futures(block=True)
        # On graceful shutdown, bound the import join so a wedged import can't pin
        # the process past shutdown_drain_seconds — daemon threads finish in the
        # background and their albums resume via reconcile next start.
        drain = soularr.shutdown_drain_seconds if event.is_set() else None
        _join_import_threads(import_threads, timeout=drain)
        soularr.set_active_grab_list(None)
    _remove_completed_downloads(grab_list)
    return admitted_count
