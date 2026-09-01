import dataclasses
import logging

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
                               verify_timeout_seconds=1, probe_settle_seconds=0)


def checker_for(mapping):
    def checker(proxy_url, host, *, host_egress_ip, cfg, session=None, samples=None):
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


# ---- the tunnel needs time to come up ------------------------------------


class FlakyChecker:
    """Fails the first `fail_times` calls, then succeeds -- like a real tunnel."""

    def __init__(self, fail_times, good=None):
        self.fail_times = fail_times
        self.calls = 0
        self.good = good or ProbeResult("new.example", "ok", "203.0.113.9", 70.0, 60)

    def __call__(self, proxy_url, host, *, host_egress_ip, cfg, session=None, samples=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            return ProbeResult(host, "dead", detail="trace fetch failed: ProxyError")
        return self.good


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_swap_settles_before_verifying(tmp_path):
    """A container is 'running' the instant Docker starts it, long before
    wg-quick has handshaked. Measured live: verification ran ~1s after restart,
    hit a ProxyError, and rolled back every single swap."""
    cfg = dataclasses.replace(cfg_for(tmp_path), probe_settle_seconds=5)
    clock = FakeClock()
    swapper = Swapper(cfg, make_state(), FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "ok", "203.0.113.9", 70.0, 60)}),
                      sleep=clock.sleep, clock=clock)

    assert swapper.swap_lane(3, "new.example", "down", T0) is True
    assert clock.now >= 5, "must wait for the tunnel before declaring the swap dead"


def test_swap_retries_verification_until_the_tunnel_is_up(tmp_path):
    cfg = dataclasses.replace(cfg_for(tmp_path), probe_settle_seconds=2,
                              verify_timeout_seconds=30)
    clock = FakeClock()
    checker = FlakyChecker(fail_times=3)
    swapper = Swapper(cfg, make_state(), FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker, sleep=clock.sleep, clock=clock)

    assert swapper.swap_lane(3, "new.example", "down", T0) is True
    assert checker.calls == 4, "should keep checking until healthy"


def test_swap_gives_up_at_the_verify_deadline(tmp_path):
    cfg = dataclasses.replace(cfg_for(tmp_path), probe_settle_seconds=2,
                              verify_timeout_seconds=10)
    clock = FakeClock()
    checker = FlakyChecker(fail_times=10_000)   # never comes up
    state = make_state(lane_state="failed")
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker, sleep=clock.sleep, clock=clock)

    assert swapper.swap_lane(3, "new.example", "down", T0) is False
    assert checker.calls < 20, "must stop at the deadline, not spin forever"
    assert state.lanes[3].state == "failed"


# ---- rollback only when the old endpoint actually worked -----------------


def test_down_lane_is_not_rolled_back_onto_its_dead_endpoint(tmp_path):
    """Measured live: lane 8 was replaced because ca-01 was DOWN, the candidate
    failed to verify, and it rolled straight back onto ca-01 -- reinstating the
    exact fault. was_healthy read the administrative state, which a DOWN lane
    still has set to 'ready'."""
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")     # a DOWN lane is still "ready"
    seed_lane_conf(cfg)
    docker = FakeDocker()
    swapper = Swapper(cfg, state, FakeHaproxy(), docker, TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "dead")}),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "down", T0) is False

    assert docker.restarted == ["ip_rotator-vpn3"], "no rollback restart"
    assert state.lanes[3].state == "failed"
    assert endpoint_of(open(lane_conf_path(cfg.wg_dir, 3), encoding="utf-8").read()) == "new.example"


def test_leaking_lane_is_not_rolled_back(tmp_path):
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")
    seed_lane_conf(cfg)
    docker = FakeDocker()
    swapper = Swapper(cfg, state, FakeHaproxy(), docker, TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "dead")}),
                      sleep=lambda _s: None)

    swapper.swap_lane(3, "new.example", "leak", T0)

    assert docker.restarted == ["ip_rotator-vpn3"], "a leaking lane is not worth restoring"


def test_duplicate_lane_is_rolled_back(tmp_path):
    """A duplicate lane is functional -- just redundant -- so it is worth keeping."""
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")
    seed_lane_conf(cfg)
    docker = FakeDocker()
    swapper = Swapper(cfg, state, FakeHaproxy(), docker, TEMPLATE,
                      checker=checker_for({
                          "new.example": ProbeResult("new.example", "dead"),
                          "old.example": ProbeResult("old.example", "ok", "203.0.113.1", 90.0, 60),
                      }),
                      sleep=lambda _s: None)

    swapper.swap_lane(3, "new.example", "duplicate", T0)

    assert docker.restarted == ["ip_rotator-vpn3", "ip_rotator-vpn3"]
    assert state.lanes[3].endpoint == "old.example"


def test_an_unverified_duplicate_is_not_rolled_back_onto_the_shared_address(tmp_path):
    """The deferred duplicate path replaces a lane whose OWN check just failed.

    Rolling that lane back restores both the fault and the duplicate address --
    undoing the fix that raised the swap. Measured with the real Swapper against
    the live stop-state: 6 container restarts, lane 5 back on bel-stream, and
    distinct_exit_ips still 13, which reads exactly like the fix never took.
    A drained lane is the better outcome; tick_verify retries it in 5 minutes.
    """
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")
    seed_lane_conf(cfg)
    docker = FakeDocker()
    swapper = Swapper(cfg, state, FakeHaproxy(), docker, TEMPLATE,
                      checker=checker_for({
                          "new.example": ProbeResult("new.example", "dead"),
                          "old.example": ProbeResult("old.example", "ok", "203.0.113.1", 90.0, 60),
                      }),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "duplicate-unverified", T0) is False

    assert docker.restarted == ["ip_rotator-vpn3"], "no rollback restart"
    assert state.lanes[3].state == "failed", "left drained, not returned to the duplicate"


def test_a_drained_lane_stops_claiming_an_exit_address(tmp_path):
    """A lane left drained is serving nothing, so it must not hold an address.

    The recorded exit_ip is also simply wrong by then: the conf on disk is the
    last candidate tried, not the endpoint the field names. Two things read it
    -- live_exit_ips(), which would reserve an address no lane is using and
    exclude a perfectly good candidate from every other lane, and the /status
    distinct_exit_ips gauge, which would report an egress that does not exist.
    """
    cfg = cfg_for(tmp_path)
    state = make_state(lane_state="ready")
    state.lanes[3].exit_ip = "203.0.113.1"
    seed_lane_conf(cfg)
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult("new.example", "dead")}),
                      sleep=lambda _s: None)

    assert swapper.swap_lane(3, "new.example", "down", T0) is False

    assert state.lanes[3].state == "failed"
    assert state.lanes[3].exit_ip is None
    assert state.live_exit_ips() == set(), "a drained lane reserves nothing"


def test_swap_verification_logs_the_probe_against_its_lane(tmp_path, caplog):
    """The probe that decides a swap is the one a post-mortem starts from."""
    cfg = cfg_for(tmp_path)
    state = make_state()
    seed_lane_conf(cfg)
    swapper = Swapper(cfg, state, FakeHaproxy(), FakeDocker(), TEMPLATE,
                      checker=checker_for({"new.example": ProbeResult(
                          "new.example", "dead", detail="trace fetch failed: ProxyError")}),
                      sleep=lambda _s: None)

    caplog.set_level(logging.INFO, logger="rotator.state")
    swapper.swap_lane(3, "new.example", "down", T0)

    probes = [r.fields for r in caplog.records if getattr(r, "fields", {}).get("event") == "probe"]
    assert probes, "a swap verification must record its probe"
    assert probes[0]["context"] == "swap-verify"
    assert probes[0]["lane"] == 3
    assert probes[0]["detail"] == "trace fetch failed: ProxyError"
