"""Untracked slskd transfers: cancel them, clear what they leave, never race an admission.

Traced live 2026-09-27 on the test stack (soularr-abandoned-transfer-resurrection):
a rollback whose cancels failed while slskd was restarting, and an enqueue call that
raised after slskd had registered the files, both left transfers no album tracked.
slskd re-requested the queued ones under new ids when it came back, and they
downloaded into the album's folder name -- where the NEXT grab of that folder was
written "<name>_<ticks>" beside the leftover, and staging took the leftover.

These tests pin untracked.py's rules and the three places it is wired in:
slskd_do_enqueue (folder check, in-flight keys, cleanup after a raised enqueue),
importer._sized_source (staging the renamed copy), and the config keys.
"""
import configparser
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import soularr

USER = "peer"
DIR = "Music\\Artist\\Album (2001)"
LEAF = "Album (2001)"


def _remote(name, directory=DIR):
    return f"{directory}\\{name}"


def _record(name, state, rid, directory=DIR, **extra):
    return dict({"id": rid, "filename": _remote(name, directory), "state": state}, **extra)


def _index(*records_by_user):
    """index_all_downloads over [(username, [records])], one directory per user."""
    payload = []
    for username, records in records_by_user:
        payload.append({"username": username,
                        "directories": [{"directory": DIR, "files": list(records)}]})
    return soularr.index_all_downloads(payload)


def _tracked(name, username=USER, rid="t1", directory=DIR):
    return {"username": username, "filename": _remote(name, directory), "id": rid,
            "file_dir": directory}


@pytest.fixture
def dl(s, monkeypatch, tmp_path):
    """A real download dir with the album's local folder, and a quarantine dir.
    processed_dir is set, as it always is under beets: finished albums live elsewhere
    (TestLegacyFinishedAlbumsInDownloadDir covers the other case)."""
    root = tmp_path / "downloads"
    folder = root / LEAF
    folder.mkdir(parents=True)
    monkeypatch.setattr(s, "slskd_download_dir", str(root))
    monkeypatch.setattr(s, "processed_dir", str(tmp_path / "processed"))
    monkeypatch.setattr(s, "dupe_quarantine_dir", str(tmp_path / "quarantine"))
    monkeypatch.setattr(s, "untracked_transfer_grace", 100)
    return folder


def _write(folder, name, size=10):
    path = folder / name
    path.write_bytes(b"x" * size)
    return path


def _quarantined(tmp_path):
    q = tmp_path / "quarantine"
    return sorted(p.name for p in q.rglob("*") if p.is_file()) if q.exists() else []


# --------------------------------------------------------------------------- #
# the sweep: live transfers
# --------------------------------------------------------------------------- #
class TestSweepCancelsLiveUntrackedTransfers:
    def test_only_after_the_grace_period(self, s, mock_slskd, dl):
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Queued, Remotely", "r1")]))
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 0)
        mock_slskd.transfers.cancel_download.assert_not_called()
        assert s.sweep_untracked_transfers(index=index, now=150) == (1, 0)
        mock_slskd.transfers.cancel_download.assert_called_once_with(
            username=USER, id="r1", remove=True)

    def test_a_tracked_transfer_is_never_cancelled(self, s, mock_slskd, dl):
        s.set_active_grab_list({7: {"files": [_tracked("01.flac")]}})
        index = _index((USER, [_record("01.flac", "InProgress", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        s.sweep_untracked_transfers(index=index, now=10_000)
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_an_admission_in_progress_is_never_cancelled(self, s, mock_slskd, dl):
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Queued, Remotely", "r1")]))
        with s.enqueue_in_flight(USER, [_remote("01.flac")]):
            s.sweep_untracked_transfers(index=index, now=0)
            s.sweep_untracked_transfers(index=index, now=10_000)
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_the_grace_restarts_when_an_admission_lets_go(self, s, mock_slskd, dl):
        # The caller inserts into grab_list just AFTER slskd_do_enqueue returns: the
        # grace must be measured from then, not from when the sweep first saw it.
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Queued, Remotely", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        with s.enqueue_in_flight(USER, [_remote("01.flac")]):
            pass
        s.sweep_untracked_transfers(index=index, now=150)
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_a_transfer_still_being_enqueued_is_left_until_it_is_placed(self, s, mock_slskd, dl):
        # Cancelling mid-enqueue is what strands a transfer as a ghost.
        s.set_active_grab_list({})
        for state in ("Queued, Locally", "Requested"):
            index = _index((USER, [_record("01.flac", state, "r1")]))
            s.sweep_untracked_transfers(index=index, now=0)
            s.sweep_untracked_transfers(index=index, now=10_000)
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_nothing_without_a_grab_list(self, s, mock_slskd, dl):
        index = _index((USER, [_record("01.flac", "InProgress", "r1")]))
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 0)
        assert s.sweep_untracked_transfers(index=index, now=10_000) == (0, 0)
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_nothing_while_slskd_is_unreadable(self, s, mock_slskd, dl, monkeypatch):
        s.set_active_grab_list({})
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        assert s.sweep_untracked_transfers(now=10_000) == (0, 0)

    def test_many_are_cancelled_concurrently(self, s, mock_slskd, dl):
        # slskd's cancel blocks 3-10s per file under load, and the sweep runs in the
        # monitor loop: a restart that resurrects dozens must not stall polling.
        import time as _time
        s.set_active_grab_list({})
        mock_slskd.transfers.cancel_download.side_effect = lambda **k: _time.sleep(0.5)
        index = _index((USER, [_record(f"0{i}.flac", "Queued, Remotely", f"r{i}") for i in range(4)]))
        s.sweep_untracked_transfers(index=index, now=0)
        started = _time.monotonic()
        assert s.sweep_untracked_transfers(index=index, now=150) == (4, 0)
        assert _time.monotonic() - started < 1.5

    def test_first_seen_forgets_what_slskd_no_longer_holds(self, s, mock_slskd, dl):
        # A daemon runs for weeks; the timing table must not grow with every
        # transfer it ever saw.
        s.set_active_grab_list({})
        s.sweep_untracked_transfers(index=_index((USER, [_record("01.flac", "InProgress", "r1")])), now=0)
        assert len(s.untracked._first_seen) == 1
        s.sweep_untracked_transfers(index=_index(), now=10)
        assert s.untracked._first_seen == {}

    def test_a_failing_cancel_is_retried_next_sweep(self, s, mock_slskd, dl):
        s.set_active_grab_list({})
        mock_slskd.transfers.cancel_download.side_effect = [RuntimeError("500"), None]
        index = _index((USER, [_record("01.flac", "InProgress", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert s.sweep_untracked_transfers(index=index, now=150) == (0, 0)
        assert s.sweep_untracked_transfers(index=index, now=200) == (1, 0)

    def test_a_cancelled_transfers_partial_is_deleted(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        # remove=True drops the record, so no later sweep sees an ended one to clear
        # the partial by: the cancel itself has to.
        incomplete = tmp_path / "incomplete" / USER / "Music" / "Artist" / LEAF
        incomplete.mkdir(parents=True)
        _write(incomplete, "01.flac", size=3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "InProgress", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert (incomplete / "01.flac").exists(), "not before the cancel"
        assert s.sweep_untracked_transfers(index=index, now=150) == (1, 0)
        assert not (incomplete / "01.flac").exists()

    def test_a_partial_whose_cancel_failed_is_kept(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        incomplete = tmp_path / "incomplete" / USER / "Music" / "Artist" / LEAF
        incomplete.mkdir(parents=True)
        _write(incomplete, "01.flac", size=3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "InProgress", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        s.sweep_untracked_transfers(index=index, now=150)
        assert (incomplete / "01.flac").exists()


# --------------------------------------------------------------------------- #
# the sweep: what ended transfers left behind
# --------------------------------------------------------------------------- #
class TestSweepDisposesOfLeftovers:
    def test_quarantined_by_default_including_renames(self, s, mock_slskd, dl, tmp_path):
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        _write(dl, "01_639193163838853764.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 2)
        assert not dl.exists(), "the folder it emptied goes too"
        assert _quarantined(tmp_path) == ["01.flac", "01_639193163838853764.flac"]

    def test_a_folder_with_anything_else_in_it_stays(self, s, mock_slskd, dl, tmp_path):
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        _write(dl, "cover.jpg")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert sorted(p.name for p in dl.iterdir()) == ["cover.jpg"]

    def test_deleted_when_asked(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "residue_action", "delete")
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert not (dl / "01.flac").exists()
        assert _quarantined(tmp_path) == []

    def test_left_in_place_when_quarantine_has_nowhere_to_go(self, s, mock_slskd, dl, monkeypatch):
        monkeypatch.setattr(s, "dupe_quarantine_dir", "")
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert (dl / "01.flac").exists()

    def test_a_tracked_albums_file_at_the_same_path_is_untouched(self, s, mock_slskd, dl, tmp_path):
        # Another peer's copy of the same folder is being downloaded by a tracked album.
        s.set_active_grab_list({7: {"files": [_tracked("01.flac", username="other")]}})
        _write(dl, "01.flac")
        _write(dl, "01_639193163838853764.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert sorted(p.name for p in dl.iterdir()) == ["01.flac", "01_639193163838853764.flac"]
        assert _quarantined(tmp_path) == []

    def test_held_while_slskd_may_still_re_request_it(self, s, mock_slskd, dl, tmp_path):
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        just_now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        shutdown = {"exception": "Application shut down"}
        index = _index((USER, [_record("01.flac", "Completed, Errored", "r1", endedAt=just_now, **shutdown)]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert (dl / "01.flac").exists()
        index = _index((USER, [_record("01.flac", "Completed, Errored", "r1", endedAt=long_ago, **shutdown)]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert not (dl / "01.flac").exists()

    def test_the_partial_in_the_incomplete_dir_is_deleted(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        incomplete = tmp_path / "incomplete" / USER / "Music" / "Artist" / LEAF
        incomplete.mkdir(parents=True)
        _write(incomplete, "01.flac", size=3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Completed, Cancelled", "r1",
                                       endedAt="2020-01-01T00:00:00Z")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert not (incomplete / "01.flac").exists()

    def test_a_tracked_albums_partial_is_kept(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        incomplete = tmp_path / "incomplete" / USER / "Music" / "Artist" / LEAF
        incomplete.mkdir(parents=True)
        _write(incomplete, "01.flac", size=3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        s.set_active_grab_list({7: {"files": [_tracked("01.flac", username="other")]}})
        index = _index((USER, [_record("01.flac", "Completed, Errored", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert (incomplete / "01.flac").exists()

    def test_a_partial_is_deleted_when_nothing_reached_the_download_dir(
            self, s, mock_slskd, dl, tmp_path, monkeypatch):
        # A transfer that never finished left its partial and NO download folder --
        # the partial is the whole point, so the folder's absence must not skip it.
        dl.rmdir()
        incomplete = tmp_path / "incomplete" / USER / "Music" / "Artist" / LEAF
        incomplete.mkdir(parents=True)
        _write(incomplete, "01.flac", size=3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Completed, Errored", "r1")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert not (incomplete / "01.flac").exists()

    def test_the_incomplete_dir_is_walked_once_per_ended_transfer(
            self, s, mock_slskd, dl, tmp_path, monkeypatch):
        # slskd keeps ended records until they are swept, and each look is a walk of
        # the whole incomplete dir.
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        walks = []
        monkeypatch.setattr(s, "find_in_incomplete", lambda files: walks.append(files) or {})
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Completed, Errored", "r1")]))
        for now in (0, 60, 120):
            s.sweep_untracked_transfers(index=index, now=now)
        assert len(walks) == 1

    def test_a_parked_albums_files_are_untouched(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        # Parked in place: out of grab_list, audio still in the download dir, slskd
        # records never removed -- and parking promises not to delete a byte.
        parked_path = tmp_path / "parked.json"
        monkeypatch.setattr(s, "parked_imports_file_path", str(parked_path))
        assert s.save_parked_imports(str(parked_path), {9: {"files": [_tracked("01.flac")]}})
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 0)
        assert (dl / "01.flac").exists()
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: index)
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        assert (dl / "01.flac").exists()

    def test_an_unreadable_parked_store_touches_nothing(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        # load_parked_imports reads an unreadable store as {}: every parked album's
        # audio would look untracked. A directory at the path is a real OSError on
        # open (PermissionError on Windows, IsADirectoryError on Linux).
        parked_path = tmp_path / "parked.json"
        parked_path.mkdir()
        monkeypatch.setattr(s, "parked_imports_file_path", str(parked_path))
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1"),
                               _record("02.flac", "InProgress", "r2")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert s.sweep_untracked_transfers(index=index, now=150) == (0, 0)
        assert (dl / "01.flac").exists()
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: index)
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        assert (dl / "01.flac").exists()
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_an_absent_parked_store_means_nothing_is_parked(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "parked_imports_file_path", str(tmp_path / "never-written.json"))
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 1)

    def test_nothing_is_disposed_of_while_a_force_import_is_on(self, s, mock_slskd, dl, monkeypatch):
        # Its disk half imports exactly the folders no album claims.
        monkeypatch.setattr(s.tasks, "snapshot", lambda: {"state": s.tasks.RUNNING})
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1"),
                               _record("02.flac", "InProgress", "r2")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert s.sweep_untracked_transfers(index=index, now=150) == (1, 0), "cancels still go"
        assert (dl / "01.flac").exists()


# --------------------------------------------------------------------------- #
# interval gating
# --------------------------------------------------------------------------- #
class TestMaybeSweep:
    def test_off_at_zero(self, s, monkeypatch):
        calls = []
        monkeypatch.setattr(s.untracked, "sweep_untracked_transfers", lambda **k: calls.append(k))
        monkeypatch.setattr(s, "untracked_sweep_interval", 0)
        assert s.maybe_sweep_untracked_transfers() is None
        assert calls == []

    def test_once_per_interval(self, s, monkeypatch):
        calls = []
        monkeypatch.setattr(s.untracked, "sweep_untracked_transfers", lambda **k: calls.append(k) or (0, 0))
        monkeypatch.setattr(s, "untracked_sweep_interval", 3600)
        s.maybe_sweep_untracked_transfers()
        s.maybe_sweep_untracked_transfers()
        assert len(calls) == 1

    def test_the_sweep_reads_slskd_itself(self, s, mock_slskd, dl, monkeypatch):
        # Never an older list, such as the poll's: a poll cycle can run for minutes,
        # and a stale list shows a finished transfer as live (cancelled with
        # remove=True, its file left with no record to dispose of it by).
        reads = []
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: reads.append(1) or _index())
        monkeypatch.setattr(s, "untracked_sweep_interval", 60)
        s.set_active_grab_list({})
        s.maybe_sweep_untracked_transfers()
        assert reads == [1]


# --------------------------------------------------------------------------- #
# before an enqueue: the target folder
# --------------------------------------------------------------------------- #
class TestPrepareDownloadFolder:
    def _no_transfers(self, s, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: _index())

    def test_leftover_audio_goes_other_files_stay(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        self._no_transfers(s, monkeypatch)
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        _write(dl, "01_639193163838853764.flac")
        _write(dl, "cover.jpg")
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        assert sorted(p.name for p in dl.iterdir()) == ["cover.jpg"]
        assert _quarantined(tmp_path) == ["01.flac", "01_639193163838853764.flac"]

    def test_a_tracked_albums_files_stay(self, s, mock_slskd, dl, monkeypatch):
        # monitor's single-file requeue grabs into a folder its own album is using.
        self._no_transfers(s, monkeypatch)
        s.set_active_grab_list({7: {"files": [_tracked("01.flac"), _tracked("02.flac", rid="t2")]}})
        _write(dl, "01.flac")
        assert s.prepare_download_folder(DIR, [_remote("02.flac")]) is True
        assert (dl / "01.flac").exists()

    def test_a_live_untracked_transfer_into_it_is_cancelled(self, s, mock_slskd, dl, monkeypatch):
        s.set_active_grab_list({})
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: _index((USER, [_record("03.flac", "InProgress", "r3")])))
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        mock_slskd.transfers.cancel_download.assert_called_once_with(
            username=USER, id="r3", remove=True)

    def test_a_cancel_that_fails_skips_the_candidate(self, s, mock_slskd, dl, monkeypatch):
        s.set_active_grab_list({})
        mock_slskd.transfers.cancel_download.side_effect = RuntimeError("500")
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: _index((USER, [_record("03.flac", "InProgress", "r3")])))
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is False

    def test_a_transfer_still_being_enqueued_skips_the_candidate(self, s, mock_slskd, dl, monkeypatch):
        s.set_active_grab_list({})
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: _index((USER, [_record("03.flac", "Queued, Locally", "r3")])))
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is False
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_nothing_is_touched_while_slskd_is_unreadable(self, s, mock_slskd, dl, monkeypatch):
        s.set_active_grab_list({})
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        _write(dl, "01.flac")
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        assert (dl / "01.flac").exists()

    def test_nothing_is_touched_without_a_grab_list(self, s, mock_slskd, dl, monkeypatch):
        self._no_transfers(s, monkeypatch)
        _write(dl, "01.flac")
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        assert (dl / "01.flac").exists()

    def test_a_quarantine_that_fails_skips_the_candidate(self, s, mock_slskd, dl, monkeypatch):
        # Same answer as a delete that fails: the leftover is still there to collide
        # with. Only quarantine with NO dir configured proceeds (with a warning).
        self._no_transfers(s, monkeypatch)
        monkeypatch.setattr(s.untracked, "_quarantine_file", lambda *a: False)
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is False
        assert (dl / "01.flac").exists()

    def test_what_is_tracked_is_read_after_slskds_list(self, s, mock_slskd, dl, monkeypatch):
        # An admission registering while slskd's list is read: its transfer is in the
        # list, so what is tracked must be read after, or it looks untracked.
        grab_list = {}
        s.set_active_grab_list(grab_list)

        def fetch():
            grab_list[7] = {"files": [_tracked("03.flac", rid="r3")]}
            return _index((USER, [_record("03.flac", "InProgress", "r3")]))

        monkeypatch.setattr(s, "fetch_downloads_index", fetch)
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_what_is_tracked_is_read_after_the_folder(self, s, mock_slskd, dl, monkeypatch):
        # An admission that registers, and whose small file lands, while the folder
        # is being listed: the file is on disk, so its claim must be read after.
        self._no_transfers(s, monkeypatch)
        grab_list = {}
        s.set_active_grab_list(grab_list)
        real_listdir = os.listdir

        def listdir(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(dl)):
                grab_list[7] = {"files": [_tracked("01.flac")]}
                _write(dl, "01.flac")
            return real_listdir(path)

        monkeypatch.setattr(s.untracked.os, "listdir", listdir)
        assert s.prepare_download_folder(DIR, [_remote("02.flac")]) is True
        assert (dl / "01.flac").exists()


class TestLocalPathRule:
    """One rule for where slskd writes a remote path, shared by the sweep, staging
    and the force import's busy-folder check. slskd splits remote paths on both
    separators and drops empty segments (FileSafety.GetDirectoryNameSafely)."""

    def test_either_separator_and_empty_segments(self, s, dl):
        root = s.slskd_download_dir
        want = os.path.join(root, LEAF, "01.flac")
        for remote in (f"Music\\Artist\\{LEAF}\\01.flac", f"Music/Artist/{LEAF}/01.flac",
                       f"Music\\Artist/{LEAF}\\\\01.flac", f"@@abc\\{LEAF}\\01.flac"):
            assert s.local_file_for(remote) == want, remote
        assert s.local_download_path({"file_dir": f"Music/Artist/{LEAF}"}) == os.path.join(root, LEAF)

    def test_no_folder_or_no_download_dir_is_none(self, s, dl, monkeypatch):
        assert s.local_file_for("01.flac") is None
        assert s.local_file_for(None) is None
        monkeypatch.setattr(s, "slskd_download_dir", None)
        assert s.local_file_for(_remote("01.flac")) is None

    def test_the_sweep_finds_a_forward_slash_transfers_leftover(self, s, mock_slskd, dl, tmp_path):
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = s.index_all_downloads([{"username": USER, "directories": [{
            "directory": DIR, "files": [{"id": "r1", "filename": f"Music/Artist/{LEAF}/01.flac",
                                         "state": "Completed, Succeeded"}]}]}])
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 1)

    def test_the_busy_folder_check_agrees(self, s, dl):
        busy = s.tasks._busy_folders({("u", "1"): {"filename": f"Music/Artist/{LEAF}/01.flac",
                                                    "state": "InProgress"}})
        assert busy == {os.path.normcase(os.path.normpath(str(dl)))}


class TestLegacyFinishedAlbumsInDownloadDir:
    """
    Legacy (music_tag) import with processed_dir unset files a finished album into
    download_dir/<"Artist - Title">. No grab_list entry owns it, so it must not be
    taken for a leftover by a later grab (or an untracked transfer) whose peer
    folder has the same name.
    """

    @pytest.fixture(autouse=True)
    def _legacy(self, s, dl, monkeypatch):
        # After dl, which sets processed_dir.
        monkeypatch.setattr(s, "processed_dir", None)

    def test_prepare_clears_only_the_names_the_grab_will_write(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: _index())
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        _write(dl, "01_639193163838853764.flac")
        _write(dl, "02 - Finished Track.flac")
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        assert sorted(p.name for p in dl.iterdir()) == ["02 - Finished Track.flac"]
        assert _quarantined(tmp_path) == ["01.flac", "01_639193163838853764.flac"]

    def test_prepare_still_cancels_a_live_untracked_transfer(self, s, mock_slskd, dl, monkeypatch):
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: _index((USER, [_record("03.flac", "InProgress", "r3")])))
        s.set_active_grab_list({})
        assert s.prepare_download_folder(DIR, [_remote("01.flac")]) is True
        mock_slskd.transfers.cancel_download.assert_called_once_with(
            username=USER, id="r3", remove=True)

    def test_the_sweep_disposes_of_nothing_in_the_download_dir(self, s, mock_slskd, dl, tmp_path):
        s.set_active_grab_list({})
        _write(dl, "01.flac")
        index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r1")]))
        assert s.sweep_untracked_transfers(index=index, now=0) == (0, 0)
        assert (dl / "01.flac").exists()

    def test_the_sweep_still_cancels_and_clears_partials(self, s, mock_slskd, dl, tmp_path, monkeypatch):
        incomplete = tmp_path / "incomplete" / USER / "Music" / "Artist" / LEAF
        incomplete.mkdir(parents=True)
        _write(incomplete, "01.flac", size=3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        s.set_active_grab_list({})
        index = _index((USER, [_record("01.flac", "Completed, Errored", "r1"),
                               _record("02.flac", "InProgress", "r2")]))
        s.sweep_untracked_transfers(index=index, now=0)
        assert s.sweep_untracked_transfers(index=index, now=150) == (1, 0)
        assert not (incomplete / "01.flac").exists()


# --------------------------------------------------------------------------- #
# slskd_do_enqueue
# --------------------------------------------------------------------------- #
class TestEnqueue:
    def _files(self, *names):
        return [{"filename": _remote(n), "size": 10} for n in names]

    def _registered_by_slskd(self, mock_slskd):
        mock_slskd.transfers.enqueue.side_effect = RuntimeError("500 database is locked")
        mock_slskd.transfers.get_downloads.return_value = {"directories": [{
            "directory": DIR, "files": [
                {"id": "r1", "filename": _remote("01.flac"), "state": "Queued, Remotely"},
                {"id": "r2", "filename": _remote("02.flac"), "state": "Queued, Remotely"},
                {"id": "r8", "filename": _remote("tracked.flac"), "state": "Queued, Remotely"},
                {"id": "r9", "filename": _remote("other.flac"), "state": "Queued, Remotely"},
            ]}]}

    def _cancelled(self, mock_slskd):
        return sorted(c.kwargs["id"] for c in mock_slskd.transfers.cancel_download.call_args_list)

    def test_a_raised_enqueue_cancels_what_slskd_registered(self, s, mock_slskd, dl):
        # slskd enqueues whole directories: an unrequested sibling no album tracks
        # (r9) goes too, one another album tracks (r8) stays.
        self._registered_by_slskd(mock_slskd)
        s.set_active_grab_list({7: {"files": [_tracked("tracked.flac", rid="r8")]}})
        assert s.slskd_do_enqueue(USER, self._files("01.flac", "02.flac"), DIR) is None
        assert self._cancelled(mock_slskd) == ["r1", "r2", "r9"]

    def test_only_the_requested_set_when_what_is_tracked_cannot_be_told(self, s, mock_slskd, dl):
        self._registered_by_slskd(mock_slskd)
        assert s.slskd_do_enqueue(USER, self._files("01.flac", "02.flac"), DIR) is None
        assert self._cancelled(mock_slskd) == ["r1", "r2"]

    def test_the_admission_keys_are_released_either_way(self, s, mock_slskd, dl):
        mock_slskd.transfers.enqueue.side_effect = RuntimeError("timeout")
        mock_slskd.transfers.get_downloads.return_value = {"directories": []}
        s.slskd_do_enqueue(USER, self._files("01.flac"), DIR)
        assert s.untracked._in_flight == {}

    def test_an_unsafe_folder_is_not_enqueued_into(self, s, mock_slskd, dl, monkeypatch):
        monkeypatch.setattr(s, "prepare_download_folder", lambda d, names: False)
        assert s.slskd_do_enqueue(USER, self._files("01.flac"), DIR) is None
        mock_slskd.transfers.enqueue.assert_not_called()


# --------------------------------------------------------------------------- #
# an admission: tracked until the album is in grab_list
# --------------------------------------------------------------------------- #
class TestAdmissionHold:
    def _registers(self, mock_slskd, *names):
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = {"directories": [{
            "directory": DIR, "files": [
                {"id": f"r{i}", "filename": _remote(n), "size": 10, "state": "Queued, Remotely"}
                for i, n in enumerate(names)]}]}

    def test_what_an_enqueue_registered_stays_tracked_until_the_hold_ends(self, s, mock_slskd, dl):
        # A multi-disc album enters grab_list only after its LAST disc registers; the
        # first disc's transfers must not read untracked in between.
        self._registers(mock_slskd, "01.flac")
        s.set_active_grab_list({})
        with s.admission_hold():
            assert s.slskd_do_enqueue(USER, [{"filename": _remote("01.flac"), "size": 10}], DIR)
            assert (USER, _remote("01.flac")) in s.untracked._in_flight
            _write(dl, "01.flac")
            index = _index((USER, [_record("01.flac", "Completed, Succeeded", "r0")]))
            assert s.sweep_untracked_transfers(index=index, now=0) == (0, 0)
            assert s.sweep_untracked_transfers(index=index, now=10_000) == (0, 0)
            assert (dl / "01.flac").exists(), "a disc that already finished is not disposed of"
        assert s.untracked._in_flight == {}

    def test_outside_a_hold_the_enqueue_lets_go_on_return(self, s, mock_slskd, dl):
        self._registers(mock_slskd, "01.flac")
        assert s.slskd_do_enqueue(USER, [{"filename": _remote("01.flac"), "size": 10}], DIR)
        assert s.untracked._in_flight == {}

    def test_a_failed_enqueue_is_not_held(self, s, mock_slskd, dl):
        # Its transfers are being walked away from; the sweep may cancel what that missed.
        mock_slskd.transfers.enqueue.return_value = False
        with s.admission_hold():
            assert s.slskd_do_enqueue(USER, [{"filename": _remote("01.flac"), "size": 10}], DIR) is None
            assert s.untracked._in_flight == {}

    def test_enqueue_plan_inserts_inside_the_hold(self, s, monkeypatch):
        seen = {}

        class Recording(dict):
            def __setitem__(self, key, value):
                seen["held"] = dict(s.untracked._in_flight)
                super().__setitem__(key, value)

        def enqueue_single(album, candidates, filetype, match_info):
            s.hold_until_admitted(USER, [_remote("01.flac")])
            return True, [_tracked("01.flac")], []

        monkeypatch.setattr(s, "_enqueue_single", enqueue_single)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda *a: None)
        album = {"id": 5, "title": "T", "artistName": "A"}
        plan = {"album": album, "album_id": 5, "track_count": 1,
                "filetypes": [{"filetype": "flac", "single": [object()], "multi": None}]}
        grab_list = Recording()
        assert s.enqueue_plan(plan, grab_list, []) is True
        assert seen["held"] == {(USER, _remote("01.flac")): 1}
        assert s.untracked._in_flight == {}


# --------------------------------------------------------------------------- #
# staging: the leftover under the tracked name
# --------------------------------------------------------------------------- #
class TestStagingTakesTheRightSizedCopy:
    def test_the_renamed_copy_is_staged_and_the_leftover_goes(self, s, dl, tmp_path):
        leftover = _write(dl, "01.flac", size=5)
        renamed = _write(dl, "01_639193163838853764.flac", size=10)
        chosen = s.importer._sized_source(str(dl), str(leftover), {"size": 10})
        assert chosen == str(renamed)
        assert not leftover.exists()
        assert _quarantined(tmp_path) == ["01.flac"]

    def test_a_matching_size_is_staged_as_before(self, s, dl):
        path = _write(dl, "01.flac", size=10)
        _write(dl, "01_639193163838853764.flac", size=10)
        assert s.importer._sized_source(str(dl), str(path), {"size": 10}) == str(path)

    def test_no_right_sized_rename_keeps_the_old_behaviour(self, s, dl):
        path = _write(dl, "01.flac", size=5)
        _write(dl, "01_639193163838853764.flac", size=7)
        assert s.importer._sized_source(str(dl), str(path), {"size": 10}) == str(path)
        assert path.exists()

    def test_an_unknown_size_or_missing_file_is_left_alone(self, s, dl):
        path = _write(dl, "01.flac", size=5)
        assert s.importer._sized_source(str(dl), str(path), {}) == str(path)
        missing = str(dl / "02.flac")
        assert s.importer._sized_source(str(dl), missing, {"size": 10}) == missing

    def test_the_live_records_size_decides(self, s, dl):
        # The same byte count unlanded_files judges the album by: slskd's live record
        # first (an adopted re-enqueued copy's journaled size predates the adoption).
        leftover = _write(dl, "01.flac", size=5)
        renamed = _write(dl, "01_639193163838853764.flac", size=10)
        file = {"size": 7, "status": {"size": 10}}
        assert s.importer._sized_source(str(dl), str(leftover), file) == str(renamed)

    def test_the_album_reads_landed_when_staging_would_take_the_rename(self, s, dl):
        # Read as not-landed, the album waited out files_settle_grace and a same-named
        # partial marked it stranded: the retry deleted the good rename.
        _write(dl, "01.flac", size=5)
        _write(dl, "01_639193163838853764.flac", size=10)
        tracked = dict(_tracked("01.flac"), size=10)
        assert s.unlanded_files([tracked]) == []

    def test_a_wrong_size_with_no_right_sized_rename_is_not_landed(self, s, dl):
        _write(dl, "01.flac", size=5)
        tracked = dict(_tracked("01.flac"), size=10)
        assert s.unlanded_files([tracked]) == ["01.flac"]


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

    def test_defaults(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config())
        assert (s.untracked_sweep_interval, s.untracked_transfer_grace, s.residue_action) == (
            60, 120, "quarantine")

    def test_reads_them(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config(untracked_sweep_interval="0", untracked_transfer_grace="30",
                                     residue_action="Delete"))
        assert (s.untracked_sweep_interval, s.untracked_transfer_grace, s.residue_action) == (
            0, 30, "delete")

    def test_an_unknown_action_falls_back_to_quarantine(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._config(residue_action="shred"))
        assert s.residue_action == "quarantine"
