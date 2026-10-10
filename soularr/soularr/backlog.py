"""
Thread-safe, refreshable download backlog (Phase 4.2).

Phase 1's windowed driver consumed a plain ``deque`` of wanted albums built once
at the start of a cycle. For the long-running daemon that means albums newly
wanted mid-stream wait until the next discrete cycle, and albums un-wanted
mid-stream keep getting processed. Phase 4.2 turns the daemon into one continuous
stream by making the backlog a thread-safe structure that a background refresher
thread keeps current against Seekr while the windowed driver drains it.

``Backlog`` wraps a deque (FIFO admission order) plus a ``pending_ids`` set (O(1)
membership/dedup) behind a single lock. Both the driver (popleft on top-up, append
on not-started re-admit) and the refresher (merge new, drop un-wanted) mutate it,
so every operation is taken under the lock. Per Invariant D the lock guards only
the in-memory deque/set, never the network ``get_records`` call: the refresher
fetches first, then merges under the lock.
"""
import logging
import threading
from collections import deque

import soularr
from soularr import claims, registration

logger = logging.getLogger("soularr")


class Backlog:
    """
    Thread-safe FIFO of pending (not-yet-admitted) album records, keyed by the
    integer Seekr album id. Exposes the deque-ish operations the windowed driver
    needs (len/bool/popleft/popleft_batch/append) plus the merge/retain operations
    the refresher needs — all under one lock. ``pending_ids`` mirrors the deque's
    contents so membership checks and dedup are O(1).
    """

    def __init__(self, albums=()):
        self._lock = threading.Lock()
        self._deque = deque()
        self._ids = set()
        # Ids popped for admission (popleft/popleft_batch) but not yet resolved by
        # the driver. While an album is "checked out" it is neither in the deque nor
        # in grab_list (search→match→enqueue can take seconds), so snapshot_ids must
        # still report it; otherwise the refresher would see it as a brand-new
        # candidate and re-queue it -> duplicate download. The driver calls
        # release() once _refill has placed it in grab_list or accounted it.
        self._checked_out = set()
        for album in albums:
            self._deque.append(album)
            self._ids.add(album["id"])

    def __len__(self):
        with self._lock:
            return len(self._deque)

    def __bool__(self):
        with self._lock:
            return bool(self._deque)

    def __iter__(self):
        # Snapshot under the lock so iteration can't race a concurrent mutation.
        with self._lock:
            return iter(list(self._deque))

    def popleft(self):
        with self._lock:
            album = self._deque.popleft()
            self._ids.discard(album["id"])
            self._checked_out.add(album["id"])
            return album

    def popleft_batch(self, n):
        """
        Pop up to `n` albums off the front atomically. Returns a list (possibly
        empty). Doing the bounds check + pops under one lock acquisition closes the
        race where a concurrent refresher remove shrinks the deque between a
        separate len() and popleft().
        """
        out = []
        with self._lock:
            for _ in range(max(0, n)):
                if not self._deque:
                    break
                album = self._deque.popleft()
                self._ids.discard(album["id"])
                self._checked_out.add(album["id"])
                out.append(album)
        return out

    def release(self, ids):
        """
        Mark previously checked-out ids as resolved (admitted into grab_list or
        accounted as a miss). The driver calls this after _refill returns, by which
        point each id is covered by another exclusion source (grab_list keys or
        no_match_ids/failed_grab), so dropping it from _checked_out cannot reopen the
        duplicate-download window. Ignores ids that aren't checked out.
        """
        with self._lock:
            self._checked_out.difference_update(ids)

    def append(self, album):
        with self._lock:
            # Re-admitting makes it genuinely pending again; clear any stale
            # checked-out marker so the id lives in exactly one of deque/_checked_out.
            self._checked_out.discard(album["id"])
            self._deque.append(album)
            self._ids.add(album["id"])

    def checked_out_count(self):
        """How many albums are popped for admission but not yet resolved.

        Reported in status.json because it is in NEITHER `pending` (it has left
        the deque) NOR `admitted` (it is not in grab_list until the enqueue
        succeeds), and search -> match -> enqueue can take a search timeout
        each. Without it a stack chewing through a freshly claimed batch reads
        exactly like one holding leases on nothing -- and that reading is the
        signature of a stranded lease, so it has to be unambiguous.
        """
        with self._lock:
            return len(self._checked_out)

    def snapshot_ids(self):
        """
        Return a copy of every id currently the backlog's responsibility: queued in
        the deque PLUS checked-out-but-not-yet-resolved. The refresher excludes this
        set so it never re-queues an album that is mid-admission.
        """
        with self._lock:
            return self._ids | self._checked_out

    def merge(self, albums):
        """
        Append the given album records that aren't already pending. Returns the
        number actually added. Dedups against pending_ids under the lock so a
        refresher merge can't double-queue an album already in the backlog.
        """
        added = 0
        with self._lock:
            for album in albums:
                aid = album["id"]
                # Dedup against both queued AND checked-out ids: an album popped for
                # admission between the refresher's snapshot_ids and this merge is
                # absent from the deque but must not be re-queued (would duplicate).
                if aid not in self._ids and aid not in self._checked_out:
                    self._deque.append(album)
                    self._ids.add(aid)
                    added += 1
        return added

    def drain_pending(self):
        """
        Remove and return every QUEUED album record, leaving checked-out ids alone.

        The give-back half of the pause path (see release_unstarted): the deque is
        exactly what this stack has never handed to slskd, while _checked_out is an
        album a background admit worker is searching/matching/enqueueing right now.
        Draining that too would release the lease on an album mid-admission, and the
        enqueue would land moments later against a lease this stack no longer holds.

        Ids leave _ids as well as the deque, so a later merge of the same album (once
        it is re-claimed) is not mistaken for a duplicate and silently dropped.
        """
        with self._lock:
            drained = list(self._deque)
            self._deque = deque()
            self._ids.clear()
        return drained

    def retain_ids(self, keep_ids):
        """
        Drop every pending album whose id is NOT in `keep_ids` (rebuilding the
        deque) and return the number removed. Used by the refresher to evict albums
        that are no longer wanted — but only ones still pending (not yet admitted);
        admitted albums have already been popped out, so they are untouched.
        """
        with self._lock:
            removed = 0
            kept = deque()
            for album in self._deque:
                if album["id"] in keep_ids:
                    kept.append(album)
                else:
                    self._ids.discard(album["id"])
                    removed += 1
            self._deque = kept
        return removed


# How long after a claim that returned nothing before this stack asks again.
#
# The driver signals starvation on every 5s poll, and an empty answer is a
# perfectly normal steady state -- Seekr's queue drained, or every remaining
# album leased to another stack. Without a backoff that turns into a claim per
# poll per stack for as long as the fleet has nothing to do, which is the
# hammering the old fixed interval was incidentally preventing. Short enough
# that newly-wanted work is picked up promptly, long enough that an idle fleet
# is quiet.
CLAIM_EMPTY_BACKOFF_SECONDS = 60

_last_empty_claim_at = None

# Albums filter_list dropped from a claim (title_blacklist, the search denylist,
# a claim that could not be renewed), sent as `exclude` on every later
# on-demand claim until the refresher forgets them.
#
# MEASURED 2026-09-28 (config drive F-11): without this, a stack whose claim
# limit was filled by title-blacklisted albums that sort first in Seekr's
# deterministic queue claimed, filtered and released THE SAME albums every ~5s
# and never received anything else -- three wanted Radiohead albums stayed
# unclaimed for minutes while both stacks sat idle, and 49 "Skipping
# blacklisted" lines a claim rotated the log in about an hour.
#
# Forgotten once per refresh (_backlog_refresher, after the config reload), so a
# blacklist edit or a denylist entry that ages out is honoured within one
# wanted_refresh_interval. Written by the claim thread AND the refresher, hence
# the lock.
_filtered_ids = set()
_filtered_lock = threading.Lock()

# Transition latch for the "paused, so not reading the wanted list" notice below.
# A one-element list rather than a bare global so the gate can clear it without a
# `global` declaration in the hot path. Announced ONCE per pause rather than once
# per refresh: the whole point of the gate is that a pause can last days, and a
# line every interval for its duration would bury the log the same way the fetch
# it replaces buried Seekr. But not silently either -- a refresher thread that has
# stopped fetching and says nothing is indistinguishable from one that has died,
# which is the failure this codebase keeps meeting from the other direction.
_paused_skip_logged = [False]


def reset_claim_backoff():
    """Forget the empty-claim backoff and the filtered ids. For tests, and for a
    fresh stream."""
    global _last_empty_claim_at
    _last_empty_claim_at = None
    forget_filtered()


def forget_filtered():
    """Let the albums filter_list dropped be claimed (and filtered) again."""
    with _filtered_lock:
        _filtered_ids.clear()


def _filtered_snapshot():
    with _filtered_lock:
        return set(_filtered_ids)


def _remember_filtered(candidates, eligible):
    """Record the candidates filter_list dropped. Returns how many are new."""
    dropped = ({a["id"] for a in candidates if a.get("id") is not None}
               - {a["id"] for a in eligible if a.get("id") is not None})
    with _filtered_lock:
        new = dropped - _filtered_ids
        _filtered_ids.update(new)
    return len(new)


def _log_paused_skip():
    """Announce the skipped wanted-list read once per pause."""
    if _paused_skip_logged[0]:
        return
    _paused_skip_logged[0] = True
    logger.info(
        "Admission is paused, so the wanted list is not being read: this stack "
        "claims nothing and evicts nothing until it resumes. Reported once per "
        "pause; in-flight downloads and imports continue."
    )


def _claim_tracked(limit, exclude=None):
    """Claim up to `limit` albums and start holding them. Returns the records.

    The track has to happen here, immediately and unconditionally over the whole
    response: every album in it is leased to this stack the moment Seekr answers,
    so anything not tracked is a lease nothing will ever renew OR release.

    `exclude` is passed only when non-empty, so the ordinary call stays
    claim_records(limit).
    """
    if limit <= 0:
        return []
    if exclude:
        claimed = soularr.claim_records(limit, exclude=exclude)
    else:
        claimed = soularr.claim_records(limit)
    claims.track([a["id"] for a in claimed if a.get("id") is not None])
    return claimed


def _merge_claimed(claimed, backlog, in_flight_ids, accounted):
    """Queue the claimed albums this stack should actually work. Returns how many.

    Shared by the refresher and the demand-driven claim loop so the two cannot
    disagree about what is eligible -- the exclusion set and filter_list are the
    rules for "should this stack work it", and a second copy would rot.

    Returns (added, newly_filtered): newly_filtered counts the albums
    filter_list dropped that were not already remembered as filtered.
    """
    exclude = in_flight_ids | backlog.snapshot_ids() | accounted
    # Over CLAIMED, not over `wanted`. Pre-filtered to genuinely-new ids before
    # filter_list so it only logs denylist/blacklist skips among real
    # candidates, not the whole library.
    new_candidates = [album for album in claimed if album["id"] not in exclude]
    eligible = soularr.filter_list(new_candidates) or []
    newly_filtered = _remember_filtered(new_candidates, eligible)
    return backlog.merge(eligible), newly_filtered


def _release_orphaned_claims(claimed, backlog, in_flight_ids, accounted):
    """HAND BACK EVERY CLAIMED ALBUM THAT DID NOT LAND ANYWHERE.

    _claim_tracked holds the whole claim response, but only what filter_list
    passes reaches the backlog: it drops denylisted albums and blocked artists,
    and the exclusion drops anything already covered. What is left is claimed,
    not pending, not in flight and not accounted -- held by a stack that has
    decided not to work it, which is the strand this module must never create.

    Another stack keeps its own denylist, so releasing is not merely tidy: it is
    the only way a locally-denylisted album is ever tried again.
    """
    covered = backlog.snapshot_ids() | in_flight_ids | accounted
    orphaned = {a["id"] for a in claimed if a.get("id") is not None} - covered
    if orphaned:
        logger.info(
            f"Releasing {len(orphaned)} claimed album(s) this stack will not "
            f"work (filtered or already covered) so another stack can.")
        claims.release_if_held(orphaned)


def claim_on_demand(backlog, grab_list, no_match_ids, failed_grab):
    """One demand-driven claim straight into the backlog. Returns albums added.

    Deliberately WITHOUT the wanted-list read that _refresh_backlog_once does.
    The two halves answer different questions at different rates: "give me work
    I can start now" is asked whenever the window has room, while "what has left
    the queue" is a whole-list fetch (4.8MB and ~3.6s against the live Seekr)
    whose answer does not change quickly. Fusing them is what capped throughput
    at one window per refresh interval.
    """
    global _last_empty_claim_at
    if not registration.has_joined():
        return 0
    now = soularr.time.monotonic()
    if (_last_empty_claim_at is not None
            and now - _last_empty_claim_at < CLAIM_EMPTY_BACKOFF_SECONDS):
        return 0
    limit = soularr._claim_limit()
    if limit <= 0:
        # Not a reason to back off: the window being full is a state that clears
        # on its own the moment an album finishes, and the next poll will ask
        # again. Backing off here would reintroduce a fixed refill interval by
        # the back door.
        return 0
    # Albums refused THIS cycle (no match, failed grab). This stack will not work
    # them until the refresher's _resolve_stale_failures clears them, so asking
    # for them only produces a lease nobody works. MEASURED 2026-09-23: five such
    # albums were claimed every poll, held idle until the heartbeat dropped them
    # ~3 min later, and claimed straight back -- hidden from the fleet meanwhile.
    accounted = _safe_set(lambda: set(no_match_ids)) | _safe_set(
        lambda: {album["id"] for album in list(failed_grab)}
    )
    # Plus what filter_list dropped from earlier claims (F-11): asking for those
    # again only buys the same claim-filter-release round trip.
    claimed = _claim_tracked(limit, exclude=accounted | _filtered_snapshot())
    if not claimed:
        _last_empty_claim_at = now
        return 0
    _last_empty_claim_at = None
    with soularr.grab_list_lock:
        in_flight_ids = set(grab_list)
    added, newly_filtered = _merge_claimed(claimed, backlog, in_flight_ids, accounted)
    _release_orphaned_claims(claimed, backlog, in_flight_ids, accounted)
    # A Seekr that predates `exclude` hands them back anyway. Release them now
    # rather than leaving them to the heartbeat.
    refused = {a["id"] for a in claimed if a.get("id") is not None} & accounted
    if refused:
        claims.release_if_held(refused)
    # A claim that added nothing backs off exactly as an empty claim does, or the
    # next poll asks again in 5s. The one exception is a claim that taught this
    # stack something: albums newly filtered are excluded from the next ask, which
    # can then reach the real work behind them without waiting out the backoff.
    # That cannot loop, since each such claim grows the filtered set; one that
    # only returns albums already filtered (a Seekr ignoring exclude, or ids past
    # CLAIM_EXCLUDE_MAX) backs off.
    if not added and not newly_filtered:
        _last_empty_claim_at = now
    if added:
        logger.info(
            f"Claimed {added} album(s) on demand; {len(backlog)} pending.")
    return added


def _claim_loop(backlog, grab_list, no_match_ids, failed_grab, event, interval):
    """Background thread: claim whenever the driver says the window has room.

    Waits on soularr.claim_wake_event rather than sleeping a fixed interval, so
    a window that frees up is refilled within a poll instead of within a refresh
    interval. `interval` is only a floor -- a periodic retry so a missed or
    swallowed wake cannot idle the stack for ever.

    A failure here must never kill the thread: this is now the ONLY path that
    puts new work in the backlog, so a thread that died on one Seekr blip would
    leave the stack permanently idle while looking healthy.
    """
    while not event.is_set():
        soularr.claim_wake_event.wait(timeout=interval)
        soularr.claim_wake_event.clear()
        if event.is_set():
            break
        try:
            soularr.claim_on_demand(backlog, grab_list, no_match_ids, failed_grab)
        except Exception:                            # noqa: BLE001
            logger.exception("Demand claim failed; will retry on the next wake.")


def _safe_set(fn):
    """
    Best-effort snapshot of a container another thread may be mutating. Building a
    set from it iterates at the C level, and CPython raises RuntimeError if the
    size changes mid-iteration; retry briefly (the window is microseconds). Used by
    the refresher to read no_match_ids / failed_grab, which the main driver thread
    mutates and which (unlike grab_list since Phase 4.4) have no dedicated lock.

    On exhaustion this RAISES rather than returning an empty set, for the same
    reason get_records is called with raise_on_error=True a few lines below: an
    empty snapshot is indistinguishable from "nothing has been accounted this
    run", and both callers act on that difference. _refresh_backlog_once would
    drop `accounted` out of `exclude` and immediately re-queue every album the
    pipeline had just failed or given up on — re-downloading exactly what the
    exclusion exists to prevent — and _resolve_stale_failures would classify
    every no-match as a transfer failure and send it down the denylist/purge
    path. Raising lands in _backlog_refresher's catch, which logs, leaves the
    backlog untouched and retries next interval; a wrong snapshot has no such
    recovery.
    """
    for _ in range(1000):
        try:
            return fn()
        except RuntimeError:
            continue
    raise RuntimeError(
        "could not snapshot a concurrently-mutated container after 1000 attempts"
    )


def _resolve_stale_failures(wanted, backlog, grab_list, no_match_ids, failed_grab):
    """
    Continuous-mode stand-in for the discrete cycle's end-of-run failure
    processing, run at the top of every backlog refresh. The discrete path
    re-fetches the wanted list each cycle and retries download failures ("stays
    wanted, retried from another peer next run"), giving up via the purge at
    each cycle's tail — but a continuous stream reaches its tail only at
    shutdown, while the refresher excludes every id in no_match_ids/failed_grab
    from re-admission. Without this pass, any album that failed after being
    grabbed sat in Seekr's wanted list for the daemon's whole life: never
    re-searched, never counted toward the give-up backstop, never removed.

    For every album recorded as failed this stream that is STILL in the wanted
    list (and neither admitted nor already pending):
      - transfer failures that crossed the album-level give-up backstop are
        removed from Seekr now (purge_exhausted_download_albums; with the
        blocklist off, the legacy purge_failed_from_wanted applies instead),
        mirroring the discrete tail's config semantics including the
        blocklist-off denylist accounting;
      - everything else has its failure record cleared so the caller's merge
        re-queues it through filter_list — the stream's "retried next run".
        That includes a no-match whose instant Seekr removal failed (the
        re-search will re-account it, retrying the DELETE).
    Albums whose DELETE fails stay recorded (still excluded from re-admission,
    so they aren't pointlessly re-downloaded) and the DELETE is retried on the
    next refresh.

    Thread-safety: no_match_ids/failed_grab are mutated by the driver thread,
    but only for albums that are mid-pipeline (in the backlog, checked out, or
    in grab_list) — exactly the ids skipped here — so the per-item set.discard /
    list.remove calls (each atomic under the GIL) can't race a concurrent
    append/add for the same album.
    """
    wanted_by_id = {album["id"]: album for album in wanted}
    with soularr.grab_list_lock:
        in_flight_ids = set(grab_list)
    skip = in_flight_ids | backlog.snapshot_ids()
    no_match_snapshot = _safe_set(lambda: set(no_match_ids))
    stale_transfer, stale_no_match, seen, recorded = [], [], set(), set()
    for album in list(failed_grab):
        aid = album["id"]
        recorded.add(aid)
        if aid not in wanted_by_id or aid in skip or aid in seen:
            continue
        seen.add(aid)
        (stale_no_match if aid in no_match_snapshot else stale_transfer).append(album)
    # A no_match id with no failed_grab record. The admit outcomes that only
    # EXCLUDE put it there on purpose (failed_search and unreadable -- see
    # search._record_admit_outcome, F-10). Still wanted, it resolves via the
    # wanted record like any other no-match. No longer wanted (a failed search
    # that spent its max_search_failures strikes is un-wanted), it is dropped:
    # Seekr will not offer it again, and left behind it would ride in every
    # claim's `exclude` for the daemon's life, eventually pushing live ids past
    # CLAIM_EXCLUDE_MAX. Ids WITH a failed_grab record are left alone: the
    # stream's tail reads failed_grab - no_match_ids as "transfer failures".
    for aid in no_match_snapshot:
        if aid in skip or aid in seen:
            continue
        if aid in wanted_by_id:
            seen.add(aid)
            stale_no_match.append(wanted_by_id[aid])
        elif aid not in recorded:
            no_match_ids.discard(aid)
    if not (stale_transfer or stale_no_match):
        return
    # Mirror grab_most_wanted's tail for the transfer failures: with the
    # blocklist off they feed the album-level search denylist, then the purge
    # (give-up backstop with the blocklist on, legacy purge with it off).
    if soularr.enable_search_denylist and not soularr.enable_download_blocklist and stale_transfer:
        soularr.update_denylist_from_results(stale_transfer, {})
    deleted_ids = set()
    if soularr.remove_wanted_on_failure and stale_transfer:
        deleted = (soularr.purge_exhausted_download_albums(stale_transfer)
                   if soularr.enable_download_blocklist
                   else soularr.purge_failed_from_wanted(stale_transfer))
        deleted_ids = {album["id"] for album in deleted}
    # Deleted albums keep their failure record: they're still in THIS pass's
    # (pre-delete) wanted snapshot, so the record is what excludes them from the
    # merge below; they fall out of the stale set next refresh. Exhausted albums
    # whose DELETE failed likewise stay recorded, and the purge retries above.
    retry_ids = {album["id"] for album in stale_transfer + stale_no_match}
    retry_ids -= deleted_ids
    exhausted_ids = {
        album["id"] for album in stale_transfer
        if soularr.remove_wanted_on_failure and soularr.enable_download_blocklist
        and soularr.max_download_failures > 0
        and soularr.count_blocked_peers(
            soularr.download_blocklist, album["id"], soularr.max_peer_download_failures
        ) >= soularr.max_download_failures
    }
    retry_ids -= exhausted_ids
    if not retry_ids:
        return
    for aid in retry_ids:
        no_match_ids.discard(aid)
    for album in [a for a in list(failed_grab) if a["id"] in retry_ids]:
        try:
            failed_grab.remove(album)
        except ValueError:
            pass
    logger.info(
        f"Backlog refresh: clearing {len(retry_ids)} previously-failed album(s) "
        f"still wanted for re-queueing"
        + (f"; gave up on {len(deleted_ids)}" if deleted_ids else "") + "."
    )


def _refresh_backlog_once(backlog, grab_list, no_match_ids, failed_grab):
    """
    One reconciliation pass of Seekr's state into the shared backlog. It has two
    halves, and THEY USE DIFFERENT SOURCES ON PURPOSE:

      - NEW WORK comes from a CLAIM. This stack may only work albums Seekr has
        leased to it.
      - EVICTION comes from the full wanted list, which is read-only here.

    In order:
      - claim up to this stack's free admission capacity (no lock held — network),
      - fetch the current wanted list, for eviction and failure resolution only,
      - resolve failures recorded this stream that are still wanted (give up on
        the exhausted ones, clear the rest for re-queueing — see
        _resolve_stale_failures),
      - append the claimed albums that are genuinely new (deduped against
        admitted + already-pending + accounted-this-run, then run through
        filter_list for the denylist/blacklist), and
      - drop pending albums that are no longer wanted.
    Returns (added, removed) for logging/visibility.

    "Accounted-this-run" = no_match_ids (given up) plus the monitor's download-
    failure ids (failed_grab) so the refresher doesn't immediately re-queue an
    album the pipeline just failed/abandoned this run — after the resolution
    pass, what remains excluded is only failures awaiting their Seekr removal.

    WHY THE HALVES DIFFER. This used to merge new work straight out of
    get_records, and with one stack that looked right: everything wanted was
    more or less everything this stack had claimed. MEASURED against two real
    stacks 2026-09-01 -- fifteen minutes into a run, stack 1 had claimed 50
    albums and this function pulled in 388 more it never claimed, the whole rest
    of the queue, INCLUDING every album leased to stack 2. It then searched them
    and un-wanted the ones it could not find: seven of stack 2's 44 leased
    albums were un-wanted by a stack that did not hold their lease. The claim
    protocol, the collision guard and work-conserving dispatch were all bypassed
    for everything after the first cycle, which makes a fleet WORSE than one
    stack rather than better.

    GET /wanted is deliberately unfiltered (design 5.2 -- it is the operator's
    and the UI's view of the queue, and filtering it would silently break every
    other reader), so it is safe for eviction and useless as a source of work. A
    claim response cannot serve the eviction half either: it only ever contains
    this worker's NEW albums, so it can never say that something left the queue.
    """
    # THE SECOND D8 GATE POINT, and the one that is easy to miss.
    #
    # cli._claim_limit() returning 0 stops every CLAIM, and that is enough for
    # the discrete path. It is NOT enough here: the get_records call below runs
    # AFTER the claim and UNCONDITIONALLY, because that read is for EVICTION --
    # deciding what has left the wanted queue -- and is deliberately not
    # governed by how much this stack may claim.
    #
    # So an unjoined stack would claim nothing, download nothing, and go on
    # pulling the ENTIRE wanted list of a fleet it has not joined, every
    # refresh interval, for ever. That is the half-fix in the direction that
    # looks correct from outside, and returning early here is what closes it:
    # this covers the function's claim and its read together.
    if not registration.has_joined():
        return 0, 0

    # A PAUSED STACK READS NOTHING, for the same reason and through the same
    # door. Admission is suspended, so the claim below is already 0 (claim_records
    # short-circuits on a limit of 0 without an HTTP call) -- but the eviction
    # read is not governed by the claim limit, so a stack paused by the operator
    # or by the disk gate went on pulling the ENTIRE wanted list every
    # wanted_refresh_interval for the whole length of the pause. On the shipped
    # 900s that is 4.8MB and ~3.6s of Seekr, four times an hour, per paused stack
    # (see the fetch's own measurements above), to decide nothing: the fleet is
    # exactly the deployment where several stacks can be paused at once.
    #
    # Eviction loses nothing by being skipped. retain_ids only ever drops albums
    # from the PENDING backlog, and while paused the driver's release_unstarted
    # drains that on every 5s poll -- including the albums _apply_not_started_grace
    # re-queues mid-pause -- so those albums are RELEASED to the fleet rather than
    # merely evicted here, which is the stronger outcome.
    #
    # What is deferred is _resolve_stale_failures: an in-flight album that fails
    # during a pause keeps its failure record and its Seekr removal until
    # admission reopens. Nothing is lost or double-worked (the record is what
    # excludes it from re-admission meanwhile), and it is precisely what the
    # discrete path has always done while paused -- daemon.py fetches no wanted
    # list at all in a paused cycle. The resume edge sets wake_event, so the first
    # post-resume refresh lands within a second rather than an interval later.
    if soularr.pause_event.is_set() or soularr.disk_pause_event.is_set():
        _log_paused_skip()
        return 0, 0
    _paused_skip_logged[0] = False

    # Claim FIRST, and on this thread. The claim is what entitles this stack to
    # the albums it is about to merge.
    #
    # claim_records + claims.track, rather than cli.collect_wanted_records which
    # wraps the same two calls: that also runs retry_pending_wanted_deletes,
    # which mutates state the driver thread owns, and this is a BACKGROUND
    # thread. The cycle path keeps the delete-retry; the refresher must not race
    # it. A claim that raises lands in _backlog_refresher's catch, exactly as a
    # failed fetch does, and leaves the backlog untouched.
    #
    # Excluding what filter_list dropped since the last forget (F-11), exactly
    # as claim_on_demand does. Without it this claim is filled by the same
    # blacklisted albums at the front of Seekr's queue, adds nothing, and the
    # forget_filtered that follows this pass throws away what it learned, so the
    # claim loop pays the claim-filter-release round trip again.
    claimed = _claim_tracked(soularr._claim_limit(), exclude=_filtered_snapshot())

    # raise_on_error: get_records' default failure mode (return []) is
    # indistinguishable from a genuinely empty wanted list, and an "empty" list
    # makes retain_ids evict the ENTIRE pending backlog — so a transient Seekr blip
    # would dump every queued album. Raising instead lands in _backlog_refresher's
    # catch, which leaves the backlog untouched and retries next interval.
    wanted = soularr.get_records(raise_on_error=True)
    soularr._resolve_stale_failures(wanted, backlog, grab_list, no_match_ids, failed_grab)
    wanted_ids = {album["id"] for album in wanted}
    # Phase 4.4: grab_list now has a real lock, so snapshot its keys under it instead
    # of the _safe_set retry stopgap. no_match_ids / failed_grab still have no lock
    # (mutated only on the single driver thread via _record_admit_outcome), so the
    # best-effort _safe_set read is retained for them.
    with soularr.grab_list_lock:
        in_flight_ids = set(grab_list)
    accounted = _safe_set(lambda: set(no_match_ids)) | _safe_set(
        lambda: {album["id"] for album in list(failed_grab)}
    )
    added, _newly_filtered = _merge_claimed(claimed, backlog, in_flight_ids, accounted)
    _release_orphaned_claims(claimed, backlog, in_flight_ids, accounted)
    # Evict still-pending albums that have since left the wanted list.
    removed = backlog.retain_ids(wanted_ids)
    if added or removed:
        logger.info(
            f"Backlog refresh: +{added} newly wanted, -{removed} no-longer-wanted; "
            f"{len(backlog)} pending."
        )
    return added, removed


def release_unstarted(backlog, grab_list, state_by_id):
    """
    Give back every album this stack has not actually started. Returns how many.

    A pause suspends admission, so anything not already moving is work this stack
    is SITTING ON rather than doing — and a lease is not renewed by a reaper, it is
    renewed by us, every 60s, for as long as the daemon lives. Without this a pause
    freezes a whole window of the queue for its duration, which on the disk gate can
    be days.

    The line is slskd. Two things go back:

      - the pending backlog: claimed, never handed to slskd at all;
      - albums ADMITTED but still classified "not_started" — no file has
        transferred a byte, is InProgress, or has reached a terminal state.

    and three things stay: an album mid-admission (checked out of the backlog —
    being searched, matched, enqueued), one downloading or stalled (bytes moved;
    the stall handler owns it), and one importing (downloaded, mid-beets — releasing
    it would make claims.may_import refuse to publish what this stack actually
    finished, stranding the files).

    Returning an ADMITTED album means cancelling its slskd transfers first. It has
    transfers registered at a peer, and leaving them queued while another stack is
    handed the same album is exactly the double-download the lease exists to
    prevent. That is the existing not-started reclaim's first step
    (_apply_not_started_grace) — but NOT its accounting: no retry is burned, no
    failure recorded, nothing un-wanted and no peer blocked. Nothing has been
    learned about the album, only that this stack has stopped working; recording
    that as a failure is the failure-converted-into-a-plausible-value shape
    claims.py's "abandonment is NOT failure" warns about.

    An album ABSENT from `state_by_id` is kept. A poll that could not read an
    album's status says nothing about it, and reading "unknown" as "not started"
    would cancel a live download over a transient slskd blip.

    Order is deliberate: the backlog drain happens under the Backlog's lock BEFORE
    any lease is released, so the driver cannot pop an album out from under a
    release in flight; and grab_list.json is rewritten as soon as anything leaves
    grab_list, so a crash cannot resurrect an album whose lease is already gone.
    """
    returned_ids = [album["id"] for album in backlog.drain_pending()
                    if album.get("id") is not None]
    pending_count = len(returned_ids)

    # Snapshot keys under the lock (a background admit worker may be inserting);
    # the deletes below are by key, which is safe against concurrent inserts of
    # other keys — same pattern as _apply_not_started_grace.
    with soularr.grab_list_lock:
        album_ids = list(grab_list.keys())
    dropped = 0
    for album_id in album_ids:
        # One .get() snapshot: an import thread can pop an entry between a
        # membership test and a subscript.
        entry = grab_list.get(album_id)
        if entry is None or entry.get("import_state"):
            continue
        if state_by_id.get(album_id) != "not_started":
            continue
        soularr.cancel_and_delete((entry.get("files") or []) + (entry.get("extras") or []))
        soularr._release_album_load(entry, album_id)
        del grab_list[album_id]
        dropped += 1
        returned_ids.append(album_id)
    if dropped:
        soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)

    if not returned_ids:
        return 0
    # Only what this stack actually holds: a deployment that never claimed (or an
    # album whose lease was already lost to a renew) must not generate a release.
    held = claims.held()
    to_release = [album_id for album_id in returned_ids if album_id in held]
    if to_release:
        claims.release(to_release)
    logger.info(
        f"Paused: returned {len(returned_ids)} album(s) this stack had not started "
        f"({pending_count} queued, {dropped} admitted but not transferring) so "
        f"another stack can work them. Nothing was failed or un-wanted."
    )
    return len(returned_ids)


# How many slskd cancels a stop issues at once. Bounded so a large window does not
# open hundreds of connections to a slskd that is already busy.
STOP_CANCEL_WORKERS = 8


def stop_all(backlog, grab_list):
    """
    The operator's STOP: give back everything this stack is working except what
    beets is already importing. Returns how many albums went back.

    release_unstarted draws its line at slskd and keeps anything moving bytes; a
    stop draws it at beets. So on top of the pending backlog, EVERY admitted album
    without an import_state goes -- not started, downloading, stalled, or finished
    downloading but not yet handed to beets -- whatever the poll made of it. Its
    slskd transfers are cancelled and its partial files deleted (cancel_and_delete),
    then its claim released so another stack can take it now.

    Kept: an album with any import_state. "importing" is mid-beets with complete
    files, and releasing its claim would make claims.may_import refuse to publish
    what this stack finished, stranding them; a parked one is already out of the
    download path. Also kept, by necessity: an album checked out of the backlog
    mid-admission. That cannot be interrupted, so the driver repeats this pass
    until stop_is_drained and catches it once it lands in grab_list.

    Same accounting as release_unstarted, i.e. none: an operator stopping the
    stack says nothing about the albums, so nothing is failed, retried,
    blocklisted or un-wanted. Same ordering too, and for the same reasons.
    """
    returned_ids = [album["id"] for album in backlog.drain_pending()
                    if album.get("id") is not None]
    pending_count = len(returned_ids)

    with soularr.grab_list_lock:
        album_ids = list(grab_list.keys())
    stopping = {}
    for album_id in album_ids:
        entry = grab_list.get(album_id)
        if entry is not None and not entry.get("import_state"):
            stopping[album_id] = entry
    # ONE concurrent cancel across every album, not one serial call per album:
    # slskd's cancel blocks per file, and serially a 4-album stop held the driver
    # for 2m23s. All of it finishes before a single claim is released below.
    if stopping:
        soularr.cancel_and_delete(
            [f for entry in stopping.values()
             for f in (entry.get("files") or []) + (entry.get("extras") or [])],
            workers=STOP_CANCEL_WORKERS)
    for album_id, entry in stopping.items():
        soularr._release_album_load(entry, album_id)
        grab_list.pop(album_id, None)
        returned_ids.append(album_id)
    dropped = len(stopping)
    if dropped:
        soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)

    if not returned_ids:
        return 0
    held = claims.held()
    to_release = [album_id for album_id in returned_ids if album_id in held]
    if to_release:
        claims.release(to_release)
    logger.info(
        f"Stopped: cancelled {dropped} album(s) in progress and returned "
        f"{pending_count} queued, {len(returned_ids)} in all, so another stack can "
        f"work them. Nothing was failed or un-wanted."
    )
    return len(returned_ids)


def stop_is_drained(backlog, grab_list, pending_enqueues, admit_futures):
    """
    True once a stop has nothing left to cancel: no album mid-admission (checked
    out, being enqueued, or an admit future not yet accounted) and nothing in
    grab_list but albums beets already has. Until then the driver repeats
    stop_all, because an admit in flight when the stop landed inserts later.
    """
    if backlog.checked_out_count() or pending_enqueues[0] or admit_futures:
        return False
    with soularr.grab_list_lock:
        entries = list(grab_list.values())
    return all(entry.get("import_state") for entry in entries)


def _backlog_refresher(backlog, grab_list, no_match_ids, failed_grab, event, interval):
    """
    Background thread (daemon continuous mode only): every `interval` seconds,
    reconcile the live wanted list into the shared `backlog` so the stream tracks
    Seekr without restarting. Sleeps first (the caller just built the initial
    backlog from a fresh fetch), then loops until `event` (shutdown) is set. A
    failed refresh is logged and retried next interval — it must never kill the
    thread or the stream.

    Phase 4.5: a continuous stream has no discrete-loop cache flush, so the refresher
    also prunes + flushes the folder cache each wake (independently guarded so a
    cache-maintenance failure can't abort the wanted-list refresh, or vice versa).
    """
    while not event.is_set():
        soularr._interruptible_sleep(interval, event)
        # Consume the run-now wake each cycle, mirroring the discrete loop's
        # per-cycle wake_event.clear(). Continuous mode never runs that loop, so
        # without this a "run now" (SIGUSR1 / control "run") that set wake_event
        # would leave it stuck set — _interruptible_sleep would then return
        # instantly every iteration and this refresher would busy-loop at ~100%
        # CPU (re-fetching the wanted list and re-serialising folder_cache.json).
        # A run-now arriving mid-stream re-sets it before the next wait, so it is
        # still honoured exactly once.
        soularr.wake_event.clear()
        if event.is_set():
            break
        try:
            soularr._refresh_backlog_once(backlog, grab_list, no_match_ids, failed_grab)
        except Exception:
            logger.exception("Backlog refresh failed; will retry next interval.")
        try:
            soularr._maintain_folder_cache()
        except Exception:
            logger.exception("Folder-cache maintenance failed; will retry next interval.")
        # The continuous stream has no discrete-loop reload point, so pick up
        # config.ini edits here (mtime watch). Independently guarded so a reload
        # failure can't abort the wanted-list refresh or cache maintenance.
        try:
            soularr.maybe_reload_config()
        except Exception:
            logger.exception("Config reload check failed; will retry next interval.")
        # After the reload, so a title_blacklist edit applies to the next claim,
        # and once per interval, so a denylist entry that aged out is claimed
        # again. Costs one claim-filter-release of those albums per interval.
        soularr.forget_filtered()
        # Release peer auto-bans that have decayed. A continuous stream never runs
        # the discrete loop, so without this a weeks-long session would hold every
        # ban for its whole life regardless of the configured decay. Self-guarding.
        soularr.refresh_ignored_users()
        # A continuous stream is one long stats run whose finish_run (where
        # retention is applied) fires only at shutdown, so bound the stats DB
        # here instead of letting it grow for the whole session. Independently
        # guarded and a no-op when no retention cap is configured.
        try:
            soularr.stats_prune()
        except Exception:
            logger.exception("Stats prune failed; will retry next interval.")
