"""Albums journaled "importing" that no import thread owns are re-driven mid-run.

Before this, an album whose import thread raised stayed journaled
import_state="importing" with its audio in .staging/<album_id>/ until the process
restarted: _poll_cycle skips "importing" entries, and recover_pending_imports only
runs at stream start, which in continuous mode is process start. The staged bytes
sat outside every pipeline's reach -- and against the disk gate's resume threshold
-- for as long as the daemon stayed up.
"""
import threading
import time
from collections import deque

import pytest


def _entry(**extra):
    return {"import_state": "importing", "title": "T", "artist": "A",
            "files": [], **extra}


@pytest.fixture(autouse=True)
def _quiet_side_effects(s, monkeypatch, tmp_path):
    monkeypatch.setattr(s.claims, "may_import", lambda album_id: True)
    monkeypatch.setattr(s, "_remove_album_downloads", lambda files: None)
    monkeypatch.setattr(s, "save_grab_list_locked", lambda path, gl: None)
    s.parked_imports_file_path = str(tmp_path / "parked_imports.json")


def _redrive(s, grab_list, failed_grab=None):
    threads = s.monitor.ImportThreads()
    launched = s.monitor._redrive_orphaned_imports(
        grab_list, failed_grab if failed_grab is not None else [], threads,
        threading.Lock())
    for t in threads:
        t.join(5)
    return launched


class TestRedriveOrphanedImports:
    def test_re_drives_an_orphan_in_recovery_mode_and_retires_it(self, s, monkeypatch):
        calls = []

        def fake_process(album_data, failed, recovering=False, **_):
            calls.append((album_data["album_id"], recovering))

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        grab_list = {7: _entry()}

        assert _redrive(s, grab_list) == [7]
        # recovering=True: the album's files are already staged, and only the
        # recovery path treats an already-staged file as moved.
        assert calls == [(7, True)]
        assert grab_list == {}, "a finished re-drive must leave the journal"
        assert s._import_owned == set()

    def test_leaves_owned_and_downloading_albums_alone(self, s, monkeypatch):
        monkeypatch.setattr(s, "process_completed_album",
                            lambda *a, **k: pytest.fail("re-drove a live album"))
        s._import_owned.add(1)
        grab_list = {1: _entry(), 2: {"title": "T", "artist": "A", "files": []}}

        assert _redrive(s, grab_list) == []
        assert set(grab_list) == {1, 2}

    def test_the_worker_gets_a_copy_not_the_journaled_entry(self, s, monkeypatch):
        seen = {}

        def fake_process(album_data, failed, recovering=False, **_):
            seen["same"] = album_data is grab_list[7]
            raise RuntimeError("still broken")

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        grab_list = {7: _entry()}
        _redrive(s, grab_list)
        assert seen["same"] is False

    def test_a_failed_re_drive_is_counted_and_stays_journaled(self, s, monkeypatch):
        def boom(album_data, failed, recovering=False, **_):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(s, "process_completed_album", boom)
        grab_list = {7: _entry()}
        for expected in (1, 2):
            _redrive(s, grab_list)
            assert grab_list[7]["import_attempts"] == expected
            s.record_import_success()   # other albums import in between
            assert grab_list[7]["import_state"] == "importing"
        assert s._import_owned == set()

    def test_parks_at_the_ceiling_and_leaves_the_journal(self, s, monkeypatch):
        """Without the ceiling a deterministic failure would be retried every
        interval for the life of the daemon."""
        def boom(album_data, failed, recovering=False, **_):
            raise OSError(36, "File name too long")

        monkeypatch.setattr(s, "process_completed_album", boom)
        grab_list = {7: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS):
            _redrive(s, grab_list)
            s.record_import_success()   # other albums import in between
        assert 7 not in grab_list
        parked = s.load_parked_imports(s.parked_imports_file_path)
        assert parked[7]["import_attempts"] == s.MAX_IMPORT_RECOVERY_ATTEMPTS

    def test_an_unreachable_seekr_is_not_counted(self, s, monkeypatch):
        def unreachable(album_data, failed, recovering=False, **_):
            raise s.claims.ClaimUnavailable("connect timeout")

        monkeypatch.setattr(s, "process_completed_album", unreachable)
        grab_list = {7: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS + 1):
            _redrive(s, grab_list)
        assert grab_list[7].get("import_attempts", 0) == 0
        assert grab_list[7]["import_state"] == "importing"

    def test_a_normal_import_crash_is_still_not_counted(self, s, monkeypatch):
        """The first crash comes from the normal path; the re-drives count."""
        def boom(album_data, failed, recovering=False, **_):
            raise RuntimeError("beets exploded")

        monkeypatch.setattr(s, "process_completed_album", boom)
        grab_list = {7: _entry()}
        s.monitor._run_threaded_import(dict(grab_list[7], album_id=7), grab_list,
                                       [], threading.Lock())
        assert "import_attempts" not in grab_list[7]


class TestOutageIsNotCounted:
    """A failure counts toward the ceiling only if some album has imported since
    this one last failed. When everything fails -- a full disk, beets or the MB
    mirror down -- the fault is the stack's, and counting it would send every
    staged album to review and off the wanted list after ~50 minutes."""

    def _fail(self, s, entry, album_id=7):
        return s.count_failed_import_attempt(entry, album_id, "re-drive",
                                             OSError(28, "No space left"))

    def test_a_repeat_failure_with_no_import_between_is_not_counted(self, s):
        entry = _entry()
        self._fail(s, entry)
        self._fail(s, entry)
        self._fail(s, entry)
        assert entry["import_attempts"] == 1

    def test_it_counts_once_another_album_has_imported(self, s):
        entry = _entry()
        self._fail(s, entry)
        s.record_import_success()
        self._fail(s, entry)
        assert entry["import_attempts"] == 2

    def test_the_first_failure_after_a_restart_counts(self, s, monkeypatch):
        entry = _entry()
        self._fail(s, entry)
        monkeypatch.setattr(s, "_import_process_token", "a-new-process")
        self._fail(s, entry)
        assert entry["import_attempts"] == 2

    def test_the_mark_survives_the_journal(self, s):
        """It is written into grab_list.json, so it must be JSON-shaped: a tuple
        would come back a list and never compare equal again."""
        import json
        entry = _entry()
        self._fail(s, entry)
        entry = json.loads(json.dumps(entry))
        self._fail(s, entry)
        assert entry["import_attempts"] == 1

    def test_a_long_outage_never_reaches_review(self, s, monkeypatch, tmp_path):
        """The re-drive path end to end: the mark must be written back to the
        live journal, or every re-drive looks like a first failure."""
        def boom(album_data, failed, recovering=False, **_):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(s, "process_completed_album", boom)
        grab_list = {7: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS * 3):
            _redrive(s, grab_list)
        assert grab_list[7]["import_attempts"] == 1
        assert s.load_parked_imports(s.parked_imports_file_path) == {}


class TestLaunchImportOwnership:
    def test_the_album_is_owned_before_its_thread_runs(self, s, monkeypatch):
        """_poll_cycle journals "importing" and then starts the thread; the thread
        used to claim ownership only once it was scheduled. In that gap a re-drive
        pass (or a force import) saw an unowned "importing" album and imported it
        a second time."""
        started = []

        class _HeldThread:
            def __init__(self, target, args, daemon):
                started.append(args[0]["album_id"])

            def start(self):
                pass            # never scheduled: the gap, held open

            def is_alive(self):
                return True

        monkeypatch.setattr(s.monitor.threading, "Thread", _HeldThread)
        grab_list = {7: _entry(album_id=7)}
        threads = s.monitor.ImportThreads()
        s.monitor._launch_import(grab_list[7], grab_list, [], threads,
                                 threading.Lock())

        assert 7 in s._import_owned
        assert s.monitor._redrive_orphaned_imports(
            grab_list, [], threads, threading.Lock()) == []
        assert started == [7]

    def test_a_thread_that_cannot_start_releases_ownership(self, s, monkeypatch):
        class _Unstartable:
            def __init__(self, target, args, daemon):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(s.monitor.threading, "Thread", _Unstartable)
        grab_list = {7: _entry(album_id=7)}
        with pytest.raises(RuntimeError):
            s.monitor._launch_import(grab_list[7], grab_list, [],
                                     s.monitor.ImportThreads(), threading.Lock())
        assert s._import_owned == set()


class TestOwnershipIsCheckAndTake:
    """A force import (tasks.run_journal_half) claims albums on its own thread with
    a locked check-and-take. Every launcher here must do the same, or the two
    both import one album -- and the first to finish clears the ownership while the
    other still runs, so the next orphan pass launches a third."""

    def _held_threads(self, s, monkeypatch, started):
        class _HeldThread:
            def __init__(self, target, args, daemon):
                self._id = args[0]["album_id"]

            def start(self):
                started.append(self._id)

            def is_alive(self):
                return True

        monkeypatch.setattr(s.monitor.threading, "Thread", _HeldThread)

    def test_an_album_someone_else_owns_is_not_launched(self, s, monkeypatch):
        started = []
        self._held_threads(s, monkeypatch, started)
        s._import_owned.add(7)          # the force import got there first
        threads = s.monitor.ImportThreads()
        launched = s.monitor._launch_import(_entry(album_id=7), {7: _entry()}, [],
                                            threads, threading.Lock())
        assert launched is False
        assert started == [] and len(threads) == 0
        assert s._import_owned == {7}, "the other importer keeps its ownership"

    def test_the_orphan_pass_owns_in_the_snapshot_lock(self, s, monkeypatch):
        """Ownership is taken where the orphans were seen unowned, not per launch:
        by the time the first launch runs, every orphan is already owned."""
        seen = []

        def spy(entry, *a, **k):
            seen.append(set(s._import_owned))
            return True

        monkeypatch.setattr(s.monitor, "_launch_import", spy)
        s.monitor._redrive_orphaned_imports({1: _entry(), 2: _entry()}, [],
                                            s.monitor.ImportThreads(),
                                            threading.Lock())
        assert seen[0] == {1, 2}

    def test_a_failed_launch_releases_it_and_every_unreached_orphan(
            self, s, monkeypatch):
        calls = []

        def launch(entry, *a, **k):
            calls.append(entry["album_id"])
            if len(calls) == 2:
                raise RuntimeError("can't start new thread")
            return True

        monkeypatch.setattr(s.monitor, "_launch_import", launch)
        with pytest.raises(RuntimeError):
            s.monitor._redrive_orphaned_imports(
                {1: _entry(), 2: _entry(), 3: _entry()}, [],
                s.monitor.ImportThreads(), threading.Lock())
        # 1 launched (its thread owns it); 2 raised and 3 was never reached.
        assert s._import_owned == {1}


class TestWindowedDriverReDrives:
    def test_a_long_running_driver_re_drives_an_orphan(self, s, monkeypatch):
        """The driver, not a restart, is what clears .staging."""
        s.max_active_albums = 2
        monkeypatch.setattr(s.monitor, "ORPHAN_IMPORT_RETRY_SECONDS", 0)
        redriven = []

        def fake_redrive(grab_list, failed_grab, import_threads, lock):
            redriven.append(set(grab_list))
            grab_list.pop(7, None)
            return [7]

        polls = {"n": 0}

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            polls["n"] += 1
            # Keep one live download for a few polls so the driver keeps looping.
            if polls["n"] >= 3:
                grab_list.pop(1, None)
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s.monitor, "_redrive_orphaned_imports", fake_redrive)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        grab = {1: {"title": "T", "artist": "A", "files": []}, 7: _entry()}
        s.monitor_downloads_windowed(grab, deque(), [], [], set(), {})
        assert redriven and 7 in redriven[0]

    def test_it_waits_the_interval_before_re_driving(self, s, monkeypatch):
        s.max_active_albums = 2
        monkeypatch.setattr(s.monitor, "ORPHAN_IMPORT_RETRY_SECONDS", 3600)
        monkeypatch.setattr(s.monitor, "_redrive_orphaned_imports",
                            lambda *a, **k: pytest.fail("re-drove too early"))
        monkeypatch.setattr(s, "_poll_cycle",
                            lambda gl, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed({7: _entry()}, deque(), [], [], set(), {})

    def test_it_re_drives_while_paused_for_disk(self, s, monkeypatch):
        """The operator's case: the stack is paused on disk headroom, and the only
        thing that can free .staging is importing what sits there."""
        s.max_active_albums = 2
        monkeypatch.setattr(s, "check_disk_gate", lambda: True)
        redriven = []

        def fake_redrive(grab_list, failed_grab, import_threads, lock):
            redriven.append(set(grab_list))
            return []

        monkeypatch.setattr(s.monitor, "_redrive_orphaned_imports", fake_redrive)
        polls = {"n": 0}

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            polls["n"] += 1
            if polls["n"] >= 2:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed({7: _entry()}, deque(), [], [], set(), {},
                                     continuous=True)
        assert redriven and 7 in redriven[0]

    def test_a_continuous_stream_re_drives_prior_run_residuals_at_once(
            self, s, monkeypatch):
        """_run_continuous no longer re-drives residuals before the stream; the
        driver's first poll must, or they wait a full interval."""
        s.max_active_albums = 2
        monkeypatch.setattr(s.monitor, "ORPHAN_IMPORT_RETRY_SECONDS", 3600)
        redriven = []
        monkeypatch.setattr(s.monitor, "_redrive_orphaned_imports",
                            lambda gl, *a: redriven.append(set(gl)) or [])

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        s.monitor_downloads_windowed({7: _entry()}, deque(), [], [], set(), {},
                                     continuous=True)
        assert len(redriven) == 1

    def test_a_re_drive_restamps_so_the_valve_meters_it(self, s, monkeypatch):
        monkeypatch.setattr(s.monitor, "_launch_import", lambda *a, **k: None)
        grab_list = {7: _entry(import_started_at=1.0)}
        before = time.time()
        s.monitor._redrive_orphaned_imports(grab_list, [], s.monitor.ImportThreads(),
                                            threading.Lock())
        assert grab_list[7]["import_started_at"] >= before


class TestCrashToRetryEndToEnd:
    """The whole path, through the real _poll_cycle, _run_threaded_import and
    _redrive_orphaned_imports: an album completes, its import crashes, the next
    orphan pass re-drives it in recovery mode, and it leaves the journal."""

    def test_a_crashed_import_is_retried_and_retired(self, s, monkeypatch, mock_slskd):
        s.max_active_albums = 2
        monkeypatch.setattr(s.monitor, "ORPHAN_IMPORT_RETRY_SECONDS", 0)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        calls = []

        def process(album_data, failed, recovering=False, **_):
            calls.append(recovering)
            if not recovering:
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(s, "process_completed_album", process)
        # The same completed-album shape test_monitoring drives _poll_cycle with.
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        grab_list = {7: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f",
                       "status": {"state": "Completed, Succeeded",
                                  "bytesTransferred": 10, "averageSpeed": 0}}],
        }}
        polls = {"n": 0}
        real_poll = s._poll_cycle

        def poll(gl, fg, it, lock):
            polls["n"] += 1
            result = real_poll(gl, fg, it, lock)
            for t in it:
                t.join(5)
            if not gl or polls["n"] > 10:
                s.shutdown_event.set()
            return result

        monkeypatch.setattr(s, "_poll_cycle", poll)
        s.monitor_downloads_windowed(grab_list, deque(), [], [], set(), {},
                                     continuous=True)
        assert calls == [False, True], "crash, then one recovery-mode re-drive"
        assert grab_list == {}
        assert s._import_owned == set()
