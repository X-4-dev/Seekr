"""
Deezer source client.

Deezer's published limit is ~50 req/5sec, so a 0.2s min_sleep is generous.
The list_albums() pass also returns a normalized-title -> deezer_album_id
catalog so callers can avoid re-paginating during track fetches.
"""

from __future__ import annotations

import logging
from typing import Iterator, Optional

from matching import normalize_title

from . import BaseClient, RateLimiter, RemoteAlbum, RemoteTrack

log = logging.getLogger(__name__)

API_BASE = "https://api.deezer.com"
SOURCE_NAME = "deezer"

_TYPE_MAP = {
    "album":   "Album",
    "ep":      "EP",
    "single":  "Single",
    "compile": "Compilation",
}

# Per-IP floor: Deezer documents ~50 req/5sec = 10 req/sec PER IP. Probe
# results suggest the real ceiling is higher but we stay close to docs to
# avoid surprises. 0.1s per-IP keeps us at ~10/sec/IP.
_DEEZER_PER_IP_FLOOR = 0.1

# Rate limiter profiles. Default = single-IP citizen mode. Proxy = floor
# scaled by IP count so aggregate-across-IPs respects the per-IP cap.
_RATE_PROFILE_DEFAULT = dict(min_sleep=0.2, max_sleep=1.0, headroom=0)


def _proxy_profile(ip_count: int) -> dict:
    n = max(ip_count, 1)
    return dict(
        min_sleep=_DEEZER_PER_IP_FLOOR / n,
        max_sleep=1.0 / n,
        headroom=0,
    )


class DeezerClient(BaseClient):
    def __init__(
        self,
        token: str,
        user_agent: str,
        *,
        proxy_url: Optional[str] = None,
        rate_limit_profile: str = "default",
        proxy_ip_count: int = 1,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
    ):
        if rate_limit_profile == "proxy":
            cfg = _proxy_profile(proxy_ip_count)
        else:
            cfg = _RATE_PROFILE_DEFAULT
        kwargs = {
            "user_agent": user_agent,
            "rate_limiter": RateLimiter(**cfg),
            "proxy_url": proxy_url,
        }
        if connect_timeout is not None:
            kwargs["connect_timeout"] = connect_timeout
        if read_timeout is not None:
            kwargs["read_timeout"] = read_timeout
        super().__init__(**kwargs)
        self._token = token

    def _get(self, url: str, params: Optional[dict] = None) -> Optional[dict]:
        merged = {}
        if self._token:
            merged["access_token"] = self._token
        if params:
            merged.update(params)
        full = url if url.startswith("http") else f"{API_BASE}{url}"
        return self.get_json(full, params=merged)

    # ------------------------------------------------------------------
    # Artist resolution
    # ------------------------------------------------------------------

    def resolve_artist(self, name: str) -> Optional[int]:
        data = self._get(
            "/search/artist",
            params={"q": name, "limit": 5},
        ) or {}

        results = data.get("data") or []
        if not results:
            return None

        lowered = name.lower()
        for r in results:
            if (r.get("name") or "").lower() == lowered:
                return r.get("id")
        return results[0].get("id")

    # ------------------------------------------------------------------
    # Album listing (with catalog capture)
    # ------------------------------------------------------------------

    def list_albums(
        self,
        deezer_artist_id: int,
    ) -> Iterator[RemoteAlbum]:
        """
        Yield albums for a Deezer artist.

        Sync callers may also want the title->id catalog produced as a side
        effect for later track fetching; use list_albums_with_catalog() for
        that case to avoid a second pagination pass.
        """
        for album, _ in self.list_albums_with_catalog(deezer_artist_id):
            yield album

    def list_albums_with_catalog(
        self,
        deezer_artist_id: int,
    ) -> Iterator[tuple[RemoteAlbum, int]]:
        """Yield (album, deezer_album_id) pairs."""
        url = f"/artist/{deezer_artist_id}/albums"
        params: dict = {"limit": 100}

        while url:
            data = self._get(url, params=params)
            if not data:
                return

            for item in data.get("data") or []:
                rtype = _TYPE_MAP.get(
                    (item.get("record_type") or "").lower(),
                    "Other",
                )

                raw_date = item.get("release_date") or ""
                year = int(raw_date[:4]) if raw_date[:4].isdigit() else None
                if year is not None and not (1900 <= year <= 2100):
                    year = None

                album_id = item.get("id")
                yield (
                    RemoteAlbum(
                        title=item.get("title", "Unknown"),
                        year=year,
                        release_type=rtype,
                        thumb=item.get("cover_medium") or item.get("cover"),
                        source_album_id=str(album_id) if album_id else None,
                    ),
                    album_id,
                )

            url = data.get("next")
            params = {}

    def build_catalog(self, deezer_artist_id: int) -> dict[str, int]:
        """Return a normalized_title -> deezer_album_id mapping."""
        catalog: dict[str, int] = {}
        for album, deezer_album_id in self.list_albums_with_catalog(deezer_artist_id):
            if deezer_album_id:
                catalog[normalize_title(album.title)] = deezer_album_id
        return catalog

    # ------------------------------------------------------------------
    # Track fetching
    # ------------------------------------------------------------------

    def fetch_tracks(self, deezer_album_id: int) -> Optional[list[RemoteTrack]]:
        data = self._get(
            f"/album/{deezer_album_id}/tracks",
            params={"limit": 200},
        )
        if not data:
            return None

        tracks: list[RemoteTrack] = []
        for item in data.get("data") or []:
            tracks.append(RemoteTrack(
                medium_number=int(item.get("disk_number") or 1),
                position=int(item.get("track_position") or 0),
                title=item.get("title", "Unknown"),
            ))
        return tracks if tracks else None
