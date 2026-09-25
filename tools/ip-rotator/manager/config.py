"""Configuration: shipped defaults, YAML file override, environment override.

Precedence is defaults < YAML < environment. Environment keys are the field
name upper-cased with a ROTATOR_ prefix (lane_count -> ROTATOR_LANE_COUNT).
"""
from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass

import yaml

ENV_PREFIX = "ROTATOR_"

TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
FALSE_WORDS = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class Config:
    # Cadences
    fast_poll_seconds: int = 30
    verify_interval_seconds: int = 300
    # How long after startup BOTH reactive cadences hold their fire, because a
    # lane whose tunnel has not handshaked yet is not a lane that has failed.
    #
    # tick_verify: check_exit has no settle-and-retry, so verifying early charges
    # every booting lane a false `dead` probe.
    # tick_fast:   HAProxy reports a booting lane DOWN, and measured live on
    #              2026-08-29 that swapped two healthy endpoints 60s after start
    #              -- down_polls_before_swap x fast_poll_seconds -- abandoning,
    #              penalising and cooling off ch-01 and uk-01 for booting.
    #
    # Must outlast a handshake (the README measured 87s worst case, compose
    # allows a 40s start_period) but stay well UNDER verify_interval_seconds: a
    # manager restarting oftener than this would never verify at all.
    startup_grace_seconds: int = 120
    # Extra checks a FAILED verify gets before the failure is believed. Paid only
    # on failure, so a healthy pass costs nothing. check_exit fetches MusicBrainz
    # AND Discogs through every lane every 5 minutes, so one upstream hiccup
    # otherwise fails all 14 lanes in the same pass and writes 14 penalties into
    # the reliability data the census reads.
    verify_failure_confirmations: int = 1
    sweep_interval_seconds: int = 3600
    # Endpoints probed per loop iteration. The sweep is incremental so it cannot
    # starve the reactive path. Keep this at 1: a dead endpoint costs the full
    # probe_verify_seconds budget, so a batch of 3 would block tick_fast for
    # minutes -- the very problem the incremental sweep exists to avoid.
    sweep_batch: int = 1

    # Swap policy
    # 12 rotator lanes, not 14: two backends are now permanent operator-owned
    # exits (see static_lanes). Total HAProxy backends is unchanged at 15.
    lane_count: int = 12
    down_polls_before_swap: int = 2
    upgrade_margin: float = 0.7
    upgrade_sustain_sweeps: int = 3
    max_upgrades_per_hour: int = 2
    swap_attempts: int = 3

    # Backoff and provider invariants
    cooloff_seconds: int = 180
    penalty_ladder_seconds: tuple[int, ...] = (900, 1800, 3600, 7200, 14400, 28800, 86400)
    blocked_penalty_floor_seconds: int = 7200

    # Exit address family and rotation detection
    #
    # IPv4-only lanes are the default because MusicBrainz is not reachable over
    # IPv6: a lane that egresses v6 fails every MB request while looking
    # perfectly healthy to a reachability check aimed anywhere else. Setting
    # this true accepts both families and lifts the rotation bench with it.
    allow_ipv6_exits: bool = False
    # Trace fetches per probe. check_exit has always taken 3 (it needs a median
    # latency) and discarded two of the three exit addresses; keeping them is
    # what makes rotation detection free.
    exit_samples: int = 3
    # Samples an endpoint must accumulate before it stops bursting. A fresh
    # endpoint's probes take up to this many instead of exit_samples, which is
    # what catches a rotator BEFORE it can hold a lane. 8 is the sample size
    # that separated auau/au-stream (8 different addresses in 8 requests) from
    # de-dus1/cz-01 (one address 8/8) on the live stack. Paid once per endpoint.
    exit_sample_budget: int = 8
    # Distinct exit addresses that make an endpoint rotating on accumulated
    # evidence alone. 3, not 2: a server legitimately re-addressed once shows
    # two addresses across its lifetime, and that is not rotation.
    rotation_distinct_threshold: int = 3

    # Timeouts
    drain_wait_seconds: int = 60
    verify_timeout_seconds: int = 60
    probe_settle_seconds: int = 10
    # Retry budget when waiting for a tunnel. The sweep uses the shorter one
    # (throughput across 48 endpoints); a swap can afford to be sure.
    probe_verify_seconds: int = 45
    http_timeout_seconds: int = 10

    # Paths and names
    haproxy_socket: str = "/var/lib/haproxy/admin.sock"
    haproxy_backend: str = "web_backend"
    state_path: str = "/state/rotator-state.json"
    wg_dir: str = "/wireguard"
    template_path: str = "/vpn-confs/wg0.conf"
    endpoints_path: str = "/vpn-confs/endpoints.txt"
    # NOT under /vpn-confs: that mount is read-only in the manager and holds the
    # WireGuard template with the private key. /state is writable and is what
    # snapshot-state.sh already collects.
    rotating_list_path: str = "/state/endpoints-rotating.txt"
    lane_container_prefix: str = "ip_rotator-vpn"
    lane_server_prefix: str = "vpn"
    probe_container: str = "ip_rotator-vpn-probe"
    probe_proxy_url: str = "http://vpn-probe:8888"
    # HAProxy servers backed by permanent, operator-owned WireGuard configs.
    # Verified like a lane, but never swapped, never regenerated and never
    # chosen by scoring -- the manager knows them only by server name and proxy
    # URL. Empty disables the cadence.
    static_lanes: tuple[str, ...] = ()
    status_port: int = 9101


_FIELDS = {f.name: f for f in dataclasses.fields(Config)}


def _coerce(name: str, raw):
    """Coerce a YAML/env value to the declared type of the field."""
    declared = _FIELDS[name].type
    if isinstance(declared, str):  # from __future__ annotations
        declared = declared.split("|")[0].strip()
    if declared == "bool":
        # Every other field falls through to str() below, and bool("false") is
        # True -- so without this branch ROTATOR_ALLOW_IPV6_EXITS=false would
        # ENABLE what it was written to disable. YAML hands us a real bool
        # already; an env var is always a string.
        if isinstance(raw, bool):
            return raw
        word = str(raw).strip().lower()
        if word in TRUE_WORDS:
            return True
        if word in FALSE_WORDS:
            return False
        raise ValueError(
            f"{name}: expected a boolean (one of "
            f"{sorted(TRUE_WORDS | FALSE_WORDS)}), got {raw!r}"
        )
    if declared.startswith("tuple[str"):
        # YAML gives a list; an env var is always a string, so a comma-separated
        # one has to work too. A bare YAML string is accepted as a single name.
        # Anything else -- a mapping, a number -- is not a name list, and both
        # the int-tuple branch below and the str() fallthrough would turn it
        # into nonsense rather than complain.
        if isinstance(raw, (list, tuple)):
            items = list(raw)
        elif isinstance(raw, str):
            items = raw.split(",")
        else:
            raise ValueError(
                f"{name}: expected a list of names or a comma-separated "
                f"string, got {raw!r}"
            )
        return tuple(str(x).strip() for x in items if str(x).strip())
    if declared.startswith("tuple"):
        return tuple(int(x) for x in raw)
    if declared == "int":
        return int(raw)
    if declared == "float":
        return float(raw)
    return str(raw)


def load_config(yaml_path: str | None = None, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    values: dict[str, object] = {}

    if yaml_path and os.path.exists(yaml_path):
        with open(yaml_path, encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle.read()) or {}
        for key, raw in loaded.items():
            if key not in _FIELDS:
                raise ValueError(f"unknown config key in {yaml_path}: {key}")
            values[key] = _coerce(key, raw)

    for name in _FIELDS:
        env_key = ENV_PREFIX + name.upper()
        if env_key in env:
            values[name] = _coerce(name, env[env_key])

    return Config(**values)
