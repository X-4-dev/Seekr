"""Bounds on the journaled-import recovery path.

An album journaled import_state="importing" is re-driven on every start. Three
things were unbounded there, and album 9961234 hit all three at once:

  * an exception left it journaled for ever with no attempt count, so it failed
    identically on every start from 2026-08-31 to 2026-09-02 and surfaced only
    because an operator happened to read the log;
  * a file missing from source AND staging was read as "a prior beets run
    consumed it" -- an inference nothing checked, and provably false for an album
    whose staging folder had never been created, which would have un-wanted it;
  * every album asked Seekr for its claim back separately at a 30s connect
    timeout each, so a pass against an unreachable Seekr burned N x 30s.
"""
import os

import pytest


def _entry(**extra):
    return {"import_state": "importing", "title": "T", "artist": "A",
            "files": [], **extra}


@pytest.fixture(autouse=True)
def _reachable_seekr(s, monkeypatch):
    """Seekr answers and grants everything. Overridden by the outage tests."""
    monkeypatch.setattr(s.claims, "may_import", lambda album_id: True)


@pytest.fixture(autouse=True)
def _parked_store(s, tmp_path):
    """A real parked-import store per test, so parking round-trips through disk."""
    s.parked_imports_file_path = str(tmp_path / "parked_imports.json")
    return s.parked_imports_file_path


def _parked(s):
    return s.load_parked_imports(s.parked_imports_file_path)


# --------------------------------------------------------------------------- #
# The failure ceiling
# --------------------------------------------------------------------------- #
class TestRecoveryFailureCeiling:
    @pytest.fixture(autouse=True)
    def _each_pass_is_a_fresh_start(self, s, monkeypatch):
        """recover_pending_imports runs once per process start, so every call here
        stands for a restart: a new process token, and therefore a failure that
        counts. The no-progress gate itself is pinned in
        test_orphaned_import_redrive.TestOutageIsNotCounted."""
        import itertools
        starts = itertools.count()
        monkeypatch.setattr(s, "import_health_mark",
                            lambda: [f"process-{next(starts)}", 0])

    def _always_fails(self, s, monkeypatch, exc=None):
        def boom(entry, failed, recovering=False, **_):
            raise exc or OSError(36, "File name too long")
        monkeypatch.setattr(s, "process_completed_album", boom)

    def test_counts_every_failed_attempt(self, s, monkeypatch):
        self._always_fails(s, monkeypatch)
        loaded = {1: _entry()}
        for expected in (1, 2, 3):
            loaded = s.recover_pending_imports(loaded)
            assert loaded[1]["import_attempts"] == expected
            assert loaded[1]["import_state"] == "importing"

    def test_parks_the_album_once_retrying_is_pointless(self, s, monkeypatch):
        self._always_fails(s, monkeypatch)
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS):
            loaded = s.recover_pending_imports(loaded)
        parked = _parked(s)
        assert parked[1]["import_state"] == s.IMPORT_STATE_FAILED
        assert parked[1]["import_attempts"] == s.MAX_IMPORT_RECOVERY_ATTEMPTS
        # The cause is recorded where an operator will look for it.
        assert "File name too long" in parked[1]["import_error"]

    def test_a_parked_album_leaves_the_live_journal(self, s, monkeypatch):
        """The parked store is separate from grab_list.json, and that separation
        is the whole fix. monitor._poll_cycle only skips entries marked
        "importing", so a parked album left in the journal would be re-polled,
        re-classified as complete and re-imported on EVERY POLL -- the same
        unbounded retry, at poll speed instead of restart speed."""
        self._always_fails(s, monkeypatch)
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS):
            loaded = s.recover_pending_imports(loaded)
        assert loaded == {}, "a parked album must not stay in the working set"

    def test_a_parked_album_is_never_re_driven(self, s, monkeypatch):
        self._always_fails(s, monkeypatch)
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS):
            loaded = s.recover_pending_imports(loaded)
        # Anything at all from here on would be a retry.
        monkeypatch.setattr(s, "process_completed_album",
                            lambda *a, **k: pytest.fail("parked album re-driven"))
        for _ in range(3):
            loaded = s.recover_pending_imports(loaded)

    def test_parking_keeps_the_album_and_its_files(self, s, monkeypatch):
        """Parking is not un-wanting. Nothing here says the album is
        unobtainable, so no wanted-list DELETE, no failure accounting, no
        blocklisting, and above all not one byte deleted."""
        self._always_fails(s, monkeypatch)
        dropped = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda *a, **k: dropped.append(a))
        monkeypatch.setattr(s, "_discard_downloaded_sources",
                            lambda *a, **k: pytest.fail("parking deleted files"))
        loaded = {1: _entry(files=[{"filename": "a.flac"}])}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS + 2):
            loaded = s.recover_pending_imports(loaded)
        assert _parked(s)[1]["files"] == [{"filename": "a.flac"}]
        assert dropped == []

    def test_an_unwritable_store_keeps_the_album_journaled(self, s, monkeypatch):
        """The caller removes a parked album from the live journal, so a park
        that reported success without writing would leave the album in NEITHER
        store -- losing exactly what parking exists to preserve. A noisy retry
        loop is recoverable; a vanished album is not."""
        self._always_fails(s, monkeypatch)
        monkeypatch.setattr(s, "save_parked_imports", lambda *a, **k: False)
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS + 2):
            loaded = s.recover_pending_imports(loaded)
        assert 1 in loaded, "must not be dropped when it could not be parked"
        assert loaded[1]["import_state"] == "importing"

    def test_an_unconfigured_store_is_not_an_error(self, s, monkeypatch):
        """run-once invocations and embedded uses never resolve a var_dir."""
        s.parked_imports_file_path = None
        monkeypatch.setattr(s, "process_completed_album",
                            lambda entry, failed, recovering=False, **_: None)
        assert s.recover_pending_imports({1: _entry()}) == {}

    def test_parked_albums_are_named_on_every_start(self, s, monkeypatch, caplog):
        """A park nobody is told about is the same silence the ceiling exists to
        break -- it would just fail quietly instead of loudly."""
        self._always_fails(s, monkeypatch)
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS):
            loaded = s.recover_pending_imports(loaded)
        caplog.clear()
        assert s.report_parked_imports() == 1
        assert "PARKED" in caplog.text and "1" in caplog.text

    def test_parks_are_reported_even_with_an_empty_journal(self, s, caplog):
        """One parked album and nothing in flight is the most likely steady
        state there is. Reporting from INSIDE recover_pending_imports' `if not
        loaded` early return made the park silent in exactly that case -- the
        one it exists to make loud."""
        s.save_parked_imports(s.parked_imports_file_path,
                              {1: _entry(import_state=s.IMPORT_STATE_FAILED)})
        caplog.clear()
        assert s.recover_pending_imports({}) == {}
        assert "PARKED" in caplog.text

    def test_parking_stops_renewing_the_lease(self, s, monkeypatch):
        """A parked album is not being imported, so holding its lease for the
        life of the daemon would keep work from the rest of the fleet. Dropped
        locally, with no network call: Seekr's reaper expires it and the album
        stays wanted, which is the intended end state."""
        self._always_fails(s, monkeypatch)
        s.claims.reset()
        s.claims.track([1])
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS):
            loaded = s.recover_pending_imports(loaded)
        assert 1 not in s.claims.held()

    def test_a_recovered_album_still_leaves_the_journal(self, s, monkeypatch):
        """The ceiling must not change the happy path."""
        monkeypatch.setattr(s, "process_completed_album",
                            lambda entry, failed, recovering=False, **_: None)
        assert s.recover_pending_imports({1: _entry()}) == {}


# --------------------------------------------------------------------------- #
# An outage is not an import failure
# --------------------------------------------------------------------------- #
class TestSeekrOutageDuringRecovery:
    @pytest.fixture(autouse=True)
    def _unreachable(self, s, monkeypatch):
        def boom(entry, failed, recovering=False, **_):
            raise s.claims.ClaimUnavailable("seekr down")
        monkeypatch.setattr(s, "process_completed_album", boom)

    def test_the_album_stays_journaled(self, s):
        """The promise in may_import's docstring -- "the downloaded files are
        left in place and the next run will ask again" -- only holds if the entry
        survives. Returning False instead of raising let recover_pending_imports
        reach `del loaded[album_id]`, so an outage silently dropped every
        interrupted import and orphaned its staged bytes."""
        loaded = s.recover_pending_imports({1: _entry()})
        assert 1 in loaded
        assert loaded[1]["import_state"] == "importing"

    def test_no_attempt_is_counted_against_the_album(self, s):
        """Nothing was learned about this album, so nothing may be held against
        it. Counting outages would park a perfectly good album after five blips."""
        loaded = {1: _entry()}
        for _ in range(s.MAX_IMPORT_RECOVERY_ATTEMPTS + 3):
            loaded = s.recover_pending_imports(loaded)
        assert "import_attempts" not in loaded[1]
        assert loaded[1]["import_state"] == "importing"

    def test_the_pass_stops_instead_of_retrying_every_album(self, s, monkeypatch):
        """Each further album would pay the same connect timeout for the same
        non-answer. Two albums cost sixty seconds in production on 2026-09-02."""
        seen = []

        def boom(entry, failed, recovering=False, **_):
            seen.append(entry["album_id"])
            raise s.claims.ClaimUnavailable("seekr down")
        monkeypatch.setattr(s, "process_completed_album", boom)
        loaded = s.recover_pending_imports(
            {1: _entry(), 2: _entry(), 3: _entry()})
        assert len(seen) == 1, "only the first album may be attempted"
        assert set(loaded) == {1, 2, 3}


# --------------------------------------------------------------------------- #
# "consumed by a prior beets import" must be evidenced, not assumed
# --------------------------------------------------------------------------- #
class TestBeetsConsumedPrecondition:
    def _album(self, s, tmp_path, started):
        s.slskd_download_dir = str(tmp_path)
        s.use_beets = True
        (tmp_path / "SrcFolder").mkdir()
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        album = {
            "album_id": 1, "title": "Album", "artist": "Artist", "year": "2020",
            "filetype": "flac", "track_count": 1,
            # Tracked, but present in neither the source folder nor staging.
            "files": [{"file_dir": "remote\\SrcFolder",
                       "filename": "remote\\SrcFolder\\t0.flac",
                       "username": "peer"}],
        }
        if started:
            album["beets_import_started"] = True
        return album, import_folder

    def test_absent_files_are_not_assumed_consumed_without_evidence(
            self, s, tmp_path):
        """Album 9961234's staging folder was NEVER created -- os.makedirs raised
        on every attempt -- so no beets run could possibly have consumed
        anything. The old rule would still have marked every file consumed,
        passed the completeness check on an empty folder, and let
        _import_with_beets drop the album from the wanted list."""
        album, import_folder = self._album(s, tmp_path, started=False)
        failed_grab = []
        _rm_dirs, ok = s.move_files_to_import_folder(
            album, str(import_folder), failed_grab, recovering=True)
        assert ok is False, "an album with no files must not stage as complete"
        assert not album["files"][0].get("beets_consumed")
        assert failed_grab, "it must be failed for re-search, not silently kept"

    def test_absent_files_are_consumed_once_a_beets_run_is_recorded(
            self, s, tmp_path):
        """The case the rule exists for, now evidenced: beets really did move
        these files into the library before the album could be unjournaled."""
        album, import_folder = self._album(s, tmp_path, started=True)
        _rm_dirs, ok = s.move_files_to_import_folder(
            album, str(import_folder), [], recovering=True)
        assert ok is True
        assert album["files"][0]["beets_consumed"] is True

    def test_the_flag_is_recorded_before_beets_runs(self, s, tmp_path, monkeypatch):
        """Set BEFORE the import, because the case being recorded is a crash
        DURING it -- a flag written afterwards would never exist when needed."""
        seen = {}
        s.use_beets = True
        s.processed_dir = str(tmp_path / "done")
        s.needs_review_dir = str(tmp_path / "review")

        def _import(folder):
            seen["flag_at_import_time"] = album.get("beets_import_started")
            # A hard beets failure propagates (that is the documented contract),
            # which is also the crash this flag exists to survive — so raising
            # here proves the flag is set on the way IN, not on a clean exit.
            raise RuntimeError("beets died mid-import")
        monkeypatch.setattr(s, "beets_import_album", _import)
        album = {"album_id": 1, "title": "Album", "artist": "Artist",
                 "year": "2020", "filetype": "flac", "files": []}

        with pytest.raises(RuntimeError):
            s._import_with_beets(album, str(tmp_path), "Album")

        assert seen["flag_at_import_time"] is True
        assert album["beets_import_started"] is True


# --------------------------------------------------------------------------- #
# The flag must reach the JOURNAL ON DISK before beets runs
# --------------------------------------------------------------------------- #
class TestBeetsStartedReachesTheJournal:
    """Setting the flag on album_data is not enough: every import path hands the
    importer a COPY of the journal entry (so the poll loop's snapshot never sees
    it change size), and the copy is never saved. So for months the flag existed
    only in the worker's memory, the recovery guard above could never fire, and
    every restart that killed a beets run re-searched and re-downloaded the albums
    that run had already imported (2026-09-24 23:09: the Grieves pair on
    downloader1, "We're In The Mood" on downloader2).

    The property that matters is the one a restart sees: at the moment beets is
    invoked, grab_list.json on disk says so. Each entry point is driven through
    the REAL process_completed_album; only beets itself is faked, and it dies
    mid-import like the SIGTERM'd batch did."""

    ALBUM_ID = 7

    @pytest.fixture(autouse=True)
    def _beets_dies_mid_import(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path / "downloads")
        s.processed_dir = str(tmp_path / "done")
        s.needs_review_dir = str(tmp_path / "review")
        s.use_beets = True
        monkeypatch.setattr(s, "_remove_album_downloads", lambda files: None)
        src = tmp_path / "downloads" / "SrcFolder"
        src.mkdir(parents=True)
        for i in range(2):
            (src / f"t{i}.flac").write_text("audio")
        self.on_disk_at_beets_time = "beets never ran"

        def beets(folder):
            journal = s.load_grab_list(s.grab_list_file_path)
            entry = journal.get(self.ALBUM_ID) or {}
            self.on_disk_at_beets_time = entry.get("beets_import_started")
            raise RuntimeError("beet exited -15")
        monkeypatch.setattr(s, "beets_import_album", beets)

    def _journal(self, s):
        entry = _entry(
            album_id=self.ALBUM_ID, year="2020", filetype="flac",
            files=[{"file_dir": "remote\\SrcFolder",
                    "filename": f"remote\\SrcFolder\\t{i}.flac",
                    "username": "peer"} for i in range(2)])
        grab_list = {self.ALBUM_ID: entry}
        s.save_grab_list(s.grab_list_file_path, grab_list)
        return grab_list

    @pytest.mark.parametrize("recovering", [False, True],
                             ids=["first_import", "orphan_re_drive"])
    def test_windowed_import_thread(self, s, recovering):
        # The re-drive is the path the 2026-09-24 restart took ("Re-driving 24
        # import(s) left journaled"), and a second kill during it is just as real.
        import threading
        grab_list = self._journal(s)
        s.monitor._run_threaded_import(
            dict(grab_list[self.ALBUM_ID]), grab_list, [], threading.Lock(),
            recovering)
        assert self.on_disk_at_beets_time is True

    def test_force_import(self, s):
        from soularr import tasks
        grab_list = self._journal(s)
        tasks.run_journal_half(grab_list)
        assert self.on_disk_at_beets_time is True

    def test_discrete_restart_recovery(self, s):
        self._journal(s)
        s.recover_pending_imports(s.load_grab_list(s.grab_list_file_path))
        assert self.on_disk_at_beets_time is True

    def test_a_restart_after_beets_died_is_not_re_downloaded(self, s, monkeypatch):
        """The production sequence end to end: beets moves every file into the
        library, is killed before Soularr unjournals the album, and the next
        start re-drives it from the journal ON DISK. It used to read the moved
        files as lost -- "Source file missing at import ... Rolling back and
        failing album for re-search" -- and download the album again."""
        import shutil
        import threading

        def beets_consumes_then_dies(folder):
            shutil.rmtree(folder)            # into the library, as far as we care
            raise RuntimeError("beet exited -15")
        monkeypatch.setattr(s, "beets_import_album", beets_consumes_then_dies)
        grab_list = self._journal(s)
        s.monitor._run_threaded_import(
            dict(grab_list[self.ALBUM_ID]), grab_list, [], threading.Lock())

        # Restart: nothing survives but the journal file.
        entry = s.load_grab_list(s.grab_list_file_path)[self.ALBUM_ID]
        entry["album_id"] = self.ALBUM_ID
        failed_grab = []
        _rm_dirs, ok = s.move_files_to_import_folder(
            entry, s.staging_folder_for(entry), failed_grab, recovering=True)
        assert ok is True
        assert failed_grab == [], "it must not be failed for re-search"
        assert all(f.get("beets_consumed") for f in entry["files"])

    def test_a_failed_journal_write_does_not_hold_the_import_back(
            self, s, monkeypatch):
        """Without the flag on disk an interrupted import is re-downloaded -- the
        pre-fix behaviour, wasteful but safe. Not importing at all would be worse."""
        import threading

        def journal_fails(grab_list, album_id, file_path=None):
            raise RuntimeError("dictionary changed size during iteration")
        monkeypatch.setattr(s, "journal_beets_started", journal_fails)
        grab_list = self._journal(s)
        s.monitor._run_threaded_import(
            dict(grab_list[self.ALBUM_ID]), grab_list, [], threading.Lock())
        assert self.on_disk_at_beets_time is None, "beets must still have run"


# --------------------------------------------------------------------------- #
# A force import is the un-park button
# --------------------------------------------------------------------------- #
class TestForceImportUnparks:
    def test_force_import_returns_a_parked_album_to_the_rotation(
            self, s, monkeypatch):
        """Otherwise the only way back from a park is hand-editing JSON -- which
        is the situation the ceiling was added to end, not to relocate."""
        from soularr import tasks
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda e, f, recovering=False, **_: driven.append(e["album_id"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda *a, **k: None)
        s.save_parked_imports(s.parked_imports_file_path, {
            1: _entry(import_state=s.IMPORT_STATE_FAILED,
                      import_attempts=5, import_error="OSError(36)")})
        grab_list = {}

        tasks.run_journal_half(grab_list)

        assert driven == [1]
        # Cleared from the parked store only once it is back in the journal.
        assert _parked(s) == {}

    def test_un_parking_never_clobbers_a_live_entry(self, s, monkeypatch):
        """A parked album stays WANTED, so a later cycle can legitimately
        re-claim, re-download and re-journal it. That live entry describes the
        NEW download; restoring the parked copy over it would hand the importer
        stale file records, and would clobber an import thread's own state if one
        owned the id."""
        from soularr import tasks
        driven = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda e, f, recovering=False, **_: driven.append(e["files"]))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda *a, **k: None)
        s.save_parked_imports(s.parked_imports_file_path, {
            1: _entry(files=[{"filename": "STALE.flac"}],
                      import_state=s.IMPORT_STATE_FAILED)})
        grab_list = {1: _entry(files=[{"filename": "FRESH.flac"}])}

        tasks.run_journal_half(grab_list)

        # A successful force import legitimately pops the entry, so the entry is
        # not what to assert on -- WHICH one reached the importer is.
        assert driven == [[{"filename": "FRESH.flac"}]]
        # The live copy supersedes the park, so the stale row does not linger and
        # get re-reported on every start for ever.
        assert _parked(s) == {}

    def test_un_parking_clears_the_attempt_budget(self, s, monkeypatch):
        """The operator is asserting the cause is fixed, so the album gets a full
        budget rather than one last try."""
        from soularr import tasks
        seen = {}
        monkeypatch.setattr(
            s, "process_completed_album",
            lambda e, f, recovering=False, **_: seen.update(e))
        monkeypatch.setattr(s, "save_grab_list_locked", lambda *a, **k: None)
        s.save_parked_imports(s.parked_imports_file_path, {
            1: _entry(import_state=s.IMPORT_STATE_FAILED,
                      import_attempts=5, import_error="OSError(36)")})

        tasks.run_journal_half({})

        assert "import_attempts" not in seen
        assert "import_error" not in seen
        assert seen["import_state"] == "importing"
