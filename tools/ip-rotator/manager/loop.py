"""The three cadences.

fast   (30s)  read HAProxy stats -- free, catches a lane HAProxy has marked DOWN
verify (5min) fetch each lane's exit identity directly -- catches leaks and
              duplicate exit IPs, which a reachability check cannot see
sweep  (1h)   probe the benched pool and consider an opportunistic upgrade

Failure-driven swaps (down / leak / duplicate) bypass the hourly upgrade budget;
a dead lane must always be replaceable.
"""
from __future__ import annotations

import logging
import threading
import time

from .exitcheck import check_exit
from .probe import load_endpoints, resolve_ips
from .rotatinglist import write_rotating_list
from .scoring import find_upgrade, pick_candidate
from .state import iso

log = logging.getLogger("rotator.loop")


class RotatorLoop:
    def __init__(self, cfg, state, haproxy, docker, prober, swapper, *,
                 checker=check_exit, clock=time.time, sleep=None,
                 host_egress_ip: str | None = None, session=None,
                 resolver=resolve_ips, stop: threading.Event | None = None,
                 static_monitor=None):
        # The poll sleep is where the loop spends nearly all of its time, so a
        # stop request has to be able to interrupt it. Event.wait returns the
        # moment the flag is set; time.sleep would resume after the handler
        # (PEP 475) and hold the shutdown for up to fast_poll_seconds.
        self._stop = stop if stop is not None else threading.Event()
        self._sleep = sleep if sleep is not None else self._stop.wait
        self.cfg = cfg
        self.state = state
        self.haproxy = haproxy
        self.docker = docker
        self.prober = prober
        self.swapper = swapper
        self.checker = checker
        self.resolver = resolver
        self._clock = clock
        self.host_egress_ip = host_egress_ip
        self.session = session
        # Permanent operator-owned exits. None means the deployment has none,
        # which is why every cadence below tolerates its absence.
        self.static_monitor = static_monitor
        self.sustain: dict[int, int] = {}
        self._sweep_queue: list[str] = []
        # Back-dated so the first verify lands one STARTUP GRACE from now, not
        # ~1s (which measures tunnels that have not handshaked and charges every
        # lane a false `dead` probe -- tick_verify calls check_exit directly, and
        # check_exit has no settle-and-retry) and not a full interval (which
        # would mean a manager restarting oftener than verify_interval_seconds
        # never verified at all, silently disabling leak and duplicate detection).
        self._started = clock()
        grace = min(cfg.startup_grace_seconds, cfg.verify_interval_seconds)
        self._last_verify = self._started - cfg.verify_interval_seconds + grace
        # The sweep is deliberately NOT seeded: it goes through check_exit_settled,
        # so a cold start costs it nothing and the benched pool is worth probing
        # immediately.
        self._last_sweep = 0.0
        self._save_failures = 0

    # ---- helpers -----------------------------------------------------

    def _server(self, lane: int) -> str:
        return f"{self.cfg.lane_server_prefix}{lane}"

    def _lane_proxy_url(self, lane: int) -> str:
        return f"http://{self.cfg.lane_server_prefix}{lane}:8888"

    def _replace(self, lane: int, reason: str, now: float) -> bool:
        """Try candidates until one sticks, up to cfg.swap_attempts.

        Candidates tried in this call are excluded explicitly. A failed swap
        usually penalty-boxes the endpoint, but not always -- when the container
        never reaches running, _apply bails before recording anything -- and
        relying on another module's side effect would silently retry the same
        dead candidate swap_attempts times.
        """
        tried: set[str] = set()
        for attempt in range(1, self.cfg.swap_attempts + 1):
            candidate = pick_candidate(
                self.state, now, self.cfg,
                exclude_exit_ips=self.state.live_exit_ips(exclude_lane=lane),
                exclude_hosts=tried,
            )
            if candidate is None:
                log.warning("lane %s needs replacing (%s) but no candidate qualifies",
                            lane, reason)
                return False
            tried.add(candidate)
            log.info("replacing lane %s (%s) with %s [attempt %d/%d]",
                     lane, reason, candidate, attempt, self.cfg.swap_attempts)
            if self.swapper.swap_lane(lane, candidate, reason, now):
                return True
        log.error("lane %s: %d candidate(s) failed to come up", lane, self.cfg.swap_attempts)
        return False

    def _verify_once(self, lane: int, host: str):
        """Check a lane, re-checking a FAILURE before believing it.

        check_exit is a single shot -- no settle-and-retry, unlike the swap and
        probe paths -- and it fetches MusicBrainz AND Discogs through every lane
        every 5 minutes. So one upstream hiccup fails all 14 lanes in the same
        pass and writes 14 penalties against endpoints that are fine. That is
        the common-mode signature in the first run's data: eight never-swapped
        lanes all at 4-5 failures out of 19, across eight unrelated countries.

        The retry is paid ONLY on failure, so a healthy pass costs exactly what
        it did before, and a genuinely dead lane costs one extra fast refusal.
        Acting on a fault is not delayed -- the caller still swaps on this same
        tick; only the decision to record it as evidence is confirmed first.
        """
        for _ in range(self.cfg.verify_failure_confirmations + 1):
            result = self.checker(self._lane_proxy_url(lane), host,
                                  host_egress_ip=self.host_egress_ip, cfg=self.cfg,
                                  session=self.session,
                                  samples=self.state.samples_for(host, self.cfg))
            if result.status == "ok":
                return result
        return result

    # ---- cadences ----------------------------------------------------

    def _in_startup_grace(self, now: float) -> bool:
        return now < self._started + self.cfg.startup_grace_seconds

    def tick_fast(self, now: float) -> None:
        # A lane whose tunnel has not handshaked yet is DOWN to HAProxy but is
        # not a lane that has failed. Measured live 2026-08-29 20:39:25: two
        # lanes were replaced exactly down_polls_before_swap x fast_poll_seconds
        # after the manager started, abandoning ch-01 and uk-01 -- both healthy,
        # both merely booting -- and penalising them for it. Counting is reset
        # rather than merely paused, so a lane is not swapped the instant the
        # grace expires on evidence gathered while it was still coming up.
        booting = self._in_startup_grace(now)
        for lane in sorted(self.state.lanes):
            rec = self.state.lanes[lane]
            status = self.haproxy.server_status(self._server(lane))
            if booting:
                rec.consecutive_down = 0
                continue
            if status == "DOWN":
                rec.consecutive_down += 1
                if rec.consecutive_down >= self.cfg.down_polls_before_swap:
                    rec.consecutive_down = 0
                    self._replace(lane, "down", now)
            else:
                rec.consecutive_down = 0

    def tick_verify(self, now: float) -> None:
        seen: dict[str, int] = {}
        unverified: list[int] = []
        for lane in sorted(self.state.lanes):
            # A whole pass costs 86s measured, so refusing to ENTER this phase
            # is not enough on its own -- a stop landing inside it would still
            # outlast the grace period and be SIGKILLed. Returning here also
            # skips the deferred duplicate judgement below, which is what keeps
            # a half-finished pass from acting on a partial view of the lanes.
            if self._stop.is_set():
                return
            rec = self.state.lanes[lane]

            if rec.state == "failed":
                # Left drained by a failed swap. tick_fast cannot recover this:
                # verification fails precisely when the tunnel is UP but the exit
                # is blocked or leaking, and HAProxy reports such a lane as fine,
                # so the DOWN path never fires. find_upgrade skips non-ready lanes
                # too, which would strand it forever. Retry it here instead --
                # every candidate it tries is still penalty-boxed and cool-off
                # gated, and this is the 5 minute cadence, not the 30 second one.
                log.info("retrying lane %s, left drained by an earlier failed swap", lane)
                self._replace(lane, "down", now)
                continue

            if not rec.endpoint:
                continue
            result = self._verify_once(lane, rec.endpoint)
            rec.last_verified_at = iso(now)
            self._ensure_resolved(rec.endpoint)

            # This is a real measurement through the real lane, and it is the ONLY
            # source of quality data for a live endpoint: the sweep deliberately
            # skips anything a lane is using, so without recording it here a live
            # lane's latency_ewma_ms stays None forever, its score stays 0, and
            # find_upgrade filters it out -- making opportunistic upgrades dead code.
            self.state.record_probe(rec.endpoint, result.status, result.latency_ms,
                                    result.exit_ip, result.discogs_remaining,
                                    now, self.cfg, detail=result.detail,
                                    context="lane-verify", lane=lane,
                                    exit_ips=result.exit_ips)

            if result.status == "leak":
                self._replace(lane, "leak", now)
                continue
            if result.status == "ipv6":
                log.warning("lane %s egressed IPv6 on %s; MusicBrainz does not "
                            "answer over v6, so the lane is replaced", lane, rec.endpoint)
                self._replace(lane, "ipv6", now)
                continue
            # Checked even when the verify PASSED, which is the dangerous case:
            # a rotating pool answered a working IPv4 address on the one request
            # we measured, and owes us nothing on the next. The flag is whatever
            # the record_probe above just concluded, so a lane is moved on the
            # first pass that identifies its endpoint.
            if not self.cfg.allow_ipv6_exits and self.state.record(rec.endpoint).rotating:
                log.warning("lane %s holds %s, classified rotating (%s); replacing",
                            lane, rec.endpoint,
                            self.state.record(rec.endpoint).rotating_reason)
                self._replace(lane, "rotating", now)
                continue
            if result.status != "ok":
                # Judged after the loop, against the lanes that did verify.
                unverified.append(lane)
                continue

            rec.exit_ip = result.exit_ip
            if result.exit_ip in seen:
                log.warning("lane %s duplicates lane %s on %s",
                            lane, seen[result.exit_ip], result.exit_ip)
                self._replace(lane, "duplicate", now)
                continue
            seen[result.exit_ip] = lane

        # A lane whose check failed still occupies its last known address --
        # swap.py only writes lane exit_ip after a verified swap, so it is the
        # address of the endpoint the lane still holds, not a stale guess. Left
        # unjudged, a duplicate pair only ever surfaced when both lanes passed
        # in the same pass, which is precisely what a flaky pair does not do.
        # Deferring keeps the healthy lane on the address and moves the other.
        for lane in unverified:
            rec = self.state.lanes[lane]
            if not rec.exit_ip:
                continue
            if rec.exit_ip in seen:
                log.warning("lane %s duplicates lane %s on %s (last known address)",
                            lane, seen[rec.exit_ip], rec.exit_ip)
                # NOT "duplicate": that reason is in swap.py's ROLLBACK_REASONS
                # because it used to mean a lane that had just verified. This one
                # failed its own check, so restoring it reinstates both the fault
                # and the shared address -- undoing the swap this fix exists to
                # make. Leave it drained; the `failed` branch above retries it.
                self._replace(lane, "duplicate-unverified", now)
                continue
            # Claim it, so a pair that both failed still resolves to one lane.
            seen[rec.exit_ip] = lane
        self._last_verify = now

    def tick_static(self, now: float) -> None:
        """Verify the permanent operator-owned exits.

        Shares tick_verify's cadence and its startup grace: _last_verify is
        back-dated in __init__ so the first pass lands one startup_grace_seconds
        after start, and these tunnels need to handshake exactly as the lanes do.

        Nothing here touches state -- see manager/staticlanes.py for why that is
        load-bearing rather than tidy.
        """
        if self.static_monitor is None:
            return
        self.static_monitor.tick(now)

    def _ensure_resolved(self, host: str) -> None:
        """Record the endpoint's A records once, if nothing has yet.

        resolved_ips was written ONLY by Prober.probe(), and the sweep skips any
        endpoint a lane is using -- so the manager had no DNS for the 14
        endpoints it watches most closely. Measured live: 9 of 14 lane endpoints
        had `resolved_ips: []`, including both rotating ones.

        It matters because exit-vs-A-record separates a fixed exit from a
        rotating residential pool: de-dus1 and cz-01 answered with one address
        8/8 times and it is their A record, while auau and au-stream gave 8
        DIFFERENT addresses in 8 requests, none of them theirs.

        Resolved once, not per tick: this cadence already costs 86s measured,
        and 14 blocking getaddrinfo calls per pass is latency it does not need.
        """
        erec = self.state.record(host)
        if erec.resolved_ips:
            return
        try:
            erec.resolved_ips = self.resolver(host)
        except OSError:
            log.warning("could not resolve %s; leaving its A records unknown", host)

    def _load_sweep_hosts(self) -> list[str]:
        try:
            return load_endpoints(self.cfg.endpoints_path)
        except OSError:
            log.warning("could not read %s; sweeping nothing", self.cfg.endpoints_path)
            return []

    def tick_sweep(self, now: float) -> None:
        """Probe one BATCH of benched endpoints, not the whole pool.

        A full pass is ~48 container restarts. Doing it in one call blocked the
        loop for ~10 minutes, during which tick_fast never ran and a dead lane
        stayed dead -- measured on the live stack, where three DOWN lanes went
        13 minutes without a single replacement attempt. The pass is now spread
        across iterations so the reactive path keeps its 30s cadence.
        """
        if not self._sweep_queue:
            if now - self._last_sweep < self.cfg.sweep_interval_seconds:
                return
            self._sweep_queue = self._load_sweep_hosts()
            log.info("starting sweep pass over %d endpoint(s)", len(self._sweep_queue))

        batch = self._sweep_queue[: self.cfg.sweep_batch]
        del self._sweep_queue[: self.cfg.sweep_batch]
        self.prober.sweep(now, hosts=batch)

        if self._sweep_queue:
            return  # pass still in progress; upgrades are judged on a full pass

        self._last_sweep = now
        # A completed pass is the only moment the pool has been looked at as a
        # whole, so it is the honest point to re-derive the report. Written
        # every pass, not only when it changes: the file's own mtime is then
        # evidence that a pass finished, and probes_since_rotation -- the case
        # for a re-homed endpoint -- has moved on every row anyway.
        write_rotating_list(self.cfg.rotating_list_path, self.state, now)
        rotating = self.state.rotating_endpoints()
        if rotating:
            log.info("sweep pass complete; %d rotating endpoint(s) benched: %s",
                     len(rotating), ", ".join(sorted(rotating)),
                     extra={"fields": {"event": "sweep-complete",
                                       "rotating": sorted(rotating)}})
        upgrade = find_upgrade(self.state, now, self.cfg, self.sustain)
        if upgrade is None:
            self.sustain.clear()
            return

        lane, candidate = upgrade
        self.sustain[lane] = self.sustain.get(lane, 0) + 1
        if self.sustain[lane] >= self.cfg.upgrade_sustain_sweeps:
            self.sustain.pop(lane, None)
            log.info("upgrading lane %s to %s", lane, candidate)
            self.swapper.swap_lane(lane, candidate, "upgrade", now)

    def _save(self) -> None:
        """Persist, but never let a failed write cancel the rest of the tick.

        Caught live 2026-08-29 20:07:55: os.replace on the Docker Desktop bind
        mount raised PermissionError once in 13 minutes. The save sat inside
        run_forever's try, so that ONE hiccup skipped tick_verify AND tick_sweep
        for the whole iteration -- a filesystem blip silently costing a
        leak/duplicate check and a sweep probe, tens of them over a soak.

        A lost write costs nothing: state lives in memory and the next save
        persists it. A lost verify is gone for good. So the write is the part
        that gets to fail.
        """
        try:
            self.state.save(self.cfg.state_path)
            self._save_failures = 0
        except OSError as exc:
            self._save_failures += 1
            log.warning("could not persist state (%s); the tick continues and the "
                        "next save will carry it [%d consecutive]",
                        exc, self._save_failures)

    # ---- driver ------------------------------------------------------

    def request_stop(self) -> None:
        """Ask run_forever to finish the current phase and return.

        Safe to call from a signal handler: it only sets the flag, which also
        wakes the poll sleep.
        """
        self._stop.set()

    def run_forever(self) -> None:
        while not self._stop.is_set():
            now = self._clock()
            try:
                # Save after EACH phase. The first iteration runs a full sweep,
                # which is minutes of container restarts; saving only at the end
                # meant a restart during that window discarded everything learned.
                self.tick_fast(now)
                self._save()
                # Re-checked between phases rather than only at the top: a stop
                # arriving mid-tick must not START another phase. tick_verify is
                # 14 exit checks and tick_sweep restarts a container, so entering
                # either one needlessly is what pushes a stop past its grace
                # period and back into a SIGKILL.
                if (not self._stop.is_set()
                        and now - self._last_verify >= self.cfg.verify_interval_seconds):
                    self.tick_verify(now)
                    self._save()
                    # After tick_verify, inside its guard: tick_verify sets
                    # _last_verify at its end, so this shares the cadence rather
                    # than needing a second one. No _save follows -- static lane
                    # health is in-memory by design and nothing was written.
                    if not self._stop.is_set():
                        self.tick_static(now)
                if not self._stop.is_set():
                    self.tick_sweep(now)
                    self._save()
            except Exception:
                log.exception("tick failed; continuing")
            if self._stop.is_set():
                break
            self._sleep(self.cfg.fast_poll_seconds)

        # Lanes are deliberately left running: they are separate containers and
        # compose stops them itself. The manager's only shutdown duty is that
        # the tick it was part-way through is on disk.
        self._save()
        log.info("stopped cleanly; state persisted")
