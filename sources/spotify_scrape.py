"""Anonymous Spotify playlist reader — no account, no API key.

Spotify's official Web API is gated on the registered app's owner having a
Premium subscription (see the 2026-06 removal of the OAuth importer). The web
player, however, serves public playlists to anonymous visitors. This client
launches a headless Chromium once to capture the web player's own
``fetchPlaylistContents`` request (URL + anonymous auth headers + GraphQL body
template), caches that session as JSON, then paginates the internal API with
plain HTTP POSTs.

Deliberately NOT a BaseClient subclass: the internal API is a POST endpoint
(BaseClient is GET-only), the volume is tiny (one capture + <=20 POSTs per
import, so no rate limiting or lanes), and requests must NOT go through the
rotating proxy — the anonymous token is tied to the egress IP that captured
it, so capture and pagination must share the container's direct route.

Playwright is imported lazily inside the capture path so this module imports
fine wherever Playwright isn't installed (tests, the host CLI).
"""
import copy
import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import requests

from . import DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT

log = logging.getLogger(__name__)

# Only the headers the internal API actually authenticates with; everything
# else the browser sent (cookies, sec-*, accept-*) is noise we don't persist.
HDR_KEEP = (
    "authorization",
    "client-token",
    "content-type",
    "user-agent",
    "app-platform",
    "spotify-app-version",
)

PAGE_SIZE = 100

# Hard cap so a pathological (or collaborative mega-) playlist can't run an
# import for hours; the summary flags truncation so nothing fails silently.
MAX_PLAYLIST_TRACKS = 2000

_CAPTURE_TIMEOUT_MS = 45_000

# Chromium flags for running inside the hardened container: the sandbox can't
# start under a non-root user with all capabilities dropped (--no-sandbox is
# mandatory, acceptable since the browser only ever visits open.spotify.com),
# and /dev/shm is tiny under Docker's defaults (--disable-dev-shm-usage).
_LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]

_PLAYLIST_ID_RE = re.compile(r"playlist[/:]([A-Za-z0-9]{10,})")
_BARE_ID_RE = re.compile(r"^[A-Za-z0-9]{10,}$")

# Observed captured-page titles: "<name> - playlist by <owner> | Spotify"
# and "<name> | Spotify Playlist". Strip both decorations.
_TITLE_SUFFIX_RES = (
    re.compile(r"\s*-\s*playlist by .*$", re.IGNORECASE),
    re.compile(r"\s*\|\s*Spotify(?: Playlist)?$", re.IGNORECASE),
)


class SpotifyScrapeError(Exception):
    """User-presentable failure: capture failed, playlist unreadable, etc."""


class _AuthExpired(Exception):
    """Internal: the cached anonymous session was rejected (401/403)."""


def parse_playlist_id(url_or_id: str) -> Optional[str]:
    """Extract a playlist id from a URL/URI/bare id, or None on garbage.

    Stricter than a passthrough on purpose: the web form rejects unparseable
    input up front instead of launching a browser against a junk URL.
    """
    value = (url_or_id or "").strip()
    if not value:
        return None
    m = _PLAYLIST_ID_RE.search(value)
    if m:
        return m.group(1)
    if _BARE_ID_RE.match(value):
        return value
    return None


def _default_cache_path() -> Path:
    """$XDG_CACHE_HOME/seekr/spotify-session.json (the importer-cache
    convention — lands on the persisted /data/cache volume in Docker), with
    the same tempdir fallback the CLI's scan cache uses."""
    base = Path(os.environ.get("XDG_CACHE_HOME")
                or Path.home() / ".cache") / "seekr"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path(tempfile.gettempdir()) / "seekr"
        base.mkdir(parents=True, exist_ok=True)
    return base / "spotify-session.json"


@dataclass(slots=True)
class SpotifyTrack:
    """One playlist entry, with the identifiers the response already carries.

    Measured present at 100% on page 1 of a real playlist: the artist uri,
    the track uri, albumOfTrack.uri and trackDuration. fetch_playlist used to
    keep (artist_names, title) and drop all four -- and the artist uri is the
    one that resolves 85.7% of a playlist to an MBID through MusicBrainz's
    url relationships, with no name used at any point.

    Every identifier is optional: an entry that carries none is still
    importable by name, which is what happens today.
    """
    artist_names: list[str]
    title: str
    artist_uris: list[str] = field(default_factory=list)
    track_uri: Optional[str] = None
    album_uri: Optional[str] = None
    duration_ms: Optional[int] = None

    @property
    def artist_ids(self) -> list[str]:
        """Bare Spotify artist ids, for
        ``/ws/2/url?resource=https://open.spotify.com/artist/{id}``."""
        return [u.rsplit(":", 1)[-1] for u in self.artist_uris if u]

    @property
    def duration_s(self) -> Optional[int]:
        """Seconds, which is what the track bridge's duration gate compares."""
        if self.duration_ms is None:
            return None
        return int(round(self.duration_ms / 1000))


@dataclass(slots=True)
class SpotifyPlaylist:
    playlist_id: str
    name: Optional[str]  # best-effort; None when the API/page didn't yield one
    tracks: list[SpotifyTrack] = field(default_factory=list)
    total: int = 0
    truncated: bool = False


class SpotifyScrapeClient:
    """Captures and reuses an anonymous web-player session to read playlists.

    Thread-safety: `fetch_playlist` may be called from worker threads; the
    Playwright capture is serialized by a lock (one browser at a time). The
    sync Playwright API must not run on a thread with a live asyncio loop —
    callers are Starlette BackgroundTasks / thread pools, which is fine.
    """

    def __init__(
        self,
        *,
        cache_path: Optional[Path] = None,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
    ):
        self._cache_path = cache_path or _default_cache_path()
        self._timeout = (
            connect_timeout if connect_timeout is not None else DEFAULT_CONNECT_TIMEOUT,
            read_timeout if read_timeout is not None else DEFAULT_READ_TIMEOUT,
        )
        self._capture_lock = threading.Lock()
        self._http = requests.Session()  # plain: no proxy, POSTs allowed

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fetch_playlist(self, playlist_id: str) -> SpotifyPlaylist:
        """Return every track of a public playlist as a `SpotifyTrack`.

        Uses the cached session when present; on a 401/403 at any page the
        session is recaptured once and the failed page retried. Raises
        SpotifyScrapeError when the playlist can't be read at all.
        """
        uri = f"spotify:playlist:{playlist_id}"
        session = self._load_cached_session()
        if session is None:
            session = self._capture_session(playlist_id)

        result = SpotifyPlaylist(playlist_id=playlist_id, name=None)
        offset = 0
        total: Optional[int] = None
        refreshed = False
        while total is None or offset < min(total, MAX_PLAYLIST_TRACKS):
            try:
                content = self._query(session, uri, offset, PAGE_SIZE)
            except _AuthExpired:
                if refreshed:
                    raise SpotifyScrapeError(
                        "Spotify rejected a freshly captured session — "
                        "the playlist may be private or region-locked."
                    )
                refreshed = True
                session = self._capture_session(playlist_id)
                continue
            total = content.get("totalCount")
            if not isinstance(total, int):
                raise SpotifyScrapeError(
                    "unexpected Spotify response shape (no totalCount) — "
                    "the internal API may have changed"
                )
            for item in content.get("items") or []:
                data = (item.get("itemV2") or {}).get("data") or {}
                artist_items = (data.get("artists") or {}).get("items") or []
                artists = [
                    name for a in artist_items
                    if (name := (a.get("profile") or {}).get("name"))
                ]
                title = data.get("name")
                if not (title and artists):
                    continue
                # Everything below is already in the response and was being
                # discarded one line before the name was kept. No extra
                # request is involved.
                duration = (data.get("trackDuration") or {}).get(
                    "totalMilliseconds")
                result.tracks.append(SpotifyTrack(
                    artist_names=artists,
                    title=title,
                    # NB: not `uri` -- a walrus in a comprehension binds in
                    # the ENCLOSING scope, and `uri` here is the playlist uri
                    # the next page is fetched with. Shadowing it made page 2
                    # query None while page 1 looked fine.
                    artist_uris=[au for a in artist_items
                                 if (au := a.get("uri"))],
                    track_uri=data.get("uri"),
                    album_uri=(data.get("albumOfTrack") or {}).get("uri"),
                    duration_ms=(duration if isinstance(duration, int)
                                 else None),
                ))
            offset += PAGE_SIZE

        result.total = total or 0
        result.truncated = (total or 0) > MAX_PLAYLIST_TRACKS
        result.name = self._playlist_name(session, playlist_id)
        return result

    # ------------------------------------------------------------------
    # Internals (patch points for tests)
    # ------------------------------------------------------------------

    def _load_cached_session(self) -> Optional[dict]:
        try:
            session = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        # Sanity: a session we can't query with is as good as absent.
        if not isinstance(session, dict) or not session.get("url") \
                or not isinstance(session.get("body"), dict):
            return None
        return session

    def _capture_session(self, playlist_id: str) -> dict:
        """Launch headless Chromium against the playlist page and capture the
        web player's own fetchPlaylistContents request (URL, auth headers,
        GraphQL body template). Serialized: one browser at a time."""
        with self._capture_lock:
            log.info("capturing anonymous Spotify session (headless browser)")
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise SpotifyScrapeError(
                    "Playwright is not installed in this environment; "
                    "Spotify playlist import needs the bundled browser."
                ) from exc
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True, args=_LAUNCH_ARGS)
                    try:
                        page = browser.new_context().new_page()
                        with page.expect_request(
                            lambda r: bool(r.post_data)
                            and '"fetchPlaylistContents"' in r.post_data,
                            timeout=_CAPTURE_TIMEOUT_MS,
                        ) as req_info:
                            page.goto(
                                f"https://open.spotify.com/playlist/{playlist_id}",
                                timeout=_CAPTURE_TIMEOUT_MS,
                            )
                        req = req_info.value
                        session = {
                            "url": req.url,
                            "headers": {
                                k: v for k, v in req.headers.items() if k in HDR_KEEP
                            },
                            "body": json.loads(req.post_data),
                            # Best-effort playlist name, only trustworthy for
                            # the playlist this capture navigated to.
                            "captured_for": playlist_id,
                            "page_title": self._page_title(page),
                        }
                    finally:
                        browser.close()
            except SpotifyScrapeError:
                raise
            except Exception as exc:
                raise SpotifyScrapeError(
                    "could not capture a Spotify session — is the playlist "
                    "public? (see server logs for details)"
                ) from exc
            self._write_cache(session)
            return session

    @staticmethod
    def _page_title(page) -> Optional[str]:
        try:
            return page.title() or None
        except Exception:
            return None

    def _write_cache(self, session: dict) -> None:
        """Atomic write (tmp + replace) so a crash mid-write can't leave a
        half-JSON cache that poisons the next import."""
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(
                dir=str(self._cache_path.parent), suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(session, f)
            os.replace(tmp, self._cache_path)
            tmp = None  # renamed away; nothing to clean up
        except OSError:
            log.warning(
                "could not persist Spotify session cache to %s",
                self._cache_path, exc_info=True,
            )
        finally:
            # A failed write (disk full, permissions) must not strand the
            # mkstemp file in the shared cache dir.
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _query(self, session: dict, uri: str, offset: int, limit: int) -> dict:
        """One page of playlist contents. Raises _AuthExpired on 401/403 so
        the caller can refresh the session; SpotifyScrapeError otherwise."""
        body = copy.deepcopy(session["body"])
        body.setdefault("variables", {}).update(uri=uri, offset=offset, limit=limit)
        try:
            resp = self._http.post(
                session["url"],
                json=body,
                headers=session.get("headers") or {},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise SpotifyScrapeError(f"Spotify request failed: {exc}") from exc
        if resp.status_code in (401, 403):
            raise _AuthExpired()
        if resp.status_code >= 400:
            raise SpotifyScrapeError(
                f"Spotify returned HTTP {resp.status_code} reading the playlist"
            )
        try:
            content = resp.json()["data"]["playlistV2"]["content"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SpotifyScrapeError(
                "unexpected Spotify response shape — the internal API may "
                "have changed"
            ) from exc
        if not isinstance(content, dict):
            raise SpotifyScrapeError(
                "unexpected Spotify response shape — the internal API may "
                "have changed"
            )
        return content

    @staticmethod
    def _playlist_name(session: dict, playlist_id: str) -> Optional[str]:
        """Best-effort name from the capture's page title — only when the
        cached session was captured for this very playlist."""
        if session.get("captured_for") != playlist_id:
            return None
        title = session.get("page_title")
        if not title:
            return None
        for pattern in _TITLE_SUFFIX_RES:
            title = pattern.sub("", title)
        return title.strip() or None
