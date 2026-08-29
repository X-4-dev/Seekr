from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.loop import RotatorLoop
from manager.scoring import find_upgrade, score
from manager.state import EndpointRecord, LaneRecord, State

CFG = load_config(None, env={})
T0 = 1_756_000_000.0


class FakeHaproxy:
    def __init__(self, statuses):
        self.statuses = statuses
        self.states = []

    def server_status(self, server):
        return self.statuses.get(server, "UP")

    def server_sessions(self, server):
        return 0

    def set_server_state(self, server, state):
        self.states.append((server, state))


class FakeSwapper:
    def __init__(self, succeed=True):
        self.calls = []
        self.succeed = succeed

    def swap_lane(self, lane, candidate, reason, now):
        self.calls.append((lane, candidate, reason))
        return self.succeed


class FakeProber:
    def __init__(self, results=()):
        self.results = list(results)
        self.sweeps = 0

    def sweep(self, now, hosts=None):
        self.sweeps += 1
        return self.results


def ok_record(latency, ip, remaining=60):
    return EndpointRecord(exit_ip=ip, latency_ewma_ms=latency, discogs_remaining=remaining,
                          success_count=10, fail_count=0, last_result="ok")


def build(state, haproxy, swapper, prober=None, checker=None):
    return RotatorLoop(CFG, state, haproxy, docker=None,
                       prober=prober or FakeProber(), swapper=swapper,
                       checker=checker or (lambda *a, **k: None),
                       sleep=lambda _s: None)


def test_single_down_read_does_not_swap():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({"vpn1": "DOWN"}), swapper)

    loop.tick_fast(T0)

    assert swapper.calls == []
    assert state.lanes[1].consecutive_down == 1


def test_second_down_read_triggers_a_swap():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({"vpn1": "DOWN"}), swapper)

    loop.tick_fast(T0)
    loop.tick_fast(T0 + 30)

    assert swapper.calls == [(1, "b", "down")]


def test_recovery_resets_the_down_counter():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    haproxy = FakeHaproxy({"vpn1": "DOWN"})
    loop = build(state, haproxy, FakeSwapper())

    loop.tick_fast(T0)
    haproxy.statuses["vpn1"] = "UP"
    loop.tick_fast(T0 + 30)

    assert state.lanes[1].consecutive_down == 0


def test_down_lane_with_no_candidate_does_not_crash():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({"vpn1": "DOWN"}), swapper)

    loop.tick_fast(T0)
    loop.tick_fast(T0 + 30)

    assert swapper.calls == []


def test_verify_swaps_a_leaking_lane():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "leak", "198.51.100.1", 50.0, 60)
    loop = build(state, FakeHaproxy({}), swapper, checker=checker)

    loop.tick_verify(T0)

    assert swapper.calls == [(1, "b", "leak")]


def test_verify_swaps_the_duplicate_of_a_pair():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.5")
    state.lanes[2] = LaneRecord(endpoint="b", exit_ip="203.0.113.5")
    state.endpoints["c"] = ok_record(80.0, "203.0.113.9")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.5", 50.0, 60)
    loop = build(state, FakeHaproxy({}), swapper, checker=checker)

    loop.tick_verify(T0)

    assert len(swapper.calls) == 1, "only the second lane of the pair should move"
    assert swapper.calls[0][2] == "duplicate"


def test_verify_leaves_a_healthy_distinct_lane_alone():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)
    loop = build(state, FakeHaproxy({}), swapper, checker=checker)

    loop.tick_verify(T0)

    assert swapper.calls == []
    assert state.lanes[1].last_verified_at is not None


def test_verify_ignores_a_lane_with_no_endpoint():
    state = State()
    state.lanes[1] = LaneRecord(endpoint=None)
    calls = []
    checker = lambda url, host, **kw: calls.append(host) or ProbeResult(host, "ok")
    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)

    loop.tick_verify(T0)

    assert calls == []


def test_verify_records_the_measurement_for_the_live_endpoint():
    """Regression: verified lanes scored 0.0 forever.

    The sweep skips anything a lane is using (the provider invariant), so the
    verify tick is the only source of quality data for a live endpoint. It used
    to discard the measurement, leaving latency_ewma_ms None -- which
    find_upgrade filters on, making opportunistic upgrades unreachable.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 123.0, 57)
    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)

    loop.tick_verify(T0)

    rec = state.endpoints["a"]
    assert rec.latency_ewma_ms == 123.0
    assert rec.discogs_remaining == 57
    assert rec.success_count == 1
    assert score(rec) > 0.0, "a healthy live lane must not score zero"


def test_verify_penalises_an_endpoint_that_fails_on_a_live_lane():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checker = lambda url, host, **kw: ProbeResult(host, "blocked", "203.0.113.1", 50.0, 60)
    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)

    loop.tick_verify(T0)

    assert state.endpoints["a"].last_result == "blocked"
    assert not state.is_available("a", T0 + 60), "a blocked live endpoint must be penalised"


def test_verified_lane_becomes_upgradeable():
    """The end-to-end consequence: once verify records data, find_upgrade works."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="slow", exit_ip="203.0.113.1")
    state.endpoints["fast"] = ok_record(50.0, "203.0.113.2")
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 400.0, 60)
    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)

    assert find_upgrade(state, T0, CFG, sustain={}) is None, "no data yet"
    loop.tick_verify(T0)
    assert find_upgrade(state, T0, CFG, sustain={}) == (1, "fast")


def test_failed_lane_is_retried_even_when_haproxy_reports_it_up():
    """A lane left drained by a failed swap must not be stranded.

    Verification fails exactly when the tunnel is UP but the exit is blocked or
    leaking, so HAProxy reports the lane as healthy and tick_fast's DOWN path
    never fires; find_upgrade skips non-ready lanes as well.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="bad", exit_ip="203.0.113.1", state="failed")
    state.endpoints["good"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)
    loop = build(state, FakeHaproxy({"vpn1": "UP"}), swapper, checker=checker)

    loop.tick_fast(T0)
    assert swapper.calls == [], "tick_fast sees UP and must not act"

    loop.tick_verify(T0)
    assert swapper.calls == [(1, "good", "down")]


def test_failed_lane_retry_is_a_no_op_when_no_candidate_qualifies():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="bad", exit_ip="203.0.113.1", state="failed")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({}), swapper)

    loop.tick_verify(T0)

    assert swapper.calls == []


def test_upgrade_requires_sustained_sweeps():
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1")
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2")
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({}), swapper, prober=FakeProber())

    for i in range(CFG.upgrade_sustain_sweeps - 1):
        loop.tick_sweep(T0 + i)
        assert swapper.calls == []

    loop.tick_sweep(T0 + CFG.upgrade_sustain_sweeps)
    assert swapper.calls == [(1, "bench", "upgrade")]


def test_sustain_counter_resets_when_the_margin_lapses():
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1")
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2")
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({}), swapper)

    loop.tick_sweep(T0)
    state.endpoints["bench"].latency_ewma_ms = 399.0   # margin no longer holds
    loop.tick_sweep(T0 + 1)
    assert loop.sustain == {}

    state.endpoints["bench"].latency_ewma_ms = 50.0
    for i in range(CFG.upgrade_sustain_sweeps):
        loop.tick_sweep(T0 + 10 + i)
    assert swapper.calls == [(1, "bench", "upgrade")]


def test_sweep_runs_the_prober():
    prober = FakeProber()
    loop = build(State(), FakeHaproxy({}), FakeSwapper(), prober=prober)
    loop.tick_sweep(T0)
    assert prober.sweeps == 1
