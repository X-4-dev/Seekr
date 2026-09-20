"""
Residue the reaper used to leave on disk for ever, and what it does with it now.

  - slskd's "_<Ticks>" write-conflict suffix is stripped from a salvaged
    folder's files once the redundant copies have been quarantined, so beets
    and the review queue see the names the peer shared.
  - `.staging/<album_id>/` dirs that still hold AUDIO but that no journal entry
    or live import owns are offered to beets, like an untracked download.
  - partial files in slskd's incomplete dir that no live transfer is writing
    are deleted once older than reap_min_age. A partial can never be imported.
"""
import os
import time

from soularr import orphans

DAY = 86400
TICKS = "639193163838853764"
TICKS2 = "639193163838853999"


def _aged(path, age):
    when = time.time() - age
    for root, dirs, files in os.walk(path):
        for name in files + dirs:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(path, (when, when))


# --------------------------------------------------------------------------- #
# orphans.strip_ticks_suffixes
# --------------------------------------------------------------------------- #
class TestStripTicksSuffixes:
    def test_a_lone_ticks_file_gets_its_clean_name(self, s, tmp_path):
        (tmp_path / f"01 Song_{TICKS}.flac").write_text("a")
        assert orphans.strip_ticks_suffixes(str(tmp_path)) == 1
        assert sorted(os.listdir(tmp_path)) == ["01 Song.flac"]

    def test_a_clean_name_already_taken_is_never_overwritten(self, s, tmp_path):
        (tmp_path / "01 Song.flac").write_text("original")
        (tmp_path / f"01 Song_{TICKS}.flac").write_text("other")
        assert orphans.strip_ticks_suffixes(str(tmp_path)) == 0
        assert (tmp_path / "01 Song.flac").read_text() == "original"
        assert (tmp_path / f"01 Song_{TICKS}.flac").exists()

    def test_two_ticks_copies_only_one_takes_the_name(self, s, tmp_path):
        (tmp_path / f"01 Song_{TICKS}.flac").write_text("a")
        (tmp_path / f"01 Song_{TICKS2}.flac").write_text("b")
        assert orphans.strip_ticks_suffixes(str(tmp_path)) == 1
        assert len(os.listdir(tmp_path)) == 2
        assert "01 Song.flac" in os.listdir(tmp_path)

    def test_names_without_the_suffix_are_untouched(self, s, tmp_path):
        (tmp_path / "01 Song_123.flac").write_text("a")
        (tmp_path / "cover.jpg").write_text("b")
        assert orphans.strip_ticks_suffixes(str(tmp_path)) == 0
        assert sorted(os.listdir(tmp_path)) == ["01 Song_123.flac", "cover.jpg"]

    def test_multi_disc_subfolders_are_stripped_too(self, s, tmp_path):
        (tmp_path / "CD1").mkdir()
        (tmp_path / "CD1" / f"01 Song_{TICKS}.flac").write_text("a")
        assert orphans.strip_ticks_suffixes(str(tmp_path)) == 1
        assert os.listdir(tmp_path / "CD1") == ["01 Song.flac"]

    def test_a_missing_folder_is_a_clean_zero(self, s, tmp_path):
        assert orphans.strip_ticks_suffixes(str(tmp_path / "gone")) == 0


class TestImportUntrackedStripsFirst:
    def test_beets_sees_deduplicated_clean_names(self, s, tmp_path, monkeypatch):
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        (folder / "01 Song.flac").write_text("same")
        (folder / f"01 Song_{TICKS}.flac").write_text("same")
        (folder / f"02 Other_{TICKS}.flac").write_text("two")
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        seen = []
        monkeypatch.setattr(s, "beets_import_album",
                            lambda f: seen.append(sorted(os.listdir(f))) or "imported")
        assert s.tasks.import_untracked_folder(str(folder)) == "imported"
        assert seen == [["01 Song.flac", "02 Other.flac"]]


# --------------------------------------------------------------------------- #
# reaper.salvage_staged_orphans
# --------------------------------------------------------------------------- #
class TestSalvageStagedOrphans:
    def _staged(self, root, album_id, age=2 * DAY, audio=True):
        album = root / ".staging" / str(album_id) / "Artist - Album (2001) [Album]"
        album.mkdir(parents=True)
        (album / ("01.flac" if audio else "cover.jpg")).write_text("x")
        _aged(str(root / ".staging" / str(album_id)), age)
        return album

    def _setup(self, s, tmp_path, monkeypatch, journal=None):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        monkeypatch.setattr(s, "load_grab_list", lambda p: dict(journal or {}))
        offered = []
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: offered.append(f) or "imported")
        return offered

    def test_an_unowned_staged_album_is_offered_to_beets(
            self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        album = self._staged(tmp_path, 347685)
        report = s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        # The inner album folder, so a park in needs_review keeps its name.
        assert offered == [str(album)]
        assert report["imported"] == 1

    def test_a_journaled_album_is_not_offered(self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)
        s.reaper.salvage_staged_orphans({347685: {}}, time.time() - DAY)
        assert offered == []

    def test_an_album_journaled_since_discovery_is_not_offered(
            self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch, journal={347685: {}})
        self._staged(tmp_path, 347685)
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []

    def test_an_album_a_live_import_owns_is_not_offered(
            self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)
        monkeypatch.setattr(s, "_import_owned", {347685})
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []

    def test_an_import_that_takes_the_album_after_discovery_wins(
            self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)
        monkeypatch.setattr(s, "_import_owned", set())

        def journal_read(p):
            # A re-claimed album reaches its own import between discovery and
            # the offer: its entry is already gone again, its ownership is not.
            s._import_owned.add(347685)
            return {}

        monkeypatch.setattr(s, "load_grab_list", journal_read)
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []
        assert s._import_owned == {347685}  # never released by the reaper

    def test_ownership_is_held_during_the_import_and_released_after(
            self, s, tmp_path, monkeypatch):
        self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)
        monkeypatch.setattr(s, "_import_owned", set())
        during = []
        monkeypatch.setattr(
            s.tasks, "import_untracked_folder",
            lambda f: during.append(set(s._import_owned)) or "imported")
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert during == [{347685}]
        assert s._import_owned == set()

    def test_ownership_is_released_when_the_import_raises(
            self, s, tmp_path, monkeypatch):
        self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)
        monkeypatch.setattr(s, "_import_owned", set())

        def boom(f):
            raise RuntimeError("beets")

        monkeypatch.setattr(s.tasks, "import_untracked_folder", boom)
        report = s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert report["errors"] == 1
        assert s._import_owned == set()

    def test_a_recent_staged_album_is_not_offered(self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685, age=60)
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []

    def test_an_audio_free_staging_dir_is_left_to_the_residue_sweep(
            self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685, audio=False)
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []

    def test_beets_off_offers_nothing(self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        s.use_beets = False
        self._staged(tmp_path, 347685)
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []

    def test_an_unreadable_journal_at_offer_time_offers_nothing(
            self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)

        def corrupt(p):
            raise ValueError("corrupt")

        monkeypatch.setattr(s, "load_grab_list", corrupt)
        report = s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []
        assert report["errors"] == 1

    def test_a_force_import_in_flight_skips_it(self, s, tmp_path, monkeypatch):
        offered = self._setup(s, tmp_path, monkeypatch)
        self._staged(tmp_path, 347685)
        monkeypatch.setattr(s.tasks, "snapshot", lambda: {"state": "running"})
        s.reaper.salvage_staged_orphans({}, time.time() - DAY)
        assert offered == []


# --------------------------------------------------------------------------- #
# reaper.reap_incomplete_files
# --------------------------------------------------------------------------- #
class TestReapIncompleteFiles:
    def _partial(self, root, peer, folder, name="01.flac", age=2 * DAY):
        d = root / peer / folder
        d.mkdir(parents=True, exist_ok=True)
        f = d / name
        f.write_text("partial")
        _aged(str(f), age)
        return f

    def _index(self, *live_folders, state="InProgress"):
        return {("peer", i): {"filename": "@@x\\Music\\" + folder + "\\01.flac",
                              "state": state}
                for i, folder in enumerate(live_folders)}

    def test_an_old_partial_nothing_is_writing_is_deleted(
            self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        f = self._partial(tmp_path, "peer", "A - One")
        report = s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert not f.exists()
        assert report["removed"] == 1 and report["bytes"] > 0

    def test_a_partial_whose_folder_has_a_live_transfer_is_kept(
            self, s, tmp_path, monkeypatch):
        # Matched on the folder alone, never the peer: slskd's on-disk peer dir
        # need not spell the username the API reports.
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: self._index("A - One"))
        f = self._partial(tmp_path, "some_other_spelling", "A - One")
        s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert f.exists()

    def test_a_remotely_queued_transfer_keeps_its_partial(
            self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: self._index("A - One", state="Queued, Remotely"))
        f = self._partial(tmp_path, "peer", "A - One")
        s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert f.exists()

    def test_a_completed_transfer_does_not_protect_its_folder(
            self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(
            s, "fetch_downloads_index",
            lambda: self._index("A - One", state="Completed, Cancelled"))
        f = self._partial(tmp_path, "peer", "A - One")
        s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert not f.exists()

    def test_a_recent_partial_is_kept(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        f = self._partial(tmp_path, "peer", "A - One", age=60)
        s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert f.exists()

    def test_an_unreadable_index_deletes_nothing(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        f = self._partial(tmp_path, "peer", "A - One")
        report = s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert f.exists()
        assert report["errors"] == 1

    def test_a_transfer_that_starts_during_the_pass_keeps_its_partial(
            self, s, tmp_path, monkeypatch):
        answers = iter([{}, self._index("A - One")])
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: next(answers))
        f = self._partial(tmp_path, "peer", "A - One")
        s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert f.exists()

    def test_the_directories_are_left_for_the_empty_dir_sweep(
            self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        self._partial(tmp_path, "peer", "A - One")
        s.reaper.reap_incomplete_files(str(tmp_path), time.time() - DAY)
        assert (tmp_path / "peer" / "A - One").is_dir()

    def test_an_unset_root_is_a_clean_noop(self, s, monkeypatch):
        called = []
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: called.append(1) or {})
        report = s.reaper.reap_incomplete_files(None, time.time() - DAY)
        assert report == {"removed": 0, "bytes": 0, "errors": 0}
        assert called == []


# --------------------------------------------------------------------------- #
# run_pass wires both in
# --------------------------------------------------------------------------- #
class TestRunPassWiring:
    def test_run_pass_runs_both_new_steps(self, s, tmp_path, monkeypatch):
        s.slskd_incomplete_dir = str(tmp_path / "inc")
        calls = []
        monkeypatch.setattr(
            s.reaper, "salvage_staged_orphans",
            lambda gl, cutoff: calls.append("staged") or
            {"imported": 2, "parked": 1, "duplicate": 3, "discarded": 0,
             "failed": 0, "errors": 0})
        monkeypatch.setattr(
            s.reaper, "reap_incomplete_files",
            lambda root, cutoff: calls.append(("incomplete", root)) or
            {"removed": 4, "bytes": 5, "errors": 0})
        monkeypatch.setattr(s.reaper, "reap_untracked_downloads",
                            lambda gl, cutoff: {
                                "imported": 0, "parked": 0, "duplicate": 0,
                                "discarded": 0,
                                "failed": 0, "removed": 0, "bytes": 0,
                                "errors": 0, "interrupted": False, "skipped": None})
        report = s.reaper.run_pass({})
        assert "staged" in calls
        assert ("incomplete", str(tmp_path / "inc")) in calls
        assert report["staged_imported"] == 2
        assert report["staged_duplicate"] == 3
        assert report["incomplete_files_removed"] == 4
        assert report["bytes_reclaimed"] >= 5
