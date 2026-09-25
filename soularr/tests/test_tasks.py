"""
Tests for soularr/tasks.py — the exclusive maintenance-task state machine
behind force import: request/single-flight, the drain predicate, discovery of
untracked album folders, the per-folder import, and the service() lifecycle.
"""
import os
import json
import threading

import pytest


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

        def fake_process(album_data, failed, recovering=False, **_):
            # Observed from inside the import, i.e. while the thread owns it.
            seen["owned_during"] = set(s._import_owned)

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        grab_list = {5: {"artist": "A", "title": "T", "files": [],
                         "import_state": "importing"}}
        monkeypatch.setattr(s, "_remove_album_downloads", lambda files: None)
        monkeypatch.setattr(s, "_release_album_load", lambda entry, album_id=None: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda path, gl: None)

        s.monitor._run_threaded_import({"album_id": 5, "files": []},
                                       grab_list, [], threading.Lock())

        assert seen["owned_during"] == {5}
        # Released on the way out, so a later force import may re-drive it.
        assert s._import_owned == set()

    def test_ownership_is_released_even_when_the_import_raises(self, s, monkeypatch):
        def boom(album_data, failed, recovering=False, **_):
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

    def test_a_failed_copy_leaves_the_album_unowned(self, s, monkeypatch):
        """Ownership was taken BEFORE the copy and released only by a try/finally
        that starts AFTER it, so a copy that raised stranded the album in
        _import_owned: the poll's launch, the orphan pass and later force imports
        all skip an owned album, so it sat "importing" until a restart. The
        copy did raise for real -- racing the poll's importing mark (1 per
        ~2-4M transitions, every hit leaked)."""
        from soularr import tasks
        monkeypatch.setattr(s, "process_completed_album",
                            lambda *a, **k: pytest.fail("must not import on a failed copy"))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)

        def copy_fails(entry):
            raise RuntimeError("dictionary changed size during iteration")
        monkeypatch.setattr(tasks.copy, "deepcopy", copy_fails)
        grab_list = {1: self._entry()}
        with pytest.raises(RuntimeError):
            tasks.run_journal_half(grab_list)
        assert 1 not in s._import_owned
        assert grab_list[1]["import_state"] == "importing", "still re-drivable"

    def test_redrives_every_importing_entry(self, s, monkeypatch):
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False, **_: driven.append(ad["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry(), 2: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert sorted(driven) == [1, 2]
        assert s.tasks.snapshot()["journal_done"] == 2

    def test_ignores_entries_that_are_still_downloading(self, s, monkeypatch):
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False, **_: driven.append(ad["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry(), 2: self._entry(import_state=None)}
        s.tasks.run_journal_half(grab_list)
        assert driven == [1]

    def test_skips_an_album_a_live_thread_owns(self, s, monkeypatch):
        # The drain normally empties _import_owned first; this is the
        # drain-timeout path, where a straggler may still be importing.
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False, **_: driven.append(ad["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        s._import_owned.add(1)
        grab_list = {1: self._entry(), 2: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert driven == [2]

    def test_owns_each_album_while_importing_it(self, s, monkeypatch):
        """The pass runs on its own thread beside the driver's orphan re-drive.
        Unowned, the orphan pass would see the same "importing" album mid-import
        and import it a second time."""
        seen = {}

        def fake_process(ad, failed, recovering=False, **_):
            seen[ad["album_id"]] = set(s._import_owned)

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        s.tasks.run_journal_half({1: self._entry(), 2: self._entry()})
        assert seen == {1: {1}, 2: {2}}
        assert s._import_owned == set()

    def test_releases_ownership_when_the_import_raises(self, s, monkeypatch, tmp_path):
        s.parked_imports_file_path = str(tmp_path / "parked.json")

        def boom(ad, failed, recovering=False, **_):
            raise RuntimeError("beets exploded")

        monkeypatch.setattr(s, "process_completed_album", boom)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert s._import_owned == set()
        assert grab_list[1]["import_attempts"] == 1

    def test_skips_an_album_claimed_after_the_pass_began(self, s, monkeypatch):
        """`pending` is read once; an album the orphan pass claims while an earlier
        album is importing must still be skipped when its turn comes."""
        driven = []

        def fake_process(ad, failed, recovering=False, **_):
            driven.append(ad["album_id"])
            if ad["album_id"] == 1:
                s._import_owned.add(2)       # the orphan pass takes album 2

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        s.tasks.run_journal_half({1: self._entry(), 2: self._entry()})
        assert driven == [1]

    def test_imports_a_copy_never_the_live_entry(self, s, monkeypatch, tmp_path):
        """process_completed_album writes to the entry and its file dicts with no
        lock, while the poll loop deep-copies the journal under grab_list_lock.
        On the live entry that is "dictionary changed size during iteration"."""
        s.parked_imports_file_path = str(tmp_path / "parked.json")
        live = {}

        def fake_process(ad, failed, recovering=False, **_):
            live["same"] = ad is grab_list[1]
            live["files_same"] = ad["files"][0] is grab_list[1]["files"][0]
            ad["import_folder"] = "/x"
            ad["files"][0]["import_path"] = "/x/a.flac"
            raise RuntimeError("still broken")

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry(files=[{"filename": "a.flac"}])}
        s.tasks.run_journal_half(grab_list)
        assert live == {"same": False, "files_same": False}
        assert "import_folder" not in grab_list[1]
        assert grab_list[1]["files"] == [{"filename": "a.flac"}]

    def test_terminal_entries_are_removed_from_the_grab_list(self, s, monkeypatch):
        monkeypatch.setattr(s, "process_completed_album",
                            lambda ad, failed, recovering=False, **_: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, gl: None)
        grab_list = {1: self._entry()}
        s.tasks.run_journal_half(grab_list)
        assert grab_list == {}

    def test_a_raising_album_stays_journaled_and_counts_failed(self, s, monkeypatch):
        def boom(ad, failed, recovering=False, **_):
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
                            lambda ad, failed, recovering=False, **_: None)
        monkeypatch.setattr(s, "save_grab_list_locked",
                            lambda p, gl: saved.append(dict(gl)))
        s.tasks.run_journal_half({1: self._entry()})
        assert saved and saved[-1] == {}


class TestDiscovery:
    def _album(self, tmp_path, name, filename="01.flac", age=3600):
        folder = tmp_path / name
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / filename
        f.write_text("audio")
        old = os.path.getmtime(f) - age
        os.utime(f, (old, old))
        os.utime(folder, (old, old))
        return str(folder)

    def test_finds_a_completed_untracked_folder(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        folder = self._album(tmp_path, "Artist - Album")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        assert s.tasks.discover_untracked_folders({}) == [folder]

    def test_ignores_a_folder_with_no_audio(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._album(tmp_path, "Artist - Album", filename="cover.jpg")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        assert s.tasks.discover_untracked_folders({}) == []

    def test_ignores_a_folder_a_grab_list_entry_claims(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._album(tmp_path, "Artist - Album")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        # Raw strings: slskd reports remote paths with backslash separators,
        # and "\01" would otherwise parse as an octal escape.
        grab_list = {1: {"files": [{"file_dir": r"remote\path\Artist - Album",
                                    "filename": r"x\01.flac"}]}}
        assert s.tasks.discover_untracked_folders(grab_list) == []

    def test_ignores_the_staging_subdir(self, s, tmp_path, monkeypatch):
        # .staging holds albums the normal path is mid-way through importing.
        s.slskd_download_dir = str(tmp_path)
        self._album(tmp_path, os.path.join(s.importer.STAGING_SUBDIR, "5", "Artist - Album"))
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        assert s.tasks.discover_untracked_folders({}) == []

    def test_ignores_needs_review_processed_and_duplicates(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        s.needs_review_dir = self._album(tmp_path, "review")
        s.processed_dir = self._album(tmp_path, "processed")
        s.duplicates_dir = self._album(tmp_path, "dupes")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        assert s.tasks.discover_untracked_folders({}) == []

    def test_ignores_a_folder_touched_within_the_quiet_window(self, s, tmp_path, monkeypatch):
        # A transfer slskd has not reported yet must not be handed to beets.
        s.slskd_download_dir = str(tmp_path)
        self._album(tmp_path, "Artist - Album", age=0)
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        assert s.tasks.discover_untracked_folders({}) == []

    def test_ignores_a_folder_with_an_incomplete_transfer(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._album(tmp_path, "Artist - Album")
        # Keyed by (username, file id); the VALUE carries filename + state.
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: {("peer", 1): {
                                "filename": r"@@x\Music\Artist - Album\01.flac",
                                "state": "InProgress"}})
        assert s.tasks.discover_untracked_folders({}) == []

    def test_an_unreadable_index_stops_the_sweep(self, s, tmp_path, monkeypatch):
        # fetch_downloads_index returning None means slskd could not be read at
        # all. Without it there is no way to tell a finished folder from one
        # being written, so sweep nothing rather than guess.
        s.slskd_download_dir = str(tmp_path)
        self._album(tmp_path, "Artist - Album")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        assert s.tasks.discover_untracked_folders({}) == []


class TestImportUntrackedFolder:
    def test_a_confident_match_reports_imported(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(s, "beets_import_album", lambda f: "imported")
        moved = []
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: moved.append((f, d, p)))
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "imported"
        # beets moved the audio itself; nothing to relocate.
        assert moved == []

    def test_a_weak_match_is_parked_for_review(self, s, monkeypatch, tmp_path):
        s.needs_review_dir = "/review"
        monkeypatch.setattr(s, "beets_import_album", lambda f: "needs_review")
        moved = []
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: moved.append((f, d, p)) or "/review/x")
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "parked"
        assert moved == [(str(tmp_path), "/review", "needs-review")]

    def test_a_discarded_album_is_not_reported_as_a_failure(
            self, s, monkeypatch, tmp_path):
        """The discard plugin disposed of the folder during the run, so there is
        nothing left to park. Falling through to the relocation below would fail
        on the missing source and report "failed" -- and "failed" here means the
        MACHINERY broke (see reaper.reap_untracked_downloads), which it did
        not."""
        s.needs_review_dir = "/review"
        s.discard_dir = "/discarded"
        monkeypatch.setattr(s, "beets_import_album", lambda f: "discarded")
        moved = []
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: moved.append((f, d, p)))
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "discarded"
        assert moved == []

    def test_a_duplicate_is_deleted(self, s, monkeypatch, tmp_path):
        # The default: the library already holds the release, so the swept copy
        # is surplus and the whole point of the sweep is to reclaim its space.
        s.slskd_download_dir = str(tmp_path)
        s.needs_review_dir = "/review"
        s.duplicates_dir = "/dupes"
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        (folder / "01.flac").write_text("audio")
        monkeypatch.setattr(s, "beets_import_album", lambda f: "duplicate")
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda *a, **k: pytest.fail("must not relocate"))
        assert s.tasks.import_untracked_folder(str(folder)) == "duplicate"
        assert not folder.exists()

    def test_a_deleted_duplicate_is_logged(self, s, monkeypatch, tmp_path, caplog):
        # The log is the only record that these bytes existed. Every other
        # outcome of this function writes a line; without one here an album
        # folder is deleted in silence, which is exactly the case an operator
        # watching the log would need to see.
        s.slskd_download_dir = str(tmp_path)
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        (folder / "01.flac").write_text("audio")
        monkeypatch.setattr(s, "beets_import_album", lambda f: "duplicate")
        with caplog.at_level("INFO"):
            assert s.tasks.import_untracked_folder(str(folder)) == "duplicate"
        assert str(folder) in caplog.text
        assert "deleted" in caplog.text

    def test_a_diverted_duplicate_names_where_it_went(
            self, s, monkeypatch, tmp_path, caplog):
        s.delete_duplicates = False
        s.duplicates_dir = "/dupes"
        monkeypatch.setattr(s, "beets_import_album", lambda f: "duplicate")
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: "/dupes/Artist - Album")
        with caplog.at_level("INFO"):
            s.tasks.import_untracked_folder(str(tmp_path))
        assert "/dupes/Artist - Album" in caplog.text

    def test_a_duplicate_that_cannot_be_cleared_reports_failed(
            self, s, monkeypatch, tmp_path):
        # It is still sitting in the download dir, so reporting "duplicate"
        # would count a folder the sweep did not actually clear.
        s.slskd_download_dir = str(tmp_path)
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        monkeypatch.setattr(s, "beets_import_album", lambda f: "duplicate")
        monkeypatch.setattr(s.shutil, "rmtree",
                            lambda p, **k: (_ for _ in ()).throw(OSError(13, "no")))
        assert s.tasks.import_untracked_folder(str(folder)) == "failed"
        assert folder.exists()

    def test_a_duplicate_goes_to_duplicates_dir_when_deletion_is_off(
            self, s, monkeypatch, tmp_path):
        s.delete_duplicates = False
        s.needs_review_dir = "/review"
        s.duplicates_dir = "/dupes"
        monkeypatch.setattr(s, "beets_import_album", lambda f: "duplicate")
        moved = []
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: moved.append((f, d, p)) or "/dupes/x")
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "duplicate"
        assert moved == [(str(tmp_path), "/dupes", "duplicates")]

    def test_a_duplicate_falls_back_to_review_when_no_duplicates_dir(
            self, s, monkeypatch, tmp_path):
        s.delete_duplicates = False
        s.needs_review_dir = "/review"
        s.duplicates_dir = None
        monkeypatch.setattr(s, "beets_import_album", lambda f: "duplicate")
        moved = []
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: moved.append((f, d, p)) or "/review/x")
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "duplicate"
        assert moved[0][1] == "/review"

    def test_a_beets_failure_reports_failed_and_leaves_the_folder(
            self, s, monkeypatch, tmp_path):
        def boom(folder, **_):
            raise RuntimeError("beet exited 1")

        monkeypatch.setattr(s, "beets_import_album", boom)
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda f, d, p: pytest.fail("must not relocate"))
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "failed"

    def test_a_failed_relocation_reports_failed(self, s, monkeypatch, tmp_path):
        s.needs_review_dir = "/review"
        monkeypatch.setattr(s, "beets_import_album", lambda f: "needs_review")
        # _relocate_album_folder returns None on failure — never the original
        # path — so the folder went nowhere and must not be reported as parked.
        monkeypatch.setattr(s, "_relocate_album_folder", lambda f, d, p: None)
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "failed"

    def test_redundant_files_are_quarantined_before_beets(
            self, s, monkeypatch, tmp_path):
        # A single surplus "_<Ticks>" file weighs 99.0 against a 0.18 threshold,
        # so without this sweep beets parks nearly everything it is handed.
        s.dupe_quarantine_dir = "/dupes-quarantine"
        order = []
        monkeypatch.setattr(s.tasks.orphans, "sweep_folders",
                            lambda roots, q, apply=False: order.append("sweep")
                            or {"moved": 1})
        monkeypatch.setattr(s, "beets_import_album",
                            lambda f: order.append("beets") or "imported")
        s.tasks.import_untracked_folder(str(tmp_path))
        assert order == ["sweep", "beets"]

    def test_the_sweep_is_skipped_when_no_quarantine_dir_is_set(
            self, s, monkeypatch, tmp_path):
        s.dupe_quarantine_dir = ""
        monkeypatch.setattr(s.tasks.orphans, "sweep_folders",
                            lambda *a, **k: pytest.fail("must not sweep"))
        monkeypatch.setattr(s, "beets_import_album", lambda f: "imported")
        assert s.tasks.import_untracked_folder(str(tmp_path)) == "imported"


class TestRunPass:
    def test_runs_both_halves_and_counts_outcomes(self, s, monkeypatch):
        s.use_beets = True
        monkeypatch.setattr(s.tasks, "run_journal_half", lambda gl: None)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl: ["/dl/a", "/dl/b", "/dl/c"])
        outcomes = {"/dl/a": "imported", "/dl/b": "parked", "/dl/c": "duplicate"}
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: outcomes[f])
        result = s.tasks.run_pass({})
        assert result["imported"] == 1
        assert result["parked"] == 1
        assert result["duplicates"] == 1
        assert result["sweep_total"] == 3
        assert result["sweep_done"] == 3

    def test_the_journal_half_runs_before_the_sweep(self, s, monkeypatch):
        # Journaled albums have full metadata and account correctly; do them
        # first so an interruption loses the cheaper half.
        s.use_beets = True
        order = []
        monkeypatch.setattr(s.tasks, "run_journal_half",
                            lambda gl: order.append("journal"))
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl: order.append("discover") or [])
        s.tasks.run_pass({})
        assert order == ["journal", "discover"]

    def test_shutdown_stops_the_sweep_between_folders(self, s, monkeypatch):
        s.use_beets = True
        monkeypatch.setattr(s.tasks, "run_journal_half", lambda gl: None)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl: ["/dl/a", "/dl/b"])

        def stop_after_first(folder):
            s.shutdown_event.set()
            return "imported"

        monkeypatch.setattr(s.tasks, "import_untracked_folder", stop_after_first)
        result = s.tasks.run_pass({})
        assert result["sweep_done"] == 1
        assert result["interrupted"] is True

    def test_a_completed_pass_is_not_interrupted(self, s, monkeypatch):
        s.use_beets = True
        monkeypatch.setattr(s.tasks, "run_journal_half", lambda gl: None)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders", lambda gl: [])
        assert s.tasks.run_pass({})["interrupted"] is False

    def test_beets_disabled_is_a_clean_noop(self, s, monkeypatch):
        s.use_beets = False
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl: pytest.fail("must not sweep"))
        result = s.tasks.run_pass({})
        assert result["skipped"] == "beets disabled"


class TestService:
    def _stub_pass(self, s, monkeypatch, result=None):
        done = threading.Event()

        def fake_pass(grab_list):
            done.set()
            return result or dict(s.tasks.snapshot(), interrupted=False)

        monkeypatch.setattr(s.tasks, "run_pass", fake_pass)
        return done

    def test_service_is_a_noop_when_idle(self, s, monkeypatch):
        monkeypatch.setattr(s.tasks, "run_pass",
                            lambda gl: pytest.fail("must not run"))
        s.tasks.service({})
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE

    def test_service_waits_while_downloads_are_in_flight(self, s, monkeypatch):
        monkeypatch.setattr(s.tasks, "run_pass",
                            lambda gl: pytest.fail("must not run"))
        s.tasks.request_force_import(nonce=1)
        s.tasks.service({1: {"title": "A"}})
        assert s.tasks.snapshot()["state"] == s.tasks.QUEUED

    def test_service_starts_the_pass_once_drained(self, s, monkeypatch):
        done = self._stub_pass(s, monkeypatch)
        s.tasks.request_force_import(nonce=1)
        s.tasks.service({})
        assert done.wait(timeout=5) is True
        s.tasks.join(timeout=5)
        # The pass is retired by the NEXT service() call, not by the worker
        # exiting — the worker must never touch the pause or the control file.
        s.tasks.service({})
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE

    def test_service_starts_the_pass_when_the_deadline_expires(self, s, monkeypatch):
        s.force_import_drain_timeout = 0  # expire immediately
        done = self._stub_pass(s, monkeypatch)
        s.tasks.request_force_import(nonce=1)
        # Still downloading — but the deadline has passed, so it proceeds.
        s.tasks.service({1: {"title": "A"}})
        assert done.wait(timeout=5) is True

    def test_completion_clears_a_pause_it_imposed(self, s, monkeypatch):
        self._stub_pass(s, monkeypatch)
        s.tasks.request_force_import(nonce=1)
        s.tasks.service({})
        s.tasks.join(timeout=5)
        s.tasks.service({})  # observe completion
        assert s.pause_event.is_set() is False

    def test_completion_keeps_a_pause_the_operator_set(self, s, monkeypatch):
        self._stub_pass(s, monkeypatch)
        s.pause_event.set()
        s.tasks.request_force_import(nonce=1)
        s.tasks.service({})
        s.tasks.join(timeout=5)
        s.tasks.service({})
        assert s.pause_event.is_set() is True

    def test_a_pre_existing_pause_is_written_back_to_the_control_file(
            self, s, monkeypatch):
        # control.json has one slot, so "import" overwrote the operator's
        # "pause". Without writing it back the pause dies at the next restart.
        self._stub_pass(s, monkeypatch)
        s.pause_event.set()
        s.write_control(s.control_file_path, "import", nonce=1)
        s.tasks.request_force_import(nonce=1)
        s.tasks.service({})
        s.tasks.join(timeout=5)
        s.tasks.service({})
        assert s.read_control(s.control_file_path)["command"] == "pause"

    def test_completion_records_the_nonce(self, s, monkeypatch):
        self._stub_pass(s, monkeypatch)
        s.tasks.request_force_import(nonce=99)
        s.tasks.service({})
        s.tasks.join(timeout=5)
        s.tasks.service({})
        assert s.tasks.already_completed(99) is True

    def test_an_interrupted_pass_does_not_record_the_nonce(self, s, monkeypatch):
        self._stub_pass(s, monkeypatch,
                        result=dict(s.tasks.snapshot(), interrupted=True))
        s.tasks.request_force_import(nonce=99)
        s.tasks.service({})
        s.tasks.join(timeout=5)
        s.tasks.service({})
        # Deliberately unrecorded: the request resumes on the next start.
        assert s.tasks.already_completed(99) is False

    def test_a_crashing_pass_still_restores_the_pause(self, s, monkeypatch):
        def boom(grab_list, **_):
            raise RuntimeError("pass exploded")

        monkeypatch.setattr(s.tasks, "run_pass", boom)
        s.tasks.request_force_import(nonce=1)
        s.tasks.service({})
        s.tasks.join(timeout=5)
        s.tasks.service({})
        # A wedged pause would silently stop the downloader forever.
        assert s.pause_event.is_set() is False
        assert s.tasks.snapshot()["state"] == s.tasks.IDLE

    def test_queueing_publishes_the_state(self, s):
        # service() returns early while queued, so without a publish here the
        # status payload would never show the drain — the part an operator most
        # wants to see, since it can last the full timeout.
        s._status_enabled = True
        try:
            s.tasks.request_force_import(nonce=1)
            with open(s.status_file_path, encoding="utf-8") as f:
                assert json.load(f)["force_import"]["state"] == "queued"
        finally:
            s._status_enabled = False


class TestCallSites:
    """
    Deliberately structural. Driving a full monitor run or daemon loop to assert
    one call is far more setup than signal, and TestService already covers the
    behaviour; what these protect is that the call exists AT ALL. Replace them if
    the monitor ever grows a single-poll test helper.
    """

    def _source_of(self, module):
        with open(module.__file__, encoding="utf-8") as f:
            return f.read()

    def test_the_poll_loop_services_the_task(self, s):
        # The monitor poll is the only site that runs during a continuous
        # stream, which is the deployed shape — so it must service the request.
        assert "soularr.tasks.service(" in self._source_of(s.monitor)

    def test_the_daemon_idle_branch_services_the_task(self, s):
        # Discrete mode with nothing to do never enters the windowed poll, so a
        # request made while idle would otherwise sit until something downloaded.
        assert "soularr.tasks.service(" in self._source_of(s.daemon)


class TestForceImportCli:
    def test_trigger_writes_the_import_command(self, s, tmp_path):
        from soularr import force_import as cli
        assert cli.trigger(str(tmp_path)) is True
        assert s.read_control(str(tmp_path / "control.json"))["command"] == "import"

    def test_trigger_reports_failure_on_an_unwritable_dir(self, s):
        from soularr import force_import as cli
        assert cli.trigger("/nonexistent-dir-for-tests") is False


class TestProgressPublishing:
    def test_service_republishes_counters_while_running(self, s, monkeypatch):
        # The counters are mutated by run_pass on the WORKER thread. Nothing
        # else writes them out, so without a republish here the status payload
        # freezes at the running-transition snapshot -- sweep_total 0, which
        # reads as "nothing to do" rather than "not published yet", and the
        # panel shows no progress for the whole pass.
        import json as _json
        release = threading.Event()
        started = threading.Event()

        def slow_pass(grab_list):
            started.set()
            s.tasks._counters["sweep_total"] = 77
            s.tasks._counters["sweep_done"] = 6
            s.tasks._counters["imported"] = 6
            release.wait(timeout=5)
            return dict(s.tasks.snapshot(), interrupted=False)

        monkeypatch.setattr(s.tasks, "run_pass", slow_pass)
        s._status_enabled = True
        try:
            s.tasks.request_force_import(nonce=1)
            s.tasks.service({})           # starts the worker
            assert started.wait(timeout=5) is True
            s.tasks.service({})           # a later poll, worker still alive
            with open(s.status_file_path, encoding="utf-8") as f:
                published = _json.load(f)["force_import"]
            assert published["state"] == "running"
            assert published["sweep_total"] == 77
            assert published["sweep_done"] == 6
            assert published["imported"] == 6
        finally:
            release.set()
            s.tasks.join(timeout=5)
            s._status_enabled = False
