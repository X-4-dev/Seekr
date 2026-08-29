import dataclasses

from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.state import LaneRecord, State
from manager.swap import Swapper
from manager.wgconf import endpoint_of, lane_conf_path, render_conf, write_conf_atomic

CFG_BASE = load_config(None, env={})
T0 = 1_756_000_000.0

TEMPLATE = """[Interface]
PrivateKey = k=
Address = 172.16.114.33/32
DNS = 10.8.8.8

[Peer]
PublicKey = p=
AllowedIPs = 0.0.0.0/0
Endpoint = grc.vpn-provider.example:51820"""


class FakeHaproxy:
    def __init__(self, sessions=0):
        self.states = []
        self.sessions = sessions

    def set_server_state(self, server, state):
        self.states.append((server, state))

    def server_sessions(self, server):
        return self.sessions


class FakeDocker:
    def __init__(self, running=True):
        self.restarted = []
        self.running = running

    def restart(self, name, timeout=10):
        self.restarted.append(name)

    def wait_running(self, name, timeout, poll=1.0):
        return self.running


def cfg_for(tmp_path):
    return dataclasses.replace(CFG_BASE, wg_dir=str(tmp_path), drain_wait_seconds=0,
                               verify_timeout_seconds=1)


def checker_for(mapping):
    def checker(proxy_url, host, *, host_egress_ip, cfg, session=None):
        return mapping[host]
    return checker


def make_state(lane_endpoint="old.example", lane_state="ready"):
    state = State()
    state.lanes[3] = LaneRecord(endpoint=lane_endpoint, exit_ip="203.0.113.1",
                                state=lane_state)
    return state


def seed_lane_conf(cfg, host="old.example"):
    """The lane must already have a conf on disk for a rollback to be possible."""
    write_conf_atomic(lane_conf_path(cfg.wg_dir, 3),
                      render_conf(TEMPLATE, host, chosen_at="2026-08-29T00:00:00Z", score=0.5))


def test_successful_swap_drains_writes_restarts_and_readies(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state()
    haproxy, docker = FakeHaproxy(), FakeDocker()
    swapper = Swapper(cfg, state, haproxy, docker, TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "ok", "203.0.113.9", 70.0, 60)}),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "down", T0) is True

    assert haproxy.states == [("vpn3", "drain"), ("vpn3", "ready")]
    assert docker.restarted == ["ip_rotator-vpn3"]
    assert endpoint_of(open(lane_conf_path(cfg.wg_dir, 3), encoding="utf-8").read()) == "new.example"
    assert state.lanes[3].endpoint == "new.example"
    assert state.lanes[3].exit_ip == "203.0.113.9"
    assert state.lanes[3].state == "ready"
    assert state.lanes[3].consecutive_down == 0


def test_successful_swap_logs_and_starts_the_cooloff(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state()
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "ok", "203.0.113.9", 70.0, 60)}),
                      sleep=lambda _s: None)

    swapper.swap_lane(3, "new.example", "upgrade", T0)

    assert state.swaps[-1]["from"] == "old.example"
    assert state.swaps[-1]["to"] == "new.example"
    assert state.swaps[-1]["reason"] == "upgrade"
    assert not state.is_available("old.example", T0 + 10)   # cooling
    assert state.is_available("old.example", T0 + cfg.cooloff_seconds + 1)


def test_healthy_lane_rolls_back_when_verification_fails(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")
    seed_lane_conf(cfg)
    haproxy, docker = FakeHaproxy(), FakeDocker()
    swapper = Swapper(cfg, state, haproxy, docker, TEMPLATE,
                      checker=checker_for({
                          "new.example": ProbeResult("new.example", "dead", detail="no"),
                          "old.example": ProbeResult("old.example", "ok", "203.0.113.1", 90.0, 60),
                      }),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "upgrade", T0) is False

    assert endpoint_of(open(lane_conf_path(cfg.wg_dir, 3), encoding="utf-8").read()) == "old.example"
    assert state.lanes[3].endpoint == "old.example"
    assert state.lanes[3].state == "ready"
    assert haproxy.states[-1] == ("vpn3", "ready")
    assert docker.restarted == ["ip_rotator-vpn3", "ip_rotator-vpn3"]  # swap, then rollback


def test_failed_swap_records_no_swap_in_the_log(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")
    seed_lane_conf(cfg)
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker_for({
                          "new.example": ProbeResult("new.example", "dead"),
                          "old.example": ProbeResult("old.example", "ok", "203.0.113.1", 90.0, 60),
                      }),
                      sleep=lambda _s: None)

    swapper.swap_lane(3, "new.example", "upgrade", T0)

    assert state.swaps == [], "a failed swap must not consume the upgrade budget"


def test_dead_lane_does_not_roll_back(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="failed")
    docker = FakeDocker()
    swapper = Swapper(cfg, state, FakeHaproxy(), docker, TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "dead")}),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "down", T0) is False
    assert docker.restarted == ["ip_rotator-vpn3"]  # no rollback restart


def test_failed_swap_on_a_dead_lane_leaves_it_drained(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="failed")
    haproxy = FakeHaproxy()
    swapper = Swapper(cfg, state, haproxy, FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "dead")}),
                      sleep=lambda _s: None)

    swapper.swap_lane(3, "new.example", "down", T0)

    assert haproxy.states == [("vpn3", "drain")]
    assert state.lanes[3].state == "failed"


def test_container_that_never_runs_is_a_failed_swap(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="failed")
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(running=False), TEMPLATE,
                      checker=checker_for({}), sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "down", T0) is False


def test_leaking_new_endpoint_is_a_failed_swap(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="failed")
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "leak", "198.51.100.1", 70.0, 60)}),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "down", T0) is False
    assert state.endpoints["new.example"].last_result == "leak"


def test_drain_waits_for_sessions_to_clear(tmp_path):
    cfg = dataclasses.replace(cfg_for(tmp_path), drain_wait_seconds=5)
    state = make_state()
    haproxy = FakeHaproxy(sessions=2)   # never clears
    slept = []
    swapper = Swapper(cfg, state, haproxy, FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "ok", "203.0.113.9", 70.0, 60)}),
                      sleep=slept.append)

    assert swapper.swap_lane(3, "new.example", "down", T0) is True
    assert slept, "should have waited for the drain before proceeding"


def test_drain_does_not_wait_when_already_idle(tmp_path):
    cfg = dataclasses.replace(cfg_for(tmp_path), drain_wait_seconds=5)
    slept = []
    swapper = Swapper(cfg, make_state(), FakeHaproxy(sessions=0), FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "ok", "203.0.113.9", 70.0, 60)}),
                      sleep=slept.append)

    swapper.swap_lane(3, "new.example", "down", T0)

    assert slept == [], "an idle lane should not burn the drain budget"
