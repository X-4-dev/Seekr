"""Tests for download-state classification and the monitor loop."""
import time

import pytest
import requests


def _file(state=None, speed=0, transferred=0, last_bytes=None, **extra):
    """
    last_bytes seeds the previous-poll byte baseline (stamped 5s in the past)
    so delta-based stall detection has something to compare against.
    """
    status = None
    if state is not None:
        status = {"state": state, "averageSpeed": speed, "bytesTransferred": transferred}
    f = {"status": status, "filename": extra.get("filename", "f"), **extra}
    if last_bytes is not None:
        f["last_bytes"] = last_bytes
        f["last_bytes_time"] = time.time() - 5
    return f


# --------------------------------------------------------------------------- #
# classify_album_state
# --------------------------------------------------------------------------- #
class TestClassifyAlbumState:
    def test_not_started(self, s):
        entry = {"files": [_file("Queued, Remotely")], "title": "T", "artist": "A"}
        assert s.classify_album_state(entry) == "not_started"

    def test_downloading_when_progress(self, s):
        s.stalled_speed_threshold = 100
        # 10000 bytes transferred since the 5s-ago baseline -> ~2000 B/s.
        entry = {"files": [_file("InProgress", transferred=10000, last_bytes=0)],
                 "title": "T", "artist": "A"}
        assert s.classify_album_state(entry) == "downloading"
        assert entry["stall_polls"] == 0

    def test_first_sighting_records_baseline_only(self, s):
        # No previous byte baseline -> can't judge progress yet. The stall
        # counter must not move in either direction, and the baseline must be
        # recorded for the next poll.
        s.stalled_speed_threshold = 100
        file = _file("InProgress", transferred=10)
        entry = {"files": [file], "title": "T", "artist": "A", "stall_polls": 1}
        assert s.classify_album_state(entry) == "downloading"
        assert entry["stall_polls"] == 1
        assert file["last_bytes"] == 10
        assert "last_bytes_time" in file

    def test_lifetime_average_speed_ignored(self, s):
        # Regression: a download that started fast and then froze keeps a high
        # averageSpeed (lifetime average) forever. Stall detection must use the
        # bytesTransferred delta, not averageSpeed, or such downloads are never
        # flagged.
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 2
        entry = {"files": [_file("InProgress", speed=999999, transferred=5, last_bytes=5)],
                 "title": "T", "artist": "A", "stall_polls": 1}
        assert s.classify_album_state(entry) == "stalled"

    def test_completed_files_not_stalled(self, s):
        entry = {"files": [_file("Completed, Succeeded", transferred=10)],
                 "title": "T", "artist": "A"}
        # Started (bytes transferred) but no InProgress files -> downloading
        assert s.classify_album_state(entry) == "downloading"

    @pytest.mark.parametrize("state", [
        "Completed, Rejected",
        "Completed, Cancelled",
        "Completed, Errored",
        "Completed, TimedOut",
        "Completed, Aborted",
    ])
    def test_terminal_failure_with_zero_bytes_not_deferred(self, s, state):
        # Regression: a peer rejection (and other terminal failures) transfer 0
        # bytes and aren't InProgress. They must NOT be classified "not_started",
        # or the monitor loop defers them forever and never runs the problem
        # handlers (so a repeatedly-rejecting user is never blocked).
        entry = {"files": [_file(state, speed=0, transferred=0)],
                 "title": "T", "artist": "A"}
        assert s.classify_album_state(entry) != "not_started"

    def test_genuinely_queued_zero_bytes_still_deferred(self, s):
        # The not_started deferral must still apply to truly-queued downloads.
        for state in ("Queued, Remotely", "Queued, Locally", "Requested", "Initializing"):
            entry = {"files": [_file(state, speed=0, transferred=0)],
                     "title": "T", "artist": "A"}
            assert s.classify_album_state(entry) == "not_started"

    def test_stall_counter_increments(self, s):
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 3
        # Baseline equals current bytes -> zero delta -> no progress.
        entry = {"files": [_file("InProgress", transferred=5, last_bytes=5)],
                 "title": "T", "artist": "A"}
        assert s.classify_album_state(entry) == "downloading"
        assert entry["stall_polls"] == 1
        assert s.classify_album_state(entry) == "downloading"
        assert entry["stall_polls"] == 2

    def test_stalled_after_threshold(self, s):
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 2
        entry = {"files": [_file("InProgress", transferred=5, last_bytes=5)],
                 "title": "T", "artist": "A", "stall_polls": 1}
        assert s.classify_album_state(entry) == "stalled"

    def test_progress_resets_stall_counter(self, s):
        s.stalled_speed_threshold = 100
        entry = {"files": [_file("InProgress", transferred=10000, last_bytes=0)],
                 "title": "T", "artist": "A", "stall_polls": 5}
        s.classify_album_state(entry)
        assert entry["stall_polls"] == 0


# --------------------------------------------------------------------------- #
# monitor_downloads
# --------------------------------------------------------------------------- #
class TestMonitorDownloads:
    def test_completed_album_imported_and_removed(self, s, mock_slskd, monkeypatch):
        # One album, all files done -> import thread launched, removed from grab_list.
        imported = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda data, failed, **_: imported.append(data["album_id"]))
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f",
                       "status": {"state": "Completed, Succeeded",
                                  "bytesTransferred": 10, "averageSpeed": 0}}],
        }}
        # status fetch returns completed
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        failed = []
        s.monitor_downloads(grab_list, failed)
        assert imported == [1]
        assert 1 not in grab_list

    def test_stalled_album_deleted(self, s, mock_slskd, monkeypatch):
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 1
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        grab_list = {1: {
            "title": "T", "artist": "A", "stall_polls": 1,
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "InProgress",
                                  "bytesTransferred": 5, "averageSpeed": 0}}],
        }}
        mock_slskd.transfers.get_download.return_value = {
            "state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}
        failed = []
        s.monitor_downloads(grab_list, failed)
        assert cancelled
        assert len(failed) == 1
        assert 1 not in grab_list

    def test_stall_threshold_crossing_cancels_album(self, s, mock_slskd, monkeypatch):
        # Regression: classify_album_state used to be called a second time in
        # the loop's exit check, double-incrementing stall_polls (halving the
        # configured stall window). Worse, when the threshold was crossed in
        # that exit check the loop just ended — the album was persisted as
        # "deferred" instead of being cancelled and recorded as failed.
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 2
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d",
                       "last_bytes": 5, "last_bytes_time": time.time() - 5,
                       "status": {"state": "InProgress",
                                  "bytesTransferred": 5, "averageSpeed": 0}}],
        }}
        mock_slskd.transfers.get_download.return_value = {
            "state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # Needs the full 2 stall polls (2 loop cycles), then cancels + fails.
        assert cancelled
        assert len(failed) == 1
        assert 1 not in grab_list

    def test_not_started_album_deferred_and_persisted(self, s, mock_slskd, monkeypatch):
        saved = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: saved.append(dict(g)))
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f",
                       "status": {"state": "Queued, Remotely",
                                  "bytesTransferred": 0, "averageSpeed": 0}}],
        }}
        mock_slskd.transfers.get_download.return_value = {
            "state": "Queued, Remotely", "bytesTransferred": 0, "averageSpeed": 0}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # Album stays in grab_list (deferred) and is persisted.
        assert 1 in grab_list

    def test_rejected_download_blocks_user(self, s, mock_slskd, monkeypatch):
        s.max_user_rejections = 1
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_rejected_users", lambda p, u: None)
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        # Realistic rejection: 0 bytes transferred, not InProgress. This is the
        # end-to-end regression for the deferral bug — with the old
        # classify_album_state this album was treated as "not_started" and the
        # user was never blocked.
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "baduser", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "Completed, Rejected",
                                  "bytesTransferred": 0, "averageSpeed": 0}}],
        }}
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}
        failed = []
        s.monitor_downloads(grab_list, failed)
        assert "baduser" in s.ignored_users
        assert 1 not in grab_list

    def test_ban_is_persisted_with_a_decaying_timestamp(self, s, mock_slskd, monkeypatch):
        # The ban must be stamped with its start time, or it can never decay —
        # peers were previously written off permanently.
        s.max_user_rejections = 1
        s.rejection_ban_decay_hours = 720
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "baduser", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "Completed, Rejected",
                                  "bytesTransferred": 0, "averageSpeed": 0}}],
        }}
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}
        s.monitor_downloads(grab_list, [])
        bans = s.load_rejected_users(s.rejected_users_path, 720)
        assert "baduser" in bans
        # The stamp is a real start time (parsed, not just truthy), so the ban
        # decays from it rather than lasting forever.
        from datetime import datetime
        age = (datetime.now() - datetime.strptime(
            bans["baduser"], s.REJECTED_USER_TS_FORMAT)).total_seconds()
        assert 0 <= age < 60
        assert s.prune_expired_bans(bans, 720) == bans          # inside the window
        assert s.prune_expired_bans({"baduser": "2020-01-01T00:00:00"}, 720) == {}

    def _status_by_id(self, mapping):
        """Return a get_download side_effect that maps file id -> status dict."""
        def side_effect(username, file_id):
            st = mapping[file_id]
            return {"state": st[0], "bytesTransferred": st[1], "averageSpeed": st[2]}
        return side_effect

    def test_partial_cancelled_file_retried_not_truncated(self, s, mock_slskd, monkeypatch):
        # A single cancelled track must never be silently dropped and the album
        # imported short. It is retried like a timeout/error; if it can't recover,
        # the whole album is failed (returns to wanted) rather than imported
        # truncated. Advancing the clock so the 30s retry back-off always elapses.
        clock = {"t": 1000.0}

        def fake_time():
            clock["t"] += 100
            return clock["t"]

        monkeypatch.setattr(s.time, "time", fake_time)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        imported = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda data, failed, **_: imported.append(data["album_id"]))
        requeues = []
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, keep_filenames=None, album_id=None:
                            requeues.append(1) or [{"id": "newid"}])
        # File a succeeded; file b cancelled and stays cancelled after every
        # requeue -> retried to the limit, then the album is given up on.
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 10, 0),
            "b": ("Completed, Cancelled", 5, 0),
            "newid": ("Completed, Cancelled", 5, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Cancelled", "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # The cancelled file was retried, not dropped...
        assert len(requeues) >= 1
        # ...and never recovered, so the album failed as a unit — never imported short.
        assert imported == []
        assert len(failed) == 1
        assert 1 not in grab_list

    def test_all_cancelled_deletes_album(self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Aborted", 5, 0),
            "b": ("Completed, Cancelled", 5, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "Completed, Aborted", "bytesTransferred": 5, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Cancelled", "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        assert cancelled
        assert len(failed) == 1
        assert 1 not in grab_list

    def test_failed_album_records_download_block(self, s, mock_slskd, monkeypatch):
        # With the blocklist on, failing every file blocks just that peer for the
        # album (recorded + persisted) so it's skipped for that album next run.
        s.enable_download_blocklist = True
        s.download_blocklist = {}
        saved = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_download_blocklist", lambda p, b: saved.append(dict(b)))
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Aborted", 5, 0),
            "b": ("Completed, Cancelled", 5, 0),
        })
        grab_list = {7: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "peerX", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "Completed, Aborted", "bytesTransferred": 5, "averageSpeed": 0}},
                {"username": "peerX", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Cancelled", "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}
        s.monitor_downloads(grab_list, [])
        assert s.is_album_user_blocked(s.download_blocklist, 7, "peerX") is True
        assert saved  # block was persisted to disk

    def test_block_takes_threshold_failures(self, s, mock_slskd, monkeypatch):
        # With max_peer_download_failures = 2, one failed cycle records the failure
        # but does NOT yet block the peer; a second failure crosses the threshold.
        s.enable_download_blocklist = True
        s.max_peer_download_failures = 2
        s.download_blocklist = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_download_blocklist", lambda p, b: None)
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Aborted", 5, 0),
        })

        def _grab():
            return {7: {
                "title": "T", "artist": "A",
                "files": [{"username": "peerX", "id": "a", "filename": "fa", "file_dir": "d",
                           "status": {"state": "Completed, Aborted", "bytesTransferred": 5, "averageSpeed": 0}}],
            }}

        s.monitor_downloads(_grab(), [])
        assert s.download_blocklist["7|peerX"]["failures"] == 1
        assert s.is_album_user_blocked(s.download_blocklist, 7, "peerX", 2) is False  # 1 of 2
        s.monitor_downloads(_grab(), [])
        assert s.download_blocklist["7|peerX"]["failures"] == 2
        assert s.is_album_user_blocked(s.download_blocklist, 7, "peerX", 2) is True   # 2 of 2

    def test_no_block_recorded_when_disabled(self, s, mock_slskd, monkeypatch):
        s.enable_download_blocklist = False
        s.download_blocklist = {}
        saved = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_download_blocklist", lambda p, b: saved.append(1))
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Aborted", 5, 0),
        })
        grab_list = {7: {
            "title": "T", "artist": "A",
            "files": [{"username": "peerX", "id": "a", "filename": "fa", "file_dir": "d",
                       "status": {"state": "Completed, Aborted", "bytesTransferred": 5, "averageSpeed": 0}}],
        }}
        s.monitor_downloads(grab_list, [])
        assert s.download_blocklist == {}
        assert saved == []

    def test_errored_file_requeued_then_exhausted(self, s, mock_slskd, monkeypatch):
        # Advancing clock so the 30s retry back-off always elapses between polls.
        clock = {"t": 1000.0}

        def fake_time():
            clock["t"] += 100
            return clock["t"]

        monkeypatch.setattr(s.time, "time", fake_time)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        requeues = []
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, keep_filenames=None, album_id=None:
                            requeues.append(1) or [{"id": "newid"}])
        # Two files: a succeeded, b errored (and stays errored after requeue) ->
        # b is retried up to the 5-attempt limit, then the album is given up on.
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 10, 0),
            "b": ("Completed, Errored", 5, 0),
            "newid": ("Completed, Errored", 5, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Errored", "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # Retried up to the 5-attempt limit, then given up on.
        assert len(requeues) >= 1
        assert 1 not in grab_list
        assert len(failed) == 1

    def test_errored_requeue_failure_uses_retry_budget(self, s, mock_slskd, monkeypatch):
        # A failed re-enqueue (e.g. slskd 30s timeout under load) must consume
        # one retry slot rather than immediately deleting the album. The album
        # should only be deleted once all max_file_retries slots are spent.
        clock = {"t": 1000.0}

        def fake_time():
            clock["t"] += 100
            return clock["t"]

        monkeypatch.setattr(s.time, "time", fake_time)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        requeue_calls = []
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            lambda username, files, file_dir, keep_filenames=None, album_id=None:
                            requeue_calls.append(1) or None)
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 10, 0),
            "b": ("Completed, TimedOut", 5, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, TimedOut", "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # Album eventually deleted — but only after the full retry budget is spent.
        assert 1 not in grab_list
        assert len(failed) == 1
        assert len(requeue_calls) == s.max_file_retries

    def test_requeue_protects_sibling_transfers(self, s, mock_slskd, monkeypatch):
        # Regression: the requeue must pass the album's tracked filenames as
        # keep_filenames so slskd_do_enqueue's unrequested-file sweep can't
        # cancel-and-remove the album's other transfers (they share a directory).
        clock = {"t": 1000.0}

        def fake_time():
            clock["t"] += 100
            return clock["t"]

        monkeypatch.setattr(s.time, "time", fake_time)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        seen_keeps = []

        def fake_enqueue(username, files, file_dir, keep_filenames=None, album_id=None):
            seen_keeps.append(set(keep_filenames or ()))
            return [{"id": "newid"}]
        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 10, 0),
            "b": ("Completed, Errored", 5, 0),
            "newid": ("Completed, Errored", 5, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d", "size": 10,
                 "status": {"state": "Completed, Errored", "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}
        s.monitor_downloads(grab_list, [])
        assert seen_keeps and all(k == {"fa", "fb"} for k in seen_keeps)

    def _retry_grab_list(self):
        return {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "d\\fa.flac", "file_dir": "d",
                 "size": 10,
                 "status": {"state": "Completed, Succeeded",
                            "bytesTransferred": 10, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "d\\fb.flac", "file_dir": "d",
                 "size": 10,
                 "status": {"state": "Completed, Errored",
                            "bytesTransferred": 5, "averageSpeed": 0}},
            ],
        }}

    def _drive_requeue(self, s, mock_slskd, monkeypatch, tmp_path, enqueue=None):
        """Run monitor_downloads far enough to perform one requeue of file 'b'."""
        clock = {"t": 1000.0}

        def fake_time():
            clock["t"] += 100
            return clock["t"]

        monkeypatch.setattr(s.time, "time", fake_time)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "slskd_do_enqueue",
                            enqueue or (lambda *a, **k: [{"id": "newid"}]))
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 10, 0),
            "b": ("Completed, Errored", 5, 0),
            "newid": ("Completed, Errored", 5, 0),
        })
        s.slskd_download_dir = str(tmp_path)
        s.monitor_downloads(self._retry_grab_list(), [])

    def test_requeue_cancels_the_failed_transfer(self, s, mock_slskd, monkeypatch, tmp_path):
        # The old transfer id used to be overwritten in place, orphaning the failed
        # row in slskd. Remove it so the retry is the only transfer for that file.
        self._drive_requeue(s, mock_slskd, monkeypatch, tmp_path)
        cancelled = [c.kwargs for c in mock_slskd.transfers.cancel_download.call_args_list]
        assert any(c.get("id") == "b" and c.get("remove") is True for c in cancelled)

    def test_requeue_clears_the_colliding_local_file(self, s, mock_slskd, monkeypatch, tmp_path):
        # slskd renames rather than overwrites, so leaving the previous attempt's
        # file at the destination makes the retry land as "<stem>_<ticks><ext>" --
        # a surplus file that parks the album. Clear the path first.
        src = tmp_path / "d"
        src.mkdir()
        (src / "fb.flac").write_text("partial")
        (src / "fb_639193163838853764.flac").write_text("earlier collision")
        (src / "fa.flac").write_text("sibling, must survive")
        self._drive_requeue(s, mock_slskd, monkeypatch, tmp_path)
        assert not (src / "fb.flac").exists()
        assert not (src / "fb_639193163838853764.flac").exists()
        # The album's other tracked file is untouched.
        assert (src / "fa.flac").read_text() == "sibling, must survive"

    def test_requeue_still_proceeds_when_nothing_to_clear(self, s, mock_slskd, monkeypatch, tmp_path):
        enqueued = []
        self._drive_requeue(s, mock_slskd, monkeypatch, tmp_path,
                            enqueue=lambda *a, **k: enqueued.append(1) or [{"id": "newid"}])
        assert enqueued

    def _reject_grab_list(self):
        return {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "baduser", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "Completed, Rejected",
                                  "bytesTransferred": 0, "averageSpeed": 0}}],
        }}

    def test_rejection_persisted_to_disk(self, s, mock_slskd, monkeypatch):
        # A single rejection below the threshold must still be written to disk so
        # the tally survives to the next run.
        s.max_user_rejections = 3
        s.ignored_users = []
        s.user_rejections = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}
        s.monitor_downloads(self._reject_grab_list(), [])
        # Not blocked yet (1 < 3), but a timestamp is on disk.
        assert "baduser" not in s.ignored_users
        persisted = s.load_rejections(s.rejections_path, 168)
        assert len(persisted["baduser"]) == 1

    def test_rejection_accumulates_across_runs(self, s, mock_slskd, monkeypatch):
        from test_persistence import _ts
        # Simulate a previous run having recorded 2 recent rejections for baduser.
        s.max_user_rejections = 3
        s.ignored_users = []
        s.save_rejections(s.rejections_path, {"baduser": [_ts(hours_ago=1), _ts(hours_ago=2)]})
        # initialize_runtime_state is what loads the persisted tally at startup.
        cfg = __import__("configparser").ConfigParser()
        cfg["Slskd"] = {"folder_cache_ttl_hours": "24"}
        monkeypatch.setattr(s, "load_folder_cache", lambda p, ttl_hours, max_folders=5000: {})
        s.initialize_runtime_state(cfg)
        assert len(s.user_rejections["baduser"]) == 2

        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_rejected_users", lambda p, u: None)
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}
        s.monitor_downloads(self._reject_grab_list(), [])
        # The 3rd rejection (2 carried over + 1 this run) trips the threshold.
        assert "baduser" in s.ignored_users
        assert len(s.load_rejections(s.rejections_path, 168)["baduser"]) == 3

    def test_old_rejections_decay_so_user_not_blocked(self, s, mock_slskd, monkeypatch):
        from test_persistence import _ts
        # Two rejections, but both are older than the decay window. At startup they
        # age out, so a single fresh rejection this run must NOT trip the threshold.
        s.max_user_rejections = 3
        s.rejection_decay_hours = 168
        s.ignored_users = []
        s.save_rejections(s.rejections_path,
                          {"baduser": [_ts(hours_ago=500), _ts(hours_ago=600)]})
        cfg = __import__("configparser").ConfigParser()
        cfg["Slskd"] = {"folder_cache_ttl_hours": "24"}
        monkeypatch.setattr(s, "load_folder_cache", lambda p, ttl_hours, max_folders=5000: {})
        s.initialize_runtime_state(cfg)
        # Stale entries pruned on load.
        assert "baduser" not in s.user_rejections

        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}
        s.monitor_downloads(self._reject_grab_list(), [])
        # Only 1 recent rejection -> still under the threshold of 3.
        assert "baduser" not in s.ignored_users
        assert len(s.load_rejections(s.rejections_path, 168)["baduser"]) == 1

    def test_rejection_deferred_while_inprogress_file_present(self, s, mock_slskd, monkeypatch):
        # Regression: when one file is "Completed, Rejected" and another is still
        # InProgress, handle_rejected() must NOT immediately cancel the whole album.
        # The rejection count must be recorded (user-blocking runs), but the album
        # stays alive so the InProgress transfer can complete or fail on its own.
        import threading
        s.max_user_rejections = 3
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("InProgress", 5, 100),
            "b": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "InProgress", "bytesTransferred": 5, "averageSpeed": 100}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        any_downloading, _rf, _st = s._poll_cycle(grab_list, [], [], threading.Lock())
        # Album must still be monitored — the InProgress track must not be cancelled.
        assert cancelled == [], "cancel_and_delete must not fire while a file is InProgress"
        assert 1 in grab_list, "album must stay in grab_list while a track is still downloading"
        assert any_downloading is True
        # Rejection was noted for user-blocking purposes.
        assert len(s.user_rejections.get("u", [])) == 1
        # The peer is marked on the album so subsequent polls (and its other
        # rejected tracks) don't re-count the same refusal.
        assert grab_list[1]["noted_rejections"] == ["u"]

    def test_multiple_rejected_files_count_as_one_rejection(self, s, mock_slskd, monkeypatch):
        # Regression: the rejection tally feeds a PERMANENT auto-block, so a peer
        # rejecting several of one album's tracks (a full upload queue commonly
        # rejects them all in the same poll) must count as ONE refusal. Counting
        # per-file let a single album trip max_user_rejections and ban a good peer
        # — observed in production, where two tracks rejected in the same second
        # were counted as rejections 4/5 and 5/5.
        import threading
        s.max_user_rejections = 3
        s.ignored_users = []
        s.user_rejections = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_rejected_users", lambda p, u: None)
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        # One track still InProgress so the album is deferred (not deleted on the
        # first rejected file), leaving the other three to be handled this cycle.
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("InProgress", 5, 100),
            "b": ("Completed, Rejected", 0, 0),
            "c": ("Completed, Rejected", 0, 0),
            "d": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "InProgress", "bytesTransferred": 5, "averageSpeed": 100}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
                {"username": "u", "id": "c", "filename": "fc", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
                {"username": "u", "id": "d", "filename": "fd", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert len(s.user_rejections.get("u", [])) == 1
        assert "u" not in s.ignored_users, "one album must not trip the permanent ban"

    def test_distinct_peers_each_counted(self, s, mock_slskd, monkeypatch):
        # Per-album dedup is per PEER: a multi-disk album whose two peers both
        # reject records one rejection against each, not one for the album.
        import threading
        s.max_user_rejections = 3
        s.ignored_users = []
        s.user_rejections = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("InProgress", 5, 100),
            "b": ("Completed, Rejected", 0, 0),
            "c": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "keeper", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "InProgress", "bytesTransferred": 5, "averageSpeed": 100}},
                {"username": "u1", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
                {"username": "u2", "id": "c", "filename": "fc", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert len(s.user_rejections.get("u1", [])) == 1
        assert len(s.user_rejections.get("u2", [])) == 1
        assert sorted(grab_list[1]["noted_rejections"]) == ["u1", "u2"]

    def test_legacy_rejection_noted_flag_not_recounted(self, s, mock_slskd, monkeypatch):
        # An album already in flight across an upgrade carries the old per-file
        # "rejection_noted" marker and no album-level list. Seed from it so the
        # peer's already-counted refusal isn't counted a second time.
        import threading
        s.max_user_rejections = 3
        s.ignored_users = []
        s.user_rejections = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("InProgress", 5, 100),
            "b": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "InProgress", "bytesTransferred": 5, "averageSpeed": 100}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "rejection_noted": True,
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert s.user_rejections.get("u", []) == []  # already counted pre-upgrade
        assert grab_list[1]["noted_rejections"] == ["u"]

    def test_rejection_deferred_then_fires_once_all_terminal(self, s, mock_slskd, monkeypatch):
        # After a rejection is deferred (InProgress file was present), the album must
        # be deleted on the next poll where all files have reached terminal states.
        # The user-blocking count must NOT be incremented again on the second cycle.
        import threading
        s.max_user_rejections = 5
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))

        # First poll: file a is InProgress, file b is Rejected → defer deletion.
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("InProgress", 5, 100),
            "b": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "InProgress", "bytesTransferred": 5, "averageSpeed": 100}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert cancelled == []
        assert 1 in grab_list
        assert len(s.user_rejections.get("u", [])) == 1  # counted once

        # Second poll: file a now completed, file b still Rejected → delete now.
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 100, 0),
            "b": ("Completed, Rejected", 0, 0),
        })
        failed = []
        s._poll_cycle(grab_list, failed, [], threading.Lock())
        assert cancelled, "cancel_and_delete must fire once all files are terminal"
        assert 1 not in grab_list
        assert len(failed) == 1
        # Rejection count must not be double-incremented (still 1, not 2).
        assert len(s.user_rejections.get("u", [])) == 1

    def test_immediate_rejection_with_no_inprogress_files(self, s, mock_slskd, monkeypatch):
        # When no files are InProgress/Queued at the time of rejection (all are in
        # terminal states), the album must be deleted immediately — the deferral
        # path must not apply to the all-terminal case.
        s.max_user_rejections = 1
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        monkeypatch.setattr(s, "save_rejected_users", lambda p, u: None)
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Completed, Succeeded", 10, 0),
            "b": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # All files terminal (Succeeded + Rejected) → immediate album deletion.
        assert cancelled, "cancel_and_delete must fire when all files are terminal"
        assert 1 not in grab_list
        assert len(failed) == 1
        assert "u" in s.ignored_users

    def test_rejection_not_deferred_for_merely_queued_sibling(self, s, mock_slskd, monkeypatch):
        # Regression: a Rejected file alongside a sibling that is only *Queued*
        # (never started transferring) must NOT defer the album deletion. Only an
        # InProgress file (bytes actually moving) protects the album. Deferring on
        # a queued sibling would hang the album forever if that peer never starts:
        # the stall detector only measures InProgress files, so a permanently-
        # queued sibling is never reclassified, imported, or re-searched.
        import threading
        s.max_user_rejections = 5
        s.ignored_users = []
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        mock_slskd.transfers.get_download.side_effect = self._status_by_id({
            "a": ("Queued, Remotely", 0, 0),
            "b": ("Completed, Rejected", 0, 0),
        })
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [
                {"username": "u", "id": "a", "filename": "fa", "file_dir": "d",
                 "status": {"state": "Queued, Remotely", "bytesTransferred": 0, "averageSpeed": 0}},
                {"username": "u", "id": "b", "filename": "fb", "file_dir": "d",
                 "status": {"state": "Completed, Rejected", "bytesTransferred": 0, "averageSpeed": 0}},
            ],
        }}
        failed = []
        s._poll_cycle(grab_list, failed, [], threading.Lock())
        # A merely-queued sibling must not keep the album alive — it deletes now
        # and re-searches, rather than hanging forever.
        assert cancelled, "cancel_and_delete must fire — a queued sibling must not defer"
        assert 1 not in grab_list
        assert len(failed) == 1

    def test_status_fetch_failure_skips_album(self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        # get_download raises -> slskd_download_status returns False -> album skipped,
        # and since no album is "downloading" the loop exits.
        mock_slskd.transfers.get_download.side_effect = Exception("net")
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f"}],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # Album remains (deferred) since it never classified as downloading.
        assert 1 in grab_list
        # A generic (transient) read failure must not start the vanished grace.
        assert "vanished_polls" not in grab_list[1]

    def _http_404(self):
        resp = requests.models.Response()
        resp.status_code = 404
        return requests.exceptions.HTTPError(response=resp)

    def test_vanished_transfer_fails_album(self, s, mock_slskd, monkeypatch):
        # A transfer that 404s (removed from slskd / lost on restart) must
        # eventually fail the album for re-search rather than be carried forever.
        s.vanished_transfer_polls = 2
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        mock_slskd.transfers.get_download.side_effect = self._http_404()
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d"}],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        # Survivors cancelled, album failed and removed for re-search.
        assert cancelled
        assert len(failed) == 1
        assert 1 not in grab_list

    def test_vanished_transfer_recovers_before_threshold(self, s, mock_slskd, monkeypatch):
        # If the transfer reappears before the grace elapses, the album is not
        # failed — the missing flag and counter clear and monitoring continues.
        s.vanished_transfer_polls = 5
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        imported = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda data, failed, **_: imported.append(data["album_id"]))
        # First poll 404s (missing), second poll succeeds -> album completes.
        calls = {"n": 0}

        def side_effect(username, file_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise self._http_404()
            return {"state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}

        mock_slskd.transfers.get_download.side_effect = side_effect
        grab_list = {1: {
            "title": "T", "artist": "A",
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}}],
        }}
        failed = []
        s.monitor_downloads(grab_list, failed)
        assert imported == [1]
        assert failed == []


# --------------------------------------------------------------------------- #
# Phase 4.8: crash-safe import journaling in _poll_cycle's completion path
# --------------------------------------------------------------------------- #
class TestImportJournaling:
    def _completed_grab(self):
        return {1: {
            "title": "T", "artist": "A", "reserved_users": ["u"],
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "Completed, Succeeded",
                                  "bytesTransferred": 10, "averageSpeed": 0}}],
        }}

    def test_marks_importing_and_persists_before_launch_then_removes(self, s, mock_slskd, monkeypatch):
        import threading
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        grab_list = self._completed_grab()
        s.user_load = {"u": 1}
        saved_states = []
        monkeypatch.setattr(s, "save_grab_list",
                            lambda p, g: saved_states.append(g.get(1, {}).get("import_state")))
        observed = {}
        release = threading.Event()

        def blocking_import(data, failed, **_):
            # While the import runs, the album is STILL in grab_list marked importing.
            observed["state"] = grab_list.get(1, {}).get("import_state")
            observed["present"] = 1 in grab_list
            release.wait(5)

        monkeypatch.setattr(s, "process_completed_album", blocking_import)
        import_threads = []
        s._poll_cycle(grab_list, [], import_threads, threading.Lock())
        # The import thread is mid-flight: album journaled importing, not yet removed.
        assert observed.get("state") == "importing"
        assert observed.get("present") is True
        # The importing mark was persisted BEFORE the import body ran.
        assert "importing" in saved_states
        release.set()
        for t in import_threads:
            t.join(5)
        # After the import finishes: album removed, reservation released exactly once.
        assert 1 not in grab_list
        assert s.user_load["u"] == 0

    def test_the_importing_mark_is_made_under_the_lock(self, s, mock_slskd, monkeypatch):
        """The moment import_state reads "importing" the entry is fair game for
        force import (tasks.run_journal_half), which checks and copies it under
        grab_list_lock. Setting import_state and then ADDING import_started_at
        outside the lock let that copy meet the entry changing size: it raised
        "dictionary changed size during iteration" after taking ownership and
        before its release, stranding the album owned by nobody until a restart
        (reproduced: 1 per ~2-4M transitions, every hit leaked the album)."""
        import threading

        class RecordingEntry(dict):
            writes = []

            def __setitem__(self, key, value):
                if key in ("import_state", "import_started_at"):
                    self.writes.append((id(self), key, s.grab_list_lock.locked()))
                super().__setitem__(key, value)

        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        journaled = RecordingEntry(self._completed_grab()[1])
        grab_list = {1: journaled}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "process_completed_album", lambda data, failed, **_: None)
        import_threads = []
        s._poll_cycle(grab_list, [], import_threads, threading.Lock())
        for t in import_threads:
            t.join(5)
        # Only the JOURNALED entry matters: the worker's deepcopy rebuilds a
        # private RecordingEntry through __setitem__, which no other thread sees.
        writes = [(k, locked) for oid, k, locked in RecordingEntry.writes
                  if oid == id(journaled)]
        assert writes == [("import_state", True), ("import_started_at", True)]

    def test_killed_import_leaves_album_importing(self, s, mock_slskd, monkeypatch):
        # Simulate a shutdown-drain timeout abandoning the import thread mid-move: the
        # album must remain in the persisted grab_list marked importing (recoverable).
        import threading
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        grab_list = self._completed_grab()
        persisted = {}
        monkeypatch.setattr(s, "save_grab_list",
                            lambda p, g: persisted.update(snapshot=dict(g)))
        wedged = threading.Event()
        release = threading.Event()

        def wedged_import(data, failed, **_):
            wedged.set()
            release.wait(30)   # held until the assertions below have run

        monkeypatch.setattr(s, "process_completed_album", wedged_import)
        import_threads = []
        s._poll_cycle(grab_list, [], import_threads, threading.Lock())
        assert wedged.wait(5)
        # The import is abandoned mid-flight (still running); the album is journaled
        # importing in both the live and persisted grab_list, so reconcile+recovery
        # can rescue it.
        assert grab_list[1]["import_state"] == "importing"
        assert persisted["snapshot"][1]["import_state"] == "importing"
        # Release and join the import daemon before returning. An abandoned thread
        # that outlives the test wakes after monkeypatch teardown and re-saves the
        # grab list against the restored (None) grab_list_file_path, raising an
        # unhandled-thread-exception warning during a later, unrelated test.
        release.set()
        for t in import_threads:
            t.join(5)

    def test_importing_album_skipped_on_subsequent_poll(self, s, mock_slskd, monkeypatch):
        # An album already marked importing is owned by its import thread; a later
        # poll must not re-read its status, re-classify, or re-launch the import.
        import threading
        grab_list = {1: {
            "title": "T", "artist": "A", "import_state": "importing",
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d"}],
        }}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "process_completed_album",
                            lambda d, f, **_: pytest.fail("import must not be re-launched"))
        any_downloading, _read_failed, state_by_id = s._poll_cycle(
            grab_list, [], [], threading.Lock())
        mock_slskd.transfers.get_download.assert_not_called()
        assert any_downloading is False
        assert state_by_id == {}
        assert 1 in grab_list  # still journaled, untouched

    def test_import_thread_gets_a_private_copy_of_the_entry(self, s, mock_slskd, monkeypatch):
        # The journaled entry must not be the object the import worker mutates.
        # process_completed_album adds keys to the album entry (import_folder) and to
        # every file dict (import_path, beets_consumed) with no lock held, while the
        # poll thread deep-copies the whole grab_list to serialize it.
        import threading
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        grab_list = self._completed_grab()
        live_entry = grab_list[1]
        live_file = live_entry["files"][0]
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        handed = {}
        release = threading.Event()

        def capture(data, failed, **_):
            handed["entry"] = data
            release.wait(5)

        monkeypatch.setattr(s, "process_completed_album", capture)
        import_threads = []
        s._poll_cycle(grab_list, [], import_threads, threading.Lock())
        try:
            assert handed.get("entry") is not None
            assert handed["entry"] is not live_entry
            assert handed["entry"]["files"][0] is not live_file
            # Same content, so the worker sees exactly what it saw before.
            assert handed["entry"]["title"] == live_entry["title"]
            assert handed["entry"]["album_id"] == 1
            assert handed["entry"]["import_state"] == "importing"
            # Mutating the worker's copy must not reach the journaled entry.
            handed["entry"]["import_folder"] = "/staging/x"
            handed["entry"]["files"][0]["import_path"] = "/staging/x/f"
            assert "import_folder" not in live_entry
            assert "import_path" not in live_file
        finally:
            release.set()
            for t in import_threads:
                t.join(5)

    def test_import_worker_churn_cannot_break_the_journal_snapshot(self, s, mock_slskd, monkeypatch):
        # Regression: RuntimeError "dictionary changed size during iteration" out of
        # copy.deepcopy in save_grab_list_locked, which killed the continuous daemon.
        # grab_list_lock only excludes the admit path; the import worker never took it,
        # so its key inserts into a SHARED file dict raced the snapshot's iteration.
        import sys
        import threading
        mock_slskd.transfers.get_download.return_value = {
            "state": "Completed, Succeeded", "bytesTransferred": 10, "averageSpeed": 0}
        # A wide entry so one deepcopy spans several GIL switch intervals; without it
        # the snapshot often completes inside a single slice and the race hides.
        grab_list = {1: {
            "title": "T", "artist": "A", "reserved_users": ["u"],
            "files": [
                {"username": "u", "id": str(i), "filename": f"f{i}", "file_dir": "d",
                 "status": {"state": "Completed, Succeeded",
                            "bytesTransferred": 10, "averageSpeed": 0},
                 **{f"pad{k}": "x" * 32 for k in range(16)}}
                for i in range(24)
            ],
        }}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        stop = threading.Event()
        started = threading.Event()

        def churning_import(data, failed, **_):
            # Stands in for move_files_to_import_folder / process_completed_album:
            # new keys on the album entry and on every file dict, no lock held.
            started.set()
            while not stop.is_set():
                data["import_folder"] = "/staging/a"
                for f in data["files"]:
                    f["import_path"] = "/staging/a/" + f["filename"]
                    f["beets_consumed"] = True
                for f in data["files"]:
                    del f["import_path"]
                    del f["beets_consumed"]
                del data["import_folder"]

        monkeypatch.setattr(s, "process_completed_album", churning_import)
        import_threads = []
        old_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            s._poll_cycle(grab_list, [], import_threads, threading.Lock())
            assert started.wait(5)
            for _ in range(1000):
                s.save_grab_list_locked("ignored", grab_list)
        finally:
            sys.setswitchinterval(old_interval)
            stop.set()
            for t in import_threads:
                t.join(5)


class TestRequeueBudget:
    """F-16 (config drive 2026-09-28): due requeues ran back to back on the
    driver thread, 3-7 s each, so a peer that stalled a whole album froze the
    driver (no heartbeat, pause/stop unapplied) for 17 x 3 s. Past
    REQUEUE_BUDGET_SECONDS in one poll, the rest wait for the next poll."""

    def _setup(self, s, mock_slskd, monkeypatch, n_failed=5, cost=6.0):
        import threading
        clock = {"mono": 0.0}
        monkeypatch.setattr(s.time, "monotonic", lambda: clock["mono"])
        monkeypatch.setattr(s.time, "time", lambda: 10_000.0)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g, lock=None: None)
        monkeypatch.setattr(s, "remove_local_file_and_orphans", lambda *a, **k: None)
        requeued = []

        def enqueue(username, files, file_dir, keep_filenames=None, album_id=None):
            clock["mono"] += cost          # what one requeue costs the driver
            requeued.append(files[0]["filename"])
            return [{"id": "new-" + files[0]["filename"]}]

        monkeypatch.setattr(s, "slskd_do_enqueue", enqueue)
        states = {"a": ("Completed, Succeeded", 10, 0)}
        files = [{"username": "u", "id": "a", "filename": "fa", "file_dir": "d", "size": 10,
                  "status": {"state": "Completed, Succeeded", "bytesTransferred": 10,
                             "averageSpeed": 0}}]
        for i in range(n_failed):
            states[f"b{i}"] = ("Completed, Errored", 5, 0)
            states[f"new-f{i}"] = ("Queued, Remotely", 0, 0)
            files.append({"username": "u", "id": f"b{i}", "filename": f"f{i}", "file_dir": "d",
                          "size": 10, "retry": 1, "retry_after": 1.0,
                          "status": {"state": "Completed, Errored", "bytesTransferred": 5,
                                     "averageSpeed": 0}})

        def status(username, file_id):
            st = states[file_id]
            return {"state": st[0], "bytesTransferred": st[1], "averageSpeed": st[2]}

        mock_slskd.transfers.get_download.side_effect = status
        grab_list = {1: {"title": "T", "artist": "A", "files": files}}
        return grab_list, requeued, threading.Lock()

    def test_a_burst_is_spread_over_polls(self, s, mock_slskd, monkeypatch):
        grab_list, requeued, lock = self._setup(s, mock_slskd, monkeypatch)
        s._poll_cycle(grab_list, [], [], lock)
        # 0 s: first runs (always); 6 s: second runs; 12 s >= 10 s: the rest wait.
        assert requeued == ["f0", "f1"]
        s._poll_cycle(grab_list, [], [], lock)
        assert requeued == ["f0", "f1", "f2", "f3"]
        s._poll_cycle(grab_list, [], [], lock)
        assert requeued == ["f0", "f1", "f2", "f3", "f4"]

    def test_one_requeue_always_runs_however_slow(self, s, mock_slskd, monkeypatch):
        grab_list, requeued, lock = self._setup(s, mock_slskd, monkeypatch, n_failed=2,
                                                cost=60.0)
        s._poll_cycle(grab_list, [], [], lock)
        assert requeued == ["f0"]
        s._poll_cycle(grab_list, [], [], lock)
        assert requeued == ["f0", "f1"]
