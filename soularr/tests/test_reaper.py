"""
Tests for soularr/reaper.py — the periodic sweep that reclaims the storage the
import pipeline leaves behind: already-in-the-library copies, quarantined
surplus files, and album folders sitting untracked in the slskd download dir.

This is the only code in Soularr that deletes audio without an operator asking,
so most of what is asserted here is what it REFUSES to do.
"""
import os
import time

import pytest


DAY = 86400


def _aged(path, age):
    """Backdate `path` (and everything under it) by `age` seconds."""
    when = time.time() - age
    for root, dirs, files in os.walk(path):
        for name in files:
            os.utime(os.path.join(root, name), (when, when))
        for name in dirs:
            os.utime(os.path.join(root, name), (when, when))
    if os.path.isdir(path) or os.path.isfile(path):
        os.utime(path, (when, when))


def _album(parent, name, age=2 * DAY, size=10):
    folder = parent / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "01.flac").write_text("x" * size)
    _aged(str(folder), age)
    return folder


# --------------------------------------------------------------------------- #
# _newest_mtime — the age every deletion decision rests on
# --------------------------------------------------------------------------- #
class TestNewestMtime:
    def test_reports_the_newest_file_in_the_tree(self, s, tmp_path):
        # A multi-disc album still downloading into CD2: everything visible from
        # the top level is old, and only a file one directory down is recent. A
        # top-level-only reading calls this ancient and deletes a live download.
        album = _album(tmp_path, "Artist - Album", age=10 * DAY)
        disc = album / "CD2"
        disc.mkdir()
        (disc / "01.flac").write_text("audio")
        _aged(str(album), 10 * DAY)
        os.utime(str(disc / "01.flac"), None)
        assert s.reaper._newest_mtime(str(album)) > time.time() - 60

    def test_a_plain_file_reports_its_own_mtime(self, s, tmp_path):
        # dupe_quarantine_dir holds loose files, not album folders.
        stray = tmp_path / "surplus.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        assert s.reaper._newest_mtime(str(stray)) == pytest.approx(
            time.time() - 2 * DAY, abs=5)

    def test_an_unstattable_path_reports_none_not_zero(self, s, tmp_path):
        # None, never 0. Zero is "the epoch", i.e. older than every cutoff, so
        # returning it would delete the entry we know least about.
        assert s.reaper._newest_mtime(str(tmp_path / "gone")) is None

    def test_an_unreadable_subdirectory_reports_none(
            self, s, tmp_path, monkeypatch):
        album = _album(tmp_path, "Artist - Album")

        def denied(path, **kw):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.reaper.os, "scandir", denied)
        assert s.reaper._newest_mtime(str(album)) is None

    def test_a_file_that_vanishes_mid_walk_does_not_lose_the_age(
            self, s, tmp_path, monkeypatch):
        # A racing delete tells us nothing about the entry's age; treating it as
        # unknowable would keep crud on disk for ever.
        album = _album(tmp_path, "Artist - Album", age=2 * DAY)
        real_getmtime = s.reaper.os.path.getmtime

        def sometimes_gone(path):
            if path.endswith("01.flac"):
                raise FileNotFoundError(2, "No such file", path)
            return real_getmtime(path)

        monkeypatch.setattr(s.reaper.os.path, "getmtime", sometimes_gone)
        assert s.reaper._newest_mtime(str(album)) == pytest.approx(
            time.time() - 2 * DAY, abs=5)


# --------------------------------------------------------------------------- #
# reap_directory_contents — duplicates_dir and dupe_quarantine_dir
# --------------------------------------------------------------------------- #
class TestReapDirectoryContents:
    def test_removes_an_entry_older_than_the_cutoff(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        album = _album(tmp_path / "dupes", "Artist - Album", age=2 * DAY)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert not album.exists()
        assert report["removed"] == 1
        assert report["errors"] == 0

    def test_keeps_an_entry_newer_than_the_cutoff(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        album = _album(tmp_path / "dupes", "Artist - Album", age=0)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert album.exists()
        assert report["removed"] == 0

    def test_the_root_itself_survives_an_empty_sweep(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        os.makedirs(s.duplicates_dir)
        s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert os.path.isdir(s.duplicates_dir)

    def test_the_root_survives_a_sweep_that_removes_everything_in_it(
            self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "A - One")
        _album(tmp_path / "dupes", "B - Two")
        s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert os.path.isdir(s.duplicates_dir)
        assert os.listdir(s.duplicates_dir) == []

    def test_removes_loose_files_too(self, s, tmp_path):
        # dupe_quarantine_dir holds surplus FILES, not album folders.
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        os.makedirs(s.dupe_quarantine_dir)
        stray = tmp_path / "quarantine" / "track_638000000000000000.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        report = s.reaper.reap_directory_contents(
            s.dupe_quarantine_dir, time.time() - DAY, "quarantine")
        assert not stray.exists()
        assert report["removed"] == 1

    def test_reports_the_bytes_reclaimed(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "Artist - Album", size=1234)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert report["bytes"] == 1234

    def test_an_unset_root_is_a_clean_noop(self, s):
        report = s.reaper.reap_directory_contents(None, time.time(), "duplicates")
        assert report == {"removed": 0, "bytes": 0, "errors": 0}

    def test_a_missing_root_is_a_clean_noop(self, s, tmp_path):
        # An install that never configured the directory, or one that has not
        # filed anything yet. Absent is a real empty answer, not a failure.
        report = s.reaper.reap_directory_contents(
            str(tmp_path / "never-created"), time.time(), "duplicates")
        assert report == {"removed": 0, "bytes": 0, "errors": 0}

    def test_an_unreadable_root_is_an_error_not_an_empty_answer(
            self, s, tmp_path, monkeypatch):
        # The distinction the rest of this codebase turns on: FileNotFoundError
        # means "nothing here", every other OSError means "we could not look".
        # Reporting the latter as a clean zero hides a directory filling forever.
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "Artist - Album")

        def denied(path):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.os, "listdir", denied)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert report["errors"] == 1
        assert report["removed"] == 0

    def test_one_failing_entry_does_not_stop_the_rest(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "A - One")
        bad = _album(tmp_path / "dupes", "B - Two")
        _album(tmp_path / "dupes", "C - Three")
        real_rmtree = s.shutil.rmtree

        def rmtree(path, **kw):
            if os.path.normpath(path) == os.path.normpath(str(bad)):
                raise PermissionError(13, "Permission denied", path)
            return real_rmtree(path, **kw)

        s.shutil.rmtree = rmtree
        try:
            report = s.reaper.reap_directory_contents(
                s.duplicates_dir, time.time() - DAY, "duplicates")
        finally:
            s.shutil.rmtree = real_rmtree
        assert report["removed"] == 2
        assert report["errors"] == 1
        assert bad.exists()

    def test_an_entry_whose_age_cannot_be_read_is_kept(
            self, s, tmp_path, monkeypatch):
        # An unreadable mtime must never be treated as "ancient". Encoding
        # unknown as a plausible value is how every real defect in this codebase
        # has started, and here the plausible value deletes an album.
        s.duplicates_dir = str(tmp_path / "dupes")
        album = _album(tmp_path / "dupes", "Artist - Album")
        monkeypatch.setattr(s.reaper, "_newest_mtime", lambda p: None)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert album.exists()
        assert report["removed"] == 0
        assert report["errors"] == 1

    def test_a_protected_entry_is_refused(self, s, tmp_path):
        # needs_review_dir configured INSIDE duplicates_dir is a misconfiguration,
        # but the guard is what stops it costing the review queue.
        s.duplicates_dir = str(tmp_path / "dupes")
        s.needs_review_dir = str(tmp_path / "dupes" / "review")
        os.makedirs(s.needs_review_dir)
        _aged(s.needs_review_dir, 2 * DAY)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert os.path.isdir(s.needs_review_dir)
        assert report["removed"] == 0


# --------------------------------------------------------------------------- #
# reap_untracked_downloads — the slskd download dir
# --------------------------------------------------------------------------- #
class TestReapUntrackedDownloads:
    def _setup(self, s, tmp_path, monkeypatch, outcomes):
        """Discover the named folders and return `outcomes[folder basename]`."""
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folders = {name: _album(tmp_path, name) for name in outcomes}
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(f) for f in folders.values()])
        monkeypatch.setattr(
            s.tasks, "import_untracked_folder",
            lambda f: outcomes[os.path.basename(f)])
        # The end-of-pass re-check: slskd holds nothing and nothing is journaled.
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        return folders

    def test_a_folder_claimed_during_the_pass_is_not_deleted(
            self, s, tmp_path, monkeypatch):
        # A pass can run for hours, and the stack keeps claiming albums the whole
        # time. A folder that was untracked when the sweep started can be the one
        # a new download is writing into by the time the sweep reaches it.
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "failed"})
        monkeypatch.setattr(
            s, "load_grab_list",
            lambda p: {9: {"files": [{"file_dir": r"remote\path\A - One",
                                      "filename": r"remote\path\A - One\01.flac"}]}})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folders["A - One"].exists()
        assert report["removed"] == 0

    def test_a_folder_with_a_live_transfer_at_the_end_is_not_deleted(
            self, s, tmp_path, monkeypatch):
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "failed"})
        monkeypatch.setattr(
            s, "fetch_downloads_index",
            lambda: {("peer", 1): {"filename": r"@@x\Music\A - One\01.flac",
                                   "state": "InProgress"}})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folders["A - One"].exists()
        assert report["removed"] == 0

    def test_an_unreadable_index_at_the_end_deletes_nothing(
            self, s, tmp_path, monkeypatch):
        # Same rule discovery uses: without the index there is no way to tell a
        # finished folder from one being written into. Defer, never guess.
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "failed"})
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folders["A - One"].exists()
        assert report["removed"] == 0
        assert report["errors"] == 1

    def test_an_unreadable_grab_list_at_the_end_deletes_nothing(
            self, s, tmp_path, monkeypatch):
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "failed"})

        def unreadable(path):
            raise OSError(5, "I/O error", path)

        monkeypatch.setattr(s, "load_grab_list", unreadable)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folders["A - One"].exists()
        assert report["errors"] == 1

    def test_the_recheck_costs_one_query_however_many_folders(
            self, s, tmp_path, monkeypatch):
        # It is one confirmation for the pass, not one per album — the sweep can
        # face hundreds of folders and slskd is already the busiest thing here.
        self._setup(s, tmp_path, monkeypatch,
                    {"A - One": "failed", "B - Two": "failed", "C - Three": "failed"})
        queries = []
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: queries.append(1) or {})
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert len(queries) == 1

    def test_nothing_to_delete_asks_slskd_nothing(
            self, s, tmp_path, monkeypatch):
        self._setup(s, tmp_path, monkeypatch, {"A - One": "imported"})
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: pytest.fail("must not query slskd"))
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)

    def test_a_folder_that_did_not_import_is_deleted(
            self, s, tmp_path, monkeypatch):
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "failed"})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert not folders["A - One"].exists()
        assert report["removed"] == 1
        assert report["failed"] == 1

    def test_an_imported_folder_is_not_deleted(self, s, tmp_path, monkeypatch):
        # beets moved the audio into the library itself; whatever is left is
        # already handled by the normal path.
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "imported"})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folders["A - One"].exists()
        assert report["imported"] == 1
        assert report["removed"] == 0

    def test_a_parked_folder_is_not_deleted(self, s, tmp_path, monkeypatch):
        # Parking MOVED it to needs_review_dir, which is the operator's queue and
        # is deliberately out of the reaper's scope. There is nothing left here.
        folders = self._setup(s, tmp_path, monkeypatch, {"A - One": "parked"})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["parked"] == 1
        assert report["removed"] == 0

    def test_a_duplicate_is_not_deleted_twice(self, s, tmp_path, monkeypatch):
        # dispose_duplicate_album already cleared it during the import attempt.
        self._setup(s, tmp_path, monkeypatch, {"A - One": "duplicate"})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["duplicate"] == 1
        assert report["removed"] == 0

    def test_a_failed_folder_newer_than_the_cutoff_is_kept(
            self, s, tmp_path, monkeypatch):
        # A transient beets failure on a folder that only just arrived gets
        # another chance on the next pass instead of being thrown away.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folder = _album(tmp_path, "A - One", age=0)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])
        monkeypatch.setattr(s.tasks, "import_untracked_folder", lambda f: "failed")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folder.exists()
        assert report["removed"] == 0

    def test_the_age_is_read_before_beets_touches_the_folder(
            self, s, tmp_path, monkeypatch):
        # beets rewrites tags in place, so a folder stat'ed AFTER the import
        # attempt looks brand new and would never be old enough to delete.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folder = _album(tmp_path, "A - One", age=2 * DAY)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])

        def touch_then_fail(f):
            os.utime(os.path.join(f, "01.flac"), None)
            return "failed"

        monkeypatch.setattr(s.tasks, "import_untracked_folder", touch_then_fail)
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert not folder.exists()
        assert report["removed"] == 1

    def test_beets_disabled_skips_the_sweep_entirely(
            self, s, tmp_path, monkeypatch):
        # Without beets there is no salvage attempt, and deleting a folder that
        # was never offered to the library is data loss, not cleanup.
        s.use_beets = False
        s.slskd_download_dir = str(tmp_path)
        folder = _album(tmp_path, "A - One")
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: pytest.fail("must not discover"))
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folder.exists()
        assert report["removed"] == 0
        assert report["skipped"] == "beets disabled"

    def test_a_force_import_in_flight_skips_the_sweep(
            self, s, tmp_path, monkeypatch):
        # Both sweeps discover the same folders. Letting them run together means
        # one deletes what the other is midway through importing.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        _album(tmp_path, "A - One")
        s.tasks.request_force_import(nonce=1)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: pytest.fail("must not discover"))
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["skipped"] == "force import in flight"

    def test_shutdown_stops_the_sweep_between_folders(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folders = [_album(tmp_path, "A - One"), _album(tmp_path, "B - Two")]
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(f) for f in folders])

        def stop_after_first(f):
            s.shutdown_event.set()
            return "failed"

        monkeypatch.setattr(s.tasks, "import_untracked_folder", stop_after_first)
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["interrupted"] is True
        assert report["removed"] == 1
        assert folders[1].exists()

    def test_a_raising_import_does_not_abort_the_sweep(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folders = [_album(tmp_path, "A - One"), _album(tmp_path, "B - Two")]
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(f) for f in folders])
        calls = []

        def sometimes_boom(f):
            calls.append(f)
            if len(calls) == 1:
                raise RuntimeError("beet exploded")
            return "failed"

        monkeypatch.setattr(s.tasks, "import_untracked_folder", sometimes_boom)
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert len(calls) == 2
        assert report["errors"] == 1
        # The album that raised is NOT deleted: the attempt did not conclude, so
        # "beets would not take it" was never established.
        assert folders[0].exists()
        assert not folders[1].exists()


# --------------------------------------------------------------------------- #
# run_pass
# --------------------------------------------------------------------------- #
class TestRunPass:
    def test_sweeps_all_three_locations(self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path / "downloads")
        s.duplicates_dir = str(tmp_path / "dupes")
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        s.reap_min_age = DAY
        os.makedirs(s.slskd_download_dir)
        _album(tmp_path / "dupes", "A - One")
        os.makedirs(s.dupe_quarantine_dir)
        stray = tmp_path / "quarantine" / "surplus.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        untracked = _album(tmp_path / "downloads", "C - Three")
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(untracked)])
        monkeypatch.setattr(s.tasks, "import_untracked_folder", lambda f: "failed")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})

        report = s.reaper.run_pass({})

        assert report["duplicates_removed"] == 1
        assert report["quarantine_removed"] == 1
        assert report["downloads_removed"] == 1
        assert not untracked.exists()
        assert not stray.exists()

    def test_a_failing_step_does_not_stop_the_others(
            self, s, tmp_path, monkeypatch):
        # Each location is an independent claim on disk space. A permission
        # problem on one must not silently stop reclaiming the other two.
        s.use_beets = True
        s.duplicates_dir = str(tmp_path / "dupes")
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        s.slskd_download_dir = str(tmp_path / "downloads")
        s.reap_min_age = DAY
        os.makedirs(s.dupe_quarantine_dir)
        stray = tmp_path / "quarantine" / "surplus.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        untracked = _album(tmp_path / "downloads", "C - Three")
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(untracked)])
        monkeypatch.setattr(s.tasks, "import_untracked_folder", lambda f: "failed")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})

        real = s.reaper.reap_directory_contents

        def first_step_explodes(root, cutoff, purpose):
            if purpose == "duplicates":
                raise RuntimeError("boom")
            return real(root, cutoff, purpose)

        monkeypatch.setattr(s.reaper, "reap_directory_contents", first_step_explodes)
        report = s.reaper.run_pass({})
        assert report["errors"] >= 1
        assert report["quarantine_removed"] == 1
        assert report["downloads_removed"] == 1

    def test_the_grab_list_is_read_at_pass_time_not_handed_in(
            self, s, tmp_path, monkeypatch):
        # The pass runs on a thread minutes after it was scheduled. A snapshot
        # taken when it was scheduled would not name albums admitted since, and
        # the claimed-folder exclusion is one of the guards that stops the sweep
        # deleting an album somebody is actively downloading.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        journal = {7: {"files": [{"file_dir": "x", "filename": "y"}]}}
        monkeypatch.setattr(s, "load_grab_list", lambda p: journal)
        seen = []
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: seen.append(gl) or [])
        s.reaper.run_pass()
        assert seen == [journal]

    def test_an_unreadable_grab_list_skips_the_download_sweep(
            self, s, tmp_path, monkeypatch):
        # load_grab_list raises rather than returning {} precisely so a read
        # failure is not mistaken for "nothing is claimed" — which here would
        # authorise deleting every album in flight.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)

        def unreadable(path):
            raise OSError(5, "I/O error", path)

        monkeypatch.setattr(s, "load_grab_list", unreadable)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: pytest.fail("must not discover"))
        report = s.reaper.run_pass()
        assert report["skipped"] == "grab list unreadable"
        assert report["errors"] >= 1

    def test_the_cutoff_comes_from_reap_min_age(self, s, tmp_path, monkeypatch):
        s.use_beets = False
        s.duplicates_dir = str(tmp_path / "dupes")
        s.reap_min_age = 3 * DAY
        album = _album(tmp_path / "dupes", "A - One", age=2 * DAY)
        s.reaper.run_pass({})
        assert album.exists()


# --------------------------------------------------------------------------- #
# service — the interval gate the daemon calls
# --------------------------------------------------------------------------- #
class TestService:
    def _stub_pass(self, s, monkeypatch, runs):
        monkeypatch.setattr(s.reaper, "run_pass",
                            lambda gl, **kw: runs.append(gl) or {})

    def test_a_zero_interval_disables_the_reaper(self, s, monkeypatch):
        s.reap_interval = 0
        self._stub_pass(s, monkeypatch, runs := [])
        assert s.reaper.service({}, now=1000.0) is False
        s.reaper.join(5)
        assert runs == []

    def test_the_first_call_runs_a_pass(self, s, monkeypatch):
        s.reap_interval = 3600
        self._stub_pass(s, monkeypatch, runs := [])
        assert s.reaper.service({}, now=1000.0) is True
        s.reaper.join(5)
        assert len(runs) == 1

    def test_a_second_call_inside_the_interval_does_nothing(self, s, monkeypatch):
        s.reap_interval = 3600
        self._stub_pass(s, monkeypatch, runs := [])
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        assert s.reaper.service({}, now=1000.0 + 3599) is False
        s.reaper.join(5)
        assert len(runs) == 1

    def test_a_call_after_the_interval_runs_again(self, s, monkeypatch):
        s.reap_interval = 3600
        self._stub_pass(s, monkeypatch, runs := [])
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        s.reaper.service({}, now=1000.0 + 3601)
        s.reaper.join(5)
        assert len(runs) == 2

    def test_a_raising_pass_still_advances_the_clock(self, s, monkeypatch):
        # Otherwise a pass that fails immediately re-runs on every single poll,
        # which is a hot loop over the whole download directory.
        s.reap_interval = 3600
        calls = []

        def boom(gl, **kw):
            calls.append(gl)
            raise RuntimeError("boom")

        monkeypatch.setattr(s.reaper, "run_pass", boom)
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        assert s.reaper.service({}, now=1000.0 + 10) is False
        s.reaper.join(5)
        assert len(calls) == 1

    def test_service_does_not_block_on_the_pass(self, s, monkeypatch):
        # The caller is the daemon's poll loop. Blocking it for the length of a
        # beets run over the whole download dir stalls everything the daemon does.
        import threading
        release = threading.Event()
        started = threading.Event()

        def slow(gl, **kw):
            started.set()
            release.wait(5)
            return {}

        s.reap_interval = 3600
        monkeypatch.setattr(s.reaper, "run_pass", slow)
        s.reaper.service({}, now=1000.0)
        assert started.wait(5) is True
        # The pass is still running and service() has already returned.
        assert s.reaper.service({}, now=1000.0 + 7200) is False
        release.set()
        s.reaper.join(5)

    def test_a_pass_publishes_its_result_to_status(self, s, monkeypatch):
        s.reap_interval = 3600
        monkeypatch.setattr(s.reaper, "run_pass",
                            lambda gl, **kw: {"duplicates_removed": 3})
        published = {}
        monkeypatch.setattr(s, "update_status",
                            lambda **kw: published.update(kw))
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        assert published["reaper"]["duplicates_removed"] == 3
