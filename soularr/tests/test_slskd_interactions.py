"""Tests for slskd interaction helpers."""
import itertools
import os
import threading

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

    def test_none_status_not_done(self, s):
        # A file whose status couldn't be read must not be counted as complete.
        downloads = [{"status": None, "filename": "f"}]
        all_done, errors = s.downloads_all_done(downloads)
        assert all_done is False
        assert errors is None

    def test_none_status_with_other_succeeded_not_done(self, s):
        # Even if all other files succeeded, a None-status file keeps all_done False.
        downloads = [self._f("Completed, Succeeded"), {"status": None, "filename": "f2"}]
        all_done, errors = s.downloads_all_done(downloads)
        assert all_done is False
        assert errors is None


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
        # A generic (non-404) error is transient: it must NOT be flagged missing.
        assert "status_missing" not in downloads[0]

    def _http_404(self):
        resp = requests.models.Response()
        resp.status_code = 404
        return requests.exceptions.HTTPError(response=resp)

    def test_404_flags_status_missing(self, s, mock_slskd):
        # A vanished transfer (slskd 404) is flagged so the monitor can fail the
        # album for re-search instead of skipping it forever.
        mock_slskd.transfers.get_download.side_effect = self._http_404()
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads)
        assert ok is False
        assert downloads[0]["status"] is None
        assert downloads[0]["status_missing"] is True

    def test_404_via_jsondecodeerror_flags_status_missing(self, s, mock_slskd):
        # Production path: slskd_api's get_download calls response.json() without
        # raise_for_status(), so a real 404 with an empty body surfaces as a
        # requests.JSONDecodeError whose .response is None — the status code is
        # lost on the exception. Detection must fall back to probing the endpoint
        # for the real HTTP status, otherwise the vanished-transfer feature never
        # triggers in production and the album is carried forever.
        mock_slskd.transfers.get_download.side_effect = \
            requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        probe_resp = requests.models.Response()
        probe_resp.status_code = 404
        mock_slskd.transfers.session.get.return_value = probe_resp
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads)
        assert ok is False
        assert downloads[0]["status"] is None
        assert downloads[0]["status_missing"] is True

    def test_jsondecodeerror_non_404_probe_is_transient(self, s, mock_slskd):
        # If the probe comes back non-404 (e.g. slskd returned a 5xx or a transient
        # blip), the read is transient and must NOT be flagged missing.
        mock_slskd.transfers.get_download.side_effect = \
            requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        probe_resp = requests.models.Response()
        probe_resp.status_code = 503
        mock_slskd.transfers.session.get.return_value = probe_resp
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads)
        assert ok is False
        assert downloads[0]["status"] is None
        assert "status_missing" not in downloads[0]

    def test_failed_probe_treated_as_transient(self, s, mock_slskd):
        # If the existence probe itself raises (slskd unreachable), we cannot prove
        # the transfer is gone, so treat it as transient rather than failing the album.
        mock_slskd.transfers.get_download.side_effect = \
            requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        mock_slskd.transfers.session.get.side_effect = ConnectionError("down")
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads)
        assert ok is False
        assert "status_missing" not in downloads[0]

    def test_404_on_completed_file_preserves_success(self, s, mock_slskd):
        # slskd cleaning up a finished transfer must NOT be treated as vanished:
        # the file is on disk, so its success is preserved and the album can still
        # be considered complete.
        mock_slskd.transfers.get_download.side_effect = self._http_404()
        prev = {"state": "Completed, Succeeded", "bytesTransferred": 10}
        downloads = [{"username": "u", "id": "1", "filename": "f", "status": prev}]
        ok = s.slskd_download_status(downloads)
        assert ok is True
        assert downloads[0]["status"] == prev
        assert "status_missing" not in downloads[0]

    def test_recovered_read_clears_missing_flag(self, s, mock_slskd):
        # A transfer that reappears clears the stale missing flag.
        mock_slskd.transfers.get_download.return_value = {"state": "InProgress"}
        downloads = [{"username": "u", "id": "1", "filename": "f", "status_missing": True}]
        ok = s.slskd_download_status(downloads)
        assert ok is True
        assert "status_missing" not in downloads[0]


# --------------------------------------------------------------------------- #
# Bulk download status (one get_all_downloads per poll, not one GET per file)
# --------------------------------------------------------------------------- #
class TestBulkDownloadStatus:
    """
    The monitor polls every tracked file's status each 5s cycle. Done as one
    HTTP request per file, a full window (e.g. 50 albums x 10 files) is ~100
    requests/second sustained against slskd — the dominant idle CPU cost in
    both containers. The poll instead makes ONE get_all_downloads call per
    cycle and resolves each file from the indexed payload.
    """

    def _payload(self, *entries):
        users = {}
        for uname, fid, state in entries:
            users.setdefault(uname, []).append(
                {"id": fid, "state": state, "bytesTransferred": 0, "filename": f"f{fid}"})
        return [{"username": u, "directories": [{"directory": "d", "files": files}]}
                for u, files in users.items()]

    def test_index_all_downloads_shape(self, s):
        idx = s.index_all_downloads(
            self._payload(("u", "1", "InProgress"), ("v", "2", "Queued, Remotely")))
        assert idx[("u", "1")]["state"] == "InProgress"
        assert idx[("v", "2")]["state"] == "Queued, Remotely"
        assert s.index_all_downloads(None) == {}
        assert s.index_all_downloads([{"username": "u"}]) == {}  # tolerates gaps

    def test_fetch_downloads_index_success(self, s, mock_slskd):
        mock_slskd.transfers.get_all_downloads.return_value = \
            self._payload(("u", "1", "InProgress"))
        idx = s.fetch_downloads_index()
        assert ("u", "1") in idx

    def test_fetch_downloads_index_failure_returns_none(self, s, mock_slskd):
        mock_slskd.transfers.get_all_downloads.side_effect = Exception("down")
        assert s.fetch_downloads_index() is None

    def test_status_from_index_populates_without_http(self, s, mock_slskd):
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads, index={("u", "1"): {"state": "InProgress"}})
        assert ok is True
        assert downloads[0]["status"] == {"state": "InProgress"}
        mock_slskd.transfers.get_download.assert_not_called()

    def _http_404(self):
        resp = requests.models.Response()
        resp.status_code = 404
        return requests.exceptions.HTTPError(response=resp)

    def test_absent_from_index_falls_back_to_per_file_read(self, s, mock_slskd):
        # Absence from the bulk snapshot is rare (vanished transfer, or a
        # transfer admitted concurrently with the snapshot); it is confirmed
        # with a per-file read so the 404-vs-transient classification is
        # exactly the legacy path's.
        mock_slskd.transfers.get_download.side_effect = self._http_404()
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads, index={})
        assert ok is False
        assert downloads[0]["status"] is None
        assert downloads[0]["status_missing"] is True
        assert mock_slskd.transfers.get_download.call_count == 1

    def test_absent_but_admitted_mid_snapshot_resolves_per_file(self, s, mock_slskd):
        # The concurrent-admission race: the file was enqueued after the bulk
        # snapshot was taken, so the per-file fallback finds it alive.
        mock_slskd.transfers.get_download.return_value = {"state": "Queued, Remotely"}
        downloads = [{"username": "u", "id": "1", "filename": "f"}]
        ok = s.slskd_download_status(downloads, index={})
        assert ok is True
        assert downloads[0]["status"] == {"state": "Queued, Remotely"}

    def test_absent_but_succeeded_preserves_success(self, s, mock_slskd):
        mock_slskd.transfers.get_download.side_effect = self._http_404()
        prev = {"state": "Completed, Succeeded", "bytesTransferred": 10}
        downloads = [{"username": "u", "id": "1", "filename": "f", "status": prev}]
        ok = s.slskd_download_status(downloads, index={})
        assert ok is True
        assert downloads[0]["status"] == prev
        assert "status_missing" not in downloads[0]

    def test_present_in_index_clears_missing_flag(self, s):
        downloads = [{"username": "u", "id": "1", "filename": "f", "status_missing": True}]
        ok = s.slskd_download_status(downloads, index={("u", "1"): {"state": "InProgress"}})
        assert ok is True
        assert "status_missing" not in downloads[0]

    def test_mark_statuses_unreadable_is_transient(self, s):
        # Bulk fetch failed: every file is a transient unknown this cycle —
        # status None but NOT missing (mirrors a per-file network error).
        downloads = [{"username": "u", "id": "1", "filename": "f",
                      "status_missing": True, "status": {"state": "InProgress"}}]
        ok = s.mark_statuses_unreadable(downloads)
        assert ok is False
        assert downloads[0]["status"] is None
        assert "status_missing" not in downloads[0]


class TestPollCycleBulkFetch:
    def _grab(self):
        return {
            1: {"title": "T1", "artist": "A", "files": [
                {"username": "u", "id": "1", "filename": "f1"},
                {"username": "u", "id": "2", "filename": "f2"}]},
            2: {"title": "T2", "artist": "B", "files": [
                {"username": "v", "id": "3", "filename": "f3"}]},
        }

    def _bulk(self):
        return [
            {"username": "u", "directories": [{"directory": "d", "files": [
                {"id": "1", "state": "Queued, Remotely", "bytesTransferred": 0},
                {"id": "2", "state": "Queued, Remotely", "bytesTransferred": 0}]}]},
            {"username": "v", "directories": [{"directory": "d", "files": [
                {"id": "3", "state": "Queued, Remotely", "bytesTransferred": 0}]}]},
        ]

    def test_one_bulk_fetch_per_cycle_no_per_file_gets(self, s, mock_slskd):
        import threading
        mock_slskd.transfers.get_all_downloads.return_value = self._bulk()
        grab_list = self._grab()
        any_dl, read_failed, state_by_id = s._poll_cycle(grab_list, [], [], threading.Lock())
        assert mock_slskd.transfers.get_all_downloads.call_count == 1
        mock_slskd.transfers.get_download.assert_not_called()
        assert read_failed == set()
        assert state_by_id == {1: "not_started", 2: "not_started"}
        assert grab_list[1]["files"][0]["status"]["state"] == "Queued, Remotely"

    def test_bulk_failure_defers_every_album(self, s, mock_slskd):
        import threading
        mock_slskd.transfers.get_all_downloads.side_effect = Exception("slskd down")
        grab_list = self._grab()
        any_dl, read_failed, state_by_id = s._poll_cycle(grab_list, [], [], threading.Lock())
        # Transient outage: both albums deferred (unknown state), none failed,
        # no per-file fallback requests hammered a down slskd.
        assert read_failed == {1, 2}
        assert 1 in grab_list and 2 in grab_list
        mock_slskd.transfers.get_download.assert_not_called()
        assert "status_missing" not in grab_list[1]["files"][0]

    def test_empty_grab_list_makes_no_slskd_calls(self, s, mock_slskd):
        import threading
        s._poll_cycle({}, [], [], threading.Lock())
        mock_slskd.transfers.get_all_downloads.assert_not_called()
        mock_slskd.transfers.get_download.assert_not_called()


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
        mock_slskd.transfers.cancel_download.assert_called_once_with(username="u", id="1", remove=True)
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

    def test_removes_ticks_renamed_variants_of_tracked_files(self, s, mock_slskd, tmp_path):
        # slskd renames on write-conflict instead of overwriting. Deleting only the
        # exact tracked name left those orphans behind forever, so the folder stayed
        # poisoned: the album is re-searched, re-downloaded into the same folder, and
        # collides again. Clean up the album's OWN stems too.
        s.slskd_download_dir = str(tmp_path)
        album_dir = tmp_path / "AlbumFolder"
        album_dir.mkdir()
        (album_dir / "song.flac").write_text("data")
        (album_dir / "song_639193163838853764.flac").write_text("orphan")
        (album_dir / "song_639193163838853999.flac").write_text("orphan2")
        files = [{
            "username": "u", "id": "1",
            "filename": "remote\\AlbumFolder\\song.flac",
            "file_dir": "remote\\AlbumFolder",
        }]
        s.cancel_and_delete(files)
        assert not album_dir.exists()   # all three gone, dir now empty and removed

    def test_leaves_other_albums_ticks_variants_alone(self, s, mock_slskd, tmp_path):
        # Two albums whose remote folders share a basename map to the same local dir,
        # so the sweep must stay scoped to THIS album's stems.
        s.slskd_download_dir = str(tmp_path)
        album_dir = tmp_path / "AlbumFolder"
        album_dir.mkdir()
        (album_dir / "song.flac").write_text("data")
        (album_dir / "song_639193163838853764.flac").write_text("orphan")
        (album_dir / "other_639193163838853764.flac").write_text("co-located album")
        files = [{
            "username": "u", "id": "1",
            "filename": "remote\\AlbumFolder\\song.flac",
            "file_dir": "remote\\AlbumFolder",
        }]
        s.cancel_and_delete(files)
        assert not (album_dir / "song.flac").exists()
        assert not (album_dir / "song_639193163838853764.flac").exists()
        assert (album_dir / "other_639193163838853764.flac").exists()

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
        # Phase 4.5 stamps cached_at on the in-memory entry alongside the slim fields.
        assert set(cached.keys()) == {"name", "files", "cached_at"}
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

    def test_http_error_negative_cached_no_refetch(self, s, mock_slskd):
        # A 500 must be remembered so the same (user, folder) isn't re-fetched
        # by a later album, which previously spun the folder endlessly.
        resp = requests.Response()
        resp.status_code = 500
        err = requests.exceptions.HTTPError(response=resp)
        mock_slskd.users.directory.side_effect = err
        first, _, _ = s.check_for_match([{"title": "t"}], "flac", ["d"], "u", "Album")
        assert first is False
        assert ("u", "d") in s.failed_folders
        assert mock_slskd.users.directory.call_count == 1
        # Second pass over the same folder must skip the network entirely.
        second, _, _ = s.check_for_match([{"title": "t"}], "flac", ["d"], "u", "Album")
        assert second is False
        assert mock_slskd.users.directory.call_count == 1

    def test_concurrent_match_fetches_folder_once(self, s, mock_slskd):
        # When multiple workers match the same peer/folder at once they must
        # coalesce onto a single network fetch instead of each issuing their own
        # (the cause of the "3 hits per folder" duplicate fetching).
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        s.slskd_version_supported = True
        payload = {"files": [{"filename": "Track One.flac"}]}
        started = threading.Event()
        release = threading.Event()

        def slow_directory(username, directory):
            # Hold the fetch open so every thread is guaranteed to be waiting on
            # the same in-flight fetch before it completes.
            started.set()
            release.wait(5)
            return [payload]

        mock_slskd.users.directory.side_effect = slow_directory

        results = []

        def worker():
            results.append(
                s.check_for_match([{"title": "Track One"}], "flac", ["d"], "u", "Album")
            )

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        started.wait(5)
        release.set()
        for t in threads:
            t.join(5)

        assert all(found for found, _, _ in results)
        # The folder was fetched exactly once despite three concurrent matchers.
        assert mock_slskd.users.directory.call_count == 1

    def test_generic_error_marks_user_broken(self, s, mock_slskd):
        # broken_user_threshold defaults to 1 in tests, so a single generic fetch
        # failure sidelines the peer (the pre-resilience behaviour).
        mock_slskd.users.directory.side_effect = Exception("boom")
        found, _, _ = s.check_for_match(
            [{"title": "t"}], "flac", ["d"], "u", "Album"
        )
        assert found is False
        assert "u" in s.broken_user

    def test_transient_error_retried_then_succeeds(self, s, mock_slskd):
        # A transient fetch error is retried up to folder_fetch_retries times; a
        # later attempt that succeeds yields a normal match and does not sideline
        # the peer.
        s.folder_fetch_retries = 2
        s.broken_user_threshold = 1
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        mock_slskd.users.directory.side_effect = [
            Exception("boom"),
            Exception("boom again"),
            [{"files": [{"filename": "Track One.flac"}]}],
        ]
        found, _, _ = s.check_for_match(
            [{"title": "Track One"}], "flac", ["d"], "u", "Album"
        )
        assert found is True
        assert mock_slskd.users.directory.call_count == 3
        assert "u" not in s.broken_user
        assert ("u", "d") not in s.failed_folders

    def test_single_folder_failure_below_threshold_skips_only_folder(self, s, mock_slskd):
        # With a threshold above 1, one failed folder must NOT sideline the whole
        # peer — only that folder is negative-cached so the peer's other folders
        # still get a chance.
        s.folder_fetch_retries = 0
        s.broken_user_threshold = 2
        mock_slskd.users.directory.side_effect = Exception("boom")
        found, _, _ = s.check_for_match([{"title": "t"}], "flac", ["d"], "u", "Album")
        assert found is False
        assert "u" not in s.broken_user
        assert ("u", "d") in s.failed_folders
        assert s.user_fetch_failures.get("u") == 1

    def test_peer_sidelined_after_threshold_folders(self, s, mock_slskd):
        # Once a peer has failed broken_user_threshold distinct folders it is
        # sidelined for the rest of the run.
        s.folder_fetch_retries = 0
        s.broken_user_threshold = 2
        mock_slskd.users.directory.side_effect = Exception("boom")
        s.check_for_match([{"title": "t"}], "flac", ["d1"], "u", "Album")
        assert "u" not in s.broken_user
        s.check_for_match([{"title": "t"}], "flac", ["d2"], "u", "Album")
        assert "u" in s.broken_user

    def test_success_resets_failure_tally(self, s, mock_slskd):
        # A successful fetch clears the peer's accumulated failure count so old
        # transient blips don't eventually sideline a healthy peer.
        s.folder_fetch_retries = 0
        s.broken_user_threshold = 3
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        mock_slskd.users.directory.side_effect = [
            Exception("boom"),
            [{"files": [{"filename": "Track One.flac"}]}],
        ]
        s.check_for_match([{"title": "t"}], "flac", ["d1"], "u", "Album")
        assert s.user_fetch_failures.get("u") == 1
        found, _, _ = s.check_for_match([{"title": "Track One"}], "flac", ["d2"], "u", "Album")
        assert found is True
        assert "u" not in s.user_fetch_failures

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

    def test_list_shape_read_off_the_response_not_the_version(self, s, mock_slskd):
        # A self-built slskd reports the placeholder 0.0.1.65534-local, which
        # parses as "older than 0.22.2", while serving the current list-wrapped
        # shape. Trusting the version raised AttributeError in slim_directory
        # for every browse (2026-09-27, slskd perf3), and a worker crash un-wants
        # the album.
        s.slskd_version_supported = None
        mock_slskd.application.version.return_value = "0.0.1.65534-local"
        s.minimum_match_ratio = 0.5
        s.allowed_filetypes = ["flac"]
        mock_slskd.users.directory.return_value = [{"files": [{"filename": "Track One.flac"}]}]
        found, _, _ = s.check_for_match(
            [{"title": "Track One"}], "flac", ["d"], "u", "Album"
        )
        assert s.slskd_version_supported is False
        assert found is True


# --------------------------------------------------------------------------- #
# The slskd version probe inside _fetch_directory
#
# is_slskd_version_supported() is a network call (GET /application/version) that
# decides whether the directory response is indexed with [0]. It used to be the
# first statement of _fetch_directory, ABOVE the retry loop, so a blip on that
# endpoint raised straight out of the function: none of folder_fetch_retries,
# failed_folders, user_fetch_failures or broken_user_threshold ever saw it, and
# the exception propagated up to the album worker as a failed grab (or, on the
# sequential search path, aborted the whole cycle).
# --------------------------------------------------------------------------- #
class TestVersionProbeInFetchDirectory:
    def test_probe_failure_is_accounted_not_raised(self, s, mock_slskd):
        # A dead version endpoint must be handled by the same accounting every
        # other transient fetch error in _fetch_directory goes through.
        s.slskd_version_supported = None
        s.folder_fetch_retries = 0
        s.broken_user_threshold = 2
        mock_slskd.application.version.side_effect = requests.exceptions.ConnectionError("reset")
        status, directory = s._fetch_directory("u", "d")
        assert (status, directory) == ("skip", None)
        assert ("u", "d") in s.failed_folders
        assert s.user_fetch_failures.get("u") == 1
        # The peer's own endpoint was never even reached.
        mock_slskd.users.directory.assert_not_called()

    def test_probe_transient_error_is_retried(self, s, mock_slskd):
        # The probe gets the same folder_fetch_retries back-off as the fetch it
        # precedes, so one blip no longer costs the album.
        s.slskd_version_supported = None
        s.folder_fetch_retries = 2
        s.broken_user_threshold = 1
        mock_slskd.application.version.side_effect = [
            requests.exceptions.ConnectionError("reset"),
            requests.exceptions.ReadTimeout("slow"),
            "0.23.0",
        ]
        mock_slskd.users.directory.return_value = [{"files": [{"filename": "Track One.flac"}]}]
        status, directory = s._fetch_directory("u", "d")
        assert status == "ok"
        assert mock_slskd.application.version.call_count == 3
        assert "u" not in s.broken_user
        assert ("u", "d") not in s.failed_folders

    def test_probe_http_error_is_not_charged_to_the_peer_as_a_500(self, s, mock_slskd):
        # The HTTPError handler in _fetch_directory is specifically about slskd's
        # 500 on an unparseable PEER path. A 5xx from /application/version says
        # nothing about this peer, so it must take the transient path (which
        # tallies user_fetch_failures) rather than the peer-500 path (which does
        # not tally, and negative-caches on the first try with no retry).
        s.slskd_version_supported = None
        s.folder_fetch_retries = 0
        s.broken_user_threshold = 2
        resp = requests.Response()
        resp.status_code = 503
        mock_slskd.application.version.side_effect = requests.exceptions.HTTPError(response=resp)
        status, _ = s._fetch_directory("u", "d")
        assert status == "skip"
        assert s.user_fetch_failures.get("u") == 1

    def test_probe_failure_does_not_memoize_a_wrong_answer(self, s, mock_slskd):
        # A failed probe must leave the memo unset so the next fetch re-asks.
        # Memoizing False here would make every directory response for the rest
        # of the process parse with the wrong shape, silently matching nothing.
        s.slskd_version_supported = None
        s.folder_fetch_retries = 0
        mock_slskd.application.version.side_effect = requests.exceptions.ConnectionError("reset")
        s._fetch_directory("u", "d")
        assert s.slskd_version_supported is None


# --------------------------------------------------------------------------- #
# Folder-cache TTL on read (Phase 4.5)
# --------------------------------------------------------------------------- #
class TestFolderCacheTTL:
    def _payload(self):
        return {"name": "d", "files": [{"filename": "Track One.flac"}]}

    def test_fetch_stamps_cached_at(self, s, mock_slskd, monkeypatch):
        s.slskd_version_supported = True
        monkeypatch.setattr(s.time, "time", lambda: 1000.0)
        mock_slskd.users.directory.return_value = [self._payload()]
        status, directory = s._fetch_directory("u", "d")
        assert status == "ok"
        assert directory["cached_at"] == 1000.0
        assert s.folder_cache["u"]["d"]["cached_at"] == 1000.0

    def test_fetch_marks_folder_cache_dirty(self, s, mock_slskd):
        # The periodic maintenance flush only writes the (potentially huge) cache
        # to disk when something changed; a fetched listing is such a change.
        s.slskd_version_supported = True
        s.folder_cache_dirty = False
        mock_slskd.users.directory.return_value = [self._payload()]
        status, _ = s._fetch_directory("u", "d")
        assert status == "ok"
        assert s.folder_cache_dirty is True

    def test_cache_entry_expired_helper(self, s, monkeypatch):
        s.folder_cache_ttl_hours = 24
        monkeypatch.setattr(s.time, "time", lambda: 1_000_000.0)
        assert s._cache_entry_expired({"cached_at": 1_000_000.0 - 25 * 3600}) is True
        assert s._cache_entry_expired({"cached_at": 1_000_000.0 - 1 * 3600}) is False
        # Undated entries are kept (not expired) by the read-time check.
        assert s._cache_entry_expired({"files": []}) is False
        # ttl <= 0 disables expiry.
        s.folder_cache_ttl_hours = 0
        assert s._cache_entry_expired({"cached_at": 0}) is False

    def test_fresh_cache_hit_served_without_fetch(self, s, mock_slskd):
        s.folder_cache_ttl_hours = 24
        s.folder_cache = {"u": {"d": {"name": "d", "files": [], "cached_at": __import__("time").time()}}}
        status, directory = s.get_or_fetch_directory("u", "d")
        assert status == "cached"
        mock_slskd.users.directory.assert_not_called()

    def test_expired_cache_hit_refetched(self, s, mock_slskd, monkeypatch):
        s.slskd_version_supported = True
        s.folder_cache_ttl_hours = 24
        now = 2_000_000.0
        monkeypatch.setattr(s.time, "time", lambda: now)
        # Stale entry older than 24h.
        s.folder_cache = {"u": {"d": {"name": "d", "files": [], "cached_at": now - 25 * 3600}}}
        mock_slskd.users.directory.return_value = [self._payload()]
        status, directory = s.get_or_fetch_directory("u", "d")
        # Re-fetched (status "ok", not "cached") and re-stamped fresh.
        assert status == "ok"
        assert mock_slskd.users.directory.call_count == 1
        assert s.folder_cache["u"]["d"]["cached_at"] == now

    def test_expired_only_folder_removes_empty_user(self, s, mock_slskd, monkeypatch):
        s.slskd_version_supported = True
        s.folder_cache_ttl_hours = 24
        now = 3_000_000.0
        monkeypatch.setattr(s.time, "time", lambda: now)
        s.folder_cache = {"u": {"d": {"name": "d", "files": [], "cached_at": now - 99 * 3600}}}
        mock_slskd.users.directory.return_value = [self._payload()]
        s.get_or_fetch_directory("u", "d")
        # The user dict wasn't left dangling empty between drop and re-fetch insert.
        assert s.folder_cache["u"]["d"]["cached_at"] == now

    def test_ttl_zero_keeps_stale_cache_hit(self, s, mock_slskd, monkeypatch):
        s.folder_cache_ttl_hours = 0
        now = 4_000_000.0
        monkeypatch.setattr(s.time, "time", lambda: now)
        s.folder_cache = {"u": {"d": {"name": "d", "files": [], "cached_at": now - 9999 * 3600}}}
        status, directory = s.get_or_fetch_directory("u", "d")
        assert status == "cached"
        mock_slskd.users.directory.assert_not_called()

    def test_undated_cache_hit_kept(self, s, mock_slskd):
        s.folder_cache_ttl_hours = 24
        s.folder_cache = {"u": {"d": {"name": "d", "files": []}}}  # no cached_at
        status, directory = s.get_or_fetch_directory("u", "d")
        assert status == "cached"
        mock_slskd.users.directory.assert_not_called()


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
        mock_slskd.transfers.cancel_download.assert_called_once_with(username="u", id="unwanted", remove=True)

    def test_keep_filenames_exempt_from_cancel_sweep(self, s, mock_slskd):
        # Regression: a single-file requeue shares its directory with the album's
        # OTHER tracked transfers; without keep_filenames the unrequested-file
        # sweep cancelled-and-removed every sibling on each retry, killing the
        # rest of the album.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = {
            "directories": [{
                "directory": "dir",
                "files": [
                    {"filename": "dir\\track1.flac", "id": "t1", "size": 100},   # requeued
                    {"filename": "dir\\track2.flac", "id": "t2", "size": 100},   # sibling, in flight
                    {"filename": "dir\\cover.jpg", "id": "junk", "size": 5},     # genuinely unrequested
                ],
            }]
        }
        files = [{"filename": "dir\\track1.flac", "size": 100}]
        result = s.slskd_do_enqueue(
            "u", files, "dir",
            keep_filenames={"dir\\track1.flac", "dir\\track2.flac"},
        )
        assert [f["id"] for f in result] == ["t1"]
        # Only the junk file is cancelled — never the tracked sibling.
        mock_slskd.transfers.cancel_download.assert_called_once_with(username="u", id="junk", remove=True)

    def test_timeout_when_files_never_appear(self, s, mock_slskd):
        # Nothing ever registers, so the stall budget runs out and the enqueue is
        # reported failed.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = {"directories": []}
        result = s.slskd_do_enqueue("u", [{"filename": "dir\\f.flac", "size": 1}], "dir")
        assert result is None

    def _dir(self, *ids):
        return {"directories": [{
            "directory": "dir",
            "files": [{"filename": f"dir\\t{i}.flac", "id": f"id{i}", "size": 100}
                      for i in ids],
        }]}

    def _request(self, *ids):
        return [{"filename": f"dir\\t{i}.flac", "size": 100} for i in ids]

    def test_waits_for_the_whole_requested_set(self, s, mock_slskd):
        # Regression: the poll used to break on the FIRST requested file to appear
        # and track only what that snapshot held, silently dropping the rest. The
        # truncated set then became "the album" — every tracked file arrived, the
        # completeness check passed, and it reached beets short of the release.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.side_effect = [
            self._dir(1),          # slskd has registered one of the three so far
            self._dir(1, 2),
            self._dir(1, 2, 3),
        ]
        result = s.slskd_do_enqueue("u", self._request(1, 2, 3), "dir")
        assert [f["id"] for f in result] == ["id1", "id2", "id3"]
        mock_slskd.transfers.cancel_download.assert_not_called()

    def test_empty_request_is_not_a_successful_enqueue(self, s, mock_slskd):
        # download_filter can keep none of a candidate folder's files (its uniform
        # filetype isn't the one being tried). "Whole requested set registered" is
        # trivially true for an empty set, which would otherwise break out of the
        # poll before slskd listed anything and dereference a missing directory.
        mock_slskd.transfers.enqueue.return_value = True
        assert s.slskd_do_enqueue("u", [], "dir") is None
        mock_slskd.transfers.enqueue.assert_not_called()

    def test_partial_registration_abandons_and_cancels(self, s, mock_slskd):
        # Registration stalls with 1 of 3 registered: the grab is abandoned whole
        # rather than tracked short, and the stalled transfer is cancelled so it
        # can't keep filling the source folder for an album this peer isn't
        # supplying any more.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = self._dir(1)
        result = s.slskd_do_enqueue("u", self._request(1, 2, 3), "dir")
        assert result is None
        mock_slskd.transfers.cancel_download.assert_called_once_with(
            username="u", id="id1", remove=True)

    def test_abandoned_grab_spares_keep_filenames(self, s, mock_slskd):
        # Abandoning must not cancel another album's in-flight transfers sharing
        # the folder — the same exemption the success-path sweep honours.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.return_value = self._dir(1, 9)
        result = s.slskd_do_enqueue(
            "u", self._request(1, 2, 3), "dir", keep_filenames={"dir\\t9.flac"})
        assert result is None
        mock_slskd.transfers.cancel_download.assert_called_once_with(
            username="u", id="id1", remove=True)

    def test_progress_resets_the_stall_budget(self, s, mock_slskd):
        # A large or slow-but-progressing registration must not be abandoned: the
        # budget bounds a STALLED enqueue, not a legitimately long one. Each poll
        # here registers one more file after a run of idle polls that on their own
        # would exhaust the budget.
        mock_slskd.transfers.enqueue.return_value = True
        idle = [self._dir(1)] * s.ENQUEUE_STALL_POLLS
        mock_slskd.transfers.get_downloads.side_effect = (
            [self._dir(1)] + idle + [self._dir(1, 2)] + idle + [self._dir(1, 2, 3)]
        )
        result = s.slskd_do_enqueue("u", self._request(1, 2, 3), "dir")
        assert [f["id"] for f in result] == ["id1", "id2", "id3"]

    def test_flapping_registration_still_terminates(self, s, mock_slskd):
        # Regression: `registered` is recomputed from a live slskd snapshot each
        # poll and can SHRINK — a concurrent grab of the same peer folder
        # cancel-and-removes rows from it. Treating "more than the previous poll" as
        # progress let a set flapping between two sizes reset the stall budget
        # forever, so the call never returned: it pinned an admit-pool worker and,
        # through admit_pool.shutdown(wait=True), blocked shutdown permanently. Only
        # a new HIGH-WATER mark may reset the budget.
        mock_slskd.transfers.enqueue.return_value = True
        polls = itertools.count()
        # The flap can't run forever or a regression would hang the suite instead of
        # failing it, so it gives up and registers everything after RELIEF polls —
        # far more than the stall budget allows. A loop that terminates correctly
        # never gets there; one that resets its budget on the flap does, and returns
        # a tracked album instead of None.
        relief = s.ENQUEUE_STALL_POLLS * 10

        def flap(username=None):
            n = next(polls)
            if n >= relief:
                return self._dir(1, 2, 3)
            return self._dir(1) if n % 2 == 0 else self._dir()
        mock_slskd.transfers.get_downloads.side_effect = flap
        assert s.slskd_do_enqueue("u", self._request(1, 2, 3), "dir") is None
        assert next(polls) < relief

    def test_unreadable_slskd_cancels_what_had_registered(self, s, mock_slskd):
        # Giving up because slskd went unreadable leaves the files that DID register
        # every bit as untracked as a stalled registration does, and they keep
        # downloading into a folder no album owns. Both exits must walk them back.
        mock_slskd.transfers.enqueue.return_value = True
        mock_slskd.transfers.get_downloads.side_effect = (
            [self._dir(1)] + [RuntimeError("slskd down")] * (s.ENQUEUE_STALL_POLLS + 2)
        )
        assert s.slskd_do_enqueue("u", self._request(1, 2, 3), "dir") is None
        mock_slskd.transfers.cancel_download.assert_called_once_with(
            username="u", id="id1", remove=True)


# --------------------------------------------------------------------------- #
# reconcile_in_flight — slskd re-enqueues queued downloads under NEW ids
# --------------------------------------------------------------------------- #
class TestPollAdoptsReenqueuedIds:
    """The same slskd re-enqueue, but under a RUNNING Soularr: the per-poll
    status read looked files up by id too, so after vanished_transfer_polls the
    album was failed with its peer BLOCKED, and the cancels went to the stale
    ids -- orphaning the copies that were downloading perfectly well."""

    @staticmethod
    def _index(*records, username="u"):
        return __import__("soularr").index_all_downloads([{
            "username": username,
            "directories": [{"directory": "d", "files": list(records)}]}])

    @staticmethod
    def _rec(file_id, state="Queued, Remotely", requested="2026-09-18T19:14:54"):
        return {"id": file_id, "filename": "d\a.flac", "state": state,
                "requestedAt": requested}

    @staticmethod
    def _file(file_id="old-a", **extra):
        return {"username": "u", "id": file_id, "filename": "d\a.flac",
                "file_dir": "d", **extra}

    def test_the_index_carries_a_by_name_view(self, s):
        index = self._index(self._rec("new-a"))
        assert index[("u", "new-a")]["id"] == "new-a"
        assert [r["id"] for r in index.by_name[("u", "d\a.flac")]] == ["new-a"]

    def test_the_polls_bulk_read_carries_it(self, s, mock_slskd):
        # The monitor's index comes from here; without by_name it never adopts.
        mock_slskd.transfers.get_all_downloads.return_value = [{
            "username": "u", "directories": [{"directory": "d",
                                              "files": [self._rec("new-a")]}]}]
        index = s.fetch_downloads_index()
        assert ("u", "d\a.flac") in index.by_name

    def test_a_vanished_id_adopts_the_reenqueued_copy(self, s, mock_slskd):
        f = self._file()
        assert s.slskd_download_status([f], index=self._index(self._rec("new-a"))) is True
        assert f["id"] == "new-a"
        assert f["status"]["state"] == "Queued, Remotely"
        assert "status_missing" not in f
        mock_slskd.transfers.get_download.assert_not_called()

    def test_a_cancelled_old_id_gives_way_to_a_live_copy(self, s, mock_slskd):
        # Keeping the cancelled record sends handle_failed_file to requeue a
        # THIRD copy while the live one downloads untracked.
        f = self._file()
        index = self._index(self._rec("old-a", state="Completed, Cancelled",
                                      requested="2026-09-18T18:00:00"),
                            self._rec("new-a"))
        s.slskd_download_status([f], index=index)
        assert f["id"] == "new-a"

    def test_a_pending_retry_is_dropped_on_adoption(self, s, mock_slskd):
        # The requeue it was waiting to perform is exactly the duplicate.
        f = self._file(retry_after=9e18, retry=2)
        s.slskd_download_status([f], index=self._index(self._rec("new-a")))
        assert "retry_after" not in f
        assert f["retry"] == 2          # attempts already spent stay spent

    def test_a_healthy_id_is_never_swapped(self, s, mock_slskd):
        f = self._file()
        index = self._index(self._rec("old-a", state="InProgress",
                                      requested="2026-09-18T18:00:00"),
                            self._rec("new-a"))
        s.slskd_download_status([f], index=index)
        assert f["id"] == "old-a"

    def test_a_plain_dict_index_behaves_as_before(self, s, mock_slskd):
        # Callers that build their own {(user, id): rec} map (and older tests)
        # have no by_name view; the absent id falls through to the per-file GET.
        mock_slskd.transfers.get_download.return_value = {"state": "InProgress"}
        f = self._file()
        s.slskd_download_status([f], index={("u", "other"): self._rec("other")})
        assert f["id"] == "old-a"
        mock_slskd.transfers.get_download.assert_called_once()

    def test_no_copy_still_reads_as_missing(self, s, mock_slskd):
        # The control: a transfer genuinely gone keeps the 404 classification.
        import requests
        resp = requests.Response()
        resp.status_code = 404
        mock_slskd.transfers.get_download.side_effect = requests.HTTPError(response=resp)
        f = self._file()
        s.slskd_download_status([f], index=self._index(self._rec("x"), username="v"))
        assert f.get("status_missing") is True


class TestCancelledAwaitsReenqueue:
    """Measured live: slskd shuts down by ending its transfers -- one restart
    moved every queued download to "Completed, Cancelled" (18 of 18), another
    ended queued AND in-progress ones "Completed, Errored" with the exception
    "Application shut down" (5 of 5 + 1 of 1) -- then re-enqueues each under a
    new id ~25s after it is back. Between the two the copy does not exist yet,
    so there is nothing to adopt, and an album whose files had ALL ended was
    failed on the spot, its peer blocklisted, one second before slskd
    re-enqueued the lot with nothing left to track them. Such records are held
    as unreadable for a grace period first."""

    @staticmethod
    def _index(*records):
        return __import__("soularr").index_all_downloads([{
            "username": "u", "directories": [{"directory": "d", "files": list(records)}]}])

    @staticmethod
    def _rec(file_id, state):
        return {"id": file_id, "filename": "d\a.flac", "state": state,
                "requestedAt": "2026-09-18T19:52:48"}

    @staticmethod
    def _file():
        return {"username": "u", "id": "old-a", "filename": "d\a.flac", "file_dir": "d"}

    @pytest.fixture
    def clock(self, s, monkeypatch):
        now = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: now["t"])
        return now

    def test_a_fresh_cancel_is_held_as_unreadable(self, s, mock_slskd, clock):
        f = self._file()
        index = self._index(self._rec("old-a", "Completed, Cancelled"))
        assert s.slskd_download_status([f], index=index) is False
        assert f["status"] is None
        assert "status_missing" not in f      # transient: defer, never fail

    def test_the_copy_is_adopted_when_it_appears(self, s, mock_slskd, clock):
        f = self._file()
        s.slskd_download_status([f], index=self._index(
            self._rec("old-a", "Completed, Cancelled")))
        clock["t"] += 20
        assert s.slskd_download_status([f], index=self._index(
            self._rec("old-a", "Completed, Cancelled"),
            self._rec("new-a", "Queued, Remotely"))) is True
        assert f["id"] == "new-a"
        assert "cancelled_seen_at" not in f

    def test_after_the_grace_it_is_handled_as_a_failure(self, s, mock_slskd, clock):
        f = self._file()
        index = self._index(self._rec("old-a", "Completed, Cancelled"))
        s.slskd_download_status([f], index=index)
        clock["t"] += s.REENQUEUE_GRACE_SECONDS
        assert s.slskd_download_status([f], index=index) is True
        assert f["status"]["state"] == "Completed, Cancelled"

    def test_a_shutdown_error_is_held_too(self, s, mock_slskd, clock):
        f = self._file()
        rec = dict(self._rec("old-a", "Completed, Errored"),
                   exception="Application shut down")
        assert s.slskd_download_status([f], index=self._index(rec)) is False
        assert f["status"] is None

    @pytest.mark.parametrize("exception", [
        "Download reported as failed by remote client",
        "Transfer failed: Read error: Remote connection closed",
        None])
    def test_a_peer_error_gets_no_grace(self, s, mock_slskd, clock, exception):
        # The control: real peer failures, verbatim from slskd, are handled now.
        f = self._file()
        rec = dict(self._rec("old-a", "Completed, Errored"), exception=exception)
        assert s.slskd_download_status([f], index=self._index(rec)) is True
        assert f["status"]["state"] == "Completed, Errored"


class TestReconcileAdoptsReenqueuedIds:
    """Measured on test-environment 2026-09-18: when slskd restarts it re-enqueues
    its queued downloads, and each comes back under a NEW transfer id ("Successfully
    locally enqueued ... (id: <new>)"). Matching the journal by (username, id)
    alone read every such file as vanished, so the album was dropped -- and since
    only id-matched survivors are cancelled, the re-enqueued copies kept
    downloading with nothing tracking them, and the album was searched and
    downloaded all over again."""

    @staticmethod
    def _rec(file_id, name, state="Queued, Remotely", requested="2026-09-18T19:14:54"):
        return {"id": file_id, "filename": f"d\\{name}.flac", "state": state,
                "requestedAt": requested}

    @staticmethod
    def _live(username, *records):
        return [{"username": username,
                 "directories": [{"directory": "d", "files": list(records)}]}]

    @staticmethod
    def _album(*specs):
        return {"title": "T", "artist": "A", "files": [
            {"username": "u", "id": file_id, "file_dir": "d",
             "filename": f"d\\{name}.flac", "status": {"state": "Queued, Remotely"}}
            for file_id, name in specs]}

    def test_a_reenqueued_file_is_adopted_not_dropped(self, s, mock_slskd, monkeypatch):
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files, **k: cancelled.append(files))
        mock_slskd.transfers.get_all_downloads.return_value = self._live(
            "u", self._rec("new-a", "a"), self._rec("b", "b"))
        loaded = {1: self._album(("old-a", "a"), ("b", "b"))}
        result = s.reconcile_in_flight(loaded)
        assert 1 in result
        assert [f["id"] for f in result[1]["files"]] == ["new-a", "b"]
        assert cancelled == []

    def test_a_live_copy_beats_a_cancelled_record_under_the_old_id(
            self, s, mock_slskd, monkeypatch):
        # Keeping the cancelled old id would send the monitor to retry it --
        # enqueueing a THIRD copy while the live one downloads untracked.
        monkeypatch.setattr(s, "cancel_and_delete", lambda files, **k: None)
        mock_slskd.transfers.get_all_downloads.return_value = self._live(
            "u", self._rec("old-a", "a", state="Completed, Cancelled",
                           requested="2026-09-18T18:12:23"),
            self._rec("new-a", "a"))
        result = s.reconcile_in_flight({1: self._album(("old-a", "a"))})
        assert result[1]["files"][0]["id"] == "new-a"

    def test_the_newest_live_copy_wins(self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(s, "cancel_and_delete", lambda files, **k: None)
        mock_slskd.transfers.get_all_downloads.return_value = self._live(
            "u", self._rec("mid-a", "a", requested="2026-09-18T19:00:00"),
            self._rec("new-a", "a", requested="2026-09-18T19:14:54"))
        result = s.reconcile_in_flight({1: self._album(("old-a", "a"))})
        assert result[1]["files"][0]["id"] == "new-a"

    def test_a_dropped_album_cancels_its_reenqueued_copies_too(
            self, s, mock_slskd, monkeypatch):
        # "b" is truly gone, so the album cannot complete; its re-enqueued "a"
        # must still be cancelled, or it downloads for nobody.
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files, **k: cancelled.append(files))
        mock_slskd.transfers.get_all_downloads.return_value = self._live(
            "u", self._rec("new-a", "a"))
        result = s.reconcile_in_flight({1: self._album(("old-a", "a"), ("b", "b"))})
        assert 1 not in result
        assert [f["id"] for f in cancelled[0]] == ["new-a"]

    def test_another_users_file_of_the_same_name_is_not_adopted(
            self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(s, "cancel_and_delete", lambda files, **k: None)
        mock_slskd.transfers.get_all_downloads.return_value = self._live(
            "someone-else", self._rec("x", "a"))
        assert s.reconcile_in_flight({1: self._album(("old-a", "a"))}) == {}


# --------------------------------------------------------------------------- #
# reconcile_in_flight — Phase 2 slskd-reconciled resume
# --------------------------------------------------------------------------- #
class TestReconcileInFlight:
    def _live(self, *files):
        """Build a get_all_downloads() payload from (username, file_id) pairs."""
        by_user = {}
        for username, file_id in files:
            by_user.setdefault(username, []).append({"id": file_id, "state": "InProgress"})
        return [
            {"username": username, "directories": [{"directory": "d", "files": fs}]}
            for username, fs in by_user.items()
        ]

    def _album(self, file_specs, **extra):
        # file_specs: list of (username, id, status_state-or-None)
        files = []
        for username, file_id, state in file_specs:
            f = {"username": username, "id": file_id, "file_dir": "d",
                 "filename": f"d\\{file_id}.flac"}
            if state is not None:
                f["status"] = {"state": state}
            files.append(f)
        return {"files": files, "title": "T", "artist": "A", **extra}

    def test_empty_returns_empty_without_query(self, s, mock_slskd):
        assert s.reconcile_in_flight({}) == {}
        mock_slskd.transfers.get_all_downloads.assert_not_called()

    def test_album_with_all_files_present_is_kept(self, s, mock_slskd):
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"), ("u", "b"))
        loaded = {1: self._album([("u", "a", "InProgress"), ("u", "b", "InProgress")])}
        result = s.reconcile_in_flight(loaded)
        assert 1 in result

    def test_album_with_missing_unfinished_file_dropped_and_survivors_cancelled(self, s, mock_slskd, monkeypatch):
        # File "a" still in slskd, file "b" gone and not finished -> album dropped,
        # and the surviving file "a" is cancelled so it doesn't linger.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"))
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        loaded = {1: self._album([("u", "a", "InProgress"), ("u", "b", "InProgress")])}
        result = s.reconcile_in_flight(loaded)
        assert 1 not in result
        assert len(cancelled) == 1
        assert [f["id"] for f in cancelled[0]] == ["a"]  # only the survivor

    def test_completed_succeeded_file_absent_does_not_drop(self, s, mock_slskd):
        # File "a" still present; file "b" gone but already a success (on disk) ->
        # not counted as a vanished-unfinished file, so the album is kept.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"))
        loaded = {1: self._album([
            ("u", "a", "InProgress"),
            ("u", "b", "Completed, Succeeded"),
        ])}
        result = s.reconcile_in_flight(loaded)
        assert 1 in result

    def test_album_with_no_present_files_dropped(self, s, mock_slskd, monkeypatch):
        # Nothing of the album remains in slskd -> dropped, nothing to cancel.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("other", "z"))
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        loaded = {1: self._album([("u", "a", "InProgress")])}
        result = s.reconcile_in_flight(loaded)
        assert 1 not in result
        assert cancelled == []  # no survivors to cancel

    def test_query_failure_trusts_loaded_unchanged(self, s, mock_slskd):
        mock_slskd.transfers.get_all_downloads.side_effect = Exception("slskd down")
        loaded = {1: self._album([("u", "a", "InProgress")])}
        result = s.reconcile_in_flight(loaded)
        # Conservative: never lose in-flight state over a transient query failure.
        assert result == loaded

    def test_mixed_albums_kept_and_dropped(self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"), ("u", "b"))
        loaded = {
            1: self._album([("u", "a", "InProgress")]),          # present -> kept
            2: self._album([("u", "gone", "InProgress")]),       # missing -> dropped
            3: self._album([("u", "b", "InProgress")]),          # present -> kept
        }
        result = s.reconcile_in_flight(loaded)
        assert set(result.keys()) == {1, 3}

    def test_all_files_succeeded_but_cleaned_up_is_kept_for_import(self, s, mock_slskd, monkeypatch):
        # Every file finished before the crash and slskd has since cleaned up the
        # transfers, so NONE are present in slskd — but they are on disk. The album
        # must be KEPT so the monitor sees the preserved success and imports it,
        # rather than being dropped and needlessly re-downloaded.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("other", "z"))
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        loaded = {1: self._album([
            ("u", "a", "Completed, Succeeded"),
            ("u", "b", "Completed, Succeeded"),
        ])}
        result = s.reconcile_in_flight(loaded)
        assert 1 in result
        assert cancelled == []  # kept albums are never cancelled

    def test_album_with_no_files_is_dropped(self, s, mock_slskd, monkeypatch):
        # A degenerate journal entry with an empty files list can never complete or
        # be monitored; drop it (it stays wanted). Nothing to cancel.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"))
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        loaded = {1: {"files": [], "title": "T", "artist": "A"}}
        result = s.reconcile_in_flight(loaded)
        assert 1 not in result
        assert cancelled == []

    def test_present_and_absent_succeeded_mix_is_kept(self, s, mock_slskd):
        # One file still downloading in slskd, one already finished and cleaned up.
        # Nothing unfinished vanished -> keep.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"))
        loaded = {1: self._album([
            ("u", "a", "InProgress"),
            ("u", "b", "Completed, Succeeded"),
        ])}
        result = s.reconcile_in_flight(loaded)
        assert 1 in result

    def test_int_keys_and_extra_window_fields_preserved(self, s, mock_slskd):
        # Resume output must stay keyed by int album ids and preserve the Phase 1
        # windowed extras (reserved_users, album, admit_retries) untouched, since
        # run_grab_cycle re-seeds the window and re-monitors from this dict.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("u", "a"))
        entry = self._album(
            [("u", "a", "InProgress")],
            reserved_users=["u"],
            album={"id": 7, "title": "T"},
            admit_retries=2,
        )
        result = s.reconcile_in_flight({7: entry})
        assert list(result.keys()) == [7]
        assert all(isinstance(k, int) for k in result)
        assert result[7] is entry  # same object, extras intact

    def test_importing_album_kept_even_when_transfers_gone(self, s, mock_slskd, monkeypatch):
        # Phase 4.8: an album whose import was interrupted (marked "importing") has
        # completed transfers that may already be gone from slskd. It must survive
        # reconcile so recover_pending_imports can re-drive it — not be dropped as
        # "vanished" — and nothing must be cancelled.
        mock_slskd.transfers.get_all_downloads.return_value = self._live(("other", "z"))
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        entry = self._album([("u", "a", "Completed, Succeeded")], import_state="importing")
        result = s.reconcile_in_flight({1: entry})
        assert 1 in result          # kept despite its transfer being absent
        assert cancelled == []       # nothing cancelled
