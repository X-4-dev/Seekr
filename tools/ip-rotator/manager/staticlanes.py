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
from dataclasses import dataclass

from .exitcheck import check_exit
from .state import iso

log = logging.getLogger("rotator.static")


@dataclass
class StaticLaneHealth:
    name: str
    status: str = "unknown"
    exit_ip: str | None = None
    # The state HAProxy is KNOWN to hold, because a command setting it
    # succeeded. `None` means unknown -- no command has landed yet, or the last
    # one failed -- and unknown is neither "ready" nor "drain".
    #
    # This is deliberately not a bool. A bool conflates "what I want" with
    # "what HAProxy has", and the two diverge exactly when a command fails: a
    # failed startup `ready` recorded as `drained = True` made tick() skip the
    # drain a later failure called for, leaving a BROKEN lane serving traffic
    # while reporting it as drained.
    applied: str | None = None
    consecutive_failures: int = 0
    last_checked_at: str | None = None
    detail: str = ""

    @property
    def drained(self) -> bool:
        return self.applied == "drain"


class StaticLaneMonitor:
    def __init__(self, cfg, haproxy, *, host_egress_ip: str | None = None,
                 checker=check_exit, session=None):
        self.cfg = cfg
        self.haproxy = haproxy
        self.host_egress_ip = host_egress_ip
        self.checker = checker
        self.session = session
        self.lanes: dict[str, StaticLaneHealth] = {
            name: StaticLaneHealth(name=name) for name in cfg.static_lanes
        }

    def proxy_url(self, name: str) -> str:
        return f"http://{name}:8888"

    def _apply(self, health: StaticLaneHealth, desired: str) -> None:
        """Assert `desired` on HAProxy, EVERY tick, whatever we think it holds.

        Deliberately not conditional on `health.applied`. HAProxy's admin states
        live in its process, not on disk, so a restarted HAProxy comes back with
        every server `ready` -- while this process still believes it drained one.
        Skipping the command because "it is already drained" would then leave a
        broken lane back in rotation until the next failure changed the desired
        state, which for a permanently broken lane is never.

        Re-asserting also heals a command that was lost for any other reason: a
        transient socket error, or someone setting the state by hand. It costs
        one line on a unix socket per lane per verify interval.

        `applied` therefore records what HAProxy is KNOWN to hold, for /status
        and to keep the log quiet, but it never gates the command. A failed
        command records None -- unknown -- which is neither state.
        """
        try:
            self.haproxy.set_server_state(health.name, desired)
            health.applied = desired
        except Exception:
            health.applied = None
            log.warning("could not set static lane %s to %s; the next tick retries",
                        health.name, desired)

    def reset(self) -> None:
        """Force every static lane back into rotation, once, at startup.

        `drain` is an ADMIN state and outranks HAProxy's health check, so a
        manager that died holding a lane drained would strand it out of
        rotation with HAProxy insisting it is fine.

        This can legitimately fail: rotator-manager depends on haproxy with
        `service_started`, not healthy, so the admin socket may not be bound
        yet. That is why a failure here has to leave the state unknown.
        """
        for health in self.lanes.values():
            self._apply(health, "ready")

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
                if health.applied != "ready":
                    log.info("static lane %s verified on %s; returning it to rotation",
                             name, result.exit_ip)
                self._apply(health, "ready")
                continue

            health.consecutive_failures += 1
            if health.applied != "drain":
                log.warning("static lane %s failed verification: %s (%s); draining",
                            name, result.status, result.detail)
            self._apply(health, "drain")
