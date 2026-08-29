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


def render(state, lane_count=1):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        report(state, lane_count=lane_count)
    return out.getvalue()


def test_a_collision_is_reported_even_when_one_half_is_not_usable():
    """The live bel-01 / bel-stream pair was invisible for exactly this reason.

    Both sat on 203.0.113.10, but bel-stream was MOSTLY-DEAD, and the collision
    report only looked at usable classes -- so the one collision the duplicate
    check exists to catch was the one the census could not show.
    """
    state = {"endpoints": {
        "flaky.example": rec(6, 13, last="ok", exit_ip="203.0.113.10"),
        "mostly-dead.example": rec(4, 15, last="dead", exit_ip="203.0.113.10"),
    }}
    text = render(state)

    assert "203.0.113.10  x2" in text
    assert "flaky.example" in text
    assert "mostly-dead.example" in text


def test_the_collision_count_matches_the_hosts_it_lists():
    """Count and host list must come from one grouping, or they can disagree."""
    state = {"endpoints": {
        "a.example": rec(9, 0, last="ok", exit_ip="203.0.113.9"),
        "b.example": rec(9, 0, last="ok", exit_ip="203.0.113.9"),
        "c.example": rec(0, 9, last="dead", exit_ip="203.0.113.9"),
    }}
    text = render(state)

    assert "203.0.113.9  x3" in text
    for host in ("a.example", "b.example", "c.example"):
        assert host in text


def test_a_one_probe_block_is_called_out_because_it_does_not_hold_the_verdict():
    """BLOCKED short-circuits MIN_ATTEMPTS and is not PROVISIONAL.

    So a single transient 429 both shrinks the pool and lets the tool conclude.
    The precedence is deliberate; being silent about it is not.
    """
    state = {"endpoints": {
        "solid.example": rec(9, 0, last="ok", exit_ip="203.0.113.1", latency_ewma_ms=50.0),
        "blocked-once.example": rec(0, 1, last="blocked"),
    }}
    text = render(state)

    assert "called BLOCKED on fewer than 3 attempts" in text
    assert "blocked-once.example" in text
    assert "census incomplete" in text,         "one 429 must not let the tool conclude over an unmeasured endpoint"


def test_an_incomplete_census_still_says_where_it_is_heading():
    """Reading "incomplete" after an overnight soak and learning nothing else
    wastes the night. The provisional call says whether to keep waiting or to
    start rethinking lane_count -- clearly marked as not a verdict."""
    state = {"endpoints": {
        f"e{i}.example": rec(9, 0, last="ok", exit_ip=f"203.0.113.{i}",
                             latency_ewma_ms=50.0) for i in range(9)
    }}
    state["endpoints"]["thin.example"] = rec(1, 0, last="ok", exit_ip="203.0.113.99")
    text = render(state, lane_count=4)

    assert "census incomplete" in text
    assert "still short of 3 probes" in text
    assert "Provisional" in text and "NOT a verdict" in text
    assert "comfortable" in text, "9 usable IPs against lane_count 4"


def test_a_complete_census_gives_a_plain_verdict():
    state = {"endpoints": {
        f"e{i}.example": rec(9, 0, last="ok", exit_ip=f"203.0.113.{i}",
                             latency_ewma_ms=50.0) for i in range(9)
    }}
    text = render(state, lane_count=4)

    assert "census incomplete" not in text
    assert "provisional" not in text
    assert "VERDICT: comfortable" in text
