"""forwarder/router.py - classify a MusicBrainz web-service request by shape.

Three shapes matter, because a db-only mirror can serve two of them:

  lookup  /ws/2/<entity>/<id>          -> Postgres
  browse  /ws/2/<entity>?<link>=<mbid> -> Postgres
  search  /ws/2/<entity>?query=...     -> Solr, which we do not have

Dispatch is on the presence of a `query` PARAMETER, never on the presence of a
query STRING: a browse request has one and belongs on the mirror. Getting this
backwards sends every discography browse upstream and produces no error at all --
correct data, fetched slowly, forever.
"""

from __future__ import annotations

import enum
import hashlib
import re
from typing import Mapping, Sequence
from urllib.parse import urlencode

WS2_PREFIX = "/ws/2/"

_MBID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)

# Entities whose lookup key is not an MBID.
_NON_MBID_LOOKUP_ENTITIES = {"isrc", "iswc", "discid", "url"}

# Params that never change the response body and so must not fragment the cache.
_CACHE_IGNORED_PARAMS = {"fmt"}


class Shape(enum.Enum):
    LOOKUP = "lookup"
    BROWSE = "browse"
    SEARCH = "search"
    UNKNOWN = "unknown"


def _segments(path: str) -> list[str]:
    if not path.startswith(WS2_PREFIX):
        return []
    return [s for s in path[len(WS2_PREFIX):].split("/") if s]


def classify(path: str, params: Mapping[str, Sequence[str]]) -> Shape:
    segs = _segments(path)
    if not segs:
        return Shape.UNKNOWN

    # `query` wins outright. Only Solr can answer it, so even a request that also
    # carries a browse link must go upstream.
    if "query" in params:
        return Shape.SEARCH

    if len(segs) >= 2:
        entity, key = segs[0], segs[1]
        if _MBID.match(key) or entity.lower() in _NON_MBID_LOOKUP_ENTITIES:
            return Shape.LOOKUP
        return Shape.UNKNOWN

    # One segment plus params: a browse if any param looks like an entity link.
    if any(_MBID.match(v) for values in params.values() for v in values):
        return Shape.BROWSE

    return Shape.UNKNOWN


def entity(path: str) -> str:
    """The lower-cased entity of a /ws/2/ path ("" if none)."""
    segs = _segments(path)
    return segs[0].lower() if segs else ""


def cache_key(path: str, params: Mapping[str, Sequence[str]]) -> str:
    """Stable key for a search request: param order and `fmt` must not matter."""
    flat = sorted(
        (k, v)
        for k, values in params.items()
        if k not in _CACHE_IGNORED_PARAMS
        for v in values
    )
    raw = entity(path) + "?" + urlencode(flat)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
