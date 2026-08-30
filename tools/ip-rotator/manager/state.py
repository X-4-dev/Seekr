"""Persistent manager state.

Persisted deliberately: without it every redeploy would re-try known-dead
endpoints and re-learn the whole pool from scratch.

Epoch seconds are used for all arithmetic (penalty_until, cooloff_until);
ISO-8601 UTC strings are used for human-facing fields only.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field

log = logging.getLogger("rotator.state")

EWMA_ALPHA = 0.3
SWAP_LOG_LIMIT = 200
FAILURE_STATUSES = ("dead", "blocked", "leak")


def iso(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def _from_dict(record_cls, data: dict):
    """Build a record, ignoring keys this version of the dataclass lacks."""
    known = {f.name for f in dataclasses.fields(record_cls)}
    unknown = sorted(set(data) - known)
    if unknown:
        log.warning("%s: ignoring unrecognised field(s) %s",
                    record_cls.__name__, ", ".join(unknown))
    return record_cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class EndpointRecord:
    resolved_ips: list[str] = field(default_factory=list)
    exit_ip: str | None = None
    latency_ewma_ms: float | None = None
    discogs_remaining: int | None = None
    success_count: int = 0
    fail_count: int = 0
    last_probe_at: str | None = None
    last_result: str | None = None
    penalty_level: int = 0
    penalty_until: float | None = None
    cooloff_until: float | None = None


@dataclass
class LaneRecord:
    endpoint: str | None = None
    assigned_at: str | None = None
    exit_ip: str | None = None
    last_verified_at: str | None = None
    consecutive_down: int = 0
    state: str = "ready"


class State:
    VERSION = 1

    def __init__(self) -> None:
        self.endpoints: dict[str, EndpointRecord] = {}
        self.lanes: dict[int, LaneRecord] = {}
        self.swaps: list[dict] = []

    # ---- persistence -------------------------------------------------

    @classmethod
    def load(cls, path: str) -> "State":
        """Load, tolerating a file written by a different version of this code.

        This used to be a bare `EndpointRecord(**v)`, so a field REMOVED in a
        later version made every existing state file raise TypeError -- and it
        raises in main(), before run_forever's try block, so the manager would
        crash-loop under `restart: unless-stopped` having lost the entire
        accumulator. VERSION was written into the file and never read back.

        Unknown fields are dropped with a warning rather than being fatal:
        losing one field is recoverable, losing the whole history is not.
        """
        state = cls()
        if not os.path.exists(path):
            return state
        raw = json.loads(open(path, encoding="utf-8").read())

        version = raw.get("version", cls.VERSION)
        if version != cls.VERSION:
            log.warning("state file is version %s and this manager writes %s; "
                        "loading what it recognises", version, cls.VERSION)

        state.endpoints = {k: _from_dict(EndpointRecord, v)
                           for k, v in raw.get("endpoints", {}).items()}
        state.lanes = {int(k): _from_dict(LaneRecord, v)
                       for k, v in raw.get("lanes", {}).items()}
        state.swaps = list(raw.get("swaps", []))
        return state

    # os.replace on a Docker Desktop bind mount raised PermissionError once in
    # 13 minutes of live running. The window is short -- whatever holds the
    # destination lets go -- so a couple of retries turn a lost write into a
    # slightly slower one. Kept small: a genuinely unwritable /state must still
    # surface rather than stall the loop.
    REPLACE_ATTEMPTS = 3
    REPLACE_BACKOFF_SECONDS = 0.2

    def save(self, path: str, sleep=time.sleep) -> None:
        payload = {
            "version": self.VERSION,
            "endpoints": {k: dataclasses.asdict(v) for k, v in self.endpoints.items()},
            "lanes": {str(k): dataclasses.asdict(v) for k, v in self.lanes.items()},
            "swaps": self.swaps,
        }
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(1, self.REPLACE_ATTEMPTS + 1):
            try:
                os.replace(tmp, path)
                return
            except OSError:
                if attempt == self.REPLACE_ATTEMPTS:
                    raise
                log.warning("could not replace %s (attempt %d/%d); retrying",
                            path, attempt, self.REPLACE_ATTEMPTS)
                sleep(self.REPLACE_BACKOFF_SECONDS)

    # ---- endpoint bookkeeping ---------------------------------------

    def record(self, host: str) -> EndpointRecord:
        return self.endpoints.setdefault(host, EndpointRecord())

    def record_probe(self, host: str, status: str, latency_ms: float | None,
                     exit_ip: str | None, discogs_remaining: int | None,
                     now: float, cfg, *, detail: str = "",
                     context: str = "probe", lane: int | None = None) -> None:
        rec = self.record(host)
        rec.last_probe_at = iso(now)
        rec.last_result = status

        if status == "ok":
            rec.success_count += 1
            rec.exit_ip = exit_ip
            rec.discogs_remaining = discogs_remaining
            if latency_ms is not None:
                rec.latency_ewma_ms = (
                    latency_ms if rec.latency_ewma_ms is None
                    else EWMA_ALPHA * latency_ms + (1 - EWMA_ALPHA) * rec.latency_ewma_ms
                )
            rec.penalty_level = 0
            rec.penalty_until = None
        else:
            rec.fail_count += 1
            rec.penalty_level = min(rec.penalty_level + 1, len(cfg.penalty_ladder_seconds))
            backoff = cfg.penalty_ladder_seconds[rec.penalty_level - 1]
            if status == "blocked":
                backoff = max(backoff, cfg.blocked_penalty_floor_seconds)
            rec.penalty_until = now + backoff

        # Never let logging take down its caller. record_probe is called from
        # inside swap.py's transaction, between restarting a lane's container
        # and committing the lane -- an exception raised there would abandon
        # the swap and leave the lane drained. This mirrors _save's rule: a
        # lost write costs nothing because the next one carries it, while the
        # operation it interrupted is gone for good.
        #
        # The shipped StreamHandler swallows stream and formatter failures on
        # its own (verified: ENOSPC and a closed stream both survive). This
        # guard covers what it does not -- a handler whose emit() raises, which
        # propagates all the way out.
        try:
            self._log_probe(host, rec, status, latency_ms, exit_ip,
                            discogs_remaining, detail, context, lane)
        except Exception as exc:  # noqa: BLE001 - deliberately total
            # Reported the way logging reports its own handler failures: direct
            # to stderr, never back through logging, which could recurse.
            print(f"rotator: probe logging failed for {host}: {exc!r}",
                  file=sys.stderr)

    def _log_probe(self, host: str, rec: EndpointRecord, status: str,
                   latency_ms: float | None, exit_ip: str | None,
                   discogs_remaining: int | None, detail: str,
                   context: str, lane: int | None) -> None:
        """The only per-probe record that outlives the tick.

        Every counter this class keeps is cumulative and the state file holds
        only their latest value, so a snapshot series yields rates but never
        the sequence that produced them. Without these lines you can see that
        an endpoint was benched and never what it did beforehand -- which is
        the question a post-hoc review actually needs to answer.

        It lives here rather than at the call sites because this method is the
        one funnel all four of them pass through, and because the penalty just
        applied above is the most useful half of the record.

        Volume is bounded and known: at the shipped cadences that is ~5,100
        lines a day (14 lanes verified every 300s = 4,032, plus ~24 sweep
        passes over the endpoints no lane holds), and a probe line measures
        ~430 bytes -- call it 2.2 MB/day, which is what the 100 MB pinned in
        the compose file is sized against.
        """
        where = context if lane is None else f"{context} lane {lane}"
        if status == "ok":
            summary = f"probe ok {host} ({where})"
            if exit_ip:
                summary += f" {exit_ip}"
            if latency_ms is not None:
                summary += f" {latency_ms:.0f}ms"
        else:
            summary = f"probe {status} {host} ({where})"
            if detail:
                summary += f": {detail}"
            summary += f" -> penalty {rec.penalty_level}"

        log.info(summary, extra={"fields": {
            "event": "probe",
            "host": host,
            "status": status,
            "context": context,
            "lane": lane,
            # The measurement from THIS probe, never rec.exit_ip: that keeps
            # the last known good address, so on a failure it reads as a
            # perfectly healthy exit for an endpoint that just died.
            "exit_ip": exit_ip,
            "latency_ms": round(latency_ms, 1) if latency_ms is not None else None,
            "discogs_remaining": discogs_remaining,
            "detail": detail,
            "penalty_level": rec.penalty_level,
            "penalty_until": iso(rec.penalty_until) if rec.penalty_until else None,
            "success_count": rec.success_count,
            "fail_count": rec.fail_count,
        }})

    def start_cooloff(self, host: str, now: float, cfg) -> None:
        self.record(host).cooloff_until = now + cfg.cooloff_seconds

    def is_available(self, host: str, now: float) -> bool:
        rec = self.endpoints.get(host)
        if rec is None:
            return True
        if rec.penalty_until is not None and now < rec.penalty_until:
            return False
        if rec.cooloff_until is not None and now < rec.cooloff_until:
            return False
        return True

    # ---- lane bookkeeping -------------------------------------------

    def lane(self, lane: int) -> LaneRecord:
        return self.lanes.setdefault(lane, LaneRecord())

    def live_endpoints(self) -> set[str]:
        return {rec.endpoint for rec in self.lanes.values() if rec.endpoint}

    def live_exit_ips(self, exclude_lane: int | None = None) -> set[str]:
        return {
            rec.exit_ip
            for lane, rec in self.lanes.items()
            if rec.exit_ip and lane != exclude_lane
        }

    # ---- swap log ----------------------------------------------------

    def add_swap(self, lane: int, frm: str | None, to: str, reason: str, now: float) -> None:
        self.swaps.append(
            {"at": iso(now), "epoch": now, "lane": lane, "from": frm, "to": to, "reason": reason}
        )
        del self.swaps[:-SWAP_LOG_LIMIT]

    def upgrades_in_last_hour(self, now: float) -> int:
        return sum(
            1 for s in self.swaps
            if s.get("reason") == "upgrade" and now - s.get("epoch", 0) < 3600
        )
