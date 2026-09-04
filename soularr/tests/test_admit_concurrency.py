"""
How many albums a continuous stream searches at once, and why it is not
search_workers.

In the windowed driver the admit concurrency is `enqueue_workers`: one pool
task per album running the whole search -> match -> enqueue. `search_workers`
only applies to the BATCH path and to the inline refill. Reading the config, the
two look interchangeable and one of them is a much more obvious name for "how
many searches run at once", which is how a fleet ends up doing two.

At enqueue_workers == 1 there is no pool at all and _refill runs INLINE, so the
driver blocks on the whole batch's searches before it can poll again. MEASURED
on the live fleet 2026-09-04: two consecutive poll cycles of 73.4s and 74.1s
against a nominal 5s, during which nothing completed, nothing imported and
nothing was admitted.
"""
from collections import deque

import pytest


def _albums(n):
    return [{"id": i, "title": f"T{i}", "artistName": "A",
             "media": [{"mediumNumber": 1, "tracks": []}]} for i in range(n)]


class TestContinuousModeNeverBlocksThePollLoop:
    def _run(self, s, monkeypatch, continuous):
        used = {"admit_one": 0, "refill": 0}

        def fake_admit_one(album, grab_list, failed_grab, retries):
            used["admit_one"] += 1
            with s.grab_list_lock:
                grab_list[album["id"]] = {"files": []}
            return ("queued", album)

        def fake_refill(batch, grab_list, fg, fs, nm, retries):
            used["refill"] += 1
            for a in batch:
                grab_list[a["id"]] = {"files": []}
            return len(batch)

        def fake_poll(grab_list, fg, it, lock):
            with s.grab_list_lock:
                for aid in list(grab_list):
                    del grab_list[aid]
            if continuous:
                s.shutdown_event.set()
            return (False, set(), {})

        monkeypatch.setattr(s, "_admit_one", fake_admit_one)
        monkeypatch.setattr(s, "_refill", fake_refill)
        monkeypatch.setattr(s, "_poll_cycle", fake_poll)
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list", lambda p, g: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "slskd_available", lambda: True)
        monkeypatch.setattr(s, "check_disk_gate", lambda: False)
        monkeypatch.setattr(s.time, "sleep", lambda n: None)
        albums = _albums(4)
        s.shutdown_event.clear()
        try:
            s.monitor_downloads_windowed(
                {}, deque(albums), [], [], set(),
                {a["id"]: a for a in albums}, continuous=continuous)
        finally:
            s.shutdown_event.clear()
        return used

    def test_a_continuous_stream_configured_with_one_worker_still_pools(
            self, s, monkeypatch):
        """The inline path stalls the 5s poll for the length of a whole batch of
        searches, and a continuous stream never gets a second chance at it."""
        s.max_admitted_albums = 4
        s.max_transferring_albums = 4
        s.enqueue_workers = 1

        used = self._run(s, monkeypatch, continuous=True)

        assert used["refill"] == 0
        assert used["admit_one"] > 0

    def test_the_discrete_path_keeps_the_inline_refill(self, s, monkeypatch):
        """Back-compat: a run-once cycle has no poll cadence to protect, and
        _refill uses search_workers internally there."""
        s.max_admitted_albums = 4
        s.max_transferring_albums = 4
        s.enqueue_workers = 1

        used = self._run(s, monkeypatch, continuous=False)

        assert used["refill"] > 0
        assert used["admit_one"] == 0

    def test_the_floor_never_lowers_a_configured_value(self, s):
        assert s.effective_enqueue_workers(1, continuous=True) == \
            s.CONTINUOUS_MIN_ENQUEUE_WORKERS
        assert s.effective_enqueue_workers(12, continuous=True) == 12
        assert s.effective_enqueue_workers(1, continuous=False) == 1


class TestTheEffectiveConcurrencyIsReported:
    def test_the_stream_says_how_many_albums_it_admits_at_once(
            self, s, monkeypatch, caplog):
        """Nothing in the logs distinguished 2 concurrent searches from 8, and
        the config key that looks like the answer is not the one in force."""
        s.max_admitted_albums = 20
        s.max_transferring_albums = 15
        s.enqueue_workers = 6
        s.search_workers = 3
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
        with caplog.at_level("INFO", logger="soularr"):
            try:
                s.monitor_downloads_windowed(
                    {}, deque(), [], [], set(), {}, continuous=True)
            finally:
                s.shutdown_event.clear()

        line = next((r.getMessage() for r in caplog.records
                     if "admitting" in r.getMessage().lower()
                     and "at a time" in r.getMessage()), None)
        assert line is not None, "the stream never reported its admit concurrency"
        assert "6" in line
