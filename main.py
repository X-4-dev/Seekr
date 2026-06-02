"""
main.py - FastAPI app exposing artist/album/sync endpoints.

This module contains only HTTP routes and request/response shapes.
All sync logic lives in sync.py; source clients in sources/*.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import (
    BackgroundTasks,
    FastAPI,
    HTTPException,
    Query,
    status,
)
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

import spotify_jobs
from db import Database
from matching import strip_disambiguation
from sources.spotify import parse_playlist_arg
from web import router as web_router
from webauth import auth_outcome
from sync import (
    SourceRegistry,
    DEFAULT_PARALLEL_ARTISTS,
    build_sources_from_env,
    fetch_tracks_for_single_album,
    fetch_tracks_only_for_artist,
    parse_duration,
    sync_all_artists,
    sync_artist,
)

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

# Configure the root logger. force=True wipes any handlers already
# installed by libraries we imported above (uvicorn installs its own
# during app boot; this preempts it).
logging.basicConfig(
    level=logging.INFO,
    format=_LOG_FORMAT,
    force=True,
)


def _propagate_to_root(name: str) -> None:
    """
    Strip a logger's own handlers and let it propagate to root.

    uvicorn pre-configures 'uvicorn', 'uvicorn.error', and 'uvicorn.access'
    with their own handlers that print without timestamps. Clearing those
    handlers and turning propagation on lets our root format apply.
    """
    lg = logging.getLogger(name)
    lg.handlers.clear()
    lg.propagate = True


for _name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    _propagate_to_root(_name)

# urllib3 logs a WARNING for every individual retry attempt ("Retrying
# (...) after connection broken by ..."), which floods the logs during
# syncs against flaky/rate-limited hosts. We don't care about transient
# retries — only the final outcome — and sources.get_json already logs a
# WARNING when all retries are exhausted. Raise the connectionpool logger
# to ERROR so the per-attempt noise is suppressed while genuine errors
# still surface.
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# App-wide singletons
# ---------------------------------------------------------------------------

db = Database(os.environ.get("SEEKR_DB_PATH", "seekr.db"))
sources: SourceRegistry  # initialized in lifespan

_full_sync_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Spotify import config
#
# The job registry itself lives in spotify_jobs (shared with the web UI).
# ---------------------------------------------------------------------------

SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")


# ---------------------------------------------------------------------------
# Auth
#
# The request-gating decision lives in webauth.auth_outcome (pure, unit
# tested). /health stays unauthenticated for orchestrator probes; UI page
# navigations without a session are redirected to /login; the JSON API is
# gated by X-API-Key exactly as before, and stays open when SEEKR_API_KEY
# is unset. A valid UI session also authorises API calls so HTMX can ride
# the session cookie instead of carrying the key.
# ---------------------------------------------------------------------------

SEEKR_API_KEY = os.environ.get("SEEKR_API_KEY", "")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


# Session cookies are marked Secure (TLS-only) by default. For local HTTP
# testing — where a browser won't send a Secure cookie back over
# http://localhost — set SEEKR_INSECURE_COOKIES=1 to drop the Secure flag.
# Never enable this on a network-exposed deployment.
_COOKIE_SECURE = not _env_flag("SEEKR_INSECURE_COOKIES")


def _load_or_create_session_secret() -> str:
    """Return the cookie-signing secret, generating and persisting one on
    first run. An explicit SEEKR_SESSION_SECRET wins; otherwise a random
    secret is stored next to the DB so sessions survive restarts. If the
    location is unwritable we fall back to an ephemeral secret — the
    server still starts, but sessions won't outlive the process."""
    explicit = os.environ.get("SEEKR_SESSION_SECRET")
    if explicit:
        return explicit
    db_path = os.environ.get("SEEKR_DB_PATH", "seekr.db")
    secret_path = Path(db_path).resolve().parent / ".seekr_session_secret"
    try:
        if secret_path.exists():
            existing = secret_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        generated = secrets.token_urlsafe(48)
        secret_path.write_text(generated, encoding="utf-8")
        try:
            os.chmod(secret_path, 0o600)
        except OSError:
            pass  # filesystem without POSIX perms (e.g. some Windows FS)
        return generated
    except OSError:
        log.warning(
            "could not persist session secret at %s; using an ephemeral "
            "secret (sessions will not survive a restart)", secret_path,
        )
        return secrets.token_urlsafe(48)


_SESSION_SECRET = _load_or_create_session_secret()


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

MonitorMode = Literal["all", "selected", "none"]
ArtistSource = Literal["discogs", "musicbrainz", "deezer"]


class ArtistAddRequest(BaseModel):
    """Add an artist anchored on a specific source.

    `source` + `source_artist_id` together identify the canonical entry
    on the originating service. The cross-reference IDs (`discogs_id`,
    `mb_id`, `deezer_id`) are optional and used when the caller has
    already resolved the artist on additional services — the importer
    pre-resolves these to support import-time dedup.

    If no cross-refs are provided and the artist is anchored on a
    non-Discogs source, the server falls back to name-based resolution
    on MB and Deezer so the initial sync has something to work with.
    """
    source: ArtistSource
    source_artist_id: str
    name: str
    profile: Optional[str] = None
    thumb: Optional[str] = None
    discogs_id: Optional[int] = None
    mb_id: Optional[str] = None
    deezer_id: Optional[int] = None
    monitor_mode: MonitorMode = "all"


class MonitorModeRequest(BaseModel):
    monitor_mode: MonitorMode


class AlbumGenresRequest(BaseModel):
    """Replace an album's genre set. `genres` are the raw genre strings read
    from the album's file tags by the host-side importers (`seekr scan` /
    `import-collection`); the server normalizes and dedups them."""
    genres: list[str]


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    # uvicorn installs its own (timestamp-less) handlers on its loggers
    # when its Server boots, which happens AFTER our module imports. Clear
    # them again here so all log lines go through our root formatter.
    for _name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        _propagate_to_root(_name)

    global sources
    db.init()
    sources = build_sources_from_env()
    app.state.sources = sources  # read by the web UI routes (web.py)
    try:
        yield
    finally:
        sources.close()


app = FastAPI(
    title="seekr",
    version="2.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def _auth_middleware(request, call_next):
    """Gate every request via webauth.auth_outcome.

    A middleware (rather than per-route dependencies) lets /health and
    /static stay open regardless of how many routes we add. Browser
    navigations needing a UI session are redirected to /login; API
    callers without a valid key get a 403; everything authorised, public,
    or open (no key configured) passes through.
    """
    outcome = auth_outcome(
        request.url.path,
        authed=bool(request.session.get("authed")),
        api_key=SEEKR_API_KEY,
        provided_key=request.headers.get("X-API-Key", ""),
    )
    if outcome == "login":
        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    if outcome == "deny":
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Invalid or missing API key"},
        )
    return await call_next(request)


# SessionMiddleware must wrap _auth_middleware so request.session is
# populated before it runs. add_middleware prepends, so the middleware
# added LAST is outermost — registering Session here (after the decorator
# above already registered the auth middleware) puts it on the outside.
# Cookies are Secure by default (seekr is meant to run behind TLS);
# SEEKR_INSECURE_COOKIES=1 relaxes that for local HTTP testing.
app.add_middleware(
    SessionMiddleware,
    secret_key=_SESSION_SECRET,
    https_only=_COOKIE_SECURE,
    same_site="lax",
)

# Server-rendered UI (HTMX + Jinja2): /ui, /login, /logout + /static.
# The JSON API paths are untouched; the UI never collides with them.
app.state.db = db
app.state.full_sync_lock = _full_sync_lock  # read by the web UI sync page
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent / "static")),
    name="static",
)
app.include_router(web_router)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@app.get("/health")
def health():
    """
    Liveness + readiness check. Bypasses API key auth so probes can hit it.

    Verifies the DB is reachable; returns 503 otherwise. Cheap enough to
    poll every few seconds.
    """
    try:
        with db._ro() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok"}
    except Exception as exc:
        log.warning("healthcheck failed: %s", exc)
        raise HTTPException(503, "database unreachable")


# ---------------------------------------------------------------------------
# Artist endpoints
# ---------------------------------------------------------------------------


# The DB stores the disambiguated artist name (e.g. "Dubstar (2)") so the
# library can tell same-named artists apart, but the JSON API strips the
# Discogs disambiguation suffix on the way out: consumers search external
# services by this name, where the bare "(2)" causes misses. The web UI
# (web.py) intentionally keeps the suffix for human disambiguation.
def _clean_artist(artist: dict) -> dict:
    """Strip the disambiguation suffix from an artist row's ``name``."""
    if artist.get("name"):
        artist["name"] = strip_disambiguation(artist["name"])
    return artist


def _clean_album(album: dict) -> dict:
    """Strip the disambiguation suffix from an album row's ``artistName``."""
    if album.get("artistName"):
        album["artistName"] = strip_disambiguation(album["artistName"])
    return album


def _parse_genre_ids(genres: Optional[str]) -> Optional[list[int]]:
    """Parse a comma-separated `genres` query param into a list of genre ids.

    Non-integer tokens are ignored rather than rejected so a stray value
    can't 422 the whole listing. Returns None when nothing usable is given
    (so db.get_artists applies no genre filter). The isinstance guard keeps
    the endpoint directly callable in unit tests, where an un-passed FastAPI
    `Query(...)` default arrives as a FieldInfo rather than a str."""
    if not isinstance(genres, str) or not genres:
        return None
    ids: list[int] = []
    for tok in genres.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            ids.append(int(tok))
        except ValueError:
            continue
    return ids or None


@app.get("/artists")
def list_artists(
    q: Optional[str] = Query(None),
    genres: Optional[str] = Query(
        None,
        description="Comma-separated genre ids; returns artists having at "
        "least one album tagged with ANY of them (OR).",
    ),
):
    return [_clean_artist(a) for a in db.get_artists(q=q, genre_ids=_parse_genre_ids(genres))]


@app.get("/genres")
def list_genres():
    """Genres in use (with per-genre artist counts), for building a filter."""
    return db.get_all_genres()


# IMPORTANT: literal-path routes (/artists/search, /artists/search/releases/...)
# MUST be declared BEFORE the variable /artists/{artist_id} route.
# FastAPI matches routes in registration order; if the variable route came
# first it would try to parse "search" as an integer and 422 the request.


@app.get("/artists/search")
def search_artists(q: str):
    return sources.discogs.search_artists(q)


@app.get("/artists/search/releases/{discogs_id}")
def search_artist_releases(
    discogs_id: int,
    page: int = Query(1),
    per_page: int = Query(100),
):
    # Raw passthrough for the UI's release-browser view. The path param
    # is intentionally `discogs_id` (not `artist_id`) because this route
    # talks directly to the Discogs API — the integer here is literally a
    # Discogs artist ID, not a local DB primary key.
    return sources.discogs.get(
        f"/artists/{discogs_id}/releases",
        params={
            "sort": "year",
            "sort_order": "asc",
            "per_page": per_page,
            "page": page,
        },
    ) or {}


@app.get("/artists/{artist_id}")
def get_artist(artist_id: int):
    artist = db.get_artist(artist_id)
    if not artist:
        raise HTTPException(404, "Artist not found")
    artist["genres"] = db.get_genres_for_artist(artist_id)
    return _clean_artist(artist)


@app.post("/artists")
def add_artist(body: ArtistAddRequest):
    if not body.source_artist_id:
        raise HTTPException(400, "source_artist_id is required")

    # Idempotency: if this exact (source, source_artist_id) already
    # exists, return its id. db.add_artist also handles this internally,
    # but checking here lets us return a clean 409.
    existing = db.find_artist_by_any_cross_ref(
        discogs_id=body.discogs_id,
        mb_id=body.mb_id,
        deezer_id=body.deezer_id,
    )
    if existing is not None:
        raise HTTPException(409, {
            "detail": "Artist already monitored",
            "artist_id": existing["id"],
        })

    # If the caller didn't supply cross-references for the other two
    # sources, fall back to name-based resolution so the initial sync
    # has IDs to work with. The collection importer supplies these
    # itself and skips this path; the Spotify importer still
    # relies on it.
    discogs_id = body.discogs_id
    mb_id = body.mb_id
    deezer_id = body.deezer_id

    # Resolve by the de-disambiguated name: the stored name keeps the Discogs
    # "(2)" suffix, but MB/Deezer don't know about it, so searching with it
    # misses. The original name is still what we persist below.
    resolve_name = strip_disambiguation(body.name)
    if body.source != "musicbrainz" and mb_id is None:
        try:
            mb_id = sources.musicbrainz.resolve_artist(resolve_name)
        except Exception:
            log.exception("MB resolve_artist failed for %s", resolve_name)
    if body.source != "deezer" and deezer_id is None:
        try:
            deezer_id = sources.deezer.resolve_artist(resolve_name)
        except Exception:
            log.exception("Deezer resolve_artist failed for %s", resolve_name)
    # Discogs resolution by name is the *current* behaviour of the
    # importer; if the caller is anchoring on a non-Discogs source and
    # didn't already cross-resolve, we don't try a name search here.
    # (The non-Discogs importers can do it themselves if they want.)

    artist_id, created = db.add_artist(
        source=body.source,
        source_artist_id=body.source_artist_id,
        name=body.name,
        profile=body.profile,
        thumb=body.thumb,
        discogs_id=discogs_id,
        mb_id=mb_id,
        deezer_id=deezer_id,
        monitor_mode=body.monitor_mode,
    )

    # The pre-check above only catches duplicates by cross-reference.
    # An artist re-added by its exact (source, source_artist_id) with no
    # cross-refs supplied slips past it; db.add_artist still recognises
    # the existing row and reports created=False. In that case the
    # discography is already present — re-running sync_artist would just
    # burn rate-limited API calls for no change, so skip it.
    if not created:
        return {
            "status": "exists",
            "artist_id": artist_id,
            "albums_synced": 0,
            "tracks_fetched": 0,
        }

    try:
        report = sync_artist(sources, db, artist_id)
    except Exception as exc:
        db.remove_artist(artist_id)
        log.exception("initial sync failed for %s, rolled back", body.name)
        raise HTTPException(500, f"Initial sync failed: {exc}")

    return {
        "status": "ok",
        "artist_id": artist_id,
        "albums_synced": report.albums_synced,
        "tracks_fetched": report.tracks_fetched,
    }


@app.post("/artists/{artist_id}/sync")
def sync_single(
    artist_id: int,
    tracks: Literal["missing", "owned", "all"] = Query(
        "missing",
        description=(
            "Which albums to fetch tracks for. 'missing' (default) = "
            "monitored, unowned albums; 'owned' = albums you own; 'all' = "
            "both. Owned-album tracks are skipped by default (lazy loading)."
        ),
    ),
):
    if not db.get_artist(artist_id):
        raise HTTPException(404, "Artist not found")

    try:
        report = sync_artist(sources, db, artist_id, track_scope=tracks)
    except Exception as exc:
        log.exception("sync failed for %s", artist_id)
        raise HTTPException(500, f"Sync failed: {exc}")

    return {
        "status": "ok",
        "artist": report.artist_name,
        "albums_synced": report.albums_synced,
        "tracks_fetched": report.tracks_fetched,
        "errors": report.errors,
    }


@app.post("/artists/{artist_id}/wanted")
def mark_artist_wanted(artist_id: int):
    artist = db.get_artist(artist_id)
    if not artist:
        raise HTTPException(404, "Artist not found")

    # Fetch tracks for any monitored/unowned albums that are missing them,
    # but DO NOT re-sync the discography list — we already have it.
    tracks_fetched = 0
    if db.artist_needs_track_sync(artist_id):
        try:
            tracks_fetched = fetch_tracks_only_for_artist(
                sources, db, artist_id,
            )
        except Exception:
            log.exception("track fetch failed for %s", artist["name"])

    db.set_wanted_for_artist(artist_id, True)
    return {
        "status": "ok",
        "artist": artist["name"],
        "tracks_fetched": tracks_fetched,
    }


@app.delete("/artists/{artist_id}/wanted")
def unmark_artist_wanted(artist_id: int):
    artist = db.get_artist(artist_id)
    if not artist:
        raise HTTPException(404, "Artist not found")
    db.set_wanted_for_artist(artist_id, False)
    return {"status": "ok", "artist": artist["name"]}


@app.delete("/artists/{artist_id}")
def remove_artist(artist_id: int):
    # Cascades to albums and tracks via FK ON DELETE CASCADE.
    artist = db.get_artist(artist_id)
    if not artist:
        raise HTTPException(404, "Artist not found")
    db.remove_artist(artist_id)
    return {"status": "ok", "artist": artist["name"]}


@app.put("/artists/{artist_id}/monitor-mode")
def set_monitor_mode(artist_id: int, body: MonitorModeRequest):
    # Backfills albums.monitored to match the new mode. Albums with
    # monitor_override = 1 (set by ownership changes) are left alone;
    # `wanted` flags are preserved across a mode flip. See
    # db.set_monitor_mode for the full rationale.
    if not db.set_monitor_mode(artist_id, body.monitor_mode):
        raise HTTPException(404, "Artist not found")
    return {
        "status": "ok",
        "artist_id": artist_id,
        "monitor_mode": body.monitor_mode,
    }


# ---------------------------------------------------------------------------
# Source-direct artist lookup
#
# These endpoints proxy a source's GET-by-ID call so the importer can probe
# Discogs and Deezer with the same numeric ID and compare returned names
# (the disambiguation strategy that emerged from the Phase 1.5 probe).
# They return only {id, name} because that's all the importer needs.
#
# A return of 404 means "this source has no such artist" — used as a
# negative signal by the importer (e.g. "ID 269859 isn't Discogs; try
# Deezer"). Don't treat transient errors as 404; we return 502 in that
# case so the importer can retry rather than silently mis-classifying.
# ---------------------------------------------------------------------------


def _shape_artist_response(body: Optional[dict], id_key: str) -> dict:
    """Common shape for the three lookup endpoints. Raises 404 if body is
    missing or doesn't carry the expected id+name keys."""
    if not body:
        raise HTTPException(404, "Artist not found on source")
    name = body.get("name")
    sid = body.get(id_key)
    if not name or sid is None:
        raise HTTPException(404, "Artist not found on source")
    return {"id": sid, "name": name}


@app.get("/sources/discogs/artists/{discogs_id}")
def lookup_discogs_artist(discogs_id: int):
    try:
        body = sources.discogs.get(f"/artists/{discogs_id}")
    except Exception:
        log.exception("Discogs lookup failed for id=%s", discogs_id)
        raise HTTPException(502, "Discogs lookup failed")
    return _shape_artist_response(body, id_key="id")


_MB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


@app.get("/sources/musicbrainz/artists/{mb_id}")
def lookup_musicbrainz_artist(mb_id: str):
    # mb_id is interpolated into the upstream URL path, so reject anything
    # that isn't a literal MBID before issuing the request.
    if not _MB_UUID_RE.match(mb_id):
        raise HTTPException(400, "Invalid MusicBrainz id")
    # MusicBrainzClient.get already injects fmt=json.
    try:
        body = sources.musicbrainz.get(f"/artist/{mb_id}")
    except Exception:
        log.exception("MusicBrainz lookup failed for id=%s", mb_id)
        raise HTTPException(502, "MusicBrainz lookup failed")
    return _shape_artist_response(body, id_key="id")


@app.get("/sources/deezer/artists/{deezer_id}")
def lookup_deezer_artist(deezer_id: int):
    try:
        body = sources.deezer.get(f"/artist/{deezer_id}")
    except Exception:
        log.exception("Deezer lookup failed for id=%s", deezer_id)
        raise HTTPException(502, "Deezer lookup failed")
    # Deezer signals "not found" with HTTP 200 + {"error": {...}}.
    # If get() already collapses that to None we hit the standard 404 path;
    # but defensively check for the error envelope here too.
    if body and body.get("error"):
        raise HTTPException(404, "Artist not found on source")
    return _shape_artist_response(body, id_key="id")


# ---------------------------------------------------------------------------
# Source-direct release/album lookup
#
# Used by the collection importer to translate album-level IDs read from
# file tags into the canonical IDs seekr stores on the albums table:
#   - MB release  UUID    -> mb_release_group_id
#   - Discogs release int -> discogs_master_id  (null for standalone releases)
#   - Deezer album int    -> deezer_album_id    (identity; only used so the
#                                                importer can disambiguate a
#                                                numeric tag by title match)
# 404 means "this source has no such release / album"; transient failures
# surface as 502 so the importer can retry rather than silently misclassify.
# ---------------------------------------------------------------------------


@app.get("/sources/musicbrainz/releases/{release_id}")
def lookup_musicbrainz_release(release_id: str):
    # MBIDs are UUIDs; reject anything that isn't one before path interpolation.
    if not _MB_UUID_RE.match(release_id):
        raise HTTPException(400, "Invalid MusicBrainz release id")
    try:
        body = sources.musicbrainz.get(
            f"/release/{release_id}",
            params={"inc": "release-groups"},
        )
    except Exception:
        log.exception("MusicBrainz release lookup failed for id=%s", release_id)
        raise HTTPException(502, "MusicBrainz release lookup failed")
    if not body:
        raise HTTPException(404, "Release not found on source")
    rg = body.get("release-group") or {}
    rg_id = rg.get("id")
    title = body.get("title")
    if not title or not rg_id:
        raise HTTPException(404, "Release not found on source")
    return {"id": body.get("id"), "title": title, "release_group_id": rg_id}


@app.get("/sources/discogs/releases/{release_id}")
def lookup_discogs_release(release_id: int):
    try:
        body = sources.discogs.get(f"/releases/{release_id}")
    except Exception:
        log.exception("Discogs release lookup failed for id=%s", release_id)
        raise HTTPException(502, "Discogs release lookup failed")
    if not body:
        raise HTTPException(404, "Release not found on source")
    title = body.get("title")
    if not title:
        raise HTTPException(404, "Release not found on source")
    # master_id is 0/missing on standalone releases. Expose null so the
    # importer can recognise "no master to match against".
    master_id = body.get("master_id") or None
    return {"id": body.get("id"), "title": title, "master_id": master_id}


@app.get("/sources/deezer/albums/{album_id}")
def lookup_deezer_album(album_id: int):
    try:
        body = sources.deezer.get(f"/album/{album_id}")
    except Exception:
        log.exception("Deezer album lookup failed for id=%s", album_id)
        raise HTTPException(502, "Deezer album lookup failed")
    if body and body.get("error"):
        raise HTTPException(404, "Album not found on source")
    if not body:
        raise HTTPException(404, "Album not found on source")
    title = body.get("title")
    if not title:
        raise HTTPException(404, "Album not found on source")
    return {"id": body.get("id"), "title": title}


# ---------------------------------------------------------------------------
# Album endpoints
# ---------------------------------------------------------------------------


@app.get("/artists/{artist_id}/missing")
def missing_albums(artist_id: int):
    if not db.get_artist(artist_id):
        raise HTTPException(404, "Artist not found")
    return [_clean_album(a) for a in db.get_missing_albums(artist_id)]


@app.get("/artists/{artist_id}/albums")
def artist_albums(artist_id: int):
    if not db.get_artist(artist_id):
        raise HTTPException(404, "Artist not found")
    return db.get_albums_for_artist(artist_id)


@app.post("/albums/{album_id}/own")
def mark_owned(album_id: int):
    album = db.get_album(album_id)
    if not album:
        raise HTTPException(404, "Album not found")
    if album["owned"]:
        return {"status": "already_owned"}
    db.set_owned(album_id, True)
    return {"status": "ok"}


@app.post("/albums/{album_id}/genres")
def set_album_genres(album_id: int, body: AlbumGenresRequest):
    """Replace an album's genres with those read from its file tags.

    Deliberately independent of ownership: the importers call this for
    matched albums regardless of owned state, so re-tagging and re-importing
    refreshes genres even on already-owned albums. An empty list clears them.
    """
    if not db.get_album(album_id):
        raise HTTPException(404, "Album not found")
    db.set_album_genres(album_id, body.genres)
    return {"status": "ok", "album_id": album_id}


@app.post("/albums/{album_id}/wanted")
def mark_album_wanted(album_id: int):
    album = db.get_album(album_id)
    if not album:
        raise HTTPException(404, "Album not found")
    db.set_album_wanted(album_id, True)
    return {"status": "ok", "album_id": album_id}


@app.delete("/albums/{album_id}/wanted")
def unmark_album_wanted(album_id: int):
    album = db.get_album(album_id)
    if not album:
        raise HTTPException(404, "Album not found")
    db.set_album_wanted(album_id, False)
    return {"status": "ok", "album_id": album_id}


@app.post("/albums/{album_id}/tracks")
def fetch_album_tracks(album_id: int):
    album = db.get_album(album_id)
    if not album:
        raise HTTPException(404, "Album not found")
    if album.get("tracks_synced_at"):
        return {"status": "already_synced", "album_id": album_id}

    tracks = fetch_tracks_for_single_album(sources, db, album_id)
    if not tracks:
        return {"status": "no_tracks_found", "album_id": album_id}

    db.save_tracks(
        album_id,
        [{
            "medium_number": t.medium_number,
            "position": t.position,
            "title": t.title,
        } for t in tracks],
    )
    return {
        "status": "ok",
        "album_id": album_id,
        "tracks_fetched": len(tracks),
    }


# ---------------------------------------------------------------------------
# Wanted aggregates
# ---------------------------------------------------------------------------


@app.get("/wanted")
def get_wanted():
    return [_clean_album(a) for a in db.get_all_wanted_missing()]


@app.get("/wanted/artists")
def get_wanted_artists():
    return [_clean_artist(a) for a in db.get_wanted_artists()]


# ---------------------------------------------------------------------------
# Full sync
# ---------------------------------------------------------------------------


@app.post("/sync")
def full_sync(
    background_tasks: BackgroundTasks,
    workers: Optional[int] = Query(
        None, ge=1, le=64,
        description=(
            "Worker count for the parallel artist sync. When omitted, falls "
            "back (in order) to the MAX_WORKERS env var, then PROXY_IP_COUNT "
            "(so concurrency tracks the rotator's IP pool size by default), "
            "then 4. Explicit values override the env entirely. Range 1-64."
        ),
    ),
    prefix: Optional[str] = Query(
        None,
        description=(
            "Optional case-insensitive name prefix. Sync only artists whose "
            "names start with this string. Trailing wildcards (e.g. 'B*') "
            "are tolerated and stripped. Example: ?prefix=B syncs all artists "
            "starting with B."
        ),
        examples=["B", "The ", "Björk"],
    ),
    skip_synced_within: Optional[str] = Query(
        None,
        description=(
            "Skip artists whose last sync was within this duration. Format: "
            "integer + unit (s/m/h/d/w). Example: '7d' skips artists synced "
            "in the last 7 days. Artists that have never been synced are "
            "always included."
        ),
        examples=["7d", "24h", "30m"],
    ),
    tracks: Literal["missing", "owned", "all"] = Query(
        "missing",
        description=(
            "Which albums to fetch tracks for across the synced artists. "
            "'missing' (default) = monitored, unowned albums; 'owned' = "
            "albums you own; 'all' = both. 'owned'/'all' can trigger a large "
            "one-time backfill of track listings for your owned library."
        ),
    ),
):
    if not _full_sync_lock.acquire(blocking=False):
        return {"status": "sync_already_running"}

    # Resolve effective worker count: explicit ?workers= wins, else fall
    # back to the env-driven default. Both inputs are already bounded
    # ([1,64] via the Query validator above, and via _clamp_workers when
    # DEFAULT_PARALLEL_ARTISTS is computed at import time), so no
    # additional clamp is needed here.
    effective_workers = workers if workers is not None else DEFAULT_PARALLEL_ARTISTS

    # Tolerate the obvious wildcard syntaxes the user might type.
    clean_prefix: Optional[str] = None
    if prefix:
        clean_prefix = prefix.rstrip("*%").strip() or None

    skip_within = None
    if skip_synced_within:
        try:
            skip_within = parse_duration(skip_synced_within)
        except ValueError as exc:
            _full_sync_lock.release()
            raise HTTPException(400, f"Invalid skip_synced_within: {exc}")

    def _run():
        try:
            sync_all_artists(
                sources, db,
                max_workers=effective_workers,
                name_prefix=clean_prefix,
                skip_synced_within=skip_within,
                track_scope=tracks,
            )
        finally:
            _full_sync_lock.release()

    background_tasks.add_task(_run)
    return {
        "status": "sync_started",
        "workers": effective_workers,
        "prefix": clean_prefix,
        "skip_synced_within": str(skip_within) if skip_within else None,
        "tracks": tracks,
    }


@app.get("/sync/status")
def sync_status():
    """Whether a full sync is currently running. Cheap; the UI polls it."""
    return {"running": _full_sync_lock.locked()}


# ---------------------------------------------------------------------------
# Spotify playlist import
#
# Two endpoints:
#   POST /import/spotify        kick off a background job, return job_id
#   GET  /import/spotify/{id}   poll status + (when finished) full summary
#
# A third endpoint GET /import/spotify lists recent jobs (cap 50). The
# CLI uses the POST + GET-by-id pair; the list endpoint is human QoL for
# /docs and ad-hoc curl.
# ---------------------------------------------------------------------------


class SpotifyImportRequest(BaseModel):
    """Body for POST /import/spotify.

    `playlist` accepts a Spotify URL, URI (`spotify:playlist:...`), or
    bare 22-character playlist ID. The server parses it; the CLI does
    a sanity-check first so users get a fast local error.
    """
    playlist: str
    dry_run: bool = False
    workers: int = 2


@app.post("/import/spotify")
def start_spotify_import(
    body: SpotifyImportRequest,
    background_tasks: BackgroundTasks,
):
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        raise HTTPException(
            400,
            "Spotify import is not configured on this server. "
            "Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET and restart.",
        )

    try:
        playlist_id = parse_playlist_arg(body.playlist)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    workers = max(1, min(body.workers, 64))
    job_id = spotify_jobs.new_job(playlist_id, body.dry_run, workers)
    background_tasks.add_task(
        spotify_jobs.run_job,
        job_id,
        db=db,
        sources=sources,
        client_id=SPOTIFY_CLIENT_ID,
        client_secret=SPOTIFY_CLIENT_SECRET,
        playlist_id=playlist_id,
        dry_run=body.dry_run,
        workers=workers,
        refresh_token=db.get_setting(spotify_jobs.REFRESH_TOKEN_KEY),
    )
    return {
        "status": "started",
        "job_id": job_id,
        "playlist_id": playlist_id,
        "dry_run": body.dry_run,
        "workers": workers,
    }


@app.get("/import/spotify/{job_id}")
def get_spotify_import(job_id: str):
    snap = spotify_jobs.snapshot(job_id)
    if snap is None:
        raise HTTPException(404, "Unknown job_id (or evicted from history)")
    return snap


@app.get("/import/spotify")
def list_spotify_imports():
    """Most-recent-first list of known jobs."""
    return spotify_jobs.list_jobs()
