"""Score endpoints and choose which one a lane should move to.

Score is normalised to 0.0..1.0 where higher is better. It combines measured
latency, rolling success rate, and the Discogs rate-limit budget observed at
the exit IP -- a near-full budget means a fresh address, a depleted one means
a shared or already-burned address.
"""
from __future__ import annotations

LATENCY_FLOOR_MS = 50.0
# The probe sends NO Discogs token, so the per-IP ceiling is the unauthenticated
# 25/min, not the 60 a token buys. Measured over the whole first run: every
# discogs_remaining ever recorded was 24 or 25. Against a ceiling of 60 this term
# read 0.42 for a completely fresh address and was a near-constant 0.825 on every
# endpoint -- carrying no information at all while claiming to spot a shared or
# already-burned address. Raise it only if the probe starts sending a token.
DISCOGS_CEILING = 25.0
# Laplace prior on the success rate. A 1/1 endpoint used to score a PERFECT
# reliability multiplier, so unmeasured endpoints outranked proven ones: 13 of
# lane 5's 18 real candidates rested on a single probe. Smoothing is not a
# tuning knob -- "1 success out of 1" is simply not the same evidence as 19 out
# of 19, however long the census soaks. An unprobed endpoint starts at 1/3 and
# has to earn its way up.
PRIOR_SUCCESSES = 1.0
PRIOR_ATTEMPTS = 3.0
# Latency is a tiebreaker, not a ranking key. Discogs rate-limits per source IP
# at 25/min, so a lane is paced at ~1 request per 2.4s and 200ms of round trip is
# noise; an unreliable lane costs a container restart, a fresh WireGuard session,
# a cool-off and a penalty every time it drops. Reliability therefore spans the
# full 0..1 range and latency only scales it between LATENCY_WEIGHT and 1.0.
LATENCY_WEIGHT = 0.25


def reliability(rec) -> float:
    """Smoothed success rate: evidence, not the raw ratio."""
    attempts = rec.success_count + rec.fail_count
    return ((rec.success_count + PRIOR_SUCCESSES)
            / (attempts + PRIOR_ATTEMPTS))


def score(rec) -> float:
    # latency_ewma_ms is written only on a successful probe, so None means this
    # endpoint has never once worked -- the one honest reason to refuse to rank
    # it. There used to be a second gate here, `last_result != "ok"`, which is
    # the same defect class as census.py calling an endpoint DEAD on one probe:
    # a single sample producing a lasting verdict. It was also redundant --
    # _eligible already calls state.is_available(), which penalty-boxes a
    # just-failed endpoint for 900s and climbs a ladder to 24h on repetition.
    # All the gate added was permanence: measured at a realistic restart it held
    # 17 endpoints at zero whose penalty had long expired, among them de-dus1
    # (15/19) and ch-01 (14/19), two of the best-measured in the pool.
    if rec.latency_ewma_ms is None:
        return 0.0

    latency_term = LATENCY_FLOOR_MS / max(rec.latency_ewma_ms, LATENCY_FLOOR_MS)

    if rec.discogs_remaining is None:
        budget_term = 1.0
    else:
        budget_term = min(1.0, rec.discogs_remaining / DISCOGS_CEILING)

    return (reliability(rec)
            * ((1.0 - LATENCY_WEIGHT) + LATENCY_WEIGHT * latency_term)
            * (0.7 + 0.3 * budget_term))


def _eligible(state, now, cfg, *, exclude_exit_ips: set[str], exclude_hosts=()):
    live = state.live_endpoints()
    for host, rec in state.endpoints.items():
        if host in live or host in exclude_hosts:
            continue
        # The bench. A rotating pool answers a different address per request, so
        # the address that passes verification is not the address the next
        # request gets -- and some of them are IPv6, which MusicBrainz does not
        # serve. Nothing measured at swap time can vouch for one.
        #
        # This gates LANE ASSIGNMENT only: is_available() is deliberately
        # untouched, so the sweep keeps probing these endpoints, they keep
        # accumulating evidence and they keep their census row. That is what
        # would show a provider re-homing one onto a fixed datacentre address.
        if rec.rotating and not cfg.allow_ipv6_exits:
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
    ranked = sorted(_eligible(state, now, cfg, exclude_exit_ips=exclude_exit_ips,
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

    # Ranked on SCORE, the same axis pick_candidate ranks on. Judging lanes by
    # latency while selecting candidates by score asked two different questions
    # in one function: the best-scoring candidate usually has middling latency,
    # so the margin rejected it and no upgrade could ever be found.
    live = [
        (lane, rec) for lane, rec in state.lanes.items()
        if rec.endpoint and rec.state == "ready"
        and state.endpoints.get(rec.endpoint, None) is not None
        and score(state.endpoints[rec.endpoint]) > 0.0
    ]
    if not live:
        return None

    worst_lane, worst_rec = min(
        live, key=lambda pair: score(state.endpoints[pair[1].endpoint])
    )
    worst_score = score(state.endpoints[worst_rec.endpoint])

    candidate = pick_candidate(
        state, now, cfg, exclude_exit_ips=state.live_exit_ips(exclude_lane=worst_lane)
    )
    if candidate is None:
        return None

    # upgrade_margin keeps its meaning -- "meaningfully better" -- but applies to
    # score. Note latency alone can move a score by at most 1/(1-LATENCY_WEIGHT)
    # = 1.33x, which is inside the margin, so an upgrade now needs a RELIABILITY
    # gap. That is deliberate: every upgrade costs a container restart and a
    # fresh WireGuard session, and Discogs paces a lane at ~1 request per 2.4s,
    # so buying latency alone does not repay the swap.
    if score(state.endpoints[candidate]) * cfg.upgrade_margin <= worst_score:
        return None

    return worst_lane, candidate
