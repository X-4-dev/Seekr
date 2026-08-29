from manager.config import load_config
from manager.state import EndpointRecord, LaneRecord, State, iso

CFG = load_config(None, env={})
T0 = 1_756_000_000.0


def test_iso_formats_utc_zulu():
    assert iso(0.0) == "1970-01-01T00:00:00Z"


def test_roundtrip_through_disk(tmp_path):
    path = str(tmp_path / "state.json")
    state = State()
    state.endpoints["uk-01.vpn-provider.example"] = EndpointRecord(exit_ip="203.0.113.7")
    state.lanes[3] = LaneRecord(endpoint="uk-01.vpn-provider.example", exit_ip="203.0.113.7")
    state.save(path)

    back = State.load(path)
    assert back.endpoints["uk-01.vpn-provider.example"].exit_ip == "203.0.113.7"
    assert back.lanes[3].endpoint == "uk-01.vpn-provider.example"
    assert isinstance(next(iter(back.lanes)), int), "lane keys must be ints in memory"


def test_load_missing_file_gives_empty_state(tmp_path):
    state = State.load(str(tmp_path / "nope.json"))
    assert state.endpoints == {} and state.lanes == {} and state.swaps == []


def test_save_is_atomic_and_leaves_no_tmp(tmp_path):
    path = str(tmp_path / "state.json")
    State().save(path)
    State().save(path)
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_successful_probe_updates_ewma_and_clears_penalty():
    state = State()
    state.record_probe("a", "dead", None, None, None, T0, CFG)
    assert state.endpoints["a"].penalty_level == 1

    state.record_probe("a", "ok", 100.0, "203.0.113.1", 55, T0 + 1, CFG)
    rec = state.endpoints["a"]
    assert rec.penalty_level == 0 and rec.penalty_until is None
    assert rec.latency_ewma_ms == 100.0  # first sample seeds the EWMA
    assert rec.success_count == 1 and rec.fail_count == 1
    assert rec.discogs_remaining == 55

    state.record_probe("a", "ok", 200.0, "203.0.113.1", 55, T0 + 2, CFG)
    assert state.endpoints["a"].latency_ewma_ms == 130.0  # 0.3 * 200 + 0.7 * 100


def test_penalty_ladder_climbs_and_caps():
    state = State()
    for expected in CFG.penalty_ladder_seconds:
        state.record_probe("a", "dead", None, None, None, T0, CFG)
        assert state.endpoints["a"].penalty_until == T0 + expected
    state.record_probe("a", "dead", None, None, None, T0, CFG)
    assert state.endpoints["a"].penalty_until == T0 + CFG.penalty_ladder_seconds[-1]


def test_blocked_gets_the_longer_floor():
    state = State()
    state.record_probe("a", "blocked", None, None, None, T0, CFG)
    assert state.endpoints["a"].penalty_until == T0 + CFG.blocked_penalty_floor_seconds


def test_availability_respects_penalty_and_cooloff():
    state = State()
    state.record_probe("a", "dead", None, None, None, T0, CFG)
    assert not state.is_available("a", T0 + 10)
    assert state.is_available("a", T0 + CFG.penalty_ladder_seconds[0] + 1)

    state.start_cooloff("b", T0, CFG)
    assert not state.is_available("b", T0 + 10)
    assert state.is_available("b", T0 + CFG.cooloff_seconds + 1)


def test_unknown_endpoint_is_available():
    assert State().is_available("never-seen", T0)


def test_live_endpoints_and_exit_ips():
    state = State()
    state.lanes[1] = LaneRecord(endpoint="a", exit_ip="203.0.113.1")
    state.lanes[2] = LaneRecord(endpoint="b", exit_ip="203.0.113.2")
    assert state.live_endpoints() == {"a", "b"}
    assert state.live_exit_ips() == {"203.0.113.1", "203.0.113.2"}
    assert state.live_exit_ips(exclude_lane=2) == {"203.0.113.1"}


def test_upgrade_budget_counts_only_upgrades_in_the_window():
    state = State()
    state.add_swap(1, "a", "b", "upgrade", T0 - 7200)
    state.add_swap(2, "c", "d", "upgrade", T0 - 60)
    state.add_swap(3, "e", "f", "down", T0 - 60)
    assert state.upgrades_in_last_hour(T0) == 1


def test_swap_log_is_capped():
    state = State()
    for i in range(250):
        state.add_swap(1, "a", "b", "upgrade", T0 + i)
    assert len(state.swaps) == 200
    assert state.swaps[-1]["at"] == iso(T0 + 249)
