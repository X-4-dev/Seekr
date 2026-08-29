"""Entry point: `python -m manager [--bootstrap | --dry-run]`.

--bootstrap  Guarantee every lane conf exists, then exit. Run as a one-shot
             before the lanes start: compose binds wgN.conf as a FILE, and if it
             is missing Docker creates a directory there instead.
--dry-run    Probe the pool and print the plan without touching anything.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

from .config import load_config
from .dockerctl import DockerControl
from .exitcheck import detect_host_egress_ip
from .haproxy import HaproxyAdmin
from .httpapi import serve_status
from .loop import RotatorLoop
from .probe import Prober, load_endpoints
from .scoring import find_upgrade, pick_candidate
from .state import State, iso
from .swap import Swapper
from .wgconf import (
    endpoint_of,
    lane_conf_path,
    probe_conf_path,
    render_conf,
    write_conf_atomic,
)

log = logging.getLogger("rotator")


def bootstrap(cfg, template: str, endpoints: list[str], state: State,
              now: float | None = None) -> list[int]:
    """Ensure wg1..wgN.conf and wg-probe.conf exist. Returns lanes created."""
    now = time.time() if now is None else now
    if len(endpoints) < cfg.lane_count:
        raise ValueError(
            f"need at least {cfg.lane_count} endpoints to seed the lanes, got {len(endpoints)}"
        )

    os.makedirs(cfg.wg_dir, exist_ok=True)
    seeds = list(endpoints)
    created: list[int] = []
    assigned: set[str] = set()

    for lane in range(1, cfg.lane_count + 1):
        path = lane_conf_path(cfg.wg_dir, lane)
        if os.path.exists(path):
            existing = endpoint_of(open(path, encoding="utf-8").read())
            if existing:
                assigned.add(existing)
            continue
        remembered = state.lanes.get(lane)
        host = remembered.endpoint if remembered and remembered.endpoint else None
        if host is None:
            host = seeds[(lane - 1) % len(seeds)]
        assigned.add(host)
        write_conf_atomic(path, render_conf(template, host, chosen_at=iso(now), score=0.0))
        created.append(lane)

    probe_path = probe_conf_path(cfg.wg_dir)
    if not os.path.exists(probe_path):
        # The probe MUST NOT seed onto an endpoint a lane is using. Every endpoint
        # shares one keypair, so two tunnels to the same server fight over the
        # session -- which at cold start would look exactly like a flaky endpoint.
        probe_seed = next((h for h in seeds if h not in assigned), None)
        if probe_seed is None:
            raise ValueError(
                "no endpoint left to seed the probe: every one is assigned to a lane"
            )
        write_conf_atomic(
            probe_path, render_conf(template, probe_seed, chosen_at=iso(now), score=0.0)
        )

    return created


def reconcile_lanes(cfg, state: State) -> int:
    """Adopt the on-disk confs as the truth for what each lane is running.

    Without this the manager starts blind on a cold start: state.lanes is empty,
    so tick_fast and tick_verify iterate nothing and no lane is ever monitored.
    Worse, live_endpoints() comes back empty, so the sweep would probe endpoints
    the lanes are actively using -- two tunnels to one server with the shared
    keypair, which is the one thing the design must never do.

    The conf file is authoritative: it is what the lane's container actually
    booted with, whatever state.json remembers.
    """
    adopted = 0
    for lane in range(1, cfg.lane_count + 1):
        path = lane_conf_path(cfg.wg_dir, lane)
        if not os.path.exists(path):
            continue
        host = endpoint_of(open(path, encoding="utf-8").read())
        if not host:
            continue
        rec = state.lane(lane)
        if rec.endpoint != host:
            rec.endpoint = host
            rec.exit_ip = None      # unverified until the first verify tick
            rec.state = "ready"
            adopted += 1
    return adopted


def dry_run(cfg, state: State, prober, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    prober.sweep(now)
    upgrade = find_upgrade(state, now, cfg, sustain={})
    replacement = pick_candidate(state, now, cfg, exclude_exit_ips=state.live_exit_ips())
    return {
        "at": iso(now),
        "would_upgrade": (
            {"lane": upgrade[0], "candidate": upgrade[1]} if upgrade else None
        ),
        "best_available_candidate": replacement,
        "upgrades_last_hour": state.upgrades_in_last_hour(now),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="manager")
    parser.add_argument("--bootstrap", action="store_true",
                        help="ensure every lane conf exists, then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="probe and print the plan without changing anything")
    parser.add_argument("--config", default="/app/config.yaml")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","msg":"%(message)s"}',
    )

    cfg = load_config(args.config)
    template = open(cfg.template_path, encoding="utf-8").read()
    state = State.load(cfg.state_path)

    if args.bootstrap:
        created = bootstrap(cfg, template, load_endpoints(cfg.endpoints_path), state)
        log.info("bootstrap created %d lane confs: %s", len(created), created)
        return 0

    adopted = reconcile_lanes(cfg, state)
    log.info("reconciled %d lane(s) from disk; managing %d lane(s)",
             adopted, len(state.lanes))

    docker = DockerControl()
    host_egress_ip = detect_host_egress_ip(cfg)
    if host_egress_ip is None:
        log.warning("could not determine the host's own egress IP; leak detection is DISABLED")
    else:
        log.info("host egress IP is %s; lanes matching it will be treated as leaks",
                 host_egress_ip)
    prober = Prober(cfg, state, docker, template, host_egress_ip=host_egress_ip,
                    checkpoint=lambda: state.save(cfg.state_path))

    if args.dry_run:
        print(json.dumps(dry_run(cfg, state, prober), indent=2))
        return 0

    haproxy = HaproxyAdmin(cfg.haproxy_socket, cfg.haproxy_backend)
    swapper = Swapper(cfg, state, haproxy, docker, template, host_egress_ip=host_egress_ip)
    serve_status(cfg, state)
    log.info("rotator-manager starting: %d lanes, status on :%d",
             cfg.lane_count, cfg.status_port)
    RotatorLoop(cfg, state, haproxy, docker, prober, swapper,
                host_egress_ip=host_egress_ip).run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
