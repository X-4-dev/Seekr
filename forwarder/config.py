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
            queue_max_wait=_float(e, "MBF_QUEUE_MAX_WAIT", 30.0),
            cache_path=_str(e, "MBF_CACHE_PATH", "/data/search_cache.db"),
            cache_ttl_positive=_int(e, "MBF_CACHE_TTL_POSITIVE", 7 * 86400),
            cache_ttl_negative=_int(e, "MBF_CACHE_TTL_NEGATIVE", 86400),
            user_agent=_str(e, "MBF_USER_AGENT", DEFAULT_USER_AGENT),
            # Bounded because a client is waiting. Seekr's sync policy permits
            # ~128s of cumulative backoff, which is right for a background job
            # and wrong here: beets would time out and retry long before that,
            # multiplying the load instead of waiting it out. Measured once at
            # 130.4s against a real upstream 503.
            retry_total=_int(e, "MBF_RETRY_TOTAL", 4),
            retry_status=_int(e, "MBF_RETRY_STATUS", 2),
            retry_backoff=_float(e, "MBF_RETRY_BACKOFF", 0.5),
        )
