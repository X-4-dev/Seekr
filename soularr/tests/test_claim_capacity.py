"""
_claim_limit must be the SAME number the driver uses to decide how many albums
it can admit right now.

The two used to be computed from different inputs and disagreed in both
directions. The admit ceiling deliberately excludes albums in the beets tail --
they hold no slskd slot -- while _claim_limit counted every held lease, tail
included, so a stack with a full import tail asked Seekr for nothing while the
driver had a window of free slots. Nothing could catch that: each number was
right about its own question and no test asked them the same one.
"""
import pytest

from soularr import claims, registration


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    claims.reset()
    monkeypatch.setattr(registration, "has_joined", lambda: True)
    yield
    claims.reset()


@pytest.fixture
def window(s):
    """A 20/15 window, the shipped production shape."""
    s.max_admitted_albums = 20
    s.max_transferring_albums = 15
    s.max_albums_per_run = 0
    s.pause_event.clear()
    s.disk_pause_event.clear()
    s.clear_window_snapshot()
    yield
    s.clear_window_snapshot()


class TestClaimLimitTracksTheDriversFreeCapacity:
    def test_the_import_tail_does_not_consume_claim_capacity(self, s, window):
        """15 albums downloaded and waiting on beets, 2 still downloading.

        The ceiling meters slskd slots, and an importing album holds none, so
        the driver has 18 free. Counting the tail made this 3.
        """
        claims.track(range(17))
        s.publish_window_snapshot(admitted=2, transferring=2, pending=0,
                                  importing=15, import_backlogged=False)
        assert s._claim_limit() == 18

    def test_albums_already_queued_are_not_claimed_twice(self, s, window):
        """Pending backlog is capacity already spoken for."""
        claims.track(range(6))
        s.publish_window_snapshot(admitted=2, transferring=2, pending=4,
                                  importing=0, import_backlogged=False)
        assert s._claim_limit() == 14

    def test_a_full_transferring_target_stops_claiming(self, s, window):
        """The driver admits nothing while at the target, so claiming would
        hoard albums a another stack could start."""
        claims.track(range(15))
        s.publish_window_snapshot(admitted=15, transferring=15, pending=0,
                                  importing=0, import_backlogged=False)
        assert s._claim_limit() == 0

    def test_a_backlogged_import_tail_stops_claiming(self, s, window):
        s.publish_window_snapshot(admitted=0, transferring=0, pending=0,
                                  importing=20, import_backlogged=True)
        assert s._claim_limit() == 0

    def test_max_albums_per_run_still_only_lowers(self, s, window):
        s.max_albums_per_run = 3
        s.publish_window_snapshot(admitted=0, transferring=0, pending=0,
                                  importing=0, import_backlogged=False)
        assert s._claim_limit() == 3

    def test_a_pause_is_still_zero(self, s, window):
        s.publish_window_snapshot(admitted=0, transferring=0, pending=0,
                                  importing=0, import_backlogged=False)
        s.pause_event.set()
        try:
            assert s._claim_limit() == 0
        finally:
            s.pause_event.clear()


class TestFallbackWhenTheDriverIsNotPublishing:
    def test_no_snapshot_uses_the_ceiling_minus_held(self, s, window):
        """The discrete path runs no windowed driver, so nothing publishes."""
        claims.track(range(5))
        assert s._claim_limit() == 15

    def test_a_stale_snapshot_is_not_trusted(self, s, window, monkeypatch):
        """A driver that stopped publishing (wedged poll, stream exited) must
        not leave _claim_limit quoting a window that no longer exists."""
        now = {"t": 500.0}
        monkeypatch.setattr(s.time, "monotonic", lambda: now["t"])
        claims.track(range(5))
        s.publish_window_snapshot(admitted=0, transferring=0, pending=0,
                                  importing=0, import_backlogged=False)
        assert s._claim_limit() == 20
        now["t"] += s.WINDOW_SNAPSHOT_MAX_AGE_SECONDS + 1
        assert s._claim_limit() == 15          # back to ceiling - held


class TestAdmissionClosedStopsClaiming:
    """The driver knows two reasons to stop admitting that _claim_limit cannot
    see: slskd being down, and shutdown. Claiming through either leases albums
    to a stack that cannot search for them."""

    def test_a_closed_window_claims_nothing(self, s, window):
        s.publish_window_snapshot(admission_open=False, admitted=0,
                                  transferring=0, pending=0, importing=0,
                                  import_backlogged=False)
        assert s._claim_limit() == 0


class TestInFlightAdmitsConsumeCapacity:
    """An album submitted to the admit pool is capacity already spent.

    It is in NEITHER grab_list (the enqueue has not landed) nor the backlog (it
    was popped), so a snapshot that reports only those two says the window is
    empty while it is in fact full of albums being searched. _claim_limit then
    offers the whole ceiling again on every poll.

    MEASURED on the test fleet: a stack with a 50-album ceiling reached 56 live
    leases inside ten minutes -- over-claiming exactly the way design D4 says
    starves the other stack.
    """

    def test_the_published_window_counts_admits_in_flight(self, s, monkeypatch,
                                                          window):
        import threading
        from collections import deque
        s.enqueue_workers = 4
        hold = threading.Event()

        def slow_admit(album, *a):
            hold.wait(2)
            return ("queued", album)
        monkeypatch.setattr(s, "_admit_one", slow_admit)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)

        def fake_poll(gl, fg, it, lock):
            s.shutdown_event.set()
            return (False, set(), {})
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        # Capture as published: the stream clears the snapshot when it ends.
        published = []
        real_publish = s.publish_window_snapshot

        def capture(**f):
            published.append(f)
            # Captured with the admits still in flight, so let them finish:
            # otherwise the shutdown drain sits out slow_admit's full 2s.
            hold.set()
            return real_publish(**f)
        monkeypatch.setattr(s, "publish_window_snapshot", capture)

        albums = [{"id": i, "title": f"T{i}", "artistName": "A",
                   "media": []} for i in range(6)]
        s.shutdown_event.clear()
        try:
            s.monitor_downloads_windowed(
                {}, deque(albums), [], [], set(),
                {a["id"]: a for a in albums})
        finally:
            hold.set()
            s.shutdown_event.clear()

        assert published, "the driver published no window snapshot"
        snapshot = published[0]
        # Six albums popped and submitted; none resolved. The window has 14 of
        # its 20 slots left, not 20.
        assert snapshot["admitted"] == 6
