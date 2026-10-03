"""
sync.py - Per-artist sync orchestration.

Coordinates the three source clients to fetch an artist's full discography
and then fetch tracks for any monitored, unowned albums. Each source has
its own rate limiter so multiple artists can sync in parallel — concurrency
is bounded by `max_workers` in `sync_all_artists`.

Album metadata follows SOURCE_PRIORITY. Track lookups have their own orders:
TRACK_SOURCE_PRIORITY for which source's tracklist is stored (the first that
returns a non-empty one wins), DURATION_SOURCE_PRIORITY for where missing
durations are borrowed from (see _source_order).
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, NamedTuple

import art_cache
import artistresolve
import identityproof
import referenceset
import settings
import sourcelookup
import trackbridge
from db import LOCAL_SOURCE, TRACKS_RECHECK_DAYS, Database
from matching import album_key, normalize_title, strip_disambiguation
from settings import MAX_PARALLEL_ARTISTS
from sources import (
    RemoteAlbum,
    RemoteTrack,
    SourceUnavailable,
    probe_exit_ips,
)
from sources.deezer import DeezerClient
from sources.discogs import DiscogsClient
from sources.lastfm import LastfmClient
from sources.listenbrainz import ListenBrainzClient, TAGS_BATCH
from sources.musicbrainz import MusicBrainzClient
from sources.spotify_scrape import SpotifyScrapeClient

log = logging.getLogger(__name__)

# Bundled Last.fm API key used when LASTFM_API_KEY is unset, so the tag importer
# works out of the box. This is the same public key Lidarr ships; override it
# with your own (free at https://www.last.fm/api/account/create) if you'd rather
# not share a key's rate budget.
DEFAULT_LASTFM_API_KEY = "YOUR_LASTFM_API_KEY"


def _clamp_workers(n: int) -> int:
    return max(1, min(n, MAX_PARALLEL_ARTISTS))


def default_parallel_artists(db: Optional[Database] = None) -> int:
    """
    Default worker count: MAX_WORKERS, else PROXY_IP_COUNT, else 4 — each
    resolved as DB override first, then environment (settings.resolve), so
    a UI edit of MAX_WORKERS applies on the next sync without a restart.
    Pass ``db=None`` on paths with no database (CLI/diagnostics); those
    resolve from the environment alone, as before.

    The rate-limit floors in 'proxy' mode are scaled per-IP, so matching
    workers to IPs gives each worker one IP's worth of throughput on average
    without contending excessively on the shared rate-limiter sleep.

    Result is clamped to [1, MAX_PARALLEL_ARTISTS] so an oversized value
    can't smuggle in a worker count past the same bound the /sync endpoint
    enforces on explicit input.
    """
    for name in ("MAX_WORKERS", "PROXY_IP_COUNT"):
        raw, _ = settings.resolve(db, name)
        if raw:
            try:
                return _clamp_workers(int(raw))
            except ValueError:
                log.warning("ignoring invalid %s=%r", name, raw)
    return 4

# Duration format: integer followed by a unit. Supported units:
#   s = seconds, m = minutes, h = hours, d = days, w = weeks
# A unit is required — a bare integer is rejected.
_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_DURATION_UNITS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


def parse_duration(value: str) -> timedelta:
    """
    Parse a duration string like "7d", "12h", "30m" into a timedelta.

    Requires an explicit unit (s/m/h/d/w); a bare integer is rejected.
    Raises ValueError on unparseable input. Whitespace around the value
    is tolerated.
    """
    if not value:
        raise ValueError("empty duration")
    m = _DURATION_RE.match(value)
    if not m:
        raise ValueError(
            f"unparseable duration {value!r}; "
            "expected an integer followed by a unit, e.g. '7d', "
            "'12h', '30m', '45s', '2w'"
        )
    n = int(m.group(1))
    unit = m.group(2).lower()
    return timedelta(seconds=n * _DURATION_UNITS[unit])


# ---------------------------------------------------------------------------
# SourceRegistry: holds clients + source priority configuration.
# ---------------------------------------------------------------------------


#: Rate-floor setting name for each throttled client, keyed by the name
#: `rate_limit_hits()` reports. ONE mapping, read by both producers — the
#: boot build and the live push from the settings page — so a new source
#: cannot get a floor on one path and not the other.
#:
#: 'musicbrainz_local' is not a sixth client: it is the floor that applies
#: to the MusicBrainz client when it points at a mirror instead of
#: musicbrainz.org. apply_rate_floors picks between the two. 'deezer_direct'
#: is the same arrangement for Deezer off the proxy -- and there the two
#: floors are not even the same UNIT (per-lane proxied, per-IP direct), so
#: one key could not serve both.
RATE_FLOOR_SETTINGS = {
    "discogs": "RATE_FLOOR_DISCOGS",
    "musicbrainz": "RATE_FLOOR_MUSICBRAINZ",
    "musicbrainz_local": "RATE_FLOOR_MUSICBRAINZ_LOCAL",
    "deezer": "RATE_FLOOR_DEEZER",
    "deezer_direct": "RATE_FLOOR_DEEZER_DIRECT",
    "lastfm": "RATE_FLOOR_LASTFM",
    "listenbrainz": "RATE_FLOOR_LISTENBRAINZ",
}


def resolve_rate_floors(db) -> dict:
    """Every configured rate floor, keyed as RATE_FLOOR_SETTINGS is.

    For the LIVE path (the settings page), which reads the DB directly.
    The boot path resolves the same keys through build_sources_from_env's
    override-then-env precedence instead. None = unset = leave the client's
    compiled-in floor alone.
    """
    return {
        source: settings.resolve_typed(db, name)
        for source, name in RATE_FLOOR_SETTINGS.items()
    }


class SourceRegistry:
    """
    Owns the three source clients and exposes priority configuration.

    Priority is configured via the SOURCE_PRIORITY env var, default
    'discogs,musicbrainz,deezer'. Lower index = higher priority.
    """

    def __init__(
        self,
        *,
        discogs_token: str,
        mb_token: str,
        deezer_token: str,
        user_agent: str,
        mb_user_agent: str,
        priority_str: str,
        lastfm_api_key: str = "",
        listenbrainz_token: str = "",
        proxy_url: Optional[str] = None,
        rate_limit_profile: str = "default",
        proxy_ip_count: int = 1,
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
        mb_api_base: str = "",
        deezer_direct: bool = False,
        deezer_direct_lanes: Optional[int] = None,
        mb_local_lanes: Optional[int] = None,
    ):
        if rate_limit_profile == "proxy" and not proxy_url:
            # Without a proxy, 'proxy' mode's N lanes would all exit the one
            # real IP at N x its per-IP floor — a ban vector. The clients fall
            # back to a single lane in this case; warn so the misconfig is
            # visible rather than silently throttling at 1x.
            log.warning(
                "RATE_LIMIT_PROFILE=proxy but PROXY_URL is unset; running "
                "single-lane. Set PROXY_URL to enable per-IP lanes."
            )
        client_kwargs = {
            "proxy_url": proxy_url,
            "rate_limit_profile": rate_limit_profile,
            "proxy_ip_count": proxy_ip_count,
            "connect_timeout": connect_timeout,
            "read_timeout": read_timeout,
        }
        self.discogs = DiscogsClient(discogs_token, user_agent, **client_kwargs)
        # MusicBrainz only: it is the one source with a local mirror. Discogs and
        # Deezer keep their proxy lanes untouched. Pointing this at the FORWARDER
        # rather than the mirror is deliberate -- Seekr issues real `?query=`
        # artist searches that a db-only mirror cannot answer, and only the
        # forwarder knows to send those upstream.
        self.musicbrainz = MusicBrainzClient(
            mb_token, mb_user_agent, api_base=mb_api_base or None,
            local_lanes=mb_local_lanes, **client_kwargs
        )
        # Deezer only: it is the one source whose per-IP allowance a single
        # host can spend by itself (50 req/5s), and the one whose edge answers
        # a hot exit IP with an opaque 403 rather than a 429. Direct, it
        # trades the rotator's aggregate rate for an address nobody else is
        # burning. The other clients' proxy lanes are untouched -- see
        # DEEZER_DIRECT.
        self.deezer = DeezerClient(
            deezer_token, user_agent,
            direct=deezer_direct, direct_lanes=deezer_direct_lanes,
            **client_kwargs,
        )
        # Discovery-only: Last.fm answers tag -> top artists for the importer.
        # It never supplies albums/tracks and is intentionally absent from the
        # priority chain below.
        self.lastfm = LastfmClient(lastfm_api_key, user_agent, **client_kwargs)
        # Discovery + popularity, like Last.fm: MBID-keyed and absent from the
        # priority chain. Supplies a complementary popularity signal (top
        # recordings) and the sitewide/similar/fresh-release importers. The
        # popularity API needs `listenbrainz_token` (401 without it since
        # 2026-08-27); the other endpoints work keyless.
        self.listenbrainz = ListenBrainzClient(
            user_agent, token=listenbrainz_token, **client_kwargs,
        )
        # Discovery-only, like Last.fm: reads public playlists for the
        # importer. Deliberately not proxied/rate-limited (see the module
        # docstring) and absent from the priority chain and 429 accounting.
        self.spotify = SpotifyScrapeClient(
            connect_timeout=connect_timeout, read_timeout=read_timeout,
        )

        self._priority = {
            name.strip().lower(): idx
            for idx, name in enumerate(priority_str.split(","))
            if name.strip()
        }
        self._default_priority = len(self._priority)

    def apply_rate_floors(self, floors: Mapping[str, Optional[float]]) -> None:
        """Push configured per-lane rate floors onto the clients.

        Keyed as RATE_FLOOR_SETTINGS is, and the mapping MUST BE COMPLETE: a
        missing key reads as unset, so a partial mapping silently reverts
        every client it omits.

        A None (unset) floor RESTORES the client's compiled-in value rather
        than being skipped or applied as zero: skipping would leave a cleared
        override running until a restart, and zero would mean "no floor at
        all" — the opposite of what clearing a field asks for.

        Safe to call on a live registry: the clients update their lanes in
        place, so this is how a floor change takes effect without a restart.
        """
        for client in self._throttled_clients():
            # Exactly one of the two MusicBrainz floors is live at a time, and
            # the client owns the fact of which — it is the same fact that
            # chose its rate profile at construction.
            key = client.source_name
            if key == "musicbrainz" and self.musicbrainz.local:
                key = "musicbrainz_local"
            elif key == "deezer" and self.deezer.direct:
                key = "deezer_direct"
            client.set_rate_floor(floors.get(key))

    def priority(self, source: str) -> int:
        return self._priority.get(source.lower(), self._default_priority)

    def ordered_sources(self) -> list[str]:
        """Sources ordered by priority (highest first)."""
        items = list(self._priority.items())
        items.sort(key=lambda kv: kv[1])
        return [name for name, _ in items]

    def _throttled_clients(self) -> tuple:
        """Every client that spends a per-IP rate budget.

        ONE list. It was three — this tuple, the 429 tally's, and a target
        map inside apply_rate_floors — each a hand-written copy of the same
        fact, so a new source could be added to two of them and be silently
        inert in the third.

        Spotify is absent by construction, not by omission: the scrape client
        is deliberately unproxied and unthrottled (see its module docstring),
        so it has no floor to set and no 429s to count.
        """
        return (self.discogs, self.musicbrainz, self.deezer,
                self.lastfm, self.listenbrainz)

    def rate_limit_hits(self) -> dict[str, int]:
        """Per-source running 429 count across every client in the registry."""
        return {
            c.source_name: c.rate_limit_hits
            for c in self._throttled_clients()
        }

    def pacing_stats(self) -> dict[str, tuple[int, float]]:
        """Per-source ``(requests paced, seconds spent waiting to send
        them)``, cumulative for the process. Diff two snapshots to get a
        run's share (see _pacing_summary)."""
        return {
            c.source_name: (c.paced_requests, c.pacing_wait_s)
            for c in self._throttled_clients()
        }

    def close(self) -> None:
        # Surface an aggregate of how many 429s each source absorbed this run.
        # Per-call lines are already logged in BaseClient; this one line gives
        # the run-level total without grepping. Only logged when something was
        # actually throttled, so a clean run stays quiet.
        hits = {name: n for name, n in self.rate_limit_hits().items() if n}
        if hits:
            log.warning(
                "rate-limit summary (429s this run): %s",
                ", ".join(f"{name}={n}" for name, n in hits.items()),
            )

        self.discogs.close()
        self.musicbrainz.close()
        self.deezer.close()
        self.lastfm.close()
        self.listenbrainz.close()
        self.spotify.close()


# ---------------------------------------------------------------------------
# Per-source album collection
# ---------------------------------------------------------------------------


@dataclasses.dataclass(slots=True)
class SyncReport:
    artist_name: str
    albums_synced: int = 0
    tracks_fetched: int = 0
    albums_deduped: int = 0
    # Track durations filled in place by the fill_durations option.
    durations_filled: int = 0
    # Albums the fill left UNSTAMPED because a source did not answer; they
    # are retried on the next pass rather than parked for 30 days.
    durations_unreachable: int = 0
    errors: list[str] = dataclasses.field(default_factory=list)
    # Where this artist's sync spent its wall time, phase -> seconds (see
    # _phase). Read by the full sync's telemetry file, never by the UI.
    timings: dict[str, float] = dataclasses.field(default_factory=dict)
    # Album tasks this artist sent through the shared album pool: how many,
    # the seconds they sat QUEUED before a pool thread took them, and the
    # seconds they then ran. Queue time large against run time means the
    # artist thread was parked behind other artists' albums.
    pool_tasks: int = 0
    pool_queued_s: float = 0.0
    pool_run_s: float = 0.0
    # The same for albums whose durations went through the _DurationPipeline:
    # one task per album, its queue time summed over the source stages it
    # waited in. Kept apart from pool_*, which in a full sync count the
    # track fetches.
    dur_tasks: int = 0
    dur_queued_s: float = 0.0
    dur_run_s: float = 0.0
    art_fetched: int = 0


@contextlib.contextmanager
def _phase(report: SyncReport, name: str) -> Iterator[None]:
    """Add the wall time of the enclosed block to report.timings[name]."""
    started = time.monotonic()
    try:
        yield
    finally:
        report.timings[name] = (report.timings.get(name, 0.0)
                                + time.monotonic() - started)


# Pool threads add to one artist's report concurrently.
_POOL_TIMING_LOCK = threading.Lock()


def _submit_timed(ex: ThreadPoolExecutor, report: Optional[SyncReport],
                  fn: Callable, *args):
    """ex.submit(fn, *args), recording into `report` how long the task
    queued before a pool thread took it and how long it then ran."""
    if report is None:
        return ex.submit(fn, *args)
    submitted = time.monotonic()

    def _run():
        started = time.monotonic()
        try:
            return fn(*args)
        finally:
            ran = time.monotonic() - started
            with _POOL_TIMING_LOCK:
                report.pool_tasks += 1
                report.pool_queued_s += started - submitted
                report.pool_run_s += ran

    return ex.submit(_run)


def summarize_sync_reports(reports: list[SyncReport], duration_s: float) -> dict:
    """Aggregate the per-artist reports of a full sync into the flat dict
    the UI's sync-status panel renders: overall tallies, error lines
    prefixed with the artist they came from, and a human-readable duration."""
    mins, secs = divmod(int(duration_s), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        duration_text = f"{hours}h {mins}m"
    elif mins:
        duration_text = f"{mins}m {secs}s"
    else:
        duration_text = f"{secs}s"
    return {
        "artists": len(reports),
        "albums": sum(r.albums_synced for r in reports),
        "tracks": sum(r.tracks_fetched for r in reports),
        "deduped": sum(r.albums_deduped for r in reports),
        "durations": sum(r.durations_filled for r in reports),
        "durations_unreachable": sum(r.durations_unreachable for r in reports),
        "errors": [f"{r.artist_name}: {e}" for r in reports for e in r.errors],
        "duration_text": duration_text,
        "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def _int_or_none(value) -> Optional[int]:
    """RemoteAlbum.source_album_id is a str for uniformity across sources;
    the Discogs id columns are INTEGER. Junk becomes None rather than
    poisoning the row."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _collect_discogs(
    sources: SourceRegistry,
    discogs_id: int,
    *,
    known_types: Optional[Mapping[str, str]] = None,
) -> list[dict]:
    priority = sources.priority("discogs")
    out: list[dict] = []
    for album, master_id in sources.discogs.list_albums(
        discogs_id, known_types=known_types,
    ):
        # Both Discogs ids are kept. master_id is None for standalone
        # releases (type='release'), which is roughly half a large artist's
        # catalogue, and the release id is then the only handle the track
        # fetch has — see _fetch_tracks_for_album and m025.
        out.append({
            "title": album.title,
            "year": album.year,
            "thumb": album.thumb,
            "release_type": album.release_type,
            "source": "discogs",
            "source_priority": priority,
            "discogs_master_id": master_id,
            "discogs_release_id": _int_or_none(album.source_album_id),
            "mb_release_group_id": None,
            "deezer_album_id": None,
        })
    return out


def _collect_musicbrainz(
    sources: SourceRegistry,
    mb_id: str,
) -> list[dict]:
    priority = sources.priority("musicbrainz")
    out: list[dict] = []
    for album in sources.musicbrainz.list_albums(mb_id):
        out.append({
            "title": album.title,
            "year": album.year,
            "thumb": album.thumb,
            "release_type": album.release_type,
            "source": "musicbrainz",
            "source_priority": priority,
            "discogs_master_id": None,
            "discogs_release_id": None,
            "mb_release_group_id": album.source_album_id,
            "deezer_album_id": None,
        })
    return out


def _collect_deezer(
    sources: SourceRegistry,
    deezer_id: int,
) -> tuple[list[dict], dict[str, int]]:
    """Returns (album dicts, deezer catalog used later for track fetching)."""
    priority = sources.priority("deezer")
    out: list[dict] = []
    catalog: dict[str, int] = {}
    for album, deezer_album_id in sources.deezer.list_albums_with_catalog(deezer_id):
        out.append({
            "title": album.title,
            "year": album.year,
            "thumb": album.thumb,
            "release_type": album.release_type,
            "source": "deezer",
            "source_priority": priority,
            "discogs_master_id": None,
            "discogs_release_id": None,
            "mb_release_group_id": None,
            "deezer_album_id": deezer_album_id,
        })
        if deezer_album_id:
            catalog[album_key(album.title)] = deezer_album_id
    return out, catalog


# ---------------------------------------------------------------------------
# Track fetching
# ---------------------------------------------------------------------------


def _fetch_tracks_for_album(
    sources: SourceRegistry,
    db: Database,
    album: dict,
    artist: dict,
    deezer_catalog: Optional[dict[str, int]],
    outages: Optional[list[str]] = None,
) -> Optional[list[RemoteTrack]]:
    """
    Try each source in TRACK_SOURCE_PRIORITY order until one returns tracks.
    If that tracklist lacks durations, fill them from the other sources, in
    DURATION_SOURCE_PRIORITY order, whose tracklist lines up with it
    (_borrow_durations). Sources that already came back empty are not asked
    again as donors.

    Side effects: stores any newly resolved source IDs (deezer_album_id,
    mb_release_group_id) on the album row, and stamps durations_checked_at
    when the durations were borrowed with every source answering (see
    _borrow_and_stamp).

    Each source is asked strictly, so one that did not answer is told apart
    from one with no tracklist. Either way the next source is tried, as
    before; the difference is only whether the durations stamp may be
    written. `outages`, when given, receives the sources that did not
    answer: with it empty and no tracks, every source answered "no
    tracklist" (see _fetch_one_album_tracks).
    """
    asked: list[str] = []
    if outages is None:
        outages = []
    for source_name in _source_order(sources, db, "TRACK_SOURCE_PRIORITY"):
        try:
            tracks = _fetch_tracks_from_source(
                sources, db, album, source_name, deezer_catalog, strict=True)
        except SourceUnavailable:
            log.info("track fetch: %s did not answer for album %s; trying "
                     "the next source", source_name, album.get("id"))
            outages.append(source_name)
            tracks = None
        except Exception:
            # Not an outage report but a failure in our own handling (a bad
            # id, a DB error): still move on, but keep the traceback.
            log.warning("track fetch: %s failed for album %s; trying the "
                        "next source", source_name, album.get("id"),
                        exc_info=True)
            outages.append(source_name)
            tracks = None
        if tracks:
            if any(t.duration_s is None for t in tracks):
                tracks = _borrow_and_stamp(
                    sources, db, album, artist, tracks,
                    _duration_donors(sources, db, [*asked, source_name]),
                    deezer_catalog, outages)
            return tracks
        asked.append(source_name)

    return None


def _borrow_and_stamp(
    sources: SourceRegistry,
    db: Database,
    album: dict,
    artist: dict,
    tracks: list[RemoteTrack],
    donors: list[str],
    deezer_catalog: Optional[dict[str, int]],
    outages: list[str],
) -> list[RemoteTrack]:
    """_borrow_durations for a tracklist being fetched, then the stamp the
    duration backfill would write: durations_checked_at, when every source
    answered.

    Without the stamp, a freshly fetched tracklist that no source could
    complete stayed eligible for the backfill and the full sync's
    fill_durations, which asked every source again for an answer they had
    just given. With it, the album waits DURATION_RECHECK_DAYS like one the
    backfill checked.

    `outages` carries the sources that already failed while the tracklist
    itself was being looked for: a source that was down then was never
    asked as a donor either, so no stamp. Deezer counts as down when the
    artist's catalog -- the only way to resolve a Deezer id by title --
    could not be built for an album without one (as in
    _confirm_no_tracklist).
    """
    outages = list(outages)
    filled = _borrow_durations(sources, db, album, tracks, donors,
                               deezer_catalog, outages=outages)
    # Any enabled Deezer, not just a Deezer still among the donors: one
    # placed ahead of the winner in TRACK_SOURCE_PRIORITY was "asked" for
    # the tracklist with no id and no catalog -- no request -- and so is
    # excluded from the donors without ever having been consulted.
    deezer_unconsulted = ("deezer" in sources.ordered_sources()
                          and _deezer_unconsulted(album, artist, deezer_catalog))
    if not outages and not deezer_unconsulted and album.get("id") is not None:
        db.mark_durations_checked(album["id"])
    return filled


def _source_order(sources: SourceRegistry, db: Database,
                  setting: str) -> list[str]:
    """The source order a track lookup follows: `setting`
    (TRACK_SOURCE_PRIORITY or DURATION_SOURCE_PRIORITY), resolved LIVE so a
    settings-page edit applies to the next album, narrowed to the sources
    SOURCE_PRIORITY enables. Enabled sources `setting` leaves out are asked
    after the listed ones, in SOURCE_PRIORITY's order (all of them, when it
    is unset or names none): these settings ORDER sources, SOURCE_PRIORITY
    alone decides which are used. Dropping one here must not drop it from
    _confirm_no_tracklist, whose "no source has a tracklist" verdict keeps an
    album off the work list for TRACKS_RECHECK_DAYS.

    Separate from SOURCE_PRIORITY because the two jobs want different
    sources. Album metadata is best from Discogs; a tracklist is best from
    MusicBrainz (the earliest official release, nearly always with
    durations), and Discogs is the slowest source by far -- 60/min per IP --
    so asking it first for every tracklist spent the budget the discography
    listings are bound by. MEASURED 2026-10-02 on a test-stack full sync
    under the old Discogs-first order: Discogs saturated in every interval
    (10,092 requests in 40 minutes), while 3,388 album lookups -- every one
    with a Discogs id asked Discogs first -- drew on that same budget.
    """
    enabled = list(sources.ordered_sources())
    configured = settings.resolve_typed(db, setting) or []
    order = [name for name in configured if name in enabled]
    return order + [name for name in enabled if name not in order]


def _duration_donors(sources: SourceRegistry, db: Database,
                     exclude: list[str]) -> list[str]:
    """DURATION_SOURCE_PRIORITY minus the sources already asked for this
    album's tracklist (the winner, and any that had none)."""
    return [name for name in _source_order(sources, db, "DURATION_SOURCE_PRIORITY")
            if name not in exclude]


def _aligned(ours: list[RemoteTrack], theirs: list[RemoteTrack]) -> bool:
    """Do two tracklists describe the same sequence of tracks?

    Same length, and every title equal to its counterpart in order after
    normalize_title (case, accents, typography). Media and positions are NOT
    compared: a Discogs master split into vinyl sides and a MusicBrainz CD are
    the same twelve tracks in the same order.
    """
    if len(ours) != len(theirs):
        return False
    return all(normalize_title(a.title) == normalize_title(b.title)
               for a, b in zip(ours, theirs))


def _in_order(tracks: list[RemoteTrack]) -> list[RemoteTrack]:
    return sorted(tracks, key=lambda t: (t.medium_number, t.position))


def _borrow_durations(
    sources: SourceRegistry,
    db: Database,
    album: dict,
    tracks: list[RemoteTrack],
    donors: list[str],
    deezer_catalog: Optional[dict[str, int]],
    outages: Optional[list[str]] = None,
) -> list[RemoteTrack]:
    """Fill `tracks`' missing durations from the next sources that line up.

    MEASURED 2026-09-23: with discogs first in source order, OK Computer's
    Discogs master came back with 0 of 12 durations while MusicBrainz and
    Deezer had all 12. The first source to return tracks wins, so the album
    was stored with none -- and durations are what identity proof and
    Soularr's duration gate compare on.

    The winning tracklist keeps its structure and titles; only durations it
    lacks are filled, and only from a tracklist that `_aligned` accepts. A
    donor that fails is logged and skipped: it can only ever add information,
    never cost the tracklist already in hand. Returns new RemoteTrack objects;
    the inputs, which a source client may cache, are never modified.
    """
    ordered = _in_order(tracks)
    filled = [RemoteTrack(t.medium_number, t.position, t.title, t.duration_s)
              for t in ordered]
    for donor in donors:
        if all(t.duration_s is not None for t in filled):
            break
        try:
            # Strict: a donor that did not answer RAISES, rather than coming
            # back as None and reading like "no tracklist here". The caller
            # must be able to tell an outage from a verdict (`outages`).
            theirs = _fetch_tracks_from_source(
                sources, db, album, donor, deezer_catalog, strict=True)
        except Exception:
            log.warning("duration fill: %s failed for album %s; skipping it",
                        donor, album.get("id"), exc_info=True)
            if outages is not None:
                outages.append(donor)
            continue
        if not theirs:
            continue
        theirs = _in_order(theirs)
        if not _aligned(filled, theirs):
            continue
        for ours, other in zip(filled, theirs):
            if ours.duration_s is None and other.duration_s is not None:
                ours.duration_s = other.duration_s
    return filled


def backfill_album_durations(
    sources: SourceRegistry, db: Database, album: dict,
) -> int:
    """Fill one album's missing track durations in place. Returns how many.
    See _backfill_album, which also says whether every source answered."""
    return _backfill_album(sources, db, album)[0]


def _backfill_album(
    sources: SourceRegistry, db: Database, album: dict,
) -> tuple[int, bool]:
    """Fill one album's missing track durations in place. Returns how many.

    Uses exactly the alignment rule new syncs use (_borrow_durations over
    every source, in order), against the tracklist ALREADY stored -- which is
    never replaced: a backfill that re-synced would swap a wanted album's
    tracklist out from under the downloader. Stamps durations_checked_at
    whatever the outcome, so an album no source can help waits
    DURATION_RECHECK_DAYS before it is asked about again.

    Returns (tracks filled, every source answered). The stamp means "the
    sources were asked and this is their answer", so it is written ONLY when
    no source failed: an album seen during an outage stays unstamped and is
    retried next pass. Otherwise a bad hour at one source, part-way through a
    days-long full-library fill, would park every album it touched for 30
    days with nothing filled -- a failure recorded as a verdict.
    """
    ours = _stored_tracklist(db, album)
    borrowed = None
    outages: list[str] = []
    if _has_gaps(ours):
        borrowed = _borrow_durations(
            sources, db, album, ours,
            _source_order(sources, db, "DURATION_SOURCE_PRIORITY"), None,
            outages=outages)
    return _finish_backfill(db, album, ours, borrowed, outages)


def _stored_tracklist(db: Database, album: dict) -> list[RemoteTrack]:
    return [RemoteTrack(r["medium_number"], r["position"], r["title"], r["duration_s"])
            for r in db.get_album_track_rows(album["id"])]


def _has_gaps(tracks: list[RemoteTrack]) -> bool:
    """A non-empty tracklist with at least one track lacking a duration."""
    return bool(tracks) and any(t.duration_s is None for t in tracks)


def _finish_backfill(
    db: Database, album: dict, ours: list[RemoteTrack],
    borrowed: Optional[list[RemoteTrack]], outages: list[str],
) -> tuple[int, bool]:
    """The end of _backfill_album: write the durations `borrowed` (None when
    no source was asked) gained over the stored `ours`, and stamp
    durations_checked_at unless a source failed. Returns as _backfill_album."""
    filled = 0
    if borrowed is not None:
        fills = [(b.medium_number, b.position, b.duration_s)
                 for o, b in zip(_in_order(ours), borrowed)
                 if o.duration_s is None and b.duration_s is not None]
        filled = db.fill_track_durations(album["id"], fills)
    if not outages:
        db.mark_durations_checked(album["id"])
    return filled, not outages


def _sends_a_request(album: dict, source_name: str) -> bool:
    """Whether _fetch_tracks_from_source, given no Deezer catalog, would ask
    `source_name` anything about `album`. Without the id it asks by, it
    returns None with no request -- the "no tracklist" answer, which
    _borrow_durations skips. Must stay in step with that function; a source
    it does not know is assumed to send one."""
    if source_name == "deezer":
        return bool(album.get("deezer_album_id"))
    if source_name == "discogs":
        return bool(album.get("discogs_master_id") or album.get("discogs_release_id"))
    if source_name == "musicbrainz":
        return bool(album.get("mb_release_group_id"))
    return True


# Threads per lane in a source's stage of the _DurationPipeline. A lane is a
# connection; a second thread per lane has the next request ready while the
# first one's response or limiter floor is pending, so a lane never idles
# waiting for a thread. More only adds threads parked in the lane queue.
_PIPELINE_THREADS_PER_LANE = 2


@dataclasses.dataclass
class _DurationJob:
    """One album on its way through the _DurationPipeline."""
    album: dict
    ours: list[RemoteTrack]        # the stored tracklist, as read
    filled: list[RemoteTrack]      # ours plus what donors have lent so far
    donors: list[str]              # sources still to ask, in order
    done: Future
    report: Optional[SyncReport]
    outages: list[str] = dataclasses.field(default_factory=list)
    enqueued: float = 0.0
    queued_s: float = 0.0
    run_s: float = 0.0


class _DurationPipeline:
    """The duration fill with one worker pool PER SOURCE, for every
    sync_all_artists run that fills durations (durations-only, or a full sync
    with fill_durations).

    Through the shared album pool, each album took one thread for its whole
    fill and asked its donors one after another (_backfill_album). When one
    source was at its budget, the pool's threads piled up behind it and the
    other sources idled. MEASURED 2026-10-03 on the test stack: in the minutes
    Deezer held its 8/s budget the mirror fell to 220-734 requests/min, and
    reached 520-1,350/min in the others -- neither stayed saturated, and the
    run levelled off at ~15 albums/s whatever the worker count.

    Here an album is a job that moves between the sources' pools: it waits
    in the queue of the donor it needs next, holding no thread, so a
    saturated source accumulates queued jobs while the others keep working.
    Each pool has _PIPELINE_THREADS_PER_LANE threads per lane of its client.
    In a full sync the album pool's track fetches use the same clients: the
    lanes still cap the requests in flight and each lane's limiter its rate,
    so the extra threads only wait for a lane, they add no load.

    Same rules as _backfill_album, which this splits into stages: the same
    donor order (DURATION_SOURCE_PRIORITY, read when the album starts), one
    donor at a time through _borrow_durations (so `_aligned` decides, and a
    donor that fails is an outage), the next donor asked only while gaps
    remain, and _finish_backfill's write and outage-aware stamp. A donor
    that would send no request (_sends_a_request) is passed over without
    queueing, exactly as _borrow_durations would skip its None.
    """

    def __init__(self, sources: SourceRegistry, db: Database) -> None:
        self._sources = sources
        self._db = db
        self._pools: dict[str, ThreadPoolExecutor] = {}
        self._lock = threading.Lock()

    def _pool(self, source_name: str) -> ThreadPoolExecutor:
        with self._lock:
            pool = self._pools.get(source_name)
            if pool is None:
                client = getattr(self._sources, source_name, None)
                lanes = getattr(client, "lane_count", 1)
                pool = ThreadPoolExecutor(
                    max_workers=max(1, lanes) * _PIPELINE_THREADS_PER_LANE,
                    thread_name_prefix=f"dur-{source_name}")
                self._pools[source_name] = pool
            return pool

    def queued(self) -> dict[str, int]:
        """Jobs waiting for a thread, per source."""
        with self._lock:
            pools = dict(self._pools)
        return {name: pool._work_queue.qsize() for name, pool in pools.items()}

    def submit(self, album: dict, report: Optional[SyncReport] = None) -> Future:
        """Start `album`'s fill. The future's result is _backfill_album's
        (tracks filled, every source answered); a failure is logged and
        reads (0, False), as _fill_artist_durations counts it."""
        job = _DurationJob(album=album, ours=[], filled=[], donors=[],
                           done=Future(), report=report)
        try:
            job.ours = _stored_tracklist(self._db, album)
            if _has_gaps(job.ours):
                job.filled = _in_order(job.ours)
                # A copy: the job pops donors off as it asks them.
                job.donors = list(_source_order(
                    self._sources, self._db, "DURATION_SOURCE_PRIORITY"))
            self._advance(job)
        except Exception:
            self._fail(job)
        return job.done

    def _advance(self, job: _DurationJob) -> None:
        """Queue the job on its next donor's pool, or finish it."""
        while job.donors and _has_gaps(job.filled):
            donor = job.donors.pop(0)
            if not _sends_a_request(job.album, donor):
                continue
            job.enqueued = time.monotonic()
            self._pool(donor).submit(self._ask, job, donor)
            return
        borrowed = job.filled if _has_gaps(job.ours) else None
        result = _finish_backfill(self._db, job.album, job.ours, borrowed,
                                  job.outages)
        self._record(job)
        job.done.set_result(result)

    def _ask(self, job: _DurationJob, donor: str) -> None:
        started = time.monotonic()
        job.queued_s += started - job.enqueued
        try:
            job.filled = _borrow_durations(
                self._sources, self._db, job.album, job.filled, [donor], None,
                outages=job.outages)
            job.run_s += time.monotonic() - started
            self._advance(job)
        except Exception:
            self._fail(job)

    def _fail(self, job: _DurationJob) -> None:
        log.exception("fill durations failed for album %s", job.album.get("id"))
        if not job.done.done():
            self._record(job)
            job.done.set_result((0, False))

    def _record(self, job: _DurationJob) -> None:
        """The album as one task in the report's dur_* stats."""
        if job.report is None:
            return
        with _POOL_TIMING_LOCK:
            job.report.dur_tasks += 1
            job.report.dur_queued_s += job.queued_s
            job.report.dur_run_s += job.run_s

    def shutdown(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
        for pool in pools:
            pool.shutdown(wait=True)


def _fill_artist_durations(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    track_scope: str,
    *,
    executor: Optional[ThreadPoolExecutor] = None,
    report: Optional[SyncReport] = None,
    pipeline: Optional[_DurationPipeline] = None,
) -> tuple[int, int]:
    """The full sync's fill_durations step for one artist. Returns (tracks
    filled, albums left unstamped because a source did not answer).

    A sync fetches tracks only for albums that have none, so it never touches
    the durations of an existing tracklist -- and most stored tracks have none
    (rows synced before m029 are never re-synced). This runs the backfill's
    in-place fill (backfill_album_durations) over the artist's albums in
    `track_scope` that have gaps and were not checked within
    DURATION_RECHECK_DAYS. Albums go through the shared album pool when there
    is one, so the per-source rate limiters bound it like any track fetch --
    or through `pipeline`'s per-source pools when given (sync_all_artists
    passes one). One
    album's failure is logged and skipped; it never fails the artist.
    """
    albums = db.albums_needing_durations_for_artist(artist_id, track_scope)
    if not albums:
        return 0, 0

    def _one(album: dict) -> tuple[int, bool]:
        try:
            return _backfill_album(sources, db, album)
        except Exception:
            log.exception("fill durations failed for album %s", album.get("id"))
            return 0, False

    if pipeline is not None:
        results = [f.result() for f in as_completed(
            [pipeline.submit(a, report) for a in albums])]
    elif executor is None:
        results = [_one(album) for album in albums]
    else:
        results = [f.result() for f in as_completed(
            [_submit_timed(executor, report, _one, a) for a in albums])]
    return (sum(n for n, _ in results),
            sum(1 for _, answered in results if not answered))


def fill_durations_only(
    sources: SourceRegistry,
    db: Database,
    artist: dict,
    track_scope: str,
    *,
    album_executor: Optional[ThreadPoolExecutor] = None,
    pipeline: Optional[_DurationPipeline] = None,
) -> SyncReport:
    """A full sync's durations-only pass for one artist: the fill_durations
    step and nothing else.

    No metadata, discography listing, album upsert, track fetch, dedupe,
    artwork or similar-artists work, and synced_at is left alone -- nothing
    was synced. The fill reads the albums and tracklists already stored and
    asks each source only by the ids those albums carry, so it needs none of
    that: in prod's 2026-10-02 full sync, listings were 71% of artist-worker
    time and artwork 23%, all of it spent again by a sync run just to fill
    durations.

    Same albums, rules and stamps as fill_durations inside a sync
    (_fill_artist_durations): albums in `track_scope` with a track lacking a
    duration, not checked within DURATION_RECHECK_DAYS; stamped only when
    every source answered. `pipeline`, when given, runs the albums through
    per-source pools instead of `album_executor` (_DurationPipeline).
    """
    report = SyncReport(artist_name=artist["name"])
    with _phase(report, "durations"):
        (report.durations_filled,
         report.durations_unreachable) = _fill_artist_durations(
            sources, db, artist["id"], track_scope,
            executor=album_executor, report=report, pipeline=pipeline)
    return report


def backfill_wanted_durations(
    sources: SourceRegistry, db: Database, batch: int,
) -> tuple[int, int]:
    """One pass of the duration backfill over up to `batch` wanted albums.

    Returns (albums looked at, tracks filled). One album's failure is logged
    and the pass goes on; the album is left unstamped, so it is retried next
    pass rather than parked for DURATION_RECHECK_DAYS on an error that said
    nothing about it.
    """
    albums_seen = tracks_filled = unreachable = 0
    for album in db.albums_needing_durations(batch):
        albums_seen += 1
        try:
            filled, answered = _backfill_album(sources, db, album)
            tracks_filled += filled
            unreachable += 0 if answered else 1
        except Exception:
            unreachable += 1
            log.exception("duration backfill failed for album %s", album.get("id"))
    if albums_seen:
        log.info("duration backfill: %d album(s) checked, %d track duration(s) filled%s",
                 albums_seen, tracks_filled,
                 f", {unreachable} left for a source outage" if unreachable else "")
    return albums_seen, tracks_filled


def fill_just_wanted(
    sources: SourceRegistry, db: Database, album_ids: list[int],
) -> tuple[int, int]:
    """Fill albums that have just been queued (wanted), ahead of the backlog.

    The duration backfill otherwise reaches an album only when its turn in
    the queue-ordered backlog comes round -- after the downloader may already
    have searched for it, with no durations for its duration gate to compare.
    Of `album_ids`, each album still eligible (db.wanted_albums_to_fill):

    - with NO tracklist: fetch one, as the sync would. The fetch fills
      durations itself (_borrow_durations), and an album no source has a
      tracklist for is recorded as such (m048) rather than asked forever.
      Deezer is asked only by the album's own Deezer id here -- there is no
      artist catalog to resolve one by title -- so an album without one is
      never recorded tracklist-less from this path; the next sync decides.
    - with a tracklist missing durations: fill them in place
      (_backfill_album), stamping durations_checked_at unless a source was
      down.

    Returns (albums looked at, tracks filled; a fetched tracklist counts its
    tracks). One album's failure is logged and the rest go on.
    """
    albums_seen = filled_total = 0
    for album in db.wanted_albums_to_fill(album_ids):
        albums_seen += 1
        try:
            if album.get("tracks_synced_at") is None:
                artist = db.get_artist(album["artist_id"])
                if artist and _fetch_one_album_tracks(
                        sources, db, artist, album, None):
                    filled_total += len(db.get_album_track_rows(album["id"]))
            else:
                filled_total += _backfill_album(sources, db, album)[0]
        except Exception:
            log.exception("just-wanted fill failed for album %s", album.get("id"))
    if albums_seen:
        log.info("duration fill: %d just-wanted album(s) checked, %d track(s) "
                 "filled", albums_seen, filled_total)
    return albums_seen, filled_total


def _fetch_tracks_from_source(
    sources: SourceRegistry,
    db: Database,
    album: dict,
    source_name: str,
    deezer_catalog: Optional[dict[str, int]],
    strict: bool = False,
) -> Optional[list[RemoteTrack]]:
    """One source's tracklist for `album`, or None. Stores any newly resolved
    deezer_album_id on the album row (see _fetch_tracks_for_album).

    `strict=True` raises SourceUnavailable when the source did not answer,
    instead of returning None as for "no such tracklist"."""
    album_id = album["id"]
    tracks: Optional[list[RemoteTrack]] = None
    if source_name == "deezer":
        deezer_album_id = album.get("deezer_album_id")
        if not deezer_album_id and deezer_catalog is not None:
            normalized = album_key(album["title"])
            deezer_album_id = deezer_catalog.get(normalized)
            if deezer_album_id:
                db.update_album_source_id(
                    album_id, "deezer_album_id", deezer_album_id,
                )
        if deezer_album_id:
            tracks = sources.deezer.fetch_tracks(int(deezer_album_id), strict=strict)

    elif source_name == "discogs":
        # The master's merged tracklist is preferred. A standalone
        # release has no master at all, and a master can still come back
        # empty, so the release page is the fallback in both cases —
        # without it those albums produced no tracks and, because no
        # request was ever made, no failure to log either.
        master_id = album.get("discogs_master_id")
        if master_id:
            tracks = sources.discogs.fetch_tracks(int(master_id), strict=strict)
        release_id = album.get("discogs_release_id")
        if not tracks and release_id:
            tracks = sources.discogs.fetch_tracks_for_release(
                int(release_id), strict=strict,
            )

    elif source_name == "musicbrainz":
        mb_rg_id = album.get("mb_release_group_id")
        if mb_rg_id:
            tracks = sources.musicbrainz.fetch_tracks(mb_rg_id, strict=strict)

    return tracks or None


def _confirm_no_tracklist(
    sources: SourceRegistry,
    db: Database,
    album: dict,
    artist: Mapping,
    deezer_catalog: Optional[dict[str, int]],
) -> Optional[list[RemoteTrack]]:
    """Second, strict pass for an album the track fetch came back empty for.

    The fetch itself is non-strict: a source that did not answer reads as "no
    tracklist" and the next source is tried, which is right for finding one
    but cannot tell an outage from a verdict. This asks every source again,
    strictly. A tracklist found now (the first miss was transient) is
    returned for the caller to save. Otherwise, if EVERY source answered,
    the album is stamped tracks_checked_at (m048) and drops out of the work
    list and the synced_at completeness check for TRACKS_RECHECK_DAYS. An
    outage stamps nothing, so the album is asked again next sync.

    A source with no id for the album has nothing to be asked and counts as
    answered -- except Deezer when the catalog that resolves its id by title
    could not be built: then Deezer was never consulted, which is an outage.

    Cost: one extra round per tracklist-less album per recheck window, where
    before it was one round per sync forever. Albums with no source id at
    all cost no request. _fetch_one_album_tracks calls this only when the
    fetch met an outage; when every source answered the fetch, its "no
    tracklist" is the verdict already (_record_no_tracklist).
    """
    if _deezer_unconsulted(album, artist, deezer_catalog):
        return None
    asked: list[str] = []
    for source_name in _source_order(sources, db, "TRACK_SOURCE_PRIORITY"):
        try:
            tracks = _fetch_tracks_from_source(
                sources, db, album, source_name, deezer_catalog, strict=True)
        except Exception:
            log.info("track check: %s did not answer for album %s; "
                     "not recording a verdict", source_name, album.get("id"))
            return None
        if tracks:
            if any(t.duration_s is None for t in tracks):
                tracks = _borrow_and_stamp(
                    sources, db, album, artist, tracks,
                    _duration_donors(sources, db, [*asked, source_name]),
                    deezer_catalog, [])
            return tracks
        asked.append(source_name)
    _record_no_tracklist(db, album, artist, deezer_catalog)
    return None


def _deezer_unconsulted(album: Mapping, artist: Mapping,
                        deezer_catalog: Optional[dict[str, int]]) -> bool:
    """Deezer was never asked about `album`: the artist has a Deezer id,
    but the album has none and there is no catalog to resolve one by title.
    An outage, never a verdict."""
    return bool(deezer_catalog is None and artist.get("deezer_id")
                and not album.get("deezer_album_id"))


def _record_no_tracklist(db: Database, album: Mapping, artist: Mapping,
                         deezer_catalog: Optional[dict[str, int]]) -> None:
    """Every source answered and none has a tracklist: stamp
    tracks_checked_at (m048), so the album leaves the work list and the
    synced_at completeness check for TRACKS_RECHECK_DAYS -- unless Deezer
    was never consulted."""
    if _deezer_unconsulted(album, artist, deezer_catalog):
        return
    log.info("track check: no source has a tracklist for %r (album %s); "
             "not asking again for %d days", album.get("title"),
             album.get("id"), TRACKS_RECHECK_DAYS)
    db.mark_tracks_checked(album["id"])


def _fetch_one_album_tracks(
    sources: SourceRegistry,
    db: Database,
    artist: dict,
    album: dict,
    deezer_catalog: Optional[dict[str, int]],
) -> bool:
    """Fetch and persist tracks for a single album. Returns True if saved.

    Swallows and logs every error so one bad album never aborts the
    surrounding batch. This matters now that albums are fetched
    concurrently: an exception escaping here would surface via
    future.result() and break the result tally for the whole artist.
    """
    try:
        outages: list[str] = []
        tracks = _fetch_tracks_for_album(
            sources, db, album, artist, deezer_catalog, outages=outages,
        )
        if not tracks and outages:
            # A source did not answer: ask every source again, strictly. A
            # transient miss may answer now; an outage still stamps nothing.
            tracks = _confirm_no_tracklist(
                sources, db, album, artist, deezer_catalog)
        elif not tracks:
            # Every source answered the fetch itself, strictly, with no
            # tracklist. That IS the verdict: asking them all again (as
            # before) cost each tracklist-less album a second round,
            # Discogs' scarce budget included.
            _record_no_tracklist(db, album, artist, deezer_catalog)
        if not tracks:
            return False
        if not db.save_tracks(album["id"], [x.as_row() for x in tracks]):
            # Merged away mid-fetch by a twin's cross-artist dedupe; the
            # survivor carries the release. Not a source failure.
            log.info("album %s (%r) was merged away before its tracks "
                     "landed; dropping them", album["id"], album["title"])
            return False
        return True
    except Exception:
        log.exception(
            "track fetch failed: %s — %s",
            artist["name"], album["title"],
        )
        return False


def _fetch_tracks_for_artist(
    sources: SourceRegistry,
    db: Database,
    artist: dict,
    missing: list[dict],
    deezer_catalog: Optional[dict[str, int]],
    *,
    executor: Optional[ThreadPoolExecutor] = None,
    report: Optional[SyncReport] = None,
) -> int:
    """Fetch tracks for all missing albums of an artist. Returns count fetched.
    `report`, when given, accumulates the shared pool's queue/run times.

    Albums are fetched concurrently rather than one at a time. Track
    fetching is the proxy-bound bottleneck (one or two rate-limited HTTP
    round-trips per album), so serial per-album fetching left most of the
    proxy's IPs idle whenever an artist had many missing albums.

    When `executor` is supplied (the bulk-sync path), this artist's albums
    are submitted into that SHARED pool, so total track-fetch concurrency is
    bounded globally across all artists — a single prolific artist saturates
    the proxy instead of trickling its albums out one per rate-limit tick.
    When it is None (the single-artist API paths), a short-lived local pool
    bounded by default_parallel_artists() is used.

    Concurrent album fetches are safe: each pool thread gets its own SQLite
    connection, and the DB write paths (save_tracks, update_album_source_id)
    serialize on the Database write lock. Oversubscribing threads past the
    rate-limit ceiling is harmless — the per-source RateLimiter serializes
    globally, so surplus threads simply queue in acquire().
    """
    todo = [a for a in missing if not a.get("tracks_synced_at")]
    if not todo:
        return 0

    # One album and no shared pool: run inline — a pool would be pure
    # overhead for a single fetch.
    if executor is None and len(todo) == 1:
        return int(_fetch_one_album_tracks(
            sources, db, artist, todo[0], deezer_catalog,
        ))

    def _submit(ex: ThreadPoolExecutor) -> int:
        futures = [
            _submit_timed(
                ex, report, _fetch_one_album_tracks,
                sources, db, artist, album, deezer_catalog,
            )
            for album in todo
        ]
        return sum(1 for f in as_completed(futures) if f.result())

    if executor is not None:
        return _submit(executor)

    workers = _clamp_workers(min(len(todo), default_parallel_artists(db)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="trk") as ex:
        return _submit(ex)


# ---------------------------------------------------------------------------
# Track-only fetch (no album list re-sync)
# ---------------------------------------------------------------------------


def fetch_tracks_only_for_artist(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    *,
    track_scope: str = "missing",
    album_executor: Optional[ThreadPoolExecutor] = None,
) -> int:
    """
    Fetch tracks for an artist's albums (selected by `track_scope`) that
    don't have tracks yet, WITHOUT re-paginating their discography from any
    source.

    `album_executor` is the shared album pool, when the caller has one; None
    builds a short-lived pool for this artist alone (see
    `_fetch_tracks_for_artist`).

    `track_scope` is one of "missing" (monitored/unowned, the default),
    "owned", or "all" — see db.get_track_candidates.

    The Deezer catalog is only built lazily, and only if at least one album
    is missing both a deezer_album_id and (already has) no tracks. This
    avoids the expensive full Deezer pagination when all albums already
    have either a deezer_album_id set or tracks via another source.
    """
    artist = db.get_artist(artist_id)
    if not artist:
        raise ValueError(f"artist {artist_id} not found")
    if artist.get("blocked"):
        # No source may be asked about a blocked artist -- and its albums are
        # filesystem rows anyway, with no id to fetch tracks against.
        log.info("skipping track fetch for blocked artist %s", artist_id)
        return 0

    missing = db.get_albums_needing_tracks(artist_id, track_scope)
    if not missing:
        return 0

    # Lazily build the Deezer catalog only if needed: any album missing
    # tracks AND missing deezer_album_id, when the artist has a deezer_id.
    deezer_catalog: Optional[dict[str, int]] = None
    if artist.get("deezer_id") and any(
        not a.get("deezer_album_id") for a in missing
    ):
        try:
            deezer_catalog = sources.deezer.build_catalog(artist["deezer_id"])
        except Exception:
            log.exception("deezer catalog build failed for %s", artist["name"])
            deezer_catalog = None

    fetched = _fetch_tracks_for_artist(
        sources, db, artist, missing, deezer_catalog,
        executor=album_executor,
    )
    # Newly landed tracks may expose same-release duplicates to collapse.
    _dedupe_artist_safe(db, artist_id)
    return fetched


# ---------------------------------------------------------------------------
# Per-artist sync
# ---------------------------------------------------------------------------


def _meta_is_fresh(artist: Mapping, refresh_days: int) -> bool:
    """Whether the artist's images/bio were refreshed within the window.
    Unparseable or missing stamps count as stale."""
    raw = artist.get("meta_synced_at")
    if not raw:
        return False
    try:
        stamp = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - stamp < timedelta(days=refresh_days)


def _fetch_artist_meta(sources: SourceRegistry, db: Database, artist: Mapping) -> None:
    """Refresh an artist's presentation metadata (images, bio) if stale.

    Deezer supplies the images (the best free artist-image source);
    Discogs fills image gaps and provides the bio when SEEKR_BIO_SOURCE is
    'discogs' (the default — the profile rides along free with the image
    call); 'lastfm' swaps in the wiki bio at one extra call. Refresh is
    gated on meta_synced_at being older than SEEKR_META_REFRESH_DAYS —
    except for a bio-source switch: when the stored bio didn't come from
    the configured source, the bio alone is re-fetched immediately (images
    stay gated), so flipping SEEKR_BIO_SOURCE takes effect on the next
    sync instead of waiting out the window. A bio-only pass deliberately
    does NOT move meta_synced_at: re-stamping would keep pushing the image
    refresh out forever for artists the configured source has no bio for.

    Failures only log — metadata is presentation-only and must never block
    or fail a discography sync. If every consulted source failed at the
    transport level, nothing is written (no stamp), so the next sync
    retries; otherwise results are stored and stamped even when a source
    legitimately had nothing, so empty-handed artists aren't re-probed on
    every sync.
    """
    refresh_days = settings.resolve_typed(db, "SEEKR_META_REFRESH_DAYS") or 30
    bio_source = settings.resolve_typed(db, "SEEKR_BIO_SOURCE") or "discogs"

    fresh = _meta_is_fresh(artist, refresh_days)
    bio_pending = bio_source != "off" and artist.get("bio_source") != bio_source
    if fresh and not bio_pending:
        return
    need_images = not fresh
    need_bio = bio_source != "off"

    thumb = image = bio = bio_from = None
    answered = 0  # sources that responded (even with nothing)
    consulted = 0

    if need_images and artist.get("deezer_id"):
        consulted += 1
        try:
            meta = sources.deezer.get_artist_meta(artist["deezer_id"])
        except Exception:
            log.exception("deezer meta fetch failed for %s", artist["name"])
            meta = None
        if meta is not None:
            answered += 1
            thumb, image = meta.thumb, meta.image

    # Discogs is worth a call when it's the bio source, or when Deezer left
    # image gaps to fill.
    if artist.get("discogs_id") and (
        (need_bio and bio_source == "discogs")
        or (need_images and not (thumb and image))
    ):
        consulted += 1
        try:
            meta = sources.discogs.get_artist_meta(artist["discogs_id"])
        except Exception:
            log.exception("discogs meta fetch failed for %s", artist["name"])
            meta = None
        if meta is not None:
            answered += 1
            if need_images:
                # Bio-only passes leave images alone — a Discogs picture
                # must not displace a fresher Deezer one out of turn.
                thumb = thumb or meta.thumb
                image = image or meta.image
            if need_bio and bio_source == "discogs" and meta.bio:
                bio, bio_from = meta.bio, "discogs"

    if need_bio and bio_source == "lastfm":
        consulted += 1
        try:
            text = sources.lastfm.artist_bio(
                mbid=artist.get("mb_id"),
                # The stored name keeps the Discogs "(2)" disambiguation
                # suffix, which Last.fm doesn't know — strip it for the
                # name-based lookup (mirrors the cross-ref resolution).
                name=strip_disambiguation(artist["name"]),
            )
        except Exception:
            log.exception("lastfm bio fetch failed for %s", artist["name"])
            text = None
        # None can mean transport failure OR no bio; Last.fm pages without
        # wiki text are common, so count it as answered either way — the
        # next refresh window retries.
        answered += 1
        if text:
            bio, bio_from = text, "lastfm"

    if consulted and not answered:
        log.warning(
            "artist meta fetch got no answer from any source for %s; "
            "leaving meta_synced_at unstamped for retry", artist["name"],
        )
        return

    db.update_artist_meta(
        artist["id"],
        thumb=thumb,
        image=image,
        profile=bio,
        bio_source=bio_from,
        touch_synced=need_images,
    )


def _dedupe_artist_safe(db: Database, artist_id: int) -> int:
    """Collapse any same-release duplicate albums this sync's freshly fetched
    tracks just made detectable. Returns the number of rows removed.

    Gated by SEEKR_DEDUPE_ALBUMS (default on) and best-effort: a dedup failure
    must never block the synced_at stamp, so it logs and returns 0. Cheap when
    there's nothing to do — one tracks read per artist (see db.dedupe_artist).

    Runs across same-named artist rows unless SEEKR_DEDUPE_ACROSS_SAME_NAMED is
    off. Syncing a twin is precisely when its copy of a release the other row
    already holds becomes visible, so this is the moment to collapse it —
    otherwise the duplicate persists at owned = 0 and every artist-level want
    re-targets it. The victim's alias is recorded under its own artist, so the
    twin's next sync redirects rather than re-creating the row. It has its own
    switch because it deletes rows belonging to an artist this sync is not even
    for, and that is worth being able to stop without also giving up the
    per-artist dedup.
    """
    if not settings.resolve_typed(db, "SEEKR_DEDUPE_ALBUMS"):
        return 0
    across = settings.resolve_typed(db, "SEEKR_DEDUPE_ACROSS_SAME_NAMED")
    try:
        plans = db.dedupe_artist(artist_id, across_same_named=across)
    except Exception:
        log.exception("album dedup failed for artist %d", artist_id)
        return 0
    removed = sum(len(p["victims"]) for p in plans)
    for p in plans:
        # Name the artist each victim came from: a cross-twin merge deletes a
        # row belonging to an artist this sync was not even for, and that must
        # not be invisible in the log.
        log.info(
            "dedupe: merged %s into %r (artist %d)",
            ["%r (artist %d)" % (v["title"], v["artist_id"]) for v in p["victims"]],
            p["survivor"]["title"], p["survivor"]["artist_id"],
        )
    return removed


def _warm_art_for_artist(db: Database, artist_id: int) -> int:
    """Download the artist's images and every album cover into the
    persistent art cache, so one sync leaves the whole library's artwork
    stored locally — the UI never depends on a source URL staying alive.

    Idempotent and incremental: already-cached images and fresh negative
    markers are skipped on disk, so after the first pass only new albums
    cost a download. MB-only albums without a source thumb are tried
    against the Cover Art Archive (the same URL the album-art route
    serves); its misses are negative-cached so they aren't re-probed every
    sync. Gated by SEEKR_ART_CACHE; never raises past the caller's guard.
    """
    if not settings.resolve_typed(db, "SEEKR_ART_CACHE"):
        return 0
    artist = db.get_artist(artist_id)
    if not artist:
        return 0
    covers: list[Optional[str]] = []
    for album in db.get_albums_for_artist(artist_id):
        url = album.get("thumb")
        if not url and album.get("mb_release_group_id"):
            url = art_cache.caa_release_group_url(album["mb_release_group_id"])
        covers.append(url)
    # Each class is recompressed to what the UI renders it at (38px album
    # rows vs the 116px hero) — see the art_cache module docstring.
    cache = art_cache.cache_for(db)
    fetched = cache.warm(
        [artist.get("thumb"), artist.get("image")],
        max_edge=art_cache.ARTIST_MAX_EDGE,
    )
    fetched += cache.warm(covers, max_edge=art_cache.COVER_MAX_EDGE)
    if fetched:
        log.info("art cache: stored %d new image(s) for %s",
                 fetched, artist["name"])
    return fetched


def fetch_similar_for_artist(
    sources: SourceRegistry, artist: Mapping, count: int,
) -> list[dict]:
    """The merged Last.fm + ListenBrainz similar-artist list for one library
    artist, best first — the same union the similar-artist importers use, but
    fetch-only (no adds). Last.fm is seeded by name, ListenBrainz by the
    artist's stored MusicBrainz id (skipped when absent). Returns ranked
    ``[{name, mbid}]``; every source failing degrades to an empty list."""
    name = (artist.get("name") or "").strip()
    if not name:
        return []
    try:
        lastfm_artists = sources.lastfm.similar_artists(name, count)
    except Exception:
        log.exception("Last.fm similar_artists failed for %r", name)
        lastfm_artists = []
    mbid = (artist.get("mb_id") or "").strip() or None
    lb_artists = _listenbrainz_similar(sources, mbid, count, 0)
    return _merge_similar_lists(lastfm_artists, lb_artists, count)


def _refresh_similar_safe(
    sources: SourceRegistry, db: Database, artist_id: int,
) -> int:
    """Refresh one artist's persisted similar-artist edges after a sync so the
    Related Artists lists stay current. Returns the number of edges stored.

    Gated by SEEKR_BUILD_SIMILAR_GRAPH (default on) and best-effort: a fetch
    failure must never block the synced_at stamp, so it logs and returns 0.
    Skips artists whose edges are still fresh (younger than
    SEEKR_SIMILAR_TTL_DAYS), so a re-sync inside the window costs no API calls.
    An artist the sources return nothing for keeps any edges it already had
    and is stamped as fetched either way (see replace_artist_similar), so it
    isn't re-fetched every sync — it ages out with the TTL like any other.
    """
    if not settings.resolve_typed(db, "SEEKR_BUILD_SIMILAR_GRAPH"):
        return 0
    try:
        ttl_days = settings.resolve_typed(db, "SEEKR_SIMILAR_TTL_DAYS")
        if not db.artist_similar_stale(artist_id, ttl_days):
            return 0
        artist = db.get_artist(artist_id)
        if not artist:
            return 0
        count = settings.resolve_typed(db, "SEEKR_SIMILAR_COUNT")
        neighbors = fetch_similar_for_artist(sources, artist, count)
        db.replace_artist_similar(artist_id, neighbors)
        return len(neighbors)
    except Exception:
        log.exception("similar-graph refresh failed for artist %d", artist_id)
        return 0


def _collect_discographies(
    sources: SourceRegistry, db: Database, artist: Mapping,
) -> list[tuple[str, str, object, float]]:
    """Every configured source's album listing for `artist`, fetched
    concurrently.

    Returns ``(source, source_artist_id, outcome, seconds)`` in upsert order --
    Discogs, MusicBrainz, Deezer -- where outcome is ``(records, catalog)``
    (catalog is the Deezer title->id map, else None) or the exception the
    collector raised, for the caller to record against that source alone;
    seconds is how long that listing took.

    Concurrent because the three sources have independent rate limiters:
    fetched one after another, an artist's MB and Deezer pages waited behind
    every Discogs page (60/min/IP, the slowest floor), so a single-artist
    sync -- an add, the artist page's button -- took the SUM of the three
    listings instead of the longest. Only the network work runs here; the
    collectors never touch the database (known_types is read up front), and
    the caller's upserts stay serial and in order. The first job runs on the
    calling thread, so a one-source artist spawns nothing.
    """
    jobs: list[tuple[str, str, Callable[[], tuple]]] = []
    if artist.get("discogs_id"):
        # Types already resolved for this artist, so a master's type lookup
        # is paid once per album instead of on every sync.
        known = db.discogs_known_types(artist["id"])
        jobs.append(("discogs", str(artist["discogs_id"]), lambda: (
            _collect_discogs(sources, artist["discogs_id"], known_types=known),
            None)))
    if artist.get("mb_id"):
        jobs.append(("musicbrainz", str(artist["mb_id"]), lambda: (
            _collect_musicbrainz(sources, artist["mb_id"]), None)))
    if artist.get("deezer_id"):
        jobs.append(("deezer", str(artist["deezer_id"]),
                     lambda: _collect_deezer(sources, artist["deezer_id"])))

    def _run(job: Callable[[], tuple]) -> tuple[object, float]:
        started = time.monotonic()
        try:
            out = job()
        except Exception as exc:  # recorded per source by the caller
            out = exc
        return out, time.monotonic() - started

    if len(jobs) <= 1:
        outcomes = [_run(fn) for _, _, fn in jobs]
    else:
        with ThreadPoolExecutor(max_workers=len(jobs) - 1,
                                thread_name_prefix="disc") as ex:
            futures = [ex.submit(_run, fn) for _, _, fn in jobs[1:]]
            outcomes = [_run(jobs[0][2])] + [f.result() for f in futures]
    return [(name, said, out, secs)
            for (name, said, _), (out, secs) in zip(jobs, outcomes)]


def sync_artist(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    *,
    fetch_tracks: bool = True,
    track_scope: str = "missing",
    album_executor: Optional[ThreadPoolExecutor] = None,
    fill_durations: bool = False,
    duration_pipeline: Optional[_DurationPipeline] = None,
) -> SyncReport:
    """
    Sync one artist's full discography across all configured sources, then
    optionally fetch tracks for its albums missing them.

    `fill_durations` then fills the durations of the artist's stored
    tracklists (_fill_artist_durations): through `duration_pipeline` when
    the caller has one (sync_all_artists does), else `album_executor`.

    `track_scope` selects which albums get tracks: "missing" (monitored/
    unowned, the default), "owned", or "all". It only widens what we attempt
    to fetch — the synced_at completeness check below stays "missing"-only
    (see the artist_needs_track_sync call) so that an owned album with no
    tracks available from any source can't permanently block synced_at and
    break the --skip-synced-within filter.

    `artist_id` is the local DB primary key. Each source is consulted only
    if the corresponding cross-reference ID is populated on the artist row
    (discogs_id, mb_id, deezer_id). Artists anchored on a single source
    will simply skip the others — sync isn't an error in that case.
    """
    artist = db.get_artist(artist_id)
    if not artist:
        raise ValueError(f"artist {artist_id} not found")

    report = SyncReport(artist_name=artist["name"])

    if artist.get("blocked"):
        # The operator blocked this name/id: it has no discography here by
        # design. An empty report rather than a raise keeps every caller
        # working unchanged (the per-artist button, the full sync, the empty
        # sweep, an importer's initial sync), and NOT stamping synced_at keeps
        # the row honestly "never synced" -- so unblocking it later leaves it
        # eligible for a real first sync.
        log.info("skipping blocked artist %s (%s)", artist["name"], artist_id)
        return report

    # ----- Presentation metadata (images, bio) -----
    # Staleness-gated and best-effort: its failures log inside and never
    # reach report.errors, so metadata trouble can't block the synced_at
    # stamp or fail an add's initial sync.
    with _phase(report, "meta"):
        _fetch_artist_meta(sources, db, artist)

    # ----- Discographies -----
    # Each source is consulted only if the artist carries its id: an artist
    # anchored on MB or Deezer may have no Discogs cross-reference yet, and
    # that is a skip, not an error. The listings are fetched concurrently
    # (see _collect_discographies); the upserts below stay serial and in
    # this fixed order.
    deezer_catalog: Optional[dict[str, int]] = None
    with _phase(report, "listings"):
        collected = _collect_discographies(sources, db, artist)
    for source_name, source_artist_id, outcome, secs in collected:
        report.timings[f"list_{source_name}"] = secs
        try:
            if isinstance(outcome, BaseException):
                raise outcome
            records, catalog = outcome
            with _phase(report, "upsert"):
                db.upsert_albums(
                    artist_id, records, source_artist_id=source_artist_id,
                )
        except Exception as exc:
            log.exception("%s sync failed for %s", source_name, artist["name"])
            report.errors.append(f"{source_name}: {exc}")
            continue
        report.albums_synced += len(records)
        if source_name == "deezer":
            deezer_catalog = catalog
        elif source_name == "musicbrainz" and not records:
            # A real artist with a valid mb_id virtually always has at least
            # one release group. Zero here is a strong signal of a config or
            # API-shape bug (e.g. a server-side type filter MB doesn't
            # accept), so surface it loudly rather than letting it look like
            # success.
            log.warning(
                "MB returned 0 release groups for %s (mb_id=%s) — "
                "verify list_albums query shape",
                artist["name"], artist["mb_id"],
            )

    # Re-load artist after possible updates, and fetch tracks. The
    # synced_at stamp is deliberately placed AFTER track fetching so it
    # reflects "fully synced" rather than "album list pulled" — the
    # --skip-synced-within filter depends on this invariant.
    fully_complete = True
    if fetch_tracks:
        with _phase(report, "tracks"):
            refreshed = db.get_artist(artist_id) or artist
            missing = db.get_albums_needing_tracks(artist_id, track_scope)
            report.tracks_fetched = _fetch_tracks_for_artist(
                sources, db, refreshed, missing, deezer_catalog,
                executor=album_executor, report=report,
            )
        # Re-check: did we leave any monitored albums without tracks?
        # If so, this sync isn't actually "complete" and we shouldn't
        # stamp synced_at — leaving it null/stale means the next pass
        # of --skip-synced-within will pick this artist up.
        if db.artist_needs_track_sync(artist_id):
            fully_complete = False
        # Now that tracks have landed, collapse any same-release duplicates
        # the new tracklists exposed (e.g. a Deezer "...EP" vs a MusicBrainz
        # plain title with an identical tracklist).
        with _phase(report, "dedupe"):
            report.albums_deduped = _dedupe_artist_safe(db, artist_id)
        if fill_durations:
            with _phase(report, "durations"):
                (report.durations_filled,
                 report.durations_unreachable) = _fill_artist_durations(
                    sources, db, artist_id, track_scope,
                    executor=album_executor, report=report,
                    pipeline=duration_pipeline)

    # ----- Artwork cache warming -----
    # After the album upserts so new covers are included. Best-effort like
    # the meta fetch: a warming failure must never block the synced_at
    # stamp (the cache retries organically on the next sync / page view).
    try:
        with _phase(report, "art"):
            report.art_fetched = _warm_art_for_artist(db, artist_id)
    except Exception:
        log.exception("art cache warming failed for %s", artist["name"])

    # ----- Related-artists edges -----
    # Refresh this artist's persisted Last.fm+ListenBrainz similarity so the
    # Related Artists lists stay current; independent of track completeness
    # and, like art warming, best-effort (never blocks the synced_at stamp).
    with _phase(report, "similar"):
        _refresh_similar_safe(sources, db, artist_id)

    if fully_complete and not report.errors:
        db.update_artist_synced_at(artist_id)
    else:
        log.info(
            "%s: NOT stamping synced_at (errors=%d, "
            "incomplete_tracks=%s)",
            artist["name"], len(report.errors), not fully_complete,
        )

    return report


# ---------------------------------------------------------------------------
# Bulk sync
# ---------------------------------------------------------------------------

# Heartbeat cadence for the bulk sync walk: log a running per-source 429 tally
# every this many completed artists, so a long run shows throttling as it
# happens rather than only in the close() summary.
_SYNC_RATE_LIMIT_PROGRESS_EVERY = 200


def sync_all_artists(
    sources: SourceRegistry,
    db: Database,
    *,
    max_workers: Optional[int] = None,
    name_prefix: Optional[str] = None,
    skip_synced_within: Optional[timedelta] = None,
    track_scope: str = "missing",
    fill_durations: bool = False,
    durations_only: bool = False,
) -> list[SyncReport]:
    """
    Sync every artist in parallel, bounded by `max_workers` (None resolves
    via default_parallel_artists(db) at call time, so a UI-edited
    MAX_WORKERS applies to the next run without a restart).

    Filters (all applied with AND semantics — an artist must pass every
    configured filter to be synced):
      - name_prefix: case-insensitive name prefix match.
      - skip_synced_within: skip artists whose synced_at is more recent
        than `now - skip_synced_within`. Artists with no synced_at
        (never synced) always pass this filter.

    `durations_only` runs fill_durations_only for each artist instead of
    sync_artist: only the duration fill, over what is already stored, with
    no listing and no synced_at stamp, its albums moving through a
    _DurationPipeline rather than the shared album pool. It ignores
    skip_synced_within -- a
    window over synced_at would skip exactly the recently synced artists
    whose tracklists are the ones to fill; the per-album
    DURATION_RECHECK_DAYS stamp is what makes a repeat run cheap.

    Concurrency has two tiers, both bounded by `max_workers`:
      - The artist pool runs up to `max_workers` artists' discography pulls
        concurrently.
      - A single SHARED album-fetch pool (also `max_workers` threads) handles
        track fetching for every artist. Routing all artists' album fetches
        through one pool keeps `max_workers` requests in flight regardless of
        how albums cluster — a single prolific artist saturates the proxy
        instead of fetching its albums serially while other IPs idle.
      - With fill_durations (or durations_only), the duration fill goes
        through a _DurationPipeline instead: one pool per source, sized to
        its lanes, so a source at its budget queues albums rather than
        holding threads the other sources need.

    Each request is still serialized by the per-source RateLimiter, so the
    aggregate rate never exceeds the configured per-IP floor × PROXY_IP_COUNT
    (Discogs' 60 req/min per IP → ~60N req/min). Because the limiter caps the
    true request rate, the album pool can be oversubscribed relative to the
    IP count to hide per-request latency without risking a rate violation —
    surplus threads simply block in acquire(). Set `max_workers` above
    PROXY_IP_COUNT (via MAX_WORKERS) when per-request latency exceeds the
    per-IP floor, which is the common case behind a proxy.
    """
    if max_workers is None:
        max_workers = default_parallel_artists(db)
    if durations_only:
        fill_durations = True
        if skip_synced_within is not None:
            log.info("sync: durations only -- ignoring skip_synced_within=%s",
                     skip_synced_within)
            skip_synced_within = None

    # The sync only needs id/name/synced_at, so select exactly those: a full
    # SELECT * drags every artist's multi-KB `profile` bio into the dispatch
    # list (and the futures dict pins it for the whole multi-hour run), and
    # attaching genres runs the aggregation query plus an IN list with one
    # placeholder per artist — all wasted work for a 15k-artist walk.
    artists = db.get_artists(
        with_genres=False, columns=("id", "name", "synced_at"),
        # A blocked artist has no discography to pull. Filtered in SQL here as
        # well as guarded in sync_artist, so a 15k-artist walk does not
        # dispatch a worker per placeholder just to have it return empty.
        exclude_blocked=True,
    )
    total = len(artists)

    filters_applied: list[str] = []

    if name_prefix:
        # Case-insensitive prefix match. Strip both sides to tolerate
        # incidental whitespace from CLI quoting.
        needle = name_prefix.strip().casefold()
        artists = [a for a in artists if a["name"].casefold().startswith(needle)]
        filters_applied.append(f"prefix={name_prefix!r}")

    skipped_recent = 0
    if skip_synced_within is not None:
        cutoff = datetime.now(timezone.utc) - skip_synced_within
        cutoff_iso = cutoff.isoformat()

        kept = []
        for a in artists:
            synced_at = a.get("synced_at")
            # Null synced_at means never synced — always include.
            if synced_at and synced_at >= cutoff_iso:
                skipped_recent += 1
                continue
            kept.append(a)
        artists = kept
        filters_applied.append(
            f"skip_synced_within={skip_synced_within} "
            f"(skipped {skipped_recent} recently-synced)"
        )

    if not artists:
        log.info(
            "sync: no artists matched (out of %d total)%s",
            total,
            " — " + ", ".join(filters_applied) if filters_applied else "",
        )
        return []

    log.info(
        "sync: %d artists (of %d), %d workers%s",
        len(artists), total, max_workers,
        " — " + ", ".join(filters_applied) if filters_applied else "",
    )

    reports: list[SyncReport] = []
    pacing_start = _pacing_snapshot(sources)
    run_params = {
        "prefix": name_prefix,
        "skip_synced_within": str(skip_synced_within) if skip_synced_within else None,
        "track_scope": track_scope, "fill_durations": fill_durations,
        "durations_only": durations_only,
    }
    # The shared album pool is created OUTSIDE (and so outlives) the artist
    # pool: the inner `with` drains every artist task before the album pool
    # shuts down, guaranteeing no album future is left orphaned. No deadlock
    # is possible because album tasks never submit back into either pool.
    # The durations pipeline outlives it the same way; its stages submit only
    # into each other, never into the artist pool, and wait on nothing.
    pipeline = _DurationPipeline(sources, db) if fill_durations else None
    with contextlib.ExitStack() as stack, ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="trk",
    ) as album_ex, _SyncTelemetry.open(
        db, sources, album_ex, artists=len(artists), total=total,
        workers=max_workers, params=run_params, pipeline=pipeline,
    ) as telemetry:
        if pipeline is not None:
            stack.callback(pipeline.shutdown)
        with ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="sync",
        ) as ex:
            if durations_only:
                futures = {
                    ex.submit(
                        fill_durations_only, sources, db, a, track_scope,
                        pipeline=pipeline,
                    ): a
                    for a in artists
                }
            else:
                futures = {
                    ex.submit(
                        sync_artist, sources, db, a["id"],
                        track_scope=track_scope, album_executor=album_ex,
                        fill_durations=fill_durations,
                        duration_pipeline=pipeline,
                    ): a
                    for a in artists
                }
            for i, fut in enumerate(as_completed(futures), 1):
                artist = futures[fut]
                # Heartbeat: a running 429 tally every N artists, mirroring the
                # discogs back-fill progress line. Lets a long multi-thousand
                # artist sync show whether a source is getting throttled mid-run
                # rather than only revealing it in the close() summary at the end.
                if i % _SYNC_RATE_LIMIT_PROGRESS_EVERY == 0:
                    log.info(
                        "sync progress: %d/%d — 429s so far: %s — %s",
                        i, len(artists),
                        ", ".join(
                            f"{name}={n}"
                            for name, n in sources.rate_limit_hits().items()
                        ),
                        _pacing_summary(pacing_start, _pacing_snapshot(sources)),
                    )
                try:
                    rep = fut.result()
                    reports.append(rep)
                    telemetry.artist(i, artist["id"], rep)
                    fill = ""
                    if fill_durations:
                        fill = f", {rep.durations_filled} durations filled"
                        if rep.durations_unreachable:
                            fill += (f" ({rep.durations_unreachable} album(s) "
                                     f"left for a source outage)")
                    if durations_only:
                        log.info("[%d/%d] %s: durations only%s",
                                 i, len(artists), rep.artist_name, fill)
                    else:
                        log.info(
                            "[%d/%d] %s: %d albums, %d tracks%s%s",
                            i, len(artists), rep.artist_name,
                            rep.albums_synced, rep.tracks_fetched, fill,
                            f", errors: {len(rep.errors)}" if rep.errors else "",
                        )
                except Exception:
                    log.exception(
                        "[%d/%d] sync failed: %s",
                        i, len(artists), artist["name"],
                    )
                    reports.append(SyncReport(
                        artist_name=artist["name"],
                        errors=["unhandled exception"],
                    ))
                    telemetry.artist(i, artist["id"], reports[-1])
        telemetry.finish(reports)

    log.info("sync finished: %d artists — %s", len(reports),
             _pacing_summary(pacing_start, _pacing_snapshot(sources)))
    return reports


# Full-sync telemetry files: one JSON Lines file per run, kept beside the
# database (the /data volume in the container) so it survives the run and
# the container log's rotation. The newest _TELEMETRY_KEEP are kept.
_TELEMETRY_DIR = "sync-telemetry"
_TELEMETRY_KEEP = 20
# Seconds between heartbeat records. Time-based, not per-N-artists, so a
# stretch where a few huge artists hold every worker still shows up.
_TELEMETRY_HEARTBEAT_S = 60.0


class _SyncTelemetry:
    """Writes what a full sync spent its time on, for offline review with
    tools/sync_telemetry_report.py (sync review 2026-10-02, finding 7).

    Records, one JSON object per line, each with ``t`` (kind) and ``at``
    (seconds since the run started):

    - ``start``: run parameters, worker count, artists selected.
    - ``artist``: one per finished artist -- counts, errors, per-phase wall
      seconds (SyncReport.timings), per-source listing seconds, and the
      shared album pool's queue/run seconds for its albums.
    - ``hb``: every _TELEMETRY_HEARTBEAT_S -- artists done, the album pool's
      queue depth, and per source the requests sent, seconds waited and
      429s IN THAT INTERVAL.
    - ``end``: totals.

    Best-effort throughout: a file that cannot be opened or written turns
    telemetry off for the run with one warning; it never fails the sync.
    """

    def __init__(self, path: Optional[Path], sources, album_ex,
                 pipeline: Optional[_DurationPipeline] = None) -> None:
        self._path = path
        self._pipeline = pipeline
        self._file = None
        self._lock = threading.Lock()
        self._sources = sources
        self._album_ex = album_ex
        self._t0 = time.monotonic()
        self._done = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_pacing = _pacing_snapshot(sources)
        self._last_429 = self._hits()
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._file = open(path, "a", encoding="utf-8")
            except OSError:
                log.warning("sync telemetry: cannot write %s; running without "
                            "it", path, exc_info=True)

    @classmethod
    @contextlib.contextmanager
    def open(cls, db: Database, sources, album_ex,
             pipeline: Optional[_DurationPipeline] = None, **start_fields):
        path = None
        try:
            root = Path(db.path).resolve().parent / _TELEMETRY_DIR
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path = root / f"sync-{stamp}.jsonl"
            _prune_telemetry(root)
        except Exception:
            log.warning("sync telemetry: no usable directory; running without "
                        "it", exc_info=True)
        tel = cls(path, sources, album_ex, pipeline)
        if tel._file is not None:
            log.info("sync telemetry: writing %s", path)
            tel._write({"t": "start",
                        "utc": datetime.now(timezone.utc).isoformat(),
                        **start_fields})
            tel._thread = threading.Thread(
                target=tel._beat, name="sync-telemetry", daemon=True)
            tel._thread.start()
        try:
            yield tel
        finally:
            tel._close()

    def _hits(self) -> dict[str, int]:
        hits = getattr(self._sources, "rate_limit_hits", None)
        return hits() if hits is not None else {}

    def _write(self, record: dict) -> None:
        if self._file is None:
            return
        record = {**record, "at": round(time.monotonic() - self._t0, 3)}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            if self._file is None:
                return
            try:
                self._file.write(line + "\n")
                self._file.flush()
            except (OSError, ValueError):
                log.warning("sync telemetry: write failed; stopping it",
                            exc_info=True)
                self._file = None

    def artist(self, i: int, artist_id: int, rep: SyncReport) -> None:
        self._done = i
        self._write({
            "t": "artist", "i": i, "id": artist_id, "name": rep.artist_name,
            "albums": rep.albums_synced, "tracks": rep.tracks_fetched,
            "deduped": rep.albums_deduped, "art": rep.art_fetched,
            "durations": rep.durations_filled,
            "durations_unreachable": rep.durations_unreachable,
            "errors": len(rep.errors), "error_sample": rep.errors[:3],
            "timings": {k: round(v, 3) for k, v in rep.timings.items()},
            "pool_tasks": rep.pool_tasks,
            "pool_queued_s": round(rep.pool_queued_s, 3),
            "pool_run_s": round(rep.pool_run_s, 3),
            "dur_tasks": rep.dur_tasks,
            "dur_queued_s": round(rep.dur_queued_s, 3),
            "dur_run_s": round(rep.dur_run_s, 3),
        })

    def _beat(self) -> None:
        while not self._stop.wait(_TELEMETRY_HEARTBEAT_S):
            self.heartbeat()

    def heartbeat(self) -> None:
        pacing = _pacing_snapshot(self._sources)
        hits = self._hits()
        sources = {}
        for name, (n, waited) in pacing.items():
            n0, w0 = self._last_pacing.get(name, (0, 0.0))
            sources[name] = {
                "req": n - n0, "wait_s": round(waited - w0, 3),
                "429": hits.get(name, 0) - self._last_429.get(name, 0)}
        self._last_pacing, self._last_429 = pacing, hits
        queue = getattr(self._album_ex, "_work_queue", None)
        record = {"t": "hb", "done": self._done,
                  "album_queue": queue.qsize() if queue is not None else None}
        if self._pipeline is not None:
            # Albums waiting for a source's duration stage: the queue that
            # stays up is the source the fill is bound by.
            record["stage_queues"] = self._pipeline.queued()
        self._write({**record, "sources": sources})

    def finish(self, reports: list[SyncReport]) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self.heartbeat()  # the tail interval
        self._write({
            "t": "end", "artists": len(reports),
            "albums": sum(r.albums_synced for r in reports),
            "tracks": sum(r.tracks_fetched for r in reports),
            "durations": sum(r.durations_filled for r in reports),
            "durations_unreachable": sum(r.durations_unreachable for r in reports),
            "errors": sum(len(r.errors) for r in reports),
        })

    def _close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


def _prune_telemetry(root: Path) -> None:
    """Keep the newest _TELEMETRY_KEEP - 1 files, leaving room for the run
    about to start. Names sort by their UTC stamp."""
    if not root.is_dir():
        return
    files = sorted(root.glob("sync-*.jsonl"))
    for old in files[:max(0, len(files) - (_TELEMETRY_KEEP - 1))]:
        try:
            old.unlink()
        except OSError:
            log.warning("sync telemetry: could not prune %s", old)


def _pacing_snapshot(sources) -> dict[str, tuple[int, float]]:
    """sources.pacing_stats(), or {} for a registry without it (the test
    fakes stand in for SourceRegistry with only the surface they need)."""
    stats = getattr(sources, "pacing_stats", None)
    return stats() if stats is not None else {}


def _pacing_summary(
    start: Mapping[str, tuple[int, float]],
    now: Mapping[str, tuple[int, float]],
) -> str:
    """One line of where a run's requests waited, from two pacing_stats
    snapshots: per source, requests sent and the average seconds each
    waited for a free lane and its limiter. The source with the long
    average is the one the sync is bound by; sources the run never asked
    are left out."""
    parts = []
    for name, (n, waited) in now.items():
        n0, w0 = start.get(name, (0, 0.0))
        sent = n - n0
        if sent:
            parts.append(f"{name}={sent} req, {(waited - w0) / sent:.2f}s avg wait")
    return "pacing: " + (", ".join(parts) if parts else "no requests")


# Heartbeat cadence for the back-fill walk: log a running progress line every
# this many artists processed, so a multi-thousand-artist run is visibly alive
# even through long stretches of (silent) no-match artists.
_BACKFILL_PROGRESS_EVERY = 200


def backfill_discogs_ids(
    sources: SourceRegistry,
    db: Database,
    *,
    name_prefix: Optional[str] = None,
) -> dict:
    """Resolve a Discogs id by name for every artist that lacks one.

    The add-time cross-ref resolution (add_and_sync_artist) only fills in the
    Discogs id for artists added after that logic existed; artists imported
    earlier — anchored on MusicBrainz or Deezer — carry discogs_id=NULL and so
    show no Discogs link on their detail page. This walks those rows once,
    resolving each by its de-disambiguated name via the same conservative
    Discogs matcher the add path uses (exact normalized-name only — no
    best-effort guess, so a back-fill never plants a wrong outbound link).

    A resolved id already claimed by another artist (the discogs_id UNIQUE
    index) is skipped rather than forced — that's a name collision between two
    distinct artists, not a fill. Discogs calls are rate-limited per the source
    client, so this is slow over a large library; it's meant to be run once and
    is safe to re-run (already-filled rows are skipped up front).

    Returns a summary dict: scanned/resolved/filled/skipped_collision/unresolved.
    """
    # Only id/name/discogs_id are touched here; skip the bios a SELECT * drags.
    artists = db.get_artists(
        with_genres=False, columns=("id", "name", "discogs_id"),
    )
    if name_prefix:
        needle = name_prefix.strip().casefold()
        artists = [a for a in artists if a["name"].casefold().startswith(needle)]

    pending = [a for a in artists if a.get("discogs_id") is None]
    log.info(
        "discogs back-fill: %d artist(s) without a discogs_id (of %d scanned)",
        len(pending), len(artists),
    )

    resolved = filled = skipped_collision = unresolved = 0
    total = len(pending)
    for i, a in enumerate(pending, 1):
        # Heartbeat: most artists resolve to nothing under the strict matcher
        # and so log nothing on their own, leaving long silent gaps between the
        # per-fill lines. A running tally every N keeps the walk observably
        # alive and shows how the resolve/skip rates are trending.
        if i % _BACKFILL_PROGRESS_EVERY == 0:
            log.info(
                "discogs back-fill progress: %d/%d — filled %d, "
                "collisions %d, unresolved %d",
                i, total, filled, skipped_collision, unresolved,
            )
        try:
            discogs_id = sources.discogs.resolve_artist(
                strip_disambiguation(a["name"])
            )
        except Exception:
            log.exception("discogs resolve failed for %s", a["name"])
            unresolved += 1
            continue

        if discogs_id is None:
            # Kept at DEBUG: the no-match list is auditable on demand without
            # flooding the default INFO log over thousands of artists.
            log.debug("discogs back-fill: no Discogs match for %r", a["name"])
            unresolved += 1
            continue
        resolved += 1

        # The id may already belong to another row (two distinct artists that
        # fold to the same name, or a row added since this walk began). Don't
        # fight the UNIQUE index — skip and log so it can be reconciled by hand.
        owner = db.find_artist_by_any_cross_ref(discogs_id=discogs_id)
        if owner is not None and owner["id"] != a["id"]:
            log.warning(
                "discogs back-fill: id %s for %r already belongs to %r (id=%s)"
                " — skipping",
                discogs_id, a["name"], owner["name"], owner["id"],
            )
            skipped_collision += 1
            continue

        # The pre-check above isn't atomic with the UPDATE: a concurrent
        # artist add can claim the id in between, tripping the UNIQUE index.
        # Treat that exactly like a pre-checked collision instead of letting
        # one race abort a walk that may be hours in.
        try:
            updated = db.set_artist_discogs_id(a["id"], discogs_id)
        except sqlite3.IntegrityError:
            log.warning(
                "discogs back-fill: id %s for %r was claimed concurrently"
                " — skipping",
                discogs_id, a["name"],
            )
            skipped_collision += 1
            continue
        if updated:
            filled += 1
            log.info("discogs back-fill: %s -> %s", a["name"], discogs_id)

    summary = {
        "scanned": len(artists),
        "without_discogs_id": len(pending),
        "resolved": resolved,
        "filled": filled,
        "skipped_collision": skipped_collision,
        "unresolved": unresolved,
    }
    log.info("discogs back-fill complete: %s", summary)
    return summary


# ---------------------------------------------------------------------------
# Single-album track fetch (for the API endpoint)
# ---------------------------------------------------------------------------


def fetch_tracks_for_single_album(
    sources: SourceRegistry,
    db: Database,
    album_id: int,
) -> Optional[list[RemoteTrack]]:
    album = db.get_album(album_id)
    if not album:
        return None
    artist = db.get_artist(album["artist_id"])
    if not artist:
        return None
    return _fetch_tracks_for_album(sources, db, album, artist, deezer_catalog=None)


# ---------------------------------------------------------------------------
# Add + initial sync (shared by POST /artists and the importers)
# ---------------------------------------------------------------------------


def _resolve_distinct(
    source_client,
    db: Database,
    name: str,
    ref_key: str,
    authoritative_mb_id: Optional[str],
) -> Optional[int]:
    """Resolve a sibling cross-ref id by name for enrichment, but refuse one
    that would fuse two distinct same-named artists into one row.

    A bare name search returns the most popular namesake's id. Attaching it is
    fine when that id is free or belongs to the *same* artist (dedup then
    correctly merges). It is wrong when the id already belongs to a **different
    MB artist** — that is the conflation the disambiguation case hits (e.g. the
    Portuguese "Mísia" name-resolving onto the Japanese "MISIA"'s Deezer id).
    We can prove "different" only when the colliding row carries an mb_id that
    differs from the authoritative one we're adding; in that case drop the id so
    the new artist stays its own row. Otherwise keep the old behaviour (attach →
    let add_artist's cross-ref dedup merge), which avoids duplicating one artist.
    """
    try:
        resolved = source_client.resolve_artist(name)
    except Exception:
        log.exception("%s resolve_artist failed for %s", ref_key, name)
        return None
    if resolved is None:
        return None
    if authoritative_mb_id:
        owner = db.find_artist_by_any_cross_ref(**{ref_key: resolved})
        if owner is not None:
            owner_mb = owner.get("mb_id")
            if owner_mb and owner_mb != authoritative_mb_id:
                log.info(
                    "dropping name-resolved %s=%s for %s — belongs to distinct "
                    "MB artist %s (avoids same-named fusion)",
                    ref_key, resolved, name, owner_mb,
                )
                return None
    return resolved


# How many ambiguous MB candidates are probed before giving up. Each probe is
# one request at MB's 1 req/sec floor, so this is a latency cap on the rare
# ambiguous add — five same-named entities is already far beyond what a real
# name search returns as plausible.
_MB_CANDIDATE_PROBE_CAP = 5

# How many of the anchor's own releases are fetched to compare against. One
# page is the point: this only has to find whether ANY titles coincide, and
# list_albums paginates to completion.
_ANCHOR_TITLE_PROBE = 100


def _anchor_titles(sources, source: str, source_artist_id: str) -> set[str]:
    """Normalized titles from the artist's own catalogue at its anchor source.

    Evidence for deciding which of several same-named MB entities this artist
    is. Bounded to one page via islice — the iterator is lazy, so stopping
    early genuinely does not request the next page.

    Best-effort by design: any failure returns an empty set, which
    `artistresolve.choose_by_overlap` reads as "no evidence" and refuses on.
    A probe that cannot answer must not break the add it is advising.
    """
    client = getattr(sources, source, None)
    if client is None:
        return set()
    # Only titles are wanted here. Discogs otherwise pays a release lookup
    # per master to type it (see DiscogsClient.list_albums), which would turn
    # this bounded probe into up to _ANCHOR_TITLE_PROBE extra requests on the
    # add path. Source-specific because Deezer's list_albums has no such
    # parameter — and no such cost. concurrent=False for the same
    # reason: islice stops early, and parallel page fetches started past
    # page 1 would keep lanes busy on pages nobody reads.
    kwargs = ({"classify": False, "concurrent": False}
              if source == "discogs" else {})
    try:
        titles = set()
        for item in itertools.islice(
            client.list_albums(int(source_artist_id), **kwargs),
            _ANCHOR_TITLE_PROBE,
        ):
            # Discogs yields (album, master_id); Deezer yields the album.
            album = item[0] if isinstance(item, tuple) else item
            norm = normalize_title(getattr(album, "title", "") or "")
            if norm:
                titles.add(norm)
        return titles
    except Exception:
        log.exception(
            "anchor catalogue probe failed for %s artist %s",
            source, source_artist_id,
        )
        return set()


def _resolve_mb_guarded(
    sources, source: str, source_artist_id: str, resolve_name: str,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve an MB id for an artist anchored elsewhere. Returns (id, origin).

    `MusicBrainzClient.resolve_artist` answers a name search with the
    highest-scoring exact-name entity. MusicBrainz deliberately holds distinct
    entities of the same name, so whenever more than one exact match exists
    that answer is a coin flip — and picking wrong both splits one artist
    across two rows and steals the id from the artist it belongs to. That is
    how the library came to hold 73 same-named groups with overlapping
    catalogues.

    So an ambiguous name is settled by catalogue instead: probe each
    candidate's release groups and keep the one whose titles overlap this
    artist's own. Same evidence `artistmerge` uses to judge two rows are one
    artist, one step earlier. With no clear winner nothing is attached — a row
    with no MBID is recoverable, a row with the wrong one is the defect.

    Cost: unambiguous names pay exactly what they always did, one search.
    Only ambiguity probes, and only up to _MB_CANDIDATE_PROBE_CAP candidates.
    """
    try:
        candidates = sources.musicbrainz.search_artist_candidates(resolve_name)
    except Exception:
        log.exception("MB search failed for %s", resolve_name)
        return None, None
    if not candidates:
        return None, None

    exact = artistresolve.narrow_by_punctuation(
        resolve_name, [c for c in candidates if c["exact"]])
    if not exact:
        # No name match at all: the top hit is a guess either way, which is
        # resolve_artist's long-standing behaviour. Kept, and kept logged.
        best = candidates[0]
        log.warning(
            "MB resolve: no normalized name match for %r; best-effort pick "
            "%r (id=%s, score=%s)",
            resolve_name, best["name"], best["mb_id"], best["score"],
        )
        return best["mb_id"], artistresolve.ORIGIN_NAME
    if len(exact) == 1:
        return exact[0]["mb_id"], artistresolve.ORIGIN_NAME

    probed = exact[:_MB_CANDIDATE_PROBE_CAP]
    anchor = _anchor_titles(sources, source, source_artist_id)
    candidate_titles = {}
    for candidate in probed:
        try:
            candidate_titles[candidate["mb_id"]] = (
                sources.musicbrainz.release_group_titles(candidate["mb_id"])
            )
        except Exception:
            log.exception(
                "MB release-group probe failed for %s", candidate["mb_id"])
            candidate_titles[candidate["mb_id"]] = set()

    winner, evidence = artistresolve.choose_by_overlap(anchor, candidate_titles)
    if winner is None:
        # The refusal writes nothing, so this line is its only trace. Name
        # every candidate with its disambiguation comment — that is what an
        # operator needs to resolve it by hand.
        log.warning(
            "MB resolve refused for %r (%s): %d same-named entities, none "
            "settled by catalogue overlap (%s anchor titles). Candidates: %s",
            resolve_name, evidence["reason"], len(exact), len(anchor),
            "; ".join(
                f"{c['mb_id']} {c['name']!r}"
                f"{' — ' + c['disambiguation'] if c['disambiguation'] else ''}"
                f" overlap={evidence['overlaps'].get(c['mb_id'], 0)}"
                for c in probed
            ),
        )
        return None, None
    log.info(
        "MB resolve for %r settled by catalogue overlap: %s (%d shared "
        "titles, %d candidates)",
        resolve_name, winner, evidence["overlaps"][winner], len(exact),
    )
    return winner, artistresolve.ORIGIN_OVERLAP


def _resolve_mb_anchor(sources, db, resolve_name: str) -> tuple:
    """Resolve a name to an MB id to ANCHOR a new row on.

    Returns `(id, refusal, namesakes)`.

    Different problem from `_resolve_mb_guarded`, and a worse failure. There
    the artist already exists and a wrong MBID is a bad cross-reference; here
    the winner becomes the row itself, and the importers that reach this
    (Last.fm tags and similar artists, the three ListenBrainz flows, Spotify
    playlists) supply only a name — `sources/lastfm.py` returns
    `{"name", "mbid"}` and leaves `mbid` empty for many artists. There is no
    catalogue to disambiguate against, because the artist does not exist yet.

    So ambiguity is not resolved, it is reported. Two ways this went wrong:

    - **Pollution.** The name the operator asked for gets bound to the wrong
      entity, and a row appears carrying a namesake's discography.
    - **Fusion, which is worse.** Two genuinely different artists imported by
      name both resolve to the same most-popular MBID. The first creates the
      row; the second's cross-ref pre-check finds it and returns "exists", so
      **the second artist is never added at all** — data loss reported as a
      success.

    `refusal` is None when the name resolved, else a dict naming every
    candidate with its MB disambiguation comment, which is what an operator
    needs to add the right one by MBID.

    `namesakes` is the mirror of that, for the case where the name DID
    resolve: the other same-named entities that are real artists in their own
    right. Without it the quiet half of this function is a silent one — a
    catalogue-settled name imports the winner and says nothing about the
    rival, so an operator who holds both never learns the second exists.
    Fragments (a parody upload, a one-single act) are left out; the rule's
    own `CATALOGUE_FLOOR` decides which is which, so this reports only what
    is worth an operator's attention.
    """
    try:
        candidates = sources.musicbrainz.search_artist_candidates(resolve_name)
    except Exception:
        log.exception("MB search failed for %s", resolve_name)
        return None, None, None
    exact = artistresolve.narrow_by_punctuation(
        resolve_name, [c for c in candidates if c["exact"]])
    if len(exact) < 2:
        # Unchanged: one exact match wins, and with none the best-scoring hit
        # is resolve_artist's long-standing best-effort guess. No namesakes
        # either way — MusicBrainz holds nobody else by this name.
        if exact:
            return exact[0]["mb_id"], None, None
        return (candidates[0]["mb_id"] if candidates else None), None, None

    # Several entities share the name. Ask each what it has actually
    # released: a parody upload or a one-single local act sharing a famous
    # name is not a rival, and refusing "The Beatles" because a 1960s
    # doo-wop group exists would make the guard useless on a mainstream
    # import (measured: 27% of popular names refused without this).
    #
    # This is NOT the overlap test — there is nothing local to overlap with
    # at anchor time. It asks a weaker but available question: which of these
    # is an artist at all. When two of them are, it still refuses, because
    # that is the case where the name genuinely belongs to both.
    probed = exact[:_MB_CANDIDATE_PROBE_CAP]
    counts = {
        c["mb_id"]: sources.musicbrainz.release_group_count(c["mb_id"])
        for c in probed
    }
    winner, size_evidence = artistresolve.choose_by_catalogue_size(counts)
    if winner is not None:
        log.info(
            "MB anchor for %r settled by catalogue size: %s (%d release "
            "groups; rivals %s)",
            resolve_name, winner, counts[winner],
            ", ".join(f"{c['name']!r}={counts[c['mb_id']]}"
                      for c in probed if c["mb_id"] != winner) or "none",
        )
        notable = set(size_evidence["notable_rivals"])
        if not notable:
            return winner, None, None
        return winner, None, {
            "name": resolve_name,
            "chosen": next(
                {**c, "release_groups": counts.get(c["mb_id"])}
                for c in probed if c["mb_id"] == winner),
            "others": [{**c, "release_groups": counts.get(c["mb_id"])}
                       for c in probed if c["mb_id"] in notable],
        }

    # Reporting only — deliberately NOT part of the decision. Binding to an
    # existing same-named row would silently attach one artist's import
    # intent to another, which is the fusion this guard exists to stop. One
    # indexed lookup on idx_artists_normalized_name, no API call.
    try:
        existing = db.artists_by_normalized_name(normalize_title(resolve_name))
    except Exception:
        log.exception("same-name lookup failed for %s", resolve_name)
        existing = []
    report = {
        "name": resolve_name,
        # Carries each candidate's release-group count, so the operator is
        # choosing between "83 releases" and "47 releases" rather than
        # between two identical names.
        "candidates": [{**c, "release_groups": counts.get(c["mb_id"])}
                       for c in exact],
        "existing": existing,
    }
    log.warning(
        "MB anchor refused for %r: %d same-named entities, %s. Candidates: "
        "%s. Already in the library: %s",
        resolve_name, len(exact),
        "both hold real catalogues"
        if size_evidence["reason"] == artistresolve.REASON_RIVAL_CATALOGUES
        else "none of them has released anything",
        "; ".join(
            f"{c['mb_id']} {c['name']!r}"
            f"{' — ' + c['disambiguation'] if c['disambiguation'] else ''}"
            f" ({counts.get(c['mb_id'], 0)} release groups)"
            for c in exact
        ),
        ", ".join(f"artist {r['id']} ({r['source']})" for r in existing)
        or "nothing",
    )
    return None, report, None


def supplied_mbid_namesake_check(sources, db, name: str,
                                  mb_id: str) -> Optional[dict]:
    """Is a FEED-supplied MBID the artist we already hold under this name?

    The name-only importer path refuses an ambiguous name (see
    `_resolve_mb_anchor`), but an MBID the feed hands us skipped every guard:
    `add_and_sync_artist` dedups on ids alone, so an MBID pointing at an
    obscure namesake minted a second row beside the artist the library held.
    Measured on 2026-09-22: one run created 48 such rows, nearly all the
    WRONG artist -- "Bob Marley" the comedian, "Offset" = Luke Slater,
    "Yung Lean" a parody entity -- with 520 albums, 63 of them wanted. Feeds
    map names to MBIDs themselves, and for a shared name they pick wrongly.

    Returns None to add as before: nothing of this name is held (the common
    case, and no request is made), a held row already carries the MBID, or
    the only same-named rows are local placeholders (a folder, not an
    identity). A blocked name or MBID never reaches here: the importer's
    pre-pool gate holds it first, from one blocklist read per run.

    Otherwise MusicBrainz is asked once, and only proof lands the import on
    the held row: the MBID answers with the held row's MBID (merged away
    into it), or its url-rels link a Deezer/Discogs id the held row carries
    with none contradicting. Then `{"reuse": {mb_id, discogs_id?,
    deezer_id?}}` -- ids add_and_sync_artist's own dedup finds the held row
    by, backfilling the MBID onto it.

    Anything else is `{"refuse": report}` in `_resolve_mb_anchor`'s refusal
    shape, so the import result's ambiguity list shows the feed's MBID with
    MusicBrainz's disambiguation beside the held rows, and one-click add is
    there for an operator who does want the namesake. Raises
    SourceUnavailable when MusicBrainz does not answer: an outage is a retry,
    never an add.
    """
    norm = normalize_title(name or "")
    held = [r for r in db.artists_by_normalized_name(norm)
            if r.get("source") != LOCAL_SOURCE]
    if not held:
        return None
    # A row holding the MBID under ANY name is the artist: the id-based dedup
    # in add_and_sync_artist finds it. Only same-named rows were consulted
    # here at first, which refused an artist held under another spelling.
    if db.find_artist_by_any_cross_ref(mb_id=mb_id) is not None:
        return None

    try:
        links = sourcelookup.musicbrainz_artist_links(sources, mb_id)
    except sourcelookup.InvalidSourceId:
        links = None

    if links:
        canonical = links["id"]
        if canonical != mb_id and db.find_artist_by_any_cross_ref(
                mb_id=canonical) is not None:
            # Merged away into an MBID we hold, whatever that row is called.
            # By the MBID alone: adding a same-named row's Discogs/Deezer id
            # would make the dedup see two rows and refuse.
            log.info("feed MBID %s for %r was merged into %s, which is "
                     "held; importing onto it", mb_id, name, canonical)
            return {"reuse": {"mb_id": canonical}}
        matches: list = []
        for row in held:
            if row.get("mb_id"):
                # MusicBrainz answered the feed's MBID with its current id,
                # so a merged-away duplicate of the held artist matches here
                # and a different artist of the same name cannot.
                if row["mb_id"] == canonical:
                    matches.append({"mb_id": canonical})
                continue
            linked, contradicted = {}, False
            for col, key in (("discogs_id", "discogs_ids"),
                             ("deezer_id", "deezer_ids")):
                value = row.get(col)
                if value is None or not links[key]:
                    continue
                if value in links[key]:
                    linked[col] = value
                else:
                    contradicted = True
            if linked and not contradicted:
                matches.append({"mb_id": canonical, **linked})
        if len(matches) == 1:
            log.info("feed MBID %s for %r is the artist already held "
                     "(MusicBrainz: %s); importing onto it", mb_id, name,
                     ", ".join(f"{k}={v}" for k, v in matches[0].items()))
            return {"reuse": matches[0]}

    report = {
        "name": name,
        "candidates": [{
            "mb_id": mb_id,
            "name": (links or {}).get("name") or name,
            "disambiguation": (links or {}).get("disambiguation") or "",
            "exact": True,
            "release_groups": None,
        }],
        "existing": held,
    }
    log.warning(
        "feed MBID %s for %r refused: %s, and the library already holds %s. "
        "Add it from the import result if it is the artist you want.",
        mb_id, name,
        (f"MusicBrainz's {links.get('name')!r}"
         + (f" ({links['disambiguation']})" if links.get("disambiguation")
            else "")
         + " is not proven to be it") if links
        else "MusicBrainz holds no such artist",
        ", ".join(f"artist {r['id']} ({r['source']})" for r in held))
    return {"refuse": report}


def _backfill_cross_refs(
    db: Database,
    artist_id: int,
    name: str,
    via: str,
    *,
    discogs_id: Optional[int] = None,
    mb_id: Optional[str] = None,
    deezer_id: Optional[int] = None,
    origins: Optional[dict] = None,
) -> dict[str, bool]:
    """Leave the cross-refs of a deduped add on the row it deduped into.

    Without this the ids are simply dropped, so the caller re-resolves them
    upstream on its next run and drops them again — see
    db.set_artist_cross_refs for why a Discogs-anchored row never acquires an
    mb_id on its own, and what that costs. The write is guarded there (never
    overwrite, never steal another row's value); this only logs the outcome,
    which is the sole record that an inferred id became a stored one.

    `origins` travels with the ids because this is a *writing* path: an id
    that lands here without its origin is exactly the untrustworthy column
    m023 exists to avoid. set_artist_cross_refs stages an origin only for a
    column it actually wrote, so a refused id cannot relabel one already
    stored.
    """
    written = db.set_artist_cross_refs(
        artist_id, mb_id=mb_id, discogs_id=discogs_id, deezer_id=deezer_id,
        origins=origins)
    filled = sorted(c for c, ok in written.items() if ok)
    if filled:
        log.info("backfilled %s onto existing artist %s (id=%d) via %s",
                 ", ".join(filled), name, artist_id, via)
    refused = sorted(c for c, ok in written.items() if not ok)
    if refused:
        # Usually just "the row already has one", which is the common and
        # correct outcome — hence debug. set_artist_cross_refs logs the one
        # case worth noticing (another row claims the value) at info.
        log.debug("left %s alone on artist %s (id=%d) — already set, or "
                  "claimed elsewhere", ", ".join(refused), name, artist_id)
    return written


#: Cross-ref column -> the source that answers for it.
_CROSS_REF_SOURCES = (("mb_id", "musicbrainz"), ("deezer_id", "deezer"),
                      ("discogs_id", "discogs"))


def reprove_existing_artist(sources, db: Database, artist: Mapping,
                            reference_set, *, name: str,
                            report_name_origin: bool = False,
                            report_only: bool = False) -> dict:
    """Re-run identification for an artist we already hold (A8, R11).

    §5.11 step 5: *"when a download completes and the scan runs, the artist
    gains an owned record and §5 re-runs with a proof-grade reference set,
    promoting or discarding."* It did not re-run. `add_and_sync_artist`
    returns "exists" from its cross-ref pre-check and "exact" from the
    not-created branch, **both before `prove_identity` is ever called**, so a
    re-POST carrying a newly proof-grade reference set was discarded — and a
    refusal, recoverable by design, was permanent in practice.

    This is deliberately the narrowest thing that satisfies R11:

    - **Only PROVED ids are attached.** A provisional id may only be attached
      where the sync that fetches its catalogue is followed by the quarantine
      that flags it, which is the add path. Attaching one here would leave a
      hypothesis' catalogue unflagged at the next sync.
    - **A provisional id whose re-proof AGREES is promoted** — same id,
      stronger evidence — and its quarantine is cleared.
    - **Nothing is overwritten.** A contradicted provisional id is reported
      and left: acting on it means retracting a catalogue (D8, A1's
      machinery), and doing that silently on a re-POST is the cleverness
      §0.5 forbids. A `supplied`, `proved` or `overlap` id is a fact and is
      not re-proved at all; an id whose origin is `name` OR ABSENT is the
      old path's guess (`artistresolve.GUESS_ORIGINS`), and replacing it is
      B-phase work.

    **`report_name_origin` opens the one population nothing has ever
    re-examined**, and opens it read-only. The population is
    `artistresolve.GUESS_ORIGINS` — `name` AND `NULL` — because the ids the
    old path guessed predate the origin column and carry NULL: filtering on
    `name` alone matched 4 columns in the whole library (C121). Until now
    such an id was skipped outright — so the *contaminated* bucket, the
    whole reason B2′ exists, was the one bucket A8 never looked at. With the
    flag on, those columns are re-proved and the verdict is REPORTED under
    `name_origin`; nothing is written, promoted or retracted.

    Two properties make that safe to run over the whole library:

    - **It is off by default.** The add path must not silently take on a
      full `prove_identity` per source for most of the library. Report mode
      is a caller's decision (B2′'s driver), not a side effect of a re-POST.
    - **It never changes what is attached** — including indirectly. A
      name-origin `mb_id` re-proved here does not seed `proved_mb_id` for
      the sources below it, because it was not attached; otherwise turning
      the report on would move deezer's verdict, and a report that moves
      writes is not a report.

    **`report_only` makes the second property structural.** It skips every
    column outside `artistresolve.GUESS_ORIGINS` *before* `prove_identity`,
    so the fill, promote and contradict branches below are unreachable and
    `db` is never touched at all. That is what lets B2′'s driver hand this
    function a stub database that raises on any access: "it does not write"
    stops being a claim about the code and becomes an assertion the run
    makes once per artist. It requires `report_name_origin`; without it
    nothing would be examined and the empty result would read as a clean
    one, which is the exact failure C121 produced.

    `name_origin` is kept apart from `contradicted` deliberately. They are
    different populations: `contradicted` is a provisional id we *attached*
    being refuted, `name_origin` is the old path's guess. C81 measures the
    second at 64% / 80% precision against a 4.2% / 10.3% base rate, and that
    figure needs its own denominator — which is why agreements are reported
    too, rather than only the overturns.

    `SourceUnavailable` propagates, for the same reason it does everywhere
    else: an outage is not a refusal.
    """
    filled: list[str] = []
    promoted: list[str] = []
    contradicted: list[dict] = []
    name_origin: list[dict] = []
    if report_only and not report_name_origin:
        raise ValueError(
            "report_only requires report_name_origin: with the report off "
            "nothing is examined, and an empty result is indistinguishable "
            "from a clean one (C121)")
    #: Columns that entered prove_identity under the report gate. A refusal
    #: reports nothing -- deliberately, it is not an overturn -- so without
    #: this the caller cannot tell "examined, all agreed" from "examined
    #: nothing", and the second is what a broken filter looks like.
    examined: list[str] = []
    if not reference_set or referenceset.is_empty(reference_set):
        return {"filled": filled, "promoted": promoted,
                "contradicted": contradicted, "name_origin": name_origin,
                "examined": examined}

    artist_id = artist["id"]
    proved_mb_id = (artist["mb_id"] if artist["mb_id"]
                    and artist["mb_id_origin"] in artistresolve.VERIFIED_ORIGINS
                    else None)

    for column, source in _CROSS_REF_SOURCES:
        held = artist[column]
        origin = artist[f"{column}_origin"]
        reporting = (report_name_origin and held is not None
                     and artistresolve.is_guess_origin(origin))
        if report_only and not reporting:
            # The guess population is the whole job. Skipping everything
            # else here, ahead of the proof, is what makes this mode unable
            # to write: the branches below that call db are not merely
            # unused, they are unreachable.
            continue
        if (held is not None
                and origin != artistresolve.ORIGIN_PROVISIONAL
                and not reporting):
            # A fact, or -- without the report flag -- the old path's guess.
            # Neither is ours to re-decide.
            continue

        if reporting:
            examined.append(column)
        verdict = prove_identity(sources, reference_set, source, name=name,
                                 proved_mb_id=proved_mb_id)
        if not verdict.is_proved:
            continue

        if reporting:
            # Read-only. A refusal never lands here (it is not `is_proved`),
            # because a refusal is not an overturn -- counting one as
            # evidence against the held id would let a refusal rate
            # masquerade as a contamination rate.
            agrees = str(held) == str(verdict.artist_id)
            name_origin.append({"column": column, "held": str(held),
                                "proved": str(verdict.artist_id),
                                "agrees": agrees, "origin": origin})
            log.info(
                "B2' report: %s holds name-origin %s=%s; the reference set "
                "proves %s (%s) — reporting only",
                name, column, held, verdict.artist_id,
                "agrees" if agrees else "OVERTURN")
            # Deliberately does NOT seed proved_mb_id: see the docstring.
            continue

        if held is None:
            written = db.set_artist_cross_refs(
                artist_id, **{column: (verdict.artist_id if column == "mb_id"
                                       else int(verdict.artist_id))},
                origins={column: artistresolve.ORIGIN_PROVED})
            if written.get(column):
                filled.append(column)
                log.info("A8: proved %s=%s for %s against a grown reference "
                         "set", column, verdict.artist_id, name)
        elif str(held) == str(verdict.artist_id):
            db.set_cross_ref_origin(artist_id, column,
                                    artistresolve.ORIGIN_PROVED)
            cleared = db.promote_provenance(source, verdict.artist_id)
            promoted.append(column)
            log.info("A8: promoted provisional %s=%s for %s and cleared %d "
                     "quarantined row(s)", column, verdict.artist_id, name,
                     cleared)
        else:
            contradicted.append({"column": column, "held": str(held),
                                 "proved": str(verdict.artist_id)})
            log.warning(
                "A8: %s holds provisional %s=%s but the reference set now "
                "proves %s — reporting, not retracting (D8)",
                name, column, held, verdict.artist_id)

        if column == "mb_id" and verdict.is_proved and proved_mb_id is None:
            # Newly proved, so stage 1b can follow it for the two sources
            # below — the same order the add path uses, and for the same
            # reason (it is most of Deezer's reach).
            proved_mb_id = verdict.artist_id

    return {"filled": filled, "promoted": promoted,
            "contradicted": contradicted, "name_origin": name_origin,
            "examined": examined}


def reverify_proved_ids(sources, db: Database, *, limit: int = 500) -> dict:
    """Report a proved id whose catalogue no longer holds a reference release
    (A8, R14).

    D3 trusts a proved id **wholesale** — once proved, its catalogue is
    ingested whole and nothing questions it again. R14 is what makes that
    trust revocable, and this is the pass that exercises it.

    The signal is catalogue overlap against the artist's **owned** albums,
    and both halves are load-bearing:

    - *Owned* albums are backed by audio on disk, so they are not downstream
      of the cross-reference being tested. §13's recurring trap is that every
      signal derived from a mis-resolved id agrees with the contamination; a
      file existing is not an opinion, so it cannot.
    - *Overlap* is an established tier here (`artistresolve.choose_by_overlap`
      and `ORIGIN_OVERLAP`), not the forbidden "who is the artist called X?".
      The question is whether a catalogue contains records we hold — not
      whether two names look alike.

    **Reports; never acts.** Retracting a catalogue on an automated overlap
    check would fire D8's machinery from a weaker signal than D8 requires,
    and §0.5 forbids that kind of initiative. The finding is the output.

    **Bounded.** One catalogue fetch per proved id, and 18k artists' worth is
    not a background job, it is an outage — hence `limit`.

    A `SourceUnavailable` is counted and skipped rather than propagated: this
    pass is unattended and reports rather than deciding, so one flaky source
    must not abort the sweep — but it must never become a finding either,
    which would be §13.26 with consequences.
    """
    findings: list[dict] = []
    checked = 0
    errors = 0
    if limit <= 0:
        return {"checked": 0, "findings": findings, "errors": 0}

    for artist in db.artists_with_proved_ids_and_owned_albums(limit=limit):
        owned = db.owned_album_titles(artist["id"])
        if not owned:
            continue
        for column, source in _CROSS_REF_SOURCES:
            if artist[f"{column}_origin"] != artistresolve.ORIGIN_PROVED:
                continue
            value = artist[column]
            if value is None:
                continue
            client = getattr(sources, source, None)
            if client is None:
                continue
            checked += 1
            try:
                # album_key, not normalize_title: `owned` is the stored
                # albums.normalized_title, which keeps a symbol-only title.
                catalogue = {album_key(album.title)
                             for album in client.list_albums(value)
                             if album.title}
            except SourceUnavailable as exc:
                errors += 1
                log.warning("R14: %s catalogue for %s did not answer: %s",
                            source, artist["name"], exc)
                continue
            if owned & catalogue:
                continue
            findings.append({
                "artist_id": artist["id"], "name": artist["name"],
                "column": column, "value": str(value),
                "owned_titles": len(owned), "catalogue_titles": len(catalogue),
            })
            log.warning(
                "R14: %s holds a PROVED %s=%s whose catalogue (%d releases) "
                "contains none of its %d owned albums — reporting, not "
                "retracting", artist["name"], column, value,
                len(catalogue), len(owned))

    return {"checked": checked, "findings": findings, "errors": errors}


def _maybe_reprove(sources, db: Database, artist, reference_set, *,
                   name: str) -> dict:
    """`reprove_existing_artist` behind the gate, for the two exists-paths.

    Gated by SEEKR_PROVE_IDENTITY like everything else in A5: with it off,
    behaviour is what it was, and no request is spent.
    """
    empty = {"filled": [], "promoted": [], "contradicted": [],
             "name_origin": [], "examined": []}
    if artist is None:
        return empty
    if not settings.resolve_typed(db, "SEEKR_PROVE_IDENTITY"):
        return empty
    # B2′'s report rides the add path because that is the only place a
    # reference set exists: nothing persists one (A8), and the server has no
    # tag reading, so it cannot rebuild one for a row it already holds (C45).
    # The CLI sends one on both bulk paths since A3/A3b, which makes a scan
    # or import-collection run the driver for the report.
    return reprove_existing_artist(
        sources, db, artist, reference_set,
        name=strip_disambiguation(name),
        report_name_origin=settings.resolve_typed(
            db, "SEEKR_B2_REPORT_NAME_ORIGIN"))


def _origin_for(verdict) -> str:
    """A provisional id must not be stamped 'proved'. The origin column is
    the only place a later reader can tell a verified id from a hypothesis
    that happened to be worth fetching.

    Nor may an OVERLAP-decided id be stamped 'proved'. Both are verified and
    both sit in `artistresolve.VERIFIED_ORIGINS`, but they are different
    evidence -- 'proved' means two independent reference releases resolved to
    the id, 'overlap' means its catalogue holds releases we already attribute
    here. Collapsing them would make the column unable to answer the question
    it exists for, and would silently redefine every figure measured against
    `origin = 'proved'`.
    """
    if verdict.is_overlap:
        return artistresolve.ORIGIN_OVERLAP
    return (artistresolve.ORIGIN_PROVED if verdict.is_proved
            else artistresolve.ORIGIN_PROVISIONAL)


def add_and_sync_artist(
    sources: SourceRegistry,
    db: Database,
    *,
    source: str,
    source_artist_id: str,
    name: str,
    profile: Optional[str] = None,
    thumb: Optional[str] = None,
    discogs_id: Optional[int] = None,
    mb_id: Optional[str] = None,
    deezer_id: Optional[int] = None,
    monitor_mode: str = "all",
    resolve_cross_refs: bool = True,
    origins: Optional[dict] = None,
    drop_if_empty: bool = False,
    reference_set: Optional[dict] = None,
    album_executor: Optional[ThreadPoolExecutor] = None,
) -> dict:
    """Dedup → resolve missing cross-refs by name → add → initial sync.

    Returns a dict with ``status`` of:
      - ``"exists"`` if the artist is already known — no sync is run. The
        ``existed_by`` field is ``"cross_ref"`` when a supplied cross-reference
        matched an existing row, or ``"exact"`` when only the
        (source, source_artist_id) pair already existed. Callers that expose an
        HTTP contract use this to choose 409 vs 200.
      - ``"ok"`` after a fresh add + successful initial sync (``existed_by`` is
        ``None``).
      - ``"empty"`` when ``drop_if_empty`` is set and the initial sync completed
        cleanly but found no releases at all. The row is removed again and the
        caller should treat it as a failed resolution, not an add. ``artist_id``
        is the id the row briefly held, for logging only — it no longer exists.

    The result also carries ``artist_id`` and (for ``"ok"``) ``albums_synced``
    / ``tracks_fetched``. On a sync failure the freshly-added artist is rolled
    back and the exception re-raised, so a partial add never lingers.

    This is the logic POST /artists used to inline; it lives here so the
    Last.fm tag importer reuses the exact same dedup/resolve/add/sync path.
    May raise ValueError (via find_artist_by_any_cross_ref) when the supplied
    cross-refs point at conflicting existing rows — callers decide how to
    surface that.

    `album_executor` is handed to the initial sync's track fetch. Supply it
    from a bulk caller — one shared pool for the whole run, as
    sync_all_artists does — or the sync builds a fresh short-lived pool for
    this one artist. A single-artist caller (POST /artists, the Add page)
    leaves it None, where a per-call pool is the right answer.

    `origins` overrides where a *supplied* cross-ref id came from (see
    artistresolve.ORIGINS). Anything passed as an argument defaults to
    `'supplied'`, because that is what the word means: POST /artists and the
    Add page were genuinely handed these ids. `_import_artist_list._do`
    name-resolves its own ids moments before calling and overrides to
    `'name'`. The origin must come from the caller and never be inferred here
    from `source == "musicbrainz"` — that inference is the defect (a guess
    arriving indistinguishable from a fact), not a shortcut around it.

    `reference_set` is the evidence the caller holds for this artist —
    releases, tracks and tags attributable to it by something other than our
    own name search. Shape: `referenceset.SCHEMA_VERSION` / `origin` /
    `releases[]`.

    **A5 consults it, when `SEEKR_PROVE_IDENTITY` is on** (on by
    default since v2). It
    governs three things, in this order:

    1. the **anchor** (`source`/`source_artist_id`), which was previously
       taken as declared — R1's door two;
    2. which **cross-references** get attached at all, replacing the
       name-resolution block below — R1's door one;
    3. for an artist that ALREADY exists, whether ids it is missing or holds
       provisionally can now be proved — R11 / §5.11 step 5, which is what
       makes a refusal recoverable rather than permanent.

    With the gate off, none of that runs and no request is spent.
    """
    blocked_keys, blocked_mb_ids = db.blocked_artist_keys()
    if (normalize_title(name or "") in blocked_keys and name) or (
            mb_id and mb_id.strip().lower() in blocked_mb_ids):
        # Every add door lands here -- the manual Add page, the importers, the
        # scan's POST /artists. A blocked name is no longer refused outright:
        # the row is held as a local placeholder so that if the collection has
        # albums under the name, they have somewhere to live. Nothing is
        # resolved and nothing is synced, which is the part the block was
        # always about.
        held_id, created = db.add_local_artist(name)
        log.info("holding blocked name %r as local placeholder %d",
                 name, held_id)
        return {
            "status": "blocked",
            "existed_by": None,
            "artist_id": held_id,
            "created": created,
            "albums_synced": 0,
            "tracks_fetched": 0,
        }

    # Every id present as an argument is 'supplied' unless the caller says
    # otherwise; ids resolved further down add their own origin as they are
    # found. Caller keys are kept verbatim rather than filtered, so db's
    # validation still sees (and rejects) a bogus column name.
    cross_ref_origins: dict[str, str] = dict(origins or {})
    for _col, _val in (("mb_id", mb_id), ("discogs_id", discogs_id),
                       ("deezer_id", deezer_id)):
        if _val is not None:
            cross_ref_origins.setdefault(_col, artistresolve.ORIGIN_SUPPLIED)

    existing = db.find_artist_by_any_cross_ref(
        discogs_id=discogs_id,
        mb_id=mb_id,
        deezer_id=deezer_id,
    )
    if existing is not None:
        return {
            "status": "exists",
            "existed_by": "cross_ref",
            "artist_id": existing["id"],
            "albums_synced": 0,
            "tracks_fetched": 0,
            # A8/R11: the caller may be re-POSTing an artist we already hold
            # with a reference set that has GROWN since — §5.11 step 5's
            # "§5 re-runs with a proof-grade reference set". This return used
            # to happen before prove_identity was ever reached, so that
            # re-run never occurred and a refusal was permanent in practice.
            "reproved": _maybe_reprove(sources, db, existing, reference_set,
                                       name=name),
            # Every cross-ref here was supplied by the caller, so this is a
            # fact-to-fact backfill: one id found the row, the others are what
            # the same caller knows about the same artist. Note the clash guard
            # inside set_artist_cross_refs cannot fire on this path —
            # find_artist_by_any_cross_ref has already raised if the supplied
            # ids point at different rows. It earns its keep below, where an id
            # resolved by name can belong to a row other than the one the
            # INSERT collided with.
            "cross_refs_written": _backfill_cross_refs(
                db, existing["id"], name, "supplied cross-ref",
                discogs_id=discogs_id, mb_id=mb_id, deezer_id=deezer_id,
                origins=cross_ref_origins),
        }

    # The evidence the caller holds for this artist (A3/D12). Logged whether
    # or not the gate is on, because "what evidence arrived" and "what was
    # decided from it" are different questions and the first one is the only
    # way to tell a refusal apart from an empty-handed caller.
    if reference_set is not None and not referenceset.is_empty(reference_set):
        log.info(
            "reference set for %s: %d releases (origin=%s)",
            name, len(reference_set.get("releases") or []),
            reference_set.get("origin"),
        )

    # If the caller didn't supply cross-refs for the other sources, fall back
    # to name-based resolution so the initial sync has IDs to work with — and
    # so the artist's detail page can link out to every source. Resolve by the
    # de-disambiguated name: the stored name keeps the Discogs "(2)" suffix,
    # but the source catalogs don't know about it, so searching with it misses.
    #: Ids attached on ONE reference release, whose catalogues are quarantined
    #: after the initial sync (D4). (source, source_artist_id) pairs.
    provisional_ids: list[tuple] = []
    #: Ids A5 PROVED, so a later collision on one is evidence rather than a
    #: guess disagreeing. {column: value}.
    proved_ids: dict[str, str] = {}

    gate_on = bool(settings.resolve_typed(db, "SEEKR_PROVE_IDENTITY"))

    # R1, door two — the anchor the row is CREATED under, which task 6's
    # cross-reference door does not touch. add_and_sync_artist has never
    # validated the incoming source/source_artist_id; it is taken as
    # declared, and the collection importer reaches it with a guessed anchor
    # whenever tag resolution fails, because _resolve_or_add_for_album falls
    # through to _resolve_from_name — a bare Discogs name search whose top
    # hit becomes the artist's identity (§1.2).
    if gate_on and reference_set and not referenceset.is_empty(reference_set):
        anchor = prove_identity(
            sources, reference_set, source, name=strip_disambiguation(name))
        # ONLY a proved DISAGREEMENT is a contradiction. Silence is not:
        # 6.6% of owned artists carry no release key at all, and refusing
        # every anchor A5 cannot prove would refuse most adds. A PROVISIONAL
        # disagreement is not one either — refusing an import on one
        # reference release is the guessing this design removes.
        if anchor.is_proved and str(anchor.artist_id) != str(source_artist_id):
            db.record_anchor_dispute(
                name=name, source=source, declared=str(source_artist_id),
                proved=str(anchor.artist_id), evidence=anchor.evidence)
            if drop_if_empty:
                # An import: refuse. A row created under a guessed anchor
                # would carry someone else's discography, and drop_if_empty
                # is what marks the caller as an importer rather than a
                # human who picked this artist.
                log.warning(
                    "A5 refused the anchor for %s: declared %s:%s but the "
                    "reference set proves %s",
                    name, source, source_artist_id, anchor.artist_id)
                return {"status": "anchor_refused", "existed_by": None,
                        "artist_id": None, "albums_synced": 0,
                        "tracks_fetched": 0, "cross_refs_written": {}}
            # An owned artist is never dropped: it owns files, so the row
            # must exist. The dispute is recorded rather than acted on.
            log.warning(
                "anchor dispute for %s (declared %s:%s, proved %s) — keeping "
                "the row because it may own albums",
                name, source, source_artist_id, anchor.artist_id)

    if resolve_cross_refs and settings.resolve_typed(
            db, "SEEKR_PROVE_IDENTITY"):
        # A5: an id is attached only when the reference set proves it (R1).
        # Runs BEFORE db.add_artist, so the row is created holding only proved
        # ids and the cross-ref UNIQUE indexes unify namespaces for free --
        # that is section 4's component rule, executed by an index (D10). No
        # component pass is needed.
        #
        # MUSICBRAINZ FIRST, and the order is load-bearing: stage 1b follows a
        # PROVED MBID to its sibling Deezer and Discogs ids, and it is most of
        # Deezer's reach (67.6% from stage 1 alone against 82.5% with it).
        # Resolving MusicBrainz last would leave proved_mb_id None for the two
        # sources that need it, so stage 1b would never fire.
        resolve_name = strip_disambiguation(name)
        # A supplied MBID is already authoritative (the 2026-08-01 ruling), so
        # it may be followed to its siblings without being re-proved.
        proved_mb_id = mb_id if mb_id else None

        if source != "musicbrainz" and mb_id is None:
            verdict = prove_identity(
                sources, reference_set, "musicbrainz", name=resolve_name)
            if verdict.status == identityproof.REFUSED:
                log.info("A5 refused mb_id for %s: %s", name, verdict.reason)
            else:
                mb_id = verdict.artist_id
                cross_ref_origins["mb_id"] = _origin_for(verdict)
                if verdict.is_overlap:
                    # NOT promoted to `proved_mb_id`. Stage 1b follows a
                    # PROVED MBID by rule, because following anything weaker
                    # launders one judgement into three -- and this build
                    # changes what stage 2 can decide, not what stage 1b is
                    # allowed to follow. The id is attached; it just does not
                    # get to choose the other two sources' ids.
                    pass
                elif verdict.is_proved:
                    proved_mb_id = verdict.artist_id
                    proved_ids["mb_id"] = str(verdict.artist_id)
                else:
                    # NOT followed to its siblings: laundering one hypothesis
                    # into three is the fusion this design removes.
                    provisional_ids.append(("musicbrainz", verdict.artist_id))

        for column, target in (("deezer_id", "deezer"),
                               ("discogs_id", "discogs")):
            if source == target:
                continue
            if (deezer_id if target == "deezer" else discogs_id) is not None:
                # Supplied by the caller. A5 governs what gets ATTACHED; an id
                # already in hand is not ours to take away.
                continue
            verdict = prove_identity(
                sources, reference_set, target, name=resolve_name,
                proved_mb_id=proved_mb_id)
            if verdict.status == identityproof.REFUSED:
                log.info("A5 refused %s for %s: %s",
                         column, name, verdict.reason)
                continue
            value = int(verdict.artist_id)
            if target == "deezer":
                deezer_id = value
            else:
                discogs_id = value
            cross_ref_origins[column] = _origin_for(verdict)
            if verdict.is_overlap:
                # Attached and NOT quarantined -- ORIGIN_OVERLAP is in
                # VERIFIED_ORIGINS. Deliberately kept out of `proved_ids`:
                # that dict feeds `record_proved_collision`, and m028's whole
                # purpose is to make the A5-PROVED population countable so
                # R20-vs-A9 can be settled from data rather than argument.
                # Mixing a second kind of evidence into it corrupts the one
                # number that decision rests on.
                pass
            elif verdict.is_proved:
                proved_ids[column] = str(verdict.artist_id)
            else:
                # D4: attached so its catalogue is FETCHED, then quarantined.
                # Withholding the id would discard the catalogue, which is
                # what section 0.3 forbids.
                provisional_ids.append((target, verdict.artist_id))
    elif resolve_cross_refs:
        resolve_name = strip_disambiguation(name)
        # The supplied MB id (when the caller anchors on MusicBrainz) is the
        # authoritative identity; below, an overlap-verified one joins it. A
        # *name* search for the other sources returns
        # the most popular namesake, which for a same-named-but-distinct artist
        # is the wrong entity — and attaching its id fuses the two into one row
        # (Portuguese "Mísia" collapsing into Japanese "MISIA"). _resolve_distinct
        # drops such a cross-ref when it provably belongs to a different MB
        # artist, so the new artist lands as its own row and syncs its own
        # discography. See add_artist's cross-ref UNIQUE dedup.
        authoritative_mb_id = mb_id
        if source != "musicbrainz" and mb_id is None:
            # Guarded: a bare name search here is what attached a namesake's
            # MBID to a row anchored elsewhere, splitting one artist in two
            # and stealing the id from the artist that owned it.
            mb_id, origin = _resolve_mb_guarded(
                sources, source, source_artist_id, resolve_name)
            if origin:
                cross_ref_origins["mb_id"] = origin
            if origin in artistresolve.VERIFIED_ORIGINS:
                # This branch is the one place authoritative_mb_id was
                # unconditionally None — the anchor is not MusicBrainz and the
                # caller supplied no MBID — so both _resolve_distinct calls
                # below could refuse nothing, on precisely the path that mints
                # duplicates. An MBID settled by catalogue overlap is evidence,
                # not a guess, so handing it over only ever turns "never
                # refuses" into "refuses when it can prove a conflict".
                #
                # Deliberately narrower than a supplied id's authority: a
                # merely name-resolved MBID is NOT promoted here. It keeps the
                # authority it already has when a caller passes it in (the
                # 2026-08-01 ruling — demoting there would switch the guard
                # off and invite fusion), but granting brand-new authority to
                # a coin flip is a different act, and one nothing here needs.
                authoritative_mb_id = mb_id
        if source != "deezer" and deezer_id is None:
            deezer_id = _resolve_distinct(
                sources.deezer, db, resolve_name, "deezer_id",
                authoritative_mb_id)
            if deezer_id is not None:
                cross_ref_origins["deezer_id"] = artistresolve.ORIGIN_NAME
        if source != "discogs" and discogs_id is None:
            discogs_id = _resolve_distinct(
                sources.discogs, db, resolve_name, "discogs_id",
                authoritative_mb_id)
            if discogs_id is not None:
                cross_ref_origins["discogs_id"] = artistresolve.ORIGIN_NAME

    artist_id, created = db.add_artist(
        source=source,
        source_artist_id=source_artist_id,
        name=name,
        profile=profile,
        thumb=thumb,
        discogs_id=discogs_id,
        mb_id=mb_id,
        deezer_id=deezer_id,
        monitor_mode=monitor_mode,
        origins=cross_ref_origins,
    )

    # An artist re-added by its exact (source, source_artist_id) with no
    # cross-refs supplied slips past the pre-check above; db.add_artist still
    # recognises the existing row and reports created=False. The discography is
    # already present, so re-running sync would just burn rate-limited calls.
    if not created:
        # A5: this is also where a PROVED id collides with another row, and
        # it is worth recording precisely because it does not look like a
        # failure. add_artist catches the UNIQUE violation and hands back the
        # conflicting row (verified against real sqlite — it does NOT raise),
        # so the new artist is silently bound to the existing one and the
        # caller is told "already known".
        #
        # Under the old rules that was two guesses disagreeing and there was
        # nothing to learn from it. Under A5 a proved id landing on another
        # row is evidence the two rows are ONE artist.
        #
        # Nothing is merged here on purpose. R20 says merge; A9 says report
        # when both rows own albums; those contradict for exactly the
        # population with the strongest evidence. m028 makes that population
        # countable so the rule can be chosen from a number.
        #
        # Only PROVED ids are recorded. A provisional id is a hypothesis that
        # was worth fetching, and counting its collisions would fill the
        # table with the weakest evidence — the opposite of its purpose.
        for _column, _value in proved_ids.items():
            db.record_proved_collision(
                name=name, column=_column, value=_value,
                held_by_artist_id=artist_id,
                evidence=[f"{_column}={_value} proved by A5"],
            )
        return {
            "status": "exists",
            "existed_by": "exact",
            "artist_id": artist_id,
            "albums_synced": 0,
            "tracks_fetched": 0,
            # A8/R11, as above. This branch is reached by a bare re-add and by
            # a cross-ref index collision, and both can carry new evidence.
            "reproved": _maybe_reprove(
                sources, db, db.get_artist(artist_id), reference_set,
                name=name),
            # This row was found by a cross-ref index collision, and some of
            # the ids that caused it were name-resolved just above rather than
            # supplied — an inference. We persist it anyway, because it is the
            # same inference this function already redraws identically on every
            # call: storing it changes what the work costs and whether anyone
            # can see it, not which row the caller ends up bound to. Hence the
            # log line — it is the whole audit trail for a durable guess.
            #
            # What bounds the risk is _resolve_distinct above: when the row a
            # name-resolved id belongs to carries a *different* mb_id, it drops
            # the id and no collision happens at all. So this path is only ever
            # reached for a row with no mb_id to contradict — which is exactly
            # the row that can never defend itself against a later fusion, and
            # the reason to give it one.
            "cross_refs_written": _backfill_cross_refs(
                db, artist_id, name, "dedup on add",
                discogs_id=discogs_id, mb_id=mb_id, deezer_id=deezer_id,
                origins=cross_ref_origins),
        }

    try:
        report = sync_artist(
            sources, db, artist_id, album_executor=album_executor,
        )
    except Exception:
        db.remove_artist(artist_id)
        log.exception("initial sync failed for %s, rolled back", name)
        raise

    # A sync that SUCCEEDED and found nothing did not fail — it resolved the
    # wrong identity. Rolling back only on an exception left those rows behind:
    # an MB entity carrying the right name and no release groups produces a
    # shell artist with nothing to want and nothing to own, and because the
    # sync had no errors synced_at is stamped, which puts the row permanently
    # outside --skip-synced-within. Nothing ever revisits it.
    #
    # Both conditions matter. Zero albums WITH errors is a source outage, not a
    # bad identity: sync_artist withholds synced_at in that case precisely so a
    # later pass fills the row in, and dropping it would discard a real artist
    # over a transient failure.
    #
    # Opt-in, because "found nothing" only means "wrong artist" when something
    # guessed the identity. The importers resolve names in bulk and are where
    # the shells came from; POST /artists and the Add page were handed an
    # artist a human picked, and refusing that is a separate decision.
    if drop_if_empty and not report.albums_synced and not report.errors:
        # An owned artist is never dropped: the row is backed by audio on
        # disk, and deleting one is the single thing this design must never
        # do. import-collection does not pass drop_if_empty today, so this
        # changes no behaviour — it makes an invariant out of a convention,
        # before A5 gives something new the power to return "nothing proved".
        #
        # Inside the empty-sync branch on purpose: asking on every add would
        # spend a query per artist answering a question nobody asked.
        if db.artist_has_owned_albums(artist_id):
            log.warning(
                "not dropping %s despite an empty sync: it owns albums", name)
            return {
                "status": "ok",
                "existed_by": None,
                "artist_id": artist_id,
                "albums_synced": report.albums_synced,
                "tracks_fetched": report.tracks_fetched,
                "cross_refs_written": {},
            }
        db.remove_artist(artist_id)
        log.warning(
            "Not adding %s: its sources returned no releases at all "
            "(mb=%s deezer=%s discogs=%s). The name resolved to an identity "
            "with no catalogue, so the row was dropped rather than left as an "
            "empty artist.",
            name, mb_id, deezer_id, discogs_id,
        )
        return {
            "status": "empty",
            "existed_by": None,
            "artist_id": artist_id,
            "albums_synced": 0,
            "tracks_fetched": 0,
            "cross_refs_written": {},
        }

    # D4: a catalogue fetched under a hypothesis. Every row it produced is
    # flagged -- visible and wantable, contributing no evidence to any later
    # identity decision. Withholding the id instead would never fetch the
    # catalogue at all, which is discarding it, and P0.2 measured that both
    # stage 1 lookups answer only 77% of the time.
    #
    # AFTER the sync, because upsert_albums is what creates the provenance
    # rows -- flagging before it would update an empty set and silently do
    # nothing. After the drop too: a dropped row's provenance has cascaded
    # away, and this flags by (source, source_artist_id) across the whole
    # table, so running it then would reach rows belonging to whatever else
    # shares that id.
    for prov_source, prov_id in provisional_ids:
        flagged = db.quarantine_provenance(prov_source, prov_id)
        log.info("quarantined %d album(s) for %s under provisional %s:%s",
                 flagged, name, prov_source, prov_id)

    return {
        "status": "ok",
        "existed_by": None,
        "artist_id": artist_id,
        "albums_synced": report.albums_synced,
        "tracks_fetched": report.tracks_fetched,
        # A fresh row was inserted with these ids already on it, so there is
        # nothing to backfill. Reported for a uniform shape across all three
        # exits — callers can read the key without checking status first.
        "cross_refs_written": {},
    }


# ---------------------------------------------------------------------------
# Last.fm tag importer
# ---------------------------------------------------------------------------


def import_lastfm_tag(
    sources: SourceRegistry,
    db: Database,
    tag: str,
    count: int = 25,
    monitor_mode: str = "all",
    *,
    offset: int = 0,
    want_scope: str = "all",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict:
    """Import `count` artists of a Last.fm tag, skipping the first `offset`.

    Fetches the tag's top artists (ranked by popularity), skips the first
    `offset` of them, then adds (and initial-syncs) the next `count`. Skipping
    lets a caller reach lesser-known artists further down the ranking. Artists
    carrying a MusicBrainz id are anchored on MusicBrainz; those without one
    (Last.fm leaves the field empty for many) are resolved by name against
    MusicBrainz, Deezer, then Discogs. Only artists no source can resolve are
    skipped and tallied.

    See ``_import_artist_list`` for the shared add/sync mechanics and the
    summary shape (the seed label here is ``tag``).
    """
    artists = sources.lastfm.top_artists_for_tag(tag, count, offset=offset)
    return _import_artist_list(
        sources, db, artists,
        seed_key="tag", seed_value=tag,
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
    )


def import_chosen_artist(
    sources: SourceRegistry,
    db: Database,
    *,
    name: str,
    mb_id: str,
    monitor_mode: str = "all",
    want_scope: str = "none",
    popular_top_n: Optional[int] = None,
    fetch_genres: bool = False,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict:
    """Import one artist the operator picked out of an ambiguity report.

    `_resolve_mb_anchor` refuses a name MusicBrainz holds several real artists
    for, and reports the candidates instead. This is the other half: the
    operator has chosen, so the choice is honoured directly.

    Routed through `_import_artist_list` rather than `add_and_sync_artist` so
    the result is the import that would have happened anyway — same anchor,
    same monitor mode, same want scope, same summary shape. `_do` takes the
    supplied-mbid branch, which means **the ambiguous name is never resolved
    again**: the guard cannot refuse a decision the operator has already made.

    The MBID's origin is left at `add_and_sync_artist`'s 'supplied' default,
    which is the truth — a human picked it off a list of candidates.

    `fetch_genres` rides along for the same reason the monitor/want settings
    do: four of the ListenBrainz importers can enrich genres, and an add that
    dropped the flag would land an artist visibly unlike every peer that came
    out of the same run.
    """
    return _import_artist_list(
        sources, db, [{"name": name, "mbid": mb_id}],
        seed_key="artist", seed_value=name,
        monitor_mode=monitor_mode,
        want_scope=want_scope, popular_top_n=popular_top_n,
        fetch_genres=fetch_genres,
        progress=progress,
    )


# ---------------------------------------------------------------------------
# ListenBrainz sitewide top-artists importer
# ---------------------------------------------------------------------------


def import_listenbrainz_chart(
    sources: SourceRegistry,
    db: Database,
    count: int = 25,
    *,
    range_: str = "all_time",
    offset: int = 0,
    monitor_mode: str = "all",
    want_scope: str = "all",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    fetch_genres: bool = False,
) -> dict:
    """Import the `count` most-scrobbled artists sitewide on ListenBrainz,
    skipping the first `offset`.

    Pulls ListenBrainz's sitewide artist ranking for the `range_` time window
    (see ``ListenBrainzClient.top_artists_sitewide``) and adds them through the
    shared importer. Artist-centric — there is no per-release wanting, so
    `want_scope` alone decides what lands on the Wanted page. ListenBrainz is
    MBID-native, so most entries anchor straight on MusicBrainz; the rare entry
    without an mbid is resolved by name (MusicBrainz → Deezer → Discogs).

    ``getattr``-guarded on the ListenBrainz source: a partial registry (some
    test stand-ins omit it) yields no artists rather than raising. See
    ``_import_artist_list`` for the shared mechanics and summary shape (the seed
    label here is ``chart``, valued with the time range).
    """
    lb = getattr(sources, "listenbrainz", None)
    artists = (
        lb.top_artists_sitewide(range_, count, offset=offset) if lb else []
    )
    # R17: this chart is a popularity ranking, and an entry without an MBID
    # carries no tag, no seed and no track to fall back on. Name-resolving one
    # is the exact path that produces fusion, so it is skipped and counted
    # instead. Measured cost: 2.8% of entries.
    artists, skipped_no_mbid = _partition_by_identifier(
        artists, require_mbid=True)
    if skipped_no_mbid:
        log.info(
            "R17: skipped %d ListenBrainz chart entries with no artist_mbid "
            "(a popularity rank is not identity): %s",
            len(skipped_no_mbid),
            ", ".join(sorted(e.get("name", "?") for e in skipped_no_mbid)),
        )
        # R19: these are drops under R18 and were reaching the operator only
        # as a log line and a per-run count, both of which die with the
        # process. They are filtered out BEFORE _import_artist_list, so the
        # one call site that records a drop never sees them -- which left the
        # one residue section 5.10 says it cannot escalate as the one class
        # with no persistent evidence. The identifier tried is the absence
        # itself: LB's popularity API is MBID-only, so "no artist_mbid" IS
        # the whole ladder for this door.
        for entry in skipped_no_mbid:
            try:
                db.record_import_drop(
                    name=entry.get("name") or "?", door="chart",
                    identifiers_tried=["listenbrainz:no artist_mbid"],
                )
            except Exception:
                log.exception("could not record import drop for %s",
                              entry.get("name"))

    report = _import_artist_list(
        sources, db, artists,
        seed_key="chart", seed_value=range_,
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
        fetch_genres=fetch_genres,
    )
    # A count plus a log, never a work queue (R18/R19). The operator can see
    # what the rule cost without being handed anything to act on.
    if skipped_no_mbid:
        report["skipped_no_identifier"] = len(skipped_no_mbid)
    return report


# ---------------------------------------------------------------------------
# ListenBrainz fresh-releases importer (release-centric)
# ---------------------------------------------------------------------------


def _artist_keys(name: str, mbid: Optional[str]) -> set[str]:
    """Both identity keys for a discovered/owned artist: the lowercased
    MusicBrainz id (when present) and the casefolded name. Importers that
    dedup artists treat two entries as the same artist when *any* key matches,
    so a provider that omits the mbid (Last.fm often does) still collides with
    the same artist carried with an mbid elsewhere — and with a library row
    that has a name but no mb_id."""
    keys: set[str] = set()
    n = (name or "").strip()
    if n:
        keys.add(f"name:{n.casefold()}")
    m = (mbid or "").strip().lower()
    if m:
        keys.add(m)
    return keys


def _want_release_groups(
    db: Database, artist_id: int, rg_mbids: Iterable[str],
) -> dict:
    """Mark wanted the artist's albums whose MusicBrainz release-group id is in
    `rg_mbids` (a specific slice of the discography, not the whole thing).

    Only monitored, unowned albums are flipped — owned albums are left as-is
    (matched but not marked), and an already-wanted album is a no-op. Returns
    ``{albums_marked, releases_matched, releases_unmatched}``: matched is how
    many wanted release-groups exist as album rows for this artist, marked is
    how many of those this call newly flipped, unmatched is the rest (no such
    album — e.g. the release-group didn't survive dedup or the sync)."""
    wanted = {(m or "").strip() for m in rg_mbids if (m or "").strip()}
    if not wanted:
        return {"albums_marked": 0, "releases_matched": 0,
                "releases_unmatched": 0}

    def _rank(al: dict) -> int:
        # Among duplicate rows for one release-group (pre-dedup remnants the
        # m015 aliases haven't absorbed), prefer the most authoritative: an
        # owned row means we already have the release, a wanted row means
        # it's already queued, a monitored row is one the flip below can act
        # on. Without this, an ineligible duplicate that happens to sort
        # first would shadow a flippable one.
        if al.get("owned"):
            return 3
        if al.get("wanted"):
            return 2
        if al.get("monitored"):
            return 1
        return 0

    by_rg: dict[str, dict] = {}
    for al in db.get_albums_for_artist(artist_id):
        rg = (al.get("mb_release_group_id") or "").strip()
        if not rg:
            continue
        cur = by_rg.get(rg)
        if cur is None or _rank(al) > _rank(cur):
            by_rg[rg] = al

    matched = 0
    to_flip: list[int] = []
    for rg in wanted:
        al = by_rg.get(rg)
        if not al:
            continue
        matched += 1
        if al.get("owned"):
            continue
        if not al.get("wanted") and al.get("monitored"):
            to_flip.append(al["id"])
    if to_flip:
        # One transaction for the batch — a wide fresh import flips many
        # albums and per-row transactions cost a WAL fsync each.
        db.set_albums_wanted_bulk(to_flip, True)
    return {"albums_marked": len(to_flip), "releases_matched": matched,
            "releases_unmatched": len(wanted) - matched}


def import_listenbrainz_fresh(
    sources: SourceRegistry,
    db: Database,
    *,
    days: int = 7,
    sort: str = "release_date",
    past: bool = True,
    future: bool = False,
    monitor_mode: str = "all",
    want_scope: str = "none",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    fetch_genres: bool = False,
) -> dict:
    """Import artists behind ListenBrainz's fresh releases and want those
    specific new albums.

    Pulls the fresh-releases feed (``ListenBrainzClient.fresh_releases``) and
    hands it to the shared ``_import_release_feed`` machinery, which adds each
    artist and marks wanted exactly the release-groups that appeared in the feed
    for that artist. ``getattr``-guarded on the ListenBrainz source (a partial
    registry yields no releases). See ``_import_release_feed`` for the summary
    shape; the seed label here is ``fresh`` = the window.
    """
    lb = getattr(sources, "listenbrainz", None)
    releases = (
        lb.fresh_releases(days, sort=sort, past=past, future=future)
        if lb else []
    )
    return _import_release_feed(
        sources, db, releases,
        seed_key="fresh", seed_value=f"{days}d",
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
        fetch_genres=fetch_genres,
    )


def import_listenbrainz_releases_chart(
    sources: SourceRegistry,
    db: Database,
    count: int = 25,
    *,
    range_: str = "all_time",
    offset: int = 0,
    monitor_mode: str = "all",
    want_scope: str = "none",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    fetch_genres: bool = False,
) -> dict:
    """Import the `count` most-listened albums sitewide on ListenBrainz for the
    `range_` time window (skipping the first `offset`) and want exactly those
    charting albums.

    The album counterpart to ``import_listenbrainz_chart`` (which charts
    *artists* and can only derive albums after the fact). Pulls ListenBrainz's
    sitewide release-group ranking (``top_release_groups_sitewide``) — which
    names actual albums — and hands it to the shared ``_import_release_feed``
    machinery: each album's artist is added, and only that charting album is
    marked wanted. ``want_scope`` defaults to ``none`` so the chart alone
    decides what lands on the Wanted page (widen it to ``all``/``popular`` to
    *also* want each artist's broader discography).

    ``getattr``-guarded on the ListenBrainz source (a partial registry yields no
    albums). See ``_import_release_feed`` for the summary shape; the seed label
    here is ``albums_chart`` = the time range.
    """
    lb = getattr(sources, "listenbrainz", None)
    releases = (
        lb.top_release_groups_sitewide(range_, count, offset=offset)
        if lb else []
    )
    return _import_release_feed(
        sources, db, releases,
        seed_key="albums_chart", seed_value=range_,
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
        fetch_genres=fetch_genres,
    )


def _import_release_feed(
    sources: SourceRegistry,
    db: Database,
    releases: list[dict],
    *,
    seed_key: str,
    seed_value: str,
    monitor_mode: str = "all",
    want_scope: str = "none",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    fetch_genres: bool = False,
) -> dict:
    """Add the artists behind a list of releases and want those specific albums.

    The shared release-centric importer behind ``import_listenbrainz_fresh``
    (fresh-releases feed) and ``import_listenbrainz_releases_chart`` (sitewide
    album chart). `releases` is a flat list of release dicts in the shape both
    ``ListenBrainzClient.fresh_releases`` and ``top_release_groups_sitewide``
    emit (``{name, mbid, artist_mbids, release_group_mbid, ...}``).

    Groups the releases by artist, adds each artist through the shared
    ``_import_artist_list``, and — via a ``per_artist_hook`` — marks wanted
    exactly the release-groups that appeared for that artist (not the whole
    discography). Under `monitor_mode` ``all`` (the default) the hook re-asserts
    monitor-all on each artist so the albums qualify as wanted — including
    artists already in the library — and, when an existing artist's album has no
    row yet (its last sync predates the release), re-syncs that one artist and
    retries. `want_scope` defaults to ``none`` so the hook alone decides what
    lands on the Wanted page (set it to ``all``/``popular`` to *also* want the
    broader discography). With a non-``all`` monitor mode the albums stay
    unmonitored and are matched but not marked.

    The summary is the ``_import_artist_list`` shape (seed label
    ``seed_key`` = ``seed_value``) plus ``releases`` (feed artists kept),
    ``feed_albums_marked`` / ``feed_releases_matched`` /
    ``feed_releases_unmatched`` (summed over artists), and ``want_scope``.
    """
    # Group the flat release feed into one artist dict per artist, each
    # carrying the release-group mbids it contributed (order-preserving; dedup
    # on artist mbid when present, else casefolded name — matching how the
    # other importers key artists).
    by_key: dict[str, dict] = {}
    for r in releases:
        name = (r.get("name") or "").strip()
        rg = (r.get("release_group_mbid") or "").strip()
        if not name or not rg:
            continue
        mbid = (r.get("mbid") or "").strip() or None
        # A multi-artist release carries the *joint* credit string ("A & B")
        # as its name while anchoring on the first credited mbid; flag it so
        # the artist row isn't created under the joint credit (see below).
        joint = len(r.get("artist_mbids") or ()) > 1
        key = (mbid or "").lower() or f"name:{name.casefold()}"
        entry = by_key.setdefault(
            key, {"name": name, "mbid": mbid, "release_group_mbids": [],
                  "joint_credit": joint},
        )
        if not joint and entry["joint_credit"]:
            # A solo-credited release elsewhere in the feed names this artist
            # canonically; prefer it over a joint credit seen first.
            entry["name"] = name
            entry["joint_credit"] = False
        if rg not in entry["release_group_mbids"]:
            entry["release_group_mbids"].append(rg)
    artist_dicts = list(by_key.values())

    # Entries only ever seen under a joint credit would create a NEW artist
    # row named "A & B" while holding A's mbid and discography. Resolve the
    # anchor artist's canonical name with one MB lookup — best-effort (the
    # credit name stands on any failure), and skipped when the artist already
    # exists (dedup is by mbid, so the stored name wins anyway).
    mb = getattr(sources, "musicbrainz", None)
    for entry in artist_dicts:
        if not entry.pop("joint_credit", False):
            continue
        if mb is None or not entry["mbid"]:
            continue
        try:
            if db.find_artist_by_any_cross_ref(mb_id=entry["mbid"]):
                continue
        except Exception:
            pass  # conflicting/absent lookup — fall through to the MB name
        try:
            data = mb.get(f"/artist/{entry['mbid']}")
            canonical = (data.get("name") or "").strip() \
                if isinstance(data, dict) else ""
        except Exception:
            log.exception(
                "MB canonical-name lookup failed for %s", entry["mbid"])
            canonical = ""
        if canonical:
            entry["name"] = canonical

    tally_lock = threading.Lock()
    feed_tally = {
        "feed_albums_marked": 0,
        "feed_releases_matched": 0,
        "feed_releases_unmatched": 0,
    }

    def _hook(artist: dict, result: dict) -> None:
        artist_id = result["artist_id"]
        # The flip below only touches monitored albums. A freshly added
        # artist already carries this import's monitor mode, but one that was
        # already in the library keeps whatever mode it had — so under
        # monitor-all (the default), re-assert it first, exactly as
        # _want_all_unowned/_want_popular_unowned do on the other importers.
        if monitor_mode == "all":
            db.set_monitor_mode(artist_id, "all")
        stats = _want_release_groups(
            db, artist_id, artist["release_group_mbids"],
        )
        if (
            monitor_mode == "all"
            and stats["releases_unmatched"]
            and result.get("status") == "exists"
            and not resync_existing
        ):
            # A charting/just-released album often postdates an existing
            # artist's last sync, so its album row doesn't exist yet
            # (add_and_sync skips the sync for existing artists). Refresh this
            # one artist's discography and retry — without it the import
            # silently no-ops for exactly the artists the user already
            # follows. resync_existing=True already synced before the hook.
            try:
                sync_artist(sources, db, artist_id)
            except Exception:
                log.exception(
                    "release-feed re-sync failed for %s", artist["name"],
                )
            else:
                stats = _want_release_groups(
                    db, artist_id, artist["release_group_mbids"],
                )
        with tally_lock:
            feed_tally["feed_albums_marked"] += stats["albums_marked"]
            feed_tally["feed_releases_matched"] += stats["releases_matched"]
            feed_tally["feed_releases_unmatched"] += (
                stats["releases_unmatched"]
            )

    summary = _import_artist_list(
        sources, db, artist_dicts,
        seed_key=seed_key, seed_value=seed_value,
        # Release-centric: under the default monitor-all the hook (not a
        # whole/popular pass) does the wanting unless the caller widened
        # want_scope. A non-"all" mode is honored — but then the feed
        # albums stay unmonitored and the hook matches without marking,
        # leaving the wanted choice to the user like the other importers.
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
        per_artist_hook=_hook,
        fetch_genres=fetch_genres,
    )
    summary.update(releases=len(artist_dicts), want_scope=want_scope)
    summary.update(feed_tally)
    return summary


def _merge_similar_lists(
    primary: list[dict], secondary: list[dict], limit: int,
) -> list[dict]:
    """Interleave two ranked ``[{name, mbid}]`` similar-artist lists into one
    deduped list of at most `limit` artists, drawing fairly from both (primary
    first at each rank). Dedup matches on *either* identity key — MusicBrainz
    id or casefolded name (see ``_artist_keys``) — so the same artist surfaced
    by Last.fm without an mbid and by ListenBrainz with one is still added
    once. With an empty `secondary` the result is `primary` (deduped, capped),
    which keeps the Last.fm-only path unchanged.
    """
    out: list[dict] = []
    seen: set[str] = set()
    limit = max(1, int(limit))
    for i in range(max(len(primary), len(secondary))):
        for lst in (primary, secondary):
            if i >= len(lst):
                continue
            a = lst[i]
            name = (a.get("name") or "").strip()
            if not name:
                continue
            keys = _artist_keys(name, a.get("mbid"))
            if keys & seen:
                continue
            seen |= keys
            out.append(a)
            if len(out) >= limit:
                return out
    return out


def _listenbrainz_similar(
    sources: SourceRegistry, seed_mbid: Optional[str], count: int, offset: int,
) -> list[dict]:
    """ListenBrainz similar artists for `seed_mbid`, or ``[]`` when the source
    is absent (partial stand-in), the mbid is unknown, or the call fails. LB is
    optional discovery, so every failure degrades silently to no LB additions."""
    lb = getattr(sources, "listenbrainz", None)
    if lb is None or not seed_mbid:
        return []
    try:
        return lb.similar_artists(seed_mbid, count, offset=offset)
    except Exception:
        log.exception("ListenBrainz similar_artists failed for %s", seed_mbid)
        return []


def import_lastfm_similar(
    sources: SourceRegistry,
    db: Database,
    seed_artist: str,
    count: int = 25,
    monitor_mode: str = "all",
    *,
    offset: int = 0,
    want_scope: str = "all",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    include_listenbrainz: bool = True,
    seed_mbid: Optional[str] = None,
) -> dict:
    """Import `count` artists similar to `seed_artist`, skipping the first `offset`.

    Fetches the seed artist's similar artists (ranked by descending
    similarity) from Last.fm and — unless `include_listenbrainz` is False — also
    from ListenBrainz, whose MBID-keyed similarity graph complements Last.fm's.
    The two ranked lists are interleaved and deduped (see
    ``_merge_similar_lists``) into `count` artists, skipping the first `offset`.
    LB is MBID-seeded, so the seed's MusicBrainz id is resolved once (via
    `seed_mbid` when the caller already knows it — e.g. a library artist — else
    MusicBrainzClient.resolve_artist by name); if that fails, LB contributes
    nothing and the result is exactly the Last.fm list.

    Artists carrying a MusicBrainz id are anchored on MusicBrainz; those without
    one are resolved by name against MusicBrainz, Deezer, then Discogs. Only
    artists no source can resolve are skipped and tallied.

    See ``_import_artist_list`` for the shared add/sync mechanics and the
    summary shape (the seed label here is ``seed_artist``).
    """
    lastfm_artists = sources.lastfm.similar_artists(
        seed_artist, count, offset=offset,
    )
    artists = lastfm_artists
    if include_listenbrainz:
        mbid = seed_mbid
        if not mbid:
            # Same normalization as the shared resolve chain in
            # _import_artist_list: a disambiguated seed like "Bush (UK)"
            # would otherwise resolve to MB's best guess for the raw string.
            try:
                mbid = sources.musicbrainz.resolve_artist(
                    strip_disambiguation(seed_artist)
                )
            except Exception:
                log.exception(
                    "MB resolve for LB-similar seed %r failed", seed_artist,
                )
                mbid = None
        lb_artists = _listenbrainz_similar(sources, mbid, count, offset)
        artists = _merge_similar_lists(lastfm_artists, lb_artists, count)

    return _import_artist_list(
        sources, db, artists,
        seed_key="seed_artist", seed_value=seed_artist,
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
    )


def import_listenbrainz_similar_from_library(
    sources: SourceRegistry,
    db: Database,
    *,
    per_seed: int = 5,
    max_seeds: Optional[int] = None,
    monitor_mode: str = "all",
    want_scope: str = "all",
    popular_top_n: Optional[int] = None,
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    fetch_genres: bool = False,
) -> dict:
    """Grow the library from the artists you already own.

    For every library artist that has a MusicBrainz id, ask ListenBrainz for
    its `per_seed` most-similar artists (the MBID-keyed similarity graph — no
    name resolution needed, so the stored `mb_id` goes straight in as the
    seed). The neighbours from all seeds are pooled, deduped (on mbid, else
    casefolded name), and **artists already in the library are dropped up
    front** — the point is to discover new artists, not re-list owned ones.
    The remaining candidates are handed to ``_import_artist_list`` for the
    usual add / initial-sync / want-scope handling.

    `max_seeds` caps how many owned artists are used as seeds (they are taken
    in name order — the order ``db.get_artists`` returns), bounding the number
    of ListenBrainz calls this makes: one per seed. Keep `per_seed` modest and
    set `max_seeds` on a large library — this is a deliberately heavy,
    occasional operation.

    Returns the ``_import_artist_list`` summary (seed label ``library``) plus
    three extra counts: ``seeds_considered`` (owned artists used as seeds),
    ``seeds_used`` (seeds that returned at least one neighbour), and
    ``candidates`` (unique new artists actually fed to the importer). When
    ListenBrainz is absent (a partial source registry) every seed yields
    nothing and ``candidates`` is 0 — a safe no-op, not an error.
    """
    per_seed = max(1, int(per_seed))

    # cross_ref gives just {id, name, mb_id, deezer_id, discogs_id} with no
    # genre hydration — the identity columns we need for seeding and for the
    # already-owned dedup, and nothing heavy (no bios).
    library = db.get_artists(cross_ref=True, with_genres=False)

    seeds = [a for a in library if (a.get("mb_id") or "").strip()]
    if max_seeds is not None:
        seeds = seeds[: max(0, int(max_seeds))]

    # Every artist already owned, under both identity keys (mbid and name —
    # see _artist_keys), so a neighbour already in the library by *either*
    # identity is skipped rather than re-added: a neighbour arriving with an
    # mbid must still collide with a library row that has only a name.
    owned: set[str] = set()
    for a in library:
        owned |= _artist_keys(a.get("name") or "", a.get("mb_id"))

    # Gather each seed's neighbours in parallel — one blocking Labs call per
    # seed is the dominant cost on a large library, and the lane-pooled
    # client already serializes per-IP pacing. ex.map returns results in
    # seed order, so the dedup below stays deterministic regardless of
    # completion order.
    candidates: list[dict] = []
    seen: set[str] = set()
    seeds_used = 0
    if seeds:
        workers = _clamp_workers(
            min(len(seeds), default_parallel_artists(db))
        )
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="lb-seed",
        ) as ex:
            neighbour_lists = list(ex.map(
                lambda s: _listenbrainz_similar(
                    sources, s["mb_id"], per_seed, 0,
                ),
                seeds,
            ))
        for neighbours in neighbour_lists:
            if neighbours:
                seeds_used += 1
            for a in neighbours:
                name = (a.get("name") or "").strip()
                if not name:
                    continue
                keys = _artist_keys(name, a.get("mbid"))
                if keys & seen or keys & owned:
                    continue
                seen |= keys
                candidates.append(a)

    summary = _import_artist_list(
        sources, db, candidates,
        seed_key="library", seed_value=f"{len(seeds)} artists",
        monitor_mode=monitor_mode,
        want_scope=want_scope,
        popular_top_n=popular_top_n,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
        fetch_genres=fetch_genres,
    )
    summary["seeds_considered"] = len(seeds)
    summary["seeds_used"] = seeds_used
    summary["candidates"] = len(candidates)
    return summary


def backfill_similar_graph(
    sources: SourceRegistry,
    db: Database,
    *,
    batch: int = 200,
    ttl_days: Optional[int] = None,
    after_id: int = 0,
    max_workers: Optional[int] = None,
) -> dict:
    """Populate/refresh similar-artist edges for one batch of artists whose
    edges are missing or older than `ttl_days`, fetching in parallel.

    Resumable: each call takes the next `batch` stale artists with id above
    `after_id` (ordered by id) and every processed artist is stamped as
    fetched — even one the sources return nothing for — so a host-side driver
    loops to fill the whole library without re-doing work: feed each call the
    previous response's ``last_id`` and stop when ``remaining`` reaches 0 or
    a batch processes nothing (cursor exhausted). Returns
    ``{processed, stored, remaining, last_id}`` where remaining is the stale
    count *after* this batch and last_id is the highest artist id processed
    (None when the batch was empty).

    `ttl_days` defaults to SEEKR_SIMILAR_TTL_DAYS; 0 forces a re-fetch of
    every artist regardless of age (the cursor is what makes that sweep
    terminate — a just-refetched artist still counts as "stale" under ttl 0).
    The SEEKR_BUILD_SIMILAR_GRAPH gate is honoured: a disabled graph does no
    work and just reports the current remaining count."""
    if ttl_days is None:
        ttl_days = settings.resolve_typed(db, "SEEKR_SIMILAR_TTL_DAYS")
    if not settings.resolve_typed(db, "SEEKR_BUILD_SIMILAR_GRAPH"):
        return {
            "processed": 0, "stored": 0,
            "remaining": db.count_artists_needing_similar(ttl_days),
            "last_id": None,
        }
    count = settings.resolve_typed(db, "SEEKR_SIMILAR_COUNT")
    todo = db.artists_needing_similar(
        ttl_days, max(1, int(batch)), after_id=max(0, int(after_id)),
    )

    processed = 0
    stored = 0
    if todo:
        # Fetch is the dominant cost and the source clients pace themselves
        # per proxy lane, so gather in parallel; the per-artist DB write
        # serializes on the write lock, which is cheap.
        workers = _clamp_workers(min(len(todo), default_parallel_artists(db)))

        def _one(artist: dict) -> int:
            neighbors = fetch_similar_for_artist(sources, artist, count)
            db.replace_artist_similar(artist["id"], neighbors)
            return len(neighbors)

        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="similar-backfill",
        ) as ex:
            results = list(ex.map(_one, todo))
        processed = len(todo)
        stored = sum(results)

    remaining = db.count_artists_needing_similar(ttl_days)
    return {
        "processed": processed,
        "stored": stored,
        "remaining": remaining,
        "last_id": todo[-1]["id"] if todo else None,
    }


# ---------------------------------------------------------------------------
# Spotify playlist importer
# ---------------------------------------------------------------------------


# Track-title→album matching marks ONE album per matched title (playlist
# tracks mode and the popular-wanted scope alike); when several albums
# contain the track, prefer the canonical studio release over live takes and
# compilations. Lower rank wins; unknown types sort last.
_TRACK_MATCH_RELEASE_TYPE_RANK = {
    "Album": 0, "EP": 1, "Single": 2, "Live": 3, "Soundtrack": 4,
    "Compilation": 5,
}

# A popularity source's top-N is routinely several spellings of ONE song —
# measured over 120 artists, 5.7% of all slots are a repeat of a song already
# in the same list, and one artist's entire top-10 was "The Sound Of E" ten
# ways (remix, radio edit, mix-cut, two ASOT rips...). Counting each spelling
# separately spends the top-N budget on one song and reports a single missing
# song as many. These fold a decorated spelling onto its bare song title:
# trailing bracketed segments ("(feat. X)", "(Mixed)", "[Tune Of The Week]"),
# an inline "feat."/"with" credit, and a " - <version>" tail.
_SONG_VARIANT_BRACKETS = re.compile(r"\s*[\(\[][^\(\)\[\]]*[\)\]]")
# "with" is deliberately absent: it is an ordinary English word, and treating
# a bare one as a credit folds "Dancing With Myself" onto the unrelated song
# "Dancing" and loses one of the two. A genuine "(with Tove Lo)" credit is
# bracketed, so _SONG_VARIANT_BRACKETS already removes it.
_SONG_VARIANT_FEAT = re.compile(r"\s*\b(?:feat|ft|featuring)\b\.?\s.*$", re.I)

# Version words `trackbridge.MIX_TAIL_WORDS` does not carry, because it is
# tuned for a Deezer search query and these are not how a release is spelled
# there. Each one marks a different RENDERING of one song and never a song of
# its own — that is the bar for adding to this list.
_EXTRA_TAIL_WORDS = (
    "live", "acoustic", "unplugged", "demo", "mono", "stereo", "session",
    "sessions", "mixed", "unmixed", "remixes", "edits", "versions",
    "alternate", "take", "radio", "single", "original", "karaoke",
    "acapella", "cappella",
)

# " - <segment containing a KNOWN version word> ..." to the end.
#
# The known-word requirement is `trackbridge._MIX_TAIL_RE`'s rule, and it is
# here because the two modules used to disagree: this pattern was
# `\s+[-–]\s+.+$`, stripping ANY hyphen tail, which is exactly what
# trackbridge's comment warns against ("a bare hyphen is not evidence of a
# remix"). Harmless while the fold only grouped a source's own top-N list;
# once `_song_key` became the album matcher's fallback it decided what got
# marked wanted, and measured over 600 artists it folded "World 1" onto
# "World 1 - Beach Area", "Intro" onto "Intro - Rosalina Needs Help!" and
# "Title Screen" onto "Title Screen - Menus" — 37.4% of the risky folds.
#
# ONE deliberate difference from trackbridge: the word may sit anywhere in
# the tail segment rather than at its end. Theirs anchors with `\b...\b\s*$`,
# which leaves "Imagine - Remastered 2010" whole — fine for a search query,
# useless for the fold whose whole job is reaching the stored "Imagine".
# `[^-–]*` still confines the word to the first segment, so
# "Song - Part 1 - Live" strips only the tail that earned it.
_SONG_VARIANT_TAIL = re.compile(
    r"\s+[-–]\s+[^-–]*\b(?:"
    + "|".join(
        re.escape(w)
        for w in (*trackbridge.MIX_TAIL_WORDS, *_EXTRA_TAIL_WORDS)
    )
    + r")\b.*$",
    re.IGNORECASE,
)

# Cheap pre-check: the alphabet NONE of the three folds above can fire
# without. A title it does not match folds to exactly `normalize_title(t)`,
# so the caller can reuse that instead of paying for `_song_key` — measured
# over 6,000 tracks, the second fold was +182ms, roughly half the whole
# index build, and most real titles carry no decoration at all.
#
# MUST stay the union of the three patterns' trigger characters and words:
# a marker added above and forgotten here would silently stop folding, and
# nothing downstream can detect that. `test_song_key_hint_covers_every_fold`
# is what holds the two in step — false positives here are free, false
# negatives are the bug.
_SONG_VARIANT_HINT = re.compile(r"[(\[\-–]|\b(?:feat|ft|featuring)\b", re.I)

# How far past the requested song count to read the popularity list, so that
# collapsing variants still yields N distinct songs. One request either way —
# only the `limit` query parameter grows.
_POPULAR_VARIANT_OVERFETCH = 3


def _song_key(title: str) -> str:
    """Normalized key identifying the SONG behind a decorated track title.

    "Imagine - Remastered 2010", "Good Luck (Feat Lisa Kekaula)" and
    'The Sound Of E (ASOT 892) [Tune Of The Week] - Jorn van Deynhoven Remix'
    each collapse onto their bare song. Falls back to the plain normalized
    title when stripping would leave nothing — a title that is entirely
    parenthetical ("(Nice Dream)") must keep its own identity rather than
    folding onto every other all-bracketed title.

    Two jobs, both in `_want_albums_containing_track_groups`: it groups a
    source's spellings of one song, and it is the FALLBACK key the album
    match retries on once exact equality has missed. That second job does
    widen what gets marked wanted — deliberately, since decoration is the
    only recoverable share of the misses — so every fold added here must
    survive the question "would I want the album this now reaches?". The
    absent bare "with" below is the standing example of one that would not.
    """
    stripped = title
    previous = None
    while previous != stripped:
        previous = stripped
        stripped = _SONG_VARIANT_BRACKETS.sub("", stripped)
    stripped = _SONG_VARIANT_FEAT.sub("", stripped).strip()
    stripped = _SONG_VARIANT_TAIL.sub("", stripped).strip()
    return normalize_title(stripped) or normalize_title(title)


def _group_title_variants(
    titles: Iterable[str], limit: int,
) -> list[list[str]]:
    """Group `titles` into at most `limit` songs, most popular first.

    Each group holds every spelling of one song in the order the source
    ranked them, and the cap counts SONGS rather than titles — that is the
    point of the over-fetch: three spellings of the top song no longer crowd
    out the second and third songs. Blank titles are dropped.
    """
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    for title in titles:
        if not title or not title.strip():
            continue
        key = _song_key(title)
        if not key:
            continue
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(title)
    return [groups[key] for key in order[:max(0, limit)]]


def _iter_top_track_titles(
    sources: SourceRegistry, db: Database, artist_id: int, limit: int,
) -> Iterator[tuple[list[str], str]]:
    """Every popularity source's answer for an artist, one hop at a time, as
    ``(titles, source)`` — most popular first, empty answers skipped.

    Order: Last.fm keyed on the artist's mb_id; Last.fm by (de-disambiguated)
    name — Last.fm's mbid index is patchy; ListenBrainz by mb_id; Deezer
    /artist/{id}/top via deezer_id. Lazy, so a caller that is satisfied by
    the first answer spends exactly the requests the old first-answer chain
    did, and nothing past it.

    Every hop is null-tolerant and exception-swallowing (an import worker
    thread must never die here).
    """
    artist = db.get_artist(artist_id)
    if not artist:
        return
    name = strip_disambiguation(artist["name"])

    def _hop(label: str, call) -> list[str]:
        try:
            hits = call() or []
        except Exception:
            log.exception("%s top_tracks failed for artist %s",
                          label, artist_id)
            return []
        return [t.title for t in hits[:limit]]

    if artist["mb_id"]:
        titles = _hop("Last.fm", lambda: sources.lastfm.top_tracks(
            mbid=artist["mb_id"], limit=limit))
        if titles:
            yield titles, "lastfm"
    titles = _hop("Last.fm", lambda: sources.lastfm.top_tracks(
        name=name, limit=limit))
    if titles:
        yield titles, "lastfm"

    # ListenBrainz popularity is MBID-only (no name lookup). It needs
    # LISTENBRAINZ_TOKEN: keyless, it answered 401 on all but one of a dozen
    # calls (2026-10-02; the one 200 was a cached famous artist), so with no
    # token the hop is skipped rather than spent on a known refusal.
    # `listenbrainz` is guaranteed on the real registry; getattr keeps
    # partial source stand-ins tolerant of its absence (and of has_token's).
    lb = getattr(sources, "listenbrainz", None)
    if (lb is not None and artist["mb_id"]
            and getattr(lb, "has_token", True)):
        titles = _hop("ListenBrainz", lambda: lb.top_tracks(
            mbid=artist["mb_id"], limit=limit))
        if titles:
            yield titles, "listenbrainz"

    if artist["deezer_id"]:
        titles = _hop("Deezer", lambda: sources.deezer.top_tracks(
            artist["deezer_id"], limit=limit))
        if titles:
            yield titles, "deezer"


def _fetch_top_track_titles(
    sources: SourceRegistry, db: Database, artist_id: int, limit: int,
) -> tuple[list[str], Optional[str]]:
    """The FIRST popularity source to answer for an artist: ``(titles,
    source)`` with source 'lastfm' | 'listenbrainz' | 'deezer', or
    ``([], None)`` when none does. See ``_iter_top_track_titles`` for the
    order; ``want_popular_for_artist`` reads further when the first answer
    does not fit the artist's catalogue."""
    return next(_iter_top_track_titles(sources, db, artist_id, limit),
                ([], None))


# How much of a popularity answer must match the artist's own catalogue
# before it is believed without asking the next source.
#
# Why an answer needs checking at all — measured 2026-10-02 against the live
# APIs, 57 MusicBrainz artists sharing 30 common names: Last.fm answered 54
# of them BY MBID, and 28 of those 54 answers were a page Last.fm files
# under a different MBID — "Nirvana, 60s band from the UK" is handed US
# Nirvana's chart. The page's MBID cannot decide it: it differs for the
# famous artists too (Last.fm files "Bob Marley" and "Kiss" under other
# MusicBrainz entities, none of them merges), so a refuse-on-mismatch rule
# would refuse KISS's correct chart. What does decide it is whether the
# titles are this artist's songs, and the catalogue already in hand says.
#
# 0.5 sits far from both populations: a right chart matches most of its
# songs (unmatched ran 2.4% for mainstream artists and 10–20% for the long
# tail, measured 2026-08-27), and a namesake's chart matches almost none.
_POPULAR_ACCEPT_MATCH_RATE = 0.5


def _song_candidates(
    spellings: list[str],
    index: dict[str, list[dict]],
    loose_index: dict[str, list[dict]],
) -> tuple[list[dict], bool]:
    """The albums holding one song, by the matcher's two-tier ladder, and
    whether the loose tier was needed: ``(candidates, loose)``.

    Tier 1 is the union of every spelling's word-for-word hits. Only when
    that is empty does tier 2 retry on `_song_key`, which folds "(feat. X)",
    "[Tune Of The Week]" and a " - <version>" tail off both sides. Measured
    2026-08-27 over 120 long-tail artists: decoration is 44 of 158 misses,
    the only share a title rule can recover — the remaining 58% are the
    source attributing another act's record to this artist, which nothing
    here can reach because the recording is not in the catalogue.

    Strictly a FALLBACK, never merged into tier 1: an exact hit is stronger
    evidence than a stripped one, so a compilation that holds the real
    title must beat a studio album that only holds a decorated spelling,
    even though the matcher's tie-break would prefer the studio album.

    The ONE statement of the ladder: the fit check (`_count_matched_songs`)
    and the marking (`_want_albums_containing_track_groups`) both call it,
    so they cannot disagree about what "in the catalogue" means.
    """
    candidates = _lookup_spellings(index, spellings)
    if candidates:
        return candidates, False
    candidates = _lookup_spellings(loose_index, spellings, key=_song_key)
    return candidates, bool(candidates)


def _count_matched_songs(
    groups: list[list[str]],
    index: dict[str, list[dict]],
    loose_index: dict[str, list[dict]],
) -> int:
    """How many of `groups` (songs) the catalogue holds (`_song_candidates`)."""
    return sum(
        1 for spellings in groups
        if spellings and _song_candidates(spellings, index, loose_index)[0]
    )


def want_popular_for_artist(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    *,
    top_n: Optional[int] = None,
    album_executor: Optional[ThreadPoolExecutor] = None,
) -> dict:
    """Mark wanted the albums best containing the artist's top-N most-
    streamed tracks (Last.fm, then ListenBrainz/Deezer).

    The first source's answer is checked against the artist's own
    catalogue. When less than ``_POPULAR_ACCEPT_MATCH_RATE`` of its songs
    are there — the signature of a source answering for a namesake — the
    next source is asked, and the answer matching the most songs wins
    (earlier source on a tie). The first answer is always a candidate, so
    this never matches fewer songs than taking it would; an answer that fits
    costs nothing extra.

    Returns the _want_albums_containing_tracks stats dict plus
    {"top_tracks_found": int, "popularity_source": str | None,
    "popularity_sources_tried": int}.
    When no source has popularity data, marks NOTHING wanted (the caller
    chose a narrow scope; flooding the whole discography would be worse)
    and returns top_tracks_found=0 so callers can surface it.
    """
    no_data = {
        "tracks_matched": 0,
        "tracks_owned": 0,
        "tracks_unmatched": 0,
        "albums_marked": 0,
        "tracks_resolved_loose": 0,
        "unmatched": [],
        "top_tracks_found": 0,
        "popularity_source": None,
        "popularity_sources_tried": 0,
    }
    if db.is_artist_blocked(artist_id):
        # Same shape as the "no popularity data" exit below: nothing was
        # marked, and the caller reads top_tracks_found to say so.
        log.info("skipping popularity fetch for blocked artist %s", artist_id)
        return no_data
    n = top_n if top_n else (
        settings.resolve_typed(db, "SEEKR_POPULAR_TRACKS_DEFAULT") or 10
    )
    # Read deeper than n and collapse variants back to n songs: see
    # _group_title_variants. Still a single request per source.
    answers = _iter_top_track_titles(
        sources, db, artist_id, n * _POPULAR_VARIANT_OVERFETCH,
    )
    first = next(answers, None)
    if first is None:
        log.info(
            "no popularity data for artist %s — nothing marked wanted",
            artist_id,
        )
        return no_data

    # Built once, after we know some source answered (so an artist with no
    # popularity data still costs no track fetch), and shared by the fit
    # check and the marking below.
    indexes = _catalogue_title_indexes(
        sources, db, artist_id, album_executor=album_executor,
    )

    # Nothing stored to check against (no listings yet, or the fetch just
    # failed): every answer would score 0 and the first would win the tie
    # anyway, so asking the rest only spends requests.
    catalogue_empty = not indexes[0] and not indexes[1]

    best = None             # (matched, groups, source)
    tried = 0
    seen: set[tuple] = set()
    for titles, src in itertools.chain([first], answers):
        groups = _group_title_variants(titles, n)
        signature = tuple(tuple(g) for g in groups)
        if signature in seen:
            # Last.fm's name lookup often lands on the very page its mbid
            # lookup did; the same answer twice is not a second opinion.
            continue
        seen.add(signature)
        tried += 1
        matched = _count_matched_songs(groups, *indexes)
        if best is None or matched > best[0]:
            best = (matched, groups, src)
        # `groups` can be empty although the source answered: titles made
        # only of symbols ("...", "♥") normalise to nothing. Zero songs is
        # no evidence of fit, and must not stop the chain vacuously.
        if catalogue_empty or (
                groups and matched >= len(groups) * _POPULAR_ACCEPT_MATCH_RATE):
            break
        log.info(
            "popularity answer from %s fits artist %s poorly (%d of %d "
            "songs in the catalogue) — asking the next source",
            src, artist_id, matched, len(groups),
        )
    _, groups, src = best
    if tried > 1:
        log.info("popularity for artist %s: chose %s after %d answers",
                 artist_id, src, tried)
    stats = _want_albums_containing_track_groups(
        sources, db, artist_id, groups, album_executor=album_executor,
        indexes=indexes,
    )
    # Distinct SONGS, not raw titles — the over-fetched spellings are an
    # implementation detail and must not inflate what the panel reports.
    return {
        **stats, "top_tracks_found": len(groups), "popularity_source": src,
        "popularity_sources_tried": tried,
    }


def import_spotify_playlist(
    sources: SourceRegistry,
    db: Database,
    playlist: str,
    *,
    mode: str = "artists",
    want_scope: str = "none",
    popular_top_n: Optional[int] = None,
    monitor_mode: str = "all",
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict:
    """Import a public Spotify playlist's artists (no account needed).

    `mode` picks what the playlist contributes:
      artists — every credited artist on every track is added (and
                initial-synced); with a wanted scope, each artist's unowned
                discography — whole or popular-only — lands on the Wanted
                page.
      tracks  — only each track's primary (first-listed) artist is added, and
                instead of wanting whole discographies, the album best
                containing each playlist track is marked wanted. Featured
                guests are not added — a feature almost always lives on the
                primary artist's release; titles that never match surface in
                ``unmatched_tracks`` rather than failing silently.

    See ``_import_artist_list`` for the shared add/sync mechanics (including
    ``want_scope``/``popular_top_n`` semantics) and the base summary shape
    (the seed label here is ``playlist``). On top of it the summary carries
    ``mode``/``playlist_id``/``playlist_name``/``total_tracks``/``truncated``
    /``unique_artists``/``want_scope``, plus the track-matching tallies in
    tracks mode.

    Raises ValueError on an unparseable playlist reference and lets
    ``SpotifyScrapeError`` propagate — the web layer turns both into form
    errors.
    """
    from sources import spotify_scrape

    pid = spotify_scrape.parse_playlist_id(playlist)
    if pid is None:
        raise ValueError(f"not a Spotify playlist URL or id: {playlist!r}")
    pl = sources.spotify.fetch_playlist(pid)

    # Dedupe to unique artists, order-preserving (playlist order is the
    # user's own curation order), first-seen casing wins. In tracks mode each
    # artist dict also accumulates the titles it must match afterwards.
    by_key: dict[str, dict] = {}
    for track in pl.tracks:
        artist_names = track.artist_names
        names = artist_names if mode == "artists" else artist_names[:1]
        for i, name in enumerate(names):
            key = normalize_title(name) or name.casefold()
            entry = by_key.setdefault(key, {
                "name": name, "mbid": None, "track_titles": [],
                "tags": [], "seed_artist": None,
                # A4: the identifiers the playlist response carries. The
                # spotify artist id is what resolves 85.7% of a playlist to
                # an MBID with no name search; the tracks are what the 5.10
                # bridge rescues the rest with.
                "spotify_artist_ids": [],
                "reference_tracks": [],
            })
            uris = track.artist_ids
            if i < len(uris) and uris[i] not in entry["spotify_artist_ids"]:
                entry["spotify_artist_ids"].append(uris[i])
            # Every track this artist appears on, for the bridge. Kept in
            # both modes: 'artists' mode still needs them if the artist
            # cannot be resolved by id.
            entry["reference_tracks"].append({
                "title": track.title,
                "artist": name,
                "duration_s": track.duration_s,
            })
            if mode == "tracks":
                entry["track_titles"].append(track.title)
    artist_dicts = list(by_key.values())

    tally_lock = threading.Lock()
    track_tally = {
        "tracks_matched": 0,
        "tracks_owned": 0,
        "tracks_unmatched": 0,
        "albums_marked": 0,
        "tracks_resolved_loose": 0,
        "unmatched_tracks": [],
    }

    def _hook(artist: dict, result: dict) -> None:
        # Track-level wants only surface for monitored albums (the Wanted
        # page requires monitored=1). A fresh add was monitor-all, but an
        # artist that already existed may sit at 'selected'/'none' — without
        # this re-assert its matched albums count as matched yet are never
        # marked. Same re-affirm _want_all_unowned/_want_popular_unowned do.
        db.set_monitor_mode(result["artist_id"], "all")
        stats = _want_albums_containing_tracks(
            sources, db, result["artist_id"], artist["track_titles"],
        )
        with tally_lock:
            track_tally["tracks_matched"] += stats["tracks_matched"]
            track_tally["tracks_owned"] += stats["tracks_owned"]
            track_tally["tracks_unmatched"] += stats["tracks_unmatched"]
            track_tally["albums_marked"] += stats["albums_marked"]
            track_tally["tracks_resolved_loose"] += stats.get(
                "tracks_resolved_loose", 0,
            )
            track_tally["unmatched_tracks"].extend(
                f"{artist['name']} — {title}" for title in stats["unmatched"]
            )

    summary = _import_artist_list(
        sources, db, artist_dicts,
        seed_key="playlist", seed_value=pl.name or pid,
        # Track-level wants are invisible unless their album is monitored
        # (wanted listings require monitored=1), so tracks mode always
        # monitors everything and skips the want-all flood.
        monitor_mode="all" if mode == "tracks" else monitor_mode,
        resync_existing=resync_existing,
        max_workers=max_workers,
        progress=progress,
        # Tracks mode wants specific albums via the hook; it must not also
        # run a per-artist whole-or-popular wanting pass.
        want_scope=(want_scope if mode == "artists" else "none"),
        popular_top_n=popular_top_n,
        per_artist_hook=_hook if mode == "tracks" else None,
    )

    summary.update(
        mode=mode,
        playlist_id=pid,
        playlist_name=pl.name,
        total_tracks=pl.total,
        truncated=pl.truncated,
        unique_artists=len(artist_dicts),
        want_scope=want_scope,
    )
    if mode == "tracks":
        # Cap the unmatched listing so a mostly-unmatched mega-playlist can't
        # balloon the result panel; the count above stays exact.
        track_tally["unmatched_tracks"] = sorted(
            track_tally["unmatched_tracks"]
        )[:50]
        summary.update(track_tally)
    return summary


def _lookup_spellings(
    index: dict[str, list[dict]],
    spellings: list[str],
    *,
    key=normalize_title,
) -> list[dict]:
    """Albums that `index` holds for ANY spelling of one song, deduped.

    Deduped by album id rather than by index hit: two spellings both present
    on the same album must not make its candidacy look stronger than it is.
    Order follows the source's ranking, which is what the caller's tie-break
    resolves ties against last.
    """
    seen: set[int] = set()
    candidates: list[dict] = []
    for spelling in spellings:
        if not spelling:
            continue
        for album in index.get(key(spelling)) or ():
            if album["id"] not in seen:
                seen.add(album["id"])
                candidates.append(album)
    return candidates


def _want_albums_containing_tracks(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    titles: list[str],
    *,
    album_executor: Optional[ThreadPoolExecutor] = None,
) -> dict:
    """Mark wanted the albums of `artist_id` that best contain `titles` —
    shared by the Spotify importer's tracks mode and the popular-wanted
    scope (want_popular_for_artist).

    Matching is a two-tier ladder: exact normalized equality
    (`normalize_title`) first, then — only for a title the first tier
    missed — the decoration-stripped `_song_key` fold applied to both sides.
    No tier below that: title-similarity scoring reaches only wrong songs by
    the same artist, and `tracks_unmatched` / `tracks_resolved_loose` keep the
    tradeoff visible. Per title: any owning album already `owned` satisfies
    it (nothing marked); otherwise the single best containing album (studio
    release over live/compilation, then oldest) is marked wanted, provided
    it's monitored.

    Returns {tracks_matched, tracks_owned, tracks_unmatched, albums_marked,
    tracks_resolved_loose, unmatched: [titles]}. ``albums_marked`` counts
    albums this call NEWLY put on the Wanted page; one already wanted is a
    match but not a mark (same meaning as _want_release_groups').

    Every title is counted separately — the Spotify tracks mode needs one
    tally entry per playlist entry. The popular scope wants several spellings
    of one song to count once instead, and calls
    ``_want_albums_containing_track_groups`` directly.
    """
    return _want_albums_containing_track_groups(
        sources, db, artist_id, [[title] for title in titles],
        album_executor=album_executor,
    )


def _catalogue_title_indexes(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    *,
    album_executor: Optional[ThreadPoolExecutor] = None,
) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """The artist's stored track titles as ``(index, loose_index)``:
    ``normalize_title`` -> albums holding it, and ``_song_key`` -> albums
    holding it — the two tiers of ``_want_albums_containing_track_groups``.
    Fetches missing track listings first."""
    # Track listings may not exist yet for a freshly-added (or long-idle)
    # artist; fetch them first — same recipe as _want_all_unowned. A failure
    # is non-fatal: match against whatever listings exist.
    if db.artist_needs_track_sync(artist_id):
        try:
            fetch_tracks_only_for_artist(
                sources, db, artist_id, album_executor=album_executor,
            )
        except Exception:
            log.exception("track fetch failed for artist %s", artist_id)

    albums = {a["id"]: a for a in db.get_albums_for_artist(artist_id)}
    media_by_album = db.get_tracks_for_albums(list(albums))
    index: dict[str, list[dict]] = {}
    loose_index: dict[str, list[dict]] = {}
    for album_id, media in media_by_album.items():
        for medium in media:
            for track in medium["tracks"]:
                title = track["title"] or ""
                key = normalize_title(title)
                if key:
                    index.setdefault(key, []).append(albums[album_id])
                # The stored title carries decoration as often as the
                # source's does ("Good Luck (Feat Lisa Kekaula)"), so the
                # fold has to be applied to BOTH sides — a one-sided strip
                # only recovers half the misses. An undecorated title folds
                # onto `key` itself, and still has to be indexed here: it is
                # what a decorated *source* title is looking for.
                loose = (
                    _song_key(title) if _SONG_VARIANT_HINT.search(title)
                    else key
                )
                if loose:
                    loose_index.setdefault(loose, []).append(albums[album_id])
    return index, loose_index


def _want_albums_containing_track_groups(
    sources: SourceRegistry,
    db: Database,
    artist_id: int,
    groups: list[list[str]],
    *,
    album_executor: Optional[ThreadPoolExecutor] = None,
    indexes: Optional[tuple[dict, dict]] = None,
) -> dict:
    """``_want_albums_containing_tracks`` over groups of spellings.

    Each group is ONE song, and every spelling in it is tried before the song
    counts as unmatched — so a top-ranked "Hit - Radio Edit" no longer misses
    while the library's plain "Hit" sits unconsulted two slots below. The best
    album is chosen across the union of every spelling's candidates, which
    prefers the studio release over the compilation that happens to carry the
    radio edit. The tally counts songs; ``unmatched`` reports each missing
    song under its highest-ranked spelling.

    The ladder runs per SONG, not per spelling: the loose tier is consulted
    only once every spelling has missed exactly, so one spelling matching
    word-for-word still decides the album for the whole group.

    `indexes` is a ``_catalogue_title_indexes`` result the caller already
    built (want_popular_for_artist checks a source's answer against it
    first); None builds it here.
    """
    index, loose_index = indexes if indexes is not None else (
        _catalogue_title_indexes(
            sources, db, artist_id, album_executor=album_executor)
    )

    stats = {
        "tracks_matched": 0,
        "tracks_owned": 0,
        "tracks_unmatched": 0,
        "albums_marked": 0,
        "tracks_resolved_loose": 0,
        "unmatched": [],
    }
    marked: set[int] = set()
    for spellings in groups:
        if not spellings:
            continue
        candidates, loose = _song_candidates(spellings, index, loose_index)
        if not candidates:
            stats["tracks_unmatched"] += 1
            stats["unmatched"].append(spellings[0])
            continue
        if loose:
            # Counted whatever the outcome below — owned or marked — because
            # what it reports is how much the fallback recovered, not what
            # was written. Bounded by tracks_matched + tracks_owned, never a
            # subset of either alone.
            stats["tracks_resolved_loose"] += 1
        if any(a["owned"] for a in candidates):
            stats["tracks_owned"] += 1
            continue
        best = min(
            candidates,
            key=lambda a: (
                _TRACK_MATCH_RELEASE_TYPE_RANK.get(
                    a["release_type"], len(_TRACK_MATCH_RELEASE_TYPE_RANK)
                ),
                a["year"] is None,
                a["year"] or 0,
                a["id"],
            ),
        )
        stats["tracks_matched"] += 1
        # NEWLY wanted only. An album already on the Wanted page is left
        # alone and not counted: counting it reported the same N on every
        # re-run, and made Fill discographies sum this against
        # _want_whole_discography's newly-wanted count as if they meant the
        # same thing.
        if (best["monitored"] and not best["wanted"]
                and best["id"] not in marked):
            db.set_album_wanted(best["id"], True)
            marked.add(best["id"])
    stats["albums_marked"] = len(marked)
    return stats


def _genre_gap_release_groups(db: Database, artist_id: int) -> dict[int, str]:
    """One artist's genre-fillable albums: unowned, untagged, and carrying a
    MusicBrainz release-group id — keyed ``{album_id: rg_mbid}``.

    Owned albums carry authoritative genres read from their file tags at
    scan time; an unowned album that was already tagged (a scan, a manual
    POST /albums/{id}/genres, an earlier enrichment) keeps what it has — LB
    tags never overwrite either. This is the gather half of the enrichment;
    ``_apply_genre_tags`` fetches and writes, batched across every artist of
    an import run rather than once per artist."""
    out: dict[int, str] = {}
    for al in db.get_albums_for_artist(artist_id):
        if al.get("owned"):
            continue
        rg = (al.get("mb_release_group_id") or "").strip()
        if not rg:
            continue
        if db.get_genres_for_album(al["id"]):
            continue  # already tagged — fill gaps only, never overwrite
        out[al["id"]] = rg
    return out


def _apply_genre_tags(
    sources: SourceRegistry, db: Database, rg_by_album: dict[int, str],
) -> int:
    """Fetch LB genre tags for every release-group in `rg_by_album` and write
    the hits through the bulk genre path. Returns how many albums landed.

    One ``release_group_tags`` call covers the gaps of the *whole import run*
    (the client packs TAGS_BATCH=50 mbids per request), and one
    ``set_album_genres_bulk`` commits them in a single transaction — which
    also refreshes the materialized ``artist_genres`` per affected artist.
    ``getattr``-guarded on the LB source like the rest of the LB paths."""
    lb = getattr(sources, "listenbrainz", None)
    if lb is None or not rg_by_album:
        return 0
    tags = lb.release_group_tags(sorted(set(rg_by_album.values())))
    items = [
        (album_id, tags[rg])
        for album_id, rg in rg_by_album.items()
        if tags.get(rg)
    ]
    if items:
        db.set_album_genres_bulk(items)
    return len(items)


GENRE_CHUNK = TAGS_BATCH  # release-group mbids per ListenBrainz metadata call


def enrich_library_genres(
    sources: SourceRegistry,
    db: Database,
    *,
    limit: Optional[int] = None,
    overwrite_owned: bool = False,
    progress: Optional[Callable[[int, int, int], None]] = None,
    max_workers: Optional[int] = None,
) -> dict:
    """Backfill ListenBrainz genre tags across the library.

    Selects candidate albums (unowned + ungenred + release-group-mbid'd; plus,
    with ``overwrite_owned``, every owned album with a release-group mbid),
    groups them by release-group, and fetches tags in parallel chunks of
    ``GENRE_CHUNK`` — one ListenBrainz request per chunk on a bounded pool. All
    DB writes happen on this (single) thread as each chunk completes, so there
    are no concurrent SQLite writers. An album is written only when its
    release-group returned genres, so an LB-empty owned album keeps its file
    genres. ``progress(done_chunks, total_chunks, albums_tagged)`` is invoked
    from this single-threaded loop after each chunk.

    Returns ``{albums_considered, release_groups, chunks, albums_tagged,
    owned_overwritten, overwrite_owned, errors}``.
    """
    lb = getattr(sources, "listenbrainz", None)
    rows = db.albums_needing_genres(limit, include_owned=overwrite_owned)

    albums_by_rg: dict[str, list[int]] = {}
    owned_by_album: dict[int, int] = {}
    for r in rows:
        rg = (r["mb_release_group_id"] or "").strip()
        if not rg:
            continue
        albums_by_rg.setdefault(rg, []).append(r["album_id"])
        owned_by_album[r["album_id"]] = r["owned"]

    rgs = list(albums_by_rg)
    chunks = [rgs[i : i + GENRE_CHUNK] for i in range(0, len(rgs), GENRE_CHUNK)]

    summary = {
        "albums_considered": len(rows),
        "release_groups": len(rgs),
        "chunks": len(chunks),
        "albums_tagged": 0,
        "owned_overwritten": 0,
        "overwrite_owned": overwrite_owned,
        "errors": [],
    }
    if lb is None or not chunks:
        return summary

    workers = _clamp_workers(
        max_workers if max_workers is not None
        else min(len(chunks), default_parallel_artists(db))
    )

    done = 0
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="lbgenres",
    ) as ex:
        futures = {ex.submit(lb.release_group_tags, c): c for c in chunks}
        for fut in as_completed(futures):
            chunk = futures[fut]
            try:
                tags = fut.result()
            except Exception as exc:
                summary["errors"].append(str(exc))
                log.exception("genre backfill chunk failed")
                tags = {}
            items: list = []
            for rg in chunk:
                genres = tags.get(rg)
                if not genres:
                    continue
                for album_id in albums_by_rg.get(rg, ()):
                    items.append((album_id, genres))
            if items:
                db.set_album_genres_bulk(items)
                summary["albums_tagged"] += len(items)
                summary["owned_overwritten"] += sum(
                    1 for aid, _ in items if owned_by_album.get(aid)
                )
            done += 1
            if progress:
                progress(done, len(chunks), summary["albums_tagged"])
    return summary


def _reference_tracks_for(sources, artist: dict) -> list:
    """Tracks the bridge can try for one feed entry.

    Spotify already carries them (the playlist response has a title, an
    artist credit and a duration per entry, all of which used to be
    discarded). Last.fm does not, but exposes `top_tracks`, so they are
    fetched — ten of them, of which one resolving track settles the artist.

    ListenBrainz has nothing to offer here: its popularity API is MBID-only,
    which is why R17 skips a chart entry with no MBID rather than trying to
    rescue it.
    """
    supplied = artist.get("reference_tracks")
    if supplied:
        return list(supplied)

    # MEASURED WHILE BUILDING THIS, and it corrects the spec's section 5.10
    # table: Last.fm's `top_tracks` returns RemoteTopTrack(title, rank) with
    # NO DURATION, and duration is the bridge's entire guard. Fetching ten
    # titles would buy nothing — accepting a Deezer hit on title + artist
    # alone, with no reference duration to compare against, IS a name search,
    # which rule 2 forbids however it is dressed up.
    #
    # So a Last.fm entry with no MBID is not bridgeable today. It is dropped
    # and recorded (R18/R19) rather than name-resolved, and the drop record
    # is what makes the gap visible instead of silent. Closing it needs a
    # duration source for those tracks, not a looser acceptance rule.
    return []


def bridge_artist_from_tracks(sources, tracks: list) -> Optional[tuple]:
    """Resolve an artist from its tracks — the section 5.10 bridge.

    Takes ``[{"title", "artist", "duration_s"}]`` and returns
    ``("musicbrainz", mbid)`` or ``("deezer", id)``, or None.

    A named track answers the release-first question of section 5.1 without
    ever asking "who is the artist called X": the title finds candidates, the
    duration decides between them, and the matched track's ISRC is a global
    identifier that resolves to an artist. Nothing here compares names.

    Reach compounds per artist: an artist normally offers several tracks and
    one resolving track settles it, so every usable track is tried rather
    than the first. The measured per-TRACK rates are therefore a floor on the
    per-artist rate.

    A SourceUnavailable is allowed to propagate. The caller must not read an
    outage as "cannot be placed" -- that turns a transient 503 into a dropped
    artist, which is the most dangerous confusion in this phase.
    """
    for track in tracks or []:
        if not trackbridge.is_usable_track(track):
            continue
        want = track["duration_s"]
        for title in trackbridge.title_variants(track["title"]):
            # Fielded first (precise), then unfielded. Deezer's fielded
            # syntax answers zero for tracks it plainly has -- measured live:
            # artist:"Daft Punk" track:"One More Time" returns nothing while
            # the unfielded form returns the exact recording, duration and
            # all. Treating the fielded miss as "not on Deezer" would have
            # silently halved the bridge's reach.
            hits = sources.deezer.search_track(
                title=title, artist=track["artist"],
            ) or sources.deezer.search_track(
                title=title, artist=track["artist"], fielded=False,
            )
            for hit in hits or []:
                if not trackbridge.accept_candidate(want, hit.get("duration")):
                    continue
                # A0 normalizes a search hit to
                # {track_id, isrc, title, duration, artist_id, artist_name,
                #  album_id} -- the ISRC is ALREADY THERE. Fetching the track
                # again to read it is a wasted request per candidate; only a
                # hit that somehow lacks one needs get_track.
                isrc = hit.get("isrc")
                dz_artist = hit.get("artist_id")
                if not isrc and hit.get("track_id"):
                    full = sources.deezer.get_track(hit["track_id"]) or {}
                    isrc = full.get("isrc")
                    dz_artist = dz_artist or full.get("artist_id")
                if not isrc:
                    continue
                # MusicBrainz first: an MBID is the anchor every other path
                # produces, so preferring it keeps one artist from landing
                # under two different source anchors depending on the door.
                credited = sources.musicbrainz.release_by_isrc(isrc)
                mb_artist = (credited or {}).get("artist_id")
                if mb_artist:
                    return ("musicbrainz", str(mb_artist))
                if dz_artist:
                    return ("deezer", str(dz_artist))
    return None


# ---------------------------------------------------------------------------
# A5 — prove an artist id against a reference set (the IO half)
# ---------------------------------------------------------------------------


def _stage1_lookups(sources, release: dict, target_source: str) -> list:
    """(callable,) entries worth asking the target about for one release.

    ISRC and barcode are GLOBAL identifiers and may be asked of any source.
    A catalogue number is NOT: it is a key only inside the namespace that
    issued its spelling -- MusicBrainz writes Daft Punk's Discovery as
    '7243 8496062 9' and Discogs as '7243 8 49606 1 4', and each returns
    nothing for the other's. Fanning one at all three sources spends requests
    to learn nothing and can only mislead (13.28).

    Every argument is bound as a DEFAULT rather than closed over. A closure
    would capture the name, and the barcode and catno branches below would
    otherwise share one `method` binding -- so a release carrying both would
    call the catno lookup with a barcode and get a confident nothing.
    """
    client = getattr(sources, target_source, None)
    if client is None:
        return []
    out = []

    isrc = release.get("isrc")
    if isrc:
        if target_source == "musicbrainz":
            out.append(lambda i=isrc: client.release_by_isrc(i))
        elif target_source == "deezer":
            # Deezer's ONLY stage 1 key: P0.1 dropped /album/upc: at 46.7%.
            out.append(lambda i=isrc: client.track_by_isrc(i))

    barcode = release.get("barcode")
    if barcode and target_source in ("musicbrainz", "discogs"):
        barcode_lookup = (client.release_by_barcode
                          if target_source == "musicbrainz"
                          else client.search_by_barcode)
        out.append(lambda b=barcode, f=barcode_lookup: f(b))

    catno, label = release.get("catalognum"), release.get("label")
    if catno and label and release.get("source") == target_source:
        catno_lookup = (client.release_by_catno_label
                        if target_source == "musicbrainz"
                        else getattr(client, "search_by_catno_label", None))
        if catno_lookup is not None:
            out.append(lambda c=catno, la=label, f=catno_lookup: f(c, la))
    return out


#: Stages whose answer is "which artist did the SOURCE lead this release
#: with" -- a fact about the release, not about this row. Stage 1c belongs
#: here for a sharper reason than stage 1: it reads
#: `get_release(N).artists[0]`, which IS the lead credit rather than merely
#: being derived from it.
_LEAD_CREDIT_STAGES = frozenset({"stage1", "stage1c"})


def _non_composite_answers(releases: list, answers: list):
    """`answers` with lead-credit evidence from composite releases removed,
    or None when nothing changed.

    Extracted so `prove_identity` can ask what SURVIVED without restating the
    filter. A second copy of this rule is a second thing to drift, and the
    verdict cap depends on getting exactly the same set.
    """
    composite_keys = {
        identityproof.release_key(r) for r in releases
        if len(r.get("credited_artist_ids") or []) > 1
    }
    if not composite_keys:
        return None
    kept = [a for a in answers
            if not (a[3] in _LEAD_CREDIT_STAGES and a[2] in composite_keys)]
    if len(kept) == len(answers) or not kept:
        return None
    return kept


def _stage2c_composite_credit(releases: list, answers: list):
    """Drop participation-only evidence from a composite credit (P0.6).

    **The rule this implements is P0.6's, unchanged: identity comes from the
    tag; names and credits test PARTICIPATION only.** A release whose own
    credit names several artists -- `Moby & The Void Pacific Choir`,
    `Edvard Grieg; Leif Ove Andsnes`, `Vangelis & Irene Papas` -- resolves at
    a source to whichever of them that source chose to lead with. That is a
    fact about the release. It is not evidence about which of them THIS ROW
    is, and stage 2 was weighing it as though it were.

    The row's identity is `artist_id`, the first entry of the credit, which is
    what beets writes as the album artist and what every other stage is
    anchored on. So a LEAD-CREDIT answer keyed on a composite release is
    dropped here -- stage 1, and stage 1c for a sharper version of the same
    reason, since `get_release(N).artists[0]` IS the lead credit, and what remains -- stage 0's tagged ids, stage 1 on single-artist
    releases, and stage 1b's sibling of the row's own MBID -- is re-weighed by
    the unchanged `corroborate`.

    **It removes a rival; it never adds evidence.** The verdict that comes
    back is whatever `corroborate` makes of what is left, which for the
    commonest shape is PROVISIONAL: the id is attached and its catalogue is
    quarantined. That is the right strength for this -- the measured cost of
    refusing a composite credit is a 5.4% wrong-id rate against 19.5% for
    single-name refusals, so the evidence is usually good and the quarantine
    is the safety net for when it is not.

    Returns a Verdict, or None when nothing changed -- no composite release,
    nothing dropped, or nothing left to weigh. **Never returns a REFUSED
    verdict**: leaving the caller's own refusal in place keeps its reason,
    and replacing "two candidates tied" with "no candidate answered" would
    lose why.
    """
    kept = _non_composite_answers(releases, answers)
    if kept is None:
        return None

    verdict = identityproof.corroborate(identityproof.collect(kept))
    if verdict.status == identityproof.REFUSED:
        return None
    log.info(
        "stage 2c: %d stage-1 answer(s) came from composite credits and say "
        "which artist the RELEASE leads with, not which one this row is — "
        "%s=%s on the remaining evidence",
        len(answers) - len(kept), verdict.source, verdict.artist_id,
    )
    return verdict


#: Candidates whose discography stage 2b will fetch to break one tie. Every
#: one is a full catalogue fetch, and a big reference set can produce many
#: candidates, so an uncapped loop turns a single add into an outage. Four is
#: enough for every tie measured (they are 2- and 3-way) and bounds the worst
#: case at four fetches on a path that today spends none.
_OVERLAP_CANDIDATE_CAP = 4

#: Albums read per candidate. Same bound and same reason as
#: `_ANCHOR_TITLE_PROBE`: the iterator is lazy, so stopping early genuinely
#: does not request the next page.
_OVERLAP_TITLE_PROBE = 100

#: How deep a BLINDED LOSER is re-read before its count is trusted (6.1).
#: Not a second cap on the ordinary path -- only the one rival whose floor
#: decides the tie is ever paged this far, and only on the ties that need it
#: (61 of 670 measured).
#:
#: 500 is derived, not chosen. A tie is decidable at bound B only if every
#: blinded rival EXHAUSTED within B, which is computable offline from stored
#: reads, so the curve cost nothing to sweep: Deezer is 64.7% decidable at
#: 250 and **82.4% at 500, where it saturates** -- worst case 485 items, and
#: 1,000 / 2,000 / 5,000 all buy exactly zero more (C107).
_OVERLAP_DEEP_PROBE = 500

#: Sources whose blinded loser is worth paging deeper ON THE ADD PATH. The
#: asymmetry is measured, not incidental: over the same 60 ties Deezer costs
#: a mean 1.8 s and reads 2.1x a shallow probe, while Discogs costs a mean
#: **306 s** (worst 1,077 s) for 15.1x the items, is only 61.5% decidable,
#: and NEVER saturates -- roughly four points per doubling, so there is no
#: natural bound, only a cost/yield trade. Five minutes a tie is
#: disqualifying on an add path before any accuracy argument is reached.
#: If Discogs is ever wanted it belongs in an offline pass at ~1,000.
_DEEP_PROBE_SOURCES = frozenset({"deezer"})


class _ProbedCatalogue(NamedTuple):
    """What one candidate's catalogue probe actually learned.

    Two facts, and stage 2b is unsafe without either:

    `titles` -- the normalized release titles read.

    `truncated` -- whether the read stopped at `_OVERLAP_TITLE_PROBE` with
    more possibly behind it. A truncated count is a LOWER BOUND, and the
    difference matters because rivals are not the same size: Elton John has
    12,756 Discogs releases against 395 for Brandi Carlile, so the same
    hundred-album probe reads 0.8% of one catalogue and 100% of the other.
    Treating both counts as measurements makes `choose_by_overlap` read that
    asymmetry as evidence, and it does so in one direction -- toward whichever
    artist has released less.
    """
    titles: set
    truncated: bool
    #: normalized title -> the id `fetch_tracks` wants for that release on
    #: this source. Kept while the catalogue is already being walked so stage
    #: 3 can target the ONE release a tie turns on, instead of walking again.
    #: Required rather than defaulted: a NamedTuple default would be ONE dict
    #: shared by every instance, and the only constructor already supplies it.
    album_ids: dict


def _catalogue_titles(sources, target_source: str, artist_id, *,
                      cap: int = _OVERLAP_TITLE_PROBE):
    """A candidate's catalogue as a `_ProbedCatalogue`, or **None if the
    source did not answer**.

    `cap` is how many ITEMS to read before calling the result truncated.
    6.1's deeper re-read of a blinded loser is this same probe at
    `_OVERLAP_DEEP_PROBE` rather than a second implementation of paging --
    the shipped probe at a different bound, which is exactly how
    `probe_truncated_paging.py` measured the bound in the first place.

    That return type is the whole point. `choose_by_overlap` scores a
    candidate by how many anchor titles its catalogue contains, so an empty
    set is a zero -- and a zero says "we asked, and this catalogue holds none
    of our releases". A probe that FAILED says nothing at all, and returning
    an empty set for it makes an outage look like a tested-and-rejected
    candidate. Its rival then wins strictly, on the add path, and a wrong
    cross-ref id is written. Everywhere else in `prove_identity` a
    SourceUnavailable propagates for exactly this reason; this is the one
    place that swallowed it.

    All three clients draw the distinction: an artist the source does not
    know yields NOTHING without raising (Deezer's code-800 envelope, a
    Discogs/MusicBrainz 404), and only a transport or quota fault raises. So
    an id that does not resolve at all remains the free discriminator 5.7.2
    names, while an id we could not reach abstains.

    **That was an assertion, not a fact, until 2026-08-08.** Discogs and MB
    both read their listing pages through the lossy `get_json`, which maps
    404, 500 and a read timeout all to None, and then raised on the None --
    so a rival that provably is not an artist BLOCKED the tie instead of
    losing it. Measured over the finished verdict census that cost 19 of 169
    Discogs `tie` refusals (11.2%), 18 of which were left with exactly one
    live rival, and Discogs artist `194` -- a merged-or-deleted entity stale
    release credits still point at -- accounted for 8 of them on its own.
    Both clients now read the listing through `get_strict`. Deezer was
    correct throughout, which is why the sentence above survived review: it
    is true of the source anyone checks first.

    A partial page counts as unanswered too: pagination raising at page
    three leaves a truncated catalogue, which understates overlap in exactly
    the direction that loses the tie.

    `classify=False` on Discogs for the reason `_anchor_titles` records: with
    it on, Discogs pays a release lookup PER MASTER to type it, which turns a
    bounded probe into a hundred extra requests. Titles are all this needs.
    """
    client = getattr(sources, target_source, None)
    if client is None:
        # Not a catalogue of zero releases -- a question nobody was asked.
        return None
    # concurrent=False: this islices to `cap`, so pages fetched ahead
    # in parallel would be paid for and never read.
    kwargs = ({"classify": False, "concurrent": False}
              if target_source == "discogs" else {})
    # Deezer and Discogs artist ids are integers; MusicBrainz's is a UUID.
    # `int()` on a UUID raises, the except below swallowed it as "the source
    # did not answer", and no request was ever made -- so stage 2b abstained
    # on EVERY MusicBrainz tie, for free, and the log line said the probe
    # failed. reprove_existing_artist walks _CROSS_REF_SOURCES, which
    # includes musicbrainz, so that path is live.
    try:
        probe_id = (str(artist_id) if target_source == "musicbrainz"
                    else int(artist_id))
        titles = set()
        album_ids: dict = {}
        read = 0
        for item in itertools.islice(
            client.list_albums(probe_id, **kwargs),
            cap,
        ):
            read += 1
            # Discogs yields (album, master_id); Deezer yields the album.
            album = item[0] if isinstance(item, tuple) else item
            norm = normalize_title(getattr(album, "title", "") or "")
            if norm:
                titles.add(norm)
                # Discogs' fetch_tracks takes the MASTER id, which is the
                # second element of the tuple; source_album_id is the RELEASE
                # and the two id spaces overlap on unrelated records
                # (DiscogsClient.list_albums says so). Deezer's takes the
                # album id, which is source_album_id. Getting this pair the
                # wrong way round would fetch another artist's tracklist and
                # compare it in good faith.
                ident = (item[1] if isinstance(item, tuple)
                         else getattr(album, "source_album_id", None))
                if ident is not None:
                    album_ids.setdefault(norm, ident)
        # ITEMS read, not distinct titles. A back catalogue of a hundred
        # reissues under three names is still a truncated read, and counting
        # titles would call it complete -- reintroducing the bias on exactly
        # the reissue-heavy discographies where it bites hardest. Reading
        # exactly the cap is treated as truncated without spending a request
        # to find out: the iterator is lazy, so asking for one more item
        # fetches the next page, and an artist with exactly `cap` releases is
        # rare enough that abstaining on it costs less than that page.
        return _ProbedCatalogue(titles, read >= cap, album_ids)
    except Exception:
        log.info("stage 2b: catalogue probe failed for %s:%s",
                 target_source, artist_id, exc_info=True)
        return None


#: Shared titles tried per candidate before stage 3 gives up. Each one is a
#: tracklist fetch. A rival sharing ten titles must not cost ten requests, and
#: the first comparable one is as good as the tenth -- they are all releases
#: we already attribute here.
_STAGE3_TITLE_PROBE = 3


def _candidate_tracks(sources, target_source: str, album_id):
    """A candidate release's tracklist, or None if the source did not answer.

    Same contract and same reason as `_catalogue_titles`: None means we could
    not look, and the caller must abstain rather than let the rival that DID
    answer win by default. An empty tracklist is not evidence of disagreement
    either -- it is a release the source holds no tracks for -- so it also
    returns None rather than an empty list that would compare as a mismatch.
    """
    client = getattr(sources, target_source, None)
    if client is None:
        return None
    try:
        tracks = client.fetch_tracks(album_id)
    except Exception:
        log.info("stage 3: tracklist probe failed for %s:%s",
                 target_source, album_id, exc_info=True)
        return None
    if not tracks:
        return None
    return [{"title": t.title, "duration_s": t.duration_s} for t in tracks]


def _comparable_reference_tracklists(releases: list) -> dict:
    """Our OWN releases that carry enough durationed tracks to compare, by
    normalized title.

    Extracted so `_stage3_tracklists` and `_stage3_lone_provisional` share one
    definition. The lone-provisional gate needs it BEFORE deciding whether to
    spend a discography fetch, and a second copy of "what counts as
    comparable" is the drift this codebase has already paid for twice
    (matching.py, diagnose_resolution.py).

    `_durationed` drops a track carrying no duration, so a title-only release
    can never reach the floor -- level 2 is 68.4% precision against level 3's
    97.3% (C95) and must not ship as a cheaper level 3.
    """
    out: dict = {}
    for release in releases:
        title = normalize_title(release.get("title") or "")
        if not title:
            continue
        tracks = identityproof.tracks_from_release(release)
        if len(identityproof._durationed(tracks)) >= identityproof.MIN_TRACKS_TO_COMPARE:
            out.setdefault(title, tracks)
    return out


def _stage3_lone_provisional(sources, target_source: str, releases: list,
                             candidate_id):
    """Level 3 against the ONE candidate a single reference release named.

    5.6 accepts an id on two independent reference releases **or on one plus a
    tracklist that agrees with ours**, and calls that second path "a primary
    route, not a fallback" for two populations, one of which is **the
    single-album owned artist**. 5.7.2's gating table agrees from the other
    direction: `provisional` "needs a catalogue comparison -- one fact, and
    stage 1b can never supply a second". Neither had a call site until now.

    **Why this is not the thing stage 2b declined.** That comment defers the
    lone provisional because un-quarantining it "rests on a signal measured at
    80.9% for exactly that thin-catalogue population" -- and 80.9% is LEVEL 1
    on a one-album row (C80b). This spends level 3, measured at 97.3% (C95),
    so the objection is satisfied rather than waived.

    Returns a Verdict or None. **None leaves the PROVISIONAL standing** -- it
    is never converted into a refusal, because the one fact that earned it is
    unchanged and D4 keeps that catalogue deliberately wantable.

    The floor is checked BEFORE the discography fetch: a reference set that
    cannot reach `MIN_TRACKS_TO_COMPARE` has already decided the outcome, and
    paying a request to rediscover that is waste. 28.7% of the single-album
    population sits below it.
    """
    if not _comparable_reference_tracklists(releases):
        log.info("stage 3 (lone provisional) skipped for %s: no reference "
                 "release carries %d durationed tracks", target_source,
                 identityproof.MIN_TRACKS_TO_COMPARE)
        return None
    probe = _catalogue_titles(sources, target_source, candidate_id)
    if probe is None:
        # C86's rule one level up: a catalogue we could not read has not
        # disagreed, and an outage must not decide in either direction.
        log.info("stage 3 (lone provisional) abstained for %s: %s did not "
                 "answer", target_source, candidate_id)
        return None
    return _stage3_tracklists(sources, target_source, releases,
                              {str(candidate_id): probe}, [str(candidate_id)])


def _stage3_tracklists(sources, target_source: str, releases: list,
                       catalogues: dict, tied: list):
    """Break an EQUAL-overlap tie on tracklists (5.7.2 level 3).

    The question is unchanged and it is still not about names: does this
    candidate's catalogue contain OUR record? Level 1 asked it of titles and
    both rivals answered yes, which is no evidence. This asks it of the
    tracklist, where P0.3 measured 97.3% precision against 68.4% for titles
    alone (C94/C95) -- durations are the whole difference, which is why
    `_durationed` drops a track that carries none.

    Returns a Verdict or None. **Two survivors returns None**, not a pick:
    5.8's "never a silent pick" applies here exactly as it does above, and a
    record both artists really do carry -- a split single, a shared live set
    -- must leave the refusal standing.

    An unanswered probe abstains for the whole comparison rather than
    conceding, for the reason C86 records one level down: a rival we could not
    read has not been beaten.
    """
    ours_by_title = _comparable_reference_tracklists(releases)
    if not ours_by_title:
        # The reference set carries no comparable tracklist. Until the
        # 2026-08-07 change to `_fill_track_signals` this was EVERY tie
        # (C96), so the guard is also the regression test for that.
        log.info("stage 3 skipped for %s: no reference release carries %d "
                 "durationed tracks", target_source,
                 identityproof.MIN_TRACKS_TO_COMPARE)
        return None

    survivors: list = []
    for cid in tied:
        probe = catalogues.get(cid)
        if probe is None:
            continue
        shared = sorted(probe.titles & set(ours_by_title))[:_STAGE3_TITLE_PROBE]
        for title in shared:
            album_id = probe.album_ids.get(title)
            if album_id is None:
                continue
            theirs = _candidate_tracks(sources, target_source, album_id)
            if theirs is None:
                log.info("stage 3 abstained for %s: %s did not answer for "
                         "%r, so the tie is undecided rather than decided by "
                         "an outage", target_source, cid, title)
                return None
            ours = ours_by_title[title]
            if identityproof.tracklists_agree(ours, theirs):
                survivors.append((cid, title, len(theirs), len(ours)))
                break

    if len(survivors) != 1:
        log.info("stage 3 refused for %s: %d of %d tied candidates match our "
                 "tracklist", target_source, len(survivors), len(tied))
        return None
    cid, title, matched, of = survivors[0]
    log.info("stage 3 broke a tie for %s: %s holds our %r tracklist",
             target_source, cid, title)
    return identityproof.tracklist_verdict(
        target_source, cid, title, matched, of)


def _deep_read_losers(sources, target_source: str, anchor: set,
                      shallow: dict, blinded: list, winner_overlap: int):
    """6.1: re-read each blinded loser to `_OVERLAP_DEEP_PROBE`.

    Returns catalogues with the blinded losers replaced by their deeper
    reads, or **None to keep the abstention**. It does not decide anything --
    `choose_by_overlap` runs again on what this returns, so the rule stays in
    one place and the deeper read can only turn a truncation abstention into
    a decision, a tie (which stage 3 already breaks), or an honest continued
    abstention. Never into a wrong answer.

    Two things keep the abstention, and both are the shallow guard's own
    argument applied one level up:

    - **The deep read did not answer.** An outage is not a zero here for the
      same reason it is not a zero in the shallow probe.
    - **The deep read is STILL truncated and has not caught up.** 500 items
      and not exhausted means the count remains a floor. A floor that has
      already reached the winner's count is enough to unseat it -- the tie is
      then real and gets recomputed -- but a floor BELOW the winner's says
      nothing, which is the original defect reproduced one level up. No fixed
      bound retires that case, so it is carried rather than assumed away (3
      of 60 measured, all Discogs).
    """
    deepened = dict(shallow)
    for cid in blinded:
        probe = _catalogue_titles(sources, target_source, cid,
                                  cap=_OVERLAP_DEEP_PROBE)
        if probe is None:
            log.info(
                "stage 2b abstained for %s: the deeper read of %s did not "
                "answer, so its count is still not a measurement",
                target_source, cid,
            )
            return None
        if probe.truncated and len(anchor & probe.titles) < winner_overlap:
            log.info(
                "stage 2b abstained for %s: %s was read to the %d-album "
                "deep bound and STILL not exhausted, so its count remains a "
                "floor below the winner's %d",
                target_source, cid, _OVERLAP_DEEP_PROBE, winner_overlap,
            )
            return None
        deepened[cid] = probe
    return deepened


def _stage2b_overlap(sources, target_source: str, releases: list,
                     candidates: list):
    """Break a tie by asking whose CATALOGUE holds our releases (5.7.2 L1).

    Runs only on a refusal with two or more candidates -- the case where
    evidence exists, nothing leads, and today the id is simply dropped. So the
    worst outcome here is the refusal we already had.

    The anchor is the reference set's own titles, which come from FILE TAGS
    and cost no request: our name search had no hand in them, which is what
    makes this evidence rather than a second opinion about a name (rule 2).

    The rule is `artistresolve.choose_by_overlap`'s, unchanged: at least one
    shared title AND a strict win. Two artists sharing "Greatest Hits" is
    precisely the case that must not resolve, and a tie on overlap is evidence
    against both rather than weak evidence for the first.

    Returns a Verdict or None. None means "nothing decided" -- the caller
    keeps its refusal.
    """
    anchor = {t for t in (normalize_title(r.get("title") or "")
                          for r in releases) if t}
    if not anchor or len(candidates) < 2:
        return None

    probed = candidates[:_OVERLAP_CANDIDATE_CAP]
    candidate_titles = {
        str(cid): _catalogue_titles(sources, target_source, cid)
        for cid in probed
    }
    # ANY unanswered rival ends it. Not "drop that one and judge the rest":
    # the catalogue we could not see is the one that might have held more of
    # our releases, so a win over it is not a strict win over anything. The
    # tie exists because two ids each carry a fact, and a rival that has not
    # been looked at has not been beaten.
    unanswered = sorted(cid for cid, titles in candidate_titles.items()
                        if titles is None)
    if unanswered:
        log.info(
            "stage 2b abstained for %s: %s did not answer, so the tie is "
            "undecided rather than decided by an outage",
            target_source, ", ".join(unanswered),
        )
        return None

    winner, evidence = artistresolve.choose_by_overlap(
        anchor, {cid: probe.titles for cid, probe in candidate_titles.items()})

    # A LOSER read only to the cap has not been beaten -- its count is a lower
    # bound, and the releases the probe never reached are precisely where a
    # collaboration or a deep-catalogue record sits. A truncated WINNER is
    # fine: reading further can only raise the count that already won, and
    # every rival was read to the same depth or exhausted.
    #
    # 6.1: the guard is right, and being right costs it 25 correct
    # decisions. The principled way to recover them is to spend requests on
    # the one rival whose floor is load-bearing -- not to relax the rule --
    # so the blinded loser is paged deeper and the tie decided only if it
    # STILL loses. Ordering matters: this runs BEFORE the tie/stage-3 branch,
    # because a deeper read is what turns a truncation abstention into the
    # equal overlap stage 3 exists to break (13 of 60 measured land there).
    if winner is not None:
        blinded = sorted(cid for cid, probe in candidate_titles.items()
                         if cid != winner and probe.truncated)
        if blinded and target_source not in _DEEP_PROBE_SOURCES:
            log.info(
                "stage 2b abstained for %s: %s wins %s but %s was read only "
                "to the %d-album cap, so its count is a floor and not a "
                "loss (deep paging is off for this source: a mean 306s a "
                "tie against 1.8s for deezer)",
                target_source, winner, evidence["overlaps"],
                ", ".join(blinded), _OVERLAP_TITLE_PROBE,
            )
            return None
        if blinded:
            deepened = _deep_read_losers(
                sources, target_source, anchor, candidate_titles, blinded,
                evidence["overlaps"].get(winner, 0))
            if deepened is None:
                return None
            candidate_titles = deepened
            winner, evidence = artistresolve.choose_by_overlap(
                anchor,
                {cid: probe.titles
                 for cid, probe in candidate_titles.items()})
            log.info(
                "stage 2b paged %s deeper for %s: overlaps are now %s",
                ", ".join(blinded), target_source, evidence["overlaps"],
            )

    # Level 3 (5.7.2, 5.7.6): an EQUAL overlap means both rivals hold a
    # release with one of our titles, so titles have said all they can say.
    # That is the one refusal a tracklist can turn into an answer, and the
    # only one it is offered: with NO shared title there is no release to
    # fetch and finding one would be a name search.
    if winner is None and evidence["reason"] == artistresolve.REASON_TIE:
        decided = _stage3_tracklists(
            sources, target_source, releases, candidate_titles,
            [cid for cid, n in evidence["overlaps"].items()
             if n == max(evidence["overlaps"].values())])
        if decided is not None:
            return decided

    if winner is None:
        log.info(
            "stage 2b refused for %s: %s (%d anchor titles, overlaps %s)",
            target_source, evidence["reason"], len(anchor),
            evidence["overlaps"],
        )
        return None
    log.info(
        "stage 2b broke a tie for %s: %s wins on catalogue overlap (%s)",
        target_source, winner, evidence["overlaps"],
    )
    return identityproof.overlap_verdict(
        target_source, winner, evidence["overlaps"])


def prove_identity(sources, reference_set, target_source: str, *,
                   name: Optional[str] = None,
                   proved_mb_id: Optional[str] = None):
    """Prove ONE source's artist id against a reference set (A5).

    Returns an identityproof.Verdict. Never picks silently, never compares
    names to decide, and never converts a source outage into a refusal --
    SourceUnavailable propagates, because add_and_sync_artist's drop_if_empty
    deletes a row that synced zero albums without errors, and a refusal
    derived from a 503 would delete a real artist.

    Evidence is keyed on the RELEASE, not on the lookup that answered. One
    record carrying both an ISRC and a barcode answers two routes, and
    counting those as two facts would prove an id off a single release --
    defeating R9's two-release rule one level above the guard that enforces
    it. identityproof.release_key gives stage 0 and stage 1 the same spelling
    for one release, so a tag and a lookup agreeing about it also count once.
    """
    if not reference_set or referenceset.is_empty(reference_set):
        return identityproof.refuse("no reference set")

    releases = [r for r in (reference_set.get("releases") or [])
                if isinstance(r, dict)]
    answers: list[tuple] = []

    # Stage 0: free. An id already in the target's namespace.
    stage0 = identityproof.stage0(reference_set, target_source)
    if stage0 is not None:
        verdict = identityproof.corroborate([stage0])
        if verdict.is_proved:
            # Two tagged releases agreeing is proof, and no request can
            # improve on it. Anything short of proof falls through instead of
            # short-circuiting: a single tagged release is exactly the case
            # stage 1 exists to corroborate, and returning PROVISIONAL here
            # would spend nothing and learn nothing.
            return verdict
        for key in stage0.evidence:
            answers.append((target_source, stage0.artist_id, key, "stage0"))

    # Stage 1: ask the target who made a release we already attribute here.
    for release in releases:
        key = identityproof.release_key(release)
        for lookup in _stage1_lookups(sources, release, target_source):
            found = lookup()      # SourceUnavailable propagates. Deliberate.
            artist_id = (found or {}).get("artist_id")
            if artist_id:
                answers.append((target_source, artist_id, key, "stage1"))

    verdict = identityproof.corroborate(identityproof.collect(answers))

    # Stage 1b: a proved MBID's sibling ids, when stage 1 fell short.
    if not verdict.is_proved and proved_mb_id:
        sibling = _stage1b(sources, proved_mb_id, target_source)
        if sibling is not None:
            answers.append((sibling[0], sibling[1], sibling[2], "stage1b"))
            verdict = identityproof.corroborate(
                identityproof.collect(answers))

    # Stage 1c: a second global key for Discogs, and the only one that is not
    # the barcode this collection largely lacks. Second-line like stage 1b --
    # a proved id is not improved by two more requests a release.
    if not verdict.is_proved and target_source == "discogs":
        found = _stage1c_release_urlrel(sources, releases, target_source)
        if found is not None:
            answers.append(found)
            verdict = identityproof.corroborate(
                identityproof.collect(answers))

    # Stage 2c: a credit naming several artists makes a stage-1 answer a fact
    # about the RELEASE, not about this row. Run BEFORE stage 2b, because it
    # costs no request and because a tie it dissolves is one stage 2b must
    # not then decide on catalogue size (C88's bias runs straight through
    # this population).
    if verdict.status == identityproof.REFUSED:
        dissolved = _stage2c_composite_credit(releases, answers)
        if dissolved is not None:
            verdict = dissolved

    # Stage 2b: a tie is two ids holding one fact each, and stage 2 refuses it
    # because nothing leads. Catalogue overlap asks a different question of the
    # same candidates -- whose discography holds the releases our TAGS already
    # attribute here -- and 63% of real ties have a strict winner (C85).
    #
    # Only on a refusal, and only with rivals: a proved id is not improved by a
    # discography fetch, and a lone provisional is a different decision that
    # this build deliberately does not make (its catalogue is quarantined, and
    # un-quarantining it rests on a signal measured at 80.9% for exactly that
    # thin-catalogue population).
    if verdict.status == identityproof.REFUSED:
        collected = identityproof.collect(answers)
        # A TIE only -- never a COLLISION. Two ids each holding one fact is
        # nothing proved and nothing leading, and today the id is simply
        # dropped. Two ids each CORROBORATED is §5.8 and R15's "a name that
        # genuinely resolves to two verified artists -- not a refusal, and
        # never a silent pick": choosing between them on title overlap would
        # fuse two artists into one row, which is the defect this design
        # exists to remove. Not merely left undecided -- left UNASKED, because
        # the requests would buy a conclusion we may not act on.
        if not any(c.corroboration >= identityproof.MIN_CORROBORATION
                   for c in collected):
            overlap = _stage2b_overlap(
                sources, target_source, releases,
                [str(c.artist_id) for c in collected])
            if overlap is not None:
                verdict = overlap

    # Level 3 on a LONE PROVISIONAL (5.6, 5.7.2). `corroborate` returns
    # PROVISIONAL only when exactly ONE candidate answered exactly once and
    # nothing rivals it, so the status alone identifies the case and
    # `verdict.artist_id` is the id to probe -- no extra state is needed.
    #
    # Deliberately AFTER stage 2b and reachable only from PROVISIONAL: a
    # PROVED id is not improved by a discography fetch, and a REFUSAL is
    # stage 2b/2c/3's territory, where the question is which of several
    # candidates leads rather than whether the only one is right.
    if verdict.status == identityproof.PROVISIONAL:
        confirmed = _stage3_lone_provisional(
            sources, target_source, releases, verdict.artist_id)
        if confirmed is not None:
            verdict = confirmed

    return verdict


def _stage1b(sources, proved_mb_id: Optional[str], target_source: str):
    """A proved MBID's sibling ids, via MusicBrainz URL relationships.

    Name-free: it follows a PROVED id to an editor-curated link. That word is
    load-bearing -- following an unproved MBID here would launder one guess
    into three, which is precisely the fusion this design removes.

    Second-line, not load-bearing on its own: if stage 1 already proved the
    id, this buys nothing. But it is most of Deezer's reach -- stage 1 gets
    Deezer for 67.6% of owned artists, and this measures 82.5%, cutting the
    residue from ~5,275 artists to ~900.

    Still subject to stage 2. A sibling id is a hypothesis like any other,
    and it counts as ONE fact: an editor's link corroborates a lone stage 1
    answer into a proof, but on its own it leaves the id provisional.

    Never asked of MusicBrainz itself -- the MBID is the input, and asking MB
    for its own sibling id would corroborate a fact with itself.
    """
    if not proved_mb_id or target_source == "musicbrainz":
        return None
    client = getattr(sources, "musicbrainz", None)
    if client is None:
        return None
    rels = client.artist_url_rels(proved_mb_id) or {}
    sibling = rels.get(f"{target_source}_id")
    if not sibling:
        return None
    return (target_source, str(sibling), f"urlrel:{proved_mb_id}")


#: Releases stage 1c will probe before giving up on an artist. ONE link is
#: enough -- stage 1b supplies the other fact -- so this bounds how hard the
#: route looks, not how many facts it would use. 3 is the depth C106's 36.2%
#: was measured at; probing deeper here would make the shipped yield
#: incomparable with the figure that justified building it. Each release costs
#: two requests (MB, then Discogs), so the worst case is six.
_STAGE1C_RELEASE_PROBE = 3

#: A MusicBrainz release id is a UUID. beets stores a Discogs or Deezer release
#: id in the same column for albums imported from those sources, and asking
#: MusicBrainz about one produces an error that would be tallied as an outage
#: rather than as "no such release" -- the pilot run did exactly this with
#: ARTIST ids, which is why `reference_set_for_albums` refuses to guess a
#: source from a numeric id.
_MB_RELEASE_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE)


def _stage1c_release_urlrel(sources, releases: list, target_source: str):
    """A second global key for Discogs: what does one of OUR releases link to?

        our tags -> MB RELEASE id -> MB /release?inc=url-rels
                 -> discogs.com/release/N -> get_release(N).artist_id

    Returns one `(source, artist_id, release_key, "stage1c")` answer, or None.
    Nothing in the route is a name search (§0.5 rule 2).

    **Why it exists.** `_stage1b` is worth exactly one fact -- its key is the
    artist -- while `MIN_CORROBORATION` is 2, and Discogs' only other stage-1
    global key is the barcode. This collection's barcodes are largely digital
    distribution UPCs a physical-media database never carried, so **5,257 rows
    (99.5% of Discogs' provisional bucket) could never be proved however much
    catalogue they gained.** More albums do not help; only a second key does.

    **How well it works, and the control that makes that readable (C106):**
    36.2% of the stuck population has at least one such link, against **82.5%
    on a control of releases carrying a physical barcode**. Without the
    control, "the route does not work" and "this population has no physical
    releases" are indistinguishable and call for opposite decisions. The
    remaining ~64% is structurally absent from Discogs, and no key conjures a
    release that is not there.

    **The key is the RELEASE**, so a record whose barcode Discogs already
    knows and whose MB page also carries a Discogs link counts ONCE. Counting
    it twice would prove an id off a single record, defeating R9's two-release
    rule one level above the guard that enforces it.

    **Stops at the first link.** One is enough, and each further release costs
    two requests.

    Discogs only: the route yields a Discogs artist id, and stage 1b is the
    artist-level equivalent everywhere else. A `SourceUnavailable` propagates,
    as it does at every other step -- a refusal derived from an outage deletes
    a real artist further up the add path.

    **Its answer is a fact like any other, and stage 1b + stage 1c PROVE an
    id.** It shipped capped at PROVISIONAL for one day (D14) on the ground
    that both are MusicBrainz editor assertions and so are not the two
    INDEPENDENT facts §0.5 rule 5 asks for. **D15 dropped the cap on its own
    reversal condition**: C114 measured it leaving 99.5% of the population
    exactly where it was (8,780 of 8,822 Discogs provisionals are
    stage1b-only), while the safety it was meant to buy never appeared --
    stage 1c disagreed with the held stage-1b id 0 times in 25. What it
    concedes is real and small: a bad or stale MusicBrainz edit can now carry
    an id to proof through two of its own assertions, and 25/25 agreement is
    evidence that this is rare rather than proof it cannot happen.
    """
    if target_source != "discogs":
        return None
    mb = getattr(sources, "musicbrainz", None)
    discogs = getattr(sources, "discogs", None)
    if mb is None or discogs is None:
        return None

    probed = 0
    for release in releases:
        if probed >= _STAGE1C_RELEASE_PROBE:
            return None
        mb_release_id = (release.get("release_id") or "").strip()
        if not _MB_RELEASE_ID_RE.match(mb_release_id):
            # Not an MBID, so not a question MusicBrainz can answer. Skipped
            # WITHOUT spending the probe budget: an artist whose first three
            # releases are Discogs-imported would otherwise exhaust it having
            # asked nothing.
            continue
        probed += 1
        rels = mb.release_url_rels(mb_release_id) or {}
        discogs_release_id = rels.get("discogs_release_id")
        if not discogs_release_id:
            # A master link is NOT followed. `get_release` takes a release id,
            # and Discogs' two id spaces overlap onto unrelated records, so
            # following a master here would read another artist's credit.
            continue
        found = discogs.get_release(int(discogs_release_id))
        artist_id = (found or {}).get("artist_id")
        if artist_id:
            log.info(
                "stage 1c: MB links our release %s to discogs release %s, "
                "credited to discogs artist %s",
                mb_release_id, discogs_release_id, artist_id,
            )
            return ("discogs", str(artist_id),
                    identityproof.release_key(release), "stage1c")
    return None


def _mb_artist_from_spotify_id(sources, spotify_artist_id: str):
    """Spotify artist id -> MusicBrainz artist id, via A0's artist_by_url.

    One request, name-free, authoritative: MusicBrainz editors link streaming
    services on ARTIST pages far more consistently than on releases (measured
    85.7% and 75.3% on two real playlists, against 26.7% for the album-level
    route, which is why the album route is not used).

    Returns None when MB holds no such link. A SourceUnavailable propagates:
    the caller must not read an outage as "no link", because that turns a
    transient 503 into a dropped artist.
    """
    spotify_artist_id = (spotify_artist_id or "").strip()
    if not spotify_artist_id:
        return None
    url = f"https://open.spotify.com/artist/{spotify_artist_id}"
    # artist_by_url returns {"artist_id", "artist_name"} -- NOT {"id"}.
    # Reading the wrong key returns None for every artist MusicBrainz does
    # link, which looks exactly like "no editor linked this one".
    artist = sources.musicbrainz.artist_by_url(url)
    return (artist or {}).get("artist_id") or None


def _partition_by_identifier(
    entries: list[dict], *, require_mbid: bool,
) -> tuple[list[dict], list[dict]]:
    """Split feed entries into (resolvable, skipped) — R17.

    A ListenBrainz sitewide-chart entry with no ``artist_mbid`` is skipped and
    reported, never name-resolved. A popularity rank is not identity, and
    name-resolving a chart entry is the exact path that produces *fusion*:
    two genuinely different artists both resolve to the same most-popular
    MBID, the second is never added at all, and the loss is reported as a
    success. Measured cost of the rule: 2.8% of chart entries.

    LB's popularity API is MBID-only, so there is nothing to bridge these to
    either — this is the one residue section 5.10 cannot escalate. Every other
    import path carries a tag, a seed or a track, so `require_mbid` is False
    for them and they keep their fallbacks.
    """
    if not require_mbid:
        return list(entries), []
    keep: list[dict] = []
    skipped: list[dict] = []
    for entry in entries:
        target = keep if (entry.get("mbid") or "").strip() else skipped
        target.append(entry)
    return keep, skipped


# Upper bound on `count`/`offset` for every list importer (the Last.fm tag and
# similar-artists imports, and the two ListenBrainz sitewide charts). It exists
# to stop a mistyped form field from queueing an unbounded background job, not
# to express what a source can serve: the deepest real ranking we measured is
# 126,339 (Last.fm tag "rock"), so this is not a practical constraint on any
# import someone actually means to run.
#
# It is emphatically NOT the old 1000. That number was applied uniformly to
# every importer while being wrong about all of them — too low for the tag
# importer, which paginates to six figures, and too *high* for the other three,
# whose real ceilings are the source's (250 for Last.fm similar artists, 1000
# for both ListenBrainz sitewide rankings) and are documented on the clients
# that enforce them. Those importers now return fewer rows than asked for and
# say so in the summary, rather than being clamped by a number that pretended
# to be their limit.
#
# Note what a large count actually costs: every matched artist is added AND
# initial-synced against the rate-limited sources, so a 10,000-artist import is
# hours of work, not a big response.
MAX_IMPORT_COUNT = 100_000

# How many names one result row lists before it stops and says "…and N more".
# The counts beside the rows stay exact — only the expandable name list is cut,
# the same treatment `popular_unmatched_tracks` already gets.
#
# This exists because lifting MAX_IMPORT_COUNT lifted the panel's size with it.
# Measured by rendering the real template: 1,000 added names is a 27 KB panel
# and 10,000 is 264 KB, with 10,000-plus-500-ambiguous reaching 1.39 MB. (The
# panel is rendered once, at completion — a mid-run poll returns 204 — so this
# is page weight and DOM size, not per-poll traffic.) The rows partition the
# import, so capping each one bounds the whole page whatever the count.
#
# 1000 is deliberately not lower: it is exactly the old count ceiling, so no
# import that was possible before this change displays any differently now.
MAX_RESULT_NAMES = 1000

# Ambiguity and namesake rows get a much tighter cap because each entry is far
# heavier than a name — MusicBrainz candidates with disambiguation and release
# counts, a live Add form carrying eight hidden fields, and a Hide form, about
# 2.4 KB apiece against ~26 bytes for a name. 200 of them is still a 479 KB
# page; 50 holds the worst case near 150 KB.
#
# 50 is also the honest number for what these rows are: a by-hand to-do list,
# not a report. Nobody adjudicates 200 ambiguous names in one sitting, and the
# row now tells the operator how to reach the rest. It matches the cap
# `popular_unmatched_tracks` already uses for the same "long tail, show a
# sample" reason.
MAX_RESULT_DETAILS = 50


def _import_artist_list(
    sources: SourceRegistry,
    db: Database,
    artists: list[dict],
    *,
    seed_key: str,
    seed_value: str,
    monitor_mode: str = "all",
    resync_existing: bool = False,
    max_workers: Optional[int] = None,
    want_scope: str = "all",              # "all" | "popular" | "none"
    popular_top_n: Optional[int] = None,  # None -> SEEKR_POPULAR_TRACKS_DEFAULT
    per_artist_hook: Optional[Callable[[dict, dict], None]] = None,
    fetch_genres: bool = False,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict:
    """Add (and initial-sync) each discovered artist.

    Shared by `import_lastfm_tag`, `import_lastfm_similar`, and
    `import_spotify_playlist`: the only thing that differs between them is how
    `artists` was produced and how the seed is labelled in the summary
    (`seed_key`/`seed_value`, e.g. ``tag``/``"shoegaze"`` or
    ``seed_artist``/``"Radiohead"``). An artist carrying a supplied
    MusicBrainz id is anchored on MusicBrainz directly; one without is resolved
    by name against MusicBrainz, then Deezer, then Discogs (in that order) and
    anchored on the first source that matches. Only artists that no source can
    resolve land in the ``no_mbid`` bucket (skipped and tallied). Per-artist
    syncs run on a bounded thread pool (same worker model as sync_all_artists),
    so a rotating proxy's lanes are exercised.

    When `resync_existing` is set, artists that already exist are re-synced
    (their discography refreshed across every source) instead of being left
    as-is — picking up releases added since they were last synced. Off by
    default because a re-sync spends rate-limited source calls per artist.

    `want_scope` decides what lands on the Wanted page for each artist (only
    under `monitor_mode="all"` — 'selected'/'none' leave wanting to the user):
    "all" wants every unowned album; "popular" wants only the albums
    containing each artist's `popular_top_n` most-streamed tracks
    (want_popular_for_artist; `popular_top_n=None` resolves
    SEEKR_POPULAR_TRACKS_DEFAULT once, up front, so one N covers the whole
    operation); "none" wants nothing — albums stay monitored but are not
    flooded onto the Wanted page (the Spotify importer's track-level mode
    wants specific albums itself instead).

    `progress(done, total)`, when given, is called once with ``done=0``
    before the pool starts and once per artist as their futures complete. The
    leading zero is load-bearing: it is the first moment the caller learns the
    importer's pre-phase (playlist scrape, chart fetch) finished, which is
    otherwise invisible. Calls are made from the single-threaded collection
    loop, never the pool, so the callback needs no locking of its own.
    Failures are logged and swallowed — a counter is a display detail, and an
    import that did the work must not be reported as failed because the panel
    went away.

    `per_artist_hook(artist, result)`, when given, runs on the pool thread for
    every artist that was added or already existed (after the want step).
    `artist` is the caller's own dict, so extra keys (e.g. the playlist
    importer's ``track_titles``) ride through untouched. Hook failures are
    logged and swallowed — the artist itself was added fine.

    Returns a summary dict:
      ``{<seed_key>, requested, added, already_existing, no_mbid, failed,
      errors, resync_existing}`` plus the matching ``added_names`` /
      ``already_existing_names`` / ``no_mbid_names`` lists (sorted) so the UI
      can show who fell into each bucket. With ``want_scope="popular"`` it
      additionally carries ``popular_top_n`` (the resolved N),
      ``popular_albums_marked`` / ``popular_tracks_matched`` /
      ``popular_tracks_owned`` / ``popular_tracks_unmatched`` (summed over
      artists), and ``popular_no_data`` + ``popular_no_data_names`` (sorted)
      for artists no source had popularity data for (nothing marked).
    """
    summary = {
        seed_key: seed_value,
        "requested": len(artists),
        "added": 0,
        "already_existing": 0,
        "no_mbid": 0,
        # Names MusicBrainz holds more than one distinct artist for, with no
        # catalogue yet to tell them apart. Not a failure and not "not found":
        # a decision only the operator can make, so it is tallied separately
        # rather than folded into no_mbid.
        "ambiguous": 0,
        # Names that DID resolve, to an identity whose sources hold no releases
        # at all. Its own bucket for the same reason as `ambiguous`: counting it
        # as added claims an artist the operator did not gain, and folding it
        # into no_mbid says nothing resolved when something did. The row is not
        # kept (see add_and_sync_artist's drop_if_empty), so this is the only
        # record that the name was tried.
        "empty": 0,
        # Names whose declared anchor the reference set PROVED wrong (A5,
        # R1 door two). Its own bucket for the same reason as `empty`: the
        # name resolved to something, and adding it would have created a row
        # carrying another artist's discography. Counting it as
        # already_existing — where the catch-all below used to send it —
        # would report a refusal as a success, which is the exact shape of
        # loss §1.3 is about. Only ever non-zero with SEEKR_PROVE_IDENTITY on.
        "anchor_refused": 0,
        "failed": 0,
        "errors": [],
        "resync_existing": resync_existing,
        # Per-category artist names, so the UI can list who fell into each
        # bucket behind a show/hide menu. The integer counts above stay the
        # source of truth for totals (len() of these mirrors them).
        "added_names": [],
        "already_existing_names": [],
        "no_mbid_names": [],
        "ambiguous_names": [],
        "empty_names": [],
        "anchor_refused_names": [],
        # Full evidence per ambiguous name (candidates with their MB
        # disambiguation comments, plus any same-named rows already held), so
        # the UI can show what the operator has to choose between.
        "ambiguous_details": [],
        # Names that DID import, but where MusicBrainz holds another real
        # artist of the same name that was passed over. Not a problem and not
        # a bucket of skipped work — the import succeeded — but the operator
        # is entitled to know a second one exists, which is the only way they
        # can decide to hold both. Fragments are excluded upstream, so this
        # lists artists, not parody uploads.
        "namesakes": 0,
        "namesake_details": [],
        # Entries the operator's blocklist refused before the pool (see
        # below). Its own bucket for the same reason `empty` and
        # `anchor_refused` have one: `requested` counts these, so folding
        # them into nothing would leave the buckets silently failing to
        # account for every entry.
        "blocked": 0,
        "blocked_names": [],
        # The placeholder rows those refusals produced. A blocked entry is no
        # longer dropped: it is held as a source='local' row so the operator
        # can see it, and so a scan has somewhere to attach the albums the
        # collection may already hold under that name.
        "blocked_artist_ids": [],
    }
    if want_scope == "popular":
        # Resolve N once, before the pool: one value covers the whole
        # operation, so every worker (and the summary) sees the same N even
        # if the setting is edited mid-import.
        popular_top_n = popular_top_n if popular_top_n else (
            settings.resolve_typed(db, "SEEKR_POPULAR_TRACKS_DEFAULT") or 10
        )
        summary.update({
            "popular_top_n": popular_top_n,
            "popular_albums_marked": 0,
            "popular_tracks_matched": 0,
            "popular_tracks_owned": 0,
            "popular_tracks_unmatched": 0,
            "popular_tracks_resolved_loose": 0,
            # The titles behind popular_tracks_unmatched. Without them the
            # operator gets a number and no way to judge it — and the number
            # is mostly the popularity source attributing another act's
            # record to this artist, which is only visible by reading the
            # titles. The Spotify tracks mode has surfaced its equivalent
            # (`unmatched_tracks`) since it shipped; this path discarded them.
            "popular_unmatched_tracks": [],
            "popular_no_data": 0,
            "popular_no_data_names": [],
        })
    if fetch_genres:
        summary["genres_albums_tagged"] = 0

    # The operator's blocklist (m032), applied before the pool.
    #
    # Its seeded entries are the compilation credits, and letting one of those
    # through is what makes an import look hung. The cost is not in resolving
    # it — the entity is real and the supplied id is usually correct — it is
    # in syncing it: MusicBrainz's "Various Artists" holds 289,533 release
    # groups, and sync_artist enumerates a catalogue in full, 100 per page,
    # sequentially on one thread. Measured 2026-08-15: 2,896 pages, ~1.2–2.1
    # hours, while the `as_completed` loop below withholds the whole run's
    # summary until it lands. The other 50 of that playlist's 56 artists
    # finished in 35 seconds. But the list is no longer only about
    # compilations: an operator can block any artist they never want a door
    # to add, which is why the bucket is named for the mechanism rather than
    # for what happens to be in it.
    #
    # Refused here rather than in each importer because every door can carry
    # one: a Last.fm tag, a ListenBrainz release feed and a Spotify playlist
    # all credit compilations this way.
    #
    # Read ONCE, here, rather than per entry: an edit landing mid-import must
    # not leave one worker refusing a name another already admitted — the
    # same reason popular_top_n is resolved above rather than inside _do.
    blocked_keys, blocked_mb_ids = db.blocked_artist_keys()
    addable = []
    for entry in artists:
        name = entry.get("name") or ""
        # Either key refuses on its own. The id catches a credit whose name is
        # translated or unusual; the name catches a door that supplied no id
        # at all, which most of them do.
        mb_id = (entry.get("mbid") or "").strip().lower()
        if (name and normalize_title(name) in blocked_keys) or (
                mb_id and mb_id in blocked_mb_ids):
            summary["blocked"] += 1
            summary["blocked_names"].append(name)
            # Held rather than dropped. Nothing is resolved or synced -- that
            # refusal is the point of the list and it is untouched -- but the
            # artist now exists as a container, so a collection scan can put
            # the albums it finds under that name somewhere.
            if name:
                try:
                    held_id, _ = db.add_local_artist(name)
                    summary["blocked_artist_ids"].append(held_id)
                except ValueError:
                    pass    # a name that folds to nothing anchors no row
        else:
            addable.append(entry)
    # Sorted here, not with the other buckets at the end of the function: a
    # list that is ENTIRELY blocked returns early below, and would otherwise
    # be the one case that skipped it.
    summary["blocked_names"].sort()
    if summary["blocked"]:
        log.info(
            "import: refused %d blocked entr(ies): %s",
            summary["blocked"],
            ", ".join(sorted(set(summary["blocked_names"]))),
        )

    if not addable:
        return summary

    workers = _clamp_workers(
        max_workers if max_workers is not None
        else min(len(addable), default_parallel_artists(db))
    )

    def _want_all_unowned(artist_id: int, name: str) -> None:
        """Land every unowned album of `artist_id` on the Wanted page.

        Mirrors the "Mark all wanted" UI action (web.mark_all_wanted): fetch any
        missing track listings, then flag the monitored, unowned albums as
        wanted.

        We unconditionally re-assert monitor-all first (set_monitor_mode), for
        freshly-added artists as well as ones that already existed.
        set_wanted_for_artist only touches monitored, unowned rows, so the
        albums MUST be monitored=1 at this point. For an existing artist this
        flips it from 'selected'/'none' back to 'all'. For a new artist it's a
        cheap, idempotent re-affirm (it was added monitor-all) that closes a
        gap: relying on the insert-time monitored flag left freshly-imported
        artists silently off the Wanted page when that invariant didn't hold,
        whereas existing artists — which always ran this step — landed fine.
        Making both paths identical removes that divergence.
        """
        db.set_monitor_mode(artist_id, "all")
        if db.artist_needs_track_sync(artist_id):
            try:
                fetch_tracks_only_for_artist(
                    sources, db, artist_id, album_executor=album_ex,
                )
            except Exception:
                log.exception("track fetch failed for %s", name)
        db.set_wanted_for_artist(artist_id, True)

    def _want_popular_unowned(artist_id: int, name: str) -> dict:
        """Popular-scope counterpart of _want_all_unowned: mark wanted only
        the albums containing the artist's top-N most-streamed tracks.

        Re-asserts monitor-all first for the same reason _want_all_unowned
        does (see its docstring): _want_albums_containing_tracks only marks
        monitored albums, and an existing artist may sit at 'selected'/
        'none'. No separate track fetch is needed — the matcher fetches
        missing listings itself.
        """
        db.set_monitor_mode(artist_id, "all")
        return want_popular_for_artist(
            sources, db, artist_id, top_n=popular_top_n,
            album_executor=album_ex,
        )

    def _do(artist: dict) -> dict:
        # Other real artists MusicBrainz holds under this same name, when the
        # catalogue rule settled it rather than refusing. Stays None on every
        # other path, including a feed-supplied MBID: nothing searched the
        # name, so nothing knows whether anyone shares it.
        namesakes = None
        if artist.get("mbid"):
            # The feed's MBID is its OWN name->id mapping, and for a shared
            # name it picks wrongly often enough to have minted 48 namesake
            # rows in one run. Checked against what we already hold under
            # this name before anything is added.
            try:
                clash = supplied_mbid_namesake_check(
                    sources, db, artist["name"], artist["mbid"])
            except SourceUnavailable as exc:
                log.warning("namesake check unavailable for %s: %s",
                            artist["name"], exc)
                return {"status": "source_unavailable"}
            if clash and "refuse" in clash:
                return {"status": "ambiguous", "ambiguous": clash["refuse"]}
            ids = (clash or {}).get("reuse") or {"mb_id": artist["mbid"]}
            # No origins override: the feed handed us this MBID, so it is
            # 'supplied' in the only sense the column claims — we did not
            # guess it. Whether Last.fm guessed it is Last.fm's business and
            # not something this row can honestly assert either way. A reuse
            # carries the held row's own Deezer/Discogs id, which is how
            # add_and_sync_artist's dedup finds that row.
            result = add_and_sync_artist(
                sources, db,
                source="musicbrainz",
                source_artist_id=ids["mb_id"],
                name=artist["name"],
                mb_id=ids["mb_id"],
                discogs_id=ids.get("discogs_id"),
                deezer_id=ids.get("deezer_id"),
                monitor_mode=monitor_mode,
                drop_if_empty=True,
                album_executor=album_ex,
            )
        else:
            # LastFM didn't supply an MBID — try name-based resolution across
            # all three sources before giving up. MB first (most authoritative),
            # then Deezer (widest catalog), then Discogs (exact-match-only so
            # safest but narrowest). Each resolve_artist logs a warning when it
            # falls back to a best-effort pick, keeping mismatches auditable.
            resolve_name = strip_disambiguation(artist["name"])
            mb_id = deezer_id = discogs_id = None
            mb_id, ambiguous, namesakes = _resolve_mb_anchor(
                sources, db, resolve_name)
            if ambiguous is not None:
                # Short-circuit: do NOT fall through to Deezer or Discogs.
                # The *name* is what is ambiguous, so the next source is no
                # more trustworthy — and anchoring there would produce a row
                # of unknown identity whose MBID _resolve_mb_guarded then
                # correctly refuses to fill, leaving it permanently
                # identity-less. A line in a report the operator can act on
                # is better than a row nobody can.
                return {"status": "ambiguous", "ambiguous": ambiguous}
            if mb_id:
                # Name-resolved a line ago, so it arrives at
                # add_and_sync_artist looking exactly like an operator-supplied
                # MBID. Saying so is the whole of Defect C: the row records
                # that its identity is an inference, and the merge page can
                # show an operator which ids to distrust.
                result = add_and_sync_artist(
                    sources, db,
                    source="musicbrainz",
                    source_artist_id=mb_id,
                    name=artist["name"],
                    mb_id=mb_id,
                    monitor_mode=monitor_mode,
                    origins={"mb_id": artistresolve.ORIGIN_NAME},
                    drop_if_empty=True,
                    album_executor=album_ex,
                )
            else:
                # A4b replaces what used to stand here: bare Deezer-then-
                # Discogs NAME searches, section 1.3's third door and the
                # worst of the three. A name search returns the most popular
                # namesake, so it either pollutes the row with someone else's
                # discography or fuses two real artists into one.
                #
                # The entry is still holding tracks, and a track answers the
                # release-first question without ever asking who an artist
                # called X is.
                tried = [f"name:{resolve_name}"]
                spotify_ids = artist.get("spotify_artist_ids") or []
                tried += [f"spotify_artist:{s}" for s in spotify_ids]

                bridged = None
                try:
                    # Route A: the Spotify artist id, when the door supplied
                    # one. One MB request, name-free, and it resolves ~75-86%
                    # of a real playlist on its own.
                    for spotify_id in spotify_ids:
                        mb_from_spotify = _mb_artist_from_spotify_id(
                            sources, spotify_id)
                        if mb_from_spotify:
                            bridged = ("musicbrainz", mb_from_spotify)
                            break
                    # Route B: the track bridge. It rescues ~93% of route A's
                    # residue, because the two fail for unrelated reasons.
                    if bridged is None:
                        reference_tracks = _reference_tracks_for(
                            sources, artist)
                        tried += [
                            f"track:{t.get('title')}"
                            for t in reference_tracks[:5]
                        ]
                        bridged = bridge_artist_from_tracks(
                            sources, reference_tracks)
                except SourceUnavailable as exc:
                    # An outage is NOT a refusal. Reporting it as an error
                    # keeps the entry out of the drop record and lets a later
                    # run retry it; swallowing it here would turn a transient
                    # 503 into a permanently dropped artist.
                    log.warning("bridge unavailable for %s: %s",
                                artist["name"], exc)
                    return {"status": "source_unavailable"}

                if bridged is None:
                    # R18: dropped, not queued. An artist no source can place
                    # has no discography to fetch, and a row with no releases
                    # is an empty shell the operator must delete by hand.
                    # R19: but recorded, so the rule stays falsifiable.
                    try:
                        db.record_import_drop(
                            name=artist["name"], door=seed_key,
                            identifiers_tried=tried,
                        )
                    except Exception:
                        log.exception("could not record import drop for %s",
                                      artist["name"])
                    return {"status": "unresolved"}

                bridged_source, bridged_id = bridged
                result = add_and_sync_artist(
                    sources, db,
                    source=bridged_source,
                    source_artist_id=bridged_id,
                    name=artist["name"],
                    mb_id=(bridged_id if bridged_source == "musicbrainz"
                           else None),
                    deezer_id=(int(bridged_id)
                               if bridged_source == "deezer" else None),
                    monitor_mode=monitor_mode,
                    drop_if_empty=True,
                    album_executor=album_ex,
                )

        if result["status"] in ("empty", "anchor_refused"):
            # The row was rolled back or never created, so artist_id names
            # nothing. Everything below this point works on that id — the
            # resync branch would raise "artist not found" (landing the name
            # in `failed`, which is the wrong story) and the want branches
            # would mark albums on a row that no longer exists. Report it and
            # stop.
            #
            # anchor_refused joins it because A5 returns artist_id=None: the
            # add was refused before db.add_artist, so there is even less of a
            # row here than in the empty case.
            return {"status": result["status"], "namesakes": namesakes}
        if result["status"] == "blocked":
            # The name was not on the blocklist (the pre-pool gate let it
            # through) but what it RESOLVED to is: add_and_sync_artist's own
            # gate caught the MBID and held a local placeholder. Same outcome
            # as a pre-pool refusal, so the same bucket. Falling through used
            # to run the want step on the placeholder -- which carries no
            # MBID, so it is not derived-blocked and the popular pass asked
            # Last.fm about it by name -- and then the tally's catch-all
            # reported the refusal as "Already present".
            return {"status": "blocked", "artist_id": result["artist_id"],
                    "namesakes": namesakes}
        is_new = result["status"] == "ok"
        # add_and_sync_artist deliberately skips the sync for an artist that
        # already exists. When asked to, refresh its discography so releases
        # added since the last sync are picked up before we mark albums wanted.
        # A failed re-sync is non-fatal: the artist already exists, so log and
        # carry on rather than failing the whole entry.
        if not is_new and resync_existing:
            try:
                sync_artist(
                    sources, db, result["artist_id"],
                    album_executor=album_ex,
                )
            except Exception:
                log.exception("re-sync failed for %s", artist["name"])
        # A monitor-all import lands each artist's unowned albums on the
        # Wanted page — the whole discography or just the popular slice,
        # per want_scope — both for freshly-added artists and ones that
        # already existed (both are re-monitored to 'all' so their unowned
        # albums qualify). "none" and 'selected'/'none' monitor modes leave
        # the wanted choice to the user.
        #
        # Guarded like the hook and the genre gather below: the artist row is
        # already added (or already existed) by now, so a failure here must
        # not raise out of _do -- that tallied an artist the run DID add as
        # "Failed", with nothing to say it was kept. It lands in its bucket
        # and the error rides along to the summary's error list instead.
        if monitor_mode == "all":
            try:
                if want_scope == "all":
                    _want_all_unowned(result["artist_id"], artist["name"])
                elif want_scope == "popular":
                    result = {
                        **result,
                        "popular": _want_popular_unowned(
                            result["artist_id"], artist["name"]
                        ),
                    }
            except Exception as exc:
                log.exception("want step failed for %s", artist["name"])
                result = {**result, "want_error": str(exc)}
        if per_artist_hook is not None:
            try:
                per_artist_hook(artist, result)
            except Exception:
                log.exception(
                    "per-artist import hook failed for %s", artist["name"]
                )
        # Opt-in genre enrichment, gather half: note which of this artist's
        # albums could take LB tags (runs after wanting/hook so re-synced
        # albums are seen). The fetch+write happens once, after the pool —
        # batched across every artist instead of one LB call per artist.
        if fetch_genres:
            try:
                result = {
                    **result,
                    "genre_gaps": _genre_gap_release_groups(
                        db, result["artist_id"]
                    ),
                }
            except Exception:
                log.exception(
                    "genre-gap scan failed for %s", artist["name"]
                )
        if namesakes is not None:
            result = {**result, "namesakes": namesakes}
        return result

    genre_gaps: dict[int, str] = {}
    done = 0

    def _report_progress() -> None:
        if progress is None:
            return
        try:
            progress(done, len(addable))
        except Exception:
            log.exception("import progress callback failed")

    _report_progress()
    # Two pools, the same shape sync_all_artists uses (see its docstring).
    #
    # `album_ex` is ONE album-fetch pool for the whole import, handed down to
    # every add/sync/want call below — the closures above close over it, and
    # it is bound here, before any of them can run. Without it each artist
    # built its own short-lived pool inside _fetch_tracks_for_artist: roughly
    # 13 thread creations per artist at PROXY_IP_COUNT=13, so ~13,000 for a
    # 1,000-artist import that never needs more than 13 threads at a time.
    # Sharing it also bounds track-fetch concurrency globally rather than
    # per artist, which is the point sync_all_artists makes: a single
    # prolific artist saturates the proxy instead of trickling albums out one
    # per rate-limit tick.
    #
    # The album pool is created OUTSIDE (and so outlives) the artist pool:
    # the inner `with` drains every artist task before the album pool shuts
    # down, so no album future is left orphaned. No deadlock is possible
    # because album tasks never submit back into either pool.
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="trk",
    ) as album_ex, ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="lastfm",
    ) as ex:
        futures = {ex.submit(_do, a): a for a in addable}
        for fut in as_completed(futures):
            artist = futures[fut]
            # Counted at the top of the body, before the tally: the future is
            # already complete here, and the failure branch below `continue`s
            # past the rest of the loop — an artist that raised has still
            # finished, and must still move the counter.
            done += 1
            _report_progress()
            try:
                result = fut.result()
            except Exception as exc:
                summary["failed"] += 1
                summary["errors"].append(f"{artist['name']}: {exc}")
                log.exception("Last.fm import failed for %s", artist["name"])
                continue
            if result["status"] == "ambiguous":
                summary["ambiguous"] += 1
                summary["ambiguous_names"].append(artist["name"])
                summary["ambiguous_details"].append(result["ambiguous"])
            elif result["status"] == "unresolved":
                summary["no_mbid"] += 1
                summary["no_mbid_names"].append(artist["name"])
            elif result["status"] == "empty":
                summary["empty"] += 1
                summary["empty_names"].append(artist["name"])
            elif result["status"] == "anchor_refused":
                summary["anchor_refused"] += 1
                summary["anchor_refused_names"].append(artist["name"])
            elif result["status"] == "source_unavailable":
                # An outage, not an outcome for this artist. The bridge could
                # not be consulted, so nothing was added and — unlike
                # `unresolved` — nothing was recorded as a drop either,
                # because a later run has to retry the name. Tallied as a
                # failure with its own error line so it stays visibly
                # outstanding. Without this branch it fell through to the
                # catch-all below and was counted as `already_existing`,
                # which reports an artist the operator neither gained nor
                # already had — the same shape of loss the `anchor_refused`
                # bucket exists to prevent.
                summary["failed"] += 1
                summary["errors"].append(
                    f"{artist['name']}: source unavailable — not imported, "
                    f"retry later"
                )
            elif result["status"] == "blocked":
                # Blocked by the MBID the name resolved to (see _do). Same
                # bucket as the pre-pool refusals above.
                summary["blocked"] += 1
                summary["blocked_names"].append(artist["name"])
                if result.get("artist_id") is not None and (
                        result["artist_id"]
                        not in summary["blocked_artist_ids"]):
                    summary["blocked_artist_ids"].append(result["artist_id"])
            elif result["status"] == "ok":
                summary["added"] += 1
                summary["added_names"].append(artist["name"])
            else:  # "exists"
                summary["already_existing"] += 1
                summary["already_existing_names"].append(artist["name"])
            if result.get("want_error"):
                # The artist is in its bucket above; the wanting is what
                # failed, and the operator needs to know it did not happen.
                verb = "added" if result["status"] == "ok" else "present"
                summary["errors"].append(
                    f"{artist['name']}: {verb}, but marking albums wanted "
                    f"failed — {result['want_error']}"
                )
            # Orthogonal to the buckets above: this artist imported fine, and
            # separately MusicBrainz holds another real artist of the same
            # name. Tallied after the if/elif rather than inside "ok" because
            # it is not an outcome, it is a note about one.
            namesakes = result.get("namesakes")
            if namesakes:
                summary["namesakes"] += 1
                summary["namesake_details"].append(namesakes)
            # Only artists that reached the want step carry a "popular"
            # stats dict (unresolved ones never do). This loop is
            # single-threaded, so the sums need no lock.
            popular = result.get("popular")
            if want_scope == "popular" and popular:
                summary["popular_albums_marked"] += popular["albums_marked"]
                summary["popular_tracks_matched"] += popular["tracks_matched"]
                summary["popular_tracks_owned"] += popular["tracks_owned"]
                summary["popular_tracks_unmatched"] += (
                    popular["tracks_unmatched"]
                )
                # .get, unlike its neighbours: this key is younger than the
                # stats contract, and a per-artist hook or a caller pinned to
                # an older shape must not crash the whole import over a
                # counter that only feeds one reported line.
                summary["popular_tracks_resolved_loose"] += popular.get(
                    "tracks_resolved_loose", 0,
                )
                summary["popular_unmatched_tracks"].extend(
                    f"{artist['name']} — {title}"
                    for title in popular.get("unmatched") or ()
                )
                if popular["top_tracks_found"] == 0:
                    summary["popular_no_data"] += 1
                    summary["popular_no_data_names"].append(artist["name"])
            gaps = result.get("genre_gaps")
            if gaps:
                genre_gaps.update(gaps)

    if fetch_genres:
        try:
            summary["genres_albums_tagged"] = _apply_genre_tags(
                sources, db, genre_gaps,
            )
        except Exception:
            log.exception("genre enrichment failed")

    # Futures complete out of order; present each bucket alphabetically, then
    # cut it to MAX_RESULT_NAMES. Sorting BEFORE the cut is what makes the cut
    # meaningful: it keeps the alphabetical head rather than whichever names
    # happened to finish first, so "…and N more" hides a knowable remainder
    # instead of an arbitrary one. The counts are tallied separately and are
    # untouched by this, so every row still reports its true size.
    for key in (
        "added_names", "already_existing_names", "no_mbid_names",
        "empty_names", "anchor_refused_names", "blocked_names",
    ):
        summary[key] = sorted(summary[key])[:MAX_RESULT_NAMES]
    summary["ambiguous_details"] = \
        summary["ambiguous_details"][:MAX_RESULT_DETAILS]
    summary["namesake_details"] = \
        summary["namesake_details"][:MAX_RESULT_DETAILS]
    if want_scope == "popular":
        summary["popular_no_data_names"] = sorted(
            summary["popular_no_data_names"]
        )[:MAX_RESULT_NAMES]
        # Capped so a mostly-unmatched bulk import cannot balloon the panel;
        # the count beside it stays exact, and the row says how many it is
        # not showing. Same treatment the Spotify tracks mode gives its own.
        summary["popular_unmatched_tracks"] = sorted(
            summary["popular_unmatched_tracks"]
        )[:50]
    return summary


# ---------------------------------------------------------------------------
# Convenience constructor from env
# ---------------------------------------------------------------------------


def _verify_proxy_lanes(
    proxy_url: str, lane_count: int, echo_url: Optional[str] = None,
) -> None:
    """Probe the proxy for simultaneous distinct exit IPs and warn if it
    exposes fewer than `lane_count`.

    Fewer distinct IPs than lanes means two lanes share one exit IP and each
    still throttles at the full per-IP floor — so that IP gets hit at >1x its
    cap (the over-subscription ban vector). Advisory only: it logs and returns,
    never blocks startup. Gated by PROXY_VERIFY_LANES at the call site.
    """
    # Resolution is INSIDE the try with the probe, not before it. This
    # function promises never to block startup, and it is called from the
    # registry build — so anything here that can raise, including reading the
    # catalog, has to be caught rather than trusted.
    try:
        if not echo_url:
            # `.strip() or default`, never os.environ.get(name, default): the
            # two-arg form falls back only when the key is ABSENT, and an
            # env_file line written as `PROXY_VERIFY_ECHO_URL=` makes the key
            # PRESENT and empty. That handed probe_exit_ips "" — which
            # requests rejects as MissingSchema, a RequestException the probe
            # swallows — so the check reported "could not read any exit IP"
            # and the over-subscription it exists to catch went unmeasured.
            #
            # The default comes from the settings catalog rather than a
            # literal so the documented default and the applied one cannot
            # drift.
            echo_url = (
                os.environ.get("PROXY_VERIFY_ECHO_URL", "").strip()
                or settings.get("PROXY_VERIFY_ECHO_URL").default
            )
        results = probe_exit_ips(proxy_url, lane_count, echo_url=echo_url)
    except Exception:
        log.warning("proxy lane self-check failed to run", exc_info=True)
        return

    distinct = {ip for ip in results if ip}
    if not distinct:
        log.warning(
            "proxy lane self-check: could not read any exit IP from %s "
            "(check PROXY_VERIFY_ECHO_URL / connectivity); skipping",
            echo_url,
        )
    elif len(distinct) < lane_count:
        log.warning(
            "proxy lane self-check: %d lanes configured but only %d distinct "
            "exit IP(s) seen concurrently (%s) — lanes will SHARE IPs and "
            "exceed per-IP rate limits. Lower PROXY_IP_COUNT to %d or add "
            "upstreams.",
            lane_count, len(distinct), ", ".join(sorted(distinct)), len(distinct),
        )
    else:
        log.info(
            "proxy lane self-check: %d distinct exit IP(s) for %d lanes — OK",
            len(distinct), lane_count,
        )


def build_sources_from_env(
    overrides: Optional[Mapping[str, str]] = None,
) -> SourceRegistry:
    """Build the SourceRegistry from the environment, with optional
    `overrides` (the UI's DB-stored settings, keyed by ENV_NAME) consulted
    before the environment for every non-sensitive key. Secrets and
    PROXY_URL are deliberately env-only — they are never DB-backed, so an
    override for them is ignored by construction."""
    ov = overrides or {}

    def _cfg(name: str, default: str = "") -> str:
        value = ov.get(name)
        if value is not None:
            return value
        return os.environ.get(name, default)

    def _optional_float(name: str) -> Optional[float]:
        raw = _cfg(name).strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            log.warning("ignoring invalid %s=%r", name, raw)
            return None

    def _optional_int(name: str, default: int) -> int:
        raw = _cfg(name).strip()
        if not raw:
            return default
        try:
            return max(1, int(raw))
        except ValueError:
            log.warning("ignoring invalid %s=%r, using %d", name, raw, default)
            return default

    def _flag(name: str) -> bool:
        return _cfg(name).strip().lower() in ("1", "true", "yes", "on")

    def _floor(name: str) -> Optional[float]:
        """One rate floor, coerced by the SAME rules the settings page uses.

        Deliberately not _optional_float: float() accepts more than a floor
        can mean. '-5' parses, then clamps to 0.0 in set_min_sleep — no
        pacing at all on the source whose pacing is the problem — and 'inf'
        parses and is not clamped, parking every lane for ever. Both arrive
        silently.

        The sharper half is that the LIVE path resolves through the catalog,
        which rejects both. Hand-rolling the parse here made the same .env
        line mean one thing at boot and another the instant an operator saved
        any setting in any section.
        """
        raw = _cfg(name).strip()
        if not raw:
            return None
        value = settings.coerce_or_none(name, raw)
        if value is None:
            log.warning(
                "ignoring invalid %s=%r; using the built-in floor", name, raw,
            )
        return value

    def _typed(name: str):
        """One catalog key, coerced by the rules the settings page uses, with
        the key's own default when it is unset or unusable.

        The same argument as _floor, applied to a key that HAS a default: a
        second parser here would make `DEEZER_DIRECT=maybe` mean one thing at
        boot and another the moment an operator saves any section. Falling
        back to the catalog default rather than to False also keeps a typo
        from silently disabling a route that ships enabled.
        """
        raw = _cfg(name).strip()
        value = settings.coerce_or_none(name, raw) if raw else None
        if value is None:
            if raw:
                log.warning(
                    "ignoring invalid %s=%r; using the default", name, raw,
                )
            value = settings.coerce_or_none(name, settings.get(name).default)
        return value

    proxy_url = os.environ.get("PROXY_URL") or None
    rate_limit_profile = _cfg("RATE_LIMIT_PROFILE", "default")
    proxy_ip_count = _optional_int("PROXY_IP_COUNT", 1)

    registry = SourceRegistry(
        discogs_token=os.environ.get("DISCOGS_TOKEN", ""),
        mb_token=os.environ.get("MB_TOKEN", ""),
        deezer_token=os.environ.get("DEEZER_TOKEN", ""),
        user_agent=_cfg(
            "USER_AGENT",
            "seekr/2.0 +https://github.com/seekr",
        ),
        mb_user_agent=_cfg(
            "MB_USER_AGENT",
            "seekr/2.0 ( seekr@example.com )",
        ),
        # Base URL for MusicBrainz. Point this at the local mirror's FORWARDER
        # (e.g. http://100.64.10.3:5001/ws/2) to serve lookups and discography
        # browses from local Postgres. Aim it at the forwarder, never the mirror
        # directly: Seekr issues real `?query=` artist searches that a db-only
        # mirror cannot answer, and only the forwarder routes those upstream.
        # Empty = musicbrainz.org, unchanged. See docs/musicbrainz/README.md.
        mb_api_base=_cfg("MUSICBRAINZ_API_BASE", "").strip(),
        priority_str=_cfg(
            "SOURCE_PRIORITY",
            "discogs,musicbrainz,deezer",
        ),
        # Last.fm tag importer. Falls back to a bundled public key so the
        # importer works without configuration; set LASTFM_API_KEY to use
        # your own key's rate budget.
        lastfm_api_key=os.environ.get("LASTFM_API_KEY", "").strip()
        or DEFAULT_LASTFM_API_KEY,
        # ListenBrainz user token. Optional: without it the popularity hop of
        # the popular-wanted scope gets 401 and falls through to Deezer; the
        # charts, similar-artists and genre endpoints work keyless.
        listenbrainz_token=os.environ.get("LISTENBRAINZ_TOKEN", "").strip(),
        # Optional outbound HTTP proxy. Applied to every source client except
        # the two that opt out for a reason of their own: MusicBrainz when it
        # points at the tailnet forwarder, and Deezer under DEEZER_DIRECT.
        # Single URL — a connection-bound sticky proxy pins each persistent
        # connection to one exit IP for its lifetime.
        proxy_url=proxy_url,
        # 'default' = single-IP citizen rates (one lane). 'proxy' = one lane
        # per upstream IP (lane_count = PROXY_IP_COUNT), each lane a persistent
        # connection throttled at the per-IP floor. Requires PROXY_URL. Every
        # source is per-IP throttled (verified empirically), which is why the
        # model works at all — and why Deezer can leave the proxy without
        # losing its pacing, only its IP diversity.
        rate_limit_profile=rate_limit_profile,
        # Number of upstream IPs the proxy exposes. In 'proxy' mode this is the
        # lane count — set it to EQUAL your VPN/HAProxy pool size. Too high
        # over-subscribes (two lanes share an IP -> 2x its rate); too low idles
        # IPs. Default 1 = single lane (safe for direct connections).
        proxy_ip_count=proxy_ip_count,
        # Per-request HTTP timeouts in seconds. Connect timeout should be
        # short (fail fast on dead hosts); read timeout should be generous
        # because paginated endpoints can take a long time server-side.
        connect_timeout=_optional_float("HTTP_CONNECT_TIMEOUT"),
        read_timeout=_optional_float("HTTP_READ_TIMEOUT"),
        # Deezer off the rotator, on this host's own IP. On by default: a
        # single machine can spend Deezer's whole per-IP allowance, and the
        # rotator's exit IPs arrive at Deezer's edge already hot (an opaque
        # 403 HTML page, not a 429). Ignored when there is no proxy to leave.
        deezer_direct=_typed("DEEZER_DIRECT"),
        # Concurrent connections on that one IP. The floor below is divided
        # between them, so this changes how much of the budget is in flight
        # at once, never how large the budget is.
        deezer_direct_lanes=_typed("DEEZER_DIRECT_LANES"),
        # Connections to the MusicBrainz mirror, sharing its one rate floor.
        # Ignored against musicbrainz.org.
        mb_local_lanes=_typed("MB_LOCAL_LANES"),
    )

    # Configured per-lane rate floors, applied before the registry is handed
    # out so the first request already paces correctly. Resolved through the
    # same override-then-env precedence as every other non-sensitive key; an
    # unset floor stays None and leaves the client's compiled-in value.
    registry.apply_rate_floors({
        source: _floor(name)
        for source, name in RATE_FLOOR_SETTINGS.items()
    })

    # Opt-in self-check: confirm the proxy really exposes one distinct exit IP
    # per lane before per-lane throttling trusts that it does. Advisory — logs
    # and continues, never blocks startup. Skipped for single-lane configs.
    if (
        proxy_url
        and rate_limit_profile == "proxy"
        and proxy_ip_count > 1
        and _flag("PROXY_VERIFY_LANES")
    ):
        _verify_proxy_lanes(
            proxy_url, proxy_ip_count,
            echo_url=_cfg("PROXY_VERIFY_ECHO_URL").strip() or None,
        )
    return registry
