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
