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


def test_status_lists_the_rotating_endpoints():
    """One curl has to answer 'which endpoints are benched and why' -- reading
    it out of rotator-state.json means touching a file the manager owns."""
    state = State()
    state.record_probe("auau", "ok", 100.0, "203.0.113.3", 25, T0, CFG,
                       exit_ips=("203.0.113.1", "203.0.113.2", "203.0.113.3"))
    state.record_probe("de-dus1", "ok", 100.0, "203.0.113.9", 25, T0, CFG,
                       exit_ips=("203.0.113.9",) * 3)

    status = build_status(CFG, state, T0)

    assert [e["host"] for e in status["rotating_endpoints"]] == ["auau"]


def test_status_says_why_an_endpoint_was_benched():
    state = State()
    state.record_probe("auau", "ok", 100.0, "203.0.113.3", 25, T0, CFG,
                       exit_ips=("203.0.113.1", "203.0.113.2", "203.0.113.3"))

    entry = build_status(CFG, state, T0)["rotating_endpoints"][0]

    assert entry["reason"] == "within-probe"
    # `exits_counted`, not `distinct_exits`: counted against a capped list, so
    # exact up to the cap and an over-estimate beyond it. The name has to carry
    # that, because /status is read by a human deciding what to do about it.
    assert entry["exits_counted"] == 3
    assert entry["last_signal_at"] is not None


def test_status_reports_whether_ipv6_lanes_are_accepted():
    """The bench only applies while lanes are IPv4-only, so the mode has to be
    visible next to the list it explains."""
    assert build_status(CFG, State(), T0)["allow_ipv6_exits"] is False


def test_status_reports_static_lanes():
    from manager.staticlanes import StaticLaneHealth

    class FakeMonitor:
        lanes = {
            "la1": StaticLaneHealth(name="la1", status="ok", exit_ip="198.51.100.1",
                                    last_checked_at="2026-09-02T00:00:00Z"),
            "la2": StaticLaneHealth(name="la2", status="dead", applied="drain",
                                    consecutive_failures=3, detail="trace fetch failed",
                                    last_checked_at="2026-09-02T00:00:00Z"),
        }

    status = build_status(CFG, State(), T0, static_monitor=FakeMonitor())

    by_name = {row["name"]: row for row in status["static_lanes"]}
    assert by_name["la1"]["status"] == "ok"
    assert by_name["la1"]["exit_ip"] == "198.51.100.1"
    assert by_name["la1"]["drained"] is False
    assert by_name["la2"]["drained"] is True
    assert by_name["la2"]["consecutive_failures"] == 3
    assert by_name["la2"]["detail"] == "trace fetch failed"


def test_static_exit_ips_are_counted_separately_from_lane_exits():
    """distinct_exit_ips and lane_count are derived from state.lanes and mean
    "rotator lanes". Widening them would make an existing field's name promise
    more than it holds."""
    from manager.staticlanes import StaticLaneHealth

    class FakeMonitor:
        lanes = {
            "la1": StaticLaneHealth(name="la1", status="ok", exit_ip="198.51.100.1"),
            "la2": StaticLaneHealth(name="la2", status="dead", exit_ip=None),
        }

    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")

    status = build_status(CFG, state, T0, static_monitor=FakeMonitor())

    assert status["distinct_exit_ips"] == 1
    assert status["lane_count"] == 1
    assert status["static_exit_ips"] == 1


def test_status_without_a_static_monitor_is_still_valid():
    status = build_status(CFG, State(), T0)
    assert status["static_lanes"] == []
    assert status["static_exit_ips"] == 0
