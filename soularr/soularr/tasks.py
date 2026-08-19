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
import time
import json
import logging
import threading

import soularr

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


def _zero_counters():
    return {
        "journal_total": 0, "journal_done": 0,
        "sweep_total": 0, "sweep_done": 0,
        "imported": 0, "parked": 0, "duplicates": 0, "failed": 0,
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

    This is importer.recover_pending_imports' job, done on demand instead of only
    at daemon start — the reason a long-lived continuous daemon can sit on a
    stranded import for weeks. It is NOT a call to that function, for two
    reasons: it must skip albums a live import thread owns (recover_pending_
    imports assumes a fresh process where none exist), and it counts outcomes
    into the status payload.

    process_completed_album is idempotent under recovering=True — an
    already-staged file reads as moved, and a file missing from both source and
    staging as consumed by the prior run's `beet import` — so a partially or
    fully imported album completes rather than erroring.

    On normal return (import success OR a clean, rolled-back, accounted failure)
    the entry is dropped from grab_list. Only an unexpected raise leaves it
    marked "importing", which is exactly what makes it retryable.
    """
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
        entry = grab_list.get(album_id)
        if entry is None:
            continue
        # album_id is needed by process_completed_album (delete_from_wanted/stats).
        entry["album_id"] = album_id
        try:
            soularr.process_completed_album(entry, [], recovering=True)
        except Exception:
            logger.exception(
                "Force import: could not complete album %s; leaving it marked "
                "importing to retry.", album_id,
            )
            _bump("failed")
            continue
        with soularr.grab_list_lock:
            grab_list.pop(album_id, None)
        _bump("journal_done")
    soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
