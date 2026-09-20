"""
Regression suite for the "Soularr hangs after the beets import" production stall
(2026-08-28).

An album whose siblings finished but whose last track sits in "Queued, Remotely"
forever used to be classified "downloading" on every poll for the rest of the
daemon's life:

  - classify_album_state sees a "Completed, Succeeded" file, so any_started is
    True and the album is NOT "not_started" — the reclaim grace that covers a
    fully-queued album (not_started_grace_polls) no longer applies to it;
  - it then finds no InProgress file and returns "downloading" early, so the
    byte-rate stall detector (stalled_speed_polls) never even increments its
    counter — a queued file has no byte rate to measure;
  - downloads_all_done reports not-done with no problem files, so neither the
    completion path nor any failure handler runs.

The album therefore fell out of the one grace that covered it precisely BY
making progress, and nothing bounded it after that. Each such album pinned one
unit of the driver's `transferring` count; once max_transferring_albums of them
accumulated, the windowed driver computed free == 0 on every poll and stopped
admitting — while `admitted` sat well under max_admitted_albums, so the admit
ceiling looked like it was being ignored.

The fix bounds a track wedged in a peer's queue with its own per-file counter
(queued_grace_polls) and then hands it to the EXISTING recovery ladder, which is
what an operator's manual cancel triggers today:
  (a) retry just that file — back-off, cancel+remove, re-enqueue, leaving the
      album's completed siblings untouched — up to max_file_retries; then
  (b) fail the whole album so it returns to the wanted list and is re-searched.
"""
import threading

import pytest


def _f(file_id, state, transferred, **extra):
    return {
        "username": "u", "id": file_id, "filename": f"f{file_id}", "file_dir": "d",
        "size": 10,
        "status": {"state": state, "bytesTransferred": transferred,
                   "averageSpeed": 0},
        **extra,
    }


def _status_by_id(mapping):
    def side_effect(username, file_id):
        state, transferred = mapping[file_id]
        return {"state": state, "bytesTransferred": transferred, "averageSpeed": 0}
    return side_effect


def _stuck_album(title="T"):
    """One finished track plus one that never leaves the peer's queue."""
    return {
        "title": title, "artist": "A", "reserved_users": ["u"],
        "files": [_f("a", "Completed, Succeeded", 10), _f("b", "Queued, Remotely", 0)],
    }


# --------------------------------------------------------------------------- #
# The classification gap itself (unchanged behaviour — documents WHY the new
# counter is needed rather than a tweak to the existing detectors).
# --------------------------------------------------------------------------- #
class TestClassificationGap:
    def test_stall_detector_cannot_see_a_queued_track(self, s):
        # The byte-rate stall detector only measures InProgress files, so a
        # queued track alongside a completed one never accrues stall polls. This
        # is correct — a queued file has no byte rate — and is exactly why the
        # wedge needs its own bound.
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 3
        entry = _stuck_album()
        for _ in range(50):
            assert s.classify_album_state(entry) == "downloading"
        assert entry.get("stall_polls", 0) == 0

    def test_not_started_grace_no_longer_applies(self, s):
        # One completed sibling disqualifies the album from the not_started
        # grace — the album leaves that bucket by making progress.
        s.not_started_grace_polls = 2
        grab = {1: _stuck_album()}
        s._apply_not_started_grace(
            grab, [], [], set(), {1: {"id": 1}}, {}, {1: "downloading"})
        assert grab[1].get("not_started_polls", 0) == 0
        assert 1 in grab


# --------------------------------------------------------------------------- #
# The new per-file queue-wedge counter
# --------------------------------------------------------------------------- #
class TestMarkQueueWedged:
    def test_counts_only_queued_tracks(self, s):
        s.queued_grace_polls = 10
        entry = _stuck_album()
        assert s._mark_queue_wedged(entry) == []
        # The completed sibling is never counted; only the queued track is.
        assert "queued_polls" not in entry["files"][0]
        assert entry["files"][1]["queued_polls"] == 1

    def test_resets_when_the_track_starts(self, s):
        s.queued_grace_polls = 10
        entry = _stuck_album()
        s._mark_queue_wedged(entry)
        s._mark_queue_wedged(entry)
        assert entry["files"][1]["queued_polls"] == 2
        entry["files"][1]["status"]["state"] = "InProgress"
        s._mark_queue_wedged(entry)
        assert "queued_polls" not in entry["files"][1], (
            "a track that starts transferring must clear its wedge counter"
        )

    def test_reports_the_track_past_the_grace(self, s):
        s.queued_grace_polls = 3
        entry = _stuck_album()
        assert s._mark_queue_wedged(entry) == []
        assert s._mark_queue_wedged(entry) == []
        wedged = s._mark_queue_wedged(entry)
        assert [f["id"] for f in wedged] == ["b"]

    @pytest.mark.parametrize("state", [
        "Completed, Succeeded", "Completed, Cancelled", "Completed, Errored",
        "Completed, Rejected", "InProgress",
    ])
    def test_terminal_and_active_states_never_counted(self, s, state):
        s.queued_grace_polls = 1
        entry = {"files": [_f("a", state, 0)], "title": "T", "artist": "A"}
        assert s._mark_queue_wedged(entry) == []


# --------------------------------------------------------------------------- #
# Step (a): retry just the wedged track, leaving the siblings alone
# --------------------------------------------------------------------------- #
class TestWedgedTrackRetried:
    def _setup(self, s, mock_slskd, monkeypatch):
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete",
                            lambda files: cancelled.append(files))
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Succeeded", 10),
            "b": ("Queued, Remotely", 0),
        })
        return cancelled

    def test_below_grace_nothing_happens(self, s, mock_slskd, monkeypatch):
        s.queued_grace_polls = 10
        cancelled = self._setup(s, mock_slskd, monkeypatch)
        grab_list = {1: _stuck_album()}
        for _ in range(5):
            s._poll_cycle(grab_list, [], [], threading.Lock())
        assert cancelled == []
        assert "retry_after" not in grab_list[1]["files"][1]
        assert grab_list[1]["files"][1]["queued_polls"] == 5

    def test_past_grace_schedules_a_retry_of_that_file_only(
            self, s, mock_slskd, monkeypatch):
        # The album must NOT be dropped: this is step (a), a single-file retry,
        # exactly what a manual cancel triggers.
        s.queued_grace_polls = 3
        s.max_file_retries = 5
        s.file_retry_base_delay = 30
        cancelled = self._setup(s, mock_slskd, monkeypatch)
        grab_list = {1: _stuck_album()}
        for _ in range(3):
            s._poll_cycle(grab_list, [], [], threading.Lock())
        assert 1 in grab_list, "the album must survive a single-file retry"
        assert cancelled == [], "the completed sibling must not be cancelled"
        stuck = grab_list[1]["files"][1]
        assert stuck["retry"] == 1
        assert "retry_after" in stuck
        # The completed sibling is untouched by the retry bookkeeping.
        assert "retry" not in grab_list[1]["files"][0]

    def test_requeue_leaves_completed_siblings_enqueued(
            self, s, mock_slskd, monkeypatch):
        # When the back-off elapses the file is re-enqueued with keep_filenames
        # covering the whole album, so slskd's unrequested-file sweep cannot
        # cancel the sibling that already succeeded.
        s.queued_grace_polls = 1
        s.file_retry_base_delay = 1
        self._setup(s, mock_slskd, monkeypatch)
        monkeypatch.setattr(s, "remove_local_file_and_orphans",
                            lambda *a, **k: None)
        seen = {}

        def fake_enqueue(username, data, file_dir, keep_filenames=None, album_id=None):
            seen["keep"] = keep_filenames
            return [{"id": "newid"}]

        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        grab_list = {1: _stuck_album()}
        s._poll_cycle(grab_list, [], [], threading.Lock())   # schedules retry
        clock["t"] += 3600                                   # back-off elapses
        s._poll_cycle(grab_list, [], [], threading.Lock())   # performs requeue
        assert seen["keep"] == {"fa", "fb"}, (
            "the requeue must protect every tracked file of the album"
        )
        assert grab_list[1]["files"][1]["id"] == "newid"
        assert grab_list[1]["files"][1]["queued_polls"] == 0, (
            "a re-enqueued track gets a full fresh grace to start, not just the "
            "retry back-off"
        )

    def test_wedge_is_logged_once_per_episode(
            self, s, mock_slskd, monkeypatch, caplog):
        # A wedged file has no error state, so it must be re-offered to the
        # handler every poll for the back-off to elapse — but it must not log on
        # every one of those polls.
        import logging
        s.queued_grace_polls = 2
        s.max_file_retries = 5
        s.file_retry_base_delay = 30
        self._setup(s, mock_slskd, monkeypatch)
        grab_list = {1: _stuck_album()}
        with caplog.at_level(logging.INFO, logger="soularr"):
            for _ in range(20):
                s._poll_cycle(grab_list, [], [], threading.Lock())
        wedge_lines = [r for r in caplog.records
                       if "without starting" in r.getMessage()]
        assert len(wedge_lines) == 1, (
            f"expected one wedge log, got {len(wedge_lines)}"
        )


# --------------------------------------------------------------------------- #
# Step (b): give up on the album once the retries are spent
# --------------------------------------------------------------------------- #
class TestWedgedAlbumEventuallyFails:
    def test_album_returns_to_wanted_after_retries_exhausted(
            self, s, mock_slskd, monkeypatch):
        s.queued_grace_polls = 1
        s.max_file_retries = 0          # no retries left -> straight to step (b)
        s.enable_download_blocklist = False
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete",
                            lambda files: cancelled.append(files))
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Succeeded", 10),
            "b": ("Queued, Remotely", 0),
        })
        grab_list = {1: _stuck_album()}
        failed = []
        s._poll_cycle(grab_list, failed, [], threading.Lock())
        assert 1 not in grab_list, "the album must be dropped"
        assert cancelled, "its remaining transfers must be cancelled"
        assert [a["id"] for a in failed] == [1], (
            "the album must be recorded failed so it returns to the wanted list"
        )

    def test_peer_is_blocked_when_the_album_is_given_up_on(
            self, s, mock_slskd, monkeypatch):
        s.queued_grace_polls = 1
        s.max_file_retries = 0
        s.enable_download_blocklist = True
        # One recorded failure is enough to block the peer for this album, so the
        # block is observable in a single poll rather than after three albums.
        s.max_peer_download_failures = 1
        s.download_blocklist = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        monkeypatch.setattr(s, "save_download_blocklist", lambda p, b: None)
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Succeeded", 10),
            "b": ("Queued, Remotely", 0),
        })
        grab_list = {1: _stuck_album()}
        s._poll_cycle(grab_list, [], [], threading.Lock())
        assert s.count_blocked_peers(s.download_blocklist, 1, 1) >= 1, (
            "the peer that never delivered must be blocked for this album"
        )
        assert s.download_blocklist["1|u"]["failures"] == 1


# --------------------------------------------------------------------------- #
# The window symptom: admission must not wedge any more
# --------------------------------------------------------------------------- #
class TestAdmissionNoLongerWedges:
    def test_transferring_target_is_released(self, s, mock_slskd, monkeypatch):
        # The production shape: max_admitted_albums = 20, max_transferring_albums
        # = 10. Ten wedged albums used to pin transferring at the target forever,
        # so the driver's refill gate computed free == 0 on every poll while half
        # the admit ceiling sat unused. Past the grace they are now resolved, so
        # transferring falls back and admission resumes.
        s.max_admitted_albums = 20
        s.max_transferring_albums = 10
        s.max_active_albums = 0
        s.queued_grace_polls = 1
        s.max_file_retries = 0
        s.enable_download_blocklist = False
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_download.side_effect = _status_by_id({
            "a": ("Completed, Succeeded", 10),
            "b": ("Queued, Remotely", 0),
        })
        grab_list = {i: _stuck_album(f"T{i}") for i in range(10)}
        _any_dl, _rf, state_by_id = s._poll_cycle(
            grab_list, [], [], threading.Lock())

        ceiling, target = s._resolve_window()
        transferring = sum(1 for aid, st in state_by_id.items()
                           if st == "downloading" and aid in grab_list)
        total, journaled, importing = s._importing_counts(grab_list, 0)
        admitted = total - journaled
        free = (max(0, ceiling - admitted)
                if (transferring < target
                    and not s._import_backlogged(importing, ceiling)) else 0)

        assert (ceiling, target) == (20, 10)
        assert grab_list == {}, "every wedged album is resolved"
        assert transferring == 0
        assert free == 20, "the full admit ceiling is available again"
