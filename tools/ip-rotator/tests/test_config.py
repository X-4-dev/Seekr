import textwrap

from manager.config import Config, load_config


def test_defaults_match_spec():
    cfg = load_config(None, env={})
    assert cfg.lane_count == 14
    assert cfg.fast_poll_seconds == 30
    assert cfg.verify_interval_seconds == 300
    assert cfg.sweep_interval_seconds == 3600
    assert cfg.down_polls_before_swap == 2
    assert cfg.upgrade_margin == 0.7
    assert cfg.upgrade_sustain_sweeps == 3
    assert cfg.max_upgrades_per_hour == 2
    assert cfg.cooloff_seconds == 180
    assert cfg.penalty_ladder_seconds == (900, 1800, 3600, 7200, 14400, 28800, 86400)
    assert cfg.blocked_penalty_floor_seconds == 7200
    assert cfg.drain_wait_seconds == 60
    assert cfg.verify_timeout_seconds == 60
    assert cfg.swap_attempts == 3


def test_yaml_overrides_defaults(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(textwrap.dedent("""
        lane_count: 4
        upgrade_margin: 0.5
    """).strip())
    cfg = load_config(str(p), env={})
    assert cfg.lane_count == 4
    assert cfg.upgrade_margin == 0.5
    assert cfg.sweep_interval_seconds == 3600  # untouched default


def test_env_overrides_yaml(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("lane_count: 4")
    cfg = load_config(str(p), env={"ROTATOR_LANE_COUNT": "7"})
    assert cfg.lane_count == 7


def test_env_coerces_types():
    cfg = load_config(None, env={"ROTATOR_UPGRADE_MARGIN": "0.55", "ROTATOR_LANE_COUNT": "3"})
    assert cfg.upgrade_margin == 0.55
    assert isinstance(cfg.lane_count, int)


def test_unknown_key_is_rejected(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("nonsense_key: 1")
    try:
        load_config(str(p), env={})
    except ValueError as exc:
        assert "nonsense_key" in str(exc)
    else:
        raise AssertionError("expected ValueError for unknown config key")


def test_config_is_frozen():
    cfg = load_config(None, env={})
    try:
        cfg.lane_count = 99
    except Exception:
        return
    raise AssertionError("Config should be immutable")
