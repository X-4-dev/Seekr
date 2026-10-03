"""forwarder/config.py - all runtime configuration, from the environment.

Every value has a default so the service starts with none set. Nothing is
compiled in.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Optional

DEFAULT_USER_AGENT = "seekr-mb-forwarder/1.0 ( you@example.com )"


def _str(env: Mapping[str, str], key: str, default: str) -> str:
    return (env.get(key) or default).rstrip("/")


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    return int(raw) if raw else default


def _float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    return float(raw) if raw else default


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = (env.get(key) or "").strip().lower()
    return raw not in ("0", "false", "no", "off") if raw else default


@dataclass(frozen=True)
class Config:
    listen_host: str
    listen_port: int
    mirror_url: str
    upstream_url: str
    proxy_url: Optional[str]
    lane_count: int
    global_rate: float
    queue_max_wait: float
    cache_path: str
    cache_ttl_positive: int
    cache_ttl_negative: int
    user_agent: str
    retry_total: int
    retry_status: int
    retry_backoff: float
    connect_timeout: float
    read_timeout: float
    request_timeout: float
    client_socket_timeout: float
    shed_retries: int
    patient_clients: tuple
    patient_timeout: float
    patient_read_timeout: float
    lookup_cache_mb: int
    lookup_cache_ttl: int
    local_search_entities: frozenset
    local_search_timeout: float
    local_search_empty_upstream: bool

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        e = os.environ if env is None else env
        proxy = (e.get("MBF_PROXY_URL") or "").strip()
        return cls(
            # 0.0.0.0 INSIDE the container. The tailnet-only binding is done by
            # the compose port publish (100.64.10.3:5001:5001) -- that address
            # does not exist inside the container, so binding it here would fail.
            listen_host=_str(e, "MBF_LISTEN_HOST", "0.0.0.0"),
            listen_port=_int(e, "MBF_LISTEN_PORT", 5001),
            mirror_url=_str(e, "MBF_MIRROR_URL", "http://127.0.0.1:5000"),
            upstream_url=_str(e, "MBF_UPSTREAM_URL", "https://musicbrainz.org"),
            proxy_url=proxy.rstrip("/") or None,
            lane_count=_int(e, "MBF_LANE_COUNT", 4),
            global_rate=_float(e, "MBF_GLOBAL_RATE", 3.0),
            # THE CLIENT'S PATIENCE IS THE BUDGET. beets sets timeout=10 on every
            # request (beetsplug/_utils/requests.py:99) and then retries up to 6
            # times. Anything this service does after 10s is work nobody is
            # waiting for: beets has already abandoned the connection and
            # re-asked, so a slow success costs upstream budget twice and turns
            # one search into up to seven.
            #
            # Envelope for a single attempt: queue 2 + connect 2 + read 5 = 9s,
            # inside the 10s. The retry path can exceed it deliberately -- by
            # then upstream is unhealthy and letting beets retry is the correct
            # outcome, because the client is where the timeout budget lives.
            queue_max_wait=_float(e, "MBF_QUEUE_MAX_WAIT", 2.0),
            cache_path=_str(e, "MBF_CACHE_PATH", "/data/search_cache.db"),
            cache_ttl_positive=_int(e, "MBF_CACHE_TTL_POSITIVE", 7 * 86400),
            cache_ttl_negative=_int(e, "MBF_CACHE_TTL_NEGATIVE", 86400),
            user_agent=_str(e, "MBF_USER_AGENT", DEFAULT_USER_AGENT),
            # Bounded because a client is waiting. Seekr's sync policy permits
            # ~128s of cumulative backoff, which is right for a background job
            # and wrong here: beets would time out and retry long before that,
            # multiplying the load instead of waiting it out. Measured once at
            # 130.4s against a real upstream 503.
            retry_total=_int(e, "MBF_RETRY_TOTAL", 2),
            retry_status=_int(e, "MBF_RETRY_STATUS", 1),
            retry_backoff=_float(e, "MBF_RETRY_BACKOFF", 0.5),
            # Deliberately short. An earlier read_timeout of 45s was chosen
            # because a 13.9s response from a distant VPN exit is healthy for the
            # PROXY -- but that reasoning ignored the client, which gave up at
            # 10s. A slow exit is now a fast failure rather than wasted work.
            connect_timeout=_float(e, "MBF_CONNECT_TIMEOUT", 2.0),
            # 3s, measured under a heavy beets run (2026-09-18, 270 searches):
            # a stall is RANDOM per request -- 19 of 23 retries after a read
            # timeout answered in under 1s -- and 169 of 199 first attempts
            # finished within 1s, only 9 took over 3s. At 5s every one of the 14
            # deadline failures was two stalls in a row (5s + the ~4s left). At
            # 3s a stall is abandoned sooner and a third attempt fits the 9s.
            read_timeout=_float(e, "MBF_READ_TIMEOUT", 3.0),
            # The WHOLE-REQUEST deadline: the client gets an answer (504 if
            # nothing better) within this, whatever the work behind it is doing.
            # connect/read above are per socket operation. A body trickling in a
            # few bytes at a time, or a wait with no timeout, never trips them,
            # and beets then sits on a silent socket. Under beets' 10s, so the
            # client sees a 504 it will retry rather than a hang.
            request_timeout=_float(e, "MBF_REQUEST_TIMEOUT", 9.0),
            # Idle limit on the CLIENT's socket, so a client that connects and
            # then goes quiet (or stops reading) cannot pin a server thread.
            client_socket_timeout=_float(e, "MBF_CLIENT_SOCKET_TIMEOUT", 30.0),
            # Extra, PACED attempts for a 503 that musicbrainz.org marks as load
            # shedding (x-ratelimit-zone). ~1 in 3 searches was shed on
            # 2026-09-18, and a client that does not retry loses the data.
            # 4, still bounded by the deadline: 2 spent ~2s and handed a
            # patient client a 503 with 23s left.
            shed_retries=_int(e, "MBF_SHED_RETRIES", 4),
            # Clients that wait indefinitely (User-Agent prefixes, lower-cased).
            # WhatLastGenre sets NO request timeout and treats a 503/504 as a
            # lost lookup, so cutting it off at 9s -- beets' budget -- throws
            # away answers it would have waited for. Still bounded: a client
            # that never gives up is the one a stall would hang forever.
            patient_clients=tuple(
                p.strip().lower()
                for p in (e.get("MBF_PATIENT_CLIENTS") or "whatlastgenre").split(",")
                if p.strip()
            ),
            patient_timeout=_float(e, "MBF_PATIENT_TIMEOUT", 25.0),
            # musicbrainz.org took 4-8s to first byte on ~half of requests
            # under load on 2026-09-18. 5s cuts those off; a patient client
            # can afford to wait them out.
            patient_read_timeout=_float(e, "MBF_PATIENT_READ_TIMEOUT", 10.0),
            # In-memory cache of mirror lookups/browses (forwarder/lookup_cache.py).
            # 64MB holds ~1,200 full releases -- enough for the repeats measured
            # ~50 min apart as well as the ~22s ones. 0 disables it.
            lookup_cache_mb=_int(e, "MBF_LOOKUP_CACHE_MB", 64),
            lookup_cache_ttl=_int(e, "MBF_LOOKUP_CACHE_TTL", 3600),
            # Search entities the mirror's own Solr has indexes for (comma
            # list, e.g. "release,release-group,artist"). Those searches try the
            # mirror first and go upstream only on an error or zero results.
            # Empty -- the default -- sends every search upstream, as before.
            local_search_entities=frozenset(
                p.strip().lower()
                for p in (e.get("MBF_LOCAL_SEARCH") or "").split(",")
                if p.strip()
            ),
            # Per socket operation, NOT retried: a slow local answer must leave
            # the upstream fallback room inside the 9s request deadline.
            local_search_timeout=_float(e, "MBF_LOCAL_SEARCH_TIMEOUT", 3.0),
            # Whether zero local results go on to musicbrainz.org (for anything
            # added since the index backup). Off, only an error does: on
            # 2026-10-03, 7 of ~9,220 local-empty searches found anything there.
            local_search_empty_upstream=_bool(e, "MBF_LOCAL_SEARCH_EMPTY_UPSTREAM", True),
        )
