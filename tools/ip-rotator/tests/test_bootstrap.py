import dataclasses
import os

from manager.__main__ import bootstrap, dry_run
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
                                             success_count=5, fail_count=0, last_result="ok")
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
