"""A peer that never re-accepts a file is excluded from the album, not nudged.

monitor.handle_failed_file retries a single failed file up to max_file_retries
times with exponential back-off, then fails the whole album via delete_album,
which charges each named peer ONE download failure.

One is not enough when the re-enqueue itself is what keeps failing. The usual
cause is a ghosted transfer (see test_cancel_settle.py): slskd holds the file in
its Soulseek client but not its own store, refuses every re-enqueue of it, and
will keep refusing until it restarts. With max_peer_download_failures at its
default the single charge leaves the peer eligible, so the re-search hands the
album straight back to it and the whole doomed ladder runs again.

The distinction this module pins:

  * re-enqueue kept failing  -> DETERMINISTIC. slskd would not take the file
                                back however many times we ask, so charge the
                                threshold and take the peer out of this album.
  * the download kept failing -> transient (peer offline, connection reset).
                                One failure, unchanged, so a peer that can
                                actually serve the album is not excluded for a
                                blip.

Same reasoning as _coverage_ok and _charge_unaccepted_peer, and scoped the same
way: album+peer only, decaying normally, every other album unaffected.
"""
import pytest

import soularr


@pytest.fixture
def blocklist_on(monkeypatch):
    # Threshold above 1, or "charged the threshold" and "charged one failure"
    # are the same assertion and the test proves nothing.
    monkeypatch.setattr(soularr, "enable_download_blocklist", True)
    monkeypatch.setattr(soularr, "max_peer_download_failures", 3)
    return soularr.download_blocklist


def _status_by_id(table):
    def get_download(username=None, id=None):
        state, transferred, speed = table[id]
        return {"state": state, "bytesTransferred": transferred, "averageSpeed": speed}
    return get_download


def _grab_list(bad_state):
    return {1: {
        "title": "T", "artist": "A",
        "files": [
            {"username": "u", "id": "a", "filename": "fa", "file_dir": "d", "size": 10,
             "status": {"state": "Completed, Succeeded", "bytesTransferred": 10,
                        "averageSpeed": 0}},
            {"username": "u", "id": "b", "filename": "fb", "file_dir": "d", "size": 10,
             "status": {"state": bad_state, "bytesTransferred": 5, "averageSpeed": 0}},
        ],
    }}


def _drive(s, mock_slskd, monkeypatch, enqueue, bad_state="Completed, TimedOut"):
    clock = {"t": 1000.0}

    def fake_time():
        clock["t"] += 100
        return clock["t"]

    monkeypatch.setattr(s.time, "time", fake_time)
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
    monkeypatch.setattr(s, "cancel_and_delete", lambda files, **kw: None)
    monkeypatch.setattr(s, "slskd_do_enqueue", enqueue)
    mock_slskd.transfers.get_download.side_effect = _status_by_id({
        "a": ("Completed, Succeeded", 10, 0),
        "b": (bad_state, 5, 0),
    })
    grab_list = _grab_list(bad_state)
    failed = []
    s.monitor_downloads(grab_list, failed)
    return grab_list, failed


class TestReEnqueueExhaustion:
    def test_a_peer_that_never_re_accepts_the_file_is_excluded_from_the_album(
            self, s, mock_slskd, monkeypatch, blocklist_on):
        # Every re-enqueue refused -- the ghosted-transfer shape.
        grab_list, failed = _drive(
            s, mock_slskd, monkeypatch,
            lambda username, files, file_dir, keep_filenames=None, album_id=None: None)

        assert 1 not in grab_list and len(failed) == 1
        assert s.is_album_user_blocked(
            blocklist_on, 1, "u", s.max_peer_download_failures)

    def test_a_peer_whose_downloads_keep_failing_is_only_nudged(
            self, s, mock_slskd, monkeypatch, blocklist_on):
        # The re-enqueue SUCCEEDS every time; it is the transfer that keeps
        # ending badly. That is transient -- a peer going offline mid-album --
        # so it keeps the existing single charge and stays eligible.
        grab_list, failed = _drive(
            s, mock_slskd, monkeypatch,
            lambda username, files, file_dir, keep_filenames=None, album_id=None:
                [{"id": "b"}])

        assert 1 not in grab_list and len(failed) == 1
        assert not s.is_album_user_blocked(
            blocklist_on, 1, "u", s.max_peer_download_failures)
        # ...but it is not let off entirely.
        assert s.is_album_user_blocked(blocklist_on, 1, "u", 1)

    def test_the_charge_is_skipped_when_the_blocklist_is_disabled(
            self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(soularr, "enable_download_blocklist", False)
        grab_list, _ = _drive(
            s, mock_slskd, monkeypatch,
            lambda username, files, file_dir, keep_filenames=None, album_id=None: None)

        assert 1 not in grab_list
        assert soularr.download_blocklist == {}
