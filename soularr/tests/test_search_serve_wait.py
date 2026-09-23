"""
Counted-but-unserved search responses get longer to arrive than growing ones.

MEASURED on the test stack 2026-09-23: "Massive Attack Mezzanine" went terminal
reporting responseCount=100 and slskd served NONE of them within the 10s settle
window. _run_search correctly raised SearchDisrupted (not a miss), but that cost
the album a whole claim/search round. The 2026-09-02 measurement had the payload
arriving 1.2s after terminal; this one took longer than 10s.

So while NOTHING has been served yet, the wait runs to SERVE_WAIT_SECONDS; once
responses start arriving, the original 10s grow-then-stop rule applies. A search
slskd never serves still ends as a disruption, just later.
"""
import configparser

import pytest


class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def sleep(self, seconds=0):
        self.now += seconds


@pytest.fixture
def clock(s, monkeypatch):
    cfg = configparser.ConfigParser()
    cfg["Search Settings"] = {"maximum_peer_queue": "50", "minimum_peer_upload_speed": "0"}
    s.config = cfg
    c = _Clock()
    monkeypatch.setattr(s.time, "time", c.time)
    monkeypatch.setattr(s.time, "sleep", c.sleep)
    return c


def _populated():
    return [{"username": "u1", "uploadSpeed": 1, "hasFreeUploadSlot": True,
             "files": [{"filename": "d\\01 - A.flac"}]},
            {"username": "u2", "uploadSpeed": 1, "hasFreeUploadSlot": True,
             "files": [{"filename": "e\\01 - A.flac"}]}]


def _search(s, mock_slskd, serve_at, clock):
    """slskd goes terminal at once with responseCount=2 and serves nothing
    until `serve_at` seconds later (None = never)."""
    mock_slskd.searches.search_text.return_value = {"id": "sid"}
    mock_slskd.searches.state.return_value = {
        "state": "Completed, ResponseLimitReached", "responseCount": 2}
    start = {}

    def responses(_sid):
        start.setdefault("t", clock.now)
        if serve_at is not None and clock.now - start["t"] >= serve_at:
            return _populated()
        return []

    mock_slskd.searches.search_responses.side_effect = responses
    return start


def test_a_payload_arriving_after_ten_seconds_is_still_harvested(s, mock_slskd, clock):
    _search(s, mock_slskd, serve_at=20, clock=clock)
    results = s._run_search("Massive Attack Mezzanine", search_timeout=15000)
    assert results is not None and len(results) == 2


def test_a_payload_never_served_is_still_a_disruption(s, mock_slskd, clock):
    start = _search(s, mock_slskd, serve_at=None, clock=clock)
    with pytest.raises(s.SearchDisrupted):
        s._run_search("Massive Attack Mezzanine", search_timeout=15000)
    waited = clock.now - start["t"]
    assert s.SERVE_WAIT_SECONDS <= waited <= s.SERVE_WAIT_SECONDS + 2


def test_a_quick_payload_is_not_held_up(s, mock_slskd, clock):
    start = _search(s, mock_slskd, serve_at=1, clock=clock)
    assert len(s._run_search("q", search_timeout=15000)) == 2
    assert clock.now - start["t"] <= 3
