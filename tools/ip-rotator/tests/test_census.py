"""The census must not repeat the error it exists to prevent.

A single probe cannot distinguish a dead endpoint from one that is merely slow
to handshake. That is the whole reason MIN_ATTEMPTS exists, so the zero-success
path has to respect it too.
"""
import io
import contextlib

from census import MIN_ATTEMPTS, classify, report


def rec(ok, bad, last="dead", **extra):
    return dict(success_count=ok, fail_count=bad, last_result=last, **extra)


def test_a_single_failure_is_not_enough_to_call_an_endpoint_dead():
    assert classify(rec(0, 1)) == "PROVISIONAL"


def test_repeated_failure_with_no_success_is_dead():
    assert classify(rec(0, MIN_ATTEMPTS)) == "DEAD"


def test_a_single_success_is_still_provisional():
    assert classify(rec(1, 0, last="ok")) == "PROVISIONAL"


def test_verdict_is_withheld_while_a_lone_failure_is_unconfirmed():
    """The gate keys on PROVISIONAL, so this only holds if 0/1 is provisional.

    Without it the tool prints a confident verdict over a pool where a third of
    the endpoints were written off on one probe each -- the exact false verdict
    that contaminated the first census.
    """
    state = {"endpoints": {
        "solid.example": rec(9, 0, last="ok", exit_ip="203.0.113.1", latency_ewma_ms=50.0),
        "unconfirmed.example": rec(0, 1),
    }}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        report(state, lane_count=1)

    assert "census incomplete" in out.getvalue()
