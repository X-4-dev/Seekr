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
from typing import Callable, Optional
from urllib.parse import urlencode, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"

# Scopes needed to read a logged-in user's own and collaborative playlists.
SPOTIFY_OAUTH_SCOPES = "playlist-read-private playlist-read-collaborative"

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


def build_authorize_url(
    client_id: str, redirect_uri: str, state: str,
    scope: str = SPOTIFY_OAUTH_SCOPES,
) -> str:
    """Build the Spotify Authorization Code consent URL the browser is
    redirected to when a user clicks "Connect to Spotify"."""
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": scope,
    }
    return f"{SPOTIFY_AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(
    client_id: str, client_secret: str, code: str, redirect_uri: str,
) -> dict:
    """Exchange an authorization code for tokens. Returns the full token
    response (access_token + refresh_token + ...). Raises SpotifyError on
    any non-200 or a response missing the tokens."""
    b64 = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    try:
        resp = requests.post(
            SPOTIFY_TOKEN_URL,
            headers={
                "Authorization": f"Basic {b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise SpotifyError(f"Spotify token exchange request failed: {exc}") from exc
    if resp.status_code != 200:
        raise SpotifyError(
            f"Spotify token exchange failed ({resp.status_code}): "
            f"{resp.text[:300]}"
        )
    body = resp.json()
    if not body.get("access_token") or not body.get("refresh_token"):
        raise SpotifyError(
            f"Spotify token exchange response missing tokens: {body!r}"
        )
    return body


class SpotifyClient:
    """Spotify Web API client.

    Two auth modes:
      - Client Credentials (default): app-only token, sees public
        playlists only. Subject to the app-owner-must-be-Premium gate on
        some playlists.
      - Authorization Code: pass a user's `refresh_token` (captured by the
        web UI's connect flow) to make requests as that user — private and
        collaborative playlists become visible and the Premium gate no
        longer applies. Spotify may hand back a rotated refresh token on
        refresh; `on_token_refresh` is invoked so the caller can persist it.

    Re-authenticates once on 401 (token expired mid-fetch); after that a
    second 401 raises SpotifyError rather than looping forever.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        refresh_token: Optional[str] = None,
        on_token_refresh: Optional[Callable[[str], None]] = None,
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
        self._refresh_token = refresh_token
        self._on_token_refresh = on_token_refresh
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
        if self._refresh_token:
            data = {
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
            }
        else:
            data = {"grant_type": "client_credentials"}
        resp = self.session.post(
            SPOTIFY_TOKEN_URL,
            headers={
                "Authorization": f"Basic {b64}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=data,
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

        # Spotify may rotate the refresh token; persist the new one if so.
        new_refresh = body.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            if self._on_token_refresh is not None:
                try:
                    self._on_token_refresh(new_refresh)
                except Exception:
                    log.exception("on_token_refresh callback failed")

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
