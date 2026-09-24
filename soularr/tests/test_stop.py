"""
Tests for the operator's STOP: a pause that first cancels what is in flight.

A pause suspends admission and lets the albums already admitted download and
import to completion. A stop is the same pause entered immediately: every album
this stack is downloading (or has queued at a peer, or has finished downloading
but not yet handed to beets) is cancelled in slskd, its partial files deleted,
and its claim given back to the pool. What stays is an album beets is ALREADY
importing — its files are complete, and releasing its claim would make
claims.may_import refuse to publish what this stack finished, stranding them.

Like release_unstarted, a stop learns nothing about the albums it gives back:
no failure recorded, no retry burned, nothing blocklisted or un-wanted.
"""
from collections import deque

import pytest


def _entry(album_id, **over):
    entry = {"album": {"id": album_id, "title": "T", "artistName": "A"},
             "title": "T", "artist": "A",
             "files": [{"username": "u", "id": f"f{album_id}",
                        "filename": "d\\s.flac"}]}
    entry.update(over)
    return entry


@pytest.fixture
def released(s, monkeypatch):
    """Record the ids released to Seekr, without a network call."""
    out = []
    monkeypatch.setattr(s, "release_claims_remote", lambda ids: out.extend(ids) or True)
    return out


@pytest.fixture
def cancelled(s, monkeypatch):
    """Record the files cancelled in slskd, without touching slskd or disk."""
    out = []
    monkeypatch.setattr(s, "cancel_and_delete", lambda files, **k: out.extend(files))
    return out


# --------------------------------------------------------------------------- #
# the control command
# --------------------------------------------------------------------------- #
class TestStopCommand:
    def test_stop_pauses_and_owes_a_cancel_pass(self, s):
        s.write_control(s.control_file_path, "stop")
        assert s.apply_control(s.control_file_path) == "stop"
        assert s.pause_event.is_set()
        assert s.stop_event.is_set()

    def test_resume_clears_both(self, s):
        s.write_control(s.control_file_path, "stop")
        s.apply_control(s.control_file_path)
        s.write_control(s.control_file_path, "resume")
        s.apply_control(s.control_file_path)
        assert not s.pause_event.is_set()
        assert not s.stop_event.is_set()

    def test_a_pause_after_a_stop_does_not_cancel_the_owed_pass(self, s):
        # Pressing Pause while the stop is still catching albums mid-admission must
        # not quietly turn the stop back into a plain pause.
        s.write_control(s.control_file_path, "stop")
        s.apply_control(s.control_file_path)
        s.write_control(s.control_file_path, "pause")
        s.apply_control(s.control_file_path)
        assert s.stop_event.is_set()

    def test_a_restart_replays_the_stop(self, s):
        # run_daemon resets the applied nonce so a level-held command left in
        # control.json is re-applied; a stop must come back as a stop.
        s.write_control(s.control_file_path, "stop")
        s.apply_control(s.control_file_path)
        s.pause_event.clear()
        s.stop_event.clear()
        s._last_control_nonce = None
        s.apply_control(s.control_file_path)
        assert s.pause_event.is_set() and s.stop_event.is_set()


# --------------------------------------------------------------------------- #
# a force import resumes when it finishes, even over a pause sent during it
# --------------------------------------------------------------------------- #
class TestForceImportResumesOnFinish:
    """INTENDED: a force import restores only the pause it FOUND when it was
    requested. A pause or stop sent while the pass runs is absorbed by it, and
    the pass resumes admission when it finishes. (Briefly "fixed" as a bug in
    b352247 and reverted at the operator's direction.)"""

    @pytest.mark.parametrize("command", ["pause", "stop"])
    def test_a_command_during_the_pass_is_resumed_over(self, s, command):
        assert s.tasks.request_force_import(nonce=1)
        s.write_control(s.control_file_path, command)
        s.apply_control(s.control_file_path)
        s.tasks._finish({"interrupted": False})
        assert not s.pause_event.is_set()

    def test_resuming_over_a_stop_also_drops_the_owed_pass(self, s):
        # A resume is a resume: left set, the stop pass would go on cancelling
        # every album the resumed stack admits until it happened to drain.
        assert s.tasks.request_force_import(nonce=1)
        s.write_control(s.control_file_path, "stop")
        s.apply_control(s.control_file_path)
        s.tasks._finish({"interrupted": False})
        assert not s.stop_event.is_set()

    def test_a_pause_found_at_request_is_kept(self, s):
        s.write_control(s.control_file_path, "pause")
        s.apply_control(s.control_file_path)
        assert s.tasks.request_force_import(nonce=1)
        s.tasks._finish({"interrupted": False})
        assert s.pause_event.is_set()


# --------------------------------------------------------------------------- #
# stop_all
# --------------------------------------------------------------------------- #
class TestStopAll:
    @pytest.mark.parametrize("state", ["not_started", "downloading", "stalled",
                                       "complete", None])
    def test_it_cancels_every_album_not_importing(
            self, s, released, cancelled, state):
        # Whatever the poll made of it -- including nothing at all, which the
        # pause's give-back treats as "keep" -- a stop cancels it.
        from soularr import claims
        claims.track([7])
        grab_list = {7: _entry(7)}
        s.stop_all(s.Backlog([]), grab_list)
        assert 7 not in grab_list
        assert [f["id"] for f in cancelled] == ["f7"]
        assert released == [7]
        assert claims.held() == set()

    def test_it_keeps_an_importing_album(self, s, released, cancelled):
        from soularr import claims
        claims.track([7])
        grab_list = {7: _entry(7, import_state="importing")}
        s.stop_all(s.Backlog([]), grab_list)
        assert 7 in grab_list and cancelled == [] and released == []
        assert claims.held() == {7}

    def test_it_keeps_a_parked_album(self, s, released, cancelled):
        # Any import_state means beets already has it; not stop's to undo.
        from soularr import claims
        claims.track([7])
        grab_list = {7: _entry(7, import_state="failed")}
        s.stop_all(s.Backlog([]), grab_list)
        assert 7 in grab_list and cancelled == []

    def test_it_returns_the_pending_backlog(self, s, released, cancelled):
        from soularr import claims
        claims.track([1, 2])
        backlog = s.Backlog([{"id": 1, "title": "T", "artistName": "A"},
                             {"id": 2, "title": "U", "artistName": "B"}])
        s.stop_all(backlog, {})
        assert sorted(released) == [1, 2]
        assert len(backlog) == 0

    def test_it_releases_only_claims_this_stack_holds(self, s, released, cancelled):
        from soularr import claims
        claims.track([7])
        grab_list = {7: _entry(7), 8: _entry(8)}
        s.stop_all(s.Backlog([]), grab_list)
        assert released == [7]
        assert grab_list == {}          # both still cancelled

    def test_it_records_no_failure(self, s, released, cancelled, monkeypatch):
        from soularr import claims
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(a))
        monkeypatch.setattr(s, "delete_from_wanted",
                            lambda aid, reason=None: accounted.append(aid))
        monkeypatch.setattr(s, "stats_record_grab",
                            lambda *a, **k: accounted.append(a))
        monkeypatch.setattr(s, "block_album_user",
                            lambda *a, **k: accounted.append(a))
        claims.track([7])
        s.stop_all(s.Backlog([]), {7: _entry(7)})
        assert accounted == []

    def test_it_frees_the_peer_load(self, s, released, cancelled, monkeypatch):
        freed = []
        monkeypatch.setattr(s, "_release_album_load", lambda e, album_id=None: freed.append(e["title"]))
        s.stop_all(s.Backlog([]), {7: _entry(7)})
        assert freed == ["T"]

    def test_it_persists_the_grab_list(self, s, released, cancelled, monkeypatch):
        saved = []
        monkeypatch.setattr(s, "save_grab_list_locked",
                            lambda p, g: saved.append(dict(g)))
        s.stop_all(s.Backlog([]), {7: _entry(7)})
        assert saved == [{}]

    def test_nothing_to_stop_writes_nothing(self, s, released, cancelled, monkeypatch):
        saved = []
        monkeypatch.setattr(s, "save_grab_list_locked",
                            lambda p, g: saved.append(dict(g)))
        grab_list = {7: _entry(7, import_state="importing")}
        assert s.stop_all(s.Backlog([]), grab_list) == 0
        assert saved == [] and released == []


class TestStopCancelsConcurrently:
    """Measured live: slskd's cancel call blocks until the transfer winds down,
    3-10s each, and one at a time a stop of 4 albums (~50 files) held the driver
    for 2m23s. The pass issues them concurrently instead."""

    def test_it_cancels_files_in_parallel(self, s, monkeypatch, released):
        import threading
        barrier = threading.Barrier(3, timeout=2)
        broken = []

        def cancel(**k):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                broken.append(k["id"])

        monkeypatch.setattr(s.slskd.transfers, "cancel_download", cancel)
        monkeypatch.setattr(s, "remove_local_file_and_orphans", lambda *a: 0)
        grab_list = {7: _entry(7, files=[
            {"username": "u", "id": f"f{i}", "filename": f"d\\{i}.flac",
             "file_dir": "d"} for i in range(3)])}
        # Serial cancels would each wait for the other two and break the barrier.
        s.stop_all(s.Backlog([]), grab_list)
        assert broken == []
        assert grab_list == {}

    def test_every_cancel_finishes_before_any_claim_is_released(
            self, s, monkeypatch):
        # Releasing first opens a window where another stack claims the album
        # while this one's transfers are still queued at the peer.
        from soularr import claims
        order = []
        monkeypatch.setattr(s, "cancel_and_delete",
                            lambda files, **k: order.append("cancel"))
        monkeypatch.setattr(s, "release_claims_remote",
                            lambda ids: order.append("release") or True)
        claims.track([7, 8])
        s.stop_all(s.Backlog([]), {7: _entry(7), 8: _entry(8)})
        assert order == ["cancel", "release"]


class TestCancelAndDeleteWorkers:
    def test_default_stays_serial(self, s, monkeypatch):
        # Every other caller cancels one album with nobody waiting on it.
        seen = []
        monkeypatch.setattr(s.slskd.transfers, "cancel_download",
                            lambda **k: seen.append(__import__("threading").get_ident()))
        monkeypatch.setattr(s, "remove_local_file_and_orphans", lambda *a: 0)
        files = [{"username": "u", "id": f"f{i}", "filename": f"d\\{i}.flac",
                  "file_dir": "d"} for i in range(3)]
        s.cancel_and_delete(files)
        assert len(set(seen)) == 1

    def test_a_file_is_deleted_only_after_its_cancel(self, s, monkeypatch):
        order = []
        monkeypatch.setattr(s.slskd.transfers, "cancel_download",
                            lambda **k: order.append(("cancel", k["id"])))
        monkeypatch.setattr(s, "remove_local_file_and_orphans",
                            lambda folder, name: order.append(("delete", name)) or 0)
        files = [{"username": "u", "id": f"f{i}", "filename": f"d\\{i}.flac",
                  "file_dir": "d"} for i in range(4)]
        s.cancel_and_delete(files, workers=4)
        for i in range(4):
            assert order.index(("cancel", f"f{i}")) < order.index(("delete", f"{i}.flac"))

    def test_a_failed_cancel_still_deletes_the_rest(self, s, monkeypatch):
        deleted = []

        def cancel(**k):
            if k["id"] == "f1":
                raise RuntimeError("slskd said no")

        monkeypatch.setattr(s.slskd.transfers, "cancel_download", cancel)
        monkeypatch.setattr(s, "remove_local_file_and_orphans",
                            lambda folder, name: deleted.append(name) or 0)
        files = [{"username": "u", "id": f"f{i}", "filename": f"d\\{i}.flac",
                  "file_dir": "d"} for i in range(3)]
        s.cancel_and_delete(files, workers=3)
        assert sorted(deleted) == ["0.flac", "1.flac", "2.flac"]


# --------------------------------------------------------------------------- #
# the driver
# --------------------------------------------------------------------------- #
class TestDriverStops:
    def _stub(self, s, monkeypatch, on_poll=None, polls_before_shutdown=3):
        polls = []

        def fake_poll(g, fg, it, lock):
            polls.append(dict(g))
            if on_poll:
                on_poll(len(polls), g)
            if len(polls) >= polls_before_shutdown:
                s.shutdown_event.set()
            return (False, set(), {aid: "downloading" for aid in g})

        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        monkeypatch.setattr(s.monitor, "_sweep_completed_downloads", lambda why: None)
        return polls

    def _run(self, s, grab_list):
        s.max_active_albums = 2
        s.monitor_downloads_windowed(grab_list, deque([]), [], [], set(), {},
                                     continuous=True)

    def test_a_stop_cancels_a_downloading_album_before_the_poll(
            self, s, monkeypatch, released, cancelled):
        # Before _poll_cycle, so an album cannot finish downloading and be handed
        # to beets in the poll that follows the stop.
        from soularr import claims
        s._status_enabled = True
        s.write_control(s.control_file_path, "stop")
        claims.track([7])
        grab_list = {7: _entry(7)}
        polls = self._stub(s, monkeypatch)
        self._run(s, grab_list)
        assert polls[0] == {}
        assert released == [7]
        assert s.pause_event.is_set()

    def test_a_plain_pause_keeps_a_downloading_album(
            self, s, monkeypatch, released, cancelled):
        # The control: this is exactly what distinguishes a stop from a pause.
        from soularr import claims
        s._status_enabled = True
        s.write_control(s.control_file_path, "pause")
        claims.track([7])
        grab_list = {7: _entry(7)}
        self._stub(s, monkeypatch)
        self._run(s, grab_list)
        assert 7 in grab_list and cancelled == []

    def test_it_catches_an_album_admitted_after_the_stop(
            self, s, monkeypatch, released, cancelled):
        # An admit in progress when the stop lands cannot be interrupted; it
        # inserts into grab_list later, and the owed pass must still get it.
        # stop_is_drained's own tests pin what "in flight" means; here it just
        # reports one admit outstanding until the album has landed.
        s.stop_event.set()
        s.pause_event.set()
        grab_list = {}
        landed = []

        def late_admit(n, g):
            if n == 1:
                g[9] = _entry(9)
                landed.append(9)

        monkeypatch.setattr(s, "stop_is_drained", lambda *a: bool(landed))
        polls = self._stub(s, monkeypatch, on_poll=late_admit)
        self._run(s, grab_list)
        assert 9 not in polls[1]
        assert [f["id"] for f in cancelled] == ["f9"]
        assert not s.stop_event.is_set()

    def test_the_pass_is_retired_once_only_imports_remain(
            self, s, monkeypatch, released, cancelled):
        s.stop_event.set()
        s.pause_event.set()
        grab_list = {7: _entry(7), 8: _entry(8, import_state="importing")}
        self._stub(s, monkeypatch)
        self._run(s, grab_list)
        assert not s.stop_event.is_set()
        assert s.pause_event.is_set()       # retired into an ordinary pause
        assert list(grab_list) == [8]

    def test_the_pass_is_not_retired_while_an_admit_is_in_flight(
            self, s, monkeypatch, released, cancelled):
        s.stop_event.set()
        s.pause_event.set()
        backlog = s.Backlog([{"id": 5, "title": "T", "artistName": "A"}])
        backlog.popleft_batch(1)            # checked out: being searched now
        assert not s.stop_is_drained(backlog, {}, [0], [])
        backlog.release([5])
        assert s.stop_is_drained(backlog, {}, [0], [])
        assert not s.stop_is_drained(backlog, {}, [1], [])
        assert not s.stop_is_drained(backlog, {}, [0], ["future"])
        assert not s.stop_is_drained(backlog, {7: _entry(7)}, [0], [])
        assert s.stop_is_drained(
            backlog, {7: _entry(7, import_state="importing")}, [0], [])


# --------------------------------------------------------------------------- #
# an admit in flight gives up rather than enqueueing into a stop
# --------------------------------------------------------------------------- #
class TestAdmitGivesUpOnStop:
    """Found live: a stop with 32 albums mid-search let every one of them run
    its search to the end, and two enqueued downloads the next pass then had to
    cancel. The stop took four minutes to complete for work nobody wanted."""

    _ALBUM = {"id": 5, "title": "T", "artistName": "A"}

    def test_it_does_not_search_after_a_stop(self, s, monkeypatch):
        searched = []
        monkeypatch.setattr(s, "search_for_album", lambda a: searched.append(a) or True)
        s.stop_event.set()
        assert s._admit_one(dict(self._ALBUM), {}, [], {})[0] == "stopped"
        assert searched == []

    def test_it_does_not_enqueue_a_search_that_finished_after_a_stop(
            self, s, monkeypatch):
        enqueued = []
        monkeypatch.setattr(s, "search_for_album",
                            lambda a: s.stop_event.set() or True)
        monkeypatch.setattr(s, "_match_album", lambda a: {"album": a})
        monkeypatch.setattr(s, "enqueue_plan",
                            lambda p, g, f: enqueued.append(p) or True)
        assert s._admit_one(dict(self._ALBUM), {}, [], {})[0] == "stopped"
        assert enqueued == []

    def test_a_stopped_admit_records_nothing_and_releases_its_claim(
            self, s, monkeypatch, released):
        from soularr import claims
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(a))
        claims.track([5])
        failed_grab, failed_search, no_match_ids = [], [], set()
        assert s._record_admit_outcome("stopped", dict(self._ALBUM), failed_grab,
                                       failed_search, no_match_ids) == 0
        assert accounted == [] and failed_grab == [] and failed_search == []
        assert no_match_ids == set()
        assert released == [5]

    def test_a_plain_pause_still_admits_what_it_already_searched(
            self, s, monkeypatch):
        # The control: pause keeps its documented behaviour.
        monkeypatch.setattr(s, "search_for_album",
                            lambda a: s.pause_event.set() or True)
        monkeypatch.setattr(s, "_match_album", lambda a: {"album": a})
        monkeypatch.setattr(s, "enqueue_plan", lambda p, g, f: True)
        assert s._admit_one(dict(self._ALBUM), {}, [], {})[0] == "queued"
