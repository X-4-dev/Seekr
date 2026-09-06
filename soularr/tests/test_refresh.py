"""
Tests for Phase 4.2 continuous mid-cycle Seekr refresh: the thread-safe Backlog,
the background refresher's merge logic, the daemon continuous-mode gate, and the
windowed driver's continuous (no-empty-exit) behaviour.
"""
import threading
from collections import deque


def _album(i):
    return {"id": i, "title": f"T{i}", "artistName": "A"}


# --------------------------------------------------------------------------- #
# Backlog
# --------------------------------------------------------------------------- #
class TestBacklog:
    def test_len_bool_and_order(self, s):
        b = s.Backlog([_album(1), _album(2)])
        assert len(b) == 2 and bool(b)
        assert b.popleft()["id"] == 1   # FIFO
        assert b.popleft()["id"] == 2
        assert not b and len(b) == 0

    def test_popleft_batch_caps_and_updates_ids(self, s):
        b = s.Backlog([_album(i) for i in range(5)])
        batch = b.popleft_batch(3)
        assert [a["id"] for a in batch] == [0, 1, 2]
        # Popped ids stay in snapshot_ids until released (they're checked out, mid-
        # admission: absent from the deque but not yet in grab_list), so the
        # refresher can't see them as new and re-queue them.
        assert b.snapshot_ids() == {0, 1, 2, 3, 4}
        assert len(b) == 2   # __len__ counts only the queued deque
        b.release(a["id"] for a in batch)
        assert b.snapshot_ids() == {3, 4}
        # Asking for more than present returns only what's left, never errors.
        rest = b.popleft_batch(10)
        assert [a["id"] for a in rest] == [3, 4]
        assert b.snapshot_ids() == {3, 4}   # still checked out until released
        b.release({3, 4})
        assert b.snapshot_ids() == set()
        assert b.popleft_batch(1) == []

    def test_merge_dedupes_against_pending(self, s):
        b = s.Backlog([_album(1), _album(2)])
        added = b.merge([_album(2), _album(3), _album(3)])  # 2 already pending; 3 once
        assert added == 1
        assert b.snapshot_ids() == {1, 2, 3}

    def test_retain_ids_drops_unwanted(self, s):
        b = s.Backlog([_album(1), _album(2), _album(3)])
        removed = b.retain_ids({1, 3})
        assert removed == 1
        assert [a["id"] for a in b] == [1, 3]
        assert b.snapshot_ids() == {1, 3}

    def test_append_tracks_pending_ids(self, s):
        b = s.Backlog([])
        b.append(_album(7))
        assert b.snapshot_ids() == {7}
        b.popleft()
        # Checked out, not gone: snapshot still reports it until release().
        assert b.snapshot_ids() == {7}
        b.release({7})
        assert b.snapshot_ids() == set()

    def test_checked_out_id_is_not_remerged(self, s):
        # The duplicate-download guard: an album popped for admission (checked out,
        # not yet in grab_list) must not be re-queued by a concurrent merge.
        b = s.Backlog([_album(1)])
        b.popleft()                       # id 1 now checked out
        added = b.merge([_album(1)])      # refresher tries to re-queue it
        assert added == 0 and len(b) == 0
        b.release({1})                    # driver resolved it (now in grab_list)
        # Once released and genuinely wanted again, it CAN be re-queued.
        assert b.merge([_album(1)]) == 1

    def test_concurrent_append_and_pop_keep_ids_consistent(self, s):
        # Stress the lock: one thread appends while another drains. At the end the
        # pending_ids set must exactly mirror the (empty) deque — no lost/dup ids.
        b = s.Backlog([])
        total = 2000
        popped = []

        def produce():
            for i in range(total):
                b.append(_album(i))

        def consume():
            while len(popped) < total:
                batch = b.popleft_batch(7)
                popped.extend(batch)
                # Mirror the driver: resolve (release) each batch after "admitting"
                # so checked-out ids don't accumulate.
                b.release(a["id"] for a in batch)

        t1 = threading.Thread(target=produce)
        t2 = threading.Thread(target=consume)
        t1.start(); t2.start()
        t1.join(timeout=10); t2.join(timeout=10)
        assert len(popped) == total
        assert len({a["id"] for a in popped}) == total   # no loss or duplication
        assert b.snapshot_ids() == set() and len(b) == 0


# --------------------------------------------------------------------------- #
# Backlog.drain_pending
# --------------------------------------------------------------------------- #
class TestDrainPending:
    """Take back everything QUEUED without disturbing what is in flight.

    The deque is the albums this stack has never handed to slskd; _checked_out is
    the ones a background admit worker is searching/matching/enqueueing right now.
    A drain that took the checked-out ones too would release the lease on an album
    mid-admission, and the enqueue would land moments later on a lease this stack
    no longer holds.
    """

    def test_it_empties_the_deque_and_returns_the_records(self, s):
        b = s.Backlog([_album(1), _album(2)])
        drained = b.drain_pending()
        assert [a["id"] for a in drained] == [1, 2]
        assert len(b) == 0
        assert b.snapshot_ids() == set()

    def test_it_leaves_checked_out_ids_alone(self, s):
        b = s.Backlog([_album(1), _album(2)])
        b.popleft_batch(1)                      # album 1 is mid-admission
        drained = b.drain_pending()
        assert [a["id"] for a in drained] == [2]
        assert b.snapshot_ids() == {1}          # still the backlog's responsibility

    def test_an_empty_backlog_drains_nothing(self, s):
        assert s.Backlog([]).drain_pending() == []

    def test_a_drained_album_can_be_merged_back(self, s):
        # Nothing may linger in _ids after a drain, or the refresher would treat a
        # re-claimed album as a duplicate and never re-queue it.
        b = s.Backlog([_album(1)])
        b.drain_pending()
        assert b.merge([_album(1)]) == 1


# --------------------------------------------------------------------------- #
# _refresh_backlog_once
# --------------------------------------------------------------------------- #
class TestRefreshBacklogOnce:
    def test_appends_only_genuinely_new_eligible(self, s, monkeypatch):
        # filter_list mocked to identity (denylist/blacklist applied for real
        # elsewhere) so we exercise the dedup-against-everything logic. Stale-
        # failure resolution stubbed out — it has its own tests below.
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        # wanted = ids 1..6, for the EVICTION half (get_records raises on failure
        # so a Seekr blip cannot masquerade as an empty wanted list).
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [_album(i) for i in range(1, 7)])
        # New work comes from the CLAIM, not the fetch (fleet phase 4). Seekr is
        # made to lease all six back so this test still exercises what it is
        # about: the local dedup against pending, admitted and accounted. In a
        # real run Seekr would not re-offer an album this worker already holds,
        # but the dedup is defence in depth against the release/re-offer race.
        monkeypatch.setattr(s, "claim_records",
                            lambda limit: [_album(i) for i in range(1, 7)])
        backlog = s.Backlog([_album(1), _album(2)])   # pending
        grab_list = {3: {"x": 1}}                      # admitted / in flight
        no_match_ids = {4}                             # accounted: given up
        failed_grab = [{"id": 5}]                      # accounted: download-failed
        added, removed = s._refresh_backlog_once(backlog, grab_list, no_match_ids, failed_grab)
        assert added == 1 and removed == 0
        assert backlog.snapshot_ids() == {1, 2, 6}     # only id 6 was genuinely new

    def test_still_wanted_failures_are_resolved_then_requeued(self, s, monkeypatch):
        # The continuous-mode black-hole regression: an album that failed a
        # download (failed_grab) or was a no-match whose Seekr removal failed
        # (no_match_ids) but is STILL in the wanted list must be re-queued by the
        # refresher — not excluded for the daemon's whole life while also never
        # being removed from Seekr.
        s.remove_wanted_on_failure = True
        s.enable_download_blocklist = True
        s.max_download_failures = 5          # neither album is near the give-up
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [_album(4), _album(5), _album(6)])
        # The failures are released back to the pool, so a later claim can hand
        # them to ANY stack -- here, back to this one. What the black-hole
        # regression is really about is that _resolve_stale_failures CLEARS the
        # accounting, so the album stops being excluded for the daemon's whole
        # life; which stack picks it up afterwards is the fleet's business.
        monkeypatch.setattr(s, "claim_records",
                            lambda limit: [_album(4), _album(5), _album(6)])
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        backlog = s.Backlog([])
        no_match_ids = {4}                             # no-match whose DELETE blipped
        failed_grab = [_album(4), _album(5)]           # 5 = transfer failure
        added, removed = s._refresh_backlog_once(backlog, {}, no_match_ids, failed_grab)
        assert backlog.snapshot_ids() == {4, 5, 6}     # both failures re-queued + the new 6
        assert added == 3 and removed == 0
        assert failed_grab == [] and no_match_ids == set()
        assert deleted == []                           # below give-up: nothing removed

    def test_removes_unwanted_pending_but_leaves_admitted(self, s, monkeypatch):
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        # id 2 dropped from wanted; admitted id 9 also no longer wanted.
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [_album(1), _album(3)])
        backlog = s.Backlog([_album(1), _album(2), _album(3)])
        grab_list = {9: {"x": 1}}   # admitted album, no longer wanted
        added, removed = s._refresh_backlog_once(backlog, grab_list, set(), [])
        assert added == 0 and removed == 1
        assert backlog.snapshot_ids() == {1, 3}   # un-wanted pending id 2 dropped
        assert 9 in grab_list                     # admitted album left untouched

    def test_fetch_failure_leaves_backlog_intact(self, s, monkeypatch):
        # Regression: a Seekr blip used to come back as an EMPTY wanted list, which
        # retain_ids read as "nothing wanted" and evicted the entire pending
        # backlog. The refresher's fetch must raise instead (caught+retried by
        # _backlog_refresher), leaving the backlog untouched.
        import pytest

        def boom(raise_on_error=False):
            assert raise_on_error is True
            raise RuntimeError("Seekr unreachable")
        monkeypatch.setattr(s, "get_records", boom)
        backlog = s.Backlog([_album(1), _album(2)])
        with pytest.raises(RuntimeError):
            s._refresh_backlog_once(backlog, {}, set(), [])
        assert backlog.snapshot_ids() == {1, 2}   # nothing evicted


# --------------------------------------------------------------------------- #
# a paused stack must not read the wanted list at all
# --------------------------------------------------------------------------- #
class TestRefreshWhilePaused:
    """
    _claim_limit() is already 0 while paused, and claim_records short-circuits on
    a limit of 0 without an HTTP call -- so the CLAIM half costs Seekr nothing.
    The get_records fetch below it does not, and it ran unconditionally because
    it serves EVICTION rather than admission: a paused stack pulled the entire
    wanted list (measured at 4.8MB / ~3.6s against the live Seekr) every
    wanted_refresh_interval, for the whole length of the pause, per stack.

    Nothing is lost by skipping it. The eviction half only ever drops albums from
    the PENDING backlog, and while paused release_unstarted drains that on every
    5s poll -- so those albums are handed back to the fleet, which is the stronger
    outcome. This is also exactly what the discrete path has always done while
    paused (daemon.py: `wanted = [] if paused else collect_wanted_records()`).
    """

    def _no_fetch_allowed(self, s, monkeypatch):
        """Record fetches; the point of the gate is that there are none."""
        fetched = []
        monkeypatch.setattr(
            s, "get_records",
            lambda raise_on_error=False: fetched.append(1) or [_album(1)])
        monkeypatch.setattr(s, "claim_records", lambda limit: [])
        return fetched

    def test_an_operator_paused_stack_does_not_fetch_the_wanted_list(
            self, s, monkeypatch):
        fetched = self._no_fetch_allowed(s, monkeypatch)
        s.pause_event.set()
        assert s._refresh_backlog_once(s.Backlog([]), {}, set(), []) == (0, 0)
        assert fetched == []

    def test_a_disk_paused_stack_does_not_fetch_the_wanted_list(
            self, s, monkeypatch):
        # The disk gate has its own event, deliberately never folded into
        # pause_event, so it has to be checked in its own right here.
        fetched = self._no_fetch_allowed(s, monkeypatch)
        s.disk_pause_event.set()
        assert s._refresh_backlog_once(s.Backlog([]), {}, set(), []) == (0, 0)
        assert fetched == []

    def test_a_paused_stack_evicts_nothing_from_its_backlog(self, s, monkeypatch):
        # Returning early skips retain_ids, so a backlog that has not yet been
        # drained by release_unstarted must survive the refresh untouched rather
        # than being evicted against a wanted list nobody fetched.
        self._no_fetch_allowed(s, monkeypatch)
        s.pause_event.set()
        backlog = s.Backlog([_album(1), _album(2)])
        s._refresh_backlog_once(backlog, {}, set(), [])
        assert backlog.snapshot_ids() == {1, 2}

    def test_resuming_fetches_again(self, s, monkeypatch):
        # The gate is level-triggered, not a latch: the first refresh after the
        # pause clears reads the wanted list exactly as before. (The driver sets
        # wake_event on the resume edge, so this happens within a second rather
        # than at the next interval.)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        fetched = self._no_fetch_allowed(s, monkeypatch)
        s.pause_event.set()
        s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        s.pause_event.clear()
        s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        assert fetched == [1]


# --------------------------------------------------------------------------- #
# _resolve_stale_failures (continuous-mode failure retry / give-up)
# --------------------------------------------------------------------------- #
class TestResolveStaleFailures:
    """
    In continuous daemon mode the discrete cycle's end-of-run failure processing
    (purges, "retried next run") only runs at shutdown, so the refresher must
    resolve albums recorded as failed this stream that are still in Seekr's
    wanted list: give up on the exhausted ones, clear the rest for re-queueing.
    """

    def _blocks(self, aid, *users):
        return {f"{aid}|{u}": {"album_id": aid, "username": u,
                               "blocked_at": "x", "failures": 1}
                for u in users}

    def test_transfer_failure_below_giveup_cleared_for_retry(self, s, monkeypatch):
        s.remove_wanted_on_failure = True
        s.enable_download_blocklist = True
        s.max_download_failures = 5
        s.download_blocklist = self._blocks(1, "a", "b")   # 2 < 5 distinct peers
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed_grab = [_album(1)]
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, set(), failed_grab)
        assert failed_grab == []     # cleared -> the merge re-queues it
        assert deleted == []         # below the give-up threshold: stays wanted

    def test_exhausted_transfer_failure_is_given_up(self, s, monkeypatch):
        s.remove_wanted_on_failure = True
        s.enable_download_blocklist = True
        s.max_download_failures = 3
        s.download_blocklist = self._blocks(1, "a", "b", "c")   # 3 distinct peers
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed_grab = [_album(1)]
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, set(), failed_grab)
        assert deleted == [1]                          # give-up backstop fired mid-stream
        assert [a["id"] for a in failed_grab] == [1]   # stays excluded this pass
        with open(s.failure_file_path) as f:
            assert "A - T1" in f.read()

    def test_failed_giveup_delete_stays_excluded_and_retries(self, s, monkeypatch):
        # If the give-up DELETE blips, the album must stay excluded (not
        # re-downloaded) and the delete retried on the next refresh.
        s.remove_wanted_on_failure = True
        s.enable_download_blocklist = True
        s.max_download_failures = 3
        s.download_blocklist = self._blocks(1, "a", "b", "c")
        attempts = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: attempts.append(aid) and False)
        failed_grab = [_album(1)]
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, set(), failed_grab)
        assert [a["id"] for a in failed_grab] == [1]   # still tracked/excluded
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, set(), failed_grab)
        assert attempts == [1, 1]                      # delete retried next refresh

    def test_no_match_still_wanted_cleared_for_retry(self, s, monkeypatch):
        # A no-match was already accounted (and normally deleted) the instant it
        # happened; still being wanted means the DELETE failed or removal is off.
        # It must be cleared so the re-search (and re-account) can happen.
        s.remove_wanted_on_failure = True
        s.enable_download_blocklist = True
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        no_match_ids = {1}
        failed_grab = [_album(1)]
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, no_match_ids, failed_grab)
        assert failed_grab == [] and no_match_ids == set()
        assert deleted == []   # no double-accounting here; re-search re-accounts

    def test_pure_no_match_id_without_record_uses_wanted_record(self, s, monkeypatch):
        # Defensive: an id in no_match_ids with no failed_grab entry still
        # resolves (the album record comes from the wanted list itself).
        s.remove_wanted_on_failure = True
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        no_match_ids = {1}
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, no_match_ids, [])
        assert no_match_ids == set()

    def test_remove_off_transfer_failure_requeued_without_delete(self, s, monkeypatch):
        s.remove_wanted_on_failure = False
        s.enable_download_blocklist = True
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed_grab = [_album(1)]
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, set(), failed_grab)
        assert failed_grab == [] and deleted == []

    def test_blocklist_off_legacy_purge_applies(self, s, monkeypatch):
        # With the per-peer blocklist off, a download failure is purged like the
        # discrete tail does (denylist off -> every failure is deleted).
        s.remove_wanted_on_failure = True
        s.enable_download_blocklist = False
        s.enable_search_denylist = False
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed_grab = [_album(1)]
        s._resolve_stale_failures([_album(1)], s.Backlog([]), {}, set(), failed_grab)
        assert deleted == [1]
        assert [a["id"] for a in failed_grab] == [1]   # deleted: stays excluded this pass

    def test_in_flight_and_pending_failures_untouched(self, s, monkeypatch):
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        no_match_ids = {2}
        failed_grab = [_album(1), _album(2)]
        # id 1 is admitted (in grab_list); id 2 is already pending in the backlog.
        s._resolve_stale_failures([_album(1), _album(2)], s.Backlog([_album(2)]),
                                  {1: {"x": 1}}, no_match_ids, failed_grab)
        assert [a["id"] for a in failed_grab] == [1, 2]
        assert no_match_ids == {2} and deleted == []

    def test_no_longer_wanted_failures_untouched(self, s, monkeypatch):
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        failed_grab = [_album(1)]
        s._resolve_stale_failures([], s.Backlog([]), {}, set(), failed_grab)
        assert [a["id"] for a in failed_grab] == [1] and deleted == []


# --------------------------------------------------------------------------- #
# _backlog_refresher (thread loop)
# --------------------------------------------------------------------------- #
class TestBacklogRefresher:
    def test_refreshes_then_exits_on_shutdown(self, s, monkeypatch):
        ev = threading.Event()
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, e: None)
        calls = []

        def fake_refresh(backlog, grab, nm, fg):
            calls.append(1)
            ev.set()   # exit after one refresh
        monkeypatch.setattr(s, "_refresh_backlog_once", fake_refresh)
        s._backlog_refresher(s.Backlog([]), {}, set(), [], ev, 10)
        assert calls == [1]

    def test_no_refresh_when_already_shutting_down(self, s, monkeypatch):
        ev = threading.Event()
        ev.set()
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, e: None)
        calls = []
        monkeypatch.setattr(s, "_refresh_backlog_once", lambda *a: calls.append(1))
        s._backlog_refresher(s.Backlog([]), {}, set(), [], ev, 10)
        assert calls == []

    def test_swallows_refresh_errors_and_keeps_looping(self, s, monkeypatch):
        ev = threading.Event()
        sleeps = {"n": 0}

        def fake_sleep(sec, e):
            sleeps["n"] += 1
            if sleeps["n"] >= 2:
                ev.set()   # break out on the second iteration
        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)

        def boom(*a):
            raise RuntimeError("transient Seekr failure")
        monkeypatch.setattr(s, "_refresh_backlog_once", boom)
        # Must return normally despite the refresh raising (error swallowed).
        s._backlog_refresher(s.Backlog([]), {}, set(), [], ev, 10)
        assert sleeps["n"] == 2

    def test_checks_config_reload_each_wake(self, s, monkeypatch):
        # The continuous stream has no discrete-loop reload point, so the refresher
        # picks up config.ini edits each wake.
        ev = threading.Event()
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, e: None)
        monkeypatch.setattr(s, "_refresh_backlog_once", lambda *a: ev.set())
        monkeypatch.setattr(s, "_maintain_folder_cache", lambda: None)
        reloads = {"n": 0}
        monkeypatch.setattr(s, "maybe_reload_config",
                            lambda: reloads.__setitem__("n", reloads["n"] + 1))
        s._backlog_refresher(s.Backlog([]), {}, set(), [], ev, 10)
        assert reloads["n"] == 1

    def test_swallows_config_reload_errors(self, s, monkeypatch):
        # A reload failure must not abort the refresher loop.
        ev = threading.Event()
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, e: None)
        monkeypatch.setattr(s, "_refresh_backlog_once", lambda *a: ev.set())
        monkeypatch.setattr(s, "_maintain_folder_cache", lambda: None)

        def boom():
            raise RuntimeError("reload blew up")
        monkeypatch.setattr(s, "maybe_reload_config", boom)
        s._backlog_refresher(s.Backlog([]), {}, set(), [], ev, 10)  # must not raise

    def test_consumes_wake_event_so_it_does_not_busy_loop(self, s, monkeypatch):
        # Regression: continuous mode has no discrete-loop wake_event.clear(), so a
        # "run now" (SIGUSR1 / control "run") left wake_event stuck set. Then
        # _interruptible_sleep returned instantly EVERY iteration and the refresher
        # busy-looped at ~100% CPU (re-fetching /wanted + re-serialising the whole
        # folder_cache.json). The refresher must consume (clear) the run-now wake each
        # cycle, as the discrete loop does, so the next sleep waits the full interval.
        ev = threading.Event()          # shutdown
        s.wake_event.set()              # a run-now that set the wake
        sleep_saw = []
        iterations = {"n": 0}

        def fake_sleep(sec, e):
            # Record whether the run-now flag is still set when we enter the wait —
            # the real _interruptible_sleep returns instantly while it is set.
            sleep_saw.append(s.wake_event.is_set())
        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)

        def fake_refresh(*a):
            iterations["n"] += 1
            if iterations["n"] >= 2:
                ev.set()                # exit after the second iteration
        monkeypatch.setattr(s, "_refresh_backlog_once", fake_refresh)
        monkeypatch.setattr(s, "_maintain_folder_cache", lambda: None)
        monkeypatch.setattr(s, "maybe_reload_config", lambda: None)

        s._backlog_refresher(s.Backlog([]), {}, set(), [], ev, 10)

        # First wait honours the run-now (flag set -> wakes immediately); every wait
        # after that must see the flag cleared, i.e. it would actually sleep the
        # interval instead of spinning.
        assert sleep_saw[0] is True
        assert all(seen is False for seen in sleep_saw[1:])
        assert s.wake_event.is_set() is False


# --------------------------------------------------------------------------- #
# _continuous_mode_enabled (daemon gate)
# --------------------------------------------------------------------------- #
class TestContinuousModeGate:
    def test_disabled_when_interval_zero(self, s):
        s.wanted_refresh_interval = 0
        s.max_active_albums = 2
        s.per_artist_search = False
        assert s._continuous_mode_enabled() is False

    def test_enabled_with_interval_and_window(self, s):
        s.wanted_refresh_interval = 1800
        s.max_active_albums = 2
        s.per_artist_search = False
        assert s._continuous_mode_enabled() is True

    def test_enabled_via_max_admitted(self, s):
        s.wanted_refresh_interval = 1800
        s.max_active_albums = 0
        s.max_admitted_albums = 4
        s.per_artist_search = False
        assert s._continuous_mode_enabled() is True

    def test_disabled_when_window_off(self, s):
        s.wanted_refresh_interval = 1800
        s.max_active_albums = 0
        s.max_admitted_albums = 0
        s.per_artist_search = False
        assert s._continuous_mode_enabled() is False

    def test_disabled_for_per_artist(self, s):
        s.wanted_refresh_interval = 1800
        s.max_active_albums = 2
        s.per_artist_search = True
        assert s._continuous_mode_enabled() is False


# --------------------------------------------------------------------------- #
# run_grab_cycle continuous wiring + monitor continuous loop
# --------------------------------------------------------------------------- #
class TestContinuousWiring:
    def test_continuous_streams_even_with_nothing_eligible(self, s, monkeypatch):
        # filter_list returns None (nothing eligible) and there's no in-flight work,
        # but continuous mode must still start the stream so the refresher can pick
        # up newly-wanted albums.
        monkeypatch.setattr(s, "filter_list", lambda records, ids: None)
        captured = {}
        monkeypatch.setattr(
            s, "grab_most_wanted",
            lambda filtered, in_flight, continuous=False: captured.update(
                filtered=filtered, continuous=continuous) or 0,
        )
        s.run_grab_cycle([{"id": 1}], {}, continuous=True)
        assert captured["filtered"] == [] and captured["continuous"] is True

    def test_grab_most_wanted_windowed_starts_and_joins_refresher(self, s, monkeypatch):
        s.max_active_albums = 2
        s.wanted_refresh_interval = 10
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False
        started = []
        claimed = []
        monkeypatch.setattr(s, "_backlog_refresher",
                            lambda *a: started.append(a))   # runs in the thread, returns fast
        # The claim loop needs stubbing for the same reason, and it is not
        # optional: the real one exits only when shutdown_event is set, which
        # nothing here sets, so the join in grab_most_wanted_windowed's finally
        # waits out the whole drain (conftest's shutdown_drain_seconds = 60).
        # That is a 60-second unit test -- measured, before this stub.
        monkeypatch.setattr(s, "_claim_loop", lambda *a: claimed.append(a))
        monkeypatch.setattr(s, "monitor_downloads_windowed", lambda *a, **k: 0)
        monkeypatch.setattr(s, "deduplicate_failed_grab", lambda f: f)
        monkeypatch.setattr(s, "log_failures", lambda fs, fg: None)
        s.grab_most_wanted_windowed([_album(1)], None, continuous=True)
        assert len(started) == 1   # refresher thread was started (and joined cleanly)
        assert len(claimed) == 1   # so was the demand-driven claim loop

    def test_no_refresher_when_not_continuous(self, s, monkeypatch):
        s.max_active_albums = 2
        s.wanted_refresh_interval = 10
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False
        started = []
        monkeypatch.setattr(s, "_backlog_refresher", lambda *a: started.append(a))
        monkeypatch.setattr(s, "monitor_downloads_windowed", lambda *a, **k: 0)
        monkeypatch.setattr(s, "deduplicate_failed_grab", lambda f: f)
        monkeypatch.setattr(s, "log_failures", lambda fs, fg: None)
        s.grab_most_wanted_windowed([_album(1)], None, continuous=False)
        assert started == []   # discrete path starts no refresher

    def test_monitor_continuous_does_not_exit_when_drained(self, s, monkeypatch):
        # Non-continuous exits the instant backlog+grab_list are empty (1 poll);
        # continuous keeps polling until shutdown.
        s.max_active_albums = 2
        ev = threading.Event()
        polls = {"n": 0}

        def fake_poll(grab, fg, it, lock):
            polls["n"] += 1
            ev.set()   # request shutdown after the first poll
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed({}, deque(), [], [], set(), {},
                                     shutdown_event=ev, continuous=True)
        # Poll 1 (empty, ev set), then one more cycle observes shutdown and breaks.
        assert polls["n"] == 2


# --------------------------------------------------------------------------- #
# The refresher must CLAIM, not fetch (fleet phase 4)
# --------------------------------------------------------------------------- #
class TestRefreshClaimsRatherThanFetches:
    """The fleet's whole point is that a stack works only what it holds.

    MEASURED 2026-09-01 against two real stacks: the refresher fetched the FULL
    wanted list and merged all of it, so fifteen minutes into a run stack 1 had
    claimed 50 albums and pulled in 388 more it never claimed -- including every
    album leased to stack 2 -- then searched them and un-wanted the ones it
    could not find. Seven of stack 2's 44 leased albums were un-wanted by a
    stack that did not hold their lease.

    GET /wanted is deliberately unfiltered (design 5.2: it is the operator's and
    the UI's view of the queue), so the refresher may keep using it for the
    read-only EVICTION half. What it must never do is treat it as a source of
    new work.
    """

    def test_merges_only_what_this_worker_claimed(self, s, monkeypatch):
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        # The whole queue: six albums, of which five are leased to other stacks.
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [_album(i) for i in range(1, 7)])
        # Seekr leases us exactly one of them.
        claimed = []
        monkeypatch.setattr(s, "claim_records",
                            lambda limit: claimed.append(limit) or [_album(4)])
        backlog = s.Backlog([])
        added, removed = s._refresh_backlog_once(backlog, {}, set(), [])
        assert backlog.snapshot_ids() == {4}, (
            "the refresher merged albums this worker never claimed; with two "
            "stacks that means both work the whole queue and the one without "
            "the lease decides the album's fate")
        assert added == 1 and removed == 0
        assert claimed, "the refresher did not claim at all"

    def test_claimed_albums_are_tracked_for_the_heartbeat(self, s, monkeypatch):
        # A claim nobody renews expires under the album mid-download, and the
        # next stack picks it up while this one is still working it.
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        monkeypatch.setattr(s, "get_records", lambda raise_on_error=False: [_album(4)])
        monkeypatch.setattr(s, "claim_records", lambda limit: [_album(4)])
        s.claims.reset()
        s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        assert 4 in s.claims.held()

    def test_asks_for_free_capacity_not_the_whole_ceiling(self, s, monkeypatch):
        # Over-claiming starves the OTHER stack: surplus albums are leased to a
        # worker that cannot begin them, so the one that could sits idle until
        # the leases lapse. Same rule as cli._claim_limit.
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        monkeypatch.setattr(s, "get_records", lambda raise_on_error=False: [])
        asked = []
        monkeypatch.setattr(s, "claim_records", lambda limit: asked.append(limit) or [])
        monkeypatch.setattr(s, "_claim_limit", lambda: 7)
        s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        assert asked == [7]

    def test_eviction_still_uses_the_full_wanted_list(self, s, monkeypatch):
        # The read-only half stays on GET /wanted: an album that left the queue
        # -- because ANY stack un-wanted it, or the operator did -- must still be
        # dropped from this stack's backlog, and a claim response can never say
        # so because it only ever contains this worker's NEW albums.
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        monkeypatch.setattr(s, "get_records", lambda raise_on_error=False: [_album(1)])
        monkeypatch.setattr(s, "claim_records", lambda limit: [])
        backlog = s.Backlog([_album(1), _album(2)])
        added, removed = s._refresh_backlog_once(backlog, {}, set(), [])
        assert added == 0 and removed == 1
        assert backlog.snapshot_ids() == {1}

    def test_a_claim_failure_leaves_the_backlog_intact(self, s, monkeypatch):
        # Same rule the fetch already follows: a Seekr blip must not evict the
        # pending backlog. A claim that raises is caught by _backlog_refresher
        # and retried next interval.
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a: None)
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [_album(1), _album(2)])

        def _boom(limit):
            raise RuntimeError("seekr down")

        monkeypatch.setattr(s, "claim_records", _boom)
        backlog = s.Backlog([_album(1), _album(2)])
        try:
            s._refresh_backlog_once(backlog, {}, set(), [])
        except RuntimeError:
            pass
        assert backlog.snapshot_ids() == {1, 2}
