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
    """A real download dir with the album's local folder, and a quarantine dir."""
    root = tmp_path / "downloads"
    folder = root / LEAF
    folder.mkdir(parents=True)
    monkeypatch.setattr(s, "slskd_download_dir", str(root))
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


# --------------------------------------------------------------------------- #
# slskd_do_enqueue
# --------------------------------------------------------------------------- #
class TestEnqueue:
    def _files(self, *names):
        return [{"filename": _remote(n), "size": 10} for n in names]

    def test_a_raised_enqueue_cancels_what_slskd_registered(self, s, mock_slskd, dl):
        mock_slskd.transfers.enqueue.side_effect = RuntimeError("500 database is locked")
        mock_slskd.transfers.get_downloads.return_value = {"directories": [{
            "directory": DIR, "files": [
                {"id": "r1", "filename": _remote("01.flac"), "state": "Queued, Remotely"},
                {"id": "r2", "filename": _remote("02.flac"), "state": "Queued, Remotely"},
                {"id": "r9", "filename": _remote("other.flac"), "state": "Queued, Remotely"},
            ]}]}
        assert s.slskd_do_enqueue(USER, self._files("01.flac", "02.flac"), DIR) is None
        cancelled = sorted(c.kwargs["id"] for c in mock_slskd.transfers.cancel_download.call_args_list)
        assert cancelled == ["r1", "r2"]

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
