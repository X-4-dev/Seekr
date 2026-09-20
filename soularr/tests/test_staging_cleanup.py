"""What is left in .staging/<album_id>/ once Soularr is done with an album.

Two leaks, both invisible to every other sweep because the reaper and the orphan
sweep leave .staging alone:

  * a successful beets import moves the audio out and leaves whatever beets did not
    claim (cover art, .nfo, .cue, .log) in the staging folder for ever;
  * an album parked after MAX_IMPORT_RECOVERY_ATTEMPTS failed imports kept its
    staged audio there, where no pipeline and no human would look for it.
"""
import os
import time

import pytest


def _album(album_id=1, **extra):
    return {"album_id": album_id, "title": "Album", "artist": "Artist",
            "year": "2020", "filetype": "flac", "files": [], **extra}


def _staged(tmp_path, album_id=1, name="Artist - Album (2020)"):
    folder = tmp_path / ".staging" / str(album_id) / name
    folder.mkdir(parents=True)
    return folder


def _age(path, seconds):
    """Backdate everything under `path` by `seconds`."""
    then = time.time() - seconds
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            os.utime(os.path.join(root, n), (then, then))
    os.utime(path, (then, then))


@pytest.fixture
def dirs(s, tmp_path):
    s.slskd_download_dir = str(tmp_path)
    s.processed_dir = str(tmp_path / "completed")
    s.needs_review_dir = str(tmp_path / "to_review")
    return tmp_path


# --------------------------------------------------------------------------- #
# D, inline: a successful import leaves nothing behind
# --------------------------------------------------------------------------- #
class TestImportLeavesNoLeftovers:
    def _import(self, s, monkeypatch, tmp_path):
        s.use_beets = True
        monkeypatch.setattr(s.claims, "may_import", lambda album_id: True)
        monkeypatch.setattr(s, "delete_from_wanted", lambda *a, **k: True)
        monkeypatch.setattr(s, "stats_record_grab", lambda *a, **k: None)
        staging = _staged(tmp_path)

        def fake_beets(folder, **_kw):
            # beets moved the tracks and left what it did not claim.
            (staging / "cover.jpg").write_text("art")
            (staging / "album.nfo").write_text("nfo")
            (staging / "Scans").mkdir()
            (staging / "Scans" / "back.jpg").write_text("scan")
            return "imported"

        monkeypatch.setattr(s, "beets_import_album", fake_beets)
        monkeypatch.setattr(s, "move_files_to_import_folder",
                            lambda *a, **k: ([], True))
        return staging

    def test_leftovers_and_the_scope_dir_are_deleted(self, s, monkeypatch, dirs):
        staging = self._import(s, monkeypatch, dirs)
        s.process_completed_album(_album(), [])
        assert not staging.exists()
        assert not staging.parent.exists(), "the per-album scope dir goes too"
        assert (dirs / ".staging").exists(), ".staging itself is never removed"
        assert s._import_success_count == 1, "an import is proof the stack works"

    def test_audio_left_behind_is_never_deleted(self, s, monkeypatch, dirs):
        folder = _staged(dirs)
        (folder / "cover.jpg").write_text("art")
        (folder / "01.flac").write_text("audio")
        s.importer._discard_import_leftovers(str(folder))
        assert (folder / "01.flac").exists()

    def test_an_unreadable_folder_is_kept(self, s, monkeypatch, dirs):
        """Unknown must never read as "no audio"."""
        folder = _staged(dirs)
        (folder / "cover.jpg").write_text("art")
        monkeypatch.setattr(s.reaper, "_holds_audio", lambda p: None)
        s.importer._discard_import_leftovers(str(folder))
        assert (folder / "cover.jpg").exists()

    def test_the_delete_guard_is_consulted(self, s, monkeypatch, dirs):
        folder = _staged(dirs)
        (folder / "cover.jpg").write_text("art")
        monkeypatch.setattr(s, "_safe_to_delete", lambda p: False)
        s.importer._discard_import_leftovers(str(folder))
        assert (folder / "cover.jpg").exists()


# --------------------------------------------------------------------------- #
# D, reaper: the litter already on disk, and anything the inline path missed
# --------------------------------------------------------------------------- #
class TestReapStagingResidue:
    DAY = 86400

    def _leftover(self, dirs, album_id, audio=False, age=2 * 86400):
        folder = _staged(dirs, album_id=album_id)
        (folder / "cover.jpg").write_text("art")
        if audio:
            (folder / "01.flac").write_text("audio")
        _age(folder.parent, age)
        return folder.parent

    def _reconfirm(self, s, monkeypatch, journal):
        monkeypatch.setattr(s, "load_grab_list", lambda path: journal)

    def test_removes_an_old_audio_free_scope_dir(self, s, monkeypatch, dirs):
        scope = self._leftover(dirs, 11)
        self._reconfirm(s, monkeypatch, {})
        report = s.reaper.reap_staging_residue({}, time.time() - self.DAY)
        assert not scope.exists()
        assert report["removed"] == 1 and report["bytes"] > 0

    def test_keeps_a_scope_dir_holding_audio(self, s, monkeypatch, dirs):
        scope = self._leftover(dirs, 11, audio=True)
        self._reconfirm(s, monkeypatch, {})
        s.reaper.reap_staging_residue({}, time.time() - self.DAY)
        assert scope.exists()

    @pytest.mark.parametrize("key", [11, "11"])
    def test_keeps_an_album_the_journal_names(self, s, monkeypatch, dirs, key):
        """An import that has made its staging folder but not yet moved a track
        looks exactly like residue."""
        scope = self._leftover(dirs, 11)
        self._reconfirm(s, monkeypatch, {key: {}})
        s.reaper.reap_staging_residue({key: {"import_state": "importing"}},
                                      time.time() - self.DAY)
        assert scope.exists()

    def test_keeps_a_scope_dir_younger_than_the_cutoff(self, s, monkeypatch, dirs):
        scope = self._leftover(dirs, 11, age=60)
        self._reconfirm(s, monkeypatch, {})
        s.reaper.reap_staging_residue({}, time.time() - self.DAY)
        assert scope.exists()

    def test_an_album_journaled_during_the_pass_is_kept(self, s, monkeypatch, dirs):
        scope = self._leftover(dirs, 11)
        self._reconfirm(s, monkeypatch, {11: {"import_state": "importing"}})
        s.reaper.reap_staging_residue({}, time.time() - self.DAY)
        assert scope.exists()

    def test_an_unreadable_journal_at_reconfirm_removes_nothing(
            self, s, monkeypatch, dirs):
        scope = self._leftover(dirs, 11)

        def boom(path):
            raise ValueError("corrupt")

        monkeypatch.setattr(s, "load_grab_list", boom)
        report = s.reaper.reap_staging_residue({}, time.time() - self.DAY)
        assert scope.exists()
        assert report["errors"] == 1

    def test_an_owned_import_is_kept(self, s, monkeypatch, dirs):
        scope = self._leftover(dirs, 11)
        self._reconfirm(s, monkeypatch, {})
        s._import_owned.add(11)
        s.reaper.reap_staging_residue({}, time.time() - self.DAY)
        assert scope.exists()

    def test_no_staging_dir_is_a_clean_zero(self, s, monkeypatch, dirs):
        report = s.reaper.reap_staging_residue({}, time.time())
        assert report == {"removed": 0, "bytes": 0, "errors": 0}

    def test_run_pass_reports_it(self, s, monkeypatch, dirs):
        self._leftover(dirs, 11)
        self._reconfirm(s, monkeypatch, {})
        s.reap_min_age = self.DAY
        monkeypatch.setattr(s.reaper, "reap_untracked_downloads",
                            lambda gl, cutoff: {
                                "imported": 0, "parked": 0, "duplicate": 0,
                                "discarded": 0,
                                "failed": 0, "removed": 0, "bytes": 0,
                                "errors": 0, "interrupted": False,
                                "skipped": None})
        report = s.reaper.run_pass(grab_list={})
        assert report["staging_removed"] == 1
        assert report["bytes_reclaimed"] >= report["staging_bytes"] > 0


# --------------------------------------------------------------------------- #
# E: an album parked at the attempt ceiling goes to to_review
# --------------------------------------------------------------------------- #
class TestParkedAlbumGoesToReview:
    @pytest.fixture(autouse=True)
    def _park(self, s, tmp_path, monkeypatch):
        s.parked_imports_file_path = str(tmp_path / "parked_imports.json")
        self.dropped = []
        self.recorded = []
        monkeypatch.setattr(
            s, "delete_from_wanted",
            lambda aid, disposition=None: self.dropped.append((aid, disposition)) or True)
        monkeypatch.setattr(s, "stats_record_grab",
                            lambda ad, outcome, **k: self.recorded.append(outcome))

    def _entry(self, **extra):
        return {"import_state": "importing", "title": "Album", "artist": "Artist",
                "year": "2020", "files": [{"filename": "01.flac"}], **extra}

    def _exhaust(self, s, entry, album_id=1):
        entry["import_attempts"] = s.MAX_IMPORT_RECOVERY_ATTEMPTS - 1
        return s.count_failed_import_attempt(entry, album_id, "start",
                                             OSError(36, "File name too long"))

    def test_the_staged_album_moves_to_review_and_leaves_wanted(self, s, dirs):
        staged = _staged(dirs)
        (staged / "01.flac").write_text("audio")
        assert self._exhaust(s, self._entry()) is True
        review = dirs / "to_review" / "Artist - Album (2020)"
        assert (review / "01.flac").exists()
        assert not staged.parent.exists(), "the scope dir is cleaned up"
        assert self.dropped == [(1, "parked for review")]
        assert self.recorded == ["needs_review"]
        # Nothing is left to un-park: the files are with a human now.
        assert s.load_parked_imports(s.parked_imports_file_path) == {}
        # A failure, not an import: it must not vouch for the stack's health.
        assert s._import_success_count == 0

    def test_below_the_ceiling_nothing_moves(self, s, dirs):
        staged = _staged(dirs)
        (staged / "01.flac").write_text("audio")
        entry = self._entry()
        assert s.count_failed_import_attempt(entry, 1, "start", OSError()) is False
        assert (staged / "01.flac").exists()
        assert self.dropped == []

    def test_a_failed_move_parks_in_place_as_before(self, s, dirs, monkeypatch):
        staged = _staged(dirs)
        (staged / "01.flac").write_text("audio")
        monkeypatch.setattr(s, "_relocate_album_folder", lambda *a, **k: None)
        assert self._exhaust(s, self._entry()) is True
        assert (staged / "01.flac").exists()
        assert self.dropped == [], "an album in neither place must stay wanted"
        assert 1 in s.load_parked_imports(s.parked_imports_file_path)

    def test_no_review_dir_parks_in_place(self, s, dirs):
        s.needs_review_dir = None
        staged = _staged(dirs)
        (staged / "01.flac").write_text("audio")
        assert self._exhaust(s, self._entry()) is True
        assert (staged / "01.flac").exists()
        assert self.dropped == []
        assert 1 in s.load_parked_imports(s.parked_imports_file_path)

    def test_nothing_staged_parks_as_before(self, s, dirs):
        """The failure came before staging: the files are still in the download
        dir, where the park has always left them."""
        assert self._exhaust(s, self._entry()) is True
        assert self.dropped == []
        assert 1 in s.load_parked_imports(s.parked_imports_file_path)

    def test_a_staged_folder_without_audio_is_not_sent_for_review(self, s, dirs):
        staged = _staged(dirs)
        (staged / "cover.jpg").write_text("art")
        assert self._exhaust(s, self._entry()) is True
        assert not (dirs / "to_review").exists()
        assert self.dropped == []

    def test_the_driver_re_drive_path_moves_it_too(self, s, dirs, monkeypatch):
        staged = _staged(dirs, album_id=7)
        (staged / "01.flac").write_text("audio")
        monkeypatch.setattr(s, "save_grab_list_locked", lambda path, gl: None)
        grab_list = {7: self._entry(import_attempts=s.MAX_IMPORT_RECOVERY_ATTEMPTS - 1)}
        s.monitor._count_redrive_failure(grab_list, 7, OSError(28, "No space"))
        assert grab_list == {}
        assert (dirs / "to_review" / "Artist - Album (2020)" / "01.flac").exists()
        assert self.dropped == [(7, "parked for review")]


class TestImportSuccessIsRecorded:
    """Every import tail that gets an album through the machinery vouches for the
    stack's health; the no-progress gate relies on it."""

    @pytest.fixture(autouse=True)
    def _beets(self, s, monkeypatch, dirs):
        s.use_beets = True
        monkeypatch.setattr(s.claims, "may_import", lambda album_id: True)
        monkeypatch.setattr(s, "delete_from_wanted", lambda *a, **k: True)
        monkeypatch.setattr(s, "stats_record_grab", lambda *a, **k: None)
        monkeypatch.setattr(s, "move_files_to_import_folder",
                            lambda *a, **k: ([], True))
        staged = _staged(dirs)
        (staged / "01.flac").write_text("audio")

    @pytest.mark.parametrize("outcome", ["needs_review", "duplicate"])
    def test_beets_verdicts_count(self, s, monkeypatch, outcome):
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **k: outcome)
        s.process_completed_album(_album(), [])
        assert s._import_success_count == 1

    def test_a_raising_import_does_not(self, s, monkeypatch):
        def boom(folder, **k):
            raise RuntimeError("beets import timed out")

        monkeypatch.setattr(s, "beets_import_album", boom)
        with pytest.raises(RuntimeError):
            s.process_completed_album(_album(), [])
        assert s._import_success_count == 0

    def test_the_music_tag_tail_counts(self, s, monkeypatch):
        s.use_beets = False
        monkeypatch.setattr(s, "write_audio_tags", lambda album: None)
        s.process_completed_album(_album(), [])
        assert s._import_success_count == 1

