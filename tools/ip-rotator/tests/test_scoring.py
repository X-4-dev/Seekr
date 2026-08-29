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
    state = State()
    state.endpoints["live"] = ok_record(100.0, "203.0.113.1")
    state.endpoints["bench"] = ok_record(80.0, "203.0.113.2")  # only 0.8x, margin is 0.7
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    assert find_upgrade(state, T0, CFG, sustain={}) is None

    state.endpoints["bench"].latency_ewma_ms = 50.0  # 0.5x, clears the margin
    assert find_upgrade(state, T0, CFG, sustain={}) == (1, "bench")


def test_find_upgrade_targets_the_worst_live_lane():
    state = State()
    state.endpoints["good"] = ok_record(90.0, "203.0.113.1")
    state.endpoints["bad"] = ok_record(400.0, "203.0.113.2")
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.3")
    state.lanes[1] = LaneRecord(endpoint="good", exit_ip="203.0.113.1")
    state.lanes[2] = LaneRecord(endpoint="bad", exit_ip="203.0.113.2")
    assert find_upgrade(state, T0, CFG, sustain={}) == (2, "bench")


def test_find_upgrade_respects_the_hourly_budget():
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1")
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2")
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    for i in range(CFG.max_upgrades_per_hour):
        state.add_swap(9, "x", "y", "upgrade", T0 - i - 1)
    assert find_upgrade(state, T0, CFG, sustain={}) is None
