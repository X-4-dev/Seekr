"""
sources/spotify.py - Minimal Spotify Web API client (Client Credentials).

Used only by the `/import/spotify` endpoint to enumerate the unique
artists on a public playlist. Spotify doesn't appear in SOURCE_PRIORITY
or SourceRegistry — it's a one-way feed, not a discography source — so
this client does NOT subclass BaseClient. The auth flow (POST /api/token
+ bearer token GETs) and the absence of a discography-listing surface
make BaseClient a poor fit anyway.

The token URL and API base are package constants so tests can monkey-
patch them; the live values are documented at
https://developer.spotify.com/documentation/web-api.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"

_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")


def parse_playlist_arg(arg: str) -> str:
    """Extract a Spotify playlist ID from a URL, URI, or bare 22-char ID.

    Raises ValueError on anything we can't parse. Caller is responsible
    for surfacing this as a 400 to its own caller.
    """
    raw = (arg or "").strip()

    if raw.startswith("spotify:"):
        parts = raw.split(":")
        if len(parts) == 3 and parts[1] == "playlist":
            candidate = parts[2]
            if _PLAYLIST_ID_RE.match(candidate):
                return candidate
        raise ValueError(f"unrecognised Spotify URI: {arg!r}")

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        # Strict host check: exact match or a *.spotify.com subdomain.
        # Substring matching ("spotify.com" in netloc) would accept hosts
        # like 'evil-spotify.com.attacker' that happen to embed the
        # literal — harmless today (only the ID is extracted, never the
        # URL fetched) but a footgun if the parsed URL is ever used as-is.
        if host != "spotify.com" and not host.endswith(".spotify.com"):
            raise ValueError(f"not a spotify.com URL: {arg!r}")
        parts = [p for p in (parsed.path or "").split("/") if p]
        if "playlist" in parts:
            idx = parts.index("playlist")
            if idx + 1 < len(parts):
                candidate = parts[idx + 1]
                if _PLAYLIST_ID_RE.match(candidate):
                    return candidate
        raise ValueError(f"could not find a playlist ID in URL: {arg!r}")

    if _PLAYLIST_ID_RE.match(raw):
        return raw

    raise ValueError(
        f"could not parse {arg!r} as a Spotify playlist ID, URI, or URL"
    )


@dataclass(slots=True)
class PlaylistArtist:
    """One unique artist on a playlist, with its Spotify ID and the
    number of tracks it contributed."""
    name: str
    spotify_id: str
    track_count: int = 0


class SpotifyError(Exception):
    """Anything raised by SpotifyClient. Server code turns these into 502s."""


class SpotifyClient:
    """Client Credentials flow only — sees public playlists only.

    Re-authenticates once on 401 (token expired mid-fetch); after that a
    second 401 raises SpotifyError rather than looping forever.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        user_agent: str = "seekr-spotify/3.0",
    ):
        if not client_id or not client_secret:
            raise SpotifyError(
                "SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET must both be "
                "set on the server. Create an app at "
                "https://developer.spotify.com/dashboard."
            )
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: Optional[str] = None

        self.session = requests.Session()
        retry = Retry(
            total=5, backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET", "POST"]),
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers["Accept"] = "application/json"
        self.session.headers["User-Agent"] = user_agent

    def close(self) -> None:
        self.session.close()

    def _authenticate(self) -> None:
        creds = f"{self._client_id}:{self._client_secret}".encode()
        b64 = base64.b64encode(creds).decode()
        resp = self.session.post(
            SPOTIFY_TOKEN_URL,
            headers={
                "Authorization": f"Basic {b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials"},
            timeout=30,
        )
        if resp.status_code != 200:
            raise SpotifyError(
                f"Spotify auth failed ({resp.status_code}): "
                f"{resp.text[:300]}"
            )
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise SpotifyError(
                f"Spotify auth response missing access_token: {body!r}"
            )
        self._token = token

    def _get(
        self,
        url: str,
        params: Optional[dict] = None,
        *,
        _retry_on_401: bool = True,
    ) -> dict:
        if self._token is None:
            self._authenticate()

        full = url if url.startswith("http") else f"{SPOTIFY_API_BASE}{url}"
        resp = self.session.get(
            full,
            params=params,
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=30,
        )

        if resp.status_code == 401 and _retry_on_401:
            log.info("Spotify token expired, re-authenticating")
            self._authenticate()
            return self._get(url, params=params, _retry_on_401=False)

        if resp.status_code == 404:
            raise SpotifyError(
                f"Spotify 404 on {url} — playlist may be private, deleted, "
                "or region-locked. Client Credentials auth only sees public "
                "playlists."
            )
        if resp.status_code != 200:
            raise SpotifyError(
                f"Spotify {resp.status_code} on {url}: {resp.text[:300]}"
            )
        return resp.json()

    def playlist_meta(self, playlist_id: str) -> dict:
        return self._get(
            f"/playlists/{playlist_id}",
            params={"fields": "name,owner(display_name),tracks(total)"},
        )

    def playlist_unique_artists(self, playlist_id: str) -> list[PlaylistArtist]:
        seen: dict[str, PlaylistArtist] = {}
        url = f"/playlists/{playlist_id}/tracks"
        params: Optional[dict] = {
            "fields": "items(track(artists(id,name))),next",
            "limit": 100,
        }

        while url:
            data = self._get(url, params=params)
            for item in data.get("items") or []:
                track = item.get("track") or {}
                for artist in track.get("artists") or []:
                    aid = artist.get("id")
                    name = (artist.get("name") or "").strip()
                    if not aid or not name:
                        continue
                    existing = seen.get(aid)
                    if existing is None:
                        seen[aid] = PlaylistArtist(
                            name=name, spotify_id=aid, track_count=1,
                        )
                    else:
                        existing.track_count += 1
            url = data.get("next")
            # `next` is a fully-qualified URL with its own query string;
            # don't carry our `fields` over.
            params = None
        return list(seen.values())
