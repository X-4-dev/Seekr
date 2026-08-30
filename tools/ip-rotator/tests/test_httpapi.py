from manager.config import load_config
from manager.httpapi import build_status
from manager.state import EndpointRecord, LaneRecord, State

CFG = load_config(None, env={})
T0 = 1_756_000_000.0


def test_status_reports_lanes_endpoints_and_scores():
    state = State()
    state.endpoints["a"] = EndpointRecord(exit_ip="203.0.113.1", latency_ewma_ms=80.0,
                                          success_count=5, fail_count=0, last_result="ok")
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1", state="ready")

    status = build_status(CFG, state, T0)

    assert status["lanes"][0]["lane"] == 1
    assert status["lanes"][0]["endpoint"] == "a"
    assert status["lanes"][0]["exit_ip"] == "203.0.113.1"
    assert status["lanes"][0]["state"] == "ready"
    assert 0.0 < status["lanes"][0]["score"] <= 1.0


def test_status_reports_distinct_exit_ip_count():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.lanes[2] = LaneRecord(endpoint="b", exit_ip="203.0.113.1")
    state.lanes[3] = LaneRecord(endpoint="c", exit_ip="203.0.113.2")

    status = build_status(CFG, state, T0)

    assert status["distinct_exit_ips"] == 2
    assert status["lane_count"] == 3


def test_status_includes_recent_swaps():
    state = State()
    state.add_swap(1, "a", "b", "down", T0)
    assert build_status(CFG, state, T0)["recent_swaps"][-1]["to"] == "b"


def test_status_of_an_empty_state_is_serialisable():
    import json

    status = build_status(CFG, State(), T0)
    assert status["lane_count"] == 0
    assert status["distinct_exit_ips"] == 0
    json.dumps(status)  # must not raise


def test_lane_with_an_unknown_endpoint_scores_zero():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="never-probed", exit_ip=None)
    assert build_status(CFG, state, T0)["lanes"][0]["score"] == 0.0
