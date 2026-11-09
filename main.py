"""
main.py - FastAPI app exposing artist/album/sync endpoints.

This module contains only HTTP routes and request/response shapes.
All sync logic lives in sync.py; source clients in sources/*.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal, Optional

from fastapi import (
    BackgroundTasks,
    FastAPI,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from starlette.middleware.sessions import SessionMiddleware

import downloader
import fleet
import pathsafe
import referenceset
import settings as settings_catalog
import collectionscan
import sourcelookup
import storage
from db import Database, LastAdminError, WorkerIdentityConflict
from matching import normalize_title, strip_disambiguation
from web import (
    _after_password_change,
    _notify_email_change,
    artist_rewrite_guard,
    router as web_router,
)
from webauth import (
    MIN_PASSWORD_LEN,
    MUST_CHANGE_PATH,
    NAME_RULE,
    PUBLIC_LISTENER_ROLES,
    ROLE_ADMIN,
    ROLES,
    USERNAME_RULE,
    TokenRedactingFilter,
    auth_outcome,
    can_access,
    hash_fingerprint,
    hash_password,
    is_public,
    is_public_listener,
    is_ui_path,
    must_change_allows,
    normalize_email,
    public_port_from_env,
    valid_email,
    valid_name,
    valid_username,
)
from sources import SourceUnavailable
from sources.listenbrainz import FRESH_SORTS, MAX_FRESH_DAYS, SITEWIDE_RANGES
from sources.lastfm import SIMILAR_MAX
from sources.listenbrainz import MAX_LIMIT as LB_CHART_DEPTH
from sync import (
    MAX_IMPORT_COUNT,
    SourceRegistry,
    add_and_sync_artist,
    backfill_discogs_ids,
    backfill_similar_graph,
    backfill_wanted_durations,
    build_sources_from_env,
    default_parallel_artists,
    enrich_library_genres,
    fetch_tracks_for_single_album,
    fetch_tracks_only_for_artist,
    fill_just_wanted,
    import_lastfm_similar,
    import_lastfm_tag,
    import_listenbrainz_chart,
    import_listenbrainz_fresh,
    import_listenbrainz_releases_chart,
    import_listenbrainz_similar_from_library,
    parse_duration,
    summarize_sync_reports,
    supplied_mbid_namesake_check,
    sync_all_artists,
    sync_artist,
    want_popular_for_artist,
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

# The access line carries the query string, and a reset link's token sits in
# it (GET /reset-password?token=...). A GET never spends the token, so a
# logged one stays usable for its whole hour. A filter on the LOGGER (not a
# handler) runs before any handler, ours or uvicorn's, and uvicorn's
# dictConfig leaves logger filters in place.
_access_logger = logging.getLogger("uvicorn.access")
if not any(isinstance(f, TokenRedactingFilter)
           for f in _access_logger.filters):
    _access_logger.addFilter(TokenRedactingFilter())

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
_discogs_backfill_lock = threading.Lock()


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
SEEKR_UI_PASSWORD = os.environ.get("SEEKR_UI_PASSWORD", "")


def _seed_admin_from_env(db: Database) -> None:
    """First-run bootstrap: if no users exist yet and SEEKR_UI_PASSWORD is
    set, create an `admin` account from it. This keeps existing single-
    password deployments working — the env var becomes the bootstrap admin
    credential rather than a global shared key. Once any user exists (e.g.
    one created via the Users page) this is a no-op, so rotating the admin's
    password in the UI is not undone on the next restart."""
    if not SEEKR_UI_PASSWORD or db.count_users() > 0:
        return
    db.create_user("admin", hash_password(SEEKR_UI_PASSWORD), ROLE_ADMIN, "admin")
    logging.getLogger("seekr").info(
        "seeded initial 'admin' user from SEEKR_UI_PASSWORD"
    )


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _assert_api_protected() -> None:
    """Fail closed at boot when the JSON API would be wide open.

    With no SEEKR_API_KEY configured, webauth.auth_outcome falls through to
    "allow" for every non-account API path, so an anonymous internet caller
    could add/delete artists, trigger syncs, and drive the rate-limited
    source proxies. That's only acceptable on a trusted network. Require
    either a configured key or an explicit SEEKR_ALLOW_OPEN_API opt-in;
    otherwise refuse to start, logging exactly what's wrong and how to fix
    it so the failure is self-explanatory in the container logs."""
    if SEEKR_API_KEY or SEEKR_ALLOW_OPEN_API:
        return
    log.error(
        "REFUSING TO START: the JSON API is unauthenticated. SEEKR_API_KEY "
        "is not set, so every API endpoint (add/delete artists, trigger "
        "syncs, the Discogs/MusicBrainz/Deezer proxies) is reachable by "
        "anyone who can reach this server — unsafe on the open internet."
    )
    log.error(
        "To fix: set SEEKR_API_KEY to a long random secret (recommended for "
        "any internet-exposed deployment). The web UI keeps working without "
        "the key — a logged-in session still authorises API calls."
    )
    log.error(
        "Or, only if this server is on a trusted/local network and you "
        "intend the API to be open, set SEEKR_ALLOW_OPEN_API=1 to bypass "
        "this check deliberately."
    )
    raise RuntimeError(
        "JSON API is unauthenticated: set SEEKR_API_KEY, or "
        "SEEKR_ALLOW_OPEN_API=1 to allow it intentionally"
    )


# Session cookies are marked Secure (TLS-only) by default. For local HTTP
# testing — where a browser won't send a Secure cookie back over
# http://localhost — set SEEKR_INSECURE_COOKIES=1 to drop the Secure flag.
# Never enable this on a network-exposed deployment.
_COOKIE_SECURE = not _env_flag("SEEKR_INSECURE_COOKIES")

# When SEEKR_API_KEY is unset the JSON API is reachable by any anonymous
# caller (see webauth.auth_outcome's open-API fallback) — fine on a trusted
# LAN, dangerous on the open internet. The startup guard below refuses to
# boot in that state unless this opt-in is set, so a public deploy can't
# silently expose add/delete/sync and the source proxies.
SEEKR_ALLOW_OPEN_API = _env_flag("SEEKR_ALLOW_OPEN_API")

# The interactive API docs (/docs, /redoc, /openapi.json) enumerate the whole
# API surface. Off by default — an unnecessary disclosure on a public deploy —
# and re-enabled with SEEKR_ENABLE_DOCS=1 for local exploration.
_DOCS_ENABLED = _env_flag("SEEKR_ENABLE_DOCS")

# UI session lifetime (signed cookie max-age), in seconds. Default 7 days;
# override with SEEKR_SESSION_MAX_AGE. A non-positive/unparseable value falls
# back to the default rather than minting a session-less or never-expiring
# cookie.
_DEFAULT_SESSION_MAX_AGE = 7 * 24 * 3600


def _session_max_age() -> int:
    raw = os.environ.get("SEEKR_SESSION_MAX_AGE", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            log.warning(
                "ignoring non-integer SEEKR_SESSION_MAX_AGE=%r; using %ds",
                raw, _DEFAULT_SESSION_MAX_AGE,
            )
        else:
            if value > 0:
                return value
            log.warning(
                "ignoring non-positive SEEKR_SESSION_MAX_AGE=%r; using %ds",
                raw, _DEFAULT_SESSION_MAX_AGE,
            )
    return _DEFAULT_SESSION_MAX_AGE


_SESSION_MAX_AGE = _session_max_age()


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
WantScope = Literal["all", "popular", "none"]
# ListenBrainz sitewide-stats time windows and fresh-releases orderings —
# derived from the source module's tuples so the API's accepted values can't
# drift from what the client accepts (a test pins the equality).
ListenBrainzRange = Literal[*SITEWIDE_RANGES]
ListenBrainzFreshSort = Literal[*FRESH_SORTS]
ArtistSource = Literal["discogs", "musicbrainz", "deezer"]
CrossRefColumn = Literal["mb_id", "discogs_id", "deezer_id"]
# Mirrors artistresolve.ORIGINS. Spelled as a Literal rather than validated in
# the handler so a bad value is a 422 at the boundary, and so /docs lists the
# three words a client may send.
CrossRefOrigin = Literal["supplied", "name", "overlap"]


class ReferenceReleaseModel(BaseModel):
    """One release attributable to the artist by something other than a name
    search. Every field optional: a door supplies what it has.

    Mirrors `referenceset.normalize`'s output. The `seekr` CLI builds the same
    shape by hand -- it ships standalone and cannot import this module -- and
    tests/test_reference_set_contract.py is what keeps the two in step.
    """
    title: Optional[str] = None
    year: Optional[int] = None
    # Which namespace issued the ids and the catalogue-number spelling. A
    # catno is only a key inside its own source (spec 13.28), so A5 must not
    # fan one string at all three sources.
    source: Optional[str] = None
    artist_id: Optional[str] = None
    release_id: Optional[str] = None
    release_group_id: Optional[str] = None
    isrc: Optional[str] = None
    barcode: Optional[str] = None
    catalognum: Optional[str] = None
    label: Optional[str] = None
    track_titles: Optional[list[str]] = None
    track_durations: Optional[list[int]] = None
    #: Every MB artist this release's own credit names, `artist_id` first.
    #: A5 reads its LENGTH, not its members: two or more means the credit is
    #: about the release, not about the row (P0.6).
    credited_artist_ids: Optional[list[str]] = None


class ReferenceSetModel(BaseModel):
    """The evidence one artist arrives with (spec section 5.2)."""
    version: int = referenceset.SCHEMA_VERSION
    origin: str = "files"
    releases: list[ReferenceReleaseModel] = []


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

    `want` marks albums Wanted after the add: 'all' wants the whole
    unowned discography; 'popular' wants only the albums containing the
    artist's `popular_top_n` most-streamed tracks (Last.fm, Deezer
    fallback; `popular_top_n=None` uses SEEKR_POPULAR_TRACKS_DEFAULT).
    Defaults to 'none' — this endpoint never wanted anything before, and
    it is the door every external caller comes through.

    `origins` says where each supplied cross-ref id came from, per column
    (see artistresolve.ORIGINS). Omitting it means 'supplied' — the caller
    was genuinely given these ids. A client that resolved one from a NAME
    must say `'name'`, because a name search returns the most popular
    namesake and that is a guess: the collection scan's Discogs name-search
    fallback is exactly such a caller (it calls `add_and_sync_artist`
    directly, but it passes the same `origins`). Recording it is what lets
    the merge preview tell an operator which id not to keep.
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
    want: WantScope = "none"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    origins: Optional[dict[CrossRefColumn, CrossRefOrigin]] = None
    # The evidence this artist arrives with (spec A3/D12). Optional so an
    # older CLI keeps working; threaded through add_and_sync_artist but not
    # consulted by anything until A5's identityproof.
    reference_set: Optional[ReferenceSetModel] = None
    # C70. Drop the row again when the initial sync completes cleanly and
    # finds no releases at all, instead of keeping a shell with nothing to
    # want and nothing to own. Defaults False and must stay that way: sync's
    # recorded rule is that "found nothing" only means "wrong artist" when
    # something GUESSED the identity. The `seekr` scan resolves folder names
    # in bulk and is such a guesser (17 of the 64 rows its 2026-08-05 run
    # created are shells); the Add page was handed an artist a human picked,
    # and refusing that is a separate decision.
    drop_if_empty: bool = False
    # Opt-in, for a caller whose `mb_id` came from a FEED rather than a
    # person: run the server importers' namesake check
    # (sync.supplied_mbid_namesake_check) before adding. A feed maps names to
    # MBIDs itself and, for a shared name, picks an obscure namesake often
    # enough to have minted 48 wrong-artist rows in one importer run. When
    # the library already holds a same-named artist and MusicBrainz does not
    # prove the MBID is it, nothing is added and the answer is 200
    # {"status": "namesake_refused", "artist_id": null, "namesake": report};
    # when MusicBrainz proves it IS the held artist, the add lands on that
    # row. MusicBrainz unreachable is a 503. Off by default: the Add page and
    # every other client hand over an MBID a human chose.
    namesake_check: bool = False


class LocalAlbumFile(BaseModel):
    relpath: str
    size: int = 0
    mtime: float = 0.0


class LocalAlbum(BaseModel):
    """One album directory found under a blocked folder."""
    title: str
    year: Optional[int] = None
    path: Optional[str] = None
    release_type: str = "Album"
    genres: list[str] = []
    files: list[LocalAlbumFile] = []


class LocalArtistRequest(BaseModel):
    """A blocked folder and everything the scan read out of it."""
    name: str
    albums: list[LocalAlbum] = []


class MonitorModeRequest(BaseModel):
    monitor_mode: MonitorMode


# A seed a caller actually supplied: whitespace-stripped, and empty only if
# they sent nothing meaningful. Declaring it on the field rather than checking
# `if not tag.strip()` in the handler buys three things — the constraint shows
# up in the OpenAPI schema (so a generated client enforces it too), a blank
# seed is refused with the same 422 shape as every other bad field instead of
# a bespoke 400, and the endpoint receives an already-stripped value so it
# cannot forget to strip one.
SeedName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class LastfmTagImportRequest(BaseModel):
    """Import the top artists of a Last.fm tag (e.g. 'shoegaze').

    Each returned artist is added anchored on its MusicBrainz id and given an
    initial sync. `monitor_mode` defaults to 'all', so every album of every
    imported artist is monitored. `want_scope` picks what lands on the Wanted
    page per artist: 'all' (the default — today's implicit behavior) wants the
    whole unowned discography, 'popular' only the albums containing each
    artist's `popular_top_n` most-streamed tracks, 'none' nothing.
    `resync_existing` re-syncs artists that are already in the library
    (refreshing their discographies) instead of leaving them as-is; off by
    default because it spends rate-limited source calls.
    """
    tag: SeedName
    count: int = Field(25, ge=1, le=MAX_IMPORT_COUNT)
    # A Last.fm tag's ranking has no ceiling -- it paginates, and "rock" is
    # 126,339 artists deep (measured) -- so the only bound on how far down a
    # caller may start is the typo guard the count shares. This field existed
    # on the UI route and both ListenBrainz models but never here, which meant
    # the JSON API could take a prefix of a tag and nothing else.
    offset: int = Field(0, ge=0, le=MAX_IMPORT_COUNT)
    monitor_mode: MonitorMode = "all"
    want_scope: WantScope = "all"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    resync_existing: bool = False


class LastfmSimilarImportRequest(BaseModel):
    """Import the artists Last.fm considers similar to a seed artist.

    Each returned artist is added anchored on its MusicBrainz id and given an
    initial sync. `monitor_mode` defaults to 'all', so every album of every
    imported artist is monitored. `want_scope` picks what lands on the Wanted
    page per artist: 'all' (the default — today's implicit behavior) wants the
    whole unowned discography, 'popular' only the albums containing each
    artist's `popular_top_n` most-streamed tracks, 'none' nothing.
    `resync_existing` re-syncs artists that are already in the library
    (refreshing their discographies) instead of leaving them as-is; off by
    default because it spends rate-limited source calls.
    """
    artist: SeedName
    count: int = Field(25, ge=1, le=MAX_IMPORT_COUNT)
    # Bounded by Last.fm's own depth, not the typo guard: artist.getSimilar
    # serves at most SIMILAR_MAX (250, measured) per seed and ignores `page`,
    # so an offset past that cannot return anything. Over-asking on `count` is
    # harmless -- you get what exists -- but an offset past the last rank is
    # an empty import, so it is refused rather than silently answered with
    # nothing.
    offset: int = Field(0, ge=0, le=SIMILAR_MAX - 1)
    monitor_mode: MonitorMode = "all"
    want_scope: WantScope = "all"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    resync_existing: bool = False
    # Union ListenBrainz's MBID-keyed similarity graph with Last.fm's (the seed
    # name is resolved to an mbid for LB). On by default; set False for a
    # Last.fm-only run.
    include_listenbrainz: bool = True


class ListenBrainzLibraryImportRequest(BaseModel):
    """Grow the library from artists you already own, via ListenBrainz.

    For each owned artist with a MusicBrainz id, ListenBrainz's `per_seed`
    most-similar artists are gathered, pooled, deduped, and any already in the
    library are dropped; the rest are added and initial-synced. `max_seeds`
    caps how many owned artists are used as seeds (name order), bounding the
    number of ListenBrainz calls — set it on a large library, since this is a
    deliberately heavy operation (one LB call per seed). `monitor_mode` /
    `want_scope` / `popular_top_n` / `resync_existing` behave exactly as on the
    similar-artists import.
    """
    per_seed: int = Field(5, ge=1, le=100)
    max_seeds: Optional[int] = Field(None, ge=1, le=100000)
    monitor_mode: MonitorMode = "all"
    want_scope: WantScope = "all"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    resync_existing: bool = False
    # Fill ListenBrainz genre tags onto each added artist's unowned albums
    # (owned albums keep their file-scanned genres). Off by default: it spends
    # an extra LB metadata call per artist.
    fetch_genres: bool = False


class ListenBrainzChartImportRequest(BaseModel):
    """Import the most-scrobbled artists sitewide on ListenBrainz.

    `range` selects the time window (default all-time); `count` artists are
    added, skipping the first `offset` in the ranking (so a caller can reach
    lesser-known artists further down). `monitor_mode` / `want_scope` /
    `popular_top_n` / `resync_existing` behave as on the other artist imports.
    """
    range: ListenBrainzRange = "all_time"
    # `count` is generous on purpose: over-asking is harmless, the chart
    # simply returns everything it has. `offset` is not — ListenBrainz
    # ranks LB_CHART_DEPTH (1000, measured) deep and serves nothing past
    # it, so an offset beyond that yields an empty import rather than a
    # deeper slice. Bounding it here says so instead of returning zero.
    count: int = Field(25, ge=1, le=MAX_IMPORT_COUNT)
    offset: int = Field(0, ge=0, le=LB_CHART_DEPTH - 1)
    monitor_mode: MonitorMode = "all"
    want_scope: WantScope = "all"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    resync_existing: bool = False
    # Fill LB genre tags onto each artist's unowned albums (see the library
    # request above). Off by default.
    fetch_genres: bool = False


class ListenBrainzReleasesChartImportRequest(BaseModel):
    """Import the most-listened *albums* sitewide on ListenBrainz and want
    exactly those charting albums.

    The album counterpart to ``ListenBrainzChartImportRequest`` (which charts
    artists). `range` selects the time window (default all-time); `count`
    albums are imported, skipping the first `offset` in the ranking. Each
    album's artist is added and only that charting album is marked wanted, so
    `want_scope` defaults to 'none' (set it to 'all'/'popular' to *also* want
    the broader discography). `monitor_mode` / `popular_top_n` /
    `resync_existing` behave as on the other imports.
    """
    range: ListenBrainzRange = "all_time"
    # `count` is generous on purpose: over-asking is harmless, the chart
    # simply returns everything it has. `offset` is not — ListenBrainz
    # ranks LB_CHART_DEPTH (1000, measured) deep and serves nothing past
    # it, so an offset beyond that yields an empty import rather than a
    # deeper slice. Bounding it here says so instead of returning zero.
    count: int = Field(25, ge=1, le=MAX_IMPORT_COUNT)
    offset: int = Field(0, ge=0, le=LB_CHART_DEPTH - 1)
    monitor_mode: MonitorMode = "all"
    want_scope: WantScope = "none"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    resync_existing: bool = False
    # Fill LB genre tags onto each artist's unowned albums (see the library
    # request above). Off by default.
    fetch_genres: bool = False


class ListenBrainzFreshImportRequest(BaseModel):
    """Import the artists behind ListenBrainz's fresh releases and want those
    specific new albums.

    `days` sets the window width, `sort` the ordering, and `past`/`future`
    whether already-out / upcoming releases are included. Release-centric:
    `want_scope` defaults to 'none' (only the fresh release-groups are wanted,
    via the artist hook); set it to 'all'/'popular' to *also* want the broader
    discography of each artist. `resync_existing` refreshes discographies of
    artists already in the library.
    """
    days: int = Field(7, ge=1, le=MAX_FRESH_DAYS)
    sort: ListenBrainzFreshSort = "release_date"
    past: bool = True
    future: bool = False
    monitor_mode: MonitorMode = "all"
    want_scope: WantScope = "none"
    popular_top_n: Optional[int] = Field(None, ge=1, le=100)
    resync_existing: bool = False
    # Fill LB genre tags onto each artist's unowned albums (see the library
    # request above). Off by default.
    fetch_genres: bool = False


class SimilarBackfillRequest(BaseModel):
    """Populate/refresh persisted similar-artist edges for one batch of
    artists whose edges are missing or stale.

    `batch` caps how many artists this call processes (the host-side driver
    loops until `remaining` reaches 0). `ttl_days` overrides
    SEEKR_SIMILAR_TTL_DAYS for what counts as stale — omit to use the setting,
    0 forces a re-fetch of everything. `after_id` is the resume cursor: only
    artists with a larger id are considered, and the response's `last_id` is
    what the driver feeds back here so consecutive batches always advance.
    """
    batch: int = Field(200, ge=1, le=5000)
    ttl_days: Optional[int] = Field(None, ge=0, le=3650)
    after_id: int = Field(0, ge=0)


class ListenBrainzGenreBackfillRequest(BaseModel):
    """Backfill ListenBrainz genre tags across the library.

    Fills genres onto unowned albums that have a release-group mbid and no
    genres yet. `limit` caps how many albums are considered this run (the pass
    is idempotent/resumable — re-run to continue). `overwrite_owned` also
    rewrites owned albums' genres with ListenBrainz's (only when LB has genres
    for the album), replacing the genres read from your files.
    """
    limit: Optional[int] = Field(None, ge=1)
    overwrite_owned: bool = False


class AlbumGenresRequest(BaseModel):
    """Replace an album's genre set. `genres` are the raw genre strings read
    from the album's file tags by the collection scan; the server normalizes
    and dedups them."""
    genres: list[str]


class AlbumGenresBulkItem(BaseModel):
    """One album's genre rewrite within a bulk request."""
    album_id: int
    genres: list[str]


class AlbumGenresBulkRequest(BaseModel):
    """Replace the genre sets of many albums in one write transaction.
    Same semantics per item as POST /albums/{id}/genres; the importers
    batch their per-album pushes through this to amortize the per-commit
    WAL fsync (and the HTTP round trip) across the batch."""
    items: list[AlbumGenresBulkItem]


class AlbumOwnRequest(BaseModel):
    """Optional body for POST /albums/{id}/own. `path` is the album's
    directory relative to the music root, POSIX separators (e.g.
    'Pink Floyd/Animals (1977)'), as matched by the collection scan. Old
    clients POST with no body; that stays valid.

    `mb_release_group_id` backfills the column the scan's id tier matches on,
    for a row that had none and could only be bound by resolving the link
    through MusicBrainz. Writing it back turns that one-off lookup into a
    permanent binding (see db.set_album_release_group_id for when it's
    refused)."""
    path: Optional[str] = None
    mb_release_group_id: Optional[str] = None


class AlbumOwnBulkItem(BaseModel):
    """One album in a bulk own request. `path` and `mb_release_group_id` are
    optional and validated the same way as the single endpoint's body."""
    album_id: int
    path: Optional[str] = None
    mb_release_group_id: Optional[str] = None


class AlbumOwnBulkRequest(BaseModel):
    """Mark many albums owned in one write transaction. Same per-item
    semantics as POST /albums/{id}/own; the scan batches its per-album owns
    through this to amortize the per-commit WAL fsync (and the HTTP round
    trip) across the batch."""
    items: list[AlbumOwnBulkItem]


class AlbumFileItem(BaseModel):
    """One file within an album directory. `relpath` is POSIX and relative to
    the album dir itself (e.g. '01 track.flac' or 'CD1/02.flac'), so it's
    independent of the album's music-root path; `size` is bytes and `mtime` a
    unix timestamp (both captured by the scanner's walk)."""
    relpath: str
    size: int = Field(ge=0)
    mtime: float


class AlbumFilesRequest(BaseModel):
    """Replace one album's file manifest (POST /albums/{id}/files)."""
    files: list[AlbumFileItem]


class AlbumFilesBulkItem(BaseModel):
    """One album's manifest rewrite within a bulk request."""
    album_id: int
    files: list[AlbumFileItem]


class AlbumFilesBulkRequest(BaseModel):
    """Replace the file manifests of many albums in one write transaction.
    The collection scan walks each owned album and batches its per-album
    manifest pushes through this so a remote collection
    backend can serve listings and size previews from the DB without touching
    the collection host."""
    items: list[AlbumFilesBulkItem]


class UserCreateRequest(BaseModel):
    """Create an account. `role` is one of webauth.ROLES (admin/user/downloader);
    `password` must be at least MIN_PASSWORD_LEN characters; `name` is the
    required display name (webauth.valid_name)."""
    username: str
    password: str
    role: str
    name: str
    # A temporary password must be replaced at first sign-in. Default True:
    # a password someone else chose shouldn't stay the account's password.
    temporary: bool = True
    # Optional; used for password-reset links. Blank is the same as None.
    email: str | None = None


class UserPasswordRequest(BaseModel):
    password: str
    temporary: bool = True


class UserRoleRequest(BaseModel):
    role: str


class UserNameRequest(BaseModel):
    name: str


class UserEmailRequest(BaseModel):
    """Set or clear an account's email. Blank or null clears it."""
    email: str | None = None


class UserDisabledRequest(BaseModel):
    disabled: bool


_PATH_BAD_RE = re.compile(r"[\x00-\x1f\\]")


def _validate_album_path(path: str) -> str:
    """Validate a scan-reported album path before it's persisted. This is
    the real traversal defense — the download endpoints re-check containment
    under the music root, but nothing hostile should reach the DB at all."""
    path = path.strip()
    if (
        not path
        or path.startswith("/")
        or _PATH_BAD_RE.search(path)
        or re.match(r"^[A-Za-z]:", path)
        or ".." in path.split("/")
    ):
        raise HTTPException(422, "invalid album path")
    return path.rstrip("/")


def _validate_release_group_id(rg_id: str) -> str:
    """Validate a scan-reported MusicBrainz release-group id before it's
    persisted. The scan derives these from file tags and an upstream lookup —
    both outside our control — and the column is a matching key, so a malformed
    value would silently poison the id tier for that album rather than fail
    loudly here."""
    rg_id = rg_id.strip()
    if not sourcelookup.MB_UUID_RE.match(rg_id):
        raise HTTPException(422, "invalid MusicBrainz release group id")
    return rg_id.lower()


def _validate_album_files(
    files: list[AlbumFileItem],
) -> list[tuple[str, int, float]]:
    """Validate a scan-reported file manifest before it's persisted. Same
    traversal defense as _validate_album_path applied to each dir-relative
    file path — nothing hostile should reach the manifest the serving layer
    later resolves and streams."""
    out: list[tuple[str, int, float]] = []
    for f in files:
        rel = f.relpath.strip()
        if not pathsafe.is_safe_rel(rel) or re.match(r"^[A-Za-z]:", rel):
            raise HTTPException(422, "invalid file relpath")
        out.append((rel, f.size, f.mtime))
    return out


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

    # Fail closed before doing any work if the API would be left open on what
    # might be a public deployment (see _assert_api_protected for the fix).
    _assert_api_protected()

    global sources
    db.init()
    _seed_admin_from_env(db)
    # Query-planner statistics: without them an `artist_id = ? AND owned = ?`
    # query scans every album with that `owned` (14 s on the production
    # snapshot). The stored ones are adopted; they are gathered only when
    # missing -- a full ANALYZE is minutes on a cold cache (see
    # Database.ensure_planner_stats). Non-fatal: a failure leaves the old
    # plans, slow but correct, and the planner-stats loop retries it.
    try:
        _t0 = time.monotonic()
        _missing = db.ensure_planner_stats()
        if _missing:
            log.info("planner statistics gathered in %.1fs (missing: %s)",
                     time.monotonic() - _t0, ", ".join(_missing))
        else:
            log.info("planner statistics adopted in %.1fs",
                     time.monotonic() - _t0)
    except Exception:
        log.exception("planner statistics refresh failed")
    # Prune download-activity rows past the retention window. IP/User-Agent are
    # PII, so this bounds how long they're kept; done at startup (cheap, once)
    # rather than on a timer. Non-fatal — a failure just leaves old rows.
    # Also close out rows a crash left in 'started' — this process is the only
    # writer (single worker), so nothing can still be streaming at startup.
    try:
        _stale = db.abort_stale_download_logs()
        if _stale:
            log.info("closed %d stale in-flight download-log row(s)", _stale)
        _days = settings_catalog.resolve_typed(db, "SEEKR_DOWNLOAD_LOG_RETENTION_DAYS")
        _pruned = db.prune_download_log(_days if _days is not None else 0)
        if _pruned:
            log.info("pruned %d download-log row(s) past retention", _pruned)
    except Exception:
        log.exception("download-log retention prune failed")
    # UI-edited settings (stored in the DB) override the environment for
    # every non-sensitive key when the registry is built. The boot snapshot
    # records what the restart-required keys resolved to at THIS startup, so
    # the settings page can flag edits that are waiting for a restart.
    overrides = settings_catalog.resolve_overrides(db)
    sources = build_sources_from_env(overrides)
    app.state.sources = sources  # read by the web UI routes (web.py)
    app.state.boot_config = settings_catalog.boot_snapshot(db)

    # Pin the collection backend (local vs remote) for the process lifetime from
    # the boot snapshot, so no request straddles two backends and a mode edit
    # waits for a restart (SEEKR_COLLECTION_MODE is restart_required).
    storage.configure(app.state.boot_config.get("SEEKR_COLLECTION_MODE"))

    # Warm the lazy first-read work (artist_genres rebuild + the library's
    # genre/stats caches) off the request path: the rebuild is pending at
    # every startup by design, and without this the first /ui hit after a
    # restart pays it inline. A failure here is non-fatal — the first
    # request just falls back to doing the work lazily, as before.
    def _warm_db_caches() -> None:
        try:
            db.warm_caches()
        except Exception:
            log.exception("startup cache warm failed; first request will retry")

    threading.Thread(target=_warm_db_caches, name="db-cache-warm", daemon=True).start()

    # Expire leases whose download stack went quiet, so its albums become
    # claimable by another one. The albums stay WANTED -- the reaper never
    # hears from the worker, so it cannot know an album was unobtainable, only
    # that a stack went silent (fleet design D5).
    _claim_reaper_stop.clear()
    threading.Thread(target=_claim_reaper_loop, name="claim-reaper",
                     daemon=True).start()

    # Tell somebody when a stack stops taking work. The panel already shows it;
    # this is what reaches an operator who is NOT looking at the panel, which is
    # the only state in which it matters (design 11, phase 5).
    _fleet_alert_stop.clear()
    threading.Thread(target=_fleet_alert_loop, name="fleet-alert",
                     daemon=True).start()

    # Fill missing track durations for wanted albums, in place, a batch at a
    # time -- what the downloader's duration gate compares against.
    _duration_backfill_stop.clear()
    _duration_backfill_wake.clear()
    if _hint_just_wanted not in db._wanted_listeners:
        db.add_wanted_listener(_hint_just_wanted)
    threading.Thread(target=_duration_backfill_loop, args=(sources,),
                     name="duration-backfill", daemon=True).start()

    # Re-gather planner statistics when the library outgrows the ones taken
    # above -- a restart early in an import would otherwise plan for an almost
    # empty library until the next restart.
    _planner_stats_stop.clear()
    threading.Thread(target=_planner_stats_loop, name="planner-stats",
                     daemon=True).start()
    try:
        yield
    finally:
        _claim_reaper_stop.set()
        _fleet_alert_stop.set()
        _duration_backfill_stop.set()
        _duration_backfill_wake.set()
        _planner_stats_stop.set()
        sources.close()


app = FastAPI(
    title="seekr",
    version="2.0.0",
    lifespan=lifespan,
    # Interactive docs/schema enumerate the whole API; off unless explicitly
    # enabled (SEEKR_ENABLE_DOCS=1) so a public deploy doesn't advertise it.
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)


@app.exception_handler(OverflowError)
async def _number_out_of_range(request, exc):
    """An id past SQLite's 64-bit INTEGER (/ui/artists/99999999999999999999)
    is a Python int that fails at the bind with OverflowError -- in every
    route that looks an id up. It is a malformed request, not a server
    fault: 400, not 500. Logged, because an OverflowError from the server's
    own arithmetic (int(inf), a datetime past year 9999) lands here too, and
    a 400 with no trace would hide it."""
    # %r: the path is the client's, decoded, and a %0A in it would
    # otherwise write a forged line into the log.
    log.warning("400 for OverflowError on %s %r: %s", request.method,
                request.url.path, exc)
    return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                        content={"detail": "Number out of range"})


def _is_htmx_partial(request) -> bool:
    """An htmx request that swaps a FRAGMENT, not a boosted navigation.
    hx-boost sends HX-Request and HX-Boosted; a partial sends HX-Request
    alone. A redirect is right for a navigation and wrong for a partial:
    htmx follows it and pastes whatever it lands on into the fragment."""
    return (request.headers.get("HX-Request") == "true"
            and request.headers.get("HX-Boosted") != "true")


def _to_sign_in(request) -> Response:
    """Send a request that has no (or no longer a) session to /login.

    A navigation gets the 303. An htmx partial gets a 401 with HX-Redirect,
    which htmx turns into a real navigation: a 303 there made htmx paste
    the sign-in page into the fragment -- a polling fragment on every
    poll."""
    if _is_htmx_partial(request):
        return Response(status_code=status.HTTP_401_UNAUTHORIZED,
                        headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


@app.middleware("http")
async def _auth_middleware(request, call_next):
    """Gate every request via webauth.auth_outcome.

    A middleware (rather than per-route dependencies) lets /health and
    /static stay open regardless of how many routes we add. Browser
    navigations needing a UI session are redirected to /login; API
    callers without a valid key get a 403; everything authorised, public,
    or open (no key configured) passes through.
    """
    path = request.url.path
    public = is_public_listener(request)
    # Public listener: a session whose role may not sign in from the internet
    # is dropped before anything else looks at it (so /login can't bounce it
    # back to /ui either), and the request carries on as anonymous. Checked
    # again below once the DB has the current role.
    if (public and request.session.get("authed")
            and request.session.get("role") not in PUBLIC_LISTENER_ROLES):
        request.session.clear()
    outcome = auth_outcome(
        path,
        authed=bool(request.session.get("authed")),
        api_key=SEEKR_API_KEY,
        provided_key=request.headers.get("X-API-Key", ""),
        public_listener=public,
    )
    if outcome == "login":
        return _to_sign_in(request)
    if outcome == "deny":
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Invalid or missing API key"},
        )
    # Live-session revalidation: the cookie names the account, but the DB
    # decides what it may still do. Re-reading the row on every request (a
    # SQLite point lookup) makes deleting a user, changing their role, or
    # resetting their password take effect on their next request instead of
    # at cookie expiry (~14 days). Revoked outright: a missing row, a disabled
    # account, a stale password fingerprint (webauth.hash_fingerprint, written
    # at login), and legacy sessions from before accounts existed (authed but
    # no user_id) — there is no valid row to keep those alive, so they must not
    # keep their old full access. Public paths skip the lookup; they need no
    # auth anyway.
    if request.session.get("authed") and not is_public(path):
        user_id = request.session.get("user_id")
        # get_user is a synchronous SQLite point read; run it on the threadpool
        # so a slow disk / WAL checkpoint blocks only this request rather than
        # stalling the whole event loop (this middleware runs on every request).
        user = (
            await run_in_threadpool(db.get_user, user_id)
            if user_id is not None else None
        )
        if (
            user is None
            or user["disabled"]
            or request.session.get("pwfp")
            != hash_fingerprint(user["password_hash"])
            # Promoted out of a public-listener role since this session was
            # minted: it may keep going on the tailnet, not on the internet.
            or (public and user["role"] not in PUBLIC_LISTENER_ROLES)
        ):
            request.session.clear()
            if _is_htmx_partial(request) or (
                    request.method == "GET" and is_ui_path(path)):
                return _to_sign_in(request)
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Session revoked"},
            )
        # Handed to the route (web._session_user) so the account pages don't
        # read the same row a second time.
        request.state.session_user = user
        if request.session.get("role") != user["role"]:
            request.session["role"] = user["role"]
        # Keep the cached display name fresh too: the row is already loaded,
        # so an admin renaming any account (or a rename from another device)
        # shows up in that session's header on its next request rather than at
        # cookie expiry. Mirrors the role refresh above.
        if request.session.get("name") != user["name"]:
            request.session["name"] = user["name"]
        # Forced password change: an account holding a temporary password
        # (admin-created or admin-reset) reaches only the set-password page,
        # sign-out and the public paths until it picks its own. Read off the
        # live row, not a session flag, so it can't go stale either way. Every
        # role, admins included, and ahead of the role gate. API-key callers
        # with no session never get here.
        if (user["must_change_password"]
                and not must_change_allows(request.method, path)):
            # A partial must not get a 303: htmx would paste the page into
            # the fragment, and a polling fragment would loop on it.
            if _is_htmx_partial(request):
                return Response(status_code=status.HTTP_401_UNAUTHORIZED,
                                headers={"HX-Redirect": MUST_CHANGE_PATH})
            if request.method == "GET" and is_ui_path(path):
                return RedirectResponse(MUST_CHANGE_PATH,
                                        status_code=status.HTTP_303_SEE_OTHER)
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Password change required"},
            )
    # Role gate: a restricted session (downloader/user) may reach only its
    # allowlisted surface (webauth.can_access). This is the real security
    # boundary — templates merely hide what's denied here. Admins and key-only
    # API callers (no session role) are unrestricted. Browser navigations to a
    # forbidden page bounce back to the Library; HTMX/POST and everything else
    # get a hard 403.
    role = request.session.get("role")
    if role and role != ROLE_ADMIN and not can_access(role, request.method, path):
        if role not in ROLES:
            # A role this build doesn't recognise (renamed or removed by a
            # later migration) maps to no surface at all; bouncing it to /ui
            # would just be denied again. Log the session out instead.
            request.session.clear()
            if request.method == "GET" and is_ui_path(path):
                return RedirectResponse(
                    "/login", status_code=status.HTTP_303_SEE_OTHER
                )
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Session revoked"},
            )
        # A navigation (plain, or boosted -- hx-boost sends HX-Request AND
        # HX-Boosted) bounces to the Library. An htmx PARTIAL must not:
        # htmx follows the redirect and swaps a whole Library page into the
        # fragment's target, and a load-triggered fragment in that page fires
        # again -- a downloader's Library looped on the status strip ~11
        # times a second, which CrowdSec's crawl scenario would ban at the
        # edge. A partial gets the hard 403 below: htmx swaps nothing and
        # base.html shows its error toast, one request, once.
        if (request.method == "GET" and is_ui_path(path) and path != "/ui"
                and not _is_htmx_partial(request)):
            return RedirectResponse("/ui", status_code=status.HTTP_303_SEE_OTHER)
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Forbidden"},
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
    max_age=_SESSION_MAX_AGE,
)

# Server-rendered UI (HTMX + Jinja2): /ui, /login, /logout + /static.
# The JSON API paths are untouched; the UI never collides with them.
app.state.db = db
# SEEKR_PUBLIC_PORT: the second listener the internet-facing proxy forwards to
# (bound by serve.py). Requests accepted on it get only PUBLIC_LISTENER_ROLES
# sessions -- no API key, no open API. None = no public listener. A malformed
# value raises here, so a typo refuses to boot rather than quietly exposing
# the full surface on a port the operator meant to restrict.
app.state.public_port = public_port_from_env()
app.state.full_sync_lock = _full_sync_lock  # read by the web UI sync page
# Outcome of the most recent full sync, regardless of which entry point
# (POST /sync or the web UI) started it. Replaced wholesale (never mutated)
# so readers always see a consistent snapshot; rendered by the UI sync page.
app.state.full_sync_state = {"summary": None, "error": None, "params": None}
# Short-lived download plans: a download-confirmation preview walks the album
# dir(s) once and stashes the resolved file list here under a token, so the
# user's confirmed download reuses it instead of walking again. Keyed by token;
# bounded by TTL + a cap in web.py. A single process-wide dict (one uvicorn
# worker); every read-modify-write goes through _download_plans_lock in web.py
# because sync route handlers run concurrently in Starlette's threadpool.
app.state.download_plans = {}
class _ImmutableStaticFiles(StaticFiles):
    """StaticFiles with a far-future Cache-Control. Safe because every
    /static URL is content-addressed: templates reference assets through
    static_url() (?v=<content hash>) and the font files carry their upstream
    version in the filename — a changed file is always a new URL. Without
    this, browsers revalidate app.css/htmx.min.js (conditional GET → 304)
    on every navigation. The header rides on 304s too so clients that
    cached a response from before this header stop revalidating."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app.mount(
    "/static",
    _ImmutableStaticFiles(directory=str(Path(__file__).parent / "static")),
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
        db.ping()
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


def _query_str(value) -> Optional[str]:
    """A query parameter's value, or None when it was not really supplied.

    Keeps an endpoint directly callable in unit tests. FastAPI fills a
    `Query(...)` default in only when it routes the request; calling the
    function by hand leaves the FieldInfo sentinel sitting in the parameter,
    and that object is TRUTHY -- so a plain `if value:` treats "not supplied"
    as supplied, and a filter or selector built from it silently matches
    nothing. Every route reading an optional string query param should pass it
    through here rather than repeating the isinstance check.
    """
    return value if isinstance(value, str) else None


def _parse_genre_ids(genres: Optional[str]) -> Optional[list[int]]:
    """Parse a comma-separated `genres` query param into a list of genre ids.

    Non-integer tokens are ignored rather than rejected so a stray value
    can't 422 the whole listing. Returns None when nothing usable is given
    (so db.get_artists applies no genre filter)."""
    genres = _query_str(genres)
    if not genres:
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
    slim: bool = Query(
        False,
        description="Return only identity + cross-reference columns "
        "(id, name, discogs_id, mb_id, deezer_id) and skip genre hydration. "
        "The shape the scan/import CLIs need to build their dedup tables, "
        "without dragging multi-KB bios across the wire. Old servers ignore "
        "this param and return the full rows (a superset), so the CLIs can "
        "send it unconditionally.",
    ),
):
    if slim:
        return [
            _clean_artist(a)
            for a in db.get_artists(
                q=q, genre_ids=_parse_genre_ids(genres),
                cross_ref=True, with_genres=False,
            )
        ]
    return [_clean_artist(a) for a in db.get_artists(q=q, genre_ids=_parse_genre_ids(genres))]


@app.get("/genres")
def list_genres():
    """Genres in use (with per-genre artist counts), for building a filter."""
    return db.get_all_genres()


@app.get("/artist-blocks")
def list_artist_blocks():
    """The operator's blocklist (m032), for external callers.

    The scan no longer comes through here: it runs in-process and reads the
    table once per run (`collectionscan.blocklist_snapshot`). This endpoint
    stays for anything outside the server that needs to know which folder
    names are buckets rather than artists.

    Returned as raw rows rather than a pre-folded set: a caller that folds
    with `matching.normalize_title` gets the same keys, and shipping the
    display names lets its log say which entry refused a folder.
    """
    return db.artist_blocks()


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

    # Idempotency: a cross-reference hit returns a clean 409 carrying the
    # existing id (the collection importer relies on this to reuse the row).
    # add_and_sync_artist does the dedup/resolve/add/initial-sync; here we
    # translate its "exists" result into the API's 409 contract. Note it
    # reports "exists" both for a cross-ref match AND for a re-add by the exact
    # (source, source_artist_id) with no cross-refs — both mean "already known".
    source_artist_id = body.source_artist_id
    mb_id, discogs_id, deezer_id = body.mb_id, body.discogs_id, body.deezer_id
    if body.namesake_check and mb_id:
        blocked_keys, blocked_mb_ids = db.blocked_artist_keys()
        blocked = (normalize_title(body.name or "") in blocked_keys
                   or mb_id.strip().lower() in blocked_mb_ids)
        # A blocked name is add_and_sync_artist's to hold as a placeholder;
        # a namesake report would pre-empt that.
        if not blocked:
            try:
                clash = supplied_mbid_namesake_check(
                    sources, db, body.name, mb_id)
            except SourceUnavailable:
                raise HTTPException(
                    503, "MusicBrainz is unavailable, so the namesake check "
                         "could not run. Nothing was added; retry later.")
            if clash and "refuse" in clash:
                # Returned before _apply_want_scope: there is no row to want
                # albums on. 200 like `empty` -- nothing failed, the check
                # did what the caller asked -- and only a caller that opted
                # in can see this shape.
                return {
                    "status": "namesake_refused",
                    "artist_id": None,
                    "albums_synced": 0,
                    "tracks_fetched": 0,
                    "namesake": clash["refuse"],
                }
            if clash and "reuse" in clash:
                # MusicBrainz proved this MBID is the artist already held.
                # These ids are the ones add_and_sync_artist's own dedup finds
                # that row by, so the add becomes the usual 409 onto it.
                reuse = clash["reuse"]
                if body.source == "musicbrainz" and source_artist_id == mb_id:
                    source_artist_id = reuse["mb_id"]
                mb_id = reuse["mb_id"]
                discogs_id = reuse.get("discogs_id", discogs_id)
                deezer_id = reuse.get("deezer_id", deezer_id)
    try:
        result = add_and_sync_artist(
            sources, db,
            source=body.source,
            source_artist_id=source_artist_id,
            name=body.name,
            profile=body.profile,
            thumb=body.thumb,
            discogs_id=discogs_id,
            mb_id=mb_id,
            deezer_id=deezer_id,
            monitor_mode=body.monitor_mode,
            origins=dict(body.origins) if body.origins else None,
            # exclude_none keeps the payload the shape referenceset.normalize
            # produces: a key present-but-null is not the same as absent, and
            # A5 reads presence.
            reference_set=(body.reference_set.model_dump(exclude_none=True)
                           if body.reference_set else None),
            drop_if_empty=body.drop_if_empty,
        )
    except HTTPException:
        raise
    except Exception:
        # Keep the detail in the server log; don't echo the raw exception
        # (it can carry proxy URLs / paths / upstream internals) to clients.
        log.exception("add + initial sync failed for %s", body.name)
        raise HTTPException(500, "Initial sync failed — check the server logs.")

    if result["status"] == "anchor_refused":
        # A5, R1 door two: the reference set PROVED an artist id other than
        # the one this add declared, so the row would have carried another
        # artist's discography. 422 rather than 409 — nothing conflicts, the
        # request itself is contradicted by its own evidence — and it must
        # not fall through to _apply_want_scope, which dereferences
        # artist_id and would raise on the None A5 returns.
        raise HTTPException(422, {
            "detail": "The supplied artist id is contradicted by the "
                      "reference set supplied with it.",
            "artist_id": None,
        })

    if result["status"] == "empty":
        # C70. `drop_if_empty` fired: the sync completed cleanly, found no
        # releases at all, and the row has been removed again. 200 rather than
        # 4xx — nothing failed and nothing conflicts, the server did exactly
        # what was asked — but `artist_id` is None on purpose. sync returns the
        # id the row briefly held for logging only, and handing it to a client
        # invites a write against a deleted row.
        #
        # Returned BEFORE _apply_want_scope, which dereferences artist_id and
        # would want albums on that deleted row. Only a caller that opted in
        # can see this shape, so no existing client can be broken by it.
        log.info("not adding %s: its sources returned no releases at all",
                 body.name)
        return {
            "status": "empty",
            "artist_id": None,
            "albums_synced": 0,
            "tracks_fetched": 0,
        }

    if result["status"] == "blocked":
        # The name is on the operator's blocklist, so the artist is held as a
        # local placeholder instead of resolved and synced. 200, not 4xx: the
        # artist IS now held, and the caller gets its id. Returned before
        # _apply_want_scope — there is nothing under it to want.
        return {
            "status": "blocked",
            "artist_id": result["artist_id"],
            "albums_synced": 0,
            "tracks_fetched": 0,
        }

    if result["status"] == "exists":
        # A cross-reference hit is a clean 409 (the collection importer reuses
        # the id from it). A bare re-add by the same (source, source_artist_id)
        # with no cross-refs is reported as 200 "exists" instead — the
        # discography is already present and nothing changed.
        if result["existed_by"] == "cross_ref":
            raise HTTPException(409, {
                "detail": "Artist already monitored",
                "artist_id": result["artist_id"],
            })
        result = {
            "status": "exists",
            "artist_id": result["artist_id"],
            "albums_synced": 0,
            "tracks_fetched": 0,
        }
    return _apply_want_scope(result, body)


@app.post("/artists/local")
def add_local_artist_endpoint(body: LocalArtistRequest):
    """Hold a blocked name as a local placeholder carrying the folder's albums.

    The scan calls this for a bucket folder it used to skip outright. One call
    does the whole folder — ensure the row, upsert the albums, store their
    paths, push their manifests and genres — because the alternative is a
    generic "create an album from nothing" primitive, which nothing else in
    the system should have.

    Refused with 409 unless the name really is on the blocklist. The CLI falls
    back to a built-in list when it cannot reach the server, so without this
    gate an offline scan run against a list the operator has since edited
    could mint unresolvable rows for real artists.
    """
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    keys, _ = db.blocked_artist_keys()
    if normalize_title(name) not in keys:
        raise HTTPException(409, f"{name!r} is not on the block list")

    artist_id, created = db.add_local_artist(name)
    rows = db.upsert_local_albums(artist_id, [
        {"title": a.title, "year": a.year, "path": a.path,
         "release_type": a.release_type}
        for a in body.albums
    ])
    # Manifests and genres reuse the bulk writers the scan already drives, so
    # a placeholder album is indistinguishable from any other owned album to
    # the download and audition paths.
    by_title = {r["title"]: r["id"] for r in rows}
    manifests = [
        (by_title[a.title.strip()],
         [(f.relpath, f.size, f.mtime) for f in a.files])
        for a in body.albums
        if a.files and a.title.strip() in by_title
    ]
    if manifests:
        db.set_album_files_bulk(manifests)
    genres = [
        (by_title[a.title.strip()], a.genres)
        for a in body.albums if a.genres and a.title.strip() in by_title
    ]
    if genres:
        db.set_album_genres_bulk(genres)
    log.info("held blocked folder %s as artist %d (%d album(s))",
             name, artist_id, len(rows))
    return {"status": "ok", "artist_id": artist_id, "created": created,
            "albums": rows}


def _apply_want_scope(result: dict, body: ArtistAddRequest) -> dict:
    """Post-add wanting for POST /artists, per `body.want` — mirrors the UI
    add's want step (web.add_artist). Runs on a fresh add ("ok") and on an
    exact re-add ("exists"); the 409 cross-ref branch raises before this. An
    existing artist may never have had tracks fetched, so the want-all path
    fills them first (the popular matcher does its own fetch)."""
    if body.want == "all":
        if db.artist_needs_track_sync(result["artist_id"]):
            try:
                fetch_tracks_only_for_artist(sources, db, result["artist_id"])
            except Exception:
                log.exception(
                    "track fetch failed for artist %s", result["artist_id"],
                )
        db.set_wanted_for_artist(result["artist_id"], True)
        result = {**result, "wanted": "all"}
    elif body.want == "popular":
        stats = want_popular_for_artist(
            sources, db, result["artist_id"], top_n=body.popular_top_n,
        )
        result = {**result, "wanted": "popular", "popular": stats}
    return result


@app.post("/import/lastfm-tag")
def import_lastfm_tag_endpoint(body: LastfmTagImportRequest):
    """Add the top `count` artists of a Last.fm tag.

    `offset` skips that many of the tag's most-popular artists first, so a
    caller can reach lesser-known artists further down a ranking that runs to
    six figures — importing ranks 5000-5024 costs one page fetch, not 5,025
    artists' worth of work.

    Returns a summary of how many artists were added, already existed, lacked a
    MusicBrainz id (skipped), or failed. The work runs synchronously — each
    added artist gets a full initial sync — so a large `count` can take a
    while; keep it modest (the default is 25).

    Validation lives entirely on the request model, so a bad `tag`, `count` or
    `offset` is refused with the same 422 every other endpoint here returns
    rather than a hand-rolled 400 the schema never mentioned.
    """
    return import_lastfm_tag(
        sources, db, body.tag, body.count,
        offset=body.offset,
        monitor_mode=body.monitor_mode,
        want_scope=body.want_scope,
        popular_top_n=body.popular_top_n,
        resync_existing=body.resync_existing,
    )


@app.post("/import/lastfm-similar")
def import_lastfm_similar_endpoint(body: LastfmSimilarImportRequest):
    """Add the top `count` artists Last.fm considers similar to `artist`.

    `offset` skips that many of the most-similar artists first. Last.fm serves
    250 per seed and no more, so this is bounded at 249 — past that there is
    nothing to reach, and the model says so instead of returning an empty
    import.

    Returns a summary of how many artists were added, already existed, lacked a
    MusicBrainz id (skipped), or failed. The work runs synchronously — each
    added artist gets a full initial sync — so a large `count` can take a
    while; keep it modest (the default is 25).

    As with the tag import, all validation is on the request model.
    """
    return import_lastfm_similar(
        sources, db, body.artist, body.count,
        offset=body.offset,
        monitor_mode=body.monitor_mode,
        want_scope=body.want_scope,
        popular_top_n=body.popular_top_n,
        resync_existing=body.resync_existing,
        include_listenbrainz=body.include_listenbrainz,
    )


@app.post("/import/listenbrainz-similar-library")
def import_listenbrainz_library_endpoint(body: ListenBrainzLibraryImportRequest):
    """Grow the library from artists you already own, via ListenBrainz similarity.

    Seeds ListenBrainz with each owned artist's MusicBrainz id, gathers their
    similar artists, drops any already in the library, and adds the rest.
    Returns the import summary plus `seeds_considered` / `seeds_used` /
    `candidates`. Runs synchronously and makes one ListenBrainz call per seed
    — cap it with `max_seeds` on a large library (keep `per_seed` modest too).
    """
    return import_listenbrainz_similar_from_library(
        sources, db,
        per_seed=body.per_seed,
        max_seeds=body.max_seeds,
        monitor_mode=body.monitor_mode,
        want_scope=body.want_scope,
        popular_top_n=body.popular_top_n,
        resync_existing=body.resync_existing,
        fetch_genres=body.fetch_genres,
    )


@app.post("/import/listenbrainz-chart")
def import_listenbrainz_chart_endpoint(body: ListenBrainzChartImportRequest):
    """Add the `count` most-scrobbled artists sitewide on ListenBrainz for the
    given time `range`, skipping the first `offset`.

    Returns the import summary (added / already existing / not found / failed,
    plus the popular-want stats under `want_scope="popular"`). Runs
    synchronously — each added artist gets a full initial sync — so keep
    `count` modest (default 25).
    """
    return import_listenbrainz_chart(
        sources, db, body.count,
        range_=body.range,
        offset=body.offset,
        monitor_mode=body.monitor_mode,
        want_scope=body.want_scope,
        popular_top_n=body.popular_top_n,
        resync_existing=body.resync_existing,
        fetch_genres=body.fetch_genres,
    )


@app.post("/import/listenbrainz-releases-chart")
def import_listenbrainz_releases_chart_endpoint(
    body: ListenBrainzReleasesChartImportRequest,
):
    """Import the `count` most-listened albums sitewide on ListenBrainz for the
    given time `range` (skipping the first `offset`) and want those albums.

    The album counterpart to `/import/listenbrainz-chart`. Returns the import
    summary (added / already existing / not found / failed) plus the feed
    counts: `releases` (charting-album artists), and how many of their
    release-groups were `feed_albums_marked` / `feed_releases_matched` /
    `feed_releases_unmatched`. Runs synchronously — each added artist gets a
    full initial sync — so keep `count` modest (default 25).
    """
    return import_listenbrainz_releases_chart(
        sources, db, body.count,
        range_=body.range,
        offset=body.offset,
        monitor_mode=body.monitor_mode,
        want_scope=body.want_scope,
        popular_top_n=body.popular_top_n,
        resync_existing=body.resync_existing,
        fetch_genres=body.fetch_genres,
    )


@app.post("/import/listenbrainz-fresh")
def import_listenbrainz_fresh_endpoint(body: ListenBrainzFreshImportRequest):
    """Import the artists behind ListenBrainz's fresh releases and mark those
    specific new albums wanted.

    Returns the import summary (added / already existing / not found / failed)
    plus the feed counts: `releases` (feed artists), and how many of their
    release-groups were `feed_albums_marked` / `feed_releases_matched` /
    `feed_releases_unmatched`. Runs synchronously — each added artist gets a
    full initial sync — so keep the window (`days`) modest.
    """
    return import_listenbrainz_fresh(
        sources, db,
        days=body.days,
        sort=body.sort,
        past=body.past,
        future=body.future,
        monitor_mode=body.monitor_mode,
        want_scope=body.want_scope,
        popular_top_n=body.popular_top_n,
        resync_existing=body.resync_existing,
        fetch_genres=body.fetch_genres,
    )


@app.post("/import/similar-backfill")
def similar_backfill_endpoint(body: SimilarBackfillRequest):
    """Populate/refresh persisted similar-artist edges for one batch of stale
    artists, so the Related Artists and Recommendations lists have data.

    Fetches each artist's Last.fm + ListenBrainz similar artists in parallel
    and stores them. Resumable: returns `{processed, stored, remaining,
    last_id}`; call repeatedly (see tools/backfill_similar.py), passing
    each response's `last_id` as the next call's `after_id`, until `remaining`
    is 0 or a batch processes nothing. The on-sync hook keeps edges fresh
    thereafter. Honours SEEKR_BUILD_SIMILAR_GRAPH (a disabled graph does no
    work).
    """
    return backfill_similar_graph(
        sources, db,
        batch=body.batch, ttl_days=body.ttl_days, after_id=body.after_id,
    )


@app.post("/import/listenbrainz-genres")
def import_listenbrainz_genres_endpoint(body: ListenBrainzGenreBackfillRequest):
    """Backfill ListenBrainz genre tags across the library.

    Runs synchronously and returns the summary (albums_considered /
    release_groups / chunks / albums_tagged / owned_overwritten / errors). On a
    large library this is very long — use `limit` to run it in chunks (it is
    idempotent, so re-running continues where it left off). The interactive,
    progress-reporting version is the admin panel on /ui/listenbrainz.
    """
    return enrich_library_genres(
        sources, db, limit=body.limit, overwrite_owned=body.overwrite_owned,
    )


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
    except Exception:
        # Detail stays in the log; the client gets a generic message so the
        # raw exception (proxy URLs, paths, upstream internals) isn't leaked.
        log.exception("sync failed for %s", artist_id)
        raise HTTPException(500, "Sync failed — check the server logs.")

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
    if artist["blocked"]:
        # db.set_wanted_for_artist would ignore this anyway; refusing here as
        # well means the caller is told, rather than reading "ok" off a write
        # that did nothing.
        raise HTTPException(
            409, "This artist is blocked; nothing under it can be wanted.")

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
# Source-direct artist and release lookup
#
# These endpoints proxy a source's GET-by-ID call. They were built for the
# host-side `seekr` CLI, which lived on the far side of the API; the CLI is
# gone and the in-process scan now calls the SAME functions directly, through
# `sourcelookup`. The endpoints stay for external callers, and they are
# deliberately thin — every one of them delegates, because the work they do
# (MBID validation, Deezer's HTTP-200 error envelope, the url-rels parsing
# behind the bridge) is exactly the work a second caller would otherwise copy.
#
# The status codes are the contract:
#   400  the id is not well-formed for its namespace — nothing was asked.
#   404  the source answered and holds no such record. A negative SIGNAL: the
#        importer probes one numeric id against both Discogs and Deezer to
#        discover which space owns it, so a miss on the wrong one is normal.
#   502  the lookup did not complete. Never conflated with 404 — that is the
#        difference between "this id is dead" and "retry in a minute", and a
#        caller may drop an artist on the strength of it.
# ---------------------------------------------------------------------------


def _source_lookup(lookup, *args, what: str):
    """Run one `sourcelookup` call and map its outcome onto HTTP.

    One place, because the mapping is the same six times and getting it wrong
    is silent: an outage reported as 404 reads to the caller as evidence about
    the id.
    """
    try:
        return lookup(sources, *args)
    except sourcelookup.InvalidSourceId as exc:
        raise HTTPException(400, str(exc))
    except SourceUnavailable as exc:
        log.warning("%s lookup failed for %s: %s", what, args, exc)
        raise HTTPException(502, f"{what} lookup failed")
    except Exception:
        log.exception("%s lookup failed for %s", what, args)
        raise HTTPException(502, f"{what} lookup failed")


def _found(body, what: str):
    """The body, or a 404 when the source answered and holds no such record."""
    if body is None:
        raise HTTPException(404, f"{what} not found on source")
    return body


@app.get("/sources/discogs/artists/{discogs_id}")
def lookup_discogs_artist(discogs_id: int):
    return _found(
        _source_lookup(sourcelookup.discogs_artist, discogs_id,
                       what="Discogs"),
        "Artist")


@app.get("/sources/musicbrainz/artists/{mb_id}")
def lookup_musicbrainz_artist(mb_id: str):
    return _found(
        _source_lookup(sourcelookup.musicbrainz_artist, mb_id,
                       what="MusicBrainz"),
        "Artist")


@app.get("/sources/deezer/artists/{deezer_id}")
def lookup_deezer_artist(deezer_id: int):
    return _found(
        _source_lookup(sourcelookup.deezer_artist, deezer_id,
                       what="Deezer"),
        "Artist")


# Album-level ids read from file tags, translated into the canonical ids seekr
# stores on the albums table:
#   - MB release  UUID    -> mb_release_group_id
#   - Discogs release int -> discogs_master_id  (null for standalone releases)
#   - Deezer album int    -> deezer_album_id    (identity; only used so the
#                                                importer can disambiguate a
#                                                numeric tag by title match)


@app.get("/sources/musicbrainz/releases/{release_id}")
def lookup_musicbrainz_release(release_id: str):
    return _found(
        _source_lookup(sourcelookup.musicbrainz_release, release_id,
                       what="MusicBrainz release"),
        "Release")


@app.get("/sources/musicbrainz/release-groups/{release_group_id}")
def lookup_musicbrainz_release_group(release_group_id: str):
    # No links is a valid answer ("this release group can't be bridged"), not a
    # missing release group — sourcelookup returns the triple with three nulls
    # and only a genuine miss becomes None here.
    return _found(
        _source_lookup(sourcelookup.musicbrainz_release_group_xref,
                       release_group_id, what="MusicBrainz release group"),
        "Release group")


@app.get("/sources/discogs/releases/{release_id}")
def lookup_discogs_release(release_id: int):
    # master_id comes back null on a standalone release. Seekr stores masters,
    # so that is "nothing to match against" rather than a miss, and the caller
    # needs to see the difference.
    return _found(
        _source_lookup(sourcelookup.discogs_release, release_id,
                       what="Discogs release"),
        "Release")


@app.get("/sources/deezer/albums/{album_id}")
def lookup_deezer_album(album_id: int):
    return _found(
        _source_lookup(sourcelookup.deezer_album, album_id,
                       what="Deezer album"),
        "Album")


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


@app.get("/albums/by-source-id")
def albums_by_source_id(
    mb_release_group_id: Optional[str] = None,
    discogs_master_id: Optional[int] = None,
    discogs_release_id: Optional[int] = None,
    deezer_album_id: Optional[int] = None,
):
    """Find albums by source id across the whole library, unbound by artist.

    The scan's own tiers can only compare against the discography of the
    artist a folder bound to. A release credited to several artists is filed
    under whichever one the sync saw it as — routinely not the one the folder
    names — so a collaboration or multi-composer compilation reads back as
    "not in discography" while the files' tags carry an exact id for it.

    Criteria are OR-ed. Every row carrying the id is returned (the same
    release is often duplicated across contributor rows and the caller wants
    to own it on each), capped so a pathological id cannot stream the table.
    """
    if mb_release_group_id is not None and not sourcelookup.MB_UUID_RE.match(
            mb_release_group_id):
        # beets writes the Discogs master id — or the literal "0" — into its
        # MusicBrainz-named release-group field, so junk arrives here often.
        raise HTTPException(422, "Invalid MusicBrainz release group id")
    if (mb_release_group_id is None and discogs_master_id is None
            and discogs_release_id is None and deezer_album_id is None):
        raise HTTPException(422, "Supply at least one source id")
    return db.find_albums_by_source_id(
        mb_release_group_id=mb_release_group_id,
        discogs_master_id=discogs_master_id,
        discogs_release_id=discogs_release_id,
        deezer_album_id=deezer_album_id,
    )


@app.post("/albums/own")
def mark_owned_bulk(body: AlbumOwnBulkRequest):
    """Bulk form of POST /albums/{id}/own: one write transaction for the whole
    batch. Paths are validated per item; an invalid path 422s the request (the
    scan only ever sends paths it derived from the music root). Unknown album
    ids are skipped and reported back rather than failing the batch — the scan
    tolerates per-album own failures and shouldn't lose the rest of a batch to
    one stale id."""
    items = [
        (item.album_id,
         _validate_album_path(item.path) if item.path else None)
        for item in body.items
    ]
    missing = db.set_owned_bulk(items)
    # Release-group backfills are applied after the own writes and one row at a
    # time: each is independently refusable (already set, or claimed by a
    # sibling), so folding them into the bulk own's single statement would
    # either lose that check or make one refusal abort the batch.
    for item in body.items:
        if item.mb_release_group_id and item.album_id not in missing:
            db.set_album_release_group_id(
                item.album_id, _validate_release_group_id(item.mb_release_group_id))
    return {
        "status": "ok",
        "updated": len(items) - len(missing),
        "missing": missing,
    }


@app.post("/albums/{album_id}/own")
def mark_owned(album_id: int, body: Optional[AlbumOwnRequest] = None):
    album = db.get_album(album_id)
    if not album:
        raise HTTPException(404, "Album not found")
    path = _validate_album_path(body.path) if body and body.path else None
    rg_id = (_validate_release_group_id(body.mb_release_group_id)
             if body and body.mb_release_group_id else None)
    # Applied on both branches: an already-owned album whose row still has no
    # release-group id is exactly the row that will fail to bind on the NEXT
    # scan, so skipping the backfill here would leave it paying the bridge
    # lookup forever.
    if rg_id:
        db.set_album_release_group_id(album_id, rg_id)
    if album["owned"]:
        # The scan's already-owned branch re-POSTs only to report a new or
        # backfilled location; keep the status old clients expect.
        if path and path != album["path"]:
            db.set_album_path(album_id, path)
        return {"status": "already_owned"}
    db.set_owned(album_id, True, path=path)
    return {"status": "ok"}


@app.post("/albums/genres")
def set_album_genres_bulk(body: AlbumGenresBulkRequest):
    """Bulk form of POST /albums/{id}/genres: one write transaction for the
    whole batch. Unknown album ids are skipped and reported back rather than
    failing the batch — the scan importers tolerate per-album genre failures
    and shouldn't lose the rest of a batch to one stale id."""
    missing = db.set_album_genres_bulk(
        [(item.album_id, item.genres) for item in body.items]
    )
    return {
        "status": "ok",
        "updated": len(body.items) - len(missing),
        "missing": missing,
    }


@app.post("/albums/files")
def set_album_files_bulk(body: AlbumFilesBulkRequest):
    """Bulk replace album file manifests: one write transaction for the whole
    batch. Relpaths are validated per file; an invalid one 422s the request
    (the scan only ever sends dir-relative paths it walked). Unknown album ids
    are skipped and reported back rather than failing the batch — the scan
    tolerates per-album failures and shouldn't lose the rest to one stale id."""
    items = [
        (item.album_id, _validate_album_files(item.files))
        for item in body.items
    ]
    missing = db.set_album_files_bulk(items)
    return {
        "status": "ok",
        "updated": len(items) - len(missing),
        "missing": missing,
    }


@app.post("/albums/{album_id}/files")
def set_album_files(album_id: int, body: AlbumFilesRequest):
    """Replace one album's file manifest — the per-album fallback for a scan
    hitting a server without the bulk endpoint."""
    if not db.get_album(album_id):
        raise HTTPException(404, "Album not found")
    db.set_album_files_bulk([(album_id, _validate_album_files(body.files))])
    return {"status": "ok", "album_id": album_id}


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
    # Follows a dedupe merge. A downloader holds an album id for the whole
    # download and calls this once the import finishes; if a merge collapsed that
    # row in the meantime the id is gone, and a bare 404 leaves the SURVIVOR
    # wanted — so it is offered again, downloaded again, and discarded as a
    # duplicate on arrival, every cycle. The album the caller imported IS the
    # survivor (a merge means they are the same release), so un-wanting it is
    # exactly what was asked. An id that never existed still 404s.
    resolved = db.resolve_album_id(album_id)
    if resolved is None:
        raise HTTPException(404, "Album not found")
    if resolved != album_id:
        log.info(
            "Album %s was merged into %s; un-wanting the survivor.", album_id, resolved)
    db.set_album_wanted(resolved, False)
    return {"status": "ok", "album_id": resolved}


@app.post("/albums/{album_id}/tracks")
def fetch_album_tracks(album_id: int):
    album = db.get_album(album_id)
    if not album:
        raise HTTPException(404, "Album not found")
    if db.is_artist_blocked(album["artist_id"]):
        # A blocked artist is never fetched from any source. Not an error: the
        # caller asked for tracks and there are none to be had.
        return {"status": "blocked", "album_id": album_id}
    if album.get("tracks_synced_at"):
        return {"status": "already_synced", "album_id": album_id}

    tracks = fetch_tracks_for_single_album(sources, db, album_id)
    if not tracks:
        return {"status": "no_tracks_found", "album_id": album_id}

    db.save_tracks(
        album_id,
        [x.as_row() for x in tracks],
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
# Claims (fleet phase 1)
#
# A download stack takes work by LEASING albums rather than by reading the whole
# wanted list: with more than one stack running, an unclaimed list means every
# stack downloads every album.
#
# The lease is a concurrency guard and nothing more. `wanted` stays the queue
# and DELETE /albums/{id}/wanted stays its only exit, for success and failure
# alike, so none of this ever writes `albums`. GET /wanted deliberately still
# returns claimed albums -- it is the operator's and the UI's view of the queue,
# and filtering it would silently break every other reader.
# ---------------------------------------------------------------------------

CLAIM_TTL_SECONDS = 600


class ClaimRequest(BaseModel):
    """A worker asking for work.

    `limit` is the worker's free admission-window slots -- it asks for exactly
    what it can start now, which is what keeps dispatch work-conserving without
    anyone declaring which stack is faster.

    `worker` must be non-empty: an unnamed worker would share one identity with
    every other unnamed worker, so its claims could be renewed and released by a
    different stack.
    """
    worker: str = Field(min_length=1, max_length=128)
    limit: int = Field(ge=1, le=500)
    # Albums the worker will not work right now (refused this cycle). Neither
    # offered nor leased, so the fleet can have them. Optional: older workers
    # never send it. Bounded like every other list this API takes.
    exclude: list[int] = Field(default_factory=list, max_length=5000)


class ClaimIdsRequest(BaseModel):
    worker: str = Field(min_length=1, max_length=128)
    album_ids: list[int] = Field(default_factory=list, max_length=2000)


def _resolved_claim_ids(album_ids: list[int]) -> list[int]:
    """Follow dedupe merges, the way DELETE /albums/{id}/wanted already does.

    A worker holds an album id for the whole download. If a merge collapses that
    row mid-flight, the id it renews with is gone -- and an unresolved id reads
    as "you no longer hold this", fencing the worker off work it is doing
    correctly. resolve_album_id returns None for an id that never existed, which
    is left as-is: it stays unheld, which is the right answer.
    """
    out = []
    for album_id in album_ids:
        resolved = db.resolve_album_id(album_id)
        out.append(album_id if resolved is None else resolved)
    return out


@app.post("/wanted/claim")
def claim_wanted(req: ClaimRequest):
    # Stamped on every claim path, not just this one: a worker holding a
    # long-running album claims once and then only renews, so stamping on
    # claim alone would show a busy stack as last seen hours ago -- and
    # worker-down alerting would fire on a healthy worker. Registers the row
    # if this stack is new, but NEVER writes base_url: identity here is
    # asserted, not authenticated (design D6).
    db.touch_worker(req.worker)
    albums = db.claim_wanted_albums(
        req.worker, req.limit, ttl_seconds=CLAIM_TTL_SECONDS,
        exclude=req.exclude)
    return {"albums": [_clean_album(a) for a in albums],
            "ttl_seconds": CLAIM_TTL_SECONDS}


class ResumeClaimRequest(BaseModel):
    """A worker asking for particular albums back, having already downloaded them.

    Bounded like every other list this API takes: a resume is a staging tree's
    worth of albums, not a queue's.
    """
    worker: str = Field(min_length=1, max_length=128)
    album_ids: list[int] = Field(min_length=1, max_length=500)


@app.post("/wanted/claim/resume")
def resume_wanted_claims(req: ResumeClaimRequest):
    """Re-lease albums this worker already downloaded, and say which it got.

    A stack that restarts finishes the albums in its own staging tree, but a
    clean stop released those leases -- so by the time it imports, another stack
    may hold them. The import is the irreversible act (design 5.4), so it asks
    for the lease back rather than assuming it, and skips any album it cannot
    have. An album that is no longer wanted is refused too, and that refusal is
    the point: it means another stack already delivered it.

    Returns the GRANTED albums, in the same hydrated shape /wanted/claim
    returns -- this payload reaches the same matcher, which indexes
    album["media"]. Ids not granted are simply absent.
    """
    db.touch_worker(req.worker)
    albums = db.claim_specific_albums(
        req.worker, _resolved_claim_ids(req.album_ids),
        ttl_seconds=CLAIM_TTL_SECONDS)
    return {"albums": [_clean_album(a) for a in albums],
            "ttl_seconds": CLAIM_TTL_SECONDS}


class AdoptClaimRequest(BaseModel):
    """A restarted worker's resumed set. Empty is allowed: "I resume nothing"."""
    worker: str = Field(min_length=1, max_length=128)
    album_ids: list[int] = Field(default_factory=list, max_length=500)


@app.post("/wanted/claim/adopt")
def adopt_wanted_claims(req: AdoptClaimRequest):
    """A restarted worker's first claim call: resume these, release the rest.

    The resume above, plus dropping every OTHER claim this worker holds. A clean
    stop keeps the leases of the albums the next start will resume, but some of
    those never resume (reconcile drops them, or the journal was deleted), and a
    crash keeps everything. Nothing renews those leases, and the ordinary claim
    skips albums held by anyone -- the holder included -- so without this they
    are unclaimable fleet-wide until the TTL. Same response shape as resume.
    """
    db.touch_worker(req.worker)
    albums = db.claim_specific_albums(
        req.worker, _resolved_claim_ids(req.album_ids),
        ttl_seconds=CLAIM_TTL_SECONDS, release_others=True)
    return {"albums": [_clean_album(a) for a in albums],
            "ttl_seconds": CLAIM_TTL_SECONDS}


@app.post("/wanted/claim/renew")
def renew_wanted_claims(req: ClaimIdsRequest):
    db.touch_worker(req.worker)
    # `lost` is how a worker discovers it has been fenced, and acting on it is
    # what stops a partitioned stack downloading an album already reassigned.
    # Never swallow it.
    lost = db.renew_claims(
        req.worker, _resolved_claim_ids(req.album_ids),
        ttl_seconds=CLAIM_TTL_SECONDS)
    return {"lost": lost}


@app.post("/wanted/claim/release")
def release_wanted_claims(req: ClaimIdsRequest):
    db.touch_worker(req.worker)
    return {"released": db.release_claims(
        req.worker, _resolved_claim_ids(req.album_ids))}


CLAIM_REAP_INTERVAL_SECONDS = 60
_claim_reaper_stop = threading.Event()


def _reap_claims_once() -> int:
    """One reaper pass. Never raises.

    A background thread that dies takes the reaper with it for the life of the
    process, and every claim then becomes permanent -- the fleet quietly stops
    being able to reassign anything, with nothing in the log saying so. Failing
    loudly per pass and continuing is strictly better than a thread that stops
    existing.
    """
    try:
        n = db.expire_claims()
    except Exception:
        log.exception("claim reaper pass failed")
        return 0
    if n:
        log.info("Expired %d stale album claim(s)", n)
    return n


def _claim_reaper_loop() -> None:
    # Event.wait doubles as the sleep and the shutdown signal, so a stopping
    # process does not wait out a full interval before exiting.
    while not _claim_reaper_stop.wait(CLAIM_REAP_INTERVAL_SECONDS):
        _reap_claims_once()


# Five minutes: frequent enough that a stack down for the 30-minute threshold is
# announced promptly, rare enough that a sweep costs nothing. It MUST stay well
# under fleet.STALE_WORKER_SECONDS -- a sweep slower than the threshold lets a
# stack be silent for two thresholds before anyone hears.
FLEET_ALERT_INTERVAL_SECONDS = 300
_fleet_alert_stop = threading.Event()


def _fleet_alert_once() -> int:
    """One alert sweep. Never raises.

    Same rule as _reap_claims_once, for the same reason: a background thread
    that dies takes the feature with it for the life of the process, and here
    that means the fleet silently loses the one signal that says a stack has
    stopped working -- which is precisely what this exists to report.
    """
    try:
        sent = fleet.alert_sweep(db, settings_catalog)
    except Exception:
        log.exception("fleet alert sweep failed")
        return 0
    for alert in sent:
        log.info("fleet alert (%s): %s", alert["kind"], alert["message"])
    return len(sent)


def _fleet_alert_loop() -> None:
    # Event.wait doubles as the sleep and the shutdown signal, so a stopping
    # process does not wait out a full interval before exiting.
    while not _fleet_alert_stop.wait(FLEET_ALERT_INTERVAL_SECONDS):
        _fleet_alert_once()


# Track-duration backfill for wanted albums (sync.backfill_wanted_durations,
# m043). Albums synced before m029 have no durations and are never re-synced,
# so without this the downloader's duration gate has nothing to compare for
# almost every album it is asked to fetch. 20 albums per 5 minutes is at most
# ~60 source calls per pass, well inside the per-IP Discogs budget a full sync
# also draws on, and walks a wanted list of thousands in a few days. The
# backlog is read in queue order (db.albums_needing_durations).
#
# Albums that have JUST been queued go first: db.add_wanted_listener hands
# their ids to _hint_just_wanted, which wakes the loop at once. A pass then
# takes up to one batch of them (sync.fill_just_wanted) instead of the
# backlog, and while hints remain the next pass comes after
# DURATION_HINT_GAP_SECONDS rather than the full interval -- a "want all" of
# a big artist drains at ~80 albums a minute, not 20 per 5 minutes, without
# letting a burst take the Discogs budget a running sync needs.
DURATION_BACKFILL_INTERVAL_SECONDS = 300
DURATION_BACKFILL_BATCH = 20
DURATION_HINT_GAP_SECONDS = 15
# Most just-wanted albums held at once. An importer's "want all" can flip tens
# of thousands of albums in one go; hinting every one would run the fill at
# ~240 source calls a minute for hours, for albums that land at the BACK of
# the queue and will not be downloaded for days. Past the cap the OLDEST hints
# are dropped -- an album wanted by hand during a big import is still served
# next -- and every dropped album is still reached by the queue-ordered
# backlog in its turn. 500 is ~6 minutes of hinted passes.
DURATION_HINT_PENDING_MAX = 500
_duration_backfill_stop = threading.Event()
# Set by a hint or by stop: the loop's sleep. Separate from the stop event so
# a hint cannot be mistaken for shutdown.
_duration_backfill_wake = threading.Event()
# Just-wanted album ids, oldest hint first (a dict as an ordered set).
_duration_hints: dict[int, None] = {}
_duration_hints_lock = threading.Lock()


def _hint_just_wanted(album_ids: list[int]) -> None:
    """db wanted-listener: queue the ids and wake the backfill. Runs on the
    wanting request's thread, so it only records and signals. Holds at most
    DURATION_HINT_PENDING_MAX, keeping the newest."""
    dropped = 0
    with _duration_hints_lock:
        for album_id in album_ids:
            # Re-inserting moves a repeated id to the newest end.
            _duration_hints.pop(album_id, None)
            _duration_hints[album_id] = None
        while len(_duration_hints) > DURATION_HINT_PENDING_MAX:
            del _duration_hints[next(iter(_duration_hints))]
            dropped += 1
    if dropped:
        log.info("duration fill: %d older just-wanted album(s) left to the "
                 "queue-ordered backlog", dropped)
    _duration_backfill_wake.set()


def _take_hints(limit: int) -> list[int]:
    with _duration_hints_lock:
        taken = list(itertools.islice(_duration_hints, limit))
        for album_id in taken:
            del _duration_hints[album_id]
    return taken


def _duration_backfill_once(sources_registry) -> int:
    """One backfill pass. Never raises (same rule as _reap_claims_once).
    Returns the number of track durations filled."""
    try:
        _albums, filled = backfill_wanted_durations(
            sources_registry, db, DURATION_BACKFILL_BATCH)
    except Exception:
        log.exception("duration backfill pass failed")
        return 0
    return filled


def _duration_fill_hinted_once(sources_registry, album_ids: list[int]) -> int:
    """One pass over just-wanted albums. Never raises, like the backlog
    pass. Returns the number of tracks filled."""
    try:
        _albums, filled = fill_just_wanted(sources_registry, db, album_ids)
    except Exception:
        log.exception("just-wanted duration fill failed")
        return 0
    return filled


def _duration_backfill_loop(sources_registry) -> None:
    # The backlog keeps its own clock, so a steady trickle of hints -- each
    # one a wake -- cannot postpone the backlog pass for ever.
    last_backlog = time.monotonic()
    timeout = DURATION_BACKFILL_INTERVAL_SECONDS
    while True:
        _duration_backfill_wake.wait(timeout)
        if _duration_backfill_stop.is_set():
            return
        _duration_backfill_wake.clear()
        hinted = _take_hints(DURATION_BACKFILL_BATCH)
        if hinted:
            _duration_fill_hinted_once(sources_registry, hinted)
        if time.monotonic() - last_backlog >= DURATION_BACKFILL_INTERVAL_SECONDS:
            _duration_backfill_once(sources_registry)
            last_backlog = time.monotonic()
        with _duration_hints_lock:
            more = bool(_duration_hints)
        until_backlog = max(0.0, DURATION_BACKFILL_INTERVAL_SECONDS
                            - (time.monotonic() - last_backlog))
        timeout = (min(DURATION_HINT_GAP_SECONDS, until_backlog) if more
                   else until_backlog)


# Planner statistics that have fallen behind the library
# (Database.planner_stats_outgrown). A check is a few index seeks; a refresh,
# which happens only when a table has doubled, holds the write lock ~1 s on
# the production snapshot. A minute keeps an import from outrunning its
# statistics for long.
PLANNER_STATS_CHECK_INTERVAL_SECONDS = 60
_planner_stats_stop = threading.Event()


def _planner_stats_once() -> list[str]:
    """One check, refreshing if a table outgrew its statistics. Never raises
    (same rule as _reap_claims_once). Returns the tables that set it off."""
    try:
        t0 = time.monotonic()
        grown = db.refresh_planner_stats_if_outgrown()
    except Exception:
        log.exception("planner statistics check failed")
        return []
    if grown:
        log.info("planner statistics refreshed in %.1fs: %s outgrew them",
                 time.monotonic() - t0, ", ".join(grown))
    return grown


def _planner_stats_loop() -> None:
    while not _planner_stats_stop.wait(PLANNER_STATS_CHECK_INTERVAL_SECONDS):
        _planner_stats_once()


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
    fill_durations: bool = Query(
        False,
        description=(
            "Also fill missing track durations, in place, for the synced "
            "artists' albums in the `tracks` scope that already have a "
            "tracklist. A sync otherwise fetches tracks only for albums with "
            "none, so existing tracklists never gain durations. Borrowed only "
            "from a source tracklist that lines up; never replaces one. Albums "
            "checked in the last 30 days are skipped."
        ),
    ),
    durations_only: bool = Query(
        False,
        description=(
            "Fill missing track durations and do NOTHING else: no "
            "discography listing, track fetch, artwork or synced_at stamp. "
            "Reuses the albums and tracklists a previous sync stored, so it "
            "is far faster than a sync with fill_durations. Implies "
            "fill_durations and ignores skip_synced_within (the 30-day "
            "per-album check is what makes a re-run cheap)."
        ),
    ),
):
    # Validate and normalise inputs BEFORE taking the lock, so a bad
    # request never has to release it on the error path.
    #
    # Resolve effective worker count: explicit ?workers= wins, else fall
    # back to the settings/env-driven default (resolved at call time so a
    # UI edit of MAX_WORKERS applies without a restart). Both inputs are
    # already bounded ([1,64] via the Query validator above, and via
    # _clamp_workers inside default_parallel_artists), so no additional
    # clamp is needed here.
    effective_workers = (
        workers if workers is not None else default_parallel_artists(db)
    )

    # Tolerate the obvious wildcard syntaxes the user might type.
    clean_prefix: Optional[str] = None
    if prefix:
        clean_prefix = prefix.rstrip("*%").strip() or None

    skip_within = None
    if skip_synced_within and not durations_only:
        try:
            skip_within = parse_duration(skip_synced_within)
        except ValueError as exc:
            raise HTTPException(400, f"Invalid skip_synced_within: {exc}")
    if durations_only:
        fill_durations = True

    if not _full_sync_lock.acquire(blocking=False):
        return {"status": "sync_already_running"}

    # Echoed back by the UI's sync panel alongside the outcome, so a result
    # of "3 artists" is explainable ("oh — prefix B, skip 7d").
    run_params = {
        "skip": skip_synced_within if skip_within else None,
        "prefix": clean_prefix,
        "tracks": tracks,
        "fill_durations": fill_durations,
        "durations_only": durations_only,
    }

    def _run():
        t0 = time.monotonic()
        try:
            reports = sync_all_artists(
                sources, db,
                max_workers=effective_workers,
                name_prefix=clean_prefix,
                skip_synced_within=skip_within,
                track_scope=tracks,
                fill_durations=fill_durations,
                durations_only=durations_only,
            )
            app.state.full_sync_state = {
                "summary": summarize_sync_reports(
                    reports, time.monotonic() - t0,
                ),
                "error": None,
                "params": run_params,
            }
        except Exception:
            log.exception("full sync failed")
            app.state.full_sync_state = {
                "summary": None,
                "error": "Full sync failed — check the server logs.",
                "params": run_params,
            }
        finally:
            _full_sync_lock.release()

    background_tasks.add_task(_run)
    return {
        "status": "sync_started",
        "workers": effective_workers,
        "prefix": clean_prefix,
        "skip_synced_within": str(skip_within) if skip_within else None,
        "tracks": tracks,
        "fill_durations": fill_durations,
        "durations_only": durations_only,
    }


@app.get("/sync/status")
def sync_status():
    """Whether a full sync is currently running. Cheap; the UI polls it."""
    return {"running": _full_sync_lock.locked()}


@app.post("/artists/backfill-discogs")
def backfill_discogs(
    background_tasks: BackgroundTasks,
    prefix: Optional[str] = Query(
        None,
        description=(
            "Optional case-insensitive name prefix. Back-fill only artists "
            "whose names start with this string. Trailing wildcards (e.g. "
            "'B*') are tolerated and stripped."
        ),
        examples=["B", "The "],
    ),
):
    """Resolve a Discogs id for every artist that lacks one (background).

    Artists anchored on MusicBrainz/Deezer before add-time Discogs resolution
    existed carry discogs_id=NULL and so show no Discogs link. This walks them
    once, resolving each by name. It's rate-limited Discogs work, so it runs in
    the background and reports progress to the server log; re-running is safe
    (already-filled rows are skipped)."""
    clean_prefix: Optional[str] = None
    if prefix:
        clean_prefix = prefix.rstrip("*%").strip() or None

    if not _discogs_backfill_lock.acquire(blocking=False):
        return {"status": "backfill_already_running"}

    def _run():
        try:
            summary = backfill_discogs_ids(sources, db, name_prefix=clean_prefix)
            log.info("discogs back-fill finished: %s", summary)
        except Exception:
            log.exception("discogs back-fill failed")
        finally:
            _discogs_backfill_lock.release()

    background_tasks.add_task(_run)
    return {"status": "backfill_started", "prefix": clean_prefix}


# ---------------------------------------------------------------------------
# Users (account + permission-group management)
#
# The JSON counterpart of the admin-only /ui/users page, so the CLI can
# manage accounts over the API. These are gated by SEEKR_API_KEY like the
# rest of the JSON API; there's no per-request "current user" here (the key
# is the identity), so the only lockout guard that applies is "can't remove
# the last admin" — that's enough to keep an admin account in existence.
# ---------------------------------------------------------------------------


def _clean_user(u: dict) -> dict:
    """A user row safe to return over the API — never expose the hash."""
    return {
        "id": u["id"],
        "username": u["username"],
        "name": u["name"],
        "role": u["role"],
        "disabled": bool(u["disabled"]),
        "created_at": u["created_at"],
        "email": u.get("email"),
        "must_change_password": bool(u.get("must_change_password")),
        "temp_password_set_at": u.get("temp_password_set_at"),
    }


@app.get("/users")
def list_users():
    return [_clean_user(u) for u in db.list_users()]


@app.post("/users", status_code=status.HTTP_201_CREATED)
def create_user(body: UserCreateRequest):
    username = body.username.strip()
    name = body.name.strip()
    if not username:
        raise HTTPException(400, "username is required")
    if not valid_username(username):
        raise HTTPException(400, USERNAME_RULE)
    if not valid_name(name):
        raise HTTPException(400, NAME_RULE)
    if body.role not in ROLES:
        raise HTTPException(400, f"role must be one of {sorted(ROLES)}")
    if len(body.password) < MIN_PASSWORD_LEN:
        raise HTTPException(
            400, f"password must be at least {MIN_PASSWORD_LEN} characters"
        )
    email = normalize_email(body.email)
    if email is not None and not valid_email(email):
        raise HTTPException(400, "email is not a valid address")
    # No look-before-insert: the UNIQUE COLLATE NOCASE constraint is the
    # arbiter, so two concurrent creates can't slip past a pre-check.
    try:
        user_id = db.create_user(
            username, hash_password(body.password), body.role, name,
            email=email, temporary=body.temporary,
        )
    except sqlite3.IntegrityError:
        # Either UNIQUE can trip: the username or the (case-insensitive) email.
        if email is not None and db.get_user_by_username(username) is None:
            raise HTTPException(409, "that email is already used by another account")
        raise HTTPException(409, f"user '{username}' already exists")
    return _clean_user(db.get_user(user_id))


@app.put("/users/{user_id}/password")
def set_user_password(user_id: int, body: UserPasswordRequest,
                      request: Request):
    target = db.get_user(user_id)
    if target is None:
        raise HTTPException(404, "User not found")
    if len(body.password) < MIN_PASSWORD_LEN:
        raise HTTPException(
            400, f"password must be at least {MIN_PASSWORD_LEN} characters"
        )
    new_hash = hash_password(body.password)
    if user_id == request.session.get("user_id"):
        # A signed-in session setting its own password, as the UI's own-row
        # rule: you chose it, so it isn't temporary, and this session's
        # fingerprint is refreshed so it stays signed in.
        db.update_user_password(user_id, new_hash, temporary=False)
        _after_password_change(request, target, new_hash)
    else:
        db.update_user_password(user_id, new_hash, temporary=body.temporary)
    return {"status": "ok", "id": user_id}


@app.put("/users/{user_id}/role")
def set_user_role(user_id: int, body: UserRoleRequest):
    user = db.get_user(user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    if body.role not in ROLES:
        raise HTTPException(400, f"role must be one of {sorted(ROLES)}")
    # Never demote the last admin who can still sign in — it would leave no one
    # able to administer. db enforces it inside the write, atomically.
    try:
        db.update_user_role(user_id, body.role)
    except LastAdminError:
        raise HTTPException(409, "cannot change the role of the only admin")
    return {"status": "ok", "id": user_id, "role": body.role}


@app.put("/users/{user_id}/name")
def set_user_name(user_id: int, body: UserNameRequest):
    if db.get_user(user_id) is None:
        raise HTTPException(404, "User not found")
    name = body.name.strip()
    if not valid_name(name):
        raise HTTPException(400, NAME_RULE)
    db.update_user_name(user_id, name)
    return {"status": "ok", "id": user_id, "name": name}


@app.put("/users/{user_id}/email")
def set_user_email(user_id: int, body: UserEmailRequest):
    user = db.get_user(user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    email = normalize_email(body.email)
    if email is not None and not valid_email(email):
        raise HTTPException(400, "email is not a valid address")
    try:
        db.update_user_email(user_id, email)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "that email is already used by another account")
    _notify_email_change(db, user, email)
    return {"status": "ok", "id": user_id, "email": email}


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    user = db.get_user(user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    try:
        db.delete_user(user_id)
    except LastAdminError:
        raise HTTPException(409, "cannot delete the only admin")
    return {"status": "ok", "username": user["username"]}


@app.put("/users/{user_id}/disabled")
def set_user_disabled(user_id: int, body: UserDisabledRequest):
    user = db.get_user(user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    # Never suspend the last admin who can still sign in — it would leave no one
    # able to administer. db enforces it inside the write, atomically.
    try:
        db.set_user_disabled(user_id, body.disabled)
    except LastAdminError:
        raise HTTPException(409, "cannot disable the only admin")
    return {"status": "ok", "id": user_id, "disabled": body.disabled}


# ---------------------------------------------------------------------------
# Downloader (Soularr) control proxy
#
# seekr is the control plane for a Soularr downloader on the tailnet. These
# routes proxy Soularr's WebUI control API (status read-through + run/pause/
# resume) using SOULARR_URL / SOULARR_API_KEY resolved from settings. They're
# short blocking HTTP calls — no BackgroundTasks/locks — and admin-only: the
# /downloader prefix is in webauth's protected-API list (so the keyless open
# API never reaches it) and absent from the downloader/user role allowlists
# (so only an admin session or a valid X-API-Key passes). The status read is
# never allowed to 5xx the polling UI; command failures map to a 502 with an
# admin-facing reason. See downloader.py for the response shaping.
# ---------------------------------------------------------------------------


class WorkerUpsertRequest(BaseModel):
    """Operator-set connection details for a download stack.

    All optional: a PUT that names only `enabled` must not blank a base_url set
    earlier, which is why db.upsert_worker treats None as "leave unchanged".
    """
    base_url: Optional[str] = Field(default=None, max_length=2048)
    api_key: Optional[str] = Field(default=None, max_length=512)
    enabled: Optional[bool] = None


class OverflowDeclaration(BaseModel):
    """A stack's storage box (its [Offload] section). Overflow offload spec §4.
    No secrets: PN connects with its OWN key."""
    host: str = Field(max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = Field(max_length=64)
    path: str = Field(max_length=1024)
    host_key: str = Field(max_length=512)


class WorkerCheckinRequest(BaseModel):
    """A stack registering itself. Design D7.

    Every field is REQUIRED, unlike WorkerUpsertRequest's all-optional shape.
    A check-in is a stack stating everything about itself at once; there is no
    partial check-in, and None-means-unchanged here would let a stack blank its
    own host_key by omission and leave PN unable to pin it.
    """
    instance_id: str = Field(max_length=128)
    base_url: str = Field(max_length=2048)
    api_key: str = Field(max_length=512)
    host_key: str = Field(max_length=512)
    # OPTIONAL, unlike every field above, because a stack with no storage box
    # is the normal case. None still MEANS something -- "no overflow" -- and
    # clears a stored one, so this stays a statement of everything at once.
    overflow: Optional[OverflowDeclaration] = None
    # [Offload] mode. PN does not gather from a stack in mode = rclone. OPTIONAL
    # for an older Soularr, which sends none and is stored as 'pn'.
    offload_mode: Optional[Literal["pn", "rclone"]] = None


class WorkerCheckoutRequest(BaseModel):
    """A stack announcing its departure. Design D13."""
    instance_id: str = Field(max_length=128)


def _clean_worker(row: dict) -> dict:
    """Registry row minus its secret and minus its discriminator.

    api_key is KIND_SECRET in the settings catalogue and does not become
    readable just because it now lives in a table. `has_api_key` gives the UI
    what it actually needs -- whether one is set.

    instance_id IS WITHHELD FOR THE SAME REASON, though it is not a secret and
    must never be documented as one (m039). It is D9's DISCRIMINATOR: a
    check-in naming a row held by a different instance_id is refused, and that
    refusal is the only thing stopping one stack moving another's base_url and
    api_key. Every stack on the fleet holds the same SEEKR_API_KEY and can call
    this endpoint, so returning the discriminator here handed the answer to
    precisely the party the check exists to stop -- read the id, present it,
    and the collision rule waves you through. D6 already accepts a great deal
    about a compromised node; D9 was supposed to be the part that still held.

    `has_instance_id` keeps what a caller can legitimately need: whether the
    row is ADOPTABLE (a blank id, from an operator PUT or touch_worker) or
    already claimed by a running stack.
    """
    out = {k: v for k, v in row.items()
           if k not in ("api_key", "instance_id")}
    out["has_api_key"] = bool((row.get("api_key") or "").strip())
    out["has_instance_id"] = bool((row.get("instance_id") or "").strip())
    return out


@app.get("/downloader/workers")
def list_download_workers():
    """Every registered stack, including ones with no base_url yet — a worker
    that started claiming before an operator registered it is exactly what an
    operator needs to see."""
    return {"workers": [_clean_worker(r) for r in db.list_workers()]}


@app.put("/downloader/workers/{name}")
def upsert_download_worker(name: str, body: WorkerUpsertRequest):
    """Register or reconfigure a stack. OPERATOR-only, by design D6: worker
    identity is asserted rather than authenticated, so a worker able to set its
    own base_url could point seekr's control plane at a host of its choosing.
    Nothing on the claim path reaches this."""
    worker = name.strip()
    if not worker:
        raise HTTPException(422, "worker name must not be blank")
    db.upsert_worker(worker, base_url=body.base_url,
                     api_key=body.api_key, enabled=body.enabled)
    return {"status": "ok", "name": worker}


@app.post("/downloader/workers/{name}/checkin")
def checkin_download_worker(name: str, body: WorkerCheckinRequest):
    """A stack registering itself. Design D7/D9/D10.

    DISTINCT FROM THE OPERATOR PUT so the relaxed trust sits in one visible
    place and the PUT keeps its contract -- including its deliberately
    UNBOUNDED base_url, which this path does not have.

    Every 4xx body names the fix, because it is the only operator surface
    there is: a refused stack exits (D8), so it is invisible on the panel by
    definition and the operator may well be looking there.
    """
    worker = name.strip()
    if not worker:
        raise HTTPException(422, "worker name must not be blank")

    instance_id = (body.instance_id or "").strip()
    if not instance_id:
        # '' is the ADOPTABLE sentinel in the stored column, so a stack
        # presenting it would adopt any row it named -- the collision rule
        # exactly inverted.
        raise HTTPException(422, "instance_id must not be blank")

    allowlist = (settings_catalog.resolve_effective(
        db, "SEEKR_CHECKIN_HOST_ALLOWLIST") or "").split(",")
    try:
        base_url = fleet.validate_checkin_base_url(body.base_url,
                                                   allowlist=allowlist)
        host_key = fleet.validate_host_key(body.host_key)
    except (fleet.BaseUrlRejected, fleet.HostKeyRejected) as exc:
        log.warning("refused check-in from %s: %s", worker, exc)
        raise HTTPException(422, str(exc)) from None

    overflow = None
    if body.overflow is not None:
        try:
            overflow = fleet.validate_overflow(body.overflow.model_dump())
        except fleet.OverflowRejected as exc:
            log.warning("refused check-in from %s: %s", worker, exc)
            raise HTTPException(422, str(exc)) from None

    try:
        outcome = db.checkin_worker(worker, instance_id=instance_id,
                                    base_url=base_url, api_key=body.api_key,
                                    host_key=host_key, overflow=overflow,
                                    offload_mode=body.offload_mode)
    except WorkerIdentityConflict as exc:
        message = (
            f"worker name {worker!r} is already held by a different "
            f"installation (instance {exc.held_by!r}; you presented "
            f"{exc.presented!r}). Two stacks under one name renew and release "
            f"each other's claims, so each keeps losing albums it is still "
            f"downloading. Fix: give this stack its own [Seekr] worker_name in "
            f"config.ini. If this stack IS the original and its var_dir was "
            f"lost, clear the row with "
            f"DELETE /downloader/workers/{worker} and restart it.")
        log.error("refused check-in: %s", message)
        raise HTTPException(409, message) from None

    log.info("worker %s checked in (%s) at %s", worker, outcome, base_url)
    # overflow_registered is what Soularr gates offloading on. FastAPI silently
    # drops an unknown body field, so a new Soularr checking in to an OLD Seekr
    # would otherwise move albums to a box no PN can see.
    # offload_mode the same way: an OLD Seekr drops it and goes on listing the
    # stack as pn, so Soularr reads only this echo as "PN leaves me alone".
    return {"status": "ok", "name": worker, "outcome": outcome,
            "overflow_registered": overflow is not None,
            "offload_mode": body.offload_mode or "pn"}


@app.post("/downloader/workers/{name}/checkout")
def checkout_download_worker(name: str, body: WorkerCheckoutRequest):
    """A stack announcing its departure. Design D13.

    Stamps departed_at and nothing else. NEVER a delete: PN needs to know this
    stack DEPARTED rather than never existing, and DELETE
    /downloader/workers/{name} remains the operator's real removal.
    """
    worker = name.strip()
    instance_id = (body.instance_id or "").strip()
    if not worker or not instance_id:
        raise HTTPException(422, "worker name and instance_id are required")
    try:
        outcome = db.checkout_worker(worker, instance_id=instance_id)
    except KeyError:
        raise HTTPException(404, "no such download worker") from None
    except WorkerIdentityConflict as exc:
        raise HTTPException(
            409, f"worker {worker!r} is held by instance {exc.held_by!r}; a "
                 f"stack may only retire itself") from None
    log.info("worker %s checked out (%s)", worker, outcome)
    return {"status": "ok", "name": worker, "outcome": outcome}


@app.delete("/downloader/workers/{name}")
def forget_download_worker(name: str):
    """Forget a stack. Its live claims are deliberately left alone — the reaper
    frees them on expiry exactly as it would for a worker that went quiet, and
    deleting them here would hand the albums to another stack while the
    forgotten one may still be downloading them."""
    row = next((r for r in db.list_workers() if r["name"] == name), None)
    if not db.forget_worker(name):
        raise HTTPException(404, "no such download worker")
    out = {"status": "ok", "name": name}
    if row is not None and (row.get("overflow_host") or "").strip():
        # PN derives its overflow sources from registry rows, so forgetting the
        # only row that declared this box stops PN draining it.
        out["warning"] = (
            f"{name} declared an overflow storage box "
            f"({row['overflow_host']}:{row['overflow_path']}). PN stops "
            f"gathering from it unless another stack declares it; any albums "
            f"still there are stranded until one does.")
    return out


@app.get("/downloader/status")
def downloader_status():
    """Pool status plus each worker's own. Always 200 with a structured dict —
    an unconfigured or wholly unreachable fleet is a renderable state, not a
    500. Top-level keys keep the single-stack shape so existing renderers are
    unaffected; `workers` is additive."""
    return fleet.status(db, settings_catalog)


def _downloader_command(action: str, worker: Optional[str]) -> JSONResponse:
    """200 every stack took it, 207 some did, 502 none did, 400 none did and
    every one reported a configuration fault, 404 no such worker.
    A mistyped ?worker= must never read as success — an operator would believe
    a stack was paused while it carried on downloading.

    `_query_str` is what keeps these endpoints directly callable in unit tests:
    an un-passed FastAPI `Query(...)` default arrives as a truthy FieldInfo
    rather than None, which would otherwise select a worker named after it and
    404 the whole fleet."""
    code, body = fleet.command(db, settings_catalog, action,
                               worker=_query_str(worker))
    return JSONResponse(status_code=code, content=body)


@app.post("/downloader/run")
def downloader_run(worker: Optional[str] = Query(None)):
    """Ask the fleet (or one stack) to run a cycle now."""
    return _downloader_command("run", worker)


@app.post("/downloader/pause")
def downloader_pause(worker: Optional[str] = Query(None)):
    """Ask the fleet (or one stack) to suspend admitting new albums (in-flight
    downloads finish)."""
    return _downloader_command("pause", worker)


@app.post("/downloader/stop")
def downloader_stop(worker: Optional[str] = Query(None)):
    """Ask the fleet (or one stack) to stop: pause, and first cancel the
    downloads in progress (deleting their partial files) and release their
    claims. Imports beets has already started finish."""
    return _downloader_command("stop", worker)


@app.post("/downloader/resume")
def downloader_resume(worker: Optional[str] = Query(None)):
    """Ask the fleet (or one stack) to resume admitting new albums."""
    return _downloader_command("resume", worker)


@app.post("/downloader/import")
def downloader_import(worker: Optional[str] = Query(None)):
    """Ask the fleet (or one stack) to force an import: stop admitting albums,
    let in-flight transfers finish, then run beets over everything downloaded
    but not yet imported. Single-flight downstream, so a repeat is a no-op."""
    return _downloader_command("import", worker)


# ---------------------------------------------------------------------------
# Collection scan
#
# The runner lives in collectionscan.py and both surfaces call it: this
# endpoint and web.py's /ui/scan page. They are PARALLEL consumers, not layers
# -- the structural fact behind the `offset` gap where a knob existed on one
# surface and not the other for as long as it did -- so
# tests/test_import_surface_contract.py holds them level.
# ---------------------------------------------------------------------------

MAX_SCAN_WORKERS = collectionscan.MAX_SCAN_WORKERS

#: The lock AND the run state, shared with web.py's panel rather than owned
#: here. They used to be two independent objects, which meant "one scan at a
#: time" held on each surface alone and nowhere between them: a scan from
#: POST /scan and one from /ui/scan ran concurrently, writing ownership,
#: manifests, genres and signatures for overlapping album ids, and each
#: recorded a signature cache reflecting work the other had partly done.
#: Neither surface could see the other's state either.
SCAN_RUN = collectionscan.SCAN_RUN


#: Ceiling on a targeted scan's folder list. autotag.sh sends what one import
#: run touched, typically a handful; the cap only stops a runaway list from
#: becoming a request body the size of the collection.
MAX_SCAN_ARTIST_DIRS = 10_000


def _validate_artist_dir(name: str) -> str:
    """One artist folder name, as the collection listing would return it:
    a single path component, never a dotfile (the listing skips those, so a
    targeted scan must not reach one either), no separators, no NUL."""
    # startswith(".") also covers "." and "..".
    if (not name or name.startswith(".")
            or "/" in name or "\\" in name or "\x00" in name):
        raise ValueError(f"not an artist folder name: {name!r}")
    return name


ArtistDirName = Annotated[str, AfterValidator(_validate_artist_dir)]


class ScanRequest(BaseModel):
    """Reconcile the collection on disk against the library.

    Every bound lives on this model rather than in a hand-rolled check, so the
    OpenAPI schema advertises what the server will actually accept and a
    generated client cannot send a value it will reject.
    """
    dry_run: bool = False
    incremental: bool = Field(
        False,
        description=(
            "Skip album folders whose audio is unchanged since the last "
            "successful scan. Reacts to filesystem changes only — it cannot "
            "see DB-side drift, though a rebuild now drops the cache with "
            "everything else."
        ),
    )
    add_artists: bool = Field(
        True,
        description=(
            "Resolve and add artists the library does not hold yet. Off "
            "leaves such folders unbound and reports them — but still "
            "resolves a folder's file tags, because that is how it binds to "
            "a row the library already holds under a name the folder does "
            "not use. A folder carrying no ids costs nothing when off."
        ),
    )
    monitor_mode: Literal["none", "all", "selected"] = "all"
    workers: int = Field(1, ge=1, le=MAX_SCAN_WORKERS)
    diagnose: bool = Field(
        False,
        description=(
            "Record every album that matched no row, for the report. Costs a "
            "little memory on a large collection; off by default."
        ),
    )
    tag_first: bool = Field(
        False,
        description=(
            "Resolve identity from file tags before trying the folder name — "
            "the collection importer's ordering, as a flag on the one runner "
            "rather than a second code path."
        ),
    )
    album_id_tier: bool = Field(
        False,
        description=(
            "Resolve each album's beets-unified id through an upstream "
            "lookup when the free release-group match misses. Off by "
            "default, and measured: on a 70,667-album collection it would "
            "spend 7,906–15,812 rate-limited calls (10–20 min on a "
            "23.6-min scan) to rescue about 16 albums, because 99% of what "
            "it reaches already binds correctly by title. Run a scan and "
            "read `upstream_reachable_tag_id` before turning it on."
        ),
    )
    artist_dirs: Optional[list[ArtistDirName]] = Field(
        None,
        min_length=1,
        max_length=MAX_SCAN_ARTIST_DIRS,
        description=(
            "Scan only these top-level artist folders instead of listing the "
            "whole collection. For a post-import scan: the caller knows which "
            "folders it wrote. It cannot see changes outside the list, so a "
            "full run is still needed after out-of-band edits. A name that "
            "is not there is reported under `inventory_failed`."
        ),
    )
    # `index_tracks` is retired: every scan maintains the track index, and
    # under `incremental` only changed albums are re-read. An older agent
    # CLI still sends the field; pydantic ignores unknown fields, which is
    # what keeps that CLI working across a staggered deploy.


def _run_scan_job(options: ScanRequest) -> None:
    """Run one scan and publish its outcome. Never raises: it is a background
    task, so an escape would be logged by the framework and lost to the UI."""
    def _progress(done: int, total: int) -> None:
        # Replaced wholesale, never mutated, so a poll -- from this endpoint or
        # from the page, which now reads the same object -- can never observe a
        # half-updated snapshot.
        #
        # `form_error` is carried across because the page shares this state: a
        # rejected /ui/scan submit stores its message there and it has to
        # survive the counter's own updates, or it is gone within one 2s poll.
        SCAN_RUN.state = {"progress": {"done": done, "total": total},
                          "summary": None, "error": None,
                          "form_error": SCAN_RUN.state.get("form_error")}

    try:
        summary = collectionscan.run_scan(
            sources, db, storage.get_storage(db),
            dry_run=options.dry_run,
            incremental=options.incremental,
            add_artists=options.add_artists,
            monitor_mode=options.monitor_mode,
            workers=options.workers,
            diagnose=options.diagnose,
            tag_first=options.tag_first,
            album_id_tier=options.album_id_tier,
            progress=_progress,
            merge_guard=lambda: artist_rewrite_guard(app.state),
            should_stop=SCAN_RUN.cancelled.is_set,
            artist_dirs=options.artist_dirs,
        )
        SCAN_RUN.state = {"progress": None, "summary": summary,
                          "error": None}
    except collectionscan.ScanAborted:
        # Distinct from a generic failure and worth saying plainly: nothing
        # was scanned and nothing was written, so the operator's next move is
        # to fix the collection host, not to inspect the library.
        log.exception("scan aborted: the collection could not be read")
        SCAN_RUN.state = {
            "progress": None, "summary": None,
            "error": ("The collection could not be read, so nothing was "
                      "scanned and nothing was changed. Check the collection "
                      "agent or the music mount."),
        }
    except Exception:
        # Detail stays in the log. A raw exception carries proxy URLs, tailnet
        # addresses and filesystem paths, and this message is rendered on a
        # page.
        log.exception("scan failed")
        SCAN_RUN.state = {
            "progress": None, "summary": None,
            "error": "Scan failed — check the server logs.",
        }
    finally:
        # Released here, not at the end of the try: a run that raises must not
        # wedge both surfaces until a restart.
        SCAN_RUN.release()


@app.post("/scan", status_code=202)
def start_scan(body: ScanRequest, background_tasks: BackgroundTasks):
    """Start a collection scan in the background. 409 if one is running.

    One at a time: two concurrent scans would race on the same ownership
    writes, and each would record signatures the other's work invalidates.
    """
    if not SCAN_RUN.begin():
        raise HTTPException(409, "A scan is already running")
    SCAN_RUN.state = {"progress": None, "summary": None, "error": None}
    background_tasks.add_task(_run_scan_job, body)
    # `artist_dirs` is echoed so a client can tell a server that honoured its
    # list from an older one that ignored the unknown field and started a
    # full walk (seekr-agent cancels that one rather than wait it out).
    return {"started": True,
            "artist_dirs": (len(set(body.artist_dirs))
                            if body.artist_dirs is not None else None)}


@app.post("/scan/cancel", status_code=202)
def cancel_scan():
    """Ask the running scan to stop at the next artist folder. 409 if idle.

    A full scan can run for hours and there was previously no way to stop one
    short of restarting the container. The stop lands at a folder boundary, so
    what has been written is a PREFIX of what the full run would have written
    -- safe by the same property that makes a crashed run safe: ownership only
    ever goes one way, and only folders that actually matched were cached.
    """
    if not SCAN_RUN.request_cancel():
        raise HTTPException(409, "No scan is running")
    return {"cancelling": True}


@app.get("/scan/status")
def scan_status():
    """The running scan's progress, or the last run's outcome.

    `summary` is gated on `running` so a mid-run poll cannot flash the previous
    run's result as though it were this one's.
    """
    # Lock first, then state: read the other way round, a run finishing
    # between the two reads would report idle with the stale pre-run state.
    running = SCAN_RUN.running
    state = SCAN_RUN.state
    return {
        "running": running,
        "cancelling": running and SCAN_RUN.cancelled.is_set(),
        "progress": state.get("progress"),
        "summary": None if running else state.get("summary"),
        "error": None if running else state.get("error"),
    }
