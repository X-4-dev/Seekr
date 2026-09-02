"""Verification for permanent, operator-owned exits.

A static lane is an HAProxy backend whose WireGuard config the operator owns and
the manager never touches: never swapped, never regenerated, never chosen by
scoring. HAProxy's own check proves only that tinyproxy answered and that
something reached the internet -- not that the traffic left through the tunnel.
The proxy-vpn entrypoint falls back to DIRECT EGRESS when its config is missing,
and on 2026-08-29 all 14 lanes silently egressed as the host with every
healthcheck reporting healthy. check_exit is what sees that: it measures the
exit address and returns `leak` when it equals the host's own.

HAProxy cannot be made to check these harder in place -- health-check parameters
are per-BACKEND, not per-server -- which is why this lives in the manager.

NOTHING here writes to State. state.endpoints feeds scoring._eligible, so a
record there would make a static lane a candidate ROTATOR endpoint and could put
`Endpoint = la1:51820` into a lane conf; state.lanes is iterated by tick_fast and
tick_verify, which would try to swap it. Health is in-memory and rebuilt on
restart: reset() plus the next check re-establish it within one verify interval,
and nothing here is worth persisting.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .exitcheck import check_exit
from .state import iso

log = logging.getLogger("rotator.static")


@dataclass
class StaticLaneHealth:
    name: str
    status: str = "unknown"
    exit_ip: str | None = None
    drained: bool = False
    consecutive_failures: int = 0
    last_checked_at: str | None = None
    detail: str = ""


class StaticLaneMonitor:
    def __init__(self, cfg, haproxy, *, host_egress_ip: str | None = None,
                 checker=check_exit, session=None, clock=time.time):
        self.cfg = cfg
        self.haproxy = haproxy
        self.host_egress_ip = host_egress_ip
        self.checker = checker
        self.session = session
        self._clock = clock
        self.lanes: dict[str, StaticLaneHealth] = {
            name: StaticLaneHealth(name=name) for name in cfg.static_lanes
        }

    def proxy_url(self, name: str) -> str:
        return f"http://{name}:8888"

    def reset(self) -> None:
        """Force every static lane back into rotation, once, at startup.

        `drain` is an ADMIN state and outranks HAProxy's health check, so a
        manager that died holding a lane drained would strand it out of
        rotation with HAProxy insisting it is fine.
        """
        for health in self.lanes.values():
            try:
                self.haproxy.set_server_state(health.name, "ready")
                health.drained = False
            except Exception:
                # Left marked drained deliberately. Clearing the flag after a
                # FAILED command would make tick() believe HAProxy already has
                # the lane in rotation, so it would never issue `ready` again
                # and a lane HAProxy still has drained would stay drained.
                health.drained = True
                log.warning("could not force static lane %s ready at startup; "
                            "the next passing check will retry", health.name)

    def _check_once(self, name: str):
        """Check, re-checking a FAILURE before believing it.

        Mirrors loop._verify_once but is deliberately not it. That one is
        lane-indexed, and it passes state.samples_for(host), which returns the
        exit_sample_budget burst FOREVER for a host that never records samples.
        The burst exists to identify a rotating residential pool before it can
        win a lane; a static lane is never assigned and never benched, so here
        it would buy nothing and cost 8 trace fetches per lane per interval.
        """
        for _ in range(self.cfg.verify_failure_confirmations + 1):
            result = self.checker(self.proxy_url(name), name,
                                  host_egress_ip=self.host_egress_ip,
                                  cfg=self.cfg, session=self.session,
                                  samples=self.cfg.exit_samples)
            if result.status == "ok":
                return result
        return result

    def tick(self, now: float) -> None:
        for name in sorted(self.lanes):
            health = self.lanes[name]
            result = self._check_once(name)
            health.status = result.status
            health.detail = result.detail
            health.last_checked_at = iso(now)

            if result.status == "ok":
                health.exit_ip = result.exit_ip
                health.consecutive_failures = 0
                if health.drained:
                    log.info("static lane %s recovered on %s; returning it to rotation",
                             name, result.exit_ip)
                    self.haproxy.set_server_state(name, "ready")
                    health.drained = False
                continue

            health.consecutive_failures += 1
            if not health.drained:
                log.warning("static lane %s failed verification: %s (%s); draining",
                            name, result.status, result.detail)
                self.haproxy.set_server_state(name, "drain")
                health.drained = True
