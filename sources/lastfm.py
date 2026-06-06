"""
Last.fm source client — artist *discovery* by tag.

Unlike the discogs/musicbrainz/deezer clients, Last.fm is not a content
source: it never supplies albums or tracks and is not part of the sync
priority chain. It exists only to answer "who are the top artists for this
tag?" (e.g. 'shoegaze', 'post-rock'), which the tag importer then feeds into
the normal artist-add flow keyed on each artist's MusicBrainz id.

Mirrors Lidarr's Last.fm "Tag" import list: a single call to
`tag.gettopartists` returning up to `limit` artists, each with a name and an
(often empty) MusicBrainz id.
"""

from __future__ import annotations

import logging
from typing import Optional

from . import BaseClient, RateLimiter

log = logging.getLogger(__name__)

API_BASE = "https://ws.audioscrobbler.com/2.0/"
SOURCE_NAME = "lastfm"

# tag.gettopartists caps a single page at 1000 results (Lidarr uses the same
# ceiling with a single, non-paged request). One request fetches everything.
MAX_LIMIT = 1000

# The importer makes a single request per tag fetch, so rate limiting is
# essentially irrelevant — but we still route through the lane/proxy system
# for consistency with the other clients. Last.fm's own guidance is ~5 req/s;
# a modest floor stays well under that even if a caller loops tags.
_LASTFM_FLOOR = 0.25
_RATE_PROFILE_DEFAULT = dict(min_sleep=_LASTFM_FLOOR, max_sleep=2.0, headroom=5)
_RATE_PROFILE_PER_LANE = dict(min_sleep=_LASTFM_FLOOR, max_sleep=2.0, headroom=5)


class LastfmClient(BaseClient):
    def __init__(
        self,
        api_key: str,
        user_agent: str,
        *,
        proxy_url: Optional[str] = None,
        rate_limit_profile: str = "default",
        proxy_ip_count: int = 1,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
    ):
        self._api_key = api_key
        proxied = bool(proxy_url) and rate_limit_profile == "proxy"
        cfg = _RATE_PROFILE_PER_LANE if proxied else _RATE_PROFILE_DEFAULT
        lane_count = max(1, proxy_ip_count) if proxied else 1
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter_factory": lambda: RateLimiter(**cfg),
            "lane_count": lane_count,
            "proxy_url": proxy_url,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)

    @property
    def enabled(self) -> bool:
        """The importer needs an API key. With the bundled fallback this is
        always true, but callers can still gate on it defensively."""
        return bool(self._api_key)

    def top_artists_for_tag(self, tag: str, limit: int = 25) -> list[dict]:
        """Return the top artists for a Last.fm tag.

        Each entry is ``{"name": str, "mbid": str | None}``. The MusicBrainz id
        is what the importer anchors on, but Last.fm leaves it empty for many
        artists; those come back with ``mbid=None`` and are the caller's to skip
        or resolve by name.

        Returns ``[]`` on a transport failure or a response without a usable
        ``topartists.artist`` array (mirrors Lidarr's null-tolerant parser).
        """
        tag = (tag or "").strip()
        if not tag:
            return []
        limit = max(1, min(int(limit), MAX_LIMIT))

        data = self.get_json(
            API_BASE,
            params={
                "method": "tag.gettopartists",
                "tag": tag,
                "limit": limit,
                "api_key": self._api_key,
                "format": "json",
            },
        )
        if not data:
            return []

        container = data.get("topartists")
        if not isinstance(container, dict):
            return []
        artists = container.get("artist")
        if not isinstance(artists, list):
            return []

        out: list[dict] = []
        for item in artists:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip()
            if not name:
                continue
            mbid = (item.get("mbid") or "").strip() or None
            out.append({"name": name, "mbid": mbid})
        return out
