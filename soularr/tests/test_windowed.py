"""Tests for the Phase 1 demand-driven download window: _release_album_load,
the not-started grace, the windowed monitor driver, and the cli dispatch."""
import time
import threading
from collections import deque

import pytest


# --------------------------------------------------------------------------- #
# _release_album_load
# --------------------------------------------------------------------------- #
class TestReleaseAlbumLoad:
    def test_decrements_single(self, s):
        s.user_load = {"u": 2}
        s._release_album_load({"reserved_users": ["u"]})
        assert s.user_load["u"] == 1

    def test_decrements_multi_with_multiplicity(self, s):
        # The same peer reserved twice (multi-disk) must be decremented twice.
        s.user_load = {"u": 3, "v": 1}
        s._release_album_load({"reserved_users": ["u", "u", "v"]})
        assert s.user_load["u"] == 1
        assert s.user_load["v"] == 0

    def test_noop_without_reserved_users(self, s):
        # Entries persisted by older versions carry no reserved_users -> load untouched.
        s.user_load = {"u": 2}
        s._release_album_load({"files": []})
        assert s.user_load["u"] == 2

    def test_floors_at_zero(self, s):
        s.user_load = {"u": 0}
        s._release_album_load({"reserved_users": ["u"]})
        assert s.user_load["u"] == 0


# --------------------------------------------------------------------------- #
# _apply_not_started_grace
# --------------------------------------------------------------------------- #
class TestApplyNotStartedGrace:
    def _entry(self, **extra):
        return {
            "files": [{"username": "u", "id": "1", "file_dir": "d", "filename": "f"}],
            "reserved_users": ["u"], "title": "T", "artist": "A", **extra,
        }

    def test_increments_below_grace(self, s, monkeypatch):
        s.not_started_grace_polls = 3
        grab = {1: self._entry()}
        s._apply_not_started_grace(grab, deque(), [], set(), {1: {"id": 1}}, {}, {1: "not_started"})
        assert grab[1]["not_started_polls"] == 1
        assert 1 in grab

    def test_resets_when_started(self, s):
        s.not_started_grace_polls = 3
        grab = {1: self._entry(not_started_polls=2)}
        s._apply_not_started_grace(grab, deque(), [], set(), {1: {"id": 1}}, {}, {1: "downloading"})
        assert grab[1]["not_started_polls"] == 0

    def test_reclaims_releases_and_readmits(self, s, monkeypatch):
        s.not_started_grace_polls = 1
        s.max_admit_retries = 2
        cancelled = []
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: cancelled.append(files))
        s.user_load = {"u": 1}
        album = {"id": 1}
        grab = {1: self._entry(admit_retries=0)}
        backlog = deque()
        retries = {}
        s._apply_not_started_grace(grab, backlog, [], set(), {1: album}, retries, {1: "not_started"})
        assert 1 not in grab               # reclaimed
        assert cancelled                   # transfers cancelled
        assert s.user_load["u"] == 0       # reservation released
        assert list(backlog) == [album]    # re-queued
        assert retries == {1: 1}           # retry count bumped

    def test_accounts_as_miss_when_retries_exhausted(self, s, monkeypatch):
        s.not_started_grace_polls = 1
        s.max_admit_retries = 0
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(a["id"]))
        album = {"id": 1}
        grab = {1: self._entry(admit_retries=0)}
        failed, nm, backlog = [], set(), deque()
        s._apply_not_started_grace(grab, backlog, failed, nm, {1: album}, {}, {1: "not_started"})
        assert 1 not in grab
        assert accounted == [1]            # treated like a no_match
        assert nm == {1}
        assert [a["id"] for a in failed] == [1]
        assert list(backlog) == []         # not re-queued

    def test_resumed_album_without_record_just_dropped(self, s, monkeypatch):
        # An in-flight-resumed album (no albums_by_id entry, no stored record) that
        # never starts is cancelled and dropped, not re-queued or accounted.
        s.not_started_grace_polls = 1
        s.max_admit_retries = 2
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(1))
        entry = {"files": [{"username": "u", "id": "1", "file_dir": "d", "filename": "f"}],
                 "title": "T", "artist": "A"}  # no reserved_users, no "album"
        grab = {1: entry}
        backlog = deque()
        s._apply_not_started_grace(grab, backlog, [], set(), {}, {}, {1: "not_started"})
        assert 1 not in grab
        assert list(backlog) == []
        assert accounted == []


# --------------------------------------------------------------------------- #
# _resolve_window (Phase 4.1)
# --------------------------------------------------------------------------- #
class TestResolveWindow:
    def test_off_is_a_zero_pair_not_none(self, s):
        """Always a (ceiling, target) pair, never None.

        The old None-or-tuple return meant every caller had to write
        `window if window is not None else (0, 0)` -- both production call
        sites did exactly that -- and one that forgot got a TypeError on
        unpacking. (0, 0) carries the same information (both ceilings ARE
        zero when windowing is off), so nothing is lost by making the shape
        constant. Callers test `ceiling > 0`.
        """
        s.max_active_albums = 0
        s.max_admitted_albums = 0
        s.max_transferring_albums = 0
        assert s._resolve_window() == (0, 0)

    def test_it_is_always_unpackable(self, s):
        """The property the old signature broke."""
        for active, admitted, transferring in (
                (0, 0, 0), (3, 0, 0), (9, 4, 2), (0, 4, 0)):
            s.max_active_albums = active
            s.max_admitted_albums = admitted
            s.max_transferring_albums = transferring
            ceiling, target = s._resolve_window()
            assert isinstance(ceiling, int) and isinstance(target, int)

    def test_lone_max_active_maps_ceiling_eq_target(self, s):
        # Phase 1 back-compat: a lone max_active_albums maps to ceiling == target,
        # so the transferring constraint never binds tighter than the ceiling.
        s.max_active_albums = 3
        s.max_admitted_albums = 0
        s.max_transferring_albums = 0
        assert s._resolve_window() == (3, 3)

    def test_admitted_takes_precedence_over_active(self, s):
        s.max_active_albums = 9
        s.max_admitted_albums = 4
        s.max_transferring_albums = 2
        assert s._resolve_window() == (4, 2)

    def test_unset_transferring_target_fills_to_ceiling(self, s):
        s.max_active_albums = 0
        s.max_admitted_albums = 4
        s.max_transferring_albums = 0
        assert s._resolve_window() == (4, 4)


# --------------------------------------------------------------------------- #
# monitor_downloads_windowed
# --------------------------------------------------------------------------- #
class TestImportingCounts:
    """_importing_counts / _import_backlogged — the numbers the admit ceiling and
    the import-backlog valve are computed from."""

    def _grab(self, *entries):
        return {i: e for i, e in enumerate(entries)}

    def test_splits_journaled_from_active(self, s):
        now = 1000.0
        grab = self._grab(
            {"files": []},                                                    # downloading
            {"import_state": "importing", "import_started_at": now + 1},      # this run
            {"import_state": "importing", "import_started_at": now - 1},      # residual
            {"import_state": "importing"},                                    # unstamped
        )
        total, journaled, active = s._importing_counts(grab, now)
        assert (total, journaled, active) == (4, 3, 1)

    def test_stamp_exactly_at_run_start_counts_as_active(self, s):
        # The boundary is >=, not >: an import launched in the same instant the run
        # began is this run's work, not a residual.
        now = 1000.0
        grab = self._grab({"import_state": "importing", "import_started_at": now})
        assert s._importing_counts(grab, now)[2] == 1

    def test_backlogged_only_at_or_above_a_positive_ceiling(self, s):
        assert s._import_backlogged(1, 2) is False
        assert s._import_backlogged(2, 2) is True
        assert s._import_backlogged(3, 2) is True

    def test_ceiling_of_zero_is_never_backlogged(self, s):
        # A live config reload can turn windowing off mid-run, making ceiling 0.
        # `active >= 0` is vacuously true, which would log a nonsensical "backlog at
        # 0 album(s) (>= the 0 admit ceiling)" and send an operator hunting a beets
        # stall that does not exist.
        assert s._import_backlogged(0, 0) is False
        assert s._import_backlogged(5, 0) is False


class TestMonitorDownloadsWindowed:
    def _albums(self, n):
        return [{"id": i, "title": f"T{i}", "artistName": "A",
                 "media": [{"mediumNumber": 1, "tracks": []}]} for i in range(n)]

    def test_window_never_exceeds_max_and_drains(self, s, monkeypatch):
        s.max_active_albums = 2
        albums = self._albums(5)
        peak = {"v": 0}

        def fake_refill(batch, grab_list, failed_grab, failed_search, no_match_ids, retries):
            for a in batch:
                grab_list[a["id"]] = {"files": [], "title": a["title"], "artist": "A"}
            peak["v"] = max(peak["v"], len(grab_list))
            return len(batch)

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            # Complete one album per cycle to free a slot.
            if grab_list:
                del grab_list[next(iter(grab_list))]
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert peak["v"] <= 2     # window cap respected
        assert admitted == 5      # every album streamed through

    def test_in_flight_seeds_window_then_refills(self, s, monkeypatch):
        s.max_active_albums = 2
        albums = self._albums(2)  # ids 0,1
        in_flight = {9: {"files": [], "title": "old", "artist": "A"}}
        admit_batches = []

        def fake_refill(batch, grab_list, failed_grab, failed_search, no_match_ids, retries):
            admit_batches.append([a["id"] for a in batch])
            for a in batch:
                grab_list[a["id"]] = {"files": []}
            return len(batch)

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            if grab_list:
                del grab_list[next(iter(grab_list))]
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        grab = dict(in_flight)
        s.monitor_downloads_windowed(grab, deque(albums), [], [], set(), {a["id"]: a for a in albums})
        # First cycle: window already holds 1 in-flight album, so only 1 slot free.
        assert admit_batches[0] == [0]

    def test_exits_immediately_when_nothing_to_do(self, s, monkeypatch):
        s.max_active_albums = 2
        called = {"refill": 0, "poll": 0}

        def fake_refill(*a, **k):
            called["refill"] += 1
            return 0

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            called["poll"] += 1
            return (False, set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        admitted = s.monitor_downloads_windowed({}, deque(), [], [], set(), {})
        assert admitted == 0
        # One poll cycle, then exit (backlog and grab_list both empty).
        assert called["poll"] == 1
        assert called["refill"] == 0  # nothing in backlog to admit

    def test_residual_importing_album_does_not_wedge_exit(self, s, monkeypatch):
        # Phase 4.8 regression: an orphaned album left marked "importing" (e.g. its
        # startup recovery hit an unexpected exception) seeds grab_list but is SKIPPED
        # by _poll_cycle and removed by no thread this run. The non-continuous windowed
        # driver must still drain and exit — counting only non-importing albums as in
        # flight — instead of polling forever waiting for grab_list to empty.
        s.max_active_albums = 2
        called = {"poll": 0}

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            # Mimic _poll_cycle: never touch the importing album (it's skipped).
            called["poll"] += 1
            return (False, set(), {})

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        grab = {7: {"import_state": "importing", "files": [], "title": "T", "artist": "A"}}
        # Would hang forever before the fix (grab_list never empties).
        admitted = s.monitor_downloads_windowed(grab, deque(), [], [], set(), {})
        assert admitted == 0
        assert called["poll"] == 1          # one poll, then exit
        assert 7 in grab                    # left journaled for next-start recovery

    def test_importing_albums_do_not_consume_ceiling_slots(self, s, monkeypatch):
        # The admit ceiling caps what is admitted to SLSKD at once. An album
        # journaled "importing" has already finished every one of its transfers and
        # is waiting on the serialised beets tail, so it loads slskd not at all —
        # counting it held a download slot for the whole import, and a burst of
        # completions queued behind beets shrank the live window by exactly the
        # number of albums waiting to be tagged.
        s.max_active_albums = 2
        albums = self._albums(2)
        admit_batches = []

        def fake_refill(batch, grab_list, failed_grab, failed_search, no_match_ids, retries):
            admit_batches.append([a["id"] for a in batch])
            for a in batch:
                grab_list[a["id"]] = {"files": [], "title": a["title"], "artist": "A"}
            return len(batch)

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            # Mimic _poll_cycle: importing albums are skipped, never removed here.
            for aid in [k for k, v in grab_list.items()
                        if v.get("import_state") != "importing"]:
                del grab_list[aid]
            return (False, set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        # One album already occupying grab_list purely as an import in flight.
        grab = {9: {"import_state": "importing", "files": [], "title": "imp", "artist": "A"}}
        s.monitor_downloads_windowed(
            grab, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        # The importing album does not eat a slot: the full ceiling of 2 is free.
        assert admit_batches[0] == [0, 1]

    def test_import_backlog_pauses_admission_at_the_ceiling(self, s, monkeypatch):
        # Excluding importing albums from the ceiling removes the only thing that
        # applied backpressure when the (serialised) beets tail stops draining, so
        # the backlog itself is bounded: once it reaches a full window, admission
        # pauses rather than downloading until the disk fills.
        s.max_active_albums = 2
        albums = self._albums(2)
        admit_batches = []

        def fake_refill(batch, grab_list, failed_grab, failed_search, no_match_ids, retries):
            admit_batches.append([a["id"] for a in batch])
            for a in batch:
                grab_list[a["id"]] = {"files": []}
            return len(batch)

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            return (False, set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        # A wedged beets: the backlog already sits at the ceiling. The stamp has to
        # be in the future because the driver captures run_started_at AFTER this
        # fixture is built, and the valve is evaluated in the top-up before the first
        # poll — so there is no "realistic past" value that reads as live here. The
        # >= boundary itself is pinned directly in TestImportingCounts below.
        launched_at = time.time() + 60
        grab = {i: {"import_state": "importing", "files": [],
                    "import_started_at": launched_at} for i in (8, 9)}
        admitted = s.monitor_downloads_windowed(
            grab, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert admit_batches == []   # nothing admitted while the tail is backlogged
        assert admitted == 0

    def test_orphaned_importing_residuals_do_not_engage_the_valve(self, s, monkeypatch):
        # The valve meters imports actually in progress. An album a prior run left
        # journaled "importing", not yet re-driven by the orphan pass, is owned by
        # no thread — counting it would let a few stale residuals stop admission
        # until they cleared (a re-drive restamps it, and from then on it counts).
        # They are told apart by import_started_at: this run's launches stamp a
        # time after the run began, residuals carry an older one (or none at all).
        s.max_active_albums = 2
        albums = self._albums(2)
        admit_batches = []

        def fake_refill(batch, grab_list, failed_grab, failed_search, no_match_ids, retries):
            admit_batches.append([a["id"] for a in batch])
            for a in batch:
                grab_list[a["id"]] = {"files": []}
            return len(batch)

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            for aid in [k for k, v in grab_list.items()
                        if v.get("import_state") != "importing"]:
                del grab_list[aid]
            return (False, set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        # Two residuals at the ceiling — one stamped by a long-past run, one from a
        # version that never stamped at all. Neither is live work.
        grab = {
            8: {"import_state": "importing", "files": [], "import_started_at": 1.0},
            9: {"import_state": "importing", "files": []},
        }
        s.monitor_downloads_windowed(
            grab, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        # Admission proceeds: the residuals are not in-progress imports.
        assert admit_batches[0] == [0, 1]

    def test_tail_draining_mid_poll_does_not_abandon_the_backlog(self, s, monkeypatch):
        # The valve is evaluated in the top-up, BEFORE the poll; the exit check runs
        # after it. In the cycle where the import tail drains, the two disagree —
        # and batching makes that cycle likely, because one `beet import` resolves
        # every album it carries at once. Reusing the pre-poll value at the exit made
        # the driver break with a non-empty backlog and a completely free window.
        s.max_active_albums = 1
        albums = self._albums(1)
        admit_batches = []

        def fake_refill(batch, grab_list, failed_grab, failed_search, no_match_ids, retries):
            admit_batches.append([a["id"] for a in batch])
            for a in batch:
                grab_list[a["id"]] = {"files": []}
            return len(batch)

        def fake_poll(grab_list, failed_grab, import_threads, lock):
            # The batch finishes: its import thread pops the album from grab_list
            # partway through this very poll.
            for aid in [k for k, v in grab_list.items()
                        if v.get("import_state") == "importing"]:
                del grab_list[aid]
            # Whatever the freed window then admits completes on its next poll, so
            # the driver can reach its exit. Without this the admitted album sits in
            # grab_list forever, `active` never goes false, and the loop never ends —
            # the test hung rather than failing.
            for aid in [k for k, v in grab_list.items()
                        if v.get("import_state") != "importing"]:
                del grab_list[aid]
                break
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        # One importing album against a ceiling of 1 — the valve is engaged at the
        # top-up, then the album drains during the poll.
        grab = {9: {"import_state": "importing", "files": [],
                    "import_started_at": time.time() + 60}}
        admitted = s.monitor_downloads_windowed(
            grab, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        # The freed window must be used, not abandoned.
        assert admit_batches == [[0]], "backlog abandoned after the tail drained"
        assert admitted == 1

    def test_transferring_target_gates_admission(self, s, monkeypatch):
        # Phase 4.1: with a ceiling of 4 and a transferring target of 2, admission
        # fills to the ceiling first, pauses once >= 2 albums are downloading even
        # though admitted < 4, then resumes when transferring drops and a slot frees
        # — and never exceeds the ceiling.
        import threading
        s.max_admitted_albums = 4
        s.max_transferring_albums = 2
        albums = self._albums(10)
        batches = []           # batch size admitted per cycle (only when refill runs)
        peak = {"v": 0}

        def fake_refill(batch, grab_list, fg, fs, nm, retries):
            for a in batch:
                grab_list[a["id"]] = {"files": [], "title": a["title"], "artist": "A"}
            batches.append(len(batch))
            peak["v"] = max(peak["v"], len(grab_list))
            return len(batch)

        ev = threading.Event()
        # (completions_before_classify, downloading_count) per poll cycle.
        script = iter([(0, 4), (0, 4), (3, 1)])

        def fake_poll(grab_list, fg, it, lock):
            try:
                complete, n = next(script)
            except StopIteration:
                ev.set()  # stop after the scripted cycles
                return (bool(grab_list), set(), {})
            for aid in list(grab_list.keys())[:complete]:
                del grab_list[aid]
            ids = list(grab_list.keys())
            state = {aid: ("downloading" if i < n else "not_started")
                     for i, aid in enumerate(ids)}
            return (bool(grab_list), set(), state)

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums},
            shutdown_event=ev,
        )
        # Cycle 1 fills to the ceiling (4); cycles 2-3 admit nothing (4 >= target 2);
        # once 3 complete and only 1 is transferring, admission resumes with 3 more.
        assert batches == [4, 3]
        assert peak["v"] == 4   # never exceeded the ceiling

    def test_completed_album_not_counted_as_transferring(self, s, monkeypatch):
        # Regression (Phase 4.1): a just-completed album is classified "downloading"
        # by _poll_cycle (no InProgress files left) and recorded in state_by_id, but
        # is imported and removed from grab_list before _poll_cycle returns — so it
        # lingers in state_by_id with state "downloading". It must NOT inflate the
        # transferring count, or refill would wrongly pause on phantom transfers.
        # Here ceiling=4, target=2. Cycle 1 admits 4. In cycle 2 all 4 finish:
        # state_by_id reports them all "downloading" but grab_list is emptied. If the
        # phantoms were counted (4 >= 2) refill would stall and the run would deadlock
        # on a non-empty backlog; correctly excluding them lets refill resume.
        import threading
        s.max_admitted_albums = 4
        s.max_transferring_albums = 2
        albums = self._albums(8)
        batches = []

        def fake_refill(batch, grab_list, fg, fs, nm, retries):
            for a in batch:
                grab_list[a["id"]] = {"files": [], "title": a["title"], "artist": "A"}
            batches.append(len(batch))
            return len(batch)

        ev = threading.Event()
        # (completions, downloading_count_reported_for_completed) per cycle. The
        # completed ids are deleted from grab_list AFTER their state is recorded,
        # faithfully reproducing _poll_cycle's classify-then-delete ordering.
        script = iter([0, 4])

        def fake_poll(grab_list, fg, it, lock):
            try:
                complete = next(script)
            except StopIteration:
                ev.set()
                return (bool(grab_list), set(), {})
            # Record EVERY current album as "downloading" first (mirrors a completed
            # album classifying as "downloading"), then delete the completed ones.
            state = {aid: "downloading" for aid in list(grab_list.keys())}
            for aid in list(grab_list.keys())[:complete]:
                del grab_list[aid]
            return (bool(grab_list), set(), state)

        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums},
            shutdown_event=ev,
        )
        # Cycle 1 admits 4. Cycle 2: all 4 complete (state_by_id says "downloading"
        # x4 but grab_list is now empty), so transferring resolves to 0 < target and
        # the next top-up admits the remaining 4. Phantom counting would give [4].
        assert batches == [4, 4]

    def test_shutdown_event_stops_admission(self, s, monkeypatch):
        import threading
        s.max_active_albums = 2
        albums = self._albums(3)
        ev = threading.Event()
        ev.set()  # already shutting down
        refilled = []
        monkeypatch.setattr(s, "_refill",
                            lambda *a, **k: refilled.append(1) or 0)
        monkeypatch.setattr(s, "_poll_cycle",
                            lambda grab_list, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}, shutdown_event=ev
        )
        assert refilled == []  # admission skipped while shutting down


# --------------------------------------------------------------------------- #
# _record_admit_outcome (Phase 4.4 shared accounting helper)
# --------------------------------------------------------------------------- #
class TestRecordAdmitOutcome:
    def test_queued_returns_one_no_side_effects(self, s):
        fg, fs, nm = [], [], set()
        assert s._record_admit_outcome("queued", {"id": 1}, fg, fs, nm) == 1
        assert fg == [] and fs == [] and nm == set()

    def test_failed_search_recorded(self, s):
        fg, fs, nm = [], [], set()
        a = {"id": 1}
        assert s._record_admit_outcome("failed_search", a, fg, fs, nm) == 0
        # nm: excluded from re-claim until the next refresh (F-10, 2026-09-28).
        assert fs == [a] and fg == [] and nm == {1}

    def test_no_match_records_failed_grab_and_no_match_id(self, s):
        fg, fs, nm = [], [], set()
        a = {"id": 7}
        assert s._record_admit_outcome("no_match", a, fg, fs, nm) == 0
        assert fg == [a] and nm == {7} and fs == []

    def test_download_fail_only_marks_no_match_id(self, s):
        # enqueue_plan already appended to failed_grab and accounted it.
        fg, fs, nm = [], [], set()
        assert s._record_admit_outcome("download_fail", {"id": 7}, fg, fs, nm) == 0
        assert fg == [] and nm == {7}

    def test_worker_crash_records_and_accounts(self, s, monkeypatch):
        accounted = []
        monkeypatch.setattr(s, "account_failed_album", lambda a: accounted.append(a["id"]))
        fg, fs, nm = [], [], set()
        a = {"id": 3}
        assert s._record_admit_outcome("failed_grab", a, fg, fs, nm) == 0
        assert fg == [a] and nm == {3} and accounted == [3]


# --------------------------------------------------------------------------- #
# save_grab_list_locked (Phase 4.4 snapshot-under-lock serialization)
# --------------------------------------------------------------------------- #
class TestSaveGrabListLocked:
    def test_writes_an_independent_deepcopy(self, s, monkeypatch):
        captured = {}
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: captured.update(path=p, snap=g))
        grab = {1: {"files": [{"id": "a"}], "title": "T"}}
        s.save_grab_list_locked("/tmp/g.json", grab)
        assert captured["path"] == "/tmp/g.json"
        # Equal by value...
        assert captured["snap"] == grab
        # ...but a deep copy: mutating the original's nested dict must not change it.
        grab[1]["files"][0]["id"] = "CHANGED"
        assert captured["snap"][1]["files"][0]["id"] == "a"


# --------------------------------------------------------------------------- #
# Pooled enqueue (Phase 4.4): enqueue_workers > 1 runs admission on a background
# pool that overlaps polling, bounded by the ceiling via pending_enqueues.
# --------------------------------------------------------------------------- #
class TestPooledEnqueue:
    def _albums(self, n):
        return [{"id": i, "title": f"T{i}", "artistName": "A",
                 "media": [{"mediumNumber": 1, "tracks": []}]} for i in range(n)]

    def test_workers_one_uses_inline_refill(self, s, monkeypatch):
        # enqueue_workers == 1 => no pool; the inline _refill path runs.
        s.max_active_albums = 2
        s.enqueue_workers = 1
        albums = self._albums(3)
        refill_calls = {"n": 0}

        def fake_refill(batch, grab_list, fg, fs, nm, retries):
            refill_calls["n"] += 1
            for a in batch:
                grab_list[a["id"]] = {"files": []}
            return len(batch)

        def fake_poll(grab_list, fg, it, lock):
            if grab_list:
                del grab_list[next(iter(grab_list))]
            return (bool(grab_list), set(), {})

        # _admit_one must NOT be used on the inline path.
        monkeypatch.setattr(s, "_admit_one", lambda *a, **k: pytest.fail("inline path must not call _admit_one"))
        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums}
        )
        assert refill_calls["n"] >= 1
        assert admitted == 3

    def test_pooled_streams_every_album_and_accounts(self, s, monkeypatch):
        # enqueue_workers > 1 => the pool drives admission via _admit_one; every
        # album is streamed through and accounting (queued vs miss) is preserved.
        s.max_admitted_albums = 3
        s.max_transferring_albums = 3
        s.enqueue_workers = 3
        albums = self._albums(6)

        def fake_admit_one(album, grab_list, failed_grab, retries):
            aid = album["id"]
            # ids 4,5 are misses; the rest are queued (insert under the lock, like
            # the real enqueue_plan).
            if aid >= 4:
                return "no_match", album
            with s.grab_list_lock:
                grab_list[aid] = {"files": []}
            return "queued", album

        def fake_poll(grab_list, fg, it, lock):
            if grab_list:
                del grab_list[next(iter(grab_list))]
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s, "_admit_one", fake_admit_one)
        monkeypatch.setattr(s, "_refill", lambda *a, **k: pytest.fail("pooled path must not call _refill"))
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        failed_grab, failed_search, no_match_ids = [], [], set()
        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), failed_grab, failed_search, no_match_ids,
            {a["id"]: a for a in albums},
        )
        assert admitted == 4                       # ids 0-3 queued
        assert no_match_ids == {4, 5}              # ids 4,5 accounted as misses
        assert {a["id"] for a in failed_grab} == {4, 5}

    def test_pooled_window_never_exceeds_ceiling(self, s, monkeypatch):
        # The ceiling counts in-flight admits (pending_enqueues), so the number of
        # albums simultaneously admitted-or-being-admitted never exceeds it.
        s.max_admitted_albums = 2
        s.max_transferring_albums = 2
        s.enqueue_workers = 4          # more workers than the ceiling
        albums = self._albums(8)
        peak = {"v": 0}
        peak_lock = threading.Lock()
        inflight = {"v": 0}

        def fake_admit_one(album, grab_list, failed_grab, retries):
            with peak_lock:
                inflight["v"] += 1
                peak["v"] = max(peak["v"], inflight["v"])
            try:
                with s.grab_list_lock:
                    grab_list[album["id"]] = {"files": []}
                return "queued", album
            finally:
                with peak_lock:
                    inflight["v"] -= 1

        def fake_poll(grab_list, fg, it, lock):
            # Count admitted (in grab_list) toward the peak too.
            with peak_lock:
                peak["v"] = max(peak["v"], inflight["v"] + len(grab_list))
            if grab_list:
                del grab_list[next(iter(grab_list))]
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s, "_admit_one", fake_admit_one)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums},
        )
        assert admitted == 8
        assert peak["v"] <= 2          # ceiling honoured counting in-flight admits

    def test_pooled_admit_overlaps_polling(self, s, monkeypatch):
        # A slow admit (blocked) does not stall the poll loop: the poll keeps cycling
        # while the admit is in flight, proving admission runs off the poll thread.
        s.max_admitted_albums = 2
        s.max_transferring_albums = 2
        s.enqueue_workers = 2
        albums = self._albums(1)
        admit_started = threading.Event()
        release = threading.Event()
        polls_during_admit = {"n": 0}

        def fake_admit_one(album, grab_list, failed_grab, retries):
            admit_started.set()
            release.wait(timeout=10)
            with s.grab_list_lock:
                grab_list[album["id"]] = {"files": []}
            return "queued", album

        def fake_poll(grab_list, fg, it, lock):
            if admit_started.is_set() and not release.is_set():
                polls_during_admit["n"] += 1
                if polls_during_admit["n"] >= 3:
                    release.set()   # let the admit finish after a few polls
            if grab_list:
                del grab_list[next(iter(grab_list))]
            return (bool(grab_list), set(), {})

        monkeypatch.setattr(s, "_admit_one", fake_admit_one)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)

        admitted = s.monitor_downloads_windowed(
            {}, deque(albums), [], [], set(), {a["id"]: a for a in albums},
        )
        assert admitted == 1
        assert polls_during_admit["n"] >= 1   # poll cycled while the admit was blocked


# --------------------------------------------------------------------------- #
# grab_most_wanted dispatch
# --------------------------------------------------------------------------- #
class TestWindowedDispatch:
    def _patch_batch(self, s, monkeypatch, windowed_sink):
        monkeypatch.setattr(s, "grab_most_wanted_windowed",
                            lambda albums, in_flight=None: windowed_sink.append(1))
        monkeypatch.setattr(s, "search_and_queue", lambda albums: ({}, [], []))
        monkeypatch.setattr(s, "trim_memory", lambda: None)
        monkeypatch.setattr(s, "log_grab_summary", lambda g, f: None)
        monkeypatch.setattr(s, "monitor_downloads", lambda g, f: None)
        monkeypatch.setattr(s, "deduplicate_failed_grab", lambda f: f)
        monkeypatch.setattr(s, "log_failures", lambda fs, fg: None)
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = False

    def test_dispatches_to_windowed_when_enabled(self, s, monkeypatch):
        s.max_active_albums = 2
        s.per_artist_search = False
        captured = {}
        monkeypatch.setattr(s, "grab_most_wanted_windowed",
                            lambda albums, in_flight=None, continuous=False: captured.update(a=albums, i=in_flight) or 0)
        s.grab_most_wanted([{"id": 1}], {2: {"x": 1}})
        assert captured["a"] == [{"id": 1}]
        assert captured["i"] == {2: {"x": 1}}

    def test_batch_path_when_window_disabled(self, s, monkeypatch):
        s.max_active_albums = 0
        windowed = []
        self._patch_batch(s, monkeypatch, windowed)
        s.grab_most_wanted([{"id": 1}], None)
        assert windowed == []

    def test_max_admitted_enables_windowed_path(self, s, monkeypatch):
        # Phase 4.1: max_admitted_albums > 0 enables the windowed path on its own,
        # even with max_active_albums left at 0.
        s.max_active_albums = 0
        s.max_admitted_albums = 4
        s.per_artist_search = False
        captured = {}
        monkeypatch.setattr(s, "grab_most_wanted_windowed",
                            lambda albums, in_flight=None, continuous=False: captured.update(a=albums) or 0)
        s.grab_most_wanted([{"id": 1}], None)
        assert captured["a"] == [{"id": 1}]

    def test_per_artist_uses_batch_even_with_admitted_set(self, s, monkeypatch):
        # The per-artist exclusion (Phase 4.7 deferred) applies to the 4.1 ceiling too.
        s.max_active_albums = 0
        s.max_admitted_albums = 4
        s.per_artist_search = True
        windowed = []
        self._patch_batch(s, monkeypatch, windowed)
        s.grab_most_wanted([{"id": 1}], None)
        assert windowed == []

    def test_per_artist_uses_batch_even_with_window_set(self, s, monkeypatch):
        # Per-artist windowing is deferred to Phase 4.7 — never use the windowed path.
        s.max_active_albums = 2
        s.per_artist_search = True
        windowed = []
        self._patch_batch(s, monkeypatch, windowed)
        s.grab_most_wanted([{"id": 1}], None)
        assert windowed == []


# --------------------------------------------------------------------------- #
# grab_most_wanted_windowed accounting
# --------------------------------------------------------------------------- #
class TestGrabMostWantedWindowed:
    def test_download_failures_purged_not_no_matches(self, s, monkeypatch):
        s.max_active_albums = 2
        s.enable_search_denylist = False
        s.enable_download_blocklist = True
        s.remove_wanted_on_failure = True

        # Simulate the monitor: a no-match (id 1, already accounted) and a genuine
        # download failure (id 2) both end up in failed_grab; only id 1 is a no-match.
        def fake_windowed(grab_list, backlog, failed_grab, failed_search, no_match_ids, abi, shutdown_event=None, continuous=False):
            failed_grab.append({"id": 1, "title": "n", "artistName": "A"})
            no_match_ids.add(1)
            failed_grab.append({"id": 2, "title": "d", "artistName": "A"})
            return 0

        monkeypatch.setattr(s, "monitor_downloads_windowed", fake_windowed)
        monkeypatch.setattr(s, "deduplicate_failed_grab", lambda f: f)
        monkeypatch.setattr(s, "log_failures", lambda fs, fg: None)
        purged = {}
        monkeypatch.setattr(s, "purge_exhausted_download_albums",
                            lambda failed: purged.update(ids=[a["id"] for a in failed]))
        rc = s.grab_most_wanted_windowed([{"id": 1}, {"id": 2}], None)
        # Only the genuine download failure (id 2) is purged; the no-match (id 1) was
        # already accounted at match time and must not be re-processed here.
        assert purged["ids"] == [2]
        assert rc == 2  # len(failed_search)=0 + len(failed_grab)=2


# --------------------------------------------------------------------------- #
# Full windowed pipeline: real _refill -> _match_album -> enqueue_plan ->
# _poll_cycle -> completion -> refill, mocking only the slskd boundary. Guards
# against regressions the per-piece tests can't catch (e.g. an album being
# re-admitted from backlog after it completes, the window cap being exceeded, or
# search_cache/user_load leaking across the stream).
# --------------------------------------------------------------------------- #
class TestWindowedPipelineEndToEnd:
    def _album(self, aid):
        return {"id": aid, "title": f"T{aid}", "artistName": "Artist",
                "releaseDate": "2020-01-01",
                "media": [{"mediumNumber": 1, "tracks": [{"title": "t1"}]}]}

    def test_streams_every_album_exactly_once_within_window(self, s, mock_slskd, monkeypatch):
        s.max_active_albums = 2
        s.search_workers = 1
        s.allowed_filetypes = ["flac"]

        # Real _refill traced to assert each album is admitted exactly once.
        refilled = []
        orig_refill = s._refill
        monkeypatch.setattr(
            s, "_refill",
            lambda batch, *a, **k: refilled.extend(x["id"] for x in batch) or orig_refill(batch, *a, **k),
        )

        # search_for_album seeds the per-album search_cache (as the real one does).
        def fake_search(album):
            s.search_cache[album["id"]] = {
                "u": {"flac": ("dir",), "uploadSpeed": 10, "hasFreeUploadSlot": True}
            }
            return True
        monkeypatch.setattr(s, "search_for_album", fake_search)
        monkeypatch.setattr(
            s, "_collect_candidates",
            # A folder PER ALBUM. With every album stubbed to the same "dir" the
            # cross-album folder guard (H4) correctly refused to admit two albums
            # into one download folder — which this test is not about: it is about
            # window mechanics, and five real albums would not share a folder.
            lambda album, tracks, results, ft, pf: [
                ("u", {"files": [{"filename": "song.flac"}]}, f"dir{album['id']}", 0.9)],
        )
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        counter = {"n": 0}

        def fake_enqueue(username, files, file_dir, album_id=None):
            counter["n"] += 1
            return [{"filename": files[0]["filename"], "id": str(counter["n"]),
                     "username": username, "file_dir": file_dir, "size": 1}]
        monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)

        # Every admitted album reports all files Completed, Succeeded on its first
        # poll, so a slot frees each cycle and the window refills.
        def fake_status(files, index=None):
            for f in files:
                f["status"] = {"state": "Completed, Succeeded",
                               "bytesTransferred": 1, "size": 1, "averageSpeed": 1}
            return True
        monkeypatch.setattr(s, "slskd_download_status", fake_status)
        monkeypatch.setattr(s, "downloads_all_done", lambda files: (True, None))
        monkeypatch.setattr(s, "process_completed_album", lambda data, failed, **_: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "stats_record_grab", lambda *a, **k: None)

        albums = [self._album(i) for i in range(5)]
        grab, failed_grab, failed_search, no_match_ids = {}, [], [], set()
        admitted = s.monitor_downloads_windowed(
            grab, deque(albums), failed_grab, failed_search, no_match_ids,
            {a["id"]: a for a in albums},
        )
        assert admitted == 5
        assert sorted(refilled) == [0, 1, 2, 3, 4]   # each admitted exactly once
        assert grab == {}                            # fully drained
        assert failed_grab == [] and failed_search == [] and no_match_ids == set()
        assert s.search_cache == {}                  # cache cleaned up per album
        # user_load decremented on every completion (no monotonic leak).
        assert all(v == 0 for v in s.user_load.values())


class TestWindowCounts:
    """F-07 (config drive 2026-09-28): /api/status showed transferring >
    admitted for a poll, because an album that moved to "importing" was still
    counted as transferring from an earlier read."""

    def test_an_importing_album_is_not_transferring(self, s):
        grab = {1: {}, 2: {"import_state": "importing", "import_started_at": 10},
                3: {}}
        states = {1: "downloading", 2: "downloading", 3: "queued", 4: "downloading"}
        total, importing, active, transferring = s._window_counts(grab, 5, states)
        assert (total, importing, active, transferring) == (3, 1, 1, 1)
        assert transferring <= total - importing
