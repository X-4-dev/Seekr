from manager.config import load_config
from manager.scoring import find_upgrade, pick_candidate, score
from manager.state import EndpointRecord, LaneRecord, State

CFG = load_config(None, env={})
T0 = 1_756_000_000.0


def ok_record(latency, ip, *, success=10, fail=0, remaining=60):
    return EndpointRecord(
        exit_ip=ip, latency_ewma_ms=latency, discogs_remaining=remaining,
        success_count=success, fail_count=fail, last_result="ok",
    )


def test_score_is_bounded_and_monotone_in_latency():
    fast = score(ok_record(50.0, "203.0.113.1"))
    slow = score(ok_record(500.0, "203.0.113.2"))
    assert 0.0 <= slow < fast <= 1.0


def test_failures_reduce_the_score():
    clean = score(ok_record(100.0, "203.0.113.1", success=10, fail=0))
    flaky = score(ok_record(100.0, "203.0.113.2", success=5, fail=5))
    assert flaky < clean


def test_depleted_discogs_budget_reduces_the_score():
    fresh = score(ok_record(100.0, "203.0.113.1", remaining=60))
    burned = score(ok_record(100.0, "203.0.113.2", remaining=3))
    assert burned < fresh


def test_never_probed_endpoint_scores_zero():
    assert score(EndpointRecord()) == 0.0


def test_pick_candidate_returns_the_best_available():
    state = State()
    state.endpoints["a"] = ok_record(300.0, "203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    assert pick_candidate(state, T0, CFG, exclude_exit_ips=set()) == "b"


def test_pick_candidate_never_returns_a_live_endpoint():
    state = State()
    state.endpoints["a"] = ok_record(80.0, "203.0.113.1")
    state.endpoints["b"] = ok_record(300.0, "203.0.113.2")
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    assert pick_candidate(state, T0, CFG, exclude_exit_ips=set()) == "b"


def test_pick_candidate_honours_the_cooloff():
    state = State()
    state.endpoints["a"] = ok_record(80.0, "203.0.113.1")
    state.endpoints["b"] = ok_record(300.0, "203.0.113.2")
    state.start_cooloff("a", T0, CFG)
    assert pick_candidate(state, T0 + 10, CFG, exclude_exit_ips=set()) == "b"
    assert pick_candidate(state, T0 + CFG.cooloff_seconds + 1, CFG, exclude_exit_ips=set()) == "a"


def test_pick_candidate_honours_the_penalty_box():
    state = State()
    state.endpoints["a"] = ok_record(80.0, "203.0.113.1")
    state.endpoints["b"] = ok_record(300.0, "203.0.113.2")
    state.record_probe("a", "dead", None, None, None, T0, CFG)
    assert pick_candidate(state, T0 + 10, CFG, exclude_exit_ips=set()) == "b"


def test_pick_candidate_enforces_distinct_exit_ips():
    state = State()
    state.endpoints["a"] = ok_record(80.0, "203.0.113.9")
    state.endpoints["b"] = ok_record(300.0, "203.0.113.2")
    assert pick_candidate(state, T0, CFG, exclude_exit_ips={"203.0.113.9"}) == "b"


def test_pick_candidate_returns_none_when_nothing_qualifies():
    assert pick_candidate(State(), T0, CFG, exclude_exit_ips=set()) is None


def test_find_upgrade_requires_the_margin():
    """The margin is now applied to SCORE, because that is what pick_candidate
    ranks on. Judging lanes by latency while selecting candidates by score asked
    two different questions in one function: the best-scoring candidate often
    has middling latency, so the margin rejected it and no upgrade could ever
    be found. Note latency alone can shift a score by at most 1/0.75 = 1.33x,
    which is inside the margin -- so an upgrade now needs a RELIABILITY gap."""
    state = State()
    state.endpoints["live"] = ok_record(100.0, "203.0.113.1", success=10, fail=10)
    state.endpoints["bench"] = ok_record(100.0, "203.0.113.2", success=12, fail=8)
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    assert find_upgrade(state, T0, CFG, sustain={}) is None, "too small a gap"

    state.endpoints["bench"] = ok_record(100.0, "203.0.113.2", success=20, fail=0)
    assert find_upgrade(state, T0, CFG, sustain={}) == (1, "bench")


def test_being_merely_faster_no_longer_justifies_a_swap():
    """Every upgrade costs a container restart and a fresh WireGuard session.
    Discogs paces us at ~1 request per 2.4s, so buying 50ms is not worth one."""
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1", success=19, fail=0)
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2", success=19, fail=0)
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    assert find_upgrade(state, T0, CFG, sustain={}) is None


def test_find_upgrade_targets_the_worst_live_lane():
    """Worst = lowest score, which is now dominated by reliability."""
    state = State()
    state.endpoints["good"] = ok_record(90.0, "203.0.113.1", success=19, fail=0)
    state.endpoints["bad"] = ok_record(90.0, "203.0.113.2", success=4, fail=15)
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.3", success=19, fail=0)
    state.lanes[1] = LaneRecord(endpoint="good", exit_ip="203.0.113.1")
    state.lanes[2] = LaneRecord(endpoint="bad", exit_ip="203.0.113.2")
    assert find_upgrade(state, T0, CFG, sustain={}) == (2, "bench")


def test_find_upgrade_respects_the_hourly_budget():
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1", success=2, fail=17)
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2", success=19, fail=0)
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    for i in range(CFG.max_upgrades_per_hour):
        state.add_swap(9, "x", "y", "upgrade", T0 - i - 1)
    assert find_upgrade(state, T0, CFG, sustain={}) is None


# ---------------------------------------------------------------------------
# Estimator defects. These are NOT the 6.2 weighting question -- each one is a
# rule that is wrong however the census turns out.
# ---------------------------------------------------------------------------


def test_one_probe_does_not_outrank_nineteen():
    """A 1/1 endpoint used to score a PERFECT reliability multiplier.

    Measured on the live pool: 13 of lane 5's 18 candidates rested on a single
    probe, and four of the top six were 1/1 or 2/2. No amount of soaking fixes
    that -- it is an estimator error, not a data shortage, so the rate is
    smoothed towards a prior and an endpoint has to earn its reliability.
    """
    barely = ok_record(100.0, "203.0.113.1", success=1, fail=0)
    proven = ok_record(100.0, "203.0.113.2", success=19, fail=0)
    assert score(barely) < score(proven)


def test_reliability_dominates_latency():
    """6.2's table: bel-01 at 33%/30ms scored ~3x br-03 at 100%/241ms.

    Latency is nearly free here -- Discogs rate-limits per source IP at 25/min
    unauthenticated, so lanes are paced at ~1 request per 2.4s and 200ms of
    round trip is noise. A one-in-three lane is expensive: every drop costs a
    container restart, a fresh WireGuard session, a cool-off and a penalty.
    """
    fast_flaky = ok_record(30.0, "203.0.113.1", success=6, fail=13)
    slow_solid = ok_record(241.0, "203.0.113.2", success=10, fail=0)
    assert score(slow_solid) > score(fast_flaky)


def test_a_single_failed_probe_is_not_a_permanent_disqualification():
    """`last_result != "ok" -> 0.0` was the same defect class as 2.1's DEAD.

    It is also redundant: _eligible already calls is_available, so a just-failed
    endpoint is penalty-boxed for 900s and climbs a ladder to 24h on repeat.
    The gate added only permanence -- measured at a realistic restart it held 17
    endpoints at zero whose penalty had expired, among them de-dus1 (15/19) and
    ch-01 (14/19), two of the best-measured endpoints in the pool.
    """
    rec = ok_record(90.0, "203.0.113.1", success=15, fail=4)
    rec.last_result = "dead"
    assert score(rec) > 0.0


def test_the_penalty_box_still_gates_a_just_failed_endpoint():
    """The companion to the test above: relaxing the score must not let a lane
    move onto an endpoint that just failed. That is is_available's job."""
    state = State()
    state.endpoints["a"] = ok_record(50.0, "203.0.113.1", success=19, fail=0)
    state.endpoints["b"] = ok_record(400.0, "203.0.113.2", success=19, fail=0)
    state.record_probe("a", "dead", None, None, None, T0, CFG)

    assert pick_candidate(state, T0 + 10, CFG, exclude_exit_ips=set()) == "b"
    later = T0 + CFG.penalty_ladder_seconds[0] + 1
    assert pick_candidate(state, later, CFG, exclude_exit_ips=set()) == "a",         "once the penalty expires it is a candidate again, on its record"


def test_an_endpoint_that_has_never_succeeded_is_unscoreable():
    """latency_ewma_ms is only written on a successful probe, so `is None` means
    "never once worked". That guard has to survive the gate's removal."""
    rec = EndpointRecord(success_count=0, fail_count=9, last_result="dead")
    assert score(rec) == 0.0


def test_the_discogs_budget_uses_the_unauthenticated_ceiling():
    """The probe sends no Discogs token, so the per-IP ceiling is 25, not 60.

    Measured across the whole run: every discogs_remaining ever recorded was 24
    or 25. Against a ceiling of 60 the term read 0.42 for a COMPLETELY FRESH
    address, so it was a near-constant 0.825 on every endpoint -- carrying no
    information while claiming to detect a shared or already-burned address.
    """
    fresh = ok_record(100.0, "203.0.113.1", remaining=25)
    burned = ok_record(100.0, "203.0.113.2", remaining=5)
    assert score(burned) < score(fresh)
    # A fresh address must read as a FULL budget, not 42% depleted -- i.e. the
    # same as an endpoint whose budget we could not read at all.
    unknown = ok_record(100.0, "203.0.113.4", remaining=None)
    assert score(fresh) == score(unknown)


def rotating_record(latency, ip, **kw):
    rec = ok_record(latency, ip, **kw)
    rec.rotating = True
    rec.rotating_reason = "within-probe"
    return rec


CFG_V6_OK = load_config(None, env={"ROTATOR_ALLOW_IPV6_EXITS": "true"})


def test_a_rotating_endpoint_never_wins_a_lane_while_ipv4_only():
    """It cannot be vouched for: the address that verified is not the address
    the next request gets, and some of them are IPv6."""
    state = State()
    state.endpoints["auau"] = rotating_record(50.0, "203.0.113.1")
    assert pick_candidate(state, T0, CFG, exclude_exit_ips=set()) is None


def test_a_rotating_endpoint_loses_to_nothing_but_is_not_preferred():
    state = State()
    state.endpoints["auau"] = rotating_record(50.0, "203.0.113.1")
    state.endpoints["uk-01"] = ok_record(900.0, "203.0.113.2")
    assert pick_candidate(state, T0, CFG, exclude_exit_ips=set()) == "uk-01"


def test_allowing_ipv6_makes_rotating_endpoints_candidates_again():
    state = State()
    state.endpoints["auau"] = rotating_record(50.0, "203.0.113.1")
    assert pick_candidate(state, T0, CFG_V6_OK, exclude_exit_ips=set()) == "auau"


def test_an_upgrade_never_moves_a_lane_onto_a_rotating_endpoint():
    state = State()
    state.endpoints["uk-01"] = ok_record(900.0, "203.0.113.9", success=2, fail=8)
    state.endpoints["auau"] = rotating_record(30.0, "203.0.113.1")
    state.lanes[1] = LaneRecord(endpoint="uk-01", exit_ip="203.0.113.9", state="ready")
    assert find_upgrade(state, T0, CFG, sustain={}) is None
