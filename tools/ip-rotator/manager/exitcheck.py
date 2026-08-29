"""Measure what an exit actually looks like, through a given forward proxy.

Three fetches: Cloudflare's trace for exit IP and latency, MusicBrainz and
Discogs for real upstream reachability. Classification comes from these alone;
a tunnel that never established cannot complete the trace fetch.
"""
from __future__ import annotations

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
                       checker=None) -> "ProbeResult":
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
    while True:
        result = checker(proxy_url, host, host_egress_ip=host_egress_ip, cfg=cfg,
                         session=session)
        if result.status == "ok" or clock() >= deadline:
            return result
        sleep(settle_seconds or 1)


def check_exit(proxy_url: str, host: str, *, host_egress_ip: str | None, cfg,
               session=None) -> ProbeResult:
    session = session or requests.Session()
    proxies = _proxies(proxy_url)
    timeout = cfg.http_timeout_seconds

    # 1. Trace: exit IP and latency.
    latencies: list[float] = []
    exit_ip: str | None = None
    for _ in range(3):
        started = time.monotonic()
        try:
            resp = session.get(TRACE_URL, proxies=proxies, timeout=timeout)
        except Exception as exc:
            return ProbeResult(host, "dead", detail=f"trace fetch failed: {type(exc).__name__}")
        if resp.status_code in BLOCKED_CODES:
            return ProbeResult(host, "blocked", detail=f"trace returned {resp.status_code}")
        if resp.status_code >= 400:
            return ProbeResult(host, "dead", detail=f"trace returned {resp.status_code}")
        latencies.append((time.monotonic() - started) * 1000.0)
        exit_ip = parse_trace_ip(resp.text)
        if exit_ip is None:
            return ProbeResult(host, "dead", detail="trace body had no ip= line")

    latencies.sort()
    latency_ms = latencies[len(latencies) // 2]

    if host_egress_ip and exit_ip == host_egress_ip:
        return ProbeResult(host, "leak", exit_ip=exit_ip, latency_ms=latency_ms,
                           detail="exit IP equals the host's own egress")

    # 2. Real upstreams.
    discogs_remaining: int | None = None
    for url in (MB_URL, DISCOGS_URL):
        try:
            resp = session.get(url, proxies=proxies, timeout=timeout)
        except Exception as exc:
            return ProbeResult(host, "dead", exit_ip=exit_ip, latency_ms=latency_ms,
                               detail=f"{url} failed: {type(exc).__name__}")
        if resp.status_code in BLOCKED_CODES:
            return ProbeResult(host, "blocked", exit_ip=exit_ip, latency_ms=latency_ms,
                               detail=f"{url} returned {resp.status_code}")
        if resp.status_code >= 400:
            return ProbeResult(host, "dead", exit_ip=exit_ip, latency_ms=latency_ms,
                               detail=f"{url} returned {resp.status_code}")
        if url == DISCOGS_URL:
            raw = resp.headers.get("X-Discogs-Ratelimit-Remaining")
            if raw is not None:
                try:
                    discogs_remaining = int(raw)
                except ValueError:
                    discogs_remaining = None

    return ProbeResult(host, "ok", exit_ip=exit_ip, latency_ms=latency_ms,
                       discogs_remaining=discogs_remaining, detail="")
