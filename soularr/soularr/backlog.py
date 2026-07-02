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


def _safe_set(fn):
    """
    Best-effort snapshot of a container another thread may be mutating. Building a
    set from it iterates at the C level, and CPython raises RuntimeError if the
    size changes mid-iteration; retry briefly (the window is microseconds). Used by
    the refresher to read no_match_ids / failed_grab, which the main driver thread
    mutates and which (unlike grab_list since Phase 4.4) have no dedicated lock.
    """
    for _ in range(1000):
        try:
            return fn()
        except RuntimeError:
            continue
    return set()


def _refresh_backlog_once(backlog, grab_list, no_match_ids, failed_grab):
    """
    One reconciliation pass of the live wanted list into the shared backlog:
      - fetch the current wanted records from Seekr (no lock held — network call),
      - append genuinely-new eligible albums (deduped against admitted + already-
        pending + accounted-this-run, then run through filter_list for the
        denylist/blacklist), and
      - drop pending albums that are no longer wanted.
    Returns (added, removed) for logging/visibility.

    "Accounted-this-run" = no_match_ids (given up) plus the monitor's download-
    failure ids (failed_grab) so the refresher doesn't immediately re-queue an
    album the pipeline just failed/abandoned this run.
    """
    # raise_on_error: get_records' default failure mode (return []) is
    # indistinguishable from a genuinely empty wanted list, and an "empty" list
    # makes retain_ids evict the ENTIRE pending backlog — so a transient Seekr blip
    # would dump every queued album. Raising instead lands in _backlog_refresher's
    # catch, which leaves the backlog untouched and retries next interval.
    wanted = soularr.get_records(raise_on_error=True)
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
    exclude = in_flight_ids | backlog.snapshot_ids() | accounted
    # Pre-filter to genuinely-new ids before filter_list so it only logs
    # denylist/blacklist skips among real candidates, not the whole library.
    new_candidates = [album for album in wanted if album["id"] not in exclude]
    eligible = soularr.filter_list(new_candidates) or []
    added = backlog.merge(eligible)
    # Evict still-pending albums that have since left the wanted list.
    removed = backlog.retain_ids(wanted_ids)
    if added or removed:
        logger.info(
            f"Backlog refresh: +{added} newly wanted, -{removed} no-longer-wanted; "
            f"{len(backlog)} pending."
        )
    return added, removed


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
