"""Drive the vpn-probe container through candidate endpoints.

The probe is re-pointed exactly the way a lane is -- rewrite the conf, restart
the container -- so a probe result means precisely what a lane result means.

Two provider invariants are enforced in `sweep`, both consequences of every
endpoint sharing one keypair: never probe an endpoint a live lane is using, and
never probe one still inside its post-swap cool-off.
"""
from __future__ import annotations

import socket
import time

from .exitcheck import ProbeResult, check_exit, check_exit_settled
from .state import iso
from .wgconf import probe_conf_path, render_conf, write_conf_atomic


def resolve_ips(host: str) -> list[str]:
    """A records for `host`, resolved on the manager, outside any tunnel.

    Resolution deliberately does not happen inside a lane or the probe: their
    only resolver is the in-tunnel DNS = 10.8.8.8, which is unreachable exactly
    when the tunnel is the thing that is broken.
    """
    try:
        infos = socket.getaddrinfo(host, None, family=socket.AF_INET)
    except OSError:
        return []
    return sorted({info[4][0] for info in infos})


def load_endpoints(path: str) -> list[str]:
    hosts = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#"):
                hosts.append(line)
    return hosts


class Prober:
    def __init__(self, cfg, state, docker, template: str, *, checker=check_exit,
                 sleep=time.sleep, host_egress_ip: str | None = None, session=None,
                 resolver=resolve_ips, checkpoint=None, clock=time.monotonic,
                 should_stop=None):
        self.cfg = cfg
        self.state = state
        self.docker = docker
        self.template = template
        self.checker = checker
        self._sleep = sleep
        self.host_egress_ip = host_egress_ip
        self.session = session
        self.resolver = resolver
        # Called after each probe so a sweep's results survive a restart:
        # a full sweep is minutes of work and used to be lost wholesale.
        self.checkpoint = checkpoint
        self._clock = clock
        # Checked between hosts so a shutdown does not have to sit through the
        # rest of the batch. One probe is a container restart plus up to
        # probe_verify_seconds, so each one skipped is real grace-period budget.
        self.should_stop = should_stop

    def probe(self, host: str, now: float) -> ProbeResult:
        ips = self.resolver(host)
        self.state.record(host).resolved_ips = ips
        if not ips:
            # Bail before spending a restart: wg-quick would fail to start anyway.
            result = ProbeResult(host, "dead", detail="hostname did not resolve")
            self.state.record_probe(host, result.status, None, None, None, now, self.cfg,
                                    detail=result.detail, context="sweep")
            return result

        conf = render_conf(self.template, host, chosen_at=iso(now), score=0.0)
        write_conf_atomic(probe_conf_path(self.cfg.wg_dir), conf)

        self.docker.restart(self.cfg.probe_container)
        if not self.docker.wait_running(self.cfg.probe_container,
                                        timeout=self.cfg.verify_timeout_seconds):
            result = ProbeResult(host, "dead", detail="probe container never reached running")
        else:
            # Settle AND retry: a single check after a fixed settle marked
            # genuinely healthy endpoints dead, which silently shrinks the pool
            # the whole system gets to choose from.
            result = check_exit_settled(
                self.cfg.probe_proxy_url, host,
                host_egress_ip=self.host_egress_ip, cfg=self.cfg,
                budget_seconds=self.cfg.probe_verify_seconds,
                settle_seconds=self.cfg.probe_settle_seconds,
                sleep=self._sleep, clock=self._clock, session=self.session,
                checker=self.checker,
                # A new endpoint bursts so a rotating pool is identified BEFORE
                # it can ever hold a lane; a measured one is back to the free
                # samples check_exit already takes.
                samples=self.state.samples_for(host, self.cfg),
            )

        self.state.record_probe(host, result.status, result.latency_ms, result.exit_ip,
                                result.discogs_remaining, now, self.cfg,
                                detail=result.detail, context="sweep",
                                exit_ips=result.exit_ips)
        return result

    def sweep(self, now: float, hosts: list[str] | None = None) -> list[ProbeResult]:
        if hosts is None:
            hosts = load_endpoints(self.cfg.endpoints_path)
        live = self.state.live_endpoints()
        results = []
        for host in hosts:
            if self.should_stop is not None and self.should_stop():
                break
            if host in live:
                continue
            if not self.state.is_available(host, now):
                continue
            results.append(self.probe(host, now))
            if self.checkpoint is not None:
                self.checkpoint()
        return results
