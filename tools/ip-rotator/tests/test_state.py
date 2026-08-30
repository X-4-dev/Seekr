import json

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


def test_load_survives_a_field_this_version_does_not_know(tmp_path):
    """State.load did `EndpointRecord(**v)`, so a field REMOVED in a later
    version makes every existing state file raise TypeError -- before
    run_forever's try block, so the manager crash-loops under
    `restart: unless-stopped` having lost the whole accumulator. VERSION was
    written into the file and never read back.
    """
    path = tmp_path / "s.json"
    path.write_text(json.dumps({
        "version": 1,
        "endpoints": {"a": {"success_count": 3, "fail_count": 1,
                            "some_field_from_the_future": "x"}},
        "lanes": {"1": {"endpoint": "a", "gone_in_this_version": 7}},
        "swaps": [],
    }), encoding="utf-8")

    state = State.load(str(path))

    assert state.endpoints["a"].success_count == 3
    assert state.lanes[1].endpoint == "a"


def test_load_keeps_going_on_a_newer_state_version(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"version": State.VERSION + 1, "endpoints": {},
                                "lanes": {}, "swaps": []}), encoding="utf-8")
    assert State.load(str(path)).endpoints == {}


def test_save_retries_a_transient_replace_failure(tmp_path, monkeypatch):
    """os.replace on a Docker Desktop bind mount raised PermissionError live.

    The window is short -- whatever holds the destination lets go -- so a couple
    of retries turn a lost write into a slightly slower one.
    """
    import os as _os
    path = tmp_path / "s.json"
    state = State()
    state.record("a").success_count = 3

    calls = {"n": 0}
    real = _os.replace

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(13, "Permission denied")
        return real(src, dst)

    monkeypatch.setattr(_os, "replace", flaky)
    state.save(str(path), sleep=lambda _s: None)

    assert calls["n"] == 3
    assert State.load(str(path)).endpoints["a"].success_count == 3


def test_save_still_raises_when_the_replace_never_succeeds(tmp_path, monkeypatch):
    """The caller has to be able to tell that nothing was persisted."""
    import os as _os
    state = State()
    monkeypatch.setattr(_os, "replace",
                        lambda s, d: (_ for _ in ()).throw(PermissionError(13, "nope")))
    try:
        state.save(str(tmp_path / "s.json"), sleep=lambda _s: None)
    except PermissionError:
        return
    raise AssertionError("a permanently failing save must not look successful")
