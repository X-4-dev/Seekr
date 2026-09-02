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


def test_ipv4_only_lanes_are_the_default():
    cfg = load_config(None, env={})
    assert cfg.allow_ipv6_exits is False


def test_exit_sampling_defaults():
    cfg = load_config(None, env={})
    assert cfg.exit_samples == 3
    assert cfg.exit_sample_budget == 8


def test_yaml_can_allow_ipv6_exits(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("allow_ipv6_exits: true")
    assert load_config(str(p), env={}).allow_ipv6_exits is True


def test_env_string_false_does_not_enable_ipv6():
    """The trap: every other field coerces through str(), and bool("false") is True.

    Getting this wrong silently turns IPv4-only lanes -- the whole point of the
    setting -- into accept-anything for an operator who wrote the word "false".
    """
    cfg = load_config(None, env={"ROTATOR_ALLOW_IPV6_EXITS": "false"})
    assert cfg.allow_ipv6_exits is False


def test_env_string_true_enables_ipv6():
    cfg = load_config(None, env={"ROTATOR_ALLOW_IPV6_EXITS": "true"})
    assert cfg.allow_ipv6_exits is True


def test_unparseable_bool_is_rejected(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("allow_ipv6_exits: sometimes")
    try:
        load_config(str(p), env={})
    except ValueError as exc:
        assert "allow_ipv6_exits" in str(exc)
    else:
        raise AssertionError("expected ValueError for an unparseable bool")


def test_static_lanes_default_to_none():
    """An empty tuple disables the static cadence entirely, which is what keeps
    the manager correct for a deployment that has no operator-owned exits."""
    cfg = load_config(None, env={})
    assert cfg.static_lanes == ()


def test_static_lanes_from_a_yaml_list(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("static_lanes: [la1, la2]")
    assert load_config(str(p), env={}).static_lanes == ("la1", "la2")


def test_static_lanes_from_a_bare_yaml_string(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("static_lanes: la1")
    assert load_config(str(p), env={}).static_lanes == ("la1",)


def test_static_lanes_from_a_comma_separated_env_value():
    """An env var is always a string, so the list form has to survive one."""
    cfg = load_config(None, env={"ROTATOR_STATIC_LANES": "la1, la2"})
    assert cfg.static_lanes == ("la1", "la2")


def test_empty_static_lanes_env_disables_the_cadence():
    cfg = load_config(None, env={"ROTATOR_STATIC_LANES": ""})
    assert cfg.static_lanes == ()


def test_static_lanes_rejects_a_mapping(tmp_path):
    """The trap this branch exists to avoid: the int-tuple branch above would
    coerce with int() and the str() fallthrough would produce one lane named
    "{'la1': 'x'}". Neither is a name list; say so instead of guessing."""
    p = tmp_path / "config.yaml"
    p.write_text("static_lanes: {la1: x}")
    try:
        load_config(str(p), env={})
    except ValueError as exc:
        assert "static_lanes" in str(exc)
    else:
        raise AssertionError("expected ValueError for a mapping")


def test_penalty_ladder_still_coerces_to_ints(tmp_path):
    """Guard the branch this change sits in front of."""
    p = tmp_path / "config.yaml"
    p.write_text("penalty_ladder_seconds: [10, 20]")
    assert load_config(str(p), env={}).penalty_ladder_seconds == (10, 20)
