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

# How long may_import refuses to re-ask after Seekr proved unreachable.
#
# resume_claims_remote carries a 30s connect timeout and may_import asks per
# album, so a recovery pass over N journaled imports against a dead Seekr costs
# N x 30s of serial dead time before the daemon does any work at all. MEASURED
# 2026-09-02: two albums, sixty seconds, on a stack that had nothing to show for
# it. The answer is the same for every album in that window, so pay for it once.
#
# Time-bounded rather than latched: a latched breaker would refuse every import
# for the life of a daemon that saw one blip. Any answer from Seekr closes it
# immediately.
RESUME_BREAKER_SECONDS = 60

# How long after a claim an album is exempt from the activity check below.
#
# There is a real gap between claim_records returning and the album reaching the
# backlog: the refresher tracks the whole claim, then runs it through
# filter_list, then merges. An id in that gap is genuinely held and genuinely
# not yet "active", so without a grace the heartbeat could hand back an album
# the refresher is halfway through queueing -- inventing, in reverse, exactly
# the strand the check exists to prevent. Two heartbeats is far longer than the
# gap and far shorter than the lease.
TRACK_GRACE_SECONDS = 120

_lock = threading.Lock()
_held: set = set()
_abandoned: set = set()
_tracked_at: dict = {}
_activity_source = None
_consecutive_failures = 0
_resume_blocked_until = 0.0
# Resumed albums (the grab_list after reconcile) this process has not yet got
# the lease back for. adopt_resumed fills it; a successful resume or adopt
# empties it; the heartbeat retries whatever an unreachable Seekr left in it.
_pending_resume: set = set()
_adopted = False
_stop = threading.Event()
_thread = None


class ClaimUnavailable(Exception):
    """Seekr could not be reached, so the question went UNANSWERED.

    Distinct from may_import returning False, which is Seekr ANSWERING that this
    worker may not import. Both stop the import; only this one means the album
    must stay journaled, because nothing was learned about who holds it.

    may_import used to return False for this case too, and its own docstring
    promised "the downloaded files are left in place and the next run will ask
    again". That promise was FALSE: a clean return let recover_pending_imports
    reach its `del loaded[album_id]`, so an outage silently dropped every
    interrupted import from the journal, orphaning the staged bytes on disk. An
    exception is what routes it to the keep-and-retry path.
    """


def reset():
    """Drop all state. For tests, and for a daemon restarting cleanly."""
    global _consecutive_failures, _thread, _resume_blocked_until
    global _activity_source, _adopted
    with _lock:
        _held.clear()
        _abandoned.clear()
        _tracked_at.clear()
        _pending_resume.clear()
        _adopted = False
        _consecutive_failures = 0
        _resume_blocked_until = 0.0
    _activity_source = None
    _stop.clear()
    _thread = None


def set_activity_source(source):
    """Register what this stack is ACTUALLY working, or None to unregister.

    `source` is called with no arguments and returns the set of album ids the
    stack currently has in hand: pending in the backlog, checked out
    mid-admission, downloading, or importing. The continuous driver owns those
    structures and registers this at stream start; the discrete path registers
    nothing and keeps the original renew-everything behaviour.

    This exists because the heartbeat is what makes a leaked lease PERMANENT.
    Seekr reaps a lease after its TTL of silence, so every strand in this
    codebase's history needed the heartbeat's help to survive -- renewing an
    album no part of the stack was working. Scoping renewal to live work turns
    that whole class of bug from permanent into self-healing within one TTL,
    which no amount of care at the individual release sites can do.
    """
    global _activity_source
    _activity_source = source


def snapshot_activity():
    """What the registered source currently reports, or None if none is set.

    For tests and diagnostics: "is the driver publishing, and what does it
    say" is the question that separates an inert activity check from a working
    one, and nothing else exposes it.
    """
    if _activity_source is None:
        return None
    return set(_activity_source())


def _stale_claims():
    """Held ids that nothing is working and whose track grace has elapsed.

    Empty when no activity source is registered, and empty when the source
    raises: this decides what to GIVE AWAY, so an unanswered question must mean
    "keep", never "release". A source that failed would otherwise hand back
    every album the stack is actively downloading.
    """
    if _activity_source is None:
        return set()
    try:
        active = set(_activity_source())
    except Exception:                                # noqa: BLE001
        logger.exception(
            "Could not read what this stack is working; renewing every held "
            "claim this pass rather than risking a live download.")
        return set()
    now = soularr.time.monotonic()
    with _lock:
        return {
            album_id for album_id in _held
            if album_id not in active
            and now - _tracked_at.get(album_id, now) > TRACK_GRACE_SECONDS
        }


def track(album_ids):
    """Start holding these albums.

    Clears any abandoned mark: a later cycle may legitimately re-claim an album
    this worker abandoned, and a mark that stuck would make the stack refuse to
    download an album Seekr has just handed it.
    """
    now = soularr.time.monotonic()
    with _lock:
        for album_id in album_ids:
            _held.add(album_id)
            _abandoned.discard(album_id)
            _tracked_at[album_id] = now


def untrack(album_ids):
    """Stop holding these -- finished normally, not abandoned."""
    with _lock:
        for album_id in album_ids:
            _held.discard(album_id)
            _tracked_at.pop(album_id, None)
            _pending_resume.discard(album_id)


def adopt_resumed(album_ids):
    """Take back the leases of the albums this start is resuming (F-12).

    Called right after reconcile_in_flight, with the albums it kept. A clean stop
    KEEPS these leases (release_all(keep=...)) so no other stack takes them, but
    keeping them is only half of it: until this process tracks them, nothing
    renews them, and they lapse at the TTL -- 10 minutes into a long FLAC
    download another stack claims the album, downloads it again, and this stack's
    import is refused. The double download F-12 was, merely delayed.

    The FIRST call in a process adopts (POST /wanted/claim/adopt): it resumes
    these and releases every other lease this worker still holds from before --
    albums reconcile dropped, a deleted journal, a crash's leftovers. Nothing
    would renew those either, and Seekr's ordinary claim skips albums held by
    anyone, this worker included, so they would be unclaimable fleet-wide until
    the TTL. That release is safe only now, before this process has claimed
    anything, which is why it is never retried: a later call (the batch daemon
    reconciles every cycle) or a heartbeat retry after an outage only RESUMES.

    Refused albums are left to may_import, which asks again at import time and
    refuses to file a copy another stack now holds.
    """
    global _adopted
    ids = {int(i) for i in album_ids if i is not None}
    with _lock:
        first = not _adopted
        _adopted = True
        _pending_resume.update(ids - _held - _abandoned)
        asked = set(_pending_resume)
    if not first:
        _resume_pending()
        return
    try:
        granted = soularr.adopt_claims_remote(sorted(asked))
    except Exception as ex:                          # noqa: BLE001
        logger.warning(
            f"Could not take back the leases of {len(asked)} resumed album(s) "
            f"({ex}); retrying on the claim heartbeat. Leases this stack held "
            f"before the restart and is not resuming lapse at the TTL.")
        return
    _settle_resume(asked, granted)


def _resume_pending():
    """Retry the resume for albums still waiting on their lease. Never raises."""
    with _lock:
        _pending_resume.difference_update(_held | _abandoned)
        asked = set(_pending_resume)
    if not asked:
        return
    try:
        granted = soularr.resume_claims_remote(sorted(asked))
    except Exception as ex:                          # noqa: BLE001
        logger.warning(
            f"Still could not take back the leases of {len(asked)} resumed "
            f"album(s) ({ex}); retrying next heartbeat.")
        return
    _settle_resume(asked, granted)


def _settle_resume(asked, granted):
    ids = {a.get("id") for a in granted if isinstance(a, dict)}
    got = asked & ids
    with _lock:
        # Only what was asked leaves: an album added by a concurrent call stays.
        _pending_resume.difference_update(asked)
    track(got)
    refused = asked - got
    if refused:
        logger.warning(
            f"Seekr did not grant {len(refused)} resumed album(s) back to this "
            f"worker (another stack holds them, or they left the wanted list): "
            f"{sorted(refused)}. They will not be imported unless Seekr grants "
            f"them at import time.")
    if got:
        logger.info(f"Took back the leases of {len(got)} resumed album(s).")


def held():
    with _lock:
        return set(_held)


def is_abandoned(album_id):
    with _lock:
        return album_id in _abandoned


def _block_resume():
    """Stop re-asking for the breaker window; Seekr just proved unreachable."""
    global _resume_blocked_until
    with _lock:
        _resume_blocked_until = soularr.time.monotonic() + RESUME_BREAKER_SECONDS


def _unblock_resume():
    """Seekr answered, so the next album asks for real however recent the blip."""
    global _resume_blocked_until
    with _lock:
        _resume_blocked_until = 0.0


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
    # A resume an outage interrupted at startup. Before the stale check, so an
    # album granted here gets its track grace like any fresh claim.
    _resume_pending()
    # Give back anything nothing is working BEFORE renewing, so a stale lease is
    # never renewed even once more. This is the backstop for every release site:
    # a path that forgets one now costs a lease until the next heartbeat rather
    # than for the life of the daemon.
    stale = _stale_claims()
    if stale:
        logger.info(
            f"Releasing {len(stale)} lease(s) on album(s) this stack is no "
            f"longer working, rather than renewing them.")
        release_if_held(stale)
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


def may_import(album_id):
    """May this worker publish `album_id` into the collection right now?

    The import is the irreversible act, and this is the question that binds it.
    It replaces `not is_abandoned(id)`, which asked the wrong thing: _abandoned
    is set only when a RENEW reports an album lost, and a RESTART is not that
    case -- reset() clears _held and _abandoned alike, so a resumed album is not
    abandoned, it is simply not held.

    MEASURED 2026-09-01: stack 1 imported album 340686 eight seconds after
    stack 2 claimed it, and stack 2 then re-downloaded an album stack 1 had
    just filed.

    Three answers, in order:
      - held        -> yes, and no network call: this is the common path.
      - abandoned   -> no. A renew already told us Seekr reassigned it; asking
                       for it back would take it from the stack that has it.
      - neither     -> ASK. This is the restart case. Seekr grants it only if
                       it is still wanted and nobody else holds it.

    FAIL CLOSED on an outage. A worker that cannot reach Seekr goes idle rather
    than rogue; importing on the strength of an unanswered question is the
    failure-converted-into-a-plausible-value shape. The downloaded files stay
    where they are and the next run asks again.

    An outage RAISES ClaimUnavailable rather than returning False, because those
    two are different answers and the caller acts on the difference: False is
    Seekr saying no (terminal -- unjournal the album), while unreachable means
    nothing was learned (keep it journaled and retry). Returning False for both
    is what made the "next run asks again" sentence above untrue from the day
    this function was written; see the ClaimUnavailable docstring.

    Repeated outages are also rate-limited here rather than at each call site, so
    a recovery pass pays ONE connect timeout instead of one per album.

    A missing album_id is allowed through: not every import path carries one
    (older records, manual force-imports), and refusing those would break
    importing outright for a case that is not the fleet's.
    """
    if album_id is None:
        return True
    with _lock:
        if album_id in _held:
            return True
        if album_id in _abandoned:
            abandoned = True
        else:
            abandoned = False
    if abandoned:
        return False

    with _lock:
        blocked_for = _resume_blocked_until - soularr.time.monotonic()
    if blocked_for > 0:
        raise ClaimUnavailable(
            f"Seekr was unreachable moments ago, so album {album_id} is not "
            f"being asked about for another {blocked_for:.0f}s: the answer "
            f"would be the same and each ask costs a full connect timeout.")

    try:
        granted = soularr.resume_claims_remote([album_id])
    except Exception as ex:                          # noqa: BLE001
        _block_resume()
        raise ClaimUnavailable(
            f"Could not ask Seekr to re-claim album {album_id} before importing "
            f"it ({ex}). NOT importing: another stack may hold it now. The "
            f"downloaded files are left in place and the next run will ask "
            f"again.") from ex
    _unblock_resume()

    ids = {a.get("id") for a in granted if isinstance(a, dict)}
    if album_id not in ids:
        logger.warning(
            f"Seekr did not grant album {soularr.album_label(album_id)} back to "
            f"this worker, so it is no longer ours to import -- another stack "
            f"holds it, or it has already left the wanted list. Leaving the "
            f"downloaded files in place, unimported.")
        return False

    # Held again, so the heartbeat renews it for the rest of the import.
    track([album_id])
    return True


def release(album_ids):
    """Release specific claims and stop holding them locally.

    The local hold is dropped whether or not the remote call succeeded: the
    reaper expires the lease anyway, and continuing to renew an album this
    worker has finished is strictly worse than releasing it a lease late.
    """
    album_ids = list(album_ids)
    if not album_ids:
        return
    try:
        soularr.release_claims_remote(album_ids)
    finally:
        # In a finally, so the promise above holds for a release that RAISES as
        # well as one that merely fails: release_claims_remote reaches the
        # network, and an unreachable Seekr used to leave the local hold in
        # place, which is the one outcome this function must never produce.
        untrack(album_ids)


def release_if_held(album_ids):
    """Release only the ids this worker actually holds.

    For the seams that fire on BOTH the claimed and the unclaimed path -- the
    discrete cycle and resumed in-flight albums carry no lease -- so that giving
    an album back costs nothing when there was never anything to give.
    """
    album_ids = [i for i in album_ids if i is not None]
    if not album_ids:
        return
    # An album that finished while its resume was still pending must not be
    # re-claimed by the next heartbeat's retry.
    with _lock:
        _pending_resume.difference_update(album_ids)
    current = held()
    mine = [i for i in album_ids if i in current]
    if not mine:
        return
    try:
        release(mine)
    except Exception:                                # noqa: BLE001
        # BEST EFFORT BY DESIGN. Every caller reaches here having already
        # finished with the album, on a path that is itself handling a failure;
        # raising would abort that handling to report a lease this stack no
        # longer wants. release() drops the local hold in its own finally, so
        # the worst case is a lease Seekr reaps on the TTL -- which is the
        # documented cost of a failed release, not a new failure mode.
        logger.exception(
            f"Releasing {len(mine)} finished claim(s) failed unexpectedly; "
            f"the local hold is dropped and Seekr will reap the lease.")


def release_all(keep=()):
    """Release every held claim except `keep`. For a clean shutdown, so the
    fleet does not wait out the lease before this stack's work can move -- at
    two stacks that is ten minutes of halved capacity for a stop that was
    orderly.

    `keep` is what the next start will RESUME (the persisted grab_list: transfers
    left in slskd, journaled imports). Releasing those handed them to another
    stack within seconds, which downloaded them again, and the restarted stack
    then refused to import its own finished copy (config drive 2026-09-28,
    F-12). Kept leases simply expire at the lease TTL if this stack does not
    come back, and the fleet takes over as before.
    """
    current = held() - set(keep)
    if current:
        soularr.release_claims_remote(current)
    with _lock:
        _held.clear()
        _pending_resume.clear()
        # The track stamps go with the holds. Left behind they would be stale
        # entries keyed by ids this worker no longer holds -- harmless today
        # (the grace is only read for HELD ids) but a dict that only ever grows
        # over a daemon's life, and a trap for anyone who later reads it for
        # anything else.
        _tracked_at.clear()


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
