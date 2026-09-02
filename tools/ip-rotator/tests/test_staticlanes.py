import dataclasses

from manager.config import load_config
from manager.exitcheck import ProbeResult
from manager.staticlanes import StaticLaneMonitor

# verify_failure_confirmations=0 so one tick is exactly one checker call, which
# is what makes the per-tick result queues below deterministic. The confirmation
# behaviour has its own test with its own cfg -- leaving the default 1 here would
# let a queue's second entry be consumed by a RETRY instead of the next tick, and
# `[dead(), ok()]` would then report ok on the very first tick.
CFG = dataclasses.replace(load_config(None, env={}), static_lanes=("la1", "la2"),
                          verify_failure_confirmations=0)
T0 = 1_756_000_000.0


class FakeHaproxy:
    def __init__(self, fail_on=()):
        self.states = []
        self.fail_on = set(fail_on)

    def set_server_state(self, server, state):
        if server in self.fail_on:
            raise OSError("admin socket unavailable")
        self.states.append((server, state))


def checker_returning(*by_name):
    """Build a checker that answers per lane name, advancing one result per
    tick and holding on the last."""
    queues = {name: list(results) for name, results in by_name}

    def check(proxy_url, host, **kwargs):
        queue = queues[host]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return check


def ok(ip="203.0.113.9"):
    return ProbeResult("x", "ok", exit_ip=ip, latency_ms=50.0)


def dead(detail="trace fetch failed"):
    return ProbeResult("x", "dead", detail=detail)


def build(haproxy, checker, cfg=CFG, host_egress_ip=None):
    return StaticLaneMonitor(cfg, haproxy, host_egress_ip=host_egress_ip,
                             checker=checker, session=object())


def build_ready(haproxy, checker, cfg=CFG, host_egress_ip=None):
    """A monitor in the state main() leaves it in: the startup `ready` applied,
    so a steady healthy state issues no further commands.

    Without the reset, `applied` is None -- unknown -- and the monitor asserts
    the desired state on its first tick, which is correct but is not the
    steady state these tests are about.
    """
    monitor = build(haproxy, checker, cfg, host_egress_ip)
    monitor.reset()
    haproxy.states.clear()
    return monitor


def test_proxy_url_is_the_server_name():
    monitor = build(FakeHaproxy(), checker_returning(("la1", [ok()]), ("la2", [ok()])))
    assert monitor.proxy_url("la1") == "http://la1:8888"


def test_a_passing_check_records_the_exit_and_keeps_the_lane_ready():
    haproxy = FakeHaproxy()
    monitor = build_ready(haproxy, checker_returning(("la1", [ok("198.51.100.1")]),
                                                     ("la2", [ok("198.51.100.2")])))
    monitor.tick(T0)

    assert monitor.lanes["la1"].status == "ok"
    assert monitor.lanes["la1"].exit_ip == "198.51.100.1"
    assert monitor.lanes["la1"].drained is False
    # `ready` is re-asserted rather than assumed -- see _apply's docstring.
    assert haproxy.states == [("la1", "ready"), ("la2", "ready")]


def test_a_failed_check_drains_the_lane():
    haproxy = FakeHaproxy()
    monitor = build(haproxy, checker_returning(("la1", [dead()]), ("la2", [ok()])))
    monitor.tick(T0)

    assert ("la1", "drain") in haproxy.states
    assert monitor.lanes["la1"].drained is True
    assert monitor.lanes["la1"].consecutive_failures == 1


def test_a_leak_drains_the_lane():
    """The specific failure HAProxy cannot see: the tunnel fell out and the
    container egresses as the host, which answers generate_204 perfectly."""
    haproxy = FakeHaproxy()
    leak = ProbeResult("x", "leak", exit_ip="203.0.113.7",
                       detail="exit IP equals the host's own egress")
    monitor = build(haproxy, checker_returning(("la1", [leak]), ("la2", [ok()])),
                    host_egress_ip="203.0.113.7")
    monitor.tick(T0)

    assert ("la1", "drain") in haproxy.states


def test_an_ipv6_exit_drains_a_static_lane():
    """`ipv6` is a status with special meaning elsewhere, and the difference is
    deliberate.

    For a ROTATOR endpoint it is neither success nor failure: a penalty would
    make is_available() false, the sweep would stop probing it, and the ongoing
    measurement that would reveal a re-homed endpoint would stop. A static lane
    has no penalty ladder, is never swept and is never chosen -- so there is
    nothing to protect, and MusicBrainz has no IPv6 service, so the lane cannot
    serve. Drain it.
    """
    haproxy = FakeHaproxy()
    v6 = ProbeResult("x", "ipv6", exit_ip="2a01:4f8::1",
                     detail="exit is IPv6 and lanes are IPv4-only")
    monitor = build_ready(haproxy, checker_returning(("la1", [v6]), ("la2", [ok()])))
    monitor.tick(T0)

    assert ("la1", "drain") in haproxy.states
    assert monitor.lanes["la1"].status == "ipv6"


def test_a_blocked_exit_drains_a_static_lane():
    """429/403 from an upstream means the lane cannot serve, whatever the
    tunnel is doing."""
    haproxy = FakeHaproxy()
    blocked = ProbeResult("x", "blocked", exit_ip="203.0.113.16",
                          detail="trace returned 429")
    monitor = build_ready(haproxy, checker_returning(("la1", [blocked]), ("la2", [ok()])))
    monitor.tick(T0)

    assert ("la1", "drain") in haproxy.states


def test_a_recovered_lane_is_returned_to_rotation():
    haproxy = FakeHaproxy()
    monitor = build_ready(haproxy, checker_returning(("la1", [dead(), ok()]), ("la2", [ok()])))
    monitor.tick(T0)
    monitor.tick(T0 + 300)

    assert haproxy.states == [("la1", "drain"), ("la2", "ready"),
                              ("la1", "ready"), ("la2", "ready")]
    assert monitor.lanes["la1"].drained is False
    assert monitor.lanes["la1"].consecutive_failures == 0


def test_a_still_failing_lane_re_asserts_the_drain_every_tick():
    """Idempotent by design, not wasteful.

    HAProxy's admin states live in its process, not on disk, so a restarted
    HAProxy comes back with every server `ready`. If the monitor skipped the
    command because it believed the lane was already drained, that broken lane
    would be back in rotation until the DESIRED state changed -- which for a
    permanently broken lane never happens. See the restart test below.
    """
    haproxy = FakeHaproxy()
    monitor = build_ready(haproxy, checker_returning(("la1", [dead()]), ("la2", [ok()])))
    monitor.tick(T0)
    monitor.tick(T0 + 300)

    assert haproxy.states == [("la1", "drain"), ("la2", "ready"),
                              ("la1", "drain"), ("la2", "ready")]
    assert monitor.lanes["la1"].consecutive_failures == 2


def test_the_drain_survives_a_haproxy_restart():
    """The gap this closes, found while writing the live verification script.

    Recreating the HAProxy container resets every server to `ready`. The
    monitor cannot observe that, so the only safe behaviour is to keep
    asserting the state it wants.
    """
    haproxy = FakeHaproxy()
    monitor = build_ready(haproxy, checker_returning(("la1", [dead()]), ("la2", [ok()])))
    monitor.tick(T0)
    assert ("la1", "drain") in haproxy.states

    # HAProxy restarts: a brand new process that has forgotten every admin state.
    restarted = FakeHaproxy()
    monitor.haproxy = restarted
    monitor.tick(T0 + 300)

    assert ("la1", "drain") in restarted.states, \
        "a broken lane silently returned to rotation after HAProxy restarted"


def test_the_log_stays_quiet_while_nothing_changes():
    """Re-asserting the command must not also re-emit the warning every tick --
    that is what `applied` is for."""
    import logging
    haproxy = FakeHaproxy()
    monitor = build_ready(haproxy, checker_returning(("la1", [dead()]), ("la2", [ok()])))

    logger = logging.getLogger("rotator.static")
    records = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Collect()
    logger.addHandler(handler)
    try:
        monitor.tick(T0)
        monitor.tick(T0 + 300)
        monitor.tick(T0 + 600)
    finally:
        logger.removeHandler(handler)

    drains = [r for r in records if "failed verification" in r.getMessage()]
    assert len(drains) == 1, f"expected one drain warning, got {len(drains)}"


def test_a_failure_is_confirmed_before_it_is_believed():
    """check_exit is a single shot and fetches MusicBrainz AND Discogs, so one
    upstream hiccup would otherwise drain both VPS lanes in the same pass."""
    calls = []

    def check(proxy_url, host, **kwargs):
        calls.append(host)
        return ok() if len(calls) > 1 else dead()

    cfg = dataclasses.replace(CFG, static_lanes=("la1",), verify_failure_confirmations=1)
    haproxy = FakeHaproxy()
    monitor = StaticLaneMonitor(cfg, haproxy, checker=check)
    monitor.reset()
    haproxy.states.clear()
    monitor.tick(T0)

    assert calls == ["la1", "la1"], "a failure must be re-checked once"
    assert haproxy.states == [("la1", "ready")], \
        "the retry passed, so the lane stays ready and is never drained"


def test_the_check_never_spends_the_admission_burst():
    """samples_for() would return exit_sample_budget forever for a host that
    never records samples. That burst identifies a rotating residential pool
    before it can win a lane; a static lane is never assigned and never benched,
    so here it buys nothing and costs 8 trace fetches per lane per interval."""
    seen = {}

    def check(proxy_url, host, **kwargs):
        seen[host] = kwargs.get("samples")
        return ok()

    StaticLaneMonitor(CFG, FakeHaproxy(), checker=check).tick(T0)

    assert seen["la1"] == CFG.exit_samples == 3


def test_reset_forces_every_lane_ready():
    """`drain` is an ADMIN state and outranks HAProxy's health check, so a
    manager that died holding one drained would strand it out of rotation."""
    haproxy = FakeHaproxy()
    monitor = build(haproxy, checker_returning(("la1", [ok()]), ("la2", [ok()])))
    monitor.reset()

    assert haproxy.states == [("la1", "ready"), ("la2", "ready")]
    assert all(not h.drained for h in monitor.lanes.values())
    assert all(h.applied == "ready" for h in monitor.lanes.values())


def test_reset_that_cannot_reach_haproxy_leaves_the_state_unknown():
    """A failed command means the lane's HAProxy state is UNKNOWN -- which is
    neither `ready` nor `drain`, and must not be recorded as either.

    This matters on a cold start: rotator-manager depends on haproxy with
    `service_started`, not healthy, so the admin socket may not be bound when
    reset() runs.
    """
    haproxy = FakeHaproxy(fail_on={"la1"})
    monitor = build(haproxy, checker_returning(("la1", [ok()]), ("la2", [ok()])))
    monitor.reset()

    assert monitor.lanes["la1"].applied is None
    assert monitor.lanes["la2"].applied == "ready"


def test_a_failed_reset_still_lets_a_later_failure_drain():
    """The defect this exists to prevent, and the reason `applied` is not a
    bool.

    A failed reset used to mark the lane `drained`, so that a later PASSING
    check would retry the `ready`. That fixed recovery and broke the opposite
    direction: tick() then believed HAProxy already had the lane out of
    rotation, skipped the drain, and left a BROKEN lane serving production
    traffic while reporting it as drained.
    """
    haproxy = FakeHaproxy(fail_on={"la1"})
    monitor = build(haproxy, checker_returning(("la1", [dead()]), ("la2", [ok()])))
    monitor.reset()

    monitor.haproxy = FakeHaproxy()   # the socket comes back
    monitor.tick(T0)

    assert ("la1", "drain") in monitor.haproxy.states
    assert monitor.lanes["la1"].drained is True


def test_a_failed_reset_still_lets_a_later_pass_restore():
    """The direction the old code did get right; keep it."""
    haproxy = FakeHaproxy(fail_on={"la1"})
    monitor = build(haproxy, checker_returning(("la1", [ok()]), ("la2", [ok()])))
    monitor.reset()

    monitor.haproxy = FakeHaproxy()
    monitor.tick(T0)

    assert ("la1", "ready") in monitor.haproxy.states
    assert monitor.lanes["la1"].drained is False


def test_a_failed_drain_is_retried_on_the_next_tick():
    """A command that never reached HAProxy must not be recorded as applied."""
    haproxy = FakeHaproxy(fail_on={"la1"})
    monitor = build(haproxy, checker_returning(("la1", [dead()]), ("la2", [ok()])))
    monitor.reset()
    monitor.tick(T0)                  # drain attempted, fails
    assert monitor.lanes["la1"].applied is None

    monitor.haproxy = FakeHaproxy()
    monitor.tick(T0 + 300)
    assert ("la1", "drain") in monitor.haproxy.states


def test_no_static_lanes_means_no_work():
    cfg = dataclasses.replace(CFG, static_lanes=())
    haproxy = FakeHaproxy()

    def check(*a, **k):
        raise AssertionError("nothing should be checked")

    monitor = StaticLaneMonitor(cfg, haproxy, checker=check)
    monitor.reset()
    monitor.tick(T0)

    assert monitor.lanes == {}
    assert haproxy.states == []


def test_a_real_monitor_pass_writes_nothing_to_state():
    from manager.scoring import pick_candidate
    from manager.state import State

    state = State()
    monitor = StaticLaneMonitor(
        CFG, FakeHaproxy(),
        checker=checker_returning(("la1", [dead(), ok()]), ("la2", [ok()])),
    )
    monitor.tick(T0)
    monitor.tick(T0 + 300)

    assert state.endpoints == {}
    assert state.lanes == {}
    assert pick_candidate(state, T0, CFG, exclude_exit_ips=set()) is None
