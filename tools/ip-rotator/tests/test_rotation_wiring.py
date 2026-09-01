"""The rotation verdict reaching the code that acts on it.

Detection is only half the feature: the burst has to be asked for at the four
call sites that measure an exit, the samples have to reach the state, and a lane
already holding a rotator has to be moved off it.
"""
import dataclasses

from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.state import EndpointRecord, LaneRecord, State
from test_loop import FakeHaproxy, FakeSwapper, build, ok_record
from test_probe import TEMPLATE, FakeDocker, always_resolves, cfg_for, make_prober

CFG = load_config(None, env={})
CFG_V6_OK = load_config(None, env={"ROTATOR_ALLOW_IPV6_EXITS": "true"})
T0 = 1_756_000_000.0
V6 = "2a02:c7f:1234::1"


def recording_checker(result_for):
    """Captures the `samples` each call asked for."""
    asked = []

    def checker(proxy_url, host, *, host_egress_ip, cfg, session=None, samples=None):
        asked.append(samples)
        return result_for(host)

    checker.asked = asked
    return checker


# ---- the burst is asked for -----------------------------------------

def test_a_never_measured_endpoint_is_probed_with_the_full_burst(tmp_path):
    state = State()
    checker = recording_checker(
        lambda h: ProbeResult(h, "ok", "203.0.113.1", 50.0, 25, exit_ips=("203.0.113.1",) * 8))
    prober = make_prober(cfg_for(tmp_path), state, FakeDocker(), checker)

    prober.probe("brand-new", T0)

    assert checker.asked == [8]


def test_an_endpoint_past_its_budget_is_probed_with_the_free_samples(tmp_path):
    state = State()
    state.record("de-dus1").exit_samples = 8
    checker = recording_checker(
        lambda h: ProbeResult(h, "ok", "203.0.113.1", 50.0, 25, exit_ips=("203.0.113.1",) * 3))
    prober = make_prober(cfg_for(tmp_path), state, FakeDocker(), checker)

    prober.probe("de-dus1", T0)

    assert checker.asked == [3]


def test_the_probed_samples_reach_the_endpoint_record(tmp_path):
    """Without this the whole classifier is dead code: check_exit measures the
    addresses and nothing carries them into the state."""
    state = State()
    checker = recording_checker(lambda h: ProbeResult(
        h, "ok", "203.0.113.3", 50.0, 25,
        exit_ips=("203.0.113.1", "203.0.113.2", "203.0.113.3")))
    prober = make_prober(cfg_for(tmp_path), state, FakeDocker(), checker)

    prober.probe("auau", T0)

    assert state.record("auau").rotating is True


def test_a_swap_verify_also_fills_the_budget(tmp_path):
    """A swap is often an endpoint's first real measurement, and it is the last
    moment before it carries production traffic."""
    from manager.swap import Swapper

    state = State()
    checker = recording_checker(
        lambda h: ProbeResult(h, "ok", "203.0.113.1", 50.0, 25, exit_ips=("203.0.113.1",) * 8))
    cfg = dataclasses.replace(CFG, wg_dir=str(tmp_path), probe_settle_seconds=0,
                              drain_wait_seconds=0)
    swapper = Swapper(cfg, state, FakeHaproxy({}), FakeDocker(), TEMPLATE,
                      checker=checker, sleep=lambda _s: None)

    swapper.swap_lane(1, "brand-new", "down", T0)

    assert checker.asked and checker.asked[0] == 8


# ---- a lane already holding one -------------------------------------

def _verify_loop(state, swapper, checker, cfg=CFG):
    loop = build(state, FakeHaproxy({}), swapper, checker=checker, cfg=cfg)
    return loop


def test_a_lane_that_verifies_ipv6_is_replaced():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="auau", exit_ip="203.0.113.1")
    state.endpoints["uk-01"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()

    def checker(url, host, **kw):
        return ProbeResult(host, "ipv6", V6, 50.0, detail="v6", exit_ips=(V6,))

    _verify_loop(state, swapper, checker).tick_verify(T0)

    assert swapper.calls == [(1, "uk-01", "ipv6")]


def test_a_lane_whose_endpoint_turned_rotating_is_replaced_even_when_it_verifies():
    """The dangerous case: the pool happened to answer a working IPv4 address on
    the request we measured. The lane passes, and the next request need not."""
    state = State()
    state.lanes[1] = LaneRecord(endpoint="auau", exit_ip="203.0.113.1")
    state.endpoints["uk-01"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()

    def checker(url, host, **kw):
        return ProbeResult(host, "ok", "203.0.113.9", 50.0, 25,
                           exit_ips=("203.0.113.7", "203.0.113.8", "203.0.113.9"))

    _verify_loop(state, swapper, checker).tick_verify(T0)

    assert swapper.calls == [(1, "uk-01", "rotating")]


def test_a_rotating_lane_is_left_alone_when_ipv6_lanes_are_allowed():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="auau", exit_ip="203.0.113.1")
    state.endpoints["uk-01"] = ok_record(80.0, "203.0.113.2")
    swapper = FakeSwapper()

    def checker(url, host, **kw):
        return ProbeResult(host, "ok", "203.0.113.9", 50.0, 25,
                           exit_ips=("203.0.113.7", "203.0.113.8", "203.0.113.9"))

    _verify_loop(state, swapper, checker, cfg=CFG_V6_OK).tick_verify(T0)

    assert swapper.calls == []


def test_a_settled_lane_on_a_fixed_exit_is_not_disturbed():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="de-dus1", exit_ip="203.0.113.1")
    swapper = FakeSwapper()

    def checker(url, host, **kw):
        return ProbeResult(host, "ok", "203.0.113.1", 50.0, 25,
                           exit_ips=("203.0.113.1",) * 3)

    _verify_loop(state, swapper, checker).tick_verify(T0)

    assert swapper.calls == []
