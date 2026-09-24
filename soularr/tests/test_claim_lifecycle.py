"""
The lease and the pipeline must agree: this stack holds a claim on exactly the
albums it is actually working.

A claim that outlives the work is not a tidiness problem. Seekr's claim SELECT
excludes every live lease INCLUDING the holder's own, and the heartbeat renews
for the life of the daemon, so an album left leased after the stack stopped
working it is wanted, leased, and unreachable by every stack in the fleet --
permanently. Each one also costs a claim slot, so _claim_limit ratchets toward
zero and the stack stops asking for work.

MEASURED on the live fleet 2026-09-04: three stacks holding 8/14/11 leases
while admitting 2/2/1 albums, against a 20-album ceiling and 6,990 albums
wanted.
"""
import pytest

from soularr import claims


@pytest.fixture(autouse=True)
def _reset_claims():
    claims.reset()
    yield
    claims.reset()


def _album(i=1):
    return {"id": i, "title": f"T{i}", "artistName": "A",
            "media": [{"mediumNumber": 1, "tracks": []}]}


def _released(monkeypatch, s):
    """Capture the ids this stack hands back to Seekr."""
    seen = []
    monkeypatch.setattr(s, "release_claims_remote", lambda ids: seen.extend(ids))
    return seen



def _clock(monkeypatch, s):
    """A controllable monotonic clock, so the track grace can be stepped past."""
    now = {"t": 1000.0}
    monkeypatch.setattr(s.time, "monotonic", lambda: now["t"])
    return now


class TestDownloadFailureReleasesTheLease:
    """delete_album: the album stays WANTED, so the lease must go back.

    "Retried from another peer next run" is only true if some stack can claim
    it, and the holder never can.
    """

    def _grab_list(self):
        return {1: {
            "title": "T", "artist": "A", "stall_polls": 1,
            "files": [{"username": "u", "id": "1", "filename": "f", "file_dir": "d",
                       "status": {"state": "InProgress",
                                  "bytesTransferred": 5, "averageSpeed": 0}}],
        }}

    def test_stalled_album_hands_its_lease_back(self, s, mock_slskd, monkeypatch):
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 1
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        released = _released(monkeypatch, s)
        claims.track([1])
        mock_slskd.transfers.get_download.return_value = {
            "state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}

        s.monitor_downloads(self._grab_list(), [])

        assert released == [1]
        assert claims.held() == set()

    def _stall(self, s, mock_slskd, monkeypatch):
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 1
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        mock_slskd.transfers.get_download.return_value = {
            "state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}

    def test_a_refused_release_still_drops_the_local_hold(self, s, mock_slskd,
                                                          monkeypatch):
        """release_claims_remote's documented failure mode is returning False.

        The local hold must go anyway: Seekr's reaper expires the lease on its
        own, but a hold kept here is renewed by the heartbeat for ever, which
        converts a one-interval delay into a permanent strand.
        """
        self._stall(s, mock_slskd, monkeypatch)
        monkeypatch.setattr(s, "release_claims_remote", lambda ids: False)
        claims.track([1])

        s.monitor_downloads(self._grab_list(), [])

        assert claims.held() == set()

    def test_an_unexpected_error_releasing_does_not_kill_the_poll(
            self, s, mock_slskd, monkeypatch):
        """This seam is best-effort: the album has already failed.

        A raise here used to be impossible by contract, which is exactly why
        nothing would have caught it changing.
        """
        self._stall(s, mock_slskd, monkeypatch)

        def boom(ids):
            raise RuntimeError("unexpected")
        monkeypatch.setattr(s, "release_claims_remote", boom)
        claims.track([1])
        failed = []

        s.monitor_downloads(self._grab_list(), failed)

        assert len(failed) == 1          # the album was still accounted
        assert claims.held() == set()

    def test_an_unclaimed_album_costs_no_call(self, s, mock_slskd, monkeypatch):
        """The discrete path and resumed albums hold no lease; don't invent one."""
        s.stalled_speed_threshold = 100
        s.stalled_speed_polls = 1
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        released = _released(monkeypatch, s)
        mock_slskd.transfers.get_download.return_value = {
            "state": "InProgress", "bytesTransferred": 5, "averageSpeed": 0}

        s.monitor_downloads(self._grab_list(), [])

        assert released == []


class TestClaimedButNeverWorkedIsHandedBack:
    """Every path that takes an album OFF this stack's books must free the lease."""

    def test_a_resumed_album_dropped_for_never_starting_frees_its_lease(
            self, s, monkeypatch):
        """monitor._apply_not_started_grace's no-record branch.

        It cancels the transfers and drops the album with "stays wanted,
        re-searched next run" -- so, like every other still-wanted exit, the
        lease has to go with it.
        """
        from collections import deque
        s.not_started_grace_polls = 1
        s.max_admit_retries = 2
        monkeypatch.setattr(s, "cancel_and_delete", lambda files: None)
        released = _released(monkeypatch, s)
        claims.track([1])
        entry = {"files": [{"username": "u", "id": "1", "file_dir": "d",
                            "filename": "f"}], "title": "T", "artist": "A"}

        s._apply_not_started_grace({1: entry}, deque(), [], set(), {}, {},
                                   {1: "not_started"})

        assert released == [1]
        assert claims.held() == set()

    def test_a_claimed_album_the_filter_rejects_is_handed_back(self, s, monkeypatch):
        """_refresh_backlog_once tracks EVERY claimed album, then merges only
        what filter_list passes.

        A denylisted or blocked album is claimed, dropped by the filter, and
        never enters the backlog -- so it is held while nothing works it.
        """
        released = _released(monkeypatch, s)
        keep, drop = _album(1), _album(2)
        monkeypatch.setattr(s, "claim_records", lambda n: [keep, drop])
        monkeypatch.setattr(s, "get_records", lambda **k: [keep, drop])
        monkeypatch.setattr(s, "filter_list", lambda albums:
                            [a for a in albums if a["id"] != 2])
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)
        monkeypatch.setattr(s, "_resolve_stale_failures", lambda *a, **k: None)
        backlog = s.Backlog([])

        s._refresh_backlog_once(backlog, {}, set(), [])

        assert backlog.snapshot_ids() == {1}
        assert released == [2]
        assert claims.held() == {1}


class TestHeartbeatRenewsOnlyLiveWork:
    """The heartbeat is what makes a leaked lease permanent, so it is also the
    right place to make one impossible.

    Renewing every held id unconditionally means any path that forgets to
    release converts a bug into a lease Seekr can never reap. Renewing only what
    the stack is demonstrably working makes that class of bug self-healing.
    """

    def _renewed(self, monkeypatch, s):
        seen = []

        def renew(ids):
            seen.append(set(ids))
            return []
        monkeypatch.setattr(s, "renew_claims_remote", renew)
        return seen

    def test_an_album_no_longer_being_worked_is_released_not_renewed(
            self, s, monkeypatch):
        renewed = self._renewed(monkeypatch, s)
        released = _released(monkeypatch, s)
        now = _clock(monkeypatch, s)
        claims.track([1, 2])
        claims.set_activity_source(lambda: {1})     # 2 is not being worked
        now["t"] += claims.TRACK_GRACE_SECONDS + 1

        claims.heartbeat_once()

        assert renewed == [{1}]
        assert released == [2]
        assert claims.held() == {1}

    def test_a_stale_release_is_not_an_abandonment(self, s, monkeypatch):
        """Abandonment means 'Seekr took it away'; this means 'we finished'.

        Marking it abandoned would make the admission fence refuse the album if
        this stack legitimately re-claimed it later.
        """
        self._renewed(monkeypatch, s)
        _released(monkeypatch, s)
        now = _clock(monkeypatch, s)
        claims.track([2])
        claims.set_activity_source(lambda: set())
        now["t"] += claims.TRACK_GRACE_SECONDS + 1

        claims.heartbeat_once()

        assert not claims.is_abandoned(2)

    def test_an_album_claimed_moments_ago_is_not_reaped(self, s, monkeypatch):
        """There is a real window between claim_records and backlog.merge.

        Without a grace the heartbeat could release an album the refresher is
        still in the middle of queueing -- inventing the very strand it exists
        to prevent, in reverse.
        """
        renewed = self._renewed(monkeypatch, s)
        released = _released(monkeypatch, s)
        _clock(monkeypatch, s)
        claims.track([7])
        claims.set_activity_source(lambda: set())   # not queued yet

        claims.heartbeat_once()

        assert released == []
        assert renewed == [{7}]

    def test_without_an_activity_source_nothing_is_reaped(self, s, monkeypatch):
        """The discrete path registers no source; it must behave exactly as before."""
        renewed = self._renewed(monkeypatch, s)
        released = _released(monkeypatch, s)
        claims.track([1, 2])

        claims.heartbeat_once()

        assert renewed == [{1, 2}]
        assert released == []

    def test_a_broken_activity_source_renews_everything(self, s, monkeypatch):
        """Fail OPEN. Releasing on a source that raised would hand away albums
        this stack is actively downloading."""
        renewed = self._renewed(monkeypatch, s)
        released = _released(monkeypatch, s)
        now = _clock(monkeypatch, s)
        claims.track([1, 2])

        def boom():
            raise RuntimeError("driver gone")
        claims.set_activity_source(boom)
        now["t"] += claims.TRACK_GRACE_SECONDS + 1

        claims.heartbeat_once()

        assert renewed == [{1, 2}]
        assert released == []


class TestTheDriverPublishesWhatItIsWorking:
    """The activity source is inert until the driver registers it."""

    def _drive(self, s, monkeypatch, backlog_albums, grab_list, capture,
               ceiling=5):
        from collections import deque
        s.max_admitted_albums = ceiling
        s.max_transferring_albums = ceiling

        def fake_refill(batch, gl, *a, **k):
            for album in batch:
                gl[album["id"]] = {"title": "T", "artist": "A", "files": []}
            return len(batch)
        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)

        def fake_poll(gl, fg, it, lock):
            capture.append(claims.snapshot_activity())
            s.shutdown_event.set()
            return (False, set(), {})
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.shutdown_event.clear()
        try:
            s.monitor_downloads_windowed(
                grab_list, deque(backlog_albums), [], [], set(),
                {a["id"]: a for a in backlog_albums}, continuous=True)
        finally:
            s.shutdown_event.clear()

    def test_the_source_covers_the_backlog_and_the_in_flight_set(
            self, s, monkeypatch):
        """Pending, admitted and resumed-in-flight are all live work.

        Ceiling 2 with one album already in flight leaves exactly one admit
        slot, so album 1 is admitted and album 2 is still pending when the poll
        reads the source -- covering both halves of the union at once.
        """
        seen = []
        self._drive(s, monkeypatch, [_album(1), _album(2)],
                    {9: {"title": "T", "artist": "A", "files": []}}, seen,
                    ceiling=2)
        assert seen and seen[0] == {1, 2, 9}

    def test_the_source_is_unregistered_when_the_stream_ends(self, s, monkeypatch):
        """A stale closure over a dead run's grab_list would answer for the
        next one -- and a WRONG activity set now releases live claims."""
        self._drive(s, monkeypatch, [_album(1)], {}, [])
        assert claims.snapshot_activity() is None

    def test_an_import_in_flight_counts_as_live_work(self, s, monkeypatch):
        """_import_owned is the other place an album can be genuinely in hand.

        The activity set must err WIDE -- a missed id is a lease released out
        from under a running import, which makes claims.may_import refuse to
        publish files this stack actually finished.
        """
        seen = []
        s._import_owned.add(77)
        try:
            self._drive(s, monkeypatch, [], {}, seen)
        finally:
            s._import_owned.discard(77)
        assert seen and 77 in seen[0]


class TestNoStrandedClaimsInvariant:
    """THE invariant, asserted instead of enumerating exit paths.

        held  subset-of  (backlog pending + checked out)  union  grab_list

    Every individual release site is a place to forget. This says the thing all
    of them are for -- a lease exists only while this stack is working the
    album -- so a NEW exit path that forgets is caught by a test nobody had to
    remember to write. That is the lesson of the fleet phase-4 probe, which
    asserted that claims were disjoint while the WORK was not.
    """

    def _assert_holds(self, s, backlog, grab_list):
        with s.grab_list_lock:
            admitted = set(grab_list)
        stranded = claims.held() - (backlog.snapshot_ids() | admitted)
        assert stranded == set(), (
            f"leases held on albums nothing is working: {sorted(stranded)}")

    @pytest.mark.parametrize("outcome", [
        "no_match", "failed_search", "download_fail", "failed_grab",
    ])
    def test_every_admit_outcome_leaves_no_stranded_lease(
            self, s, monkeypatch, tmp_path, outcome):
        """Each way an admission can end, with a retry budget that does NOT
        remove the album from Seekr -- the case where "stays wanted" is real.
        """
        from collections import deque
        s.denylist_file_path = str(tmp_path / "denylist.json")
        s.failure_file_path = str(tmp_path / "failures.txt")
        s.remove_wanted_on_failure = True
        s.enable_search_denylist = False
        s.max_search_failures = 3            # below threshold: album stays wanted
        s.max_admitted_albums = 5
        s.max_transferring_albums = 5
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "search_was_disrupted", lambda i: False)
        monkeypatch.setattr(s, "delete_from_wanted", lambda i, d: True)
        monkeypatch.setattr(s, "release_claims_remote", lambda ids: True)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)
        monkeypatch.setattr(s, "_admit_one", lambda album, *a: (outcome, album))

        album = _album(1)
        claims.track([1])
        backlog = s.Backlog([album])
        grab_list = {}

        def fake_poll(gl, fg, it, lock):
            s.shutdown_event.set()
            return (False, set(), {})
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.shutdown_event.clear()
        try:
            s.monitor_downloads_windowed(
                grab_list, backlog, [], [], set(), {1: album}, continuous=True)
        finally:
            s.shutdown_event.clear()

        self._assert_holds(s, backlog, grab_list)


class TestCheckedOutIsVisible:
    """An album popped for admission is in neither `pending` nor `admitted`.

    Search -> match -> enqueue takes up to a search timeout each, so a whole
    claimed batch can sit checked out for minutes. Reported as it was, that is
    indistinguishable from a starved stack holding leases on nothing -- which
    is the exact reading that has to be unambiguous, because "leases held with
    no work in hand" is the signature of the strand this file exists to prevent.
    """

    def test_the_status_reports_albums_mid_admission(self, s, monkeypatch):
        from collections import deque
        published = []
        s.max_admitted_albums = 5
        s.max_transferring_albums = 5
        # Admission still in flight when the status is published -- the real
        # case, where a claimed batch is being searched on the pool.
        import threading
        hold = threading.Event()

        def capture(**f):
            published.append(f)
            # Captured with the admits still in flight, so let them finish:
            # otherwise the shutdown drain sits out slow_admit's full 2s.
            hold.set()
        monkeypatch.setattr(s, "update_status", capture)

        def slow_admit(album, *a):
            hold.wait(2)
            return ("queued", album)
        monkeypatch.setattr(s, "_admit_one", slow_admit)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)
        s.enqueue_workers = 4          # pooled, so the admits stay outstanding

        def fake_poll(gl, fg, it, lock):
            s.shutdown_event.set()
            return (False, set(), {})
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        albums = [_album(1), _album(2), _album(3)]
        backlog = s.Backlog(albums)
        s.shutdown_event.clear()
        try:
            s.monitor_downloads_windowed(
                {}, backlog, [], [], set(), {a["id"]: a for a in albums})
        finally:
            hold.set()
            s.shutdown_event.clear()

        assert published, "the driver published no status at all"
        first = published[0]
        assert first.get("checked_out") == 3
        # The point: all three of the existing counts read empty while three
        # albums are genuinely in hand.
        assert (first["pending"], first["admitted"], first["importing"]) == (0, 0, 0)


class TestTheStartupClaimAlsoHandsBackWhatItWillNotWork:
    """collect_wanted_records tracks the WHOLE claim; run_grab_cycle then
    filters, and only the survivors reach the stream.

    Same shape as the refresher's orphan release, on the path that runs once at
    startup -- and startup is when the denylist from the previous run is at its
    fullest, so it is the moment filter_list drops the most. FOUND LIVE on the
    test fleet by the heartbeat backstop ("Releasing 2 lease(s) on album(s)
    this stack is no longer working"), which is what that backstop is for.
    """

    def test_a_claimed_album_the_cycle_filter_drops_is_released(
            self, s, monkeypatch):
        released = _released(monkeypatch, s)
        keep, drop = _album(1), _album(2)
        claims.track([1, 2])
        monkeypatch.setattr(s, "filter_list",
                            lambda albums, in_flight=None:
                            [a for a in albums if a["id"] != 2])
        streamed = {}
        monkeypatch.setattr(s, "grab_most_wanted",
                            lambda albums, in_flight=None, continuous=False:
                            streamed.setdefault("ids", [a["id"] for a in albums]))

        s.run_grab_cycle([keep, drop])

        assert streamed["ids"] == [1]
        assert released == [2]
        assert claims.held() == {1}
