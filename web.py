"""web.py - server-rendered web UI (HTMX + Jinja2).

Mounted by main.py under /ui (+ /login, /logout, /static) alongside the
JSON API and served by the same uvicorn process. Auth is a single shared
password (SEEKR_UI_PASSWORD) that establishes a signed-cookie session;
request gating lives in webauth.auth_outcome and the SessionMiddleware in
main.py. The DB and SourceRegistry are read from app.state so this module
never imports main (which would be an import cycle).

State-changing routes verify a per-session CSRF token: HTMX requests send
it as the X-CSRF-Token header (set once on <body> via hx-headers), while
plain form posts carry it in a hidden field.

The add-artist flow mirrors main.add_artist rather than calling it — the
same deliberate replication import_spotify.py uses, to keep this module
free of an inbound dependency on the FastAPI handlers.
"""

from __future__ import annotations

import logging
import os
import secrets
from itertools import groupby
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Form, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

import spotify_jobs
from sources.spotify import parse_playlist_arg
from sync import (
    DEFAULT_PARALLEL_ARTISTS,
    fetch_tracks_only_for_artist,
    sync_all_artists,
    sync_artist,
)

log = logging.getLogger(__name__)

SEEKR_UI_PASSWORD = os.environ.get("SEEKR_UI_PASSWORD", "")
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

router = APIRouter()

_SEE_OTHER = status.HTTP_303_SEE_OTHER
_MONITOR_MODES = ("all", "selected", "none")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ui_enabled() -> bool:
    """The UI is usable only once a login password is configured."""
    return bool(SEEKR_UI_PASSWORD)


def _csrf_value_ok(request: Request, token: str) -> bool:
    expected = request.session.get("csrf", "")
    return bool(expected) and secrets.compare_digest(token or "", expected)


def _csrf_header_ok(request: Request) -> bool:
    """CSRF check for HTMX requests, which carry the token as a header."""
    return _csrf_value_ok(request, request.headers.get("X-CSRF-Token", ""))


def _ctx(request: Request, **extra) -> dict:
    """Template context with the session CSRF token always available (for
    the <body> hx-headers and hidden form fields in base.html)."""
    ctx = {"csrf": request.session.get("csrf", "")}
    ctx.update(extra)
    return ctx


def _albums_fragment(request: Request, db, artist: dict) -> Response:
    """Render just the albums table — the HTMX swap target shared by the
    monitor-mode and want-all actions."""
    albums = db.get_albums_for_artist(artist["id"])
    return templates.TemplateResponse(
        request, "_albums_table.html", {"artist": artist, "albums": albums}
    )


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@router.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


@router.get("/login", include_in_schema=False)
def login_form(request: Request):
    if request.session.get("authed"):
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"ui_enabled": _ui_enabled(), "error": None},
    )


@router.post("/login", include_in_schema=False)
def login_submit(request: Request, password: str = Form("")):
    if not _ui_enabled():
        return templates.TemplateResponse(
            request,
            "login.html",
            {"ui_enabled": False, "error": None},
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if not secrets.compare_digest(password, SEEKR_UI_PASSWORD):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"ui_enabled": True, "error": "Incorrect password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    request.session["authed"] = True
    request.session["csrf"] = secrets.token_urlsafe(32)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


@router.post("/logout", include_in_schema=False)
def logout(request: Request, csrf: str = Form("")):
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    request.session.clear()
    return RedirectResponse("/login", status_code=_SEE_OTHER)


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------


@router.get("/ui", include_in_schema=False)
def library(request: Request):
    artists = request.app.state.db.get_artists()
    return templates.TemplateResponse(
        request,
        "library.html",
        _ctx(request, nav_active="library", artists=artists),
    )


@router.get("/ui/partials/artists", include_in_schema=False)
def partial_artists(request: Request, q: str = ""):
    artists = request.app.state.db.get_artists(q.strip() or None)
    return templates.TemplateResponse(
        request, "_artist_list.html", {"artists": artists}
    )


# ---------------------------------------------------------------------------
# Add artist
# ---------------------------------------------------------------------------


@router.get("/ui/add", include_in_schema=False)
def add_page(request: Request):
    return templates.TemplateResponse(
        request, "add.html", _ctx(request, nav_active="add")
    )


@router.get("/ui/partials/discogs-search", include_in_schema=False)
def partial_discogs_search(request: Request, q: str = ""):
    results = None
    if q.strip():
        try:
            results = request.app.state.sources.discogs.search_artists(q.strip())
        except Exception:
            log.exception("Discogs search failed for %r", q)
            results = []
    return templates.TemplateResponse(
        request, "_discogs_results.html", _ctx(request, results=results)
    )


@router.post("/ui/add", include_in_schema=False)
def add_artist(
    request: Request,
    discogs_id: int = Form(...),
    name: str = Form(...),
    thumb: str = Form(""),
    csrf: str = Form(""),
):
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse("/ui/add", status_code=_SEE_OTHER)
    db = request.app.state.db
    sources = request.app.state.sources

    # Dedup: an artist already monitored under this Discogs ID just
    # navigates to the existing record.
    try:
        existing = db.find_artist_by_any_cross_ref(discogs_id=discogs_id)
    except ValueError:
        existing = None  # cross-ref conflict — let the add path surface it
    if existing is not None:
        return RedirectResponse(
            f"/ui/artists/{existing['id']}", status_code=_SEE_OTHER
        )

    # Resolve cross-refs by name so the initial sync has IDs to work with
    # (mirrors main.add_artist).
    mb_id = None
    deezer_id = None
    try:
        mb_id = sources.musicbrainz.resolve_artist(name)
    except Exception:
        log.exception("MB resolve_artist failed for %s", name)
    try:
        deezer_id = sources.deezer.resolve_artist(name)
    except Exception:
        log.exception("Deezer resolve_artist failed for %s", name)

    artist_id, created = db.add_artist(
        source="discogs",
        source_artist_id=str(discogs_id),
        name=name,
        thumb=thumb or None,
        discogs_id=discogs_id,
        mb_id=mb_id,
        deezer_id=deezer_id,
        monitor_mode="all",
    )

    if created:
        try:
            sync_artist(sources, db, artist_id)
        except Exception:
            log.exception("initial sync failed for %s; rolling back", name)
            try:
                db.remove_artist(artist_id)
            except Exception:
                log.exception("rollback failed for %s", name)
            return RedirectResponse("/ui/add", status_code=_SEE_OTHER)

    return RedirectResponse(f"/ui/artists/{artist_id}", status_code=_SEE_OTHER)


# ---------------------------------------------------------------------------
# Artist detail + album actions
# ---------------------------------------------------------------------------


@router.get("/ui/artists/{artist_id}", include_in_schema=False)
def artist_detail(request: Request, artist_id: int):
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    albums = db.get_albums_for_artist(artist_id)
    return templates.TemplateResponse(
        request,
        "artist_detail.html",
        _ctx(request, nav_active="library", artist=artist, albums=albums),
    )


@router.post("/ui/artists/{artist_id}/monitor-mode", include_in_schema=False)
def set_monitor_mode(
    request: Request, artist_id: int, monitor_mode: str = Form(...)
):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if monitor_mode not in _MONITOR_MODES:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    db = request.app.state.db
    if not db.set_monitor_mode(artist_id, monitor_mode):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return _albums_fragment(request, db, db.get_artist(artist_id))


@router.post("/ui/artists/{artist_id}/wanted", include_in_schema=False)
def mark_all_wanted(request: Request, artist_id: int):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    # Fetch track listings for any missing albums first (mirrors
    # main.mark_artist_wanted) so the wanted view has them.
    if db.artist_needs_track_sync(artist_id):
        try:
            fetch_tracks_only_for_artist(request.app.state.sources, db, artist_id)
        except Exception:
            log.exception("track fetch failed for %s", artist["name"])
    db.set_wanted_for_artist(artist_id, True)
    return _albums_fragment(request, db, artist)


@router.post("/ui/artists/{artist_id}/delete", include_in_schema=False)
def delete_artist(request: Request, artist_id: int, csrf: str = Form("")):
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse(
            f"/ui/artists/{artist_id}", status_code=_SEE_OTHER
        )
    request.app.state.db.remove_artist(artist_id)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


@router.post("/ui/albums/{album_id}/own", include_in_schema=False)
def toggle_owned(request: Request, album_id: int):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_owned(album_id, not album["owned"])
    return templates.TemplateResponse(
        request, "_album_row.html", {"album": db.get_album(album_id)}
    )


@router.post("/ui/albums/{album_id}/wanted", include_in_schema=False)
def toggle_album_wanted(request: Request, album_id: int):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_album_wanted(album_id, not album["wanted"])
    return templates.TemplateResponse(
        request, "_album_row.html", {"album": db.get_album(album_id)}
    )


# ---------------------------------------------------------------------------
# Wanted
# ---------------------------------------------------------------------------


@router.get("/ui/wanted", include_in_schema=False)
def wanted(request: Request):
    rows = request.app.state.db.get_all_wanted_missing()
    # rows arrive ordered by artistName, so groupby cleanly buckets them.
    groups = [(name, list(items)) for name, items in groupby(
        rows, key=lambda a: a["artistName"]
    )]
    return templates.TemplateResponse(
        request, "wanted.html", _ctx(request, nav_active="wanted", groups=groups)
    )


# ---------------------------------------------------------------------------
# Full sync
# ---------------------------------------------------------------------------


@router.get("/ui/sync", include_in_schema=False)
def sync_page(request: Request):
    running = request.app.state.full_sync_lock.locked()
    return templates.TemplateResponse(
        request, "sync.html", _ctx(request, nav_active="sync", running=running)
    )


@router.get("/ui/partials/sync-status", include_in_schema=False)
def partial_sync_status(request: Request):
    running = request.app.state.full_sync_lock.locked()
    return templates.TemplateResponse(
        request, "_sync_status.html", {"running": running}
    )


@router.post("/ui/sync/start", include_in_schema=False)
def sync_start(request: Request, background_tasks: BackgroundTasks):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    lock = request.app.state.full_sync_lock
    db = request.app.state.db
    sources = request.app.state.sources
    # Mirror main.full_sync: acquire non-blocking; if a sync is already
    # running, fall through and just report the running state.
    if lock.acquire(blocking=False):
        def _run() -> None:
            try:
                sync_all_artists(sources, db, max_workers=DEFAULT_PARALLEL_ARTISTS)
            finally:
                lock.release()
        background_tasks.add_task(_run)
    return templates.TemplateResponse(
        request, "_sync_status.html", {"running": lock.locked()}
    )


# ---------------------------------------------------------------------------
# Spotify import
# ---------------------------------------------------------------------------


@router.get("/ui/import", include_in_schema=False)
def import_page(request: Request):
    configured = bool(SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET)
    return templates.TemplateResponse(
        request,
        "import.html",
        _ctx(request, nav_active="import", configured=configured),
    )


@router.post("/ui/import/start", include_in_schema=False)
def import_start(
    request: Request,
    background_tasks: BackgroundTasks,
    playlist: str = Form(""),
    dry_run: str = Form(""),
):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if not (SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET):
        return templates.TemplateResponse(
            request,
            "_import_progress.html",
            {"job": None, "error": "Spotify is not configured on this server "
             "(set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET)."},
        )
    try:
        playlist_id = parse_playlist_arg(playlist)
    except ValueError as exc:
        return templates.TemplateResponse(
            request, "_import_progress.html", {"job": None, "error": str(exc)}
        )
    dry = bool(dry_run)
    job_id = spotify_jobs.new_job(playlist_id, dry, 2)
    background_tasks.add_task(
        spotify_jobs.run_job,
        job_id,
        db=request.app.state.db,
        sources=request.app.state.sources,
        client_id=SPOTIFY_CLIENT_ID,
        client_secret=SPOTIFY_CLIENT_SECRET,
        playlist_id=playlist_id,
        dry_run=dry,
        workers=2,
    )
    return templates.TemplateResponse(
        request,
        "_import_progress.html",
        {"job": spotify_jobs.snapshot(job_id), "error": None},
    )


@router.get("/ui/partials/import/{job_id}", include_in_schema=False)
def partial_import(request: Request, job_id: str):
    return templates.TemplateResponse(
        request,
        "_import_progress.html",
        {"job": spotify_jobs.snapshot(job_id), "error": None},
    )
