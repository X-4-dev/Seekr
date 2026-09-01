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


def test_a_rotating_exit_pool_is_called_out_not_counted_as_one_address():
    """Measured live: auau and au-stream returned 8 DIFFERENT exit addresses in
    8 requests, none of them their A record, while de-dus1 and cz-01 returned
    one address 8/8 times and it IS their A record.

    "distinct exit IPs" counts such an endpoint as a single address when it is
    really a large pool, which understates the pool exactly where the §6.1
    lane_count decision reads it. The classification is unchanged -- this only
    makes the reader aware of it.
    """
    state = {"endpoints": {
        "alpha.example": rec(9, 0, last="ok", exit_ip="203.0.113.1",
                             latency_ewma_ms=50.0, resolved_ips=["203.0.113.1"]),
        "bravo.example": rec(9, 0, last="ok", exit_ip="198.51.100.77",
                             latency_ewma_ms=50.0, resolved_ips=["203.0.113.9"]),
    }}
    text = render(state, lane_count=1)

    # Assert on an explicit marker, not on a word that a fixture hostname could
    # supply -- the first version of this test named the host "rotating.example"
    # and passed before the feature existed.
    assert "ROTATING" in text
    flagged = [l for l in text.splitlines() if "ROTATING" in l]
    assert any("bravo.example" in l for l in flagged), "the rotating pool must be named"
    assert not any("alpha.example" in l for l in flagged), "a fixed exit must not be"


def test_an_unresolved_endpoint_is_never_called_rotating():
    """resolved_ips is empty until something resolves the host -- absence of
    evidence must not read as evidence of rotation."""
    state = {"endpoints": {
        "unknown.example": rec(9, 0, last="ok", exit_ip="203.0.113.1",
                               latency_ewma_ms=50.0, resolved_ips=[]),
    }}
    assert "ROTATING" not in render(state, lane_count=1)


def test_the_managers_own_verdict_marks_a_row_as_rotating():
    """census.py inferred this from exit_ip vs resolved_ips. The manager now
    decides it from evidence the census cannot see -- variation WITHIN a probe --
    so its verdict is the one that counts."""
    from census import rows
    state = {"endpoints": {"auau": rec(5, 0, last="ok", exit_ip="203.0.113.1",
                                       resolved_ips=["203.0.113.1"], rotating=True,
                                       rotating_reason="within-probe")}}
    assert rows(state)[0]["rotating"] is True


def test_an_older_state_file_still_falls_back_to_the_a_record_tell():
    from census import rows
    state = {"endpoints": {"hng": rec(5, 0, last="ok", exit_ip="203.0.113.13",
                                      resolved_ips=["203.0.113.14"])}}
    assert rows(state)[0]["rotating"] is True


def test_a_benched_rotator_does_not_hold_the_verdict_open_forever():
    """A v6-only rotator records neither a success nor a failure, so it sits at
    zero attempts. Counted as UNPROBED it would make the census report
    'incomplete' on every run, for an endpoint that is already decided."""
    state = {"endpoints": {
        "auau": rec(0, 0, last="ipv6", rotating=True, rotating_reason="ipv6"),
        **{f"ok-{i}": rec(9, 0, last="ok", exit_ip=f"203.0.113.{i}",
                          resolved_ips=[f"203.0.113.{i}"]) for i in range(20)},
    }}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        report(state, lane_count=14)
    assert "census incomplete" not in out.getvalue()
