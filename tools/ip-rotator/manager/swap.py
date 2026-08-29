"""Move one lane onto a new endpoint, transactionally.

drain -> write conf -> restart -> verify -> ready, with rollback on failure.
A lane that cannot be made healthy is LEFT DRAINED rather than returned to
service: a drained lane is strictly better than one HAProxy believes is fine
while it black-holes requests.
"""
from __future__ import annotations

import logging
import os
import time

from .dockerctl import DockerControl
from .exitcheck import check_exit
from .state import iso
from .wgconf import lane_conf_path, render_conf, write_conf_atomic

log = logging.getLogger("rotator.swap")

# Roll back only when the endpoint we are leaving was actually serving traffic.
# A lane being replaced for "down" or "leak" is broken, so restoring it just
# reinstates the fault; the caller should try the next candidate instead.
ROLLBACK_REASONS = ("upgrade", "duplicate")


class Swapper:
    def __init__(self, cfg, state, haproxy, docker, template: str, *, checker=check_exit,
                 sleep=time.sleep, clock=time.monotonic,
                 host_egress_ip: str | None = None, session=None):
        self.cfg = cfg
        self.state = state
        self.haproxy = haproxy
        self.docker = docker
        self.template = template
        self.checker = checker
        self._sleep = sleep
        self._clock = clock
        self.host_egress_ip = host_egress_ip
        self.session = session

    def server_name(self, lane: int) -> str:
        return f"{self.cfg.lane_server_prefix}{lane}"

    def lane_proxy_url(self, lane: int) -> str:
        return f"http://{self.cfg.lane_server_prefix}{lane}:8888"

    def _drain(self, lane: int) -> None:
        self.haproxy.set_server_state(self.server_name(lane), "drain")
        waited = 0
        while waited < self.cfg.drain_wait_seconds:
            if self.haproxy.server_sessions(self.server_name(lane)) == 0:
                return
            self._sleep(1)
            waited += 1

    def _verify_until_deadline(self, lane: int, host: str):
        """Give the tunnel time to come up, then keep checking until it does.

        A fixed sleep would be guesswork: a fast endpoint is ready in seconds, a
        slow one needs longer, and a dead one never will. Settle once, then retry
        within verify_timeout_seconds and take the first healthy answer.
        """
        if self.cfg.probe_settle_seconds:
            self._sleep(self.cfg.probe_settle_seconds)

        deadline = self._clock() + self.cfg.verify_timeout_seconds
        attempt = 0
        while True:
            attempt += 1
            result = self.checker(self.lane_proxy_url(lane), host,
                                  host_egress_ip=self.host_egress_ip, cfg=self.cfg,
                                  session=self.session)
            if result.status == "ok":
                if attempt > 1:
                    log.info("lane %s came up on %s after %d attempt(s)", lane, host, attempt)
                return result
            if self._clock() >= deadline:
                log.info("lane %s gave up on %s after %d attempt(s)", lane, host, attempt)
                return result
            self._sleep(self.cfg.probe_settle_seconds or 1)

    def _apply(self, lane: int, host: str, now: float, score: float = 0.0) -> bool:
        """Write the conf, restart, and verify. Returns True if the lane is healthy."""
        conf = render_conf(self.template, host, chosen_at=iso(now), score=score)
        write_conf_atomic(lane_conf_path(self.cfg.wg_dir, lane), conf)

        container = DockerControl.lane_container(self.cfg, lane)
        self.docker.restart(container)
        if not self.docker.wait_running(container, timeout=self.cfg.verify_timeout_seconds):
            log.warning("lane %s container never reached running after restart", lane)
            return False

        # A container reports "running" the instant Docker starts it, long before
        # wg-quick has finished the handshake and tinyproxy is listening. Verifying
        # immediately measured a ProxyError roughly one second in and declared every
        # swap failed -- on the live stack all three replacements rolled back for
        # this reason alone, so no lane could ever actually be replaced.
        result = self._verify_until_deadline(lane, host)

        self.state.record_probe(host, result.status, result.latency_ms, result.exit_ip,
                                result.discogs_remaining, now, self.cfg)
        if result.status != "ok":
            log.warning("lane %s verification failed on %s: %s (%s)",
                        lane, host, result.status, result.detail)
            return False

        lane_rec = self.state.lane(lane)
        lane_rec.endpoint = host
        lane_rec.exit_ip = result.exit_ip
        lane_rec.assigned_at = iso(now)
        lane_rec.last_verified_at = iso(now)
        lane_rec.consecutive_down = 0
        return True

    def swap_lane(self, lane: int, candidate: str, reason: str, now: float) -> bool:
        lane_rec = self.state.lane(lane)
        previous_host = lane_rec.endpoint
        # NOT lane_rec.state: a DOWN lane is still administratively "ready", so
        # that test rolled a dead lane straight back onto its dead endpoint.
        # The reason is what says whether the old endpoint was actually working.
        was_healthy = reason in ROLLBACK_REASONS
        conf_path = lane_conf_path(self.cfg.wg_dir, lane)
        previous_conf = (
            open(conf_path, encoding="utf-8").read() if os.path.exists(conf_path) else None
        )

        self._drain(lane)
        lane_rec.state = "drain"

        if self._apply(lane, candidate, now):
            lane_rec.state = "ready"
            self.haproxy.set_server_state(self.server_name(lane), "ready")
            self.state.add_swap(lane, previous_host, candidate, reason, now)
            if previous_host:
                self.state.start_cooloff(previous_host, now, self.cfg)
            return True

        # Failed. Roll back only if the lane had something worth restoring.
        if was_healthy and previous_conf is not None and previous_host:
            log.warning("rolling lane %s back to %s", lane, previous_host)
            write_conf_atomic(conf_path, previous_conf)
            container = DockerControl.lane_container(self.cfg, lane)
            self.docker.restart(container)
            self.docker.wait_running(container, timeout=self.cfg.verify_timeout_seconds)
            lane_rec.endpoint = previous_host
            lane_rec.state = "ready"
            self.haproxy.set_server_state(self.server_name(lane), "ready")
        else:
            log.error("lane %s left drained: no working endpoint", lane)
            lane_rec.state = "failed"

        return False
