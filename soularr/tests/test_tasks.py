"""
Tests for soularr/tasks.py — the exclusive maintenance-task state machine
behind force import: request/single-flight, the drain predicate, discovery of
untracked album folders, the per-folder import, and the service() lifecycle.
"""
import os
import json
import threading


class TestRequestForceImport:
    def test_request_moves_idle_to_queued(self, s):
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE
        assert s.tasks.request_force_import(nonce=1) is True
        assert s.tasks.snapshot()["state"] == s.tasks.QUEUED

    def test_request_imposes_the_pause(self, s):
        assert s.pause_event.is_set() is False
        s.tasks.request_force_import(nonce=1)
        assert s.pause_event.is_set() is True

    def test_request_records_whether_pause_was_already_set(self, s):
        s.pause_event.set()
        s.tasks.request_force_import(nonce=1)
        # The operator paused first, so the force import did not impose it and
        # must not clear it on completion.
        assert s.tasks._pause_was_set is True

    def test_second_request_while_queued_is_refused(self, s):
        assert s.tasks.request_force_import(nonce=1) is True
        assert s.tasks.request_force_import(nonce=2) is False
        # ...and the first request's identity is untouched.
        assert s.tasks._nonce == 1

    def test_request_stamps_the_drain_deadline(self, s):
        s.force_import_drain_timeout = 900
        s.tasks.request_force_import(nonce=1)
        snap = s.tasks.snapshot()
        assert snap["drain_deadline_at"] - snap["requested_at"] == 900

    def test_snapshot_when_idle_reports_null_timestamps(self, s):
        snap = s.tasks.snapshot()
        assert snap["state"] == s.tasks.IDLE
        assert snap["requested_at"] is None
        assert snap["started_at"] is None
        assert snap["drain_deadline_at"] is None
        assert snap["last_result"] is None
        assert snap["imported"] == 0


class TestCompletionRecord:
    def test_record_then_already_completed(self, s):
        assert s.tasks.already_completed(7) is False
        assert s.tasks.record_completed(7) is True
        assert s.tasks.already_completed(7) is True

    def test_a_different_nonce_is_not_completed(self, s):
        s.tasks.record_completed(7)
        assert s.tasks.already_completed(8) is False

    def test_none_nonce_is_never_completed(self, s):
        # A nonce-less request has no identity to record, so it can never be
        # suppressed — it simply runs.
        s.tasks.record_completed(7)
        assert s.tasks.already_completed(None) is False

    def test_record_with_no_path_configured_is_a_noop(self, s):
        s.force_import_file_path = None
        assert s.tasks.record_completed(7) is False

    def test_corrupt_record_reads_as_not_completed(self, s):
        with open(s.force_import_file_path, "w") as f:
            f.write("{ not json")
        assert s.tasks.already_completed(7) is False

    def test_completed_nonce_is_refused_by_request(self, s):
        # The whole point: a persisted "import" command whose pass already ran
        # must not re-run when the daemon restarts and replays it.
        s.tasks.record_completed(7)
        assert s.tasks.request_force_import(nonce=7) is False
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE
        assert s.pause_event.is_set() is False

    def test_atomic_write_leaves_no_tmp(self, s):
        s.tasks.record_completed(7)
        d = os.path.dirname(s.force_import_file_path)
        assert not [f for f in os.listdir(d) if f.endswith(".tmp")]


class _FakeImportThreads:
    """Stands in for monitor.ImportThreads — only the liveness answer matters."""
    def __init__(self, alive):
        self._alive = alive

    def prune_and_any_alive(self):
        return self._alive


class TestDrained:
    def test_empty_grab_list_is_drained(self, s):
        assert s.tasks.drained({}) is True

    def test_a_live_download_is_not_drained(self, s):
        grab_list = {1: {"title": "A", "files": []}}
        assert s.tasks.drained(grab_list) is False

    def test_an_importing_entry_is_drained(self, s):
        # An album journaled "importing" has finished every transfer; it is the
        # force import's own work, not something to wait for.
        grab_list = {1: {"title": "A", "import_state": "importing"}}
        assert s.tasks.drained(grab_list) is True

    def test_a_live_import_thread_is_not_drained(self, s):
        assert s.tasks.drained({}, import_threads=_FakeImportThreads(True)) is False

    def test_a_finished_import_thread_is_drained(self, s):
        assert s.tasks.drained({}, import_threads=_FakeImportThreads(False)) is True

    def test_a_pending_enqueue_is_not_drained(self, s):
        assert s.tasks.drained({}, pending_enqueues=[1]) is False

    def test_no_pending_enqueues_is_drained(self, s):
        assert s.tasks.drained({}, pending_enqueues=[0]) is True


class TestDeadline:
    def test_not_expired_before_the_deadline(self, s):
        s.force_import_drain_timeout = 900
        s.tasks.request_force_import(nonce=1)
        assert s.tasks.deadline_expired(now=s.tasks.snapshot()["requested_at"]) is False

    def test_expired_after_the_deadline(self, s):
        s.force_import_drain_timeout = 900
        s.tasks.request_force_import(nonce=1)
        later = s.tasks.snapshot()["requested_at"] + 901
        assert s.tasks.deadline_expired(now=later) is True

    def test_zero_timeout_expires_immediately(self, s):
        # 0 means "do not wait at all", not "wait forever".
        s.force_import_drain_timeout = 0
        s.tasks.request_force_import(nonce=1)
        assert s.tasks.deadline_expired(now=s.tasks.snapshot()["requested_at"]) is True


class TestImportOwnership:
    def test_threaded_import_marks_and_releases_ownership(self, s, monkeypatch):
        seen = {}

        def fake_process(album_data, failed, recovering=False):
            # Observed from inside the import, i.e. while the thread owns it.
            seen["owned_during"] = set(s._import_owned)

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        grab_list = {5: {"artist": "A", "title": "T", "files": [],
                         "import_state": "importing"}}
        monkeypatch.setattr(s, "_remove_album_downloads", lambda files: None)
        monkeypatch.setattr(s, "_release_album_load", lambda entry: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda path, gl: None)

        s.monitor._run_threaded_import({"album_id": 5, "files": []},
                                       grab_list, [], threading.Lock())

        assert seen["owned_during"] == {5}
        # Released on the way out, so a later force import may re-drive it.
        assert s._import_owned == set()

    def test_ownership_is_released_even_when_the_import_raises(self, s, monkeypatch):
        def boom(album_data, failed, recovering=False):
            raise RuntimeError("beets exploded")

        monkeypatch.setattr(s, "process_completed_album", boom)
        s.monitor._run_threaded_import({"album_id": 5, "files": []},
                                       {}, [], threading.Lock())
        # A crashed import leaves the album journaled "importing" for recovery —
        # but it must NOT leave the id permanently owned, or the force import
        # would skip it forever.
        assert s._import_owned == set()


class TestJournalHalf:
    def _entry(self, **over):
        base = {"artist": "A", "title": "T", "files": [],
                "import_state": "importing"}
        base.update(over)
        return base

    def test_redrives_every_importing_entry(self, s, monkeypatch):
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False: driven.append(ad["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry(), 2: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert sorted(driven) == [1, 2]
        assert s.tasks.snapshot()["journal_done"] == 2

    def test_ignores_entries_that_are_still_downloading(self, s, monkeypatch):
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False: driven.append(ad["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry(), 2: self._entry(import_state=None)}
        s.tasks.run_journal_half(grab_list)
        assert driven == [1]

    def test_skips_an_album_a_live_thread_owns(self, s, monkeypatch):
        # The drain normally empties _import_owned first; this is the
        # drain-timeout path, where a straggler may still be importing.
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False: driven.append(ad["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        s._import_owned.add(1)
        grab_list = {1: self._entry(), 2: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert driven == [2]

    def test_terminal_entries_are_removed_from_the_grab_list(self, s, monkeypatch):
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert grab_list == {}

    def test_a_raising_album_stays_journaled_and_counts_failed(self, s, monkeypatch):
        def boom(ad, failed, recovering=False):
            raise RuntimeError("beets exploded")

        monkeypatch.setattr(s, "process_completed_album", boom)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry()}
        s.tasks.run_journal_half(grab_list)
        # Left marked importing so the next pass (or restart) retries it.
        assert grab_list[1]["import_state"] == "importing"
        assert s.tasks.snapshot()["failed"] == 1

    def test_persists_the_grab_list_after_mutating_it(self, s, monkeypatch):
        saved = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False: None)
        monkeypatch.setattr(s, "save_grab_list_locked",
                            lambda p, gl: saved.append(dict(gl)))
        s.tasks.run_journal_half({1: self._entry()})
        assert saved and saved[-1] == {}
