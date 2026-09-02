import dataclasses
import logging

import pytest

from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.loop import RotatorLoop
from manager.scoring import find_upgrade, score
from manager.state import EndpointRecord, LaneRecord, State
from manager.swap import ROLLBACK_REASONS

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


def ok_record(latency, ip, remaining=60, *, success=10, fail=0):
    return EndpointRecord(exit_ip=ip, latency_ewma_ms=latency, discogs_remaining=remaining,
                          success_count=success, fail_count=fail, last_result="ok")


def build(state, haproxy, swapper, prober=None, checker=None, cfg=CFG):
    # The resolver is injected everywhere: the default is a real getaddrinfo, and
    # letting the offline suite fall through to it made these tests do live DNS
    # on fixture names like "a" -- 12s of runtime became 39s, and the suite
    # stopped being offline at all.
    # Constructed as if it had been running a while: every pre-existing tick_fast
    # test asserts on behaviour AFTER the startup grace, which is the normal case.
    started = T0 - cfg.startup_grace_seconds - 1
    return RotatorLoop(cfg, state, haproxy, docker=None,
                       prober=prober or FakeProber(), swapper=swapper,
                       checker=checker or (lambda *a, **k: None),
                       sleep=lambda _s: None, resolver=lambda _h: [],
                       clock=lambda: started)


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


def test_verify_swaps_a_duplicate_whose_own_check_failed():
    """The pair that most needs catching is the pair least likely to both pass.

    An exit IP was only registered when that lane's own check returned ok, so
    two lanes sharing an address were invisible unless both succeeded in the
    same pass -- which flaky lanes rarely do. Measured on the live stack: lanes
    4 and 5 sat on 203.0.113.10 for over an hour and no duplicate swap fired,
    leaving 13 distinct addresses across 14 lanes.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.5")
    state.lanes[2] = LaneRecord(endpoint="b", exit_ip="203.0.113.5")
    state.endpoints["c"] = ok_record(80.0, "203.0.113.9")
    swapper = FakeSwapper()

    def checker(url, host, **kw):
        if host == "b":
            return ProbeResult(host, "dead", detail="upstream unreachable")
        return ProbeResult(host, "ok", "203.0.113.5", 50.0, 60)

    loop = build(state, FakeHaproxy({}), swapper, checker=checker)

    loop.tick_verify(T0)

    assert [(call[0], call[2]) for call in swapper.calls] == [(2, "duplicate-unverified")]


def test_verify_swaps_a_duplicate_when_neither_lane_verifies():
    """Two lanes on one address must not both keep it just because both failed.

    Otherwise the guarantee the whole design rests on -- one lane, one egress
    address -- holds only while the lanes are healthy, which is the case that
    never needed it.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.5")
    state.lanes[2] = LaneRecord(endpoint="b", exit_ip="203.0.113.5")
    state.endpoints["c"] = ok_record(80.0, "203.0.113.9")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "dead", detail="unreachable")
    loop = build(state, FakeHaproxy({}), swapper, checker=checker)

    loop.tick_verify(T0)

    assert [(call[0], call[2]) for call in swapper.calls] == [(2, "duplicate-unverified")]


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
    # A reliability gap, not a latency one: latency alone can move a score by at
    # most 1.33x, which is inside upgrade_margin, and buying 350ms does not repay
    # a container restart when Discogs paces the lane at ~1 request per 2.4s.
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1", success=4, fail=15)
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2", success=19, fail=0)
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({}), swapper, prober=FakeProber())

    # Sweeps are hourly, so each pass must be at least an interval apart.
    step = CFG.sweep_interval_seconds + 1
    for i in range(CFG.upgrade_sustain_sweeps - 1):
        loop.tick_sweep(T0 + i * step)
        assert swapper.calls == []

    loop.tick_sweep(T0 + CFG.upgrade_sustain_sweeps * step)
    assert swapper.calls == [(1, "bench", "upgrade")]


def test_sustain_counter_resets_when_the_margin_lapses():
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1", success=4, fail=15)
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2", success=19, fail=0)
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    loop = build(state, FakeHaproxy({}), swapper)

    step = CFG.sweep_interval_seconds + 1
    loop.tick_sweep(T0)
    state.endpoints["bench"].success_count = 3         # margin no longer holds
    state.endpoints["bench"].fail_count = 16
    loop.tick_sweep(T0 + step)
    assert loop.sustain == {}

    state.endpoints["bench"].success_count = 19
    state.endpoints["bench"].fail_count = 0
    for i in range(CFG.upgrade_sustain_sweeps):
        loop.tick_sweep(T0 + (i + 2) * step)
    assert swapper.calls == [(1, "bench", "upgrade")]


def test_sweep_runs_the_prober():
    prober = FakeProber()
    loop = build(State(), FakeHaproxy({}), FakeSwapper(), prober=prober)
    loop.tick_sweep(T0)
    assert prober.sweeps == 1


# ---- the sweep must not starve the reactive path -------------------------


class RecordingProber:
    def __init__(self):
        self.batches = []

    def sweep(self, now, hosts=None):
        self.batches.append(list(hosts or []))
        return []


def loop_with_hosts(tmp_path, state, haproxy, swapper, hosts, batch=3):
    import dataclasses
    p = tmp_path / "endpoints.txt"
    p.write_text("\n".join(hosts))
    cfg = dataclasses.replace(CFG, endpoints_path=str(p), sweep_batch=batch)
    prober = RecordingProber()
    loop = RotatorLoop(cfg, state, haproxy, docker=None, prober=prober, swapper=swapper,
                       checker=lambda *a, **k: None, sleep=lambda _s: None,
                       resolver=lambda _h: [])
    return loop, prober


def test_sweep_probes_only_one_batch_per_tick(tmp_path):
    """Measured on the live stack: a whole-pool sweep blocked the loop for ~10
    minutes, so three DOWN lanes went unreplaced the entire time."""
    hosts = [f"h{i}.example" for i in range(10)]
    loop, prober = loop_with_hosts(tmp_path, State(), FakeHaproxy({}), FakeSwapper(), hosts)

    loop.tick_sweep(T0)

    assert prober.batches == [hosts[:3]], "one batch, not the whole pool"


def test_sweep_walks_the_whole_pool_across_ticks(tmp_path):
    hosts = [f"h{i}.example" for i in range(10)]
    loop, prober = loop_with_hosts(tmp_path, State(), FakeHaproxy({}), FakeSwapper(), hosts)

    for i in range(4):
        loop.tick_sweep(T0 + i)

    assert [h for b in prober.batches for h in b] == hosts


def test_upgrade_is_judged_only_on_a_completed_pass(tmp_path):
    state = State()
    state.endpoints["live"] = ok_record(400.0, "203.0.113.1", success=4, fail=15)
    state.endpoints["bench"] = ok_record(50.0, "203.0.113.2", success=19, fail=0)
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    swapper = FakeSwapper()
    hosts = [f"h{i}.example" for i in range(10)]
    loop, _ = loop_with_hosts(tmp_path, state, FakeHaproxy({}), swapper, hosts)

    loop.tick_sweep(T0)          # mid-pass
    assert loop.sustain == {}, "no upgrade judgement until the pass completes"

    for i in range(1, 4):
        loop.tick_sweep(T0 + i)
    assert loop.sustain == {1: 1}, "one sustained sweep recorded on pass completion"


def test_a_new_pass_does_not_start_before_the_interval(tmp_path):
    hosts = [f"h{i}.example" for i in range(3)]
    loop, prober = loop_with_hosts(tmp_path, State(), FakeHaproxy({}), FakeSwapper(), hosts)

    loop.tick_sweep(T0)              # completes the pass in one batch
    loop.tick_sweep(T0 + 60)         # well inside the hourly interval

    assert len(prober.batches) == 1, "must not immediately restart the pass"


def test_missing_endpoints_file_does_not_crash_the_sweep(tmp_path):
    import dataclasses
    cfg = dataclasses.replace(CFG, endpoints_path=str(tmp_path / "nope.txt"))
    loop = RotatorLoop(cfg, State(), FakeHaproxy({}), docker=None,
                       prober=RecordingProber(), swapper=FakeSwapper(),
                       checker=lambda *a, **k: None, sleep=lambda _s: None,
                       resolver=lambda _h: [])
    loop.tick_sweep(T0)   # must not raise


# ---- swap_attempts was dead config until 2026-08-29 ----------------------


class CountingSwapper:
    def __init__(self, succeed_on=None):
        self.calls = []
        self.succeed_on = succeed_on   # 1-based attempt that succeeds, or None

    def swap_lane(self, lane, candidate, reason, now):
        self.calls.append(candidate)
        return self.succeed_on is not None and len(self.calls) == self.succeed_on


def _state_with_candidates(n):
    state = State()
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")
    for i in range(n):
        state.endpoints[f"c{i}"] = ok_record(80.0 + i, f"203.0.113.{10 + i}")
    return state


def test_replace_tries_further_candidates_after_a_failure():
    state = _state_with_candidates(5)
    swapper = CountingSwapper(succeed_on=None)
    loop = build(state, FakeHaproxy({}), swapper)

    loop._replace(1, "down", T0)

    assert len(swapper.calls) == CFG.swap_attempts
    assert len(set(swapper.calls)) == CFG.swap_attempts, "must not retry the same candidate"


def test_replace_stops_at_the_first_success():
    state = _state_with_candidates(5)
    swapper = CountingSwapper(succeed_on=1)
    loop = build(state, FakeHaproxy({}), swapper)

    assert loop._replace(1, "down", T0) is True
    assert len(swapper.calls) == 1


def test_replace_gives_up_when_candidates_run_out():
    state = _state_with_candidates(1)
    swapper = CountingSwapper(succeed_on=None)
    loop = build(state, FakeHaproxy({}), swapper)

    assert loop._replace(1, "down", T0) is False
    assert len(swapper.calls) == 1, "only one candidate existed"


class _StopLoop(Exception):
    """Breaks run_forever after one iteration; _sleep is outside its try block."""


def _driver(state, cfg, checker, clocks):
    ticks = iter(clocks)
    return RotatorLoop(cfg, state, FakeHaproxy({}), docker=None,
                       prober=FakeProber(), swapper=FakeSwapper(),
                       checker=checker, clock=lambda: next(ticks),
                       sleep=_raise_stop, resolver=lambda _h: [])


def _raise_stop(_seconds):
    raise _StopLoop


def test_the_first_verify_tick_does_not_measure_a_tunnel_that_is_still_coming_up(tmp_path):
    """A verify ~1s after start measures lanes that have not handshaked yet.

    Unlike the swap and probe paths, tick_verify calls check_exit directly, and
    check_exit has NO settle-and-retry. So every lane still coming up recorded a
    false `dead` probe plus a penalty against its endpoint -- up to 14 of them
    per manager restart, contaminating the reliability data the census reads.
    The stop-state's fingerprint: eight never-swapped lanes all at 4-5 failures
    out of 19, across eight unrelated countries.
    """
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "state.json"))
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checked = []

    def checker(url, host, **kw):
        checked.append(host)
        return ProbeResult(host, "dead", detail="tunnel still handshaking")

    with pytest.raises(_StopLoop):
        _driver(state, cfg, checker, [T0, T0]).run_forever()

    assert checked == [], "no lane may be verified on the first iteration"
    assert "a" not in state.endpoints, "and no failure may be charged against it"


def test_verify_still_runs_once_its_interval_has_elapsed(tmp_path):
    """The wait must be a delay, not a suppression."""
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "state.json"))
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checked = []

    def checker(url, host, **kw):
        checked.append(host)
        return ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)

    later = T0 + CFG.verify_interval_seconds + 1
    with pytest.raises(_StopLoop):
        _driver(state, cfg, checker, [T0, later]).run_forever()

    assert checked == ["a"]


def test_the_deferred_duplicate_reason_is_one_that_is_never_rolled_back():
    """swap.py rolls back on `duplicate` because it used to mean a HEALTHY lane.

    The deferred path raises it for a lane whose own check just failed, and a
    rollback there restores the duplicate address -- undoing the swap that the
    fix exists to make. The two cases therefore cannot share a reason string.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.5")
    state.lanes[2] = LaneRecord(endpoint="b", exit_ip="203.0.113.5")
    state.endpoints["c"] = ok_record(80.0, "203.0.113.9")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "dead", detail="unreachable")
    loop = build(state, FakeHaproxy({}), swapper, checker=checker)

    loop.tick_verify(T0)

    reason = swapper.calls[0][2]
    assert reason not in ROLLBACK_REASONS
    assert "duplicate" in reason, "operators grep the logs for it"


def test_the_startup_wait_is_a_grace_period_not_a_whole_interval(tmp_path):
    """Seeding _last_verify to the clock traded one failure mode for another.

    It stopped the false `dead` probes, but it also meant a manager restarting
    more often than verify_interval_seconds NEVER verified at all -- no leak
    detection and no duplicate detection, silently. Before the fix, verify at
    least ran on every restart. The wait therefore has to be the time a tunnel
    needs to come up (~40-90s measured), not the full five minutes.
    """
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "state.json"))
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checked = []

    def checker(url, host, **kw):
        checked.append(host)
        return ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)

    grace = cfg.startup_grace_seconds
    assert grace < cfg.verify_interval_seconds, "a grace, not an interval"

    with pytest.raises(_StopLoop):
        _driver(state, cfg, checker, [T0, T0 + grace - 1]).run_forever()
    assert checked == [], "still inside the grace period"

    with pytest.raises(_StopLoop):
        _driver(state, cfg, checker, [T0, T0 + grace + 1]).run_forever()
    assert checked == ["a"], "verified as soon as the grace expires"


def test_the_grace_still_outlasts_a_wireguard_handshake(tmp_path):
    """The README measured one endpoint needing 5 attempts across 87s, and the
    compose healthcheck allows a 40s start_period. Anything under that puts us
    back to probing tunnels that have not come up."""
    assert CFG.startup_grace_seconds >= 90


def test_a_lone_failed_check_is_confirmed_before_it_is_recorded():
    """One blip must not become a permanent mark against an endpoint.

    check_exit fetches MusicBrainz AND Discogs through every lane every 5
    minutes, so a single upstream hiccup fails all 14 lanes in the same pass and
    writes 14 penalties. That is the common-mode signature in the stop-state:
    eight never-swapped lanes all at 4-5 failures out of 19 across eight
    unrelated countries. The startup grace only covers the cold-start case; this
    covers the rest of the soak.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    calls = []

    def checker(url, host, **kw):
        calls.append(host)
        if len(calls) == 1:
            return ProbeResult(host, "dead", detail="one upstream hiccup")
        return ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)

    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)
    loop.tick_verify(T0)

    assert len(calls) == 2, "the failure must be re-checked"
    assert state.endpoints["a"].fail_count == 0, "a confirmed-good lane is not a failure"
    assert state.endpoints["a"].success_count == 1


def test_a_confirmed_failure_is_still_recorded():
    """The confirmation must not become a way to never record anything."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    calls = []

    def checker(url, host, **kw):
        calls.append(host)
        return ProbeResult(host, "dead", detail="genuinely down")

    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)
    loop.tick_verify(T0)

    assert len(calls) == 2
    assert state.endpoints["a"].fail_count == 1
    assert state.endpoints["a"].penalty_until is not None


def test_a_healthy_lane_costs_no_extra_check():
    """The confirmation is paid only on failure, so a healthy pass is unchanged."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    calls = []

    def checker(url, host, **kw):
        calls.append(host)
        return ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)

    build(state, FakeHaproxy({}), FakeSwapper(), checker=checker).tick_verify(T0)
    assert len(calls) == 1


def test_a_confirmed_leak_still_swaps_immediately():
    """Confirming must not delay ACTING on a real fault, only recording it."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    checker = lambda url, host, **kw: ProbeResult(host, "leak", "198.51.100.1", 50.0, 60)
    build(state, FakeHaproxy({}), swapper, checker=checker).tick_verify(T0)

    assert [(c[0], c[2]) for c in swapper.calls] == [(1, "leak")]


def test_the_confirmation_can_be_switched_off():
    """The escape hatch has to work, because the retry doubles the WORST case.

    A lane whose proxy accepts but whose tunnel black-holes costs a full
    http_timeout_seconds (10s) per check, so an outage across all 14 lanes takes
    ~140s of tick_verify without confirmation and ~280s with it -- most of the
    300s interval, during which tick_fast does not run. If a live run shows the
    loop stalling, ROTATOR_VERIFY_FAILURE_CONFIRMATIONS=0 restores the old
    single-shot behaviour without a rebuild.
    """
    cfg = dataclasses.replace(CFG, verify_failure_confirmations=0)
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    calls = []

    def checker(url, host, **kw):
        calls.append(host)
        return ProbeResult(host, "dead", detail="down")

    RotatorLoop(cfg, state, FakeHaproxy({}), docker=None, prober=FakeProber(),
                swapper=FakeSwapper(), checker=checker, sleep=lambda _s: None,
                resolver=lambda _h: []).tick_verify(T0)

    assert calls == ["a"], "one check only"
    assert state.endpoints["a"].fail_count == 1


def test_a_lane_endpoint_gets_its_A_records_recorded():
    """resolved_ips was written ONLY by Prober.probe(), and the sweep skips any
    endpoint a lane is using -- the provider invariant. So the manager never had
    DNS for the 14 endpoints it watches most closely: measured live, 9 of 14
    lane endpoints had `resolved_ips: []`, including both rotating ones.

    That matters because exit-vs-A-record is what distinguishes a fixed exit
    from a rotating residential pool. Measured on the live stack: de-dus1 and
    cz-01 returned the same address 8/8 times and it equals their A record,
    while auau and au-stream returned 8 DIFFERENT addresses in 8 requests, none
    of them their A record.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)
    loop = RotatorLoop(CFG, state, FakeHaproxy({}), docker=None, prober=FakeProber(),
                       swapper=FakeSwapper(), checker=checker, sleep=lambda _s: None,
                       resolver=lambda host: ["203.0.113.1"])

    loop.tick_verify(T0)

    assert state.endpoints["a"].resolved_ips == ["203.0.113.1"]


def test_A_records_are_not_re_resolved_every_tick():
    """One getaddrinfo per lane per tick is 14 blocking calls inside a pass that
    already costs 86s measured. Fill the gap once; do not add recurring latency
    to the cadence that also does leak and duplicate detection."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["a"] = ok_record(50.0, "203.0.113.1")
    state.endpoints["a"].resolved_ips = ["203.0.113.1"]
    calls = []
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)
    loop = RotatorLoop(CFG, state, FakeHaproxy({}), docker=None, prober=FakeProber(),
                       swapper=FakeSwapper(), checker=checker, sleep=lambda _s: None,
                       resolver=lambda host: calls.append(host) or ["203.0.113.1"])

    loop.tick_verify(T0)

    assert calls == [], "already known; must not resolve again"


def test_a_resolver_failure_does_not_break_the_verify_tick():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checker = lambda url, host, **kw: ProbeResult(host, "ok", "203.0.113.1", 50.0, 60)

    def boom(host):
        raise OSError("resolver down")

    loop = RotatorLoop(CFG, state, FakeHaproxy({}), docker=None, prober=FakeProber(),
                       swapper=FakeSwapper(), checker=checker, sleep=lambda _s: None,
                       resolver=boom)

    loop.tick_verify(T0)

    assert state.lanes[1].last_verified_at is not None, "the tick must still complete"


def test_a_failed_save_does_not_cancel_the_rest_of_the_tick(tmp_path):
    """Caught live 2026-08-29 20:07:55: os.replace on the Docker Desktop bind
    mount raised PermissionError once in 13 minutes of running.

    The save sat inside run_forever's try, so that ONE filesystem hiccup skipped
    tick_verify AND tick_sweep for the whole iteration -- silently costing a
    leak/duplicate check and a sweep probe. Over an 8h soak at that rate it is
    tens of lost ticks. State lives in memory; a lost write costs nothing
    because the next save persists it, but a lost verify is gone for good.
    """
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "s.json"),
                              startup_grace_seconds=0)
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")

    def always_fails(_path):
        raise PermissionError(13, "Permission denied")

    state.save = always_fails
    verified, prober = [], FakeProber()
    checker = lambda url, host, **kw: verified.append(host) or ProbeResult(
        host, "ok", "203.0.113.1", 50.0, 60)

    ticks = iter([T0, T0])
    loop = RotatorLoop(cfg, state, FakeHaproxy({}), docker=None, prober=prober,
                       swapper=FakeSwapper(), checker=checker,
                       clock=lambda: next(ticks), sleep=_raise_stop,
                       resolver=lambda _h: [])
    with pytest.raises(_StopLoop):
        loop.run_forever()

    assert verified == ["a"], "the verify tick must still run"
    assert prober.sweeps == 1, "the sweep must still run"


def test_a_booting_lane_is_not_swapped_during_the_startup_grace():
    """Measured live 2026-08-29 20:39:25.

    The manager started at 20:38:25 and swapped lanes 11 and 12 for `down`
    exactly 60s later -- down_polls_before_swap(2) x fast_poll_seconds(30) --
    while their tunnels were still handshaking; those containers did not report
    healthy until ~20:42. Two perfectly good endpoints (ch-01, uk-01) were
    abandoned, penalised and cooled off for the crime of booting.

    This is §6.4's defect on the OTHER cadence: tick_verify got a startup grace,
    tick_fast never had one. It also inflates the churn figure the soak is read
    against, so it corrupts the measurement as well as the pool.
    """
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    loop = RotatorLoop(CFG, state, FakeHaproxy({"vpn1": "DOWN"}), docker=None,
                       prober=FakeProber(), swapper=swapper,
                       checker=lambda *a, **k: None, sleep=lambda _s: None,
                       resolver=lambda _h: [], clock=lambda: T0)

    grace = CFG.startup_grace_seconds
    for offset in range(0, grace, CFG.fast_poll_seconds):
        loop.tick_fast(T0 + offset)

    assert swapper.calls == [], "a lane that has not finished booting is not dead"


def test_a_lane_still_down_after_the_grace_is_swapped():
    """The grace is a delay, not an amnesty -- a genuinely dead lane must still
    be replaced, just not before its tunnel has had a chance to come up."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.endpoints["b"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()
    loop = RotatorLoop(CFG, state, FakeHaproxy({"vpn1": "DOWN"}), docker=None,
                       prober=FakeProber(), swapper=swapper,
                       checker=lambda *a, **k: None, sleep=lambda _s: None,
                       resolver=lambda _h: [], clock=lambda: T0)

    after = T0 + CFG.startup_grace_seconds + 1
    loop.tick_fast(after)
    assert swapper.calls == [], "one poll is never enough"
    loop.tick_fast(after + CFG.fast_poll_seconds)
    assert [(c[0], c[2]) for c in swapper.calls] == [(1, "down")]


def test_verify_logs_the_probe_against_its_lane(caplog):
    """Which lane a verification failure belongs to is the whole question.

    Reconstructing a flap after the fact means following one lane through the
    log; without the lane number the reader has to correlate endpoint names
    against swap entries to work out where a failure happened.
    """
    state = State()
    state.lanes[9] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    checker = lambda url, host, **kw: ProbeResult(host, "blocked", "203.0.113.1", 50.0, 60,
                                                  detail="https://api.discogs.com/releases/1 returned 429")
    loop = build(state, FakeHaproxy({}), FakeSwapper(), checker=checker)

    caplog.set_level(logging.INFO, logger="rotator.state")
    loop.tick_verify(T0)

    fields = probe_fields(caplog)
    assert fields["context"] == "lane-verify"
    assert fields["lane"] == 9
    assert fields["status"] == "blocked"
    assert fields["detail"].endswith("returned 429")


def probe_fields(caplog):
    """The one probe line, ignoring anything else the root handler collected.

    caplog captures from the root logger, so an ambient INFO level pulls in
    records from other loggers and records[0] stops being the probe.
    """
    probes = [r for r in caplog.records
              if getattr(r, "fields", {}).get("event") == "probe"]
    assert len(probes) == 1, f"expected one probe line, got {len(probes)}"
    return probes[0].fields


# ---- the static-lane cadence ---------------------------------------------


class FakeStaticMonitor:
    def __init__(self):
        self.ticks = []
        self.resets = 0

    def reset(self):
        self.resets += 1

    def tick(self, now):
        self.ticks.append(now)


def test_run_forever_ticks_static_on_the_verify_cadence(tmp_path):
    """Asserted through run_forever, not by calling tick_static directly: the
    cadence IS the placement inside tick_verify's interval guard, and calling
    the method by hand would prove only that it delegates."""
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "state.json"))
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    monitor = FakeStaticMonitor()
    loop = build(state, FakeHaproxy({}), FakeSwapper(), cfg=cfg,
                 checker=lambda *a, **k: ProbeResult("a", "ok", exit_ip="203.0.113.1",
                                                     latency_ms=50.0))
    loop.static_monitor = monitor
    # Run exactly one iteration: stop the moment the loop reaches its poll sleep.
    loop._sleep = lambda _s: loop._stop.set()
    loop._last_verify = loop._clock() - cfg.verify_interval_seconds

    loop.run_forever()

    assert len(monitor.ticks) == 1


def test_run_forever_does_not_tick_static_between_verify_intervals(tmp_path):
    cfg = dataclasses.replace(CFG, state_path=str(tmp_path / "state.json"))
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    monitor = FakeStaticMonitor()
    loop = build(state, FakeHaproxy({}), FakeSwapper(), cfg=cfg)
    loop.static_monitor = monitor
    loop._sleep = lambda _s: loop._stop.set()
    loop._last_verify = loop._clock()  # verify is not due

    loop.run_forever()

    assert monitor.ticks == []


def test_tick_static_is_a_no_op_without_a_monitor():
    """None means the deployment has no static lanes, which must stay valid."""
    state = State()
    loop = build(state, FakeHaproxy({}), FakeSwapper())
    loop.tick_static(T0)  # must not raise
