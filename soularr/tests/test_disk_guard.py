"""
Tests for the disk-headroom admission gate.

Soularr admits albums to slskd with no idea how much room is left on the volume
the transfers land in, so a large enough wanted list fills the disk — and a full
disk fails every in-flight transfer AND the beets import tail at once. The gate
is the same shape as the slskd availability gate beside it: an external
condition suspends admission of NEW albums while in-flight downloads drain to
completion, exactly as an operator pause does.

The rules these pin:

  1. the gate is opt-in (disk_headroom_gb = 0 changes nothing),
  2. it has hysteresis — a separate, higher resume threshold — so a disk hovering
     at the floor cannot flap admission on and off every 5s poll, and
  3. it lives on its OWN event, never on pause_event. Sharing pause_event would
     mean a disk auto-resume silently clears an operator's deliberate pause (and
     would collide with the force-import pass's _pause_was_set bookkeeping in
     tasks.py, which restores exactly the pause it found).
"""
import configparser
import shutil
from collections import deque
from types import SimpleNamespace

import pytest


GB = 1024 ** 3


@pytest.fixture
def free_space(monkeypatch):
    """
    Control what every shutil.disk_usage() call reports, in bytes.

    Set ``state["free"]`` to move the needle and ``state["error"]`` to make the
    measurement fail the way an unmounted or mistyped path does. ``state["paths"]``
    records what was measured, so a test can assert WHICH volume was asked.
    """
    state = {"free": 500 * GB, "error": None, "paths": []}

    def fake_disk_usage(path):
        state["paths"].append(path)
        if state["error"] is not None:
            raise state["error"]
        free = state["free"]
        return SimpleNamespace(total=1000 * GB, used=1000 * GB - free, free=free)

    monkeypatch.setattr(shutil, "disk_usage", fake_disk_usage)
    return state


# --------------------------------------------------------------------------- #
# check_disk_gate
# --------------------------------------------------------------------------- #
class TestDiskGate:
    def test_disabled_by_default_never_pauses(self, s, free_space):
        # The shipped default (0) must change nothing, even on a disk with
        # essentially no room left.
        free_space["free"] = 1 * GB
        assert s.check_disk_gate() is False
        assert not s.disk_pause_event.is_set()

    def test_disabled_gate_does_not_even_measure(self, s, free_space):
        # No statvfs per poll for installs that haven't opted in.
        s.check_disk_gate()
        assert free_space["paths"] == []

    def test_pauses_when_free_space_reaches_the_headroom(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        assert s.check_disk_gate() is True
        assert s.disk_pause_event.is_set()

    def test_exactly_at_the_headroom_pauses(self, s, free_space):
        # "only 10GB left" is the stop condition, not "less than 10GB left".
        s.disk_headroom_gb = 10
        free_space["free"] = 10 * GB
        assert s.check_disk_gate() is True

    def test_above_the_headroom_keeps_admitting(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["free"] = 11 * GB
        assert s.check_disk_gate() is False
        assert not s.disk_pause_event.is_set()

    def test_measures_the_slskd_download_dir(self, s, free_space):
        # The volume that fills is the one in-flight transfers land in.
        s.disk_headroom_gb = 10
        s.slskd_download_dir = "/downloads"
        s.check_disk_gate()
        assert free_space["paths"] == ["/downloads"]

    def test_stays_paused_inside_the_hysteresis_band(self, s, free_space):
        # Freeing SOME space is not enough: without the band the gate would flap
        # on and off every poll while the disk hovers around the floor.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        assert s.check_disk_gate() is True
        free_space["free"] = 15 * GB
        assert s.check_disk_gate() is True
        assert s.disk_pause_event.is_set()

    def test_resumes_at_the_resume_threshold(self, s, free_space):
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        free_space["free"] = 20 * GB
        assert s.check_disk_gate() is False
        assert not s.disk_pause_event.is_set()

    def test_unset_resume_falls_back_to_the_headroom(self, s, free_space):
        # disk_resume_gb = 0 means "no band": resume as soon as free space is back
        # above the floor.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 0
        free_space["free"] = 8 * GB
        assert s.check_disk_gate() is True
        free_space["free"] = 10.5 * GB
        assert s.check_disk_gate() is False

    def test_resume_below_headroom_is_clamped_up(self, s, free_space):
        # A resume threshold under the pause threshold is a misconfiguration that
        # would resume into a disk still below its floor — and then pause again on
        # the next poll, forever. Clamped to the headroom instead.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 5
        free_space["free"] = 8 * GB
        assert s.check_disk_gate() is True
        free_space["free"] = 9 * GB
        assert s.check_disk_gate() is True      # 9GB is still at/below the floor
        free_space["free"] = 10.5 * GB
        assert s.check_disk_gate() is False

    def test_unreadable_path_fails_open(self, s, free_space):
        # Opposite of the slskd gate, deliberately: that one fails CLOSED because
        # dropping albums from the wanted list is unrecoverable, while a mistyped
        # disk_check path failing closed would silently wedge the whole pipeline
        # for good. A gate that cannot measure does not gate.
        s.disk_headroom_gb = 10
        free_space["error"] = OSError("No such file or directory: '/downloads'")
        assert s.check_disk_gate() is False
        assert not s.disk_pause_event.is_set()

    def test_unreadable_path_releases_an_existing_disk_pause(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        free_space["error"] = OSError("volume went away")
        assert s.check_disk_gate() is False
        assert not s.disk_pause_event.is_set()

    def test_disabling_the_gate_releases_an_existing_pause(self, s, free_space):
        # An operator who turns the feature off (a live config reload) must not be
        # left with a disk pause nothing can ever clear.
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        s.disk_headroom_gb = 0
        assert s.check_disk_gate() is False
        assert not s.disk_pause_event.is_set()

    def test_logs_only_on_transition(self, s, free_space, caplog):
        # This runs every 5s poll for the whole outage. Logging per poll would bury
        # every other line in the log; the slskd gate beside it latches for the
        # same reason.
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        with caplog.at_level("INFO", logger="soularr"):
            for _ in range(5):
                s.check_disk_gate()
            free_space["free"] = 50 * GB
            for _ in range(5):
                s.check_disk_gate()
        messages = [r.message for r in caplog.records]
        assert sum("pausing admission" in m for m in messages) == 1
        assert sum("resuming admission" in m for m in messages) == 1


# --------------------------------------------------------------------------- #
# a disk pause survives a restart
# --------------------------------------------------------------------------- #
class TestPauseSurvivesRestart:
    """
    The pause is a latch: inside the hysteresis band the measurement alone does
    not say which side the gate is on — only the history does. That history used
    to live in disk_pause_event alone, so a restart in the band (where a paused
    disk sits for most of its pause: in-flight albums have pushed it past the
    floor and imports are clawing it back) came up unpaused and claimed a full
    window into a disk that was still out of room. The operator pause never had
    this problem because control.json is re-read on start.
    """

    @staticmethod
    def _restart(s):
        # What a new process starts with: no event, no cached measurement.
        s.disk_pause_event.clear()
        s.diskguard.reset()

    def test_a_restart_inside_the_band_stays_paused(self, s, free_space):
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        assert s.check_disk_gate() is True
        free_space["free"] = 15 * GB
        self._restart(s)
        assert s.check_disk_gate() is True
        assert s.disk_pause_event.is_set()

    def test_a_restart_that_was_not_paused_stays_unpaused_in_the_band(
            self, s, free_space):
        # The latch works both ways: a stack that was admitting in the band
        # (it has not yet fallen to the floor) keeps admitting after a restart.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 15 * GB
        assert s.check_disk_gate() is False
        self._restart(s)
        assert s.check_disk_gate() is False

    def test_a_resume_is_persisted_too(self, s, free_space):
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        free_space["free"] = 25 * GB
        assert s.check_disk_gate() is False
        free_space["free"] = 15 * GB
        self._restart(s)
        assert s.check_disk_gate() is False

    def test_a_restart_above_the_resume_threshold_resumes(self, s, free_space, caplog):
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        free_space["free"] = 25 * GB
        self._restart(s)
        with caplog.at_level("INFO", logger="soularr"):
            assert s.check_disk_gate() is False
        assert any("resuming admission" in r.message for r in caplog.records)

    def test_the_restored_pause_is_announced(self, s, free_space, caplog):
        # No "pausing admission" transition fires for a restored pause, so without
        # its own line a restarted stack would sit paused with no log saying why.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        free_space["free"] = 15 * GB
        self._restart(s)
        with caplog.at_level("INFO", logger="soularr"):
            s.check_disk_gate()
        assert any("before the restart" in r.message for r in caplog.records)

    def test_disabling_the_gate_forgets_the_pause(self, s, free_space):
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        s.disk_headroom_gb = 0
        s.check_disk_gate()
        s.disk_headroom_gb = 10
        free_space["free"] = 15 * GB
        self._restart(s)
        assert s.check_disk_gate() is False

    def test_a_volume_not_yet_mounted_at_boot_keeps_the_pause(self, s, free_space):
        # The fail-open release must not spend the persisted pause: once the
        # volume is measurable, a disk still in the band is still paused.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        self._restart(s)
        free_space["error"] = OSError("not mounted yet")
        assert s.check_disk_gate() is False
        free_space["error"] = None
        free_space["free"] = 15 * GB
        assert s.check_disk_gate() is True

    def test_a_gate_off_at_boot_drops_a_stale_pause(self, s, free_space):
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        self._restart(s)
        s.disk_headroom_gb = 0
        s.check_disk_gate()
        s.disk_headroom_gb = 10         # re-enabled by a live config reload
        free_space["free"] = 15 * GB
        assert s.check_disk_gate() is False

    def test_a_corrupt_state_file_is_ignored(self, s, free_space):
        with open(s.disk_pause_file_path, "w") as f:
            f.write("{not json")
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 15 * GB
        assert s.check_disk_gate() is False

    def test_an_unwritable_state_file_does_not_break_the_gate(
            self, s, free_space, tmp_path):
        s.disk_pause_file_path = str(tmp_path / "missing-dir" / "disk_pause.json")
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        assert s.check_disk_gate() is True


# --------------------------------------------------------------------------- #
# an enabled gate that cannot measure must SAY so
# --------------------------------------------------------------------------- #
class TestUnmeasurableIsLoud:
    """
    Failing open is the right call (see TestDiskGate), but failing open QUIETLY
    is the worst of both: an operator who sets disk_headroom_gb against a path
    that does not exist inside the container gets a gate that never fires, with
    nothing in the log to say why, and finds out when the disk fills anyway.
    """

    def test_an_unmeasurable_volume_warns_that_the_gate_is_inert(
            self, s, free_space, caplog):
        s.disk_headroom_gb = 10
        s.slskd_download_dir = "/downloads"
        free_space["error"] = OSError("No such file or directory")
        with caplog.at_level("WARNING", logger="soularr"):
            s.check_disk_gate()
        warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert warnings, "an enabled gate that cannot measure must warn"
        assert "/downloads" in warnings[0]

    def test_the_warning_is_latched(self, s, free_space, caplog):
        # Once per outage, not once per 5s poll — the same reason the pause and
        # resume lines latch.
        s.disk_headroom_gb = 10
        free_space["error"] = OSError("gone")
        with caplog.at_level("WARNING", logger="soularr"):
            for _ in range(5):
                s.check_disk_gate()
        assert sum(r.levelname == "WARNING" for r in caplog.records) == 1

    def test_the_warning_returns_if_the_volume_goes_away_again(
            self, s, free_space, caplog):
        # Latched on the transition, not once per process: a volume that flaps
        # must warn each time it goes, or the second outage is invisible.
        s.disk_headroom_gb = 10
        with caplog.at_level("WARNING", logger="soularr"):
            free_space["error"] = OSError("gone")
            s.check_disk_gate()
            free_space["error"] = None
            s.check_disk_gate()
            free_space["error"] = OSError("gone again")
            s.check_disk_gate()
        assert sum(r.levelname == "WARNING" for r in caplog.records) == 2

    def test_a_disabled_gate_never_warns(self, s, free_space, caplog):
        # Nothing is measured when the gate is off, so there is nothing to warn
        # about — an install that has not opted in must see no new log lines.
        free_space["error"] = OSError("gone")
        with caplog.at_level("WARNING", logger="soularr"):
            for _ in range(5):
                s.check_disk_gate()
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []


# --------------------------------------------------------------------------- #
# the disk gate and the operator pause are independent
# --------------------------------------------------------------------------- #
class TestPauseIndependence:
    def test_operator_pause_survives_a_disk_resume(self, s, free_space):
        # The whole reason the gate has its own event. An operator paused the
        # downloader deliberately; freeing disk space must not start it again.
        s.disk_headroom_gb = 10
        s.pause_event.set()
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        free_space["free"] = 50 * GB
        s.check_disk_gate()
        assert not s.disk_pause_event.is_set()
        assert s.pause_event.is_set()

    def test_disk_pause_survives_an_operator_resume(self, s, free_space):
        # The converse: pressing Resume in the UI cannot talk the daemon into
        # filling a disk that is still below its floor.
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        s.write_control(s.control_file_path, "resume", nonce=1)
        s.apply_control(s.control_file_path)
        assert not s.pause_event.is_set()
        assert s.disk_pause_event.is_set()

    def test_a_disk_pause_is_not_reported_as_an_operator_pause(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        assert not s.pause_event.is_set()


# --------------------------------------------------------------------------- #
# status payload
# --------------------------------------------------------------------------- #
class TestDiskPauseFields:
    def test_nothing_paused_reports_no_reason(self, s, free_space):
        assert s.disk_pause_fields()["pause_reason"] is None

    def test_operator_pause_reason(self, s, free_space):
        s.pause_event.set()
        assert s.disk_pause_fields()["pause_reason"] == "operator"

    def test_disk_pause_reason(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        assert s.disk_pause_fields()["pause_reason"] == "disk"

    def test_both_pauses_reported_together(self, s, free_space):
        # An operator who paused during a disk pause must still be paused after the
        # disk frees up, and the panel has to be able to say so.
        s.disk_headroom_gb = 10
        s.pause_event.set()
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        assert s.disk_pause_fields()["pause_reason"] == "operator+disk"

    def test_reports_the_measured_free_space(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["free"] = 8.5 * GB
        s.check_disk_gate()
        assert s.disk_pause_fields()["disk_free_gb"] == 8.5

    def test_free_space_is_none_when_the_gate_is_off(self, s, free_space):
        # Nothing measured, so nothing reported — never a stale or invented number.
        s.check_disk_gate()
        assert s.disk_pause_fields()["disk_free_gb"] is None

    def test_free_space_is_none_when_the_measurement_failed(self, s, free_space):
        s.disk_headroom_gb = 10
        free_space["error"] = OSError("gone")
        s.check_disk_gate()
        assert s.disk_pause_fields()["disk_free_gb"] is None


# --------------------------------------------------------------------------- #
# the drivers honour the gate
# --------------------------------------------------------------------------- #
class TestWindowedDriver:
    def _stub_driver(self, s, monkeypatch, refilled, polls):
        monkeypatch.setattr(s, "_refill", lambda *a, **k: refilled.append(1) or 0)

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)

    def test_disk_pause_skips_admission_but_polls_inflight(
            self, s, monkeypatch, free_space):
        # The behaviour the operator asked for: stop admitting, drain what's
        # outstanding — identical to a UI pause.
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        refilled, polls = [], []
        self._stub_driver(s, monkeypatch, refilled, polls)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refilled == []     # nothing new admitted
        assert polls               # in-flight still polled before the cycle exits

    def test_admits_again_once_the_disk_frees_up(self, s, monkeypatch, free_space):
        # The resume half, through the real driver: the gate is re-evaluated every
        # poll, so a continuous stream (the production shape) starts admitting again
        # mid-run, with no restart and nothing for an operator to press.
        #
        # The backlog it resumes on is NOT the one it was paused with: a paused
        # stack gives its queued albums back (release_unstarted), so the work
        # arrives from the refresher re-claiming after the resume. A shared Backlog
        # is passed in rather than a deque so this test can play that part.
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        monkeypatch.setattr(s, "release_claims_remote", lambda ids: True)
        backlog = s.Backlog([{"id": 0, "title": "T", "artistName": "A"}])
        refilled = []

        # Record admission from BOTH paths. A continuous stream admits through
        # the pool (_admit_one per album); only a run-once cycle at
        # enqueue_workers == 1 reaches _refill. This test is about the disk
        # gate, not about which path admits, so it accepts either.
        def fake_refill(batch, *a, **k):
            refilled.append(len(batch))
            return 0

        def fake_admit_one(album, grab_list, failed_grab, retries):
            refilled.append(1)
            with s.grab_list_lock:
                grab_list[album["id"]] = {"files": []}
            return ("queued", album)

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_admit_one", fake_admit_one)

        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) == 1:
                free_space["free"] = 50 * GB    # freed while the driver runs
            elif len(polls) == 2:
                # Admission has resumed by now, so this stands in for the woken
                # refresher re-claiming. Merging while still paused would simply
                # be given back again on the same poll.
                backlog.merge([{"id": 1, "title": "U", "artistName": "B"}])
            # STOP THE DRIVER FROM HERE, not from the admit hook. _poll_cycle
            # runs on every iteration whatever the admit path, so the loop
            # always terminates. Hanging the exit off _refill is what made this
            # test spin for ever once continuous streams were forced to pool:
            # _refill was never called, and conftest stubs time.sleep, so the
            # driver busy-looped until the box ran out of memory.
            #
            # The poll bound is a backstop, not the assertion -- the test still
            # fails (on the assert below) if admission never resumes.
            if refilled or len(polls) > 6:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        s.monitor_downloads_windowed(
            {}, backlog, [], [], set(), {}, continuous=True,
        )
        assert refilled and refilled[0] >= 1
        assert not s.disk_pause_event.is_set()

    def test_status_reports_the_disk_pause(self, s, monkeypatch, free_space):
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        published = []
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: published.append(k))
        albums = [{"id": 1, "title": "T", "artistName": "A"}]
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {1: albums[0]}
        )
        paused_states = [p for p in published if p.get("state") == "paused"]
        assert paused_states
        assert paused_states[-1]["pause_reason"] == "disk"


class TestDiscreteDriver:
    @pytest.fixture
    def _daemon_deps(self, s, monkeypatch):
        """The batch path's collaborators, stubbed (mirrors test_daemon.py)."""
        monkeypatch.setattr(s, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(s, "wait_for_slskd_healthy", lambda t: True)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        monkeypatch.setattr(s, "stats_start_run", lambda: None)
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "save_folder_cache", lambda *a, **k: None)
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        monkeypatch.setattr(s, "_resolve_version", lambda: "test")
        monkeypatch.setattr(s, "maybe_reload_config", lambda: False)
        monkeypatch.setattr(s, "_interruptible_sleep",
                            lambda sec, ev: s.shutdown_event.set())
        s.shutdown_event.clear()

    def test_disk_paused_cycle_never_fetches_the_wanted_list(
            self, s, monkeypatch, free_space, _daemon_deps):
        # The batch path admits everything it fetches up front with no per-poll
        # gate, so — exactly as for an operator pause — a disk-paused cycle must
        # not fetch at all. In-flight downloads are still handed to the cycle.
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        fetched = []
        monkeypatch.setattr(s, "collect_wanted_records",
                            lambda: fetched.append(1) or [{"id": 1}])
        monkeypatch.setattr(s, "reconcile_in_flight", lambda loaded: {7: {"title": "T"}})
        calls = []
        monkeypatch.setattr(s, "run_grab_cycle",
                            lambda wanted, in_flight: calls.append(
                                (list(wanted), dict(in_flight))) or 0)
        s.run_daemon()
        assert fetched == []
        assert calls == [([], {7: {"title": "T"}})]

    def test_a_later_cycle_admits_again_once_the_disk_frees_up(
            self, s, monkeypatch, free_space, _daemon_deps):
        # The batch path's resume: a paused cycle exits without fetching (as an
        # operator pause makes it), and the NEXT cycle re-evaluates the gate and
        # fetches again — no restart, no operator action.
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        fetched = []
        monkeypatch.setattr(s, "collect_wanted_records",
                            lambda: fetched.append(1) or [{"id": 1}])
        monkeypatch.setattr(s, "run_grab_cycle", lambda wanted, in_flight: 0)
        cycles = {"n": 0}

        def fake_sleep(sec, ev):
            cycles["n"] += 1
            free_space["free"] = 50 * GB   # space freed between cycles
            if cycles["n"] >= 2:
                s.shutdown_event.set()

        monkeypatch.setattr(s, "_interruptible_sleep", fake_sleep)
        s.run_daemon()
        assert cycles["n"] == 2
        assert fetched == [1]              # cycle 1 fetched nothing, cycle 2 did
        assert not s.disk_pause_event.is_set()

    def test_healthy_disk_still_fetches(self, s, monkeypatch, free_space, _daemon_deps):
        # The control: the gate must not block the happy path.
        s.disk_headroom_gb = 10
        free_space["free"] = 500 * GB
        fetched = []
        monkeypatch.setattr(s, "collect_wanted_records",
                            lambda: fetched.append(1) or [{"id": 1}])
        monkeypatch.setattr(s, "run_grab_cycle", lambda wanted, in_flight: 0)
        s.run_daemon()
        assert fetched == [1]


# --------------------------------------------------------------------------- #
# a disk-paused stack must not lease albums it cannot work
# --------------------------------------------------------------------------- #
class TestRefresherClaims:
    """The continuous-mode background refresher claims on its own schedule,
    independently of the driver's admission gates. While the disk gate holds
    admission shut, nothing completes, so nothing is released -- and held claims
    are renewed for the life of the daemon rather than lapsing. A stack paused
    on a full disk would therefore accumulate and hold a whole window of the
    queue that no other stack can take, while looking healthy to the fleet
    (renewals count as worker activity).
    """

    def _stub_seekr(self, s, monkeypatch, claim_calls):
        monkeypatch.setattr(s, "claim_records",
                            lambda limit: claim_calls.append(limit) or [])
        monkeypatch.setattr(s, "get_records",
                            lambda raise_on_error=False: [{"id": 1, "title": "T",
                                                           "artistName": "A"}])
        monkeypatch.setattr(s, "_resolve_stale_failures",
                            lambda *a, **k: None)

    def test_a_disk_paused_stack_takes_no_new_claims(
            self, s, monkeypatch, free_space):
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        claim_calls = []
        self._stub_seekr(s, monkeypatch, claim_calls)
        s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        # Nothing claimed, and no pointless round trip to ask for nothing: the
        # limit is resolved before the call. (This used to assert `== [0]`, i.e.
        # that Seekr WAS asked for zero albums -- the shape of the old code
        # rather than what the test is named for.)
        assert claim_calls == []

    def test_it_reads_nothing_at_all_while_paused(
            self, s, monkeypatch, free_space):
        # SUPERSEDES an earlier assertion that the EVICTION half kept running
        # while paused, on the reasoning that a paused stack's backlog would
        # otherwise drift out of sync with Seekr and it would resume working
        # albums nobody wants any more.
        #
        # release_unstarted -- part of the same feature -- is what retired that.
        # It hands the ENTIRE pending backlog back to the fleet on every 5s poll
        # for as long as the pause lasts, and continuous mode (the only mode with
        # a refresher) always runs the windowed driver that calls it. So on resume
        # there is no stale backlog for eviction to have corrected: there is no
        # backlog, and the stack re-claims fresh. Releasing beats evicting anyway
        # -- another stack can work the album meanwhile.
        #
        # What eviction did cost was the fetch itself: 4.8MB and ~3.6s of Seekr,
        # every wanted_refresh_interval, per paused stack, to decide nothing.
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        s.check_disk_gate()
        fetched = []
        monkeypatch.setattr(s, "claim_records", lambda limit: [])
        monkeypatch.setattr(
            s, "get_records",
            lambda raise_on_error=False: fetched.append(1) or [
                {"id": 1, "title": "T", "artistName": "A"}])
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a, **k: None)
        backlog = s.Backlog([{"id": 1, "title": "T", "artistName": "A"},
                             {"id": 2, "title": "U", "artistName": "B"}])
        added, removed = s._refresh_backlog_once(backlog, {}, set(), [])
        assert fetched == []
        assert (added, removed) == (0, 0)
        assert backlog.snapshot_ids() == {1, 2}   # left for release_unstarted

    def test_a_healthy_disk_still_claims(self, s, monkeypatch, free_space):
        # The control: the guard must not stop a working stack claiming.
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 500 * GB
        s.check_disk_gate()
        claim_calls = []
        self._stub_seekr(s, monkeypatch, claim_calls)
        s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        assert claim_calls == [10]


# --------------------------------------------------------------------------- #
# what a paused stack GIVES BACK
# --------------------------------------------------------------------------- #
class TestReleaseUnstarted:
    """A pause suspends admission, so everything this stack has not actually
    started is work it is sitting on rather than doing. The line is slskd: an
    album being searched, matched, enqueued, downloading or importing stays ours;
    everything else goes back to the pool for a stack that can work it now.

    An admitted-but-not-transferring album is on the give-back side, and returning
    one means CANCELLING its slskd transfers first -- otherwise this stack keeps
    them queued at a peer while another stack downloads the same album. That is
    the existing not-started reclaim's first step, minus its accounting: nothing
    has been learned about the album, so no retry is burned, no failure recorded
    and nothing is un-wanted (claims.py's "abandonment is NOT failure").
    """

    @pytest.fixture
    def released(self, s, monkeypatch):
        """Record the ids released to Seekr, without a network call."""
        out = []
        monkeypatch.setattr(s, "release_claims_remote",
                            lambda ids: out.extend(ids) or True)
        return out

    @pytest.fixture
    def cancelled(self, s, monkeypatch):
        """Record the files cancelled in slskd, without touching slskd or disk."""
        out = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: out.extend(files))
        return out

    def _entry(self, album_id, **over):
        entry = {"album": {"id": album_id, "title": "T", "artistName": "A"},
                 "title": "T", "artist": "A",
                 "files": [{"username": "u", "id": f"f{album_id}",
                            "filename": "d\\s.flac"}]}
        entry.update(over)
        return entry

    def test_it_returns_albums_queued_but_never_handed_to_slskd(
            self, s, released, cancelled):
        from soularr import claims
        claims.track([1, 2])
        backlog = s.Backlog([{"id": 1, "title": "T", "artistName": "A"},
                             {"id": 2, "title": "U", "artistName": "B"}])
        s.release_unstarted(backlog, {}, {})
        assert sorted(released) == [1, 2]
        assert len(backlog) == 0
        assert claims.held() == set()

    def test_it_keeps_an_album_mid_admission(self, s, released, cancelled):
        # Checked out = a background admit worker is searching/enqueueing it now.
        from soularr import claims
        claims.track([1, 2])
        backlog = s.Backlog([{"id": 1, "title": "T", "artistName": "A"},
                             {"id": 2, "title": "U", "artistName": "B"}])
        backlog.popleft_batch(1)
        s.release_unstarted(backlog, {}, {})
        assert released == [2]
        assert claims.held() == {1}

    def test_it_returns_an_admitted_album_that_never_started(
            self, s, released, cancelled):
        from soularr import claims
        claims.track([7])
        grab_list = {7: self._entry(7)}
        s.release_unstarted(s.Backlog([]), grab_list, {7: "not_started"})
        assert released == [7]
        assert 7 not in grab_list
        assert [f["id"] for f in cancelled] == ["f7"]   # transfers cancelled first

    def test_returning_one_records_no_failure(self, s, released, cancelled, monkeypatch):
        # Nothing was learned about the album, so nothing may be accounted against
        # it -- no denylist strike, no retry burned, nothing un-wanted. Recording a
        # failure here is the failure-converted-into-a-plausible-value shape.
        from soularr import claims
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(a))
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: accounted.append(aid))
        claims.track([7])
        grab_list = {7: self._entry(7)}
        no_match_ids, failed_grab = set(), []
        s.release_unstarted(s.Backlog([]), grab_list, {7: "not_started"})
        assert accounted == []
        assert no_match_ids == set() and failed_grab == []

    def test_it_keeps_a_downloading_album(self, s, released, cancelled):
        from soularr import claims
        claims.track([7])
        grab_list = {7: self._entry(7)}
        s.release_unstarted(s.Backlog([]), grab_list, {7: "downloading"})
        assert released == [] and cancelled == []
        assert 7 in grab_list and claims.held() == {7}

    def test_it_keeps_a_stalled_album(self, s, released, cancelled):
        # Stalled means bytes moved and then stopped; the stall handler owns it.
        from soularr import claims
        claims.track([7])
        grab_list = {7: self._entry(7)}
        s.release_unstarted(s.Backlog([]), grab_list, {7: "stalled"})
        assert released == [] and 7 in grab_list

    def test_it_keeps_an_importing_album(self, s, released, cancelled):
        # Downloaded and mid-beets. Releasing it would make claims.may_import
        # refuse to publish what this stack actually finished, stranding the files.
        from soularr import claims
        claims.track([7])
        grab_list = {7: self._entry(7, import_state="importing")}
        s.release_unstarted(s.Backlog([]), grab_list, {})
        assert released == [] and 7 in grab_list

    def test_an_album_absent_from_the_classification_is_kept(
            self, s, released, cancelled):
        # A poll that could not read an album's status says nothing about it, and
        # "unknown" must never be read as "not started" -- that would cancel a live
        # download on a transient slskd blip.
        from soularr import claims
        claims.track([7])
        grab_list = {7: self._entry(7)}
        s.release_unstarted(s.Backlog([]), grab_list, {})
        assert released == [] and 7 in grab_list

    def test_it_releases_only_claims_this_stack_holds(self, s, released, cancelled):
        from soularr import claims
        claims.track([1])
        backlog = s.Backlog([{"id": 1, "title": "T", "artistName": "A"},
                             {"id": 2, "title": "U", "artistName": "B"}])
        s.release_unstarted(backlog, {}, {})
        assert released == [1]
        assert len(backlog) == 0        # both still leave the backlog

    def test_nothing_to_return_makes_no_call(self, s, released, cancelled):
        assert s.release_unstarted(s.Backlog([]), {}, {}) == 0
        assert released == []

    def test_it_persists_the_grab_list_after_dropping_an_album(
            self, s, released, cancelled, monkeypatch):
        # The lease is gone, so a crash that resurrected the album from
        # grab_list.json would have this stack resume an album it no longer holds.
        from soularr import claims
        saved = []
        monkeypatch.setattr(s, "save_grab_list_locked",
                            lambda p, g: saved.append(dict(g)))
        claims.track([7])
        grab_list = {7: self._entry(7)}
        s.release_unstarted(s.Backlog([]), grab_list, {7: "not_started"})
        assert saved == [{}]

    def test_a_pending_only_return_does_not_rewrite_the_grab_list(
            self, s, released, cancelled, monkeypatch):
        # Nothing left grab_list, so there is nothing to persist.
        from soularr import claims
        saved = []
        monkeypatch.setattr(s, "save_grab_list_locked",
                            lambda p, g: saved.append(dict(g)))
        claims.track([1])
        s.release_unstarted(s.Backlog([{"id": 1, "title": "T", "artistName": "A"}]),
                            {}, {})
        assert saved == []


# --------------------------------------------------------------------------- #
# the driver gives back while paused, and re-claims on resume
# --------------------------------------------------------------------------- #
class TestDriverGivesBack:
    def _stub(self, s, monkeypatch):
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)

    def test_a_disk_paused_driver_returns_its_pending_backlog(
            self, s, monkeypatch, free_space):
        from soularr import claims
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        released = []
        monkeypatch.setattr(s, "release_claims_remote",
                            lambda ids: released.extend(ids) or True)
        self._stub(s, monkeypatch)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        claims.track([a["id"] for a in albums])
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert sorted(released) == [0, 1, 2]

    def test_an_operator_paused_driver_returns_its_pending_backlog(
            self, s, monkeypatch, free_space):
        from soularr import claims
        s.max_active_albums = 2
        s.pause_event.set()
        released = []
        monkeypatch.setattr(s, "release_claims_remote",
                            lambda ids: released.extend(ids) or True)
        self._stub(s, monkeypatch)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        claims.track([a["id"] for a in albums])
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert sorted(released) == [0, 1, 2]

    def test_a_running_driver_returns_nothing(self, s, monkeypatch, free_space):
        from soularr import claims
        s.max_active_albums = 2
        released = []
        monkeypatch.setattr(s, "release_claims_remote",
                            lambda ids: released.extend(ids) or True)

        def fake_refill(batch, *a, **k):
            s.shutdown_event.set()
            return 0

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        albums = [{"id": i, "title": "T", "artistName": "A"} for i in range(3)]
        claims.track([a["id"] for a in albums])
        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert released == []

    def test_resuming_wakes_the_refresher_to_re_claim(
            self, s, monkeypatch, free_space):
        # The backlog was given away, so on resume this stack has nothing to admit
        # until the refresher next wakes -- up to wanted_refresh_interval (30 min)
        # of an idle stack on a healthy disk. wake_event is the existing "run now"
        # primitive _interruptible_sleep already waits on.
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        s.disk_resume_gb = 20
        free_space["free"] = 8 * GB
        monkeypatch.setattr(s, "release_claims_remote", lambda ids: True)
        seen = []

        def fake_poll(g, fg, it, lock):
            free_space["free"] = 50 * GB        # freed while the driver runs
            seen.append(s.wake_event.is_set())
            if len(seen) > 3:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        s.monitor_downloads_windowed(
            {}, deque([]), [], [], set(), {}, continuous=True,
        )
        assert s.wake_event.is_set()


# --------------------------------------------------------------------------- #
# shared driver stubs for the paused-behaviour classes below
# --------------------------------------------------------------------------- #
def _stub_driver(s, monkeypatch, max_iterations=60):
    """
    Neutralise everything the windowed driver reaches for, collapse its poll
    interval, and cap the loop from OUTSIDE the poll.

    The cap hangs off update_status, not off the stubbed _poll_cycle. Several
    tests below assert the driver KEEPS polling, so a regression that stops it
    polling would never reach a _poll_cycle-driven stop condition and would hang
    the suite instead of failing it. update_status runs once per iteration
    whatever the poll does, which makes the bound independent of the behaviour
    under test.

    The interval goes through soularr.POLL_INTERVAL_SECONDS rather than by
    patching stdlib time.sleep: patching the real sleep is process-wide and would
    reach anything else running during the test.
    """
    monkeypatch.setattr(s, "POLL_INTERVAL_SECONDS", 0)
    iterations = [0]

    def counted_status(**kwargs):
        iterations[0] += 1
        if iterations[0] >= max_iterations:
            s.shutdown_event.set()

    monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
    monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
    monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
    monkeypatch.setattr(s, "update_status", counted_status)
    monkeypatch.setattr(s, "update_queue", lambda g, st: None)
    monkeypatch.setattr(s, "release_unstarted", lambda b, g, st: 0)
    # Patched on the module, not the package namespace: the driver calls its own
    # module-local, so patching soularr._remove_completed_downloads would leave the
    # real one running and add an end-of-run sweep to every count here.
    monkeypatch.setattr(s.monitor, "_remove_completed_downloads",
                        lambda ran, gl=None: None)
    return iterations


# --------------------------------------------------------------------------- #
# a paused stack still finishes what it started
# --------------------------------------------------------------------------- #
class TestPausedStillImports:
    """
    A pause suspends ADMISSION, never the tail. Albums already downloading finish,
    and what finishes downloading is imported -- otherwise a pause would strand
    completed files on the very disk whose fullness imposed it, and the beets
    import is the only thing that moves them off it.

    Nothing in the import path (importer.py, beets_import.py, claims.py) consults
    either pause event, and release_unstarted deliberately keeps an album whose
    import_state is set. These pin the two driver-level properties that make that
    reachable: the paused driver keeps POLLING (the poll is what launches imports),
    and it does not exit out from under an import that is still running.
    """

    def _stub(self, s, monkeypatch):
        _stub_driver(s, monkeypatch)

    def test_a_paused_driver_keeps_polling_its_in_flight_albums(
            self, s, monkeypatch, free_space):
        # _poll_cycle is what reads transfer status, detects a finished album and
        # launches its import thread. A pause that skipped it would leave a
        # downloaded album sitting in grab_list untouched for the whole pause.
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        self._stub(s, monkeypatch)
        grab_list = {7: {"album": {"id": 7}, "files": []}}
        polled = []

        def fake_poll(g, fg, it, lock):
            polled.append(dict(g))
            if len(polled) >= 2:
                s.shutdown_event.set()
            return (True, set(), {7: "downloading"})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed(grab_list, deque([]), [], [], set(), {})
        assert s.disk_pause_event.is_set()      # it really was paused throughout
        assert len(polled) >= 2 and 7 in polled[0]

    def test_a_paused_driver_does_not_exit_while_an_import_is_running(
            self, s, monkeypatch, free_space):
        # The drain exit is the way a paused cycle could abandon an import: the
        # album has left grab_list (the import thread owns it now) and admission
        # is off, so nothing else keeps the loop alive. A live worker must.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        worker = _FakeImport()
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if not len(it):
                it.append(worker)       # the import this run launched
            if len(polls) == 3:
                worker.alive = False    # beets finishes on the third poll
            if len(polls) >= 6:         # a guard, so a bug cannot hang the suite
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {})
        # Kept polling for as long as the worker lived, then took the drain exit on
        # the same poll it finished -- rather than exiting at poll 1 with the
        # import still running, which is what an untended paused cycle would do.
        assert len(polls) == 3
        assert not worker.alive


# --------------------------------------------------------------------------- #
# a paused stack sweeps its slskd instance once it has drained
# --------------------------------------------------------------------------- #
class _FakeImport:
    """An import worker that is running until told otherwise, without a thread.

    ImportThreads only asks is_alive(), and the end-of-run join only calls join();
    a real thread here bought nothing but a drain timeout in every assertion.
    """

    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.alive = False


class TestPausedSlskdSweep:
    """
    Completed albums clear their OWN transfers as they import
    (_remove_album_downloads), and the global mop-up of what that leaves behind --
    cancelled and errored transfers, including the ones release_unstarted creates
    by handing albums back -- ran only at stream exit. In continuous mode that is
    process shutdown, so a stack paused for days accumulated terminal transfers in
    its slskd with nothing sweeping them.

    The sweep is safe only once the stack has DRAINED, because
    remove_completed_downloads deletes every terminal transfer -- including the
    already-succeeded tracks of an album still downloading its remaining ones,
    which the next poll would then 404 and fail the album over. Drained means
    nothing in grab_list, no admit in flight, no live import worker. The backlog is
    not part of it: those albums were never handed to slskd.

    The end-of-run _remove_completed_downloads is stubbed out throughout. It has
    its own tests (test_daemon.py, test_edge_cases.py) and fires on the way out of
    every one of these drivers, so leaving it live would make each assertion here
    read one sweep that is not the one under test.
    """

    def _stub(self, s, monkeypatch):
        _stub_driver(s, monkeypatch)

    def _sweeps(self, mock_slskd):
        return mock_slskd.transfers.remove_completed_downloads.call_count

    def test_a_drained_paused_driver_sweeps_completed_transfers(
            self, s, monkeypatch, free_space, mock_slskd):
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {})
        assert self._sweeps(mock_slskd) == 1

    def test_a_disk_paused_driver_sweeps_too(
            self, s, monkeypatch, free_space, mock_slskd):
        # The disk gate is the pause this matters most for: it is the one that can
        # last for days, and the one whose whole purpose is reclaiming the volume.
        s.max_active_albums = 2
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        self._stub(s, monkeypatch)
        monkeypatch.setattr(s, "_poll_cycle", lambda g, fg, it, lock: (False, set(), {}))
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {})
        assert self._sweeps(mock_slskd) == 1

    def test_it_sweeps_only_once_for_one_pause(
            self, s, monkeypatch, free_space, mock_slskd):
        # The driver polls every 5s. Sweeping per poll would be one slskd DELETE
        # every five seconds for the length of a pause that can run days.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) >= 4:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {}, continuous=True)
        assert len(polls) >= 4
        assert self._sweeps(mock_slskd) == 1

    def test_it_does_not_sweep_while_an_album_is_still_in_flight(
            self, s, monkeypatch, free_space, mock_slskd):
        # THE reason the sweep is gated at all: a global remove would delete the
        # succeeded tracks of an album still downloading its remaining ones.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        grab_list = {7: {"album": {"id": 7}, "files": []}}
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) >= 3:
                s.shutdown_event.set()
            return (True, set(), {7: "downloading"})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed(grab_list, deque([]), [], [], set(), {},
                                     continuous=True)
        assert self._sweeps(mock_slskd) == 0

    def test_an_orphaned_importing_residual_does_not_block_the_sweep(
            self, s, monkeypatch, free_space, mock_slskd):
        # An album journaled "importing" with no live worker: a residual waiting
        # for the driver's next orphan re-drive (a failed attempt waits
        # ORPHAN_IMPORT_RETRY_SECONDS, and a park-bound one never finishes). Its
        # transfers are all terminal (it downloaded fully before the import
        # started), so there is no succeeded-partial for the sweep to wipe, and
        # letting it block would mean a stack carrying one residual never sweeps
        # while it waits. The re-drive is stubbed to pin that between-attempts
        # state; a LIVE re-drive worker blocks the sweep like any import.
        #
        # This is also what tasks.drained() -- the codebase's existing answer to
        # "has the download side finished" -- has always meant by drained, and the
        # sweep now shares it rather than keeping a second, stricter definition
        # that could drift from the force-import pass's.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        grab_list = {7: {"album": {"id": 7}, "files": [], "import_state": "importing"}}
        monkeypatch.setattr(s.monitor, "_redrive_orphaned_imports",
                            lambda *a, **k: [])
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) >= 3:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed(grab_list, deque([]), [], [], set(), {},
                                     continuous=True)
        assert self._sweeps(mock_slskd) == 1

    def test_it_does_not_sweep_while_an_import_is_running(
            self, s, monkeypatch, free_space, mock_slskd):
        # An import worker is about to call _remove_album_downloads for its own
        # album, and is still real work in progress -- not a drained stack.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if not len(it):
                it.append(_FakeImport())
            if len(polls) >= 3:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {},
                                     continuous=True)
        assert self._sweeps(mock_slskd) == 0

    def test_a_running_driver_does_not_sweep(
            self, s, monkeypatch, free_space, mock_slskd):
        # Not paused: the end-of-run sweep owns this, and a mid-stream global
        # remove is exactly what _remove_completed_downloads refuses to do.
        s.max_active_albums = 2
        self._stub(s, monkeypatch)
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) >= 3:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {}, continuous=True)
        assert self._sweeps(mock_slskd) == 0

    def test_it_sweeps_again_once_the_stack_drains_a_second_time(
            self, s, monkeypatch, free_space, mock_slskd):
        # Latched on the DRAINED condition, not on the pause edge: a pause where
        # the last in-flight album finishes importing an hour in must still get its
        # litter swept, without waiting for a resume that may never come.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        grab_list = {}
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) == 2:            # an album arrives: the stack is busy
                g[7] = {"album": {"id": 7}, "files": []}
            elif len(polls) == 3:          # ...and finishes: drained again
                g.pop(7, None)
            elif len(polls) >= 5:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed(grab_list, deque([]), [], [], set(), {},
                                     continuous=True)
        assert self._sweeps(mock_slskd) == 2

    def test_a_failing_sweep_does_not_stop_the_driver(
            self, s, monkeypatch, free_space, mock_slskd):
        # Best-effort like every other slskd cleanup here: a failed removal leaves
        # a stale record, never a lost file, and must not take the poll loop down.
        s.max_active_albums = 2
        s.pause_event.set()
        self._stub(s, monkeypatch)
        mock_slskd.transfers.remove_completed_downloads.side_effect = RuntimeError("boom")
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(1)
            if len(polls) >= 3:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.monitor_downloads_windowed({}, deque([]), [], [], set(), {}, continuous=True)
        assert len(polls) >= 3          # the loop survived it


# --------------------------------------------------------------------------- #
# a stack STARTED on a full disk must not claim either
# --------------------------------------------------------------------------- #
class TestContinuousStartup:
    """The likeliest way to meet a full disk is to restart into one.

    _run_continuous takes its first claim before entering the windowed loop, and
    the loop is where the disk gate is evaluated -- so a stream starting on a
    full disk leased a whole window before it ever measured the volume, then
    paused holding it. That is exactly what the claim guard exists to prevent,
    arriving through the one door it did not cover.

    apply_control() is called at the same point and for the same reason (start
    paused if the operator left a pause in effect); the disk gate belongs beside
    it.
    """

    def _deps(self, s, monkeypatch, observed):
        monkeypatch.setattr(s, "apply_control", lambda: None)
        monkeypatch.setattr(s, "reset_failure_list", lambda: None)
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s, "reconcile_in_flight", lambda f: {})
        monkeypatch.setattr(s, "stats_start_run", lambda: None)
        monkeypatch.setattr(s, "stats_finish_run", lambda exit_status="ok": None)
        monkeypatch.setattr(s, "recover_pending_imports", lambda f: f)
        monkeypatch.setattr(s, "report_final_results", lambda c: None)
        monkeypatch.setattr(s, "run_grab_cycle",
                            lambda w, i, continuous=False: 0)

        def fake_collect():
            # What the gate looked like at the moment the stream claimed.
            observed["disk_paused"] = s.disk_pause_event.is_set()
            observed["limit"] = s._claim_limit()
            return []

        monkeypatch.setattr(s, "collect_wanted_records", fake_collect)

    def test_a_stream_starting_on_a_full_disk_claims_nothing(
            self, s, monkeypatch, free_space):
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        observed = {}
        self._deps(s, monkeypatch, observed)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        s._run_continuous()
        assert observed["disk_paused"] is True
        assert observed["limit"] == 0

    def test_a_stream_starting_on_a_healthy_disk_claims_normally(
            self, s, monkeypatch, free_space):
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 500 * GB
        observed = {}
        self._deps(s, monkeypatch, observed)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        s._run_continuous()
        assert observed["disk_paused"] is False
        assert observed["limit"] == 10

    def test_the_startup_status_says_paused(self, s, monkeypatch, free_space):
        # Otherwise the panel reads "running" until the first poll corrects it,
        # on a daemon that is admitting nothing.
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        observed, published = {}, []
        self._deps(s, monkeypatch, observed)
        monkeypatch.setattr(s, "update_status", lambda **k: published.append(k))
        s._run_continuous()
        assert published[0]["state"] == "paused"
        assert published[0]["pause_reason"] == "disk"

    def test_the_startup_status_carries_the_offload_block(
            self, s, monkeypatch, free_space):
        # Overflow offload: the panel reads `offload` off the same status write.
        s.max_admitted_albums = 10
        s.disk_headroom_gb = 10
        free_space["free"] = 8 * GB
        observed, published = {}, []
        self._deps(s, monkeypatch, observed)
        monkeypatch.setattr(s, "update_status", lambda **k: published.append(k))
        s._run_continuous()
        assert published[0]["offload"]["state"] == "off"


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
class TestConfig:
    def _config(self, **download_settings):
        cfg = configparser.ConfigParser(interpolation=None)
        cfg["Slskd"] = {
            "api_key": "key", "download_dir": "/dl", "host_url": "http://slskd",
            "url_base": "/", "delete_searches": "False",
            "stalled_speed_threshold": "200", "stalled_speed_polls": "5",
        }
        cfg["Seekr"] = {"host_url": "http://seekr"}
        cfg["Search Settings"] = {"ignored_users": ""}
        cfg["Download Settings"] = dict(download_settings)
        return cfg

    def test_defaults_to_off(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config())
        assert s.disk_headroom_gb == 0
        assert s.disk_resume_gb == 0

    def test_reads_both_thresholds(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config(disk_headroom_gb="10", disk_resume_gb="20"))
        assert s.disk_headroom_gb == 10
        assert s.disk_resume_gb == 20

    def test_accepts_fractional_gigabytes(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config(disk_headroom_gb="10.5"))
        assert s.disk_headroom_gb == pytest.approx(10.5)

    def test_negative_thresholds_are_floored_at_zero(self, s, monkeypatch):
        # A negative headroom would be a floor no disk can ever reach — off, not
        # a gate that never fires for a reason nobody can see.
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config(disk_headroom_gb="-5", disk_resume_gb="-1"))
        assert s.disk_headroom_gb == 0
        assert s.disk_resume_gb == 0
