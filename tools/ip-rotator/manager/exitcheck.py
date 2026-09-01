"""Measure what an exit actually looks like, through a given forward proxy.

Cloudflare's trace for exit IP and latency, sampled cfg.exit_samples times (more
while an endpoint is filling its evidence budget), then MusicBrainz and Discogs
for real upstream reachability. Classification comes from these alone; a tunnel
that never established cannot complete the trace fetch.

The trace is sampled rather than fetched once because the samples answer two
questions at no extra cost: the median is the latency, and the VARIATION across
them is what separates a fixed exit from a rotating residential pool.
"""
from __future__ import annotations

import ipaddress
import time
from dataclasses import dataclass

import requests

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
MB_URL = "https://musicbrainz.org/ws/2/artist/b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d?fmt=json"
DISCOGS_URL = "https://api.discogs.com/releases/1"
BLOCKED_CODES = (401, 403, 429)


@dataclass(frozen=True)
class ProbeResult:
    host: str
    status: str
    exit_ip: str | None = None
    latency_ms: float | None = None
    discogs_remaining: int | None = None
    detail: str = ""
    # EVERY address this probe saw, in order. The trace is fetched several times
    # for a median latency and used to keep only the last address; those
    # discarded samples are exactly what tells a fixed exit from a rotating
    # residential pool, and they were already being paid for.
    exit_ips: tuple[str, ...] = ()


def is_ipv6(address: str) -> bool:
    """True for a v6 literal. An unparseable address is not claimed either way.

    Cloudflare's trace is the only source here and it emits a bare literal, but
    a body that ever changed shape must not silently start reading as IPv4 --
    that is the direction that lets a v6 exit through the family gate.
    """
    try:
        return ipaddress.ip_address(address).version == 6
    except ValueError:
        return False


def parse_trace_ip(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("ip="):
            return line.split("=", 1)[1].strip()
    return None


def _proxies(proxy_url: str) -> dict[str, str]:
    return {"http": proxy_url, "https": proxy_url}


def detect_host_egress_ip(cfg, session=None) -> str | None:
    """The manager's own egress address, measured WITHOUT a proxy.

    This is the reference the leak check compares against: a lane whose route
    has fallen out egresses as the host, which looks perfectly healthy to a
    reachability check. If this returns None the leak check is disabled, so a
    failure here is worth logging loudly.
    """
    session = session or requests.Session()
    try:
        resp = session.get(TRACE_URL, timeout=cfg.http_timeout_seconds)
    except Exception:
        return None
    if resp.status_code >= 400:
        return None
    return parse_trace_ip(resp.text)


def check_exit_settled(proxy_url: str, host: str, *, host_egress_ip: str | None, cfg,
                       budget_seconds: float, settle_seconds: float,
                       sleep=time.sleep, clock=time.monotonic, session=None,
                       checker=None, samples: int | None = None) -> "ProbeResult":
    """Wait for a tunnel to come up, then keep checking until it does.

    A container is "running" the instant Docker starts it -- long before
    wg-quick has handshaked and tinyproxy is listening. Measured on the live
    stack: one endpoint needed 5 attempts across 87s, and a single immediate
    check marked genuinely healthy endpoints dead. A fixed sleep is guesswork;
    settle once, then retry inside the budget and take the first healthy answer.
    """
    checker = checker or check_exit
    if settle_seconds:
        sleep(settle_seconds)

    deadline = clock() + budget_seconds
    attempt = 0
    while True:
        # Only the FIRST attempt spends the admission burst. Every attempt but
        # the last is discarded -- record_probe sees just the returned result --
        # so re-sampling 8 addresses per retry buys evidence that is thrown
        # away, while a lane still handshaking can retry several times inside
        # the budget. Retries drop to the samples check_exit takes anyway.
        result = checker(proxy_url, host, host_egress_ip=host_egress_ip, cfg=cfg,
                         session=session,
                         samples=samples if attempt == 0 else cfg.exit_samples)
        attempt += 1
        if result.status == "ok" or clock() >= deadline:
            return result
        sleep(settle_seconds or 1)


def check_exit(proxy_url: str, host: str, *, host_egress_ip: str | None, cfg,
               session=None, samples: int | None = None) -> ProbeResult:
    """Measure an exit. `samples` trace fetches, default cfg.exit_samples.

    A caller raises `samples` to fill a new endpoint's evidence budget -- see
    State.samples_for. Every sample is reported in ProbeResult.exit_ips, whether
    the probe ends ok or not: a probe that dies at sample 4 still proves what the
    first three addresses were, and throwing that away would mean an endpoint
    that fails often could never accumulate the evidence that benches it.
    """
    session = session or requests.Session()
    proxies = _proxies(proxy_url)
    timeout = cfg.http_timeout_seconds
    samples = cfg.exit_samples if samples is None else max(1, samples)

    # 1. Trace: exit IP and latency.
    latencies: list[float] = []
    seen: list[str] = []
    exit_ip: str | None = None
    for _ in range(samples):
        started = time.monotonic()
        try:
            resp = session.get(TRACE_URL, proxies=proxies, timeout=timeout)
        except Exception as exc:
            return ProbeResult(host, "dead", detail=f"trace fetch failed: {type(exc).__name__}",
                               exit_ips=tuple(seen))
        if resp.status_code in BLOCKED_CODES:
            return ProbeResult(host, "blocked", detail=f"trace returned {resp.status_code}",
                               exit_ips=tuple(seen))
        if resp.status_code >= 400:
            return ProbeResult(host, "dead", detail=f"trace returned {resp.status_code}",
                               exit_ips=tuple(seen))
        latencies.append((time.monotonic() - started) * 1000.0)
        exit_ip = parse_trace_ip(resp.text)
        if exit_ip is None:
            return ProbeResult(host, "dead", detail="trace body had no ip= line",
                               exit_ips=tuple(seen))
        seen.append(exit_ip)

        # Decided the moment it is seen, and NOT carried on to MusicBrainz.
        # MB has no IPv6 service, so asking through a v6 exit records a `dead`
        # that blames the endpoint for the address family -- and `dead` climbs
        # the penalty ladder, which stops the sweep re-probing the very
        # endpoints this feature exists to keep watching.
        if not cfg.allow_ipv6_exits and is_ipv6(exit_ip):
            ordered = sorted(latencies)
            return ProbeResult(host, "ipv6", exit_ip=exit_ip,
                               latency_ms=ordered[len(ordered) // 2],
                               detail=f"exit {exit_ip} is IPv6 and lanes are IPv4-only",
                               exit_ips=tuple(seen))

    latencies.sort()
    latency_ms = latencies[len(latencies) // 2]

    if host_egress_ip and exit_ip == host_egress_ip:
        return ProbeResult(host, "leak", exit_ip=exit_ip, latency_ms=latency_ms,
                           detail="exit IP equals the host's own egress",
                           exit_ips=tuple(seen))

    # 2. Real upstreams.
    discogs_remaining: int | None = None
    for url in (MB_URL, DISCOGS_URL):
        try:
            resp = session.get(url, proxies=proxies, timeout=timeout)
        except Exception as exc:
            return ProbeResult(host, "dead", exit_ip=exit_ip, latency_ms=latency_ms,
                               detail=f"{url} failed: {type(exc).__name__}",
                               exit_ips=tuple(seen))
        if resp.status_code in BLOCKED_CODES:
            return ProbeResult(host, "blocked", exit_ip=exit_ip, latency_ms=latency_ms,
                               detail=f"{url} returned {resp.status_code}",
                               exit_ips=tuple(seen))
        if resp.status_code >= 400:
            return ProbeResult(host, "dead", exit_ip=exit_ip, latency_ms=latency_ms,
                               detail=f"{url} returned {resp.status_code}",
                               exit_ips=tuple(seen))
        if url == DISCOGS_URL:
            raw = resp.headers.get("X-Discogs-Ratelimit-Remaining")
            if raw is not None:
                try:
                    discogs_remaining = int(raw)
                except ValueError:
                    discogs_remaining = None

    return ProbeResult(host, "ok", exit_ip=exit_ip, latency_ms=latency_ms,
                       discogs_remaining=discogs_remaining, detail="",
                       exit_ips=tuple(seen))
