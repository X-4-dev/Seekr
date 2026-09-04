"""
Claiming is driven by DEMAND, not by a timer.

The refresher's interval was the only thing that put work in the backlog, so a
stack's throughput was capped at one window per interval no matter how fast it
actually finished albums -- 200 poll cycles with everything completing instantly
still admitted exactly one window. Live, all three stacks sat at pending=0 with
1-2 albums in flight against a window of 20 and 6,990 albums wanted.

The refresher keeps the half only it can do -- reading the whole wanted list to
find what LEFT the queue -- on its own interval, because that read is expensive
and its answer does not change quickly.
"""
import threading

import pytest

from soularr import claims, registration


@pytest.fixture(autouse=True)
def _clean(monkeypatch, s):
    claims.reset()
    monkeypatch.setattr(registration, "has_joined", lambda: True)
    s.claim_wake_event.clear()
    s.reset_claim_backoff()
    yield
    claims.reset()
    s.claim_wake_event.clear()
    s.reset_claim_backoff()


def _album(i):
    return {"id": i, "title": f"T{i}", "artistName": "A",
            "media": [{"mediumNumber": 1, "tracks": []}]}


class TestTheDriverAsksForWorkWhenItRunsOut:
    def _drive(self, s, monkeypatch, backlog_albums, ceiling=5):
        from collections import deque
        s.max_admitted_albums = ceiling
        s.max_transferring_albums = ceiling
        monkeypatch.setattr(s, "_refill", lambda *a, **k: 0)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)

        def fake_poll(gl, fg, it, lock):
            s.shutdown_event.set()
            return (False, set(), {})
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        s.shutdown_event.clear()
        try:
            s.monitor_downloads_windowed(
                {}, deque(backlog_albums), [], [], set(),
                {a["id"]: a for a in backlog_albums}, continuous=True)
        finally:
            s.shutdown_event.clear()

    def test_an_empty_backlog_and_a_free_window_asks_for_more(self, s, monkeypatch):
        self._drive(s, monkeypatch, [])
        assert s.claim_wake_event.is_set()

    def test_a_backlog_that_fills_the_window_asks_for_nothing(self, s, monkeypatch):
        """Signalling on every poll regardless would make the claim loop a
        busy loop against Seekr, which is what the interval was protecting."""
        self._drive(s, monkeypatch, [_album(i) for i in range(9)], ceiling=2)
        assert not s.claim_wake_event.is_set()


class TestTheClaimLoopTopsTheBacklogUp:
    def _setup(self, s, monkeypatch, claimed):
        monkeypatch.setattr(s, "claim_records", lambda n: list(claimed))
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)

    def test_a_wake_claims_straight_into_the_backlog(self, s, monkeypatch):
        """No wanted-list fetch on this path: the claim response IS the work."""
        fetched = []
        monkeypatch.setattr(s, "get_records",
                            lambda **k: fetched.append(1) or [])
        self._setup(s, monkeypatch, [_album(1), _album(2)])
        backlog = s.Backlog([])

        added = s.claim_on_demand(backlog, {}, set(), [])

        assert added == 2
        assert backlog.snapshot_ids() == {1, 2}
        assert claims.held() == {1, 2}
        assert fetched == []

    def test_an_empty_claim_backs_off_before_asking_again(self, s, monkeypatch):
        """Seekr's queue can be empty or entirely leased elsewhere. Without a
        backoff the driver signals every 5s poll and the loop asks for ever."""
        calls = []
        monkeypatch.setattr(s, "claim_records", lambda n: calls.append(n) or [])
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)
        backlog = s.Backlog([])

        s.claim_on_demand(backlog, {}, set(), [])
        s.claim_on_demand(backlog, {}, set(), [])
        s.claim_on_demand(backlog, {}, set(), [])

        assert len(calls) == 1

    def test_the_backoff_elapses(self, s, monkeypatch):
        calls = []
        monkeypatch.setattr(s, "claim_records", lambda n: calls.append(n) or [])
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)
        now = {"t": 100.0}
        monkeypatch.setattr(s.time, "monotonic", lambda: now["t"])
        backlog = s.Backlog([])

        s.claim_on_demand(backlog, {}, set(), [])
        now["t"] += s.CLAIM_EMPTY_BACKOFF_SECONDS + 1
        s.claim_on_demand(backlog, {}, set(), [])

        assert len(calls) == 2

    def test_a_successful_claim_is_not_backed_off(self, s, monkeypatch):
        """Work available means ask again as soon as the window frees."""
        calls = []

        def claim(n):
            calls.append(n)
            return [_album(len(calls))]
        monkeypatch.setattr(s, "claim_records", claim)
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)
        backlog = s.Backlog([])

        s.claim_on_demand(backlog, {}, set(), [])
        s.claim_on_demand(backlog, {}, set(), [])

        assert len(calls) == 2

    def test_a_zero_limit_makes_no_call_at_all(self, s, monkeypatch):
        """A full window must not even reach Seekr."""
        calls = []
        monkeypatch.setattr(s, "claim_records", lambda n: calls.append(n) or [])
        monkeypatch.setattr(s, "_claim_limit", lambda: 0)

        assert s.claim_on_demand(s.Backlog([]), {}, set(), []) == 0
        assert calls == []


class TestTheClaimLoopThread:
    def test_it_claims_on_a_wake_and_stops_on_shutdown(self, s, monkeypatch):
        claimed = threading.Event()

        def fake_claim(*a, **k):
            claimed.set()
            return 1
        monkeypatch.setattr(s, "claim_on_demand", fake_claim)
        stop = threading.Event()
        t = threading.Thread(
            target=s._claim_loop,
            args=(s.Backlog([]), {}, set(), [], stop, 60),
            daemon=True)
        t.start()
        try:
            s.claim_wake_event.set()
            assert claimed.wait(5), "a wake did not produce a claim"
        finally:
            stop.set()
            s.claim_wake_event.set()
            t.join(timeout=5)
        assert not t.is_alive()

    def test_a_failing_claim_does_not_kill_the_loop(self, s, monkeypatch):
        """Seekr blips must cost one interval, never the stack's ability to
        ever ask for work again."""
        attempts = []

        def boom(*a, **k):
            attempts.append(1)
            raise ConnectionError("seekr down")
        monkeypatch.setattr(s, "claim_on_demand", boom)
        stop = threading.Event()
        t = threading.Thread(
            target=s._claim_loop,
            args=(s.Backlog([]), {}, set(), [], stop, 0.05),
            daemon=True)
        t.start()
        try:
            deadline = threading.Event()
            deadline.wait(0.5)
        finally:
            stop.set()
            s.claim_wake_event.set()
            t.join(timeout=5)
        assert len(attempts) > 1
        assert not t.is_alive()


class TestThroughputIsNoLongerCappedByTheRefreshInterval:
    """The measurement that started all of this.

    A deep wanted queue, a window of 20, and a pipeline where every album
    completes on the poll after it is admitted. Before the demand path this
    admitted exactly ONE window in 200 polls, because only the refresher put
    work in the backlog and its interval had not elapsed.

    The claim loop's own thread is exercised by TestTheClaimLoopThread; here the
    wake is serviced inline, on the poll, so the result measures the pipeline
    rather than the scheduler. (Threading it made the test measure which thread
    won the GIL: the driver spins with time.sleep patched out, so the claim
    thread got scheduled once in 60 polls.)
    """

    def test_a_fast_pipeline_streams_far_more_than_one_window(self, s, monkeypatch):
        s.max_admitted_albums = 20
        s.max_transferring_albums = 20
        # Enough admit workers that the POOL is never the bottleneck -- this
        # test is about where work comes from, not how fast it is admitted
        # (that is test_admit_concurrency's subject).
        s.enqueue_workers = 20
        s.wanted_refresh_interval = 0     # no refresher at all: demand only

        supply = {"next": 0}

        def claim(limit):
            out = [_album(supply["next"] + i) for i in range(limit)]
            supply["next"] += limit
            return out
        monkeypatch.setattr(s, "claim_records", claim)
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)
        monkeypatch.setattr(s, "release_claims_remote", lambda ids: True)
        # A real (tiny) poll interval: the admit pool needs to actually be
        # scheduled, and a no-op sleep lets the driver spin so hard that
        # the test measures the GIL instead of the pipeline.
        real_sleep = s.time.sleep      # bind BEFORE patching: soularr.time IS
        monkeypatch.setattr(              # the stdlib module, so patching it
            s.time, "sleep", lambda n: real_sleep(0.002))  # would self-recurse

        # The continuous stream admits on the pool, so _admit_one is the seam
        # (not _refill, which only runs on the inline path a continuous stream
        # no longer takes).
        def fake_admit_one(album, gl, failed_grab, retries):
            with s.grab_list_lock:
                gl[album["id"]] = {"title": "T", "artist": "A", "files": []}
            return ("queued", album)
        monkeypatch.setattr(s, "_admit_one", fake_admit_one)

        backlog = s.Backlog([])
        polls = {"n": 0}

        def fake_poll(gl, fg, it, lock):
            polls["n"] += 1
            # Every admitted album finishes: the fastest possible pipeline.
            for aid in list(gl):
                claims.release_if_held([aid])
                del gl[aid]
            # Service the wake exactly as _claim_loop does.
            if s.claim_wake_event.is_set():
                s.claim_wake_event.clear()
                s.claim_on_demand(backlog, gl, set(), [])
            if polls["n"] >= 60:
                s.shutdown_event.set()
            return (False, set(), {})
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)

        s.shutdown_event.clear()
        try:
            admitted = s.monitor_downloads_windowed(
                {}, backlog, [], [], set(), {}, continuous=True)
        finally:
            s.shutdown_event.clear()

        print(f"POLLS={polls['n']} ADMITTED={admitted}")
        # The old behaviour had a HARD ceiling of one window -- 20 albums -- no
        # matter how many polls ran or how fast they completed, because only the
        # refresher's interval could add work. Several windows is therefore
        # something the timer-driven code could not reach at any speed, while
        # staying well clear of how many admits the pool happens to resolve per
        # poll on a given machine.
        assert admitted > 5 * s.max_admitted_albums, (
            f"only {admitted} admitted in {polls['n']} polls -- the backlog is "
            f"still being refilled on a timer")
