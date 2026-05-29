"""
import_spotify.py - Server-side Spotify playlist importer.

Translates a Spotify playlist into seekr artist+wanted state by:
  1. Fetching the playlist's unique artists from Spotify.
  2. For each one: search Discogs by name -> add as monitored artist
     (or pick up the existing one) -> mark all missing wanted.

The orchestration mirrors what the CLI used to do over HTTP, but runs
in-process against `db` and `sources` directly. The HTTP add+sync flow
in main.add_artist is small and self-contained, but we replicate it
here (rather than call the FastAPI handler) so this module has no
inbound dependency on main.py and can be tested in isolation.

Concurrency model:
  - Per-job ThreadPoolExecutor sized by `workers` (default 2; the per-
    artist work is dominated by Discogs's 1 req/sec rate limit, so more
    than ~2 workers from a single IP does nothing useful).
  - Stats and unmatched-list are guarded by per-job locks.
  - The monitored-cache lock is held ONLY around cache reads/writes,
    never around network or db calls. See _ensure_artist for the full
    race-window analysis and why the residual races are benign.
"""

from __future__ import annotations

import logging
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Optional

from matching import normalize_title
from sources.spotify import (
    PlaylistArtist,
    SpotifyClient,
)
from sync import (
    SourceRegistry,
    fetch_tracks_only_for_artist,
    sync_artist,
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass
class SpotifyImportResult:
    """End-of-run summary. The endpoint exposes this verbatim as JSON."""
    playlist_id: str
    playlist_name: str
    playlist_owner: str
    total_tracks: int
    artists_seen: int
    stats: dict[str, int] = field(default_factory=dict)
    unmatched_artists: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "playlist_id": self.playlist_id,
            "playlist_name": self.playlist_name,
            "playlist_owner": self.playlist_owner,
            "total_tracks": self.total_tracks,
            "artists_seen": self.artists_seen,
            "stats": dict(self.stats),
            "unmatched_artists": list(self.unmatched_artists),
        }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _artist_key(name: str) -> str:
    """NFC + casefold — same canonical key the CLI used so we don't drift."""
    return unicodedata.normalize("NFC", name).casefold().strip()


@dataclass
class _Ctx:
    db: object               # Database — no static type to avoid an import cycle
    sources: SourceRegistry
    dry_run: bool
    # discogs_id -> local artist id. Snapshotted from the DB at job
    # start (see _load_monitored); workers add their freshly-created
    # artists as they go, under monitored_lock.
    monitored_by_discogs: dict[int, int]
    # NFC+casefold(name) -> local artist id. Same lifecycle as
    # monitored_by_discogs; used as the primary cache hit path since
    # Spotify gives us names but not Discogs IDs.
    monitored_by_name: dict[str, int]
    monitored_lock: threading.Lock
    stats: dict[str, int]
    stats_lock: threading.Lock
    unmatched: list[str]
    unmatched_lock: threading.Lock


def _bump(ctx: _Ctx, key: str, n: int = 1) -> None:
    with ctx.stats_lock:
        ctx.stats[key] = ctx.stats.get(key, 0) + n


def _record_unmatched(ctx: _Ctx, name: str) -> None:
    with ctx.unmatched_lock:
        ctx.unmatched.append(name)


def _load_monitored(db) -> tuple[dict[int, int], dict[str, int]]:
    """Snapshot the monitored-artists table once at job start.

    Returns (by_discogs_id, by_name) maps -> local artist id. Workers
    consult these before searching Discogs / adding, and update them
    under monitored_lock as they add.
    """
    by_discogs: dict[int, int] = {}
    by_name: dict[str, int] = {}
    for a in db.get_artists():
        aid = a["id"]
        d = a.get("discogs_id")
        if d is not None:
            by_discogs[int(d)] = aid
        by_name[_artist_key(a["name"])] = aid
    return by_discogs, by_name


def _search_discogs_with_disambiguation(
    sources: SourceRegistry, name: str,
) -> Optional[dict]:
    """Discogs name search with the same disambiguation the CLI used:
    prefer exact normalized-title hits, and (if the local name has no
    parenthesized suffix) prefer Discogs results without one too — this
    avoids 'Nirvana' matching the 'Nirvana (2)' entry.
    """
    results = sources.discogs.search_artists(name) or []
    if not results:
        return None

    target = normalize_title(name)
    local_has_suffix = "(" in name

    exact = [
        r for r in results
        if r.get("name") and normalize_title(r["name"]) == target
    ]
    if exact:
        if not local_has_suffix:
            no_suffix = [r for r in exact if "(" not in (r.get("name") or "")]
            if no_suffix:
                return no_suffix[0]
        return exact[0]
    return results[0]


def _ensure_artist(
    ctx: _Ctx, spotify_name: str,
) -> Optional[int]:
    """Resolve or add one artist. Returns local artist_id, or None if
    we couldn't resolve them on Discogs.

    Lock discipline: ctx.monitored_lock is held ONLY around cache
    reads/writes, never around network calls or sync_artist. The naïve
    "hold the lock the whole time" approach serialises all workers
    behind a single in-flight artist's discography fetch (which can take
    minutes) — defeating the purpose of having workers at all.

    Race window between the cache-miss check and the cache-publish:
    two workers might both miss for the same artist and both proceed
    through Discogs search + db.add_artist + sync_artist. This is
    bounded and safe because:
      - db.add_artist is idempotent on (source, source_artist_id) and
        returns the same id either way.
      - sync_artist runs concurrently on the same artist_id; album
        upserts go through the db's write lock and are idempotent on
        normalized title.
      - Cache publish is a plain dict overwrite — idempotent.
    Worst case: one artist's discography is fetched twice. Acceptable
    at workers=2 (the practical default given Discogs's 1 req/sec/IP
    floor).
    """
    key = _artist_key(spotify_name)

    # --- cache check (locked) ---
    with ctx.monitored_lock:
        existing = ctx.monitored_by_name.get(key)
    if existing is not None:
        _bump(ctx, "artists_already_monitored")
        return existing

    # --- Discogs search (unlocked) ---
    log.info("searching Discogs: %s", spotify_name)
    try:
        match = _search_discogs_with_disambiguation(ctx.sources, spotify_name)
    except Exception:
        log.exception("Discogs search failed for %s", spotify_name)
        _bump(ctx, "artists_api_failures")
        return None

    if not match:
        log.warning("artist not found on Discogs: %s", spotify_name)
        _bump(ctx, "artists_not_found_on_discogs")
        return None

    discogs_id = int(match["discogs_id"])
    canonical_name = match["name"]

    # --- second cache check by discogs_id (locked) ---
    # Discogs may have returned an ID already monitored under a
    # different Spotify spelling. Cheap to re-check before doing any DB
    # work.
    with ctx.monitored_lock:
        by_d = ctx.monitored_by_discogs.get(discogs_id)
        if by_d is not None:
            # Memoize the spotify-name variant so the next worker hits
            # the name cache directly.
            ctx.monitored_by_name[key] = by_d
            _bump(ctx, "artists_already_monitored")
            return by_d

    if ctx.dry_run:
        log.info("[DRY] would add: %s (discogs %s)", canonical_name, discogs_id)
        with ctx.monitored_lock:
            ctx.monitored_by_name[key] = -1
            ctx.monitored_by_discogs[discogs_id] = -1
        _bump(ctx, "artists_added")
        return -1

    # --- cross-ref resolution + add + sync (unlocked) ---
    # Mirrors main.add_artist with monitor_mode='all'. The whole block
    # is unlocked because each step does I/O of its own and the next
    # cache-check happens once we know the final artist_id.
    mb_id: Optional[str] = None
    deezer_id: Optional[int] = None
    try:
        mb_id = ctx.sources.musicbrainz.resolve_artist(canonical_name)
    except Exception:
        log.exception("MB resolve_artist failed for %s", canonical_name)
    try:
        deezer_id = ctx.sources.deezer.resolve_artist(canonical_name)
    except Exception:
        log.exception("Deezer resolve_artist failed for %s", canonical_name)

    try:
        artist_id, created = ctx.db.add_artist(
            source="discogs",
            source_artist_id=str(discogs_id),
            name=canonical_name,
            profile=None,
            thumb=match.get("thumb"),
            discogs_id=discogs_id,
            mb_id=mb_id,
            deezer_id=deezer_id,
            monitor_mode="all",
        )
    except Exception as exc:
        # db.add_artist is idempotent on (source, source_artist_id) but
        # can still raise on a UNIQUE violation against one of the
        # cross-ref columns (e.g. discogs_id already attached to an
        # artist row anchored on a different source). Fall back to a
        # cross-ref lookup and treat any hit as "already monitored".
        log.warning("add_artist for %s raised %s — checking duplicate",
                    canonical_name, exc)
        try:
            dup = ctx.db.find_artist_by_any_cross_ref(discogs_id=discogs_id)
        except Exception:
            log.exception("cross-ref lookup failed for %s", canonical_name)
            dup = None
        if dup:
            existing_id = int(dup["id"])
            with ctx.monitored_lock:
                ctx.monitored_by_name[key] = existing_id
                ctx.monitored_by_discogs[discogs_id] = existing_id
            _bump(ctx, "artists_already_monitored")
            return existing_id
        _bump(ctx, "artists_add_rejected")
        return None

    # db.add_artist reported the artist already existed — its
    # discography is already in the DB, so skip the initial sync
    # (re-running it would burn rate-limited API calls for no change)
    # and publish to the cache as "already monitored".
    if not created:
        with ctx.monitored_lock:
            ctx.monitored_by_name[key] = artist_id
            ctx.monitored_by_discogs[discogs_id] = artist_id
        _bump(ctx, "artists_already_monitored")
        log.info("already monitored: %s (artist_id=%d)",
                 canonical_name, artist_id)
        return artist_id

    # Initial sync (matches main.add_artist's behaviour).
    try:
        sync_artist(ctx.sources, ctx.db, artist_id)
    except Exception:
        log.exception("initial sync failed for %s; rolling back",
                      canonical_name)
        try:
            ctx.db.remove_artist(artist_id)
        except Exception:
            log.exception("rollback failed for %s", canonical_name)
        _bump(ctx, "artists_add_rejected")
        return None

    # --- publish to cache (locked) ---
    # Race detection: if another worker raced past the first cache check
    # and is publishing the same discogs_id, treat ourselves as the
    # loser. db.add_artist returned the same artist_id for both, so the
    # only casualty is a duplicate sync_artist call — count it as
    # "already_monitored" rather than "added" to keep the stats honest.
    with ctx.monitored_lock:
        race_loser = discogs_id in ctx.monitored_by_discogs
        ctx.monitored_by_name[key] = artist_id
        ctx.monitored_by_discogs[discogs_id] = artist_id
    if race_loser:
        _bump(ctx, "artists_already_monitored")
        log.info("added (race): %s (artist_id=%d)", canonical_name, artist_id)
    else:
        _bump(ctx, "artists_added")
        log.info("added: %s (artist_id=%d)", canonical_name, artist_id)
    return artist_id


def _mark_wanted(ctx: _Ctx, artist_id: int, name: str) -> None:
    """Set wanted=1 on all monitored/unowned albums for this artist,
    fetching tracks first if they're missing. Mirrors
    main.mark_artist_wanted."""
    if ctx.dry_run or artist_id == -1:
        log.info("[DRY] would mark wanted: %s", name)
        _bump(ctx, "artists_marked_wanted")
        return

    try:
        if ctx.db.artist_needs_track_sync(artist_id):
            try:
                fetched = fetch_tracks_only_for_artist(
                    ctx.sources, ctx.db, artist_id,
                )
                if fetched:
                    log.info("fetched tracks for %d albums of %s",
                             fetched, name)
            except Exception:
                log.exception("track fetch failed for %s", name)
        ctx.db.set_wanted_for_artist(artist_id, True)
    except Exception:
        log.exception("mark wanted failed for %s", name)
        _bump(ctx, "artists_wanted_failed")
        return

    _bump(ctx, "artists_marked_wanted")
    log.info("marked wanted: %s", name)


def _process_one(ctx: _Ctx, pa: PlaylistArtist) -> None:
    """Resolve+add+sync the artist, then mark wanted. No outer lock —
    _ensure_artist manages monitored_lock internally."""
    name = pa.name
    artist_id = _ensure_artist(ctx, name)
    if artist_id is None:
        _record_unmatched(ctx, name)
        return
    _mark_wanted(ctx, artist_id, name)


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------


def run_spotify_import(
    *,
    db,
    sources: SourceRegistry,
    spotify_client_id: str,
    spotify_client_secret: str,
    playlist_id: str,
    dry_run: bool = False,
    workers: int = 2,
    progress: Optional[Callable[[int, int], None]] = None,
    spotify_refresh_token: Optional[str] = None,
    on_token_refresh: Optional[Callable[[str], None]] = None,
) -> SpotifyImportResult:
    """Drive a full Spotify import. Synchronous — caller is responsible
    for running this in a thread (the FastAPI endpoint dispatches it
    via BackgroundTasks).

    `progress` is an optional callable `progress(done, total)` called
    after each artist is processed, used by the endpoint to update its
    job status record. Exceptions raised by it are logged and swallowed
    so a misbehaving callback doesn't abort the import.
    """
    spotify = SpotifyClient(
        spotify_client_id,
        spotify_client_secret,
        refresh_token=spotify_refresh_token,
        on_token_refresh=on_token_refresh,
    )
    try:
        meta = spotify.playlist_meta(playlist_id)
        playlist_name = meta.get("name", "(unknown)")
        owner = (meta.get("owner") or {}).get("display_name", "(unknown)")
        total_tracks = (meta.get("tracks") or {}).get("total", 0)
        log.info("playlist: %r by %s — %d tracks",
                 playlist_name, owner, total_tracks)

        log.info("fetching playlist tracks…")
        artists = spotify.playlist_unique_artists(playlist_id)
    finally:
        spotify.close()

    if not artists:
        log.warning("no artists found in playlist %s", playlist_id)
        return SpotifyImportResult(
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            playlist_owner=owner,
            total_tracks=total_tracks,
            artists_seen=0,
            stats={},
            unmatched_artists=[],
        )

    log.info("found %d unique artist(s)", len(artists))

    by_discogs, by_name = _load_monitored(db)
    ctx = _Ctx(
        db=db,
        sources=sources,
        dry_run=dry_run,
        monitored_by_discogs=by_discogs,
        monitored_by_name=by_name,
        monitored_lock=threading.Lock(),
        stats={
            "artists_added": 0,
            "artists_already_monitored": 0,
            "artists_marked_wanted": 0,
            "artists_wanted_failed": 0,
            "artists_not_found_on_discogs": 0,
            "artists_add_rejected": 0,
            "artists_api_failures": 0,
        },
        stats_lock=threading.Lock(),
        unmatched=[],
        unmatched_lock=threading.Lock(),
    )

    total = len(artists)
    done = 0
    done_lock = threading.Lock()

    def _runner(pa: PlaylistArtist) -> None:
        nonlocal done
        try:
            _process_one(ctx, pa)
        finally:
            with done_lock:
                done += 1
                d = done
            if progress is not None:
                try:
                    progress(d, total)
                except Exception:
                    log.exception("progress callback raised; continuing")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_runner, pa): pa for pa in artists}
        for fut in as_completed(futs):
            exc = fut.exception()
            if exc:
                log.error("worker failed for %s: %s",
                          futs[fut].name, exc)

    return SpotifyImportResult(
        playlist_id=playlist_id,
        playlist_name=playlist_name,
        playlist_owner=owner,
        total_tracks=total_tracks,
        artists_seen=len(artists),
        stats=dict(ctx.stats),
        unmatched_artists=sorted(ctx.unmatched),
    )
