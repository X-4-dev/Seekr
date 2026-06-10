"""Tests for slskd interaction helpers."""
import os

import pytest
import requests


# --------------------------------------------------------------------------- #
# downloads_all_done
# --------------------------------------------------------------------------- #
class TestDownloadsAllDone:
    def _f(self, state, **extra):
        return {"status": {"state": state, **extra}, "filename": "f"}

    def test_all_completed(self, s):
        downloads = [self._f("Completed, Succeeded"), self._f("Completed, Succeeded")]
        all_done, errors = s.downloads_all_done(downloads)
        assert all_done is True
        assert errors is None

    def test_one_not_done(self, s):
        downloads = [self._f("Completed, Succeeded"), self._f("InProgress")]
        all_done, errors = s.downloads_all_done(downloads)
        assert all_done is False
        assert errors is None

    def test_errors_collected(self, s):
        downloads = [self._f("Completed, Succeeded"), self._f("Completed, Errored")]
        all_done, errors = s.downloads_all_done(downloads)
        assert all_done is False
        assert errors is not None and len(errors) == 1

    @pytest.mark.parametrize("bad", [
        "Completed, Cancelled", "Completed, TimedOut",
        "Completed, Errored", "Completed, Rejected", "Completed, Aborted",
    ])
    def test_each_error_state_flagged(self, s, bad):
        all_done, errors = s.downloads_all_done([self._f(bad)])
        assert errors is not None and len(errors) == 1

    def test_queued_remotely_not_done_not_error(self, s):
        downloads = [self._f("Queued, Remotely"), self._f("Queued, Remotely")]
        all_done, errors = s.downloads_all_done(downloads)
        assert all_done is False
        assert errors is None

    def test_none_status_skipped(self, s):
        downloads = [{"status": None, "filename": "f"}]
        all_done, errors = s.downloads_all_done(downloads)
        # None status doesn't flip all_done off in the loop body
        assert all_done is True


# --------------------------------------------------------------------------- #
# slskd_download_status
# --------------------------------------------------------------------------- #
class TestSlskdDownloadStatus:
    def test_populates_status(self, s, mock_slskd):
        mock_slskd.transfers.get_download.return_value = {"state": "InProgress"}
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads)
        assert ok is True
        assert downloads[0]["status"] == {"state": "InProgress"}

    def test_error_sets_status_none_and_returns_false(self, s, mock_slskd):
        mock_slskd.transfers.get_download.side_effect = Exception("boom")
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads)
        assert ok is False
        assert downloads[0]["status"] is None


# --------------------------------------------------------------------------- #
# cancel_and_delete
# --------------------------------------------------------------------------- #
class TestCancelAndDelete:
    def test_cancels_and_removes_file_and_empty_dir(self, s, mock_slskd, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        album_dir = tmp_path / "AlbumFolder"
        album_dir.mkdir()
        f = album_dir / "song.flac"
        f.write_text("data")
        files = [{
            "username": "u", "id": "1",
            "filename": "remote\\path\\song.flac",
            "file_dir": "remote\\path\\AlbumFolder",
        }]
        s.cancel_and_delete(files)
        mock_slskd.transfers.cancel_download.assert_called_once_with(username="u", id="1")
        assert not f.exists()
        # Empty source dir removed.
        assert not album_dir.exists()

    def test_keeps_nonempty_dir(self, s, mock_slskd, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        album_dir = tmp_path / "AlbumFolder"
        album_dir.mkdir()
        (album_dir / "song.flac").write_text("data")
        (album_dir / "other.flac").write_text("keep")  # co-located album file
        files = [{
            "username": "u", "id": "1",
            "filename": "remote\\AlbumFolder\\song.flac",
            "file_dir": "remote\\AlbumFolder",
        }]
        s.cancel_and_delete(files)
        assert album_dir.exists()
        assert (album_dir / "other.flac").exists()

    def test_cancel_failure_is_swallowed(self, s, mock_slskd, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        mock_slskd.transfers.cancel_download.side_effect = Exception("net")
        files = [{
            "username": "u", "id": "1",
            "filename": "remote\\AlbumFolder\\song.flac",
            "file_dir": "remote\\AlbumFolder",
        }]
        # Should not raise even though cancel fails and file doesn't exist.
        s.cancel_and_delete(files)


# --------------------------------------------------------------------------- #
# check_for_match
# --------------------------------------------------------------------------- #
class TestCheckForMatch:
    def test_broken_user_short_circuits(self, s, mock_slskd):
        s.broken_user = ["baduser"]
        found, directory, file_dir = s.check_for_match(
            [{"title": "t"}], "flac", ["dir"], "baduser", "Album"
        )
        assert found is False
        mock_slskd.users.directory.assert_not_called()

    def test_successful_match_caches_directory(self, s, mock_slskd):
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        s.slskd_version_supported = True
        directory_payload = {"files": [
            {"filename": "Track One.flac"},
            {"filename": "Track Two.flac"},
        ]}
        mock_slskd.users.directory.return_value = [directory_payload]
        tracks = [{"title": "Track One"}, {"title": "Track Two"}]
        found, directory, file_dir = s.check_for_match(
            tracks, "flac", ["remote\\dir"], "gooduser", "Album"
        )
        assert found is True
        assert file_dir == "remote\\dir"
        # Cached for the user/dir.
        assert "gooduser" in s.folder_cache

    def test_fetched_directory_is_slimmed_before_caching(self, s, mock_slskd):
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        s.slskd_version_supported = True
        directory_payload = {
            "name": "remote\\dir",
            "fileCount": 1,
            "files": [{
                "filename": "Track One.flac",
                "size": 999,
                "code": 1,
                "extension": ".flac",
                "isLocked": False,
            }],
        }
        mock_slskd.users.directory.return_value = [directory_payload]
        found, directory, _ = s.check_for_match(
            [{"title": "Track One"}], "flac", ["remote\\dir"], "gooduser", "Album"
        )
        assert found is True
        cached = s.folder_cache["gooduser"]["remote\\dir"]
        assert set(cached.keys()) == {"name", "files"}
        assert cached["files"] == [{"filename": "Track One.flac", "size": 999}]
        # The directory handed back for matching/enqueue is the slimmed one.
        assert directory is cached

    def test_uses_cache_when_present(self, s, mock_slskd):
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        cached = {"files": [{"filename": "Track One.flac"}]}
        s.folder_cache = {"u": {"d": cached}}
        found, directory, file_dir = s.check_for_match(
            [{"title": "Track One"}], "flac", ["d"], "u", "Album"
        )
        assert found is True
        mock_slskd.users.directory.assert_not_called()

    def test_http_error_skips_folder(self, s, mock_slskd):
        resp = requests.Response()
        resp.status_code = 500
        err = requests.exceptions.HTTPError(response=resp)
        mock_slskd.users.directory.side_effect = err
        found, _, _ = s.check_for_match(
            [{"title": "t"}], "flac", ["d"], "u", "Album"
        )
        assert found is False
        # HTTP error does NOT mark the user broken.
        assert "u" not in s.broken_user

    def test_generic_error_marks_user_broken(self, s, mock_slskd):
        mock_slskd.users.directory.side_effect = Exception("boom")
        found, _, _ = s.check_for_match(
            [{"title": "t"}], "flac", ["d"], "u", "Album"
        )
        assert found is False
        assert "u" in s.broken_user

    def test_count_mismatch_no_match(self, s, mock_slskd):
        s.allowed_filetypes = ["flac"]
        # Directory has 1 track but we want 2 -> count mismatch -> no match
        mock_slskd.users.directory.return_value = [{"files": [{"filename": "a.flac"}]}]
        found, _, _ = s.check_for_match(
            [{"title": "a"}, {"title": "b"}], "flac", ["d"], "u", "Album"
        )
        assert found is False

    def test_old_slskd_version_no_index(self, s, mock_slskd):
        # When version unsupported, directory() result is used directly (no [0]).
        s.slskd_version_supported = False
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        mock_slskd.users.directory.return_value = {"files": [{"filename": "Track One.flac"}]}
        found, _, _ = s.check_for_match(
            [{"title": "Track One"}], "flac", ["d"], "u", "Album"
        )
        assert found is True


# --------------------------------------------------------------------------- #
# slskd_do_enqueue
# --------------------------------------------------------------------------- #
class TestSlskdDoEnqueue:
    def test_successful_enqueue_tracks_requested_files(self, s, mock_slskd):
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = {
            "directories": [{
                "directory": "remote\\dir",
                "files": [
                    {"filename": "remote\\dir\\song.flac", "id": "id1", "size": 100},
                ],
            }]
        }
        files = [{"filename": "remote\\dir\\song.flac", "size": 100}]
        result = s.slskd_do_enqueue("u", files, "remote\\dir")
        assert result is not None
        assert result[0]["id"] == "id1"
        assert result[0]["username"] == "u"

    def test_enqueue_returns_none_on_failure(self, s, mock_slskd):
        mock_slskd.transfers.enqueue.return_value = False
        result = s.slskd_do_enqueue("u", [{"filename": "f", "size": 1}], "dir")
        assert result is None

    def test_enqueue_exception_returns_none(self, s, mock_slskd):
        mock_slskd.transfers.enqueue.side_effect = Exception("boom")
        result = s.slskd_do_enqueue("u", [{"filename": "f", "size": 1}], "dir")
        assert result is None

    def test_cancels_unrequested_files(self, s, mock_slskd):
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = {
            "directories": [{
                "directory": "dir",
                "files": [
                    {"filename": "dir\\song.flac", "id": "wanted", "size": 100},
                    {"filename": "dir\\cover.jpg", "id": "unwanted", "size": 5},
                ],
            }]
        }
        files = [{"filename": "dir\\song.flac", "size": 100}]
        result = s.slskd_do_enqueue("u", files, "dir")
        assert len(result) == 1
        mock_slskd.transfers.cancel_download.assert_called_once_with(username="u", id="unwanted")

    def test_timeout_when_files_never_appear(self, s, mock_slskd, monkeypatch):
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = {"directories": []}
        # Make time advance past the deadline quickly.
        times = iter([1000, 1000, 2000, 2000, 3000, 3000])
        monkeypatch.setattr(s.time, "time", lambda: next(times, 9999))
        result = s.slskd_do_enqueue("u", [{"filename": "dir\\f.flac", "size": 1}], "dir")
        assert result is None
