"""
The windowed driver's admission gates must be observable.

The import-backlog and slskd gates log their transitions, but the two window
gates (transferring target / admit ceiling) did not log at all — so when albums
wedged and pinned `transferring` at the target, admission stopped permanently
and NOTHING said so. The backlog refresher thread carried on logging its
wanted-list fetches every interval, so the daemon looked perfectly healthy while
it downloaded nothing for hours.

A transition log is the wrong instrument here: a full window is the gate's whole
purpose and it opens and shuts constantly, so transitions are noise. The signal
is the gate staying shut over an UNCHANGED in-flight set — healthy saturation
always turns over as albums finish.
"""
import logging
import threading
from collections import deque

import pytest


@pytest.fixture
def driver(s, monkeypatch):
    """Run monitor_downloads_windowed for a bounded number of polls."""
    monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
    monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
    monkeypatch.setattr(s, "slskd_available", lambda: True)
    monkeypatch.setattr(s, "update_status", lambda **k: None)
    monkeypatch.setattr(s.time, "sleep", lambda n: None)
    s.max_admitted_albums = 20
    s.max_transferring_albums = 10
    s.max_active_albums = 0
    s._status_enabled = False
    return s


def _entry(i):
    return {"title": f"T{i}", "artist": "A", "files": [], "reserved_users": []}


def _run(s, monkeypatch, grab_list, polls, state="downloading", churn=False):
    """Drive `polls` poll cycles with every album reporting `state`."""
    event = threading.Event()
    count = {"n": 0}

    def fake_poll(gl, fg, it, lock):
        count["n"] += 1
        if churn:
            # Simulate turnover: an album finishes and a new one takes its slot.
            done = next(iter(gl))
            gl.pop(done)
            gl[1000 + count["n"]] = _entry(1000 + count["n"])
        if count["n"] >= polls:
            event.set()
        return True, set(), {aid: state for aid in gl}

    monkeypatch.setattr(s, "_poll_cycle", fake_poll)
    s.monitor_downloads_windowed(
        grab_list, deque(), [], [], set(), {}, shutdown_event=event,
        continuous=True,
    )


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING and "Admission has been gated" in r.getMessage()]


class TestStuckWindowWarning:
    def test_silent_below_the_threshold(self, driver, monkeypatch, caplog):
        s = driver
        grab_list = {i: _entry(i) for i in range(10)}
        with caplog.at_level(logging.INFO, logger="soularr"):
            _run(s, monkeypatch, grab_list, polls=s._STUCK_WINDOW_POLLS - 1)
        assert _warnings(caplog) == []

    def test_warns_once_past_the_threshold(self, driver, monkeypatch, caplog):
        s = driver
        grab_list = {i: _entry(i) for i in range(10)}
        with caplog.at_level(logging.INFO, logger="soularr"):
            _run(s, monkeypatch, grab_list, polls=s._STUCK_WINDOW_POLLS + 40)
        warned = _warnings(caplog)
        assert len(warned) == 1, "the warning must latch, not repeat every poll"
        assert "10/10 albums transferring" in warned[0], (
            "the message must name the gate that is actually binding"
        )
        assert "A - T0" in warned[0], "and the albums holding it"

    def test_a_busy_but_moving_window_stays_quiet(self, driver, monkeypatch, caplog):
        # A saturated window is normal. As long as albums turn over, there is
        # nothing to report however long it stays full.
        s = driver
        grab_list = {i: _entry(i) for i in range(10)}
        with caplog.at_level(logging.INFO, logger="soularr"):
            _run(s, monkeypatch, grab_list,
                 polls=s._STUCK_WINDOW_POLLS * 3, churn=True)
        assert _warnings(caplog) == [], (
            "turnover means the window is working; it must not warn"
        )

    def test_names_the_ceiling_gate_when_that_is_the_binder(
            self, driver, monkeypatch, caplog):
        # 20 admitted with only 5 transferring: the ceiling binds, not the
        # transferring target, and the message must say so.
        s = driver
        grab_list = {i: _entry(i) for i in range(20)}
        event = threading.Event()
        count = {"n": 0}

        def fake_poll(gl, fg, it, lock):
            count["n"] += 1
            if count["n"] >= s._STUCK_WINDOW_POLLS + 1:
                event.set()
            # Only 5 of the 20 are moving bytes.
            return True, set(), {aid: ("downloading" if aid < 5 else "not_started")
                                 for aid in gl}

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace",
                            lambda *a, **k: None)
        with caplog.at_level(logging.INFO, logger="soularr"):
            s.monitor_downloads_windowed(
                grab_list, deque(), [], [], set(), {}, shutdown_event=event,
                continuous=True,
            )
        warned = _warnings(caplog)
        assert len(warned) == 1
        assert "20/20 albums admitted" in warned[0]

    def test_recovers_and_can_warn_again(self, driver, monkeypatch, caplog):
        # After the window frees and re-wedges, a second episode must be
        # reported — the latch is per-episode, not per-process.
        s = driver
        grab_list = {i: _entry(i) for i in range(10)}
        event = threading.Event()
        count = {"n": 0}
        limit = s._STUCK_WINDOW_POLLS

        def fake_poll(gl, fg, it, lock):
            count["n"] += 1
            if count["n"] == limit + 5:
                # One album finishes and another takes its slot: the in-flight
                # set changes (resetting the counter) while the window stays
                # full, so the gate closes again on a DIFFERENT set of albums.
                gl.pop(next(iter(gl)))
                gl[999] = _entry(999)
            if count["n"] >= limit * 2 + 20:
                event.set()
            return True, set(), {aid: "downloading" for aid in gl}

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        with caplog.at_level(logging.INFO, logger="soularr"):
            s.monitor_downloads_windowed(
                grab_list, deque(), [], [], set(), {}, shutdown_event=event,
                continuous=True,
            )
        assert len(_warnings(caplog)) == 2

    def test_an_slskd_outage_is_not_blamed_on_the_window(
            self, driver, monkeypatch, caplog):
        # While slskd is down admission is off by design and the in-flight set
        # cannot change, so the gate tracking must be cleared — otherwise a long
        # outage surfaces as a spurious "the same albums are holding the window"
        # warning the moment slskd returns, blaming the wrong thing.
        s = driver
        grab_list = {i: _entry(i) for i in range(10)}
        event = threading.Event()
        count = {"n": 0}
        outage = s._STUCK_WINDOW_POLLS + 30
        monkeypatch.setattr(s, "slskd_available", lambda: count["n"] > outage)

        def fake_poll(gl, fg, it, lock):
            count["n"] += 1
            if count["n"] >= outage + 20:
                event.set()
            return True, set(), {aid: "downloading" for aid in gl}

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        with caplog.at_level(logging.INFO, logger="soularr"):
            s.monitor_downloads_windowed(
                grab_list, deque(), [], [], set(), {}, shutdown_event=event,
                continuous=True,
            )
        assert _warnings(caplog) == [], (
            "the outage reports itself; the window gate must not also claim it"
        )

    def test_the_gate_still_warns_after_slskd_recovers(
            self, driver, monkeypatch, caplog):
        # The counterpart: once slskd is back and the window is genuinely stuck,
        # the warning must still arrive — the reset delays it, it does not
        # suppress it.
        s = driver
        grab_list = {i: _entry(i) for i in range(10)}
        event = threading.Event()
        count = {"n": 0}
        outage = 30
        monkeypatch.setattr(s, "slskd_available", lambda: count["n"] > outage)

        def fake_poll(gl, fg, it, lock):
            count["n"] += 1
            if count["n"] >= outage + s._STUCK_WINDOW_POLLS + 10:
                event.set()
            return True, set(), {aid: "downloading" for aid in gl}

        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        with caplog.at_level(logging.INFO, logger="soularr"):
            s.monitor_downloads_windowed(
                grab_list, deque(), [], [], set(), {}, shutdown_event=event,
                continuous=True,
            )
        assert len(_warnings(caplog)) == 1
