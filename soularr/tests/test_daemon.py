"""Tests for Phase 3 daemon mode: signal handling, slskd health-wait, the cyclic
loop, graceful shutdown, and the cli dispatch / lock-for-lifetime behaviour."""
import configparser
import signal
import sys
import threading
import time
from unittest.mock import MagicMock

import pytest


class _FakeEvent:
    """A shutdown_event stand-in whose wait() returns immediately (no real sleep)."""
    def __init__(self):
        self._set = False

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def clear(self):
        self._set = False

    def wait(self, timeout=None):
        return self._set


# --------------------------------------------------------------------------- #
# _interruptible_sleep
# --------------------------------------------------------------------------- #
class TestInterruptibleSleep:
    # Timed, because the failure these guard against is a 5s wait, and an
    # untimed test sits through it and passes. (The suite stubs time.sleep, but
    # this waits on an Event, which it does not.)
    @staticmethod
    def _elapsed(fn):
        started = time.monotonic()
        fn()
        return time.monotonic() - started

    def test_returns_immediately_when_set(self, s):
        ev = threading.Event()
        ev.set()
        assert self._elapsed(lambda: s._interruptible_sleep(5, ev)) < 1

    def test_zero_seconds_is_noop(self, s):
        assert self._elapsed(
            lambda: s._interruptible_sleep(0, threading.Event())) < 1

    def test_wakes_on_wake_event(self, s):
        # Seekr Phase 2: the daemon's idle wait also collapses on the run-now
        # wake_event (set by SIGUSR1 or a "run" control command), not only shutdown.
        ev = threading.Event()  # shutdown NOT set
        s.wake_event.set()
        assert self._elapsed(lambda: s._interruptible_sleep(5, ev)) < 1

    def test_blocks_on_wake_event_without_per_second_polling(self, s, monkeypatch):
        # The idle wait must not spin: it blocks on wake_event (which a run-now
        # sets) with a long timeout, rather than re-polling every <=1s just to
        # observe wake_event. A run-now still wakes it instantly because setting
        # wake_event releases the wait; the long timeout only caps the idle churn.
        ev = threading.Event()  # shutdown NOT set
        seen = []

        def spy(timeout=None):
            seen.append(timeout)
            ev.set()  # break the loop after the first (real) wait
            return True
        monkeypatch.setattr(s.wake_event, "wait", spy)
        s._interruptible_sleep(300, ev)
        assert seen, "idle wait should block on wake_event"
        assert seen[0] > 1.0, f"expected a long wait slice, got {seen[0]} (per-second poll)"


# --------------------------------------------------------------------------- #
# _install_signal_handlers
# --------------------------------------------------------------------------- #
class TestInstallSignalHandlers:
    def test_registers_handlers_that_set_event(self, s, monkeypatch):
        captured = {}
        monkeypatch.setattr(signal, "signal", lambda sig, handler: captured.__setitem__(sig, handler))
        s.shutdown_event.clear()
        s._install_signal_handlers()
        assert signal.SIGTERM in captured and signal.SIGINT in captured
        captured[signal.SIGTERM](signal.SIGTERM, None)
        assert s.shutdown_event.is_set()

    def test_registration_failure_is_swallowed(self, s, monkeypatch):
        # signal.signal raises off the main thread; must not be fatal.
        def boom(sig, handler):
            raise ValueError("not main thread")
        monkeypatch.setattr(signal, "signal", boom)
        s._install_signal_handlers()  # no exception

    def test_shutdown_handler_also_wakes_idle_sleepers(self, s, monkeypatch):
        # _interruptible_sleep blocks on wake_event (not shutdown_event) to avoid
        # per-second polling, so the shutdown handler must ALSO set wake_event —
        # otherwise a stop signal wouldn't release a daemon thread parked in the
        # idle wait until its long timeout elapsed.
        captured = {}
        monkeypatch.setattr(signal, "signal", lambda sig, handler: captured.__setitem__(sig, handler))
        s.shutdown_event.clear()
        s.wake_event.clear()
        s._install_signal_handlers()
        captured[signal.SIGTERM](signal.SIGTERM, None)
        assert s.shutdown_event.is_set()
        assert s.wake_event.is_set()

    @pytest.mark.skipif(not hasattr(signal, "SIGUSR1"),
                        reason="SIGUSR1 is POSIX-only (daemon runs in a Linux container)")
    def test_sigusr1_handler_sets_wake_event(self, s, monkeypatch):
        # Seekr Phase 2: SIGUSR1 = "run now"; its handler sets wake_event so the
        # idle poll sleep collapses and a cycle starts promptly.
        captured = {}
        monkeypatch.setattr(signal, "signal", lambda sig, handler: captured.__setitem__(sig, handler))
        s.wake_event.clear()
        s._install_signal_handlers()
        assert signal.SIGUSR1 in captured
        captured[signal.SIGUSR1](signal.SIGUSR1, None)
        assert s.wake_event.is_set()


# --------------------------------------------------------------------------- #
# wait_for_slskd_healthy
# --------------------------------------------------------------------------- #
class TestWaitForSlskdHealthy:
    def test_retries_then_succeeds(self, s, monkeypatch):
        monkeypatch.setattr(s, "shutdown_event", _FakeEvent())
        slskd = MagicMock()
        calls = {"n": 0}

        def state():
            calls["n"] += 1
            if calls["n"] < 3:
                raise Exception("not up yet")
            return {"ready": True}

        slskd.application.state.side_effect = state
        monkeypatch.setattr(s, "slskd", slskd)
        assert s.wait_for_slskd_healthy(0) is True  # 0 = wait forever
        assert calls["n"] == 3

    def test_falls_back_to_searches_on_attributeerror(self, s, monkeypatch):
        monkeypatch.setattr(s, "shutdown_event", _FakeEvent())
        slskd = MagicMock()
        slskd.application.state.side_effect = AttributeError("no state on old lib")
        slskd.searches.get_all.return_value = []
        monkeypatch.setattr(s, "slskd", slskd)
        assert s.wait_for_slskd_healthy(0) is True
        slskd.searches.get_all.assert_called_once()

    def test_respects_timeout(self, s, monkeypatch):
        monkeypatch.setattr(s, "shutdown_event", _FakeEvent())
        slskd = MagicMock()
        slskd.application.state.side_effect = Exception("down")
        monkeypatch.setattr(s, "slskd", slskd)
        # start=0, elapsed after attempt1=0 (<50), elapsed after attempt2=100 (>=50).
        times = iter([0, 0, 100])
        monkeypatch.setattr(s.time, "time", lambda: next(times, 1000))
        assert s.wait_for_slskd_healthy(50) is False

    def test_aborts_when_shutdown_requested(self, s, monkeypatch):
        fe = _FakeEvent()
        fe.set()
        monkeypatch.setattr(s, "shutdown_event", fe)
        assert s.wait_for_slskd_healthy(0) is False


# --------------------------------------------------------------------------- #
# run_daemon
# --------------------------------------------------------------------------- #
class TestRunDaemon:
    @pytest.fixture
    def _daemon_deps(self, s, monkeypatch):
        """Patch out all the daemon's collaborators with sane no-ops."""
        monkeypatch.setattr(s, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        monkeypatch.setattr(s, "stats_start_run", lambda: None)
        monkeypatch.setattr(s, "save_folder_cache", lambda *a, **k: None)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        # Phase 4.3: silence status reporting by default so these cycle/flush tests
        # aren't perturbed by status writes (which call time.time and shell out to
        # git for the version). The dedicated status test overrides this.
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        monkeypatch.setattr(s, "_resolve_version", lambda: "test")
        # Hot-reload is checked at each cycle top; stub it out so the cycle tests
        # aren't perturbed (the dedicated reload test overrides this).
        monkeypatch.setattr(s, "maybe_reload_config", lambda: False)
        s.shutdown_event.clear()

    def test_runs_cycles_until_shutdown(self, s, monkeypatch, _daemon_deps):
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [{"id": 1}])
        finishes = []
        monkeypatch.setattr(s, "stats_finish_run",
                            lambda exit_status="ok": finishes.append(exit_status))
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: None)
        cycles = {"n": 0}

        def fake_cycle(wanted, in_flight):
            cycles["n"] += 1
            if cycles["n"] >= 3:
                s.shutdown_event.set()  # request shutdown during the 3rd cycle
            return 0

        monkeypatch.setattr(s, "run_grab_cycle", fake_cycle)
        s.run_daemon()
        assert cycles["n"] == 3
        # The cycle that observed the shutdown is finalized as "shutdown".
        assert finishes == ["ok", "ok", "shutdown"]

    def test_reloads_config_each_cycle(self, s, monkeypatch, _daemon_deps):
        # The discrete daemon loop must check for config.ini edits once per cycle so
        # a long-lived daemon honours edits without a restart.
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [{"id": 1}])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: None)
        reloads = {"n": 0}
        monkeypatch.setattr(s, "maybe_reload_config",
                            lambda: reloads.__setitem__("n", reloads["n"] + 1))
        cycles = {"n": 0}

        def fake_cycle(wanted, in_flight):
            cycles["n"] += 1
            if cycles["n"] >= 3:
                s.shutdown_event.set()
            return 0

        monkeypatch.setattr(s, "run_grab_cycle", fake_cycle)
        s.run_daemon()
        assert reloads["n"] == cycles["n"] == 3  # one reload check per cycle

    def test_idle_cycle_skips_run_and_sleeps(self, s, monkeypatch, _daemon_deps):
        # Nothing wanted and nothing in flight: no stats run, just sleep + recheck.
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        started = []
        monkeypatch.setattr(s, "stats_start_run", lambda: started.append(1))
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        sleeps = {"n": 0}

        def fake_sleep(sec, ev):
            sleeps["n"] += 1
            s.shutdown_event.set()  # exit after one idle cycle

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert started == []      # no run started with nothing to do
        assert sleeps["n"] == 1

    def test_recovery_opens_stats_run_before_recovering(self, s, monkeypatch, _daemon_deps):
        # Startup recovery records terminal outcomes via stats_record_grab, which
        # drops records while no run is open — the cycle must open the run BEFORE
        # recover_pending_imports, and close a recovery-only run when nothing else
        # is wanted afterwards.
        monkeypatch.setattr(s, "reconcile_in_flight",
                            lambda loaded: {"9": {"import_state": "importing"}})
        order = []
        monkeypatch.setattr(s, "stats_start_run", lambda: order.append("start"))
        monkeypatch.setattr(s, "stats_finish_run",
                            lambda exit_status="ok": order.append(f"finish:{exit_status}"))

        def fake_recover(loaded):
            order.append("recover")
            return {}  # everything recovered — nothing left in flight

        monkeypatch.setattr(s, "recover_pending_imports", fake_recover)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])

        def fake_sleep(sec, ev):
            s.shutdown_event.set()  # exit after one cycle

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert order[:2] == ["start", "recover"]
        assert "finish:ok" in order  # the recovery-only run is closed, not orphaned

    def test_does_not_enter_the_cycle_loop_while_slskd_is_unhealthy(
            self, s, monkeypatch, _daemon_deps):
        # The health check is a PRECONDITION, not just a report: _run_continuous
        # has no gate of its own, and a discrete cycle against a dead slskd fails
        # every search. Retrying must not mean running anything meanwhile.
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        ran = []
        monkeypatch.setattr(s, "collect_wanted_records", lambda: ran.append(1) or [])
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert ran == []

    def test_the_retry_sleeps_the_health_check_cadence(
            self, s, monkeypatch, _daemon_deps):
        """F-18 (config drive 2026-09-28): the retry slept daemon_poll_interval,
        so a slskd back 8s into a 300s sleep was noticed 284s late."""
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        monkeypatch.setattr(s, "daemon_poll_interval", 300)
        monkeypatch.setattr(s, "slskd_health_interval", 15)
        slept = []

        def sleep(sec, ev):
            slept.append(sec)
            if len(slept) == 2:
                s.shutdown_event.set()

        monkeypatch.setattr(s, "_interruptible_sleep", sleep)
        s.run_daemon()
        assert slept == [15, 15]

    def test_retries_instead_of_exiting_when_slskd_is_not_up_yet(
            self, s, monkeypatch, _daemon_deps):
        # The bug: an slskd that is down AT STARTUP exited the process, which took
        # the whole container down (run.sh execs the daemon as PID 1) and put it in
        # a restart loop -- killing the API sidecar Seekr polls and leaving no
        # container to `docker exec import-missing` into. The mid-run path already
        # rides this out; startup must too.
        attempts = {"n": 0}
        reached_cycles = []

        def healthy_on_third(_t):
            attempts["n"] += 1
            return attempts["n"] >= 3

        def collect():
            reached_cycles.append(attempts["n"])
            s.shutdown_event.set()
            return []

        monkeypatch.setattr(s, "wait_for_slskd_healthy", healthy_on_third)
        monkeypatch.setattr(s, "collect_wanted_records", collect)
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: None)
        s.run_daemon()
        assert reached_cycles, "the daemon gave up instead of waiting for slskd"
        # Two startup waits that failed, a third that succeeded, then the cycle
        # loop's own gate re-probing at the top of cycle 1.
        assert reached_cycles[0] == 4

    def test_the_retry_publishes_the_slskd_unavailable_status(
            self, s, monkeypatch, _daemon_deps):
        # Seekr's /downloader/status proxy renders this payload. While the daemon
        # was exiting instead, Seekr saw a dead socket and could only say
        # "unreachable" -- the operator could not tell a downed slskd from a
        # downed Soularr.
        attempts = {"n": 0}

        def healthy_on_second(_t):
            attempts["n"] += 1
            return attempts["n"] >= 2

        monkeypatch.setattr(s, "wait_for_slskd_healthy", healthy_on_second)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set()
                            if attempts["n"] >= 2 else None)
        published = []
        monkeypatch.setattr(s, "update_status", lambda **k: published.append(k))
        s.run_daemon()
        waiting = [p for p in published
                   if p.get("last_cycle_outcome") == "slskd_unavailable"]
        assert waiting, "the retry must publish a renderable status"
        assert waiting[0]["state"] == "idle"
        assert waiting[0]["slskd_healthy"] is False

    def test_the_retry_is_never_a_tight_loop(self, s, monkeypatch, _daemon_deps):
        # With health checks off (health_check_interval = 0) there is no
        # cadence to borrow, so the retry idles a full poll interval rather than
        # probing continuously. (With it on, see the test above: F-18.)
        s.daemon_poll_interval = 300
        monkeypatch.setattr(s, "slskd_health_interval", 0)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        slept = []

        def fake_sleep(sec, ev):
            slept.append(sec)
            s.shutdown_event.set()

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert slept == [300]

    def test_the_retry_consumes_a_run_now_wake_before_sleeping(
            self, s, monkeypatch, _daemon_deps):
        # _interruptible_sleep returns INSTANTLY while wake_event is set, so a
        # run-now (SIGUSR1, or the shutdown handler's own wake) arriving during the
        # health wait would make every later retry sleep a no-op — probing slskd
        # continuously instead of once per poll interval, for as long as it stays
        # down. The cycle loop clears the wake each iteration for exactly this
        # reason; the startup retry has the same idle sleep and needs the same
        # guard. run_daemon's clear at entry does not cover it: the wake arrives
        # after that.
        def unhealthy_and_woken(_t):
            s.wake_event.set()  # a run-now lands while we are waiting
            return False

        monkeypatch.setattr(s, "wait_for_slskd_healthy", unhealthy_and_woken)
        wake_state_at_sleep = []

        def fake_sleep(sec, ev):
            wake_state_at_sleep.append(s.wake_event.is_set())
            s.shutdown_event.set()

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert wake_state_at_sleep == [False], (
            "a pending run-now wake would make the retry sleep return instantly"
        )

    def test_the_retry_picks_up_config_edits_while_waiting(
            self, s, monkeypatch, _daemon_deps):
        # An unreachable slskd is very often a CONFIG problem (a wrong host_url, an
        # unresolvable hostname), and the fix for it is a config edit. While the
        # daemon exited and the container restart-looped, every restart re-read
        # config.ini and rebuilt the slskd client, so such an edit took effect
        # within a minute. Sitting in the retry loop instead must not lose that.
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        reloaded, rebuilt = [], []
        monkeypatch.setattr(s, "maybe_reload_config",
                            lambda: reloaded.append(1) or True)
        monkeypatch.setattr(s, "initialize_api_clients", lambda: rebuilt.append(1))
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert reloaded == [1]
        # maybe_reload_config explicitly does NOT rebuild the slskd client (its
        # host/api_key/url_base are baked in at startup by initialize_api_clients),
        # so reloading alone would re-read the very key that is wrong and keep
        # using the old client. Rebuilding is what makes the edit take effect.
        assert rebuilt == [1]

    def test_the_retry_only_rebuilds_the_client_when_config_actually_changed(
            self, s, monkeypatch, _daemon_deps):
        # The common case is slskd genuinely being down with a correct config.
        # Re-configuring the client on every retry would be pointless churn.
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        monkeypatch.setattr(s, "maybe_reload_config", lambda: False)
        rebuilt = []
        monkeypatch.setattr(s, "initialize_api_clients", lambda: rebuilt.append(1))
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert rebuilt == []

    def test_shutdown_during_the_retry_sleep_stops_the_daemon(
            self, s, monkeypatch, _daemon_deps):
        # The retry is unbounded, so the ONLY way out other than slskd coming back
        # is a stop signal. If the sleep's shutdown were not honoured the container
        # could never be stopped cleanly.
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        assert s.run_daemon() is True

    def test_cycle_exception_does_not_kill_daemon(self, s, monkeypatch, _daemon_deps):
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [{"id": 1}])
        finishes = []
        monkeypatch.setattr(s, "stats_finish_run",
                            lambda exit_status="ok": finishes.append(exit_status))
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        calls = {"n": 0}

        def boom(wanted, in_flight):
            calls["n"] += 1
            raise RuntimeError("transient slskd failure")

        monkeypatch.setattr(s, "run_grab_cycle", boom)
        s.run_daemon()  # must not raise
        assert calls["n"] == 1
        assert finishes == ["fatal"]  # cycle recorded fatal, daemon survived

    def test_periodic_cache_flush(self, s, monkeypatch, _daemon_deps):
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        flushes = []
        monkeypatch.setattr(s, "save_folder_cache",
                            lambda p, c, max_folders=5000: flushes.append(1) or True)
        # Mark the cache changed: an unchanged cache (rightly) skips the write,
        # and this test is about the flush timer firing.
        s.folder_cache_dirty = True
        s.cache_flush_interval = 100
        # last_flush = time() = 0; now = time() = 200 (> 100) -> flush.
        times = iter([0, 200])
        monkeypatch.setattr(s.time, "time", lambda: next(times, 1000))
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert flushes == [1]

    def test_the_maintenance_tick_services_the_reaper(
            self, s, monkeypatch, _daemon_deps):
        # The reaper's own interval gate decides whether a pass is due; the
        # daemon's job is only to give it a heartbeat to decide on.
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        serviced = []
        monkeypatch.setattr(s.reaper, "service",
                            lambda gl=None, now=None: serviced.append(gl))
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        # None, not this cycle's opening snapshot: the pass runs on a worker
        # thread later and must read the journal itself, or its claimed-folder
        # exclusion would not know about albums admitted since.
        assert serviced == [None]

    def test_a_raising_reaper_does_not_kill_the_daemon(
            self, s, monkeypatch, _daemon_deps):
        # Maintenance must never be able to stop the download pipeline.
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)

        def boom(gl=None, now=None):
            raise RuntimeError("reaper exploded")

        monkeypatch.setattr(s.reaper, "service", boom)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        assert s.run_daemon() is True

    def test_the_maintenance_tick_services_the_offloader(
            self, s, monkeypatch, _daemon_deps):
        # Overflow offload: like the reaper, the offloader's own gate decides
        # whether a pass is due; the daemon only gives it a heartbeat.
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        serviced = []
        monkeypatch.setattr(s.offload, "service",
                            lambda now=None: serviced.append(1))
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert serviced == [1]

    def test_a_raising_offloader_does_not_kill_the_daemon(
            self, s, monkeypatch, _daemon_deps):
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)

        def boom(now=None):
            raise RuntimeError("offload exploded")

        monkeypatch.setattr(s.offload, "service", boom)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        assert s.run_daemon() is True

    def test_maintain_folder_cache_prunes_caps_and_flushes(self, s, monkeypatch):
        # Phase 4.5: the periodic maintenance prunes TTL-expired entries, caps, and
        # flushes a snapshot to disk under the folder_cache_lock.
        import time as _t
        s.folder_cache_ttl_hours = 24
        s.folder_cache_max_folders = 5000
        now = _t.time()
        s.folder_cache = {"u": {
            "stale": {"files": [], "cached_at": now - 48 * 3600},
            "fresh": {"files": [], "cached_at": now},
        }}
        saved = {}
        monkeypatch.setattr(s, "save_folder_cache",
                            lambda p, c, max_folders=5000: saved.update(cache=c) or True)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        s._maintain_folder_cache()
        # In-memory cache was pruned in place.
        assert "stale" not in s.folder_cache["u"]
        assert "fresh" in s.folder_cache["u"]
        # The flushed snapshot reflects the pruned cache and is an independent copy.
        assert "stale" not in saved["cache"].get("u", {})
        assert "fresh" in saved["cache"]["u"]
        assert saved["cache"] is not s.folder_cache

    def test_maintain_skips_flush_when_cache_unchanged(self, s, monkeypatch):
        # Serializing the full cache costs tens of CPU-seconds at large caps, so an
        # idle wake (nothing fetched since the last flush, nothing pruned) must not
        # rewrite an identical file every cache_flush_interval.
        import time as _t
        s.folder_cache_ttl_hours = 24
        s.folder_cache_max_folders = 5000
        s.folder_cache = {"u": {"fresh": {"files": [], "cached_at": _t.time()}}}
        s.folder_cache_dirty = False
        saves = []
        monkeypatch.setattr(s, "save_folder_cache",
                            lambda p, c, max_folders=5000: saves.append(1) or True)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        s._maintain_folder_cache()
        assert saves == []

    def test_maintain_flushes_when_dirty_and_clears_flag(self, s, monkeypatch):
        import time as _t
        s.folder_cache_ttl_hours = 24
        s.folder_cache_max_folders = 5000
        s.folder_cache = {"u": {"fresh": {"files": [], "cached_at": _t.time()}}}
        s.folder_cache_dirty = True   # a listing was fetched since the last flush
        saves = []
        monkeypatch.setattr(s, "save_folder_cache",
                            lambda p, c, max_folders=5000: saves.append(1) or True)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        s._maintain_folder_cache()
        assert saves == [1]
        assert s.folder_cache_dirty is False

    def test_maintain_flushes_when_prune_removed_despite_clean_flag(self, s, monkeypatch):
        # A TTL prune changes the cache even with no new fetches; the shrunken
        # cache must reach disk so a restart doesn't resurrect expired entries.
        import time as _t
        s.folder_cache_ttl_hours = 24
        s.folder_cache_max_folders = 5000
        s.folder_cache = {"u": {"stale": {"files": [], "cached_at": _t.time() - 48 * 3600}}}
        s.folder_cache_dirty = False
        saves = []
        monkeypatch.setattr(s, "save_folder_cache",
                            lambda p, c, max_folders=5000: saves.append(1) or True)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        s._maintain_folder_cache()
        assert saves == [1]

    def test_maintain_remarks_dirty_when_flush_fails(self, s, monkeypatch):
        # A failed write must not count as persisted: the next wake retries it.
        import time as _t
        s.folder_cache_ttl_hours = 24
        s.folder_cache_max_folders = 5000
        s.folder_cache = {"u": {"fresh": {"files": [], "cached_at": _t.time()}}}
        s.folder_cache_dirty = True
        monkeypatch.setattr(s, "save_folder_cache", lambda p, c, max_folders=5000: False)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        s._maintain_folder_cache()
        assert s.folder_cache_dirty is True

    def test_writes_status_transitions(self, s, monkeypatch, _daemon_deps):
        # Phase 4.3: the daemon reports its lifecycle via update_status. Override the
        # fixture's no-op stub with a recorder of the state= argument.
        states = []
        monkeypatch.setattr(
            s, "update_status",
            lambda **k: states.append(k["state"]) if "state" in k else None,
        )
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert states[0] == "starting"     # before the health wait
        assert "running" in states         # healthy + cycle start
        assert "idle" in states            # nothing wanted / in flight
        assert states[-1] == "draining"    # on shutdown

    def test_clears_status_enabled_on_exit(self, s, monkeypatch, _daemon_deps):
        # Phase 4.3: run_daemon turns _status_enabled on for the process; it must
        # turn it back off on exit so a later in-process caller (e.g. the windowed
        # monitor in a subsequent run-once invocation) doesn't keep emitting status
        # against a daemon that has already stopped.
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert s._status_enabled is False

    def test_clears_status_enabled_when_stopped_while_slskd_is_unhealthy(
            self, s, monkeypatch, _daemon_deps):
        # The daemon no longer exits on an unhealthy slskd, but it still leaves via
        # this path when told to stop while retrying — and must clear the flag.
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert s._status_enabled is False

    def test_applies_pause_control_at_loop_top(self, s, monkeypatch, _daemon_deps):
        # Seekr Phase 2: a pause command queued in control.json is applied at the top
        # of the cycle and reflected as state="paused".
        s.write_control(s.control_file_path, "pause", nonce=1)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        states = []
        monkeypatch.setattr(s, "update_status",
                            lambda **k: states.append(k["state"]) if "state" in k else None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert s.pause_event.is_set()
        assert "paused" in states

    def test_paused_cycle_skips_new_wanted_but_monitors_inflight(self, s, monkeypatch, _daemon_deps):
        # Pause suspends admission of NEW albums on the batch path too: a paused
        # cycle never fetches the wanted list (the batch path has no per-poll pause
        # gate, so fetching would admit everything), yet still hands the in-flight
        # downloads to the cycle so they are monitored to completion.
        s.write_control(s.control_file_path, "pause", nonce=1)
        fetched = []
        monkeypatch.setattr(s, "collect_wanted_records",
                            lambda: fetched.append(1) or [{"id": 1}])
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {7: {"title": "T"}})
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        calls = []

        def fake_cycle(wanted, in_flight):
            calls.append((list(wanted), dict(in_flight)))
            return 0

        monkeypatch.setattr(s, "run_grab_cycle", fake_cycle)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()
        assert fetched == []  # wanted list never fetched while paused
        assert calls == [([], {7: {"title": "T"}})]  # in-flight still monitored

    def test_corrupt_control_does_not_kill_daemon(self, s, monkeypatch, _daemon_deps):
        # A half-written/corrupt control.json must be ignored, not crash the loop.
        with open(s.control_file_path, "w") as f:
            f.write("{ not json")
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())
        s.run_daemon()  # must not raise
        assert not s.pause_event.is_set()

    def test_consumes_wake_event_each_cycle(self, s, monkeypatch, _daemon_deps):
        # A run-now wake is consumed at the loop top so it doesn't pre-collapse the
        # NEXT idle sleep into a tight loop.
        s.wake_event.set()
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        observed = {}

        def fake_sleep(sec, ev):
            observed["wake_set_at_sleep"] = s.wake_event.is_set()
            s.shutdown_event.set()

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert observed["wake_set_at_sleep"] is False  # cleared before the sleep


# --------------------------------------------------------------------------- #
# windowed monitor honours the process-wide shutdown_event
# --------------------------------------------------------------------------- #
class TestWindowedGlobalShutdown:
    def test_global_event_stops_admission(self, s, monkeypatch):
        from collections import deque
        s.max_active_albums = 2
        s.shutdown_event.set()  # process-wide shutdown, no explicit param
        refilled = []
        monkeypatch.setattr(s, "_refill", lambda *a, **k: refilled.append(1) or 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refilled == []  # admission skipped via the global event

    def test_window_is_reresolved_each_poll(self, s, monkeypatch):
        # The window (ceiling/target) is resolved at the top of every poll, not once
        # before the loop, so a daemon config reload that changes the window sizes
        # takes effect on the running continuous stream rather than only on restart.
        from collections import deque
        calls = {"n": 0}

        def fake_resolve():
            calls["n"] += 1
            if calls["n"] >= 2:
                s.shutdown_event.set()  # break the loop after a couple of polls
            return (2, 2)

        monkeypatch.setattr(s, "_resolve_window", fake_resolve)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        s.monitor_downloads_windowed({}, deque(), [], [], set(), {}, continuous=True)
        assert calls["n"] >= 2  # consulted on more than one poll

    def test_shutdown_persists_grab_list(self, s, monkeypatch):
        # On shutdown the windowed monitor must write the current in-flight grab_list
        # to disk before breaking: _poll_cycle only saves when it deletes an album, so
        # in-place state mutated this cycle (e.g. a requeued file's new transfer id)
        # would otherwise never reach disk and reconcile could drop the album.
        from collections import deque
        s.max_active_albums = 2
        s.shutdown_event.set()
        saved = []
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        # No import threads spawned, so _remove_completed_downloads early-returns
        # without touching slskd; no need to patch it.
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (True, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: saved.append(dict(g)))
        grab_list = {7: {"title": "T", "artist": "A", "files": []}}
        s.monitor_downloads_windowed(
            grab_list, deque(), [], [], set(), {}
        )
        # The last save reflects the surviving in-flight album, not an empty dict.
        assert saved and saved[-1] == {7: {"title": "T", "artist": "A", "files": []}}


# --------------------------------------------------------------------------- #
# windowed monitor honours the Phase 2 pause primitive
# --------------------------------------------------------------------------- #
class TestWindowedPause:
    def test_pause_skips_admission_but_polls_inflight(self, s, monkeypatch):
        # While paused the windowed driver admits NO new albums (no _refill) yet keeps
        # polling in-flight downloads to completion — mirroring shutdown's
        # "stop admitting, let transfers finish" — and the discrete cycle still exits
        # (a non-empty backlog must not wedge it open while paused).
        from collections import deque
        s.max_active_albums = 2
        s.pause_event.set()
        refilled = []
        monkeypatch.setattr(s, "_refill", lambda *a, **k: refilled.append(1) or 0)
        polls = {"n": 0}

        def fake_poll(g, fg, it, lock):
            polls["n"] += 1
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refilled == []      # admission skipped while paused
        assert polls["n"] >= 1     # in-flight still polled before exit

    def test_pause_via_control_file_in_daemon_context(self, s, monkeypatch):
        # End-to-end through the control file: in daemon context (_status_enabled),
        # the windowed monitor reads control.json each poll and pauses admission.
        from collections import deque
        s.max_active_albums = 2
        s._status_enabled = True
        s.write_control(s.control_file_path, "pause", nonce=1)
        refilled = []
        monkeypatch.setattr(s, "_refill", lambda *a, **k: refilled.append(1) or 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert s.pause_event.is_set()  # control file applied by the monitor
        assert refilled == []          # admission skipped

    def test_not_paused_still_admits(self, s, monkeypatch):
        # Sanity: with pause clear the windowed driver admits normally (guards against
        # the pause gate accidentally blocking the happy path).
        from collections import deque
        s.max_active_albums = 2
        s.pause_event.clear()
        refilled = []

        def fake_refill(batch, *a, **k):
            refilled.append(len(batch))
            s.shutdown_event.set()  # stop after one admit
            return 0

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refilled and refilled[0] >= 1  # admitted while not paused


# --------------------------------------------------------------------------- #
# bounded import drain on graceful shutdown
# --------------------------------------------------------------------------- #
class TestBoundedDrain:
    def test_join_honours_timeout_deadline(self, s, monkeypatch):
        # A wedged import must not pin shutdown past shutdown_drain_seconds: once the
        # deadline elapses, _join_import_threads stops waiting and leaves the rest.
        from soularr import monitor
        joined = []

        class _StuckThread:
            def join(self, timeout=None):
                joined.append(timeout)

        # time advances past the 5s deadline between the two threads' joins.
        times = iter([1000, 1000, 1007])
        monkeypatch.setattr(s.time, "time", lambda: next(times, 9999))
        threads = [_StuckThread(), _StuckThread()]
        monitor._join_import_threads(threads, timeout=5)
        # First thread joined with a positive remaining timeout; the second is
        # abandoned (deadline already elapsed), so only one join happened.
        assert len(joined) == 1 and joined[0] > 0

    def test_join_without_timeout_waits_for_all(self, s):
        from soularr import monitor
        joined = []

        class _QuickThread:
            def join(self, timeout=None):
                joined.append(timeout)

        threads = [_QuickThread(), _QuickThread()]
        monitor._join_import_threads(threads, timeout=None)
        assert joined == [None, None]  # every import waited for unbounded


# --------------------------------------------------------------------------- #
# cli.main daemon dispatch + lock-for-lifetime
# --------------------------------------------------------------------------- #
class TestMainDaemonDispatch:
    def _patch_setup(self, s, monkeypatch, tmp_path, lock):
        def fake_setup(args):
            s.lock_file_path = str(lock)
            s.folder_cache_path = str(tmp_path / "fc.json")
        monkeypatch.setattr(s, "setup_file_paths", fake_setup)
        monkeypatch.setattr(s, "load_and_validate_config", lambda: configparser.ConfigParser())
        monkeypatch.setattr(s, "setup_logging", lambda cfg: None)
        monkeypatch.setattr(s, "load_settings", lambda cfg: None)
        monkeypatch.setattr(s, "initialize_runtime_state", lambda cfg: None)
        monkeypatch.setattr(s, "initialize_api_clients", lambda: None)
        monkeypatch.setattr(s, "save_folder_cache", lambda p, c, max_folders=5000: None)

    def test_daemon_flag_dispatches_to_run_daemon(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["soularr.py", "--daemon"])
        monkeypatch.delenv("DAEMON_MODE", raising=False)
        monkeypatch.setattr(s, "is_docker", lambda: False)
        self._patch_setup(s, monkeypatch, tmp_path, tmp_path / ".lock")
        ran = []
        monkeypatch.setattr(s, "run_daemon", lambda: ran.append(1) or True)
        once = []
        monkeypatch.setattr(s, "collect_wanted_records", lambda: once.append(1) or [])
        s.main()
        assert ran == [1]   # daemon path taken
        assert once == []   # run-once path not taken

    def test_daemon_mode_env_dispatches_to_run_daemon(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.setenv("DAEMON_MODE", "true")
        monkeypatch.setattr(s, "is_docker", lambda: False)
        self._patch_setup(s, monkeypatch, tmp_path, tmp_path / ".lock")
        ran = []
        monkeypatch.setattr(s, "run_daemon", lambda: ran.append(1) or True)
        s.main()
        assert ran == [1]

    def test_daemon_acquires_lock_even_under_docker(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["soularr.py", "--daemon"])
        monkeypatch.delenv("DAEMON_MODE", raising=False)
        monkeypatch.setattr(s, "is_docker", lambda: True)  # container
        self._patch_setup(s, monkeypatch, tmp_path, tmp_path / ".lock")
        acquired = []
        monkeypatch.setattr(s, "acquire_lock_file", lambda: acquired.append(1) or True)
        monkeypatch.setattr(s, "run_daemon", lambda: True)
        s.main()
        # Run-once under Docker skips the lock; the daemon must still acquire it.
        assert acquired == [1]

    def test_run_once_under_docker_still_skips_lock(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["soularr.py"])
        monkeypatch.delenv("DAEMON_MODE", raising=False)
        monkeypatch.setattr(s, "is_docker", lambda: True)
        self._patch_setup(s, monkeypatch, tmp_path, tmp_path / ".lock")
        acquired = []
        monkeypatch.setattr(s, "acquire_lock_file", lambda: acquired.append(1) or True)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        ran = []
        monkeypatch.setattr(s, "run_daemon", lambda: ran.append(1) or True)
        s.main()
        assert acquired == []  # lock skipped under Docker for the run-once path
        assert ran == []       # daemon not invoked


class TestSetupFailureIsReportedInStatus:
    """A setup failure (reset / reconcile / recover / collect) can be permanent —
    an unreadable grab_list.json fails every start identically — so it must not
    leave status.json showing the last good state. Verified live: the container
    restart-looped while status.json still read state="draining",
    last_cycle_outcome=null."""

    def test_continuous_setup_failure_records_fatal(self, s, monkeypatch):
        calls = []
        monkeypatch.setattr(s, "apply_control", lambda: None)
        monkeypatch.setattr(s, "update_status", lambda **k: calls.append(k))
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)

        def boom(_path):
            raise RuntimeError("Could not read the in-flight grab list")

        monkeypatch.setattr(s, "load_grab_list", boom)
        s._run_continuous()
        # The handler's own call is the last one; the "running" seed at the top of
        # _run_continuous is a separate, legitimate earlier call.
        assert calls[-1] == {"last_cycle_outcome": "fatal"}
        # The handler deliberately sets no state: run_daemon stamps
        # state="draining" on the way out regardless, so a state written here
        # would never reach the status.json an operator reads. Confirmed against
        # the live container, where it did not.

    def test_discrete_setup_failure_records_fatal(self, s, monkeypatch):
        # _daemon_deps lives on another class; inline the same no-ops.
        monkeypatch.setattr(s, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "save_folder_cache", lambda *a, **k: None)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        monkeypatch.setattr(s, "_resolve_version", lambda: "test")
        monkeypatch.setattr(s, "maybe_reload_config", lambda: False)
        s.shutdown_event.clear()
        outcomes = []
        monkeypatch.setattr(
            s, "update_status",
            lambda **k: outcomes.append(k["last_cycle_outcome"])
            if "last_cycle_outcome" in k else None,
        )
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "_interruptible_sleep", lambda sec, ev: s.shutdown_event.set())

        def boom(_path):
            raise RuntimeError("Could not read the in-flight grab list")

        monkeypatch.setattr(s, "load_grab_list", boom)
        s.run_daemon()
        assert "fatal" in outcomes


class TestDaemonExitCode:
    """The daemon used to return None on every path, so cli.main exited 0 whether
    it had shut down cleanly or never managed to start. A supervisor or
    healthcheck reading the exit code could not tell the two apart."""

    def _deps(self, s, monkeypatch):
        monkeypatch.setattr(s, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "save_folder_cache", lambda *a, **k: None)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        monkeypatch.setattr(s, "_resolve_version", lambda: "test")
        monkeypatch.setattr(s, "maybe_reload_config", lambda: False)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        monkeypatch.setattr(s, "stats_start_run", lambda: None)
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        s.shutdown_event.clear()

    def test_clean_shutdown_reports_success(self, s, monkeypatch):
        self._deps(s, monkeypatch)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        assert s.run_daemon() is True

    def test_stopping_while_slskd_is_unhealthy_is_not_a_failure(self, s, monkeypatch):
        # An unreachable slskd is a state the daemon sits in, not a failure to
        # start, so being stopped there is a clean exit. Exiting non-zero here is
        # what made the container restart-loop.
        self._deps(s, monkeypatch)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: False)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        assert s.run_daemon() is True

    def test_shutdown_while_waiting_for_slskd_is_not_a_failure(self, s, monkeypatch):
        # Being told to stop during the health wait is a clean stop, not a
        # failure to start, so it must not poison the exit code.
        self._deps(s, monkeypatch)

        def give_up(_t):
            s.shutdown_event.set()
            return False

        monkeypatch.setattr(s, "wait_for_slskd_healthy", give_up)
        assert s.run_daemon() is True

    def test_continuous_setup_failure_reports_failure(self, s, monkeypatch):
        self._deps(s, monkeypatch)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "_continuous_mode_enabled", lambda: True)
        monkeypatch.setattr(s, "apply_control", lambda: None)

        def boom(_path):
            raise RuntimeError("Could not read the in-flight grab list")

        monkeypatch.setattr(s, "load_grab_list", boom)
        assert s.run_daemon() is False

    def test_continuous_clean_stream_reports_success(self, s, monkeypatch):
        self._deps(s, monkeypatch)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "_continuous_mode_enabled", lambda: True)
        monkeypatch.setattr(s, "apply_control", lambda: None)
        monkeypatch.setattr(s, "recover_pending_imports", lambda f: f)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        monkeypatch.setattr(s, "run_grab_cycle",
                            lambda w, f, continuous=False: 0)
        assert s.run_daemon() is True

    def test_continuous_start_hands_residual_imports_to_the_driver(
            self, s, monkeypatch):
        # recover_pending_imports re-drove residuals one at a time BEFORE the
        # stream started -- no polling, no batching, ~10 minutes for 20 staged
        # albums. A continuous stream hands them to the windowed driver, whose
        # first orphan pass re-drives them on import threads.
        self._deps(s, monkeypatch)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "_continuous_mode_enabled", lambda: True)
        monkeypatch.setattr(s, "apply_control", lambda: None)
        residual = {"9": {"import_state": "importing", "files": []}}
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: dict(residual))
        monkeypatch.setattr(
            s, "recover_pending_imports",
            lambda f: pytest.fail("continuous start re-drove imports serially"))
        reported = []
        monkeypatch.setattr(s, "report_parked_imports",
                            lambda: reported.append(1) or 0)
        monkeypatch.setattr(s, "collect_wanted_records", lambda: [])
        handed = []
        monkeypatch.setattr(s, "run_grab_cycle",
                            lambda w, f, continuous=False: handed.append(f) or 0)
        assert s.run_daemon() is True
        assert handed == [residual]
        assert reported == [1], "parked albums are still named on every start"

    def test_main_exits_nonzero_when_the_daemon_could_not_run(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["soularr.py", "--daemon"])
        monkeypatch.delenv("DAEMON_MODE", raising=False)
        monkeypatch.setattr(s, "is_docker", lambda: False)

        def fake_setup(args):
            s.lock_file_path = str(tmp_path / ".lock")
            s.folder_cache_path = str(tmp_path / "fc.json")

        monkeypatch.setattr(s, "setup_file_paths", fake_setup)
        monkeypatch.setattr(s, "load_and_validate_config",
                            lambda: configparser.ConfigParser())
        monkeypatch.setattr(s, "setup_logging", lambda cfg: None)
        monkeypatch.setattr(s, "load_settings", lambda cfg: None)
        monkeypatch.setattr(s, "initialize_runtime_state", lambda cfg: None)
        monkeypatch.setattr(s, "initialize_api_clients", lambda: None)
        saved = []
        monkeypatch.setattr(s, "save_folder_cache",
                            lambda p, c, max_folders=5000: saved.append(1))
        monkeypatch.setattr(s, "run_daemon", lambda: False)
        with pytest.raises(SystemExit) as exc:
            s.main()
        assert exc.value.code == 1
        # SystemExit is a BaseException, so the shutdown finally must still run.
        assert saved == [1]
