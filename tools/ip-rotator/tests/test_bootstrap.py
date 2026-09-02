import dataclasses
import os

from manager.__main__ import bootstrap, dry_run, reconcile_lanes
from manager.config import load_config
from manager.state import EndpointRecord, LaneRecord, State
from manager.wgconf import endpoint_of, lane_conf_path, probe_conf_path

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

ENDPOINTS = [f"e{i}.example" for i in range(20)]


def cfg_for(tmp_path, lanes=3):
    return dataclasses.replace(CFG_BASE, wg_dir=str(tmp_path), lane_count=lanes)


def write_conf(cfg, lane, host):
    from manager.wgconf import render_conf, write_conf_atomic
    write_conf_atomic(lane_conf_path(cfg.wg_dir, lane),
                      render_conf(TEMPLATE, host, chosen_at="2026-09-02T00:00:00Z", score=0.0))


def test_reconcile_prunes_lanes_above_lane_count(tmp_path):
    """Lowering lane_count does not retire a lane on its own.

    tick_fast and tick_verify iterate state.lanes -- the whole persisted dict --
    not range(1, lane_count + 1). An orphaned record therefore keeps probing
    http://vpn13:8888, a container that no longer exists, and charges a `dead`
    penalty against an innocent endpoint every verify interval.
    """
    cfg = cfg_for(tmp_path, lanes=2)
    state = State()
    for lane in (1, 2, 3, 4):
        state.lanes[lane] = LaneRecord(endpoint=f"e{lane}.example")
        write_conf(cfg, lane, f"e{lane}.example")

    reconcile_lanes(cfg, state)

    assert sorted(state.lanes) == [1, 2]


def test_prune_leaves_endpoint_records_untouched(tmp_path):
    """The state file is a cumulative accumulator spanning many sessions and is
    never deleted; the prune removes lane records only."""
    cfg = cfg_for(tmp_path, lanes=1)
    state = State()
    state.endpoints["e9.example"] = EndpointRecord(success_count=19, fail_count=0)
    state.lanes[1] = LaneRecord(endpoint="e1.example")
    state.lanes[9] = LaneRecord(endpoint="e9.example")
    write_conf(cfg, 1, "e1.example")

    reconcile_lanes(cfg, state)

    assert sorted(state.lanes) == [1]
    assert state.endpoints["e9.example"].success_count == 19


def test_prune_is_a_no_op_when_nothing_is_orphaned(tmp_path):
    cfg = cfg_for(tmp_path, lanes=3)
    state = State()
    for lane in (1, 2, 3):
        state.lanes[lane] = LaneRecord(endpoint=f"e{lane}.example")
        write_conf(cfg, lane, f"e{lane}.example")

    reconcile_lanes(cfg, state)

    assert sorted(state.lanes) == [1, 2, 3]


def test_cold_start_seeds_every_lane_conf(tmp_path):
    cfg = cfg_for(tmp_path)
    created = bootstrap(cfg, TEMPLATE, ENDPOINTS, State())

    assert created == [1, 2, 3]
    for lane in (1, 2, 3):
        assert os.path.exists(lane_conf_path(cfg.wg_dir, lane))
    assert os.path.exists(probe_conf_path(cfg.wg_dir))


def test_cold_start_seeds_distinct_endpoints(tmp_path):
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    chosen = {
        endpoint_of(open(lane_conf_path(cfg.wg_dir, lane), encoding="utf-8").read())
        for lane in (1, 2, 3)
    }
    assert len(chosen) == 3


def test_known_good_assignment_is_preferred(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    state.lanes[2] = LaneRecord(endpoint="remembered.example")
    bootstrap(cfg, TEMPLATE, ENDPOINTS, state)
    written = open(lane_conf_path(cfg.wg_dir, 2), encoding="utf-8").read()
    assert endpoint_of(written) == "remembered.example"


def test_existing_conf_is_left_alone(tmp_path):
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    before = open(lane_conf_path(cfg.wg_dir, 1), encoding="utf-8").read()

    created = bootstrap(cfg, TEMPLATE, ENDPOINTS, State())

    assert created == []
    assert open(lane_conf_path(cfg.wg_dir, 1), encoding="utf-8").read() == before


def test_bootstrap_refuses_when_endpoints_are_too_few(tmp_path):
    cfg = cfg_for(tmp_path, lanes=5)
    try:
        bootstrap(cfg, TEMPLATE, ["only.example"], State())
    except ValueError as exc:
        assert "endpoints" in str(exc)
    else:
        raise AssertionError("expected ValueError when there are fewer endpoints than lanes")


def test_probe_never_seeds_onto_a_lane_endpoint(tmp_path):
    """Regression: the probe used to seed onto seeds[0], which is also lane 1's.

    Every endpoint shares one keypair, so two tunnels to the same server fight
    over the session -- at cold start that looks exactly like a flaky endpoint.
    """
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())

    lane_hosts = {
        endpoint_of(open(lane_conf_path(cfg.wg_dir, lane), encoding="utf-8").read())
        for lane in range(1, cfg.lane_count + 1)
    }
    probe_host = endpoint_of(open(probe_conf_path(cfg.wg_dir), encoding="utf-8").read())

    assert probe_host not in lane_hosts


def test_probe_avoids_lane_endpoints_already_on_disk(tmp_path):
    """A pre-existing lane conf still counts as assigned when seeding the probe."""
    cfg = cfg_for(tmp_path, lanes=2)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    os.unlink(probe_conf_path(cfg.wg_dir))

    # Second run: the lane confs already exist, so `assigned` must be read back
    # from disk rather than recomputed from the seed list.
    assert bootstrap(cfg, TEMPLATE, ENDPOINTS, State()) == []

    lane_hosts = {
        endpoint_of(open(lane_conf_path(cfg.wg_dir, lane), encoding="utf-8").read())
        for lane in (1, 2)
    }
    probe_host = endpoint_of(open(probe_conf_path(cfg.wg_dir), encoding="utf-8").read())
    assert probe_host not in lane_hosts


def test_bootstrap_refuses_when_there_is_no_endpoint_left_for_the_probe(tmp_path):
    cfg = cfg_for(tmp_path, lanes=2)
    try:
        bootstrap(cfg, TEMPLATE, ["a.example", "b.example"], State())
    except ValueError as exc:
        assert "probe" in str(exc)
    else:
        raise AssertionError("expected ValueError when no endpoint is free for the probe")


def test_bootstrap_creates_the_wg_dir_if_absent(tmp_path):
    cfg = cfg_for(tmp_path / "not-yet")
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    assert os.path.exists(lane_conf_path(cfg.wg_dir, 1))


def test_reconcile_adopts_lanes_from_disk_on_a_cold_start(tmp_path):
    """Regression: the manager used to start blind, managing zero lanes.

    bootstrap writes the confs but records nothing in state, so a cold start
    left state.lanes empty -- nothing was monitored, and live_endpoints() came
    back empty so the sweep would probe endpoints the lanes were using.
    """
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())

    state = State()
    adopted = reconcile_lanes(cfg, state)

    assert adopted == cfg.lane_count
    assert len(state.lanes) == cfg.lane_count
    assert state.live_endpoints() == {
        endpoint_of(open(lane_conf_path(cfg.wg_dir, ln), encoding="utf-8").read())
        for ln in range(1, cfg.lane_count + 1)
    }


def test_reconcile_prefers_the_conf_over_stale_state(tmp_path):
    """The conf is what the container actually booted with; state.json may lag."""
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    on_disk = endpoint_of(open(lane_conf_path(cfg.wg_dir, 1), encoding="utf-8").read())

    state = State()
    state.lanes[1] = LaneRecord(endpoint="stale.example", exit_ip="203.0.113.99")

    reconcile_lanes(cfg, state)

    assert state.lanes[1].endpoint == on_disk
    assert state.lanes[1].exit_ip is None, "a re-adopted lane is unverified until checked"


def test_reconcile_is_idempotent_and_keeps_verified_state(tmp_path):
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    state = State()
    reconcile_lanes(cfg, state)
    state.lanes[1].exit_ip = "203.0.113.7"   # as a verify tick would set it

    assert reconcile_lanes(cfg, state) == 0
    assert state.lanes[1].exit_ip == "203.0.113.7", "must not re-blank a verified lane"


def test_reconcile_skips_a_missing_conf(tmp_path):
    cfg = cfg_for(tmp_path)
    bootstrap(cfg, TEMPLATE, ENDPOINTS, State())
    os.unlink(lane_conf_path(cfg.wg_dir, 2))

    state = State()
    adopted = reconcile_lanes(cfg, state)

    assert adopted == cfg.lane_count - 1
    assert 2 not in state.lanes


class FakeProber:
    def __init__(self):
        self.swept = False

    def sweep(self, now, hosts=None):
        self.swept = True
        return []


def test_dry_run_reports_a_plan_without_swapping(tmp_path):
    cfg = cfg_for(tmp_path)
    state = State()
    state.endpoints["live"] = EndpointRecord(exit_ip="203.0.113.1", latency_ewma_ms=400.0,
                                             success_count=1, fail_count=8, last_result="ok")
    state.endpoints["bench"] = EndpointRecord(exit_ip="203.0.113.2", latency_ewma_ms=50.0,
                                              success_count=5, fail_count=0, last_result="ok")
    state.lanes[1] = LaneRecord(endpoint="live", exit_ip="203.0.113.1")

    prober = FakeProber()
    plan = dry_run(cfg, state, prober, now=T0)

    assert prober.swept is True
    assert plan["would_upgrade"] == {"lane": 1, "candidate": "bench"}
    assert state.swaps == [], "dry run must not record a swap"


def test_dry_run_on_an_empty_pool_reports_nothing_to_do(tmp_path):
    plan = dry_run(cfg_for(tmp_path), State(), FakeProber(), now=T0)
    assert plan["would_upgrade"] is None
    assert plan["best_available_candidate"] is None
