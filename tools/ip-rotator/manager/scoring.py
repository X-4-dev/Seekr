"""Score endpoints and choose which one a lane should move to.

Score is normalised to 0.0..1.0 where higher is better. It combines measured
latency, rolling success rate, and the Discogs rate-limit budget observed at
the exit IP -- a near-full budget means a fresh address, a depleted one means
a shared or already-burned address.
"""
from __future__ import annotations

LATENCY_FLOOR_MS = 50.0
DISCOGS_CEILING = 60.0


def score(rec) -> float:
    if rec.last_result != "ok" or rec.latency_ewma_ms is None:
        return 0.0

    latency_term = LATENCY_FLOOR_MS / max(rec.latency_ewma_ms, LATENCY_FLOOR_MS)

    attempts = rec.success_count + rec.fail_count
    success_rate = (rec.success_count / attempts) if attempts else 0.0

    if rec.discogs_remaining is None:
        budget_term = 1.0
    else:
        budget_term = min(1.0, rec.discogs_remaining / DISCOGS_CEILING)

    return latency_term * (0.5 + 0.5 * success_rate) * (0.7 + 0.3 * budget_term)


def _eligible(state, now, *, exclude_exit_ips: set[str], exclude_hosts=()):
    live = state.live_endpoints()
    for host, rec in state.endpoints.items():
        if host in live or host in exclude_hosts:
            continue
        if not state.is_available(host, now):
            continue
        if rec.exit_ip and rec.exit_ip in exclude_exit_ips:
            continue
        value = score(rec)
        if value > 0.0:
            yield host, value


def pick_candidate(state, now: float, cfg, *, exclude_exit_ips: set[str],
                   exclude_hosts=()) -> str | None:
    ranked = sorted(_eligible(state, now, exclude_exit_ips=exclude_exit_ips,
                              exclude_hosts=exclude_hosts),
                    key=lambda pair: (-pair[1], pair[0]))
    return ranked[0][0] if ranked else None


def find_upgrade(state, now: float, cfg, sustain: dict[int, int]) -> tuple[int, str] | None:
    """Return (lane, candidate) if an opportunistic upgrade is warranted.

    `sustain` maps lane -> how many consecutive sweeps this upgrade has been
    warranted. The caller owns that counter; find_upgrade only reports whether
    the margin holds right now and whether the budget allows acting on it.
    """
    if state.upgrades_in_last_hour(now) >= cfg.max_upgrades_per_hour:
        return None

    live = [
        (lane, rec) for lane, rec in state.lanes.items()
        if rec.endpoint and rec.state == "ready"
        and state.endpoints.get(rec.endpoint, None) is not None
        and state.endpoints[rec.endpoint].latency_ewma_ms is not None
    ]
    if not live:
        return None

    worst_lane, worst_rec = max(
        live, key=lambda pair: state.endpoints[pair[1].endpoint].latency_ewma_ms
    )
    worst_latency = state.endpoints[worst_rec.endpoint].latency_ewma_ms

    candidate = pick_candidate(
        state, now, cfg, exclude_exit_ips=state.live_exit_ips(exclude_lane=worst_lane)
    )
    if candidate is None:
        return None

    cand_latency = state.endpoints[candidate].latency_ewma_ms
    if cand_latency is None or cand_latency >= worst_latency * cfg.upgrade_margin:
        return None

    return worst_lane, candidate
