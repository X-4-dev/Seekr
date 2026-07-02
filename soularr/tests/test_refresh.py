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
# _refresh_backlog_once
# --------------------------------------------------------------------------- #
class TestRefreshBacklogOnce:
    def test_appends_only_genuinely_new_eligible(self, s, monkeypatch):
        # filter_list mocked to identity (denylist/blacklist applied for real
        # elsewhere) so we exercise the dedup-against-everything logic.
        monkeypatch.setattr(s, "filter_list", lambda albums, in_flight_ids=None: albums or None)
        # wanted = ids 1..6 (the refresher fetches via get_records so a Seekr
        # failure raises instead of masquerading as an empty wanted list)
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [_album(i) for i in range(1, 7)])
        backlog = s.Backlog([_album(1), _album(2)])   # pending
        grab_list = {3: {"x": 1}}                      # admitted / in flight
        no_match_ids = {4}                             # accounted: given up
        failed_grab = [{"id": 5}]                      # accounted: download-failed
        added, removed = s._refresh_backlog_once(backlog, grab_list, no_match_ids, failed_grab)
        assert added == 1 and removed == 0
        assert backlog.snapshot_ids() == {1, 2, 6}     # only id 6 was genuinely new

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
        monkeypatch.setattr(s, "_backlog_refresher",
                            lambda *a: started.append(a))   # runs in the thread, returns fast
        monkeypatch.setattr(s, "monitor_downloads_windowed", lambda *a, **k: 0)
        monkeypatch.setattr(s, "deduplicate_failed_grab", lambda f: f)
        monkeypatch.setattr(s, "log_failures", lambda fs, fg: None)
        s.grab_most_wanted_windowed([_album(1)], None, continuous=True)
        assert len(started) == 1   # refresher thread was started (and joined cleanly)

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
