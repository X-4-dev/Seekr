"""Held claims and the heartbeat that keeps them.

The worker FENCES ITSELF. Seekr expires a lease after its TTL of silence, but
this module gives up after MAX_RENEW_FAILURES x RENEW_INTERVAL_SECONDS --
deliberately well under that -- and abandons every album it can no longer prove
it holds. The two intervals are not the same interval, which is what escapes the
classic lease bind: a partitioned worker goes idle BEFORE Seekr reassigns
anything, so it can never be downloading an album another stack has been given.

Abandonment is NOT failure. An abandoned album is not un-wanted, not counted
against max_download_failures and not blocklisted: nothing was learned about
whether it is obtainable, only that this stack lost contact. Recording it as a
failure would un-want albums on no evidence, which is the failure-converted-into
-a-plausible-value shape this codebase keeps getting bitten by.
"""
import logging
import threading

import soularr

logger = logging.getLogger("soularr")

# Bounded well under Seekr's CLAIM_TTL_SECONDS (600). test_the_renew_budget_is
# _bounded_well_under_the_lease pins the relationship: if the budget ever
# exceeds the TTL, Seekr reassigns an album while this worker is still
# downloading it, which is the exact double-download the lease prevents.
RENEW_INTERVAL_SECONDS = 60
MAX_RENEW_FAILURES = 3

_lock = threading.Lock()
_held: set = set()
_abandoned: set = set()
_consecutive_failures = 0
_stop = threading.Event()
_thread = None


def reset():
    """Drop all state. For tests, and for a daemon restarting cleanly."""
    global _consecutive_failures, _thread
    with _lock:
        _held.clear()
        _abandoned.clear()
        _consecutive_failures = 0
    _stop.clear()
    _thread = None


def track(album_ids):
    """Start holding these albums.

    Clears any abandoned mark: a later cycle may legitimately re-claim an album
    this worker abandoned, and a mark that stuck would make the stack refuse to
    download an album Seekr has just handed it.
    """
    with _lock:
        for album_id in album_ids:
            _held.add(album_id)
            _abandoned.discard(album_id)


def untrack(album_ids):
    """Stop holding these -- finished normally, not abandoned."""
    with _lock:
        for album_id in album_ids:
            _held.discard(album_id)


def held():
    with _lock:
        return set(_held)


def is_abandoned(album_id):
    with _lock:
        return album_id in _abandoned


def _abandon(album_ids):
    with _lock:
        for album_id in album_ids:
            _held.discard(album_id)
            _abandoned.add(album_id)


def heartbeat_once():
    """One renewal pass. Returns the ids abandoned by it.

    Network I/O happens OUTSIDE the lock: this codebase's rule is that locks are
    held only around in-memory operations, never around a network call, and that
    rule is now load-bearing across stacks rather than merely tidy.
    """
    global _consecutive_failures
    current = held()
    if not current:
        return set()
    try:
        lost = soularr.renew_claims_remote(current)
    except Exception as ex:                          # noqa: BLE001
        with _lock:
            _consecutive_failures += 1
            failures = _consecutive_failures
        if failures >= MAX_RENEW_FAILURES:
            logger.error(
                f"Could not renew claims {failures} time(s) in a row ({ex}). "
                f"Abandoning {len(current)} album(s): Seekr will reassign them "
                f"and this worker must not keep downloading them.")
            _abandon(current)
            return set(current)
        logger.warning(
            f"Claim renewal failed ({failures}/{MAX_RENEW_FAILURES}): {ex}")
        return set()

    with _lock:
        _consecutive_failures = 0
    lost = {int(i) for i in lost}
    if lost:
        logger.warning(
            f"Seekr says this worker no longer holds {len(lost)} album(s); "
            f"abandoning them.")
        _abandon(lost)
    return lost


def release(album_ids):
    """Release specific claims and stop holding them locally.

    The local hold is dropped whether or not the remote call succeeded: the
    reaper expires the lease anyway, and continuing to renew an album this
    worker has finished is strictly worse than releasing it a lease late.
    """
    album_ids = list(album_ids)
    if not album_ids:
        return
    soularr.release_claims_remote(album_ids)
    untrack(album_ids)


def release_all():
    """Release every held claim. For a clean shutdown, so the fleet does not
    wait out the lease before this stack's work can move -- at two stacks that
    is ten minutes of halved capacity for a stop that was orderly."""
    current = held()
    if not current:
        return
    soularr.release_claims_remote(current)
    with _lock:
        _held.clear()


def _loop():
    while not _stop.wait(RENEW_INTERVAL_SECONDS):
        try:
            heartbeat_once()
        except Exception:                            # noqa: BLE001
            logger.exception("claim heartbeat pass failed")


def start():
    global _thread
    if _thread is not None:
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="claim-heartbeat", daemon=True)
    _thread.start()


def stop():
    global _thread
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=RENEW_INTERVAL_SECONDS + 5)
        _thread = None
