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

The add-artist flow calls sync.add_and_sync_artist — the same pipeline
main.add_artist uses — so this module never imports main (which would be
an import cycle) yet shares one implementation of dedup/resolve/add/sync.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
from itertools import groupby
from pathlib import Path
from typing import Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Form,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from sync import (
    DEFAULT_PARALLEL_ARTISTS,
    add_and_sync_artist,
    fetch_tracks_only_for_artist,
    import_lastfm_tag,
    sync_all_artists,
)

log = logging.getLogger(__name__)

SEEKR_UI_PASSWORD = os.environ.get("SEEKR_UI_PASSWORD", "")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

router = APIRouter()

_SEE_OTHER = status.HTTP_303_SEE_OTHER
_MONITOR_MODES = ("all", "selected", "none")

# Last.fm tag-import job state. Module-level (like SEEKR_UI_PASSWORD) rather
# than app.state: only the routes below touch it, so keeping it here avoids
# a wiring dependency on main.py — the status route can never 500 because a
# main.py from a different version didn't populate app.state. The lock marks
# "running"; the dict holds the latest run's outcome and is replaced
# wholesale (never mutated) so readers always see a consistent snapshot.
_lastfm_import_lock = threading.Lock()
_lastfm_import_state: dict = {"tag": None, "summary": None, "error": None}

# Library is paged so a 15k-artist collection renders a bounded slice up
# front and streams the rest in on scroll (HTMX `revealed` sentinel) instead
# of laying out the whole list — and zero cover images, to spare source
# bandwidth. PAGE_SIZE rows land per request.
PAGE_SIZE = 120
_ALPHABET = [*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "#"]


def _norm_letter(value: str) -> str:
    """Validate the A–Z jump-rail param; anything off the rail means 'all'."""
    v = (value or "").strip().upper()
    return v if v in _ALPHABET else ""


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


# Sort keys exposed by the album table's column headers, mapped to a
# Python sort key over the album dicts. Year sorts albums without a year
# last (in ascending order); ties fall back to title for a stable view.
_ALBUM_SORTS = {
    "year": lambda a: (a["year"] is None, a["year"] or 0, (a["title"] or "").lower()),
    "title": lambda a: (a["title"] or "").lower(),
    "type": lambda a: ((a["release_type"] or "").lower(), (a["title"] or "").lower()),
}
_OWNED_FILTERS = ("all", "owned", "missing")


def _prepare_albums(
    db, artist_id: int, sort: str, direction: str, owned: str
) -> tuple[list[dict], str, str, str]:
    """Fetch an artist's albums and apply the requested owned-filter and
    column sort. Returns the albums plus the normalized (sort, direction,
    owned) so callers can echo valid state back into the template."""
    if sort not in _ALBUM_SORTS:
        sort = "year"
    if direction not in ("asc", "desc"):
        direction = "asc"
    if owned not in _OWNED_FILTERS:
        owned = "all"

    albums = db.get_albums_for_artist(artist_id)
    if owned == "owned":
        albums = [a for a in albums if a["owned"]]
    elif owned == "missing":
        albums = [a for a in albums if not a["owned"]]
    albums.sort(key=_ALBUM_SORTS[sort], reverse=(direction == "desc"))
    return albums, sort, direction, owned


def _albums_fragment(
    request: Request,
    db,
    artist: dict,
    sort: str = "year",
    direction: str = "asc",
    owned: str = "all",
) -> Response:
    """Render just the albums table — the HTMX swap target shared by the
    sort/filter controls and the monitor-mode and want-all actions."""
    albums, sort, direction, owned = _prepare_albums(
        db, artist["id"], sort, direction, owned
    )
    return templates.TemplateResponse(
        request,
        "_albums_table.html",
        {
            "artist": artist,
            "albums": albums,
            "sort": sort,
            "dir": direction,
            "owned": owned,
        },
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


def _artist_page(db, q: str, genres: list[int], letter: str, offset: int):
    """Fetch one library page. Asks for PAGE_SIZE+1 rows so the caller knows
    whether a 'load more' sentinel is needed without a second COUNT query."""
    rows = db.get_artists(
        q.strip() or None,
        genre_ids=genres or None,
        letter=letter or None,
        limit=PAGE_SIZE + 1,
        offset=offset,
    )
    has_more = len(rows) > PAGE_SIZE
    return rows[:PAGE_SIZE], has_more


@router.get("/ui", include_in_schema=False)
def library(
    request: Request,
    q: str = "",
    genres: list[int] = Query(default=[]),
    letter: str = "",
):
    db = request.app.state.db
    letter = _norm_letter(letter)
    rows, has_more = _artist_page(db, q, genres, letter, 0)
    return templates.TemplateResponse(
        request,
        "library.html",
        _ctx(
            request,
            nav_active="library",
            artists=rows,
            q=q,
            letter=letter,
            offset=0,
            has_more=has_more,
            next_offset=PAGE_SIZE,
            total=db.count_artists(
                q.strip() or None, genre_ids=genres or None, letter=letter or None
            ),
            filtered=bool(q or genres or letter),
            alphabet=_ALPHABET,
            all_genres=db.get_all_genres(),
            selected_genres=set(genres),
        ),
    )


@router.get("/ui/partials/artists", include_in_schema=False)
def partial_artists(
    request: Request,
    q: str = "",
    genres: list[int] = Query(default=[]),
    letter: str = "",
    offset: int = 0,
):
    db = request.app.state.db
    letter = _norm_letter(letter)
    offset = max(0, offset)
    rows, has_more = _artist_page(db, q, genres, letter, offset)
    # Only a fresh filter (offset 0) refreshes the header tally via an
    # out-of-band swap; scroll-in pages (offset > 0) just append rows.
    count = (
        db.count_artists(q.strip() or None, genre_ids=genres or None, letter=letter or None)
        if offset == 0
        else None
    )
    return templates.TemplateResponse(
        request,
        "_artist_list.html",
        {
            "artists": rows,
            "q": q,
            "letter": letter,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + PAGE_SIZE,
            "filtered": bool(q or genres or letter),
            "count": count,
        },
    )


@router.get("/ui/genres", include_in_schema=False)
def genres_page(request: Request):
    """The genre picker, now its own subpage (reached from the library's A–Z
    rail) instead of a chip row stamped onto the library. Each genre links
    back to the library with that genre's filter applied."""
    db = request.app.state.db
    return templates.TemplateResponse(
        request,
        "genres.html",
        _ctx(
            request,
            nav_active="library",
            all_genres=db.get_all_genres(),
            alphabet=_ALPHABET,
        ),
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
    """Add a Discogs-anchored artist and navigate to its record.

    add_and_sync_artist owns the whole pipeline — dedup by cross-ref,
    MB/Deezer name resolution (with the Discogs "(2)" suffix stripped),
    add, initial sync, and rollback on sync failure. This handler only
    maps its outcomes onto redirects: an artist that already exists (by
    cross-ref or exact re-add) just navigates to the existing record; a
    failed sync bounces back to the add page.
    """
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse("/ui/add", status_code=_SEE_OTHER)

    try:
        result = add_and_sync_artist(
            request.app.state.sources,
            request.app.state.db,
            source="discogs",
            source_artist_id=str(discogs_id),
            name=name,
            thumb=thumb or None,
            discogs_id=discogs_id,
            monitor_mode="all",
        )
    except Exception:
        log.exception("add + initial sync failed for %s", name)
        return RedirectResponse("/ui/add", status_code=_SEE_OTHER)

    return RedirectResponse(
        f"/ui/artists/{result['artist_id']}", status_code=_SEE_OTHER
    )


# ---------------------------------------------------------------------------
# Last.fm tag importer
# ---------------------------------------------------------------------------


@router.get("/ui/lastfm", include_in_schema=False)
def lastfm_page(request: Request):
    return templates.TemplateResponse(
        request,
        "lastfm.html",
        _ctx(request, nav_active="lastfm", monitor_modes=_MONITOR_MODES),
    )


def _lastfm_status_response(
    request: Request,
    *,
    running: bool = False,
    tag: Optional[str] = None,
    summary: Optional[dict] = None,
    error: Optional[str] = None,
) -> Response:
    """Render the import-status panel — the swap target shared by the form
    POST, the page-load probe, and the 2s poll while a run is active."""
    return templates.TemplateResponse(
        request, "_lastfm_status.html",
        _ctx(request, running=running, tag=tag, summary=summary, error=error),
    )


@router.post("/ui/lastfm", include_in_schema=False)
def lastfm_import(
    request: Request,
    background_tasks: BackgroundTasks,
    tag: str = Form(...),
    count: int = Form(25),
    monitor_mode: str = Form("all"),
    resync_existing: str = Form(""),
    csrf: str = Form(""),
):
    """Start a tag import in the background and return the polling panel.

    The import itself (add + initial sync per artist) runs for minutes on
    larger counts — far past browser/proxy timeouts — so it runs as a
    background task guarded by lastfm_import_lock, with the outcome parked
    in app.state.lastfm_import for the status partial. Mirrors the full-sync
    start/poll pattern.
    """
    global _lastfm_import_state

    # Posted from a plain form, so the token rides in a hidden field. A bad
    # token renders the status panel with an error rather than silently
    # doing nothing (the form target is the result panel, not a redirect).
    if not _csrf_value_ok(request, csrf):
        # Report the real lock state so a rejected submit during a running
        # import shows the error *and* keeps the running panel polling,
        # instead of silently dropping the run from view.
        return _lastfm_status_response(
            request, running=_lastfm_import_lock.locked(),
            tag=_lastfm_import_state.get("tag"),
            error="Session expired — reload and try again.",
        )

    tag = tag.strip()
    if monitor_mode not in _MONITOR_MODES:
        monitor_mode = "all"
    count = max(1, min(count, 1000))
    # Unchecked checkboxes aren't posted at all; a checked one sends "on".
    resync = resync_existing.strip().lower() in ("on", "true", "1", "yes")
    if not tag:
        return _lastfm_status_response(
            request, running=_lastfm_import_lock.locked(),
            tag=_lastfm_import_state.get("tag"),
            error="Enter a tag to import.",
        )

    if not _lastfm_import_lock.acquire(blocking=False):
        # An import is already running; show its status and keep polling.
        return _lastfm_status_response(
            request, running=True, tag=_lastfm_import_state.get("tag"),
        )

    _lastfm_import_state = {"tag": tag, "summary": None, "error": None}
    sources = request.app.state.sources
    db = request.app.state.db

    def _run() -> None:
        global _lastfm_import_state
        try:
            summary = import_lastfm_tag(
                sources, db, tag, count,
                monitor_mode=monitor_mode, resync_existing=resync,
            )
            _lastfm_import_state = {
                "tag": tag, "summary": summary, "error": None,
            }
        except Exception:
            log.exception("Last.fm tag import failed for %r", tag)
            _lastfm_import_state = {
                "tag": tag, "summary": None,
                "error": "Import failed — check the server logs.",
            }
        finally:
            _lastfm_import_lock.release()

    background_tasks.add_task(_run)
    return _lastfm_status_response(request, running=True, tag=tag)


@router.get("/ui/partials/lastfm-status", include_in_schema=False)
def partial_lastfm_status(request: Request, poll: int = 0):
    state = _lastfm_import_state
    running = _lastfm_import_lock.locked()
    if poll and running:
        # Mid-run 2s poll with nothing new to say. 204 makes htmx skip the
        # swap, so the aria-live region isn't re-announced (and the pulse
        # animation isn't restarted) every 2s for the length of the run —
        # the panel only changes at start and finish.
        return Response(status_code=204)
    return _lastfm_status_response(
        request,
        running=running,
        tag=state.get("tag"),
        # While running, the state holds no outcome yet; gate anyway so a
        # stale read can't flash the previous run's result mid-import.
        summary=None if running else state.get("summary"),
        error=None if running else state.get("error"),
    )


# ---------------------------------------------------------------------------
# Artist detail + album actions
# ---------------------------------------------------------------------------


@router.get("/ui/artists/{artist_id}", include_in_schema=False)
def artist_detail(
    request: Request,
    artist_id: int,
    sort: str = "year",
    direction: str = Query("asc", alias="dir"),
    owned: str = "all",
):
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return RedirectResponse("/ui", status_code=_SEE_OTHER)
    albums, sort, direction, owned = _prepare_albums(
        db, artist_id, sort, direction, owned
    )
    return templates.TemplateResponse(
        request,
        "artist_detail.html",
        _ctx(
            request,
            nav_active="library",
            artist=artist,
            albums=albums,
            genres=db.get_genres_for_artist(artist_id),
            sort=sort,
            dir=direction,
            owned=owned,
        ),
    )


@router.get("/ui/artists/{artist_id}/albums", include_in_schema=False)
def artist_albums(
    request: Request,
    artist_id: int,
    sort: str = "year",
    direction: str = Query("asc", alias="dir"),
    owned: str = "all",
):
    """HTMX fragment behind the sort-header links and the owned filter."""
    db = request.app.state.db
    artist = db.get_artist(artist_id)
    if artist is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return _albums_fragment(request, db, artist, sort, direction, owned)


@router.post("/ui/artists/{artist_id}/monitor-mode", include_in_schema=False)
def set_monitor_mode(
    request: Request,
    artist_id: int,
    monitor_mode: str = Form(...),
    sort: str = Form("year"),
    direction: str = Form("asc", alias="dir"),
    owned: str = Form("all"),
):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    if monitor_mode not in _MONITOR_MODES:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    db = request.app.state.db
    if not db.set_monitor_mode(artist_id, monitor_mode):
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return _albums_fragment(
        request, db, db.get_artist(artist_id), sort, direction, owned
    )


@router.post("/ui/artists/{artist_id}/wanted", include_in_schema=False)
def mark_all_wanted(
    request: Request,
    artist_id: int,
    sort: str = Form("year"),
    direction: str = Form("asc", alias="dir"),
    owned: str = Form("all"),
):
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
    return _albums_fragment(request, db, artist, sort, direction, owned)


@router.post("/ui/artists/{artist_id}/delete", include_in_schema=False)
def delete_artist(request: Request, artist_id: int, csrf: str = Form("")):
    if not _csrf_value_ok(request, csrf):
        return RedirectResponse(
            f"/ui/artists/{artist_id}", status_code=_SEE_OTHER
        )
    request.app.state.db.remove_artist(artist_id)
    return RedirectResponse("/ui", status_code=_SEE_OTHER)


def _matches_owned_filter(album: dict, owned: str) -> bool:
    """Whether an album still belongs in the table under the active
    owned-filter. Toggling own can move an album out of the 'owned' or
    'missing' view; the wanted toggle never affects ownership so it stays."""
    if owned == "owned":
        return bool(album["owned"])
    if owned == "missing":
        return not album["owned"]
    return True


def _album_row_or_remove(request: Request, album: dict, owned: str) -> Response:
    """Re-render the album's row group, or — if it no longer matches the
    active filter — an empty 200 so the HTMX outerHTML swap drops it.
    (A 204 would tell HTMX to skip the swap, leaving a stale row.)"""
    if not _matches_owned_filter(album, owned):
        return Response(content=b"", media_type="text/html")
    return templates.TemplateResponse(
        request, "_album_row.html", {"album": album}
    )


@router.post("/ui/albums/{album_id}/own", include_in_schema=False)
def toggle_owned(request: Request, album_id: int, owned: str = Form("all")):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_owned(album_id, not album["owned"])
    return _album_row_or_remove(request, db.get_album(album_id), owned)


@router.post("/ui/albums/{album_id}/wanted", include_in_schema=False)
def toggle_album_wanted(request: Request, album_id: int, owned: str = Form("all")):
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    album = db.get_album(album_id)
    if album is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    db.set_album_wanted(album_id, not album["wanted"])
    return _album_row_or_remove(request, db.get_album(album_id), owned)


@router.get("/ui/albums/{album_id}/tracks", include_in_schema=False)
def album_tracks(request: Request, album_id: int):
    db = request.app.state.db
    if db.get_album(album_id) is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return templates.TemplateResponse(
        request,
        "_album_tracks.html",
        {"album_id": album_id, "media": db.get_album_tracks(album_id)},
    )


# ---------------------------------------------------------------------------
# Wanted
# ---------------------------------------------------------------------------


def _wanted_context(db) -> dict:
    """Group the wanted-missing albums by artist and tally the totals the
    Wanted view shows (per-artist counts come from each group's length)."""
    rows = db.get_all_wanted_missing(with_tracks=False)
    # rows arrive ordered by artistName, so groupby cleanly buckets them —
    # but the KEY is artistId, so two distinct artists that share a display
    # name (possible despite the Discogs "(2)" suffix) stay separate groups.
    groups = [
        (items[0]["artistName"], items)
        for _, grouped in groupby(rows, key=lambda a: a["artistId"])
        if (items := list(grouped))
    ]
    return {"groups": groups, "total": len(rows)}


def _wanted_fragment(request: Request, db) -> Response:
    """Render just the wanted list + counts — the HTMX swap target the
    remove-selected action replaces after un-wanting albums."""
    return templates.TemplateResponse(
        request, "_wanted_list.html", _wanted_context(db)
    )


@router.get("/ui/wanted", include_in_schema=False)
def wanted(request: Request):
    return templates.TemplateResponse(
        request,
        "wanted.html",
        _ctx(request, nav_active="wanted", **_wanted_context(request.app.state.db)),
    )


@router.post("/ui/wanted/remove", include_in_schema=False)
def remove_wanted(request: Request, album_ids: list[int] = Form(default=[])):
    """Un-want the selected albums (drops them from the Wanted view without
    touching ownership), then re-render the list with refreshed counts."""
    if not _csrf_header_ok(request):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    db = request.app.state.db
    for album_id in album_ids:
        db.set_album_wanted(album_id, False)
    return _wanted_fragment(request, db)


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


