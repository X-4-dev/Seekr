"""
db.py - SQLite data access layer.

Conventions:
  - All writes go through `_tx()`, which yields a connection inside a
    BEGIN IMMEDIATE transaction guarded by a module-level write lock.
  - Reads use `_ro()` and do not hold the write lock.
  - SQLite is opened with WAL + busy_timeout for concurrency.

The lock is necessary because sqlite3 in WAL mode allows concurrent readers
but only one writer at a time; the lock serializes our writers cleanly
instead of relying on busy_timeout retries.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator, Mapping, Optional

import artistmerge
import artistresolve
import artistsplit
import dedupe
import migrations
import settings as settings_catalog
from matching import album_key, normalize_genre, normalize_title

log = logging.getLogger(__name__)

VALID_MONITOR_MODES = {"all", "selected", "none"}
VALID_RELEASE_TYPES = {
    "Album", "EP", "Single",
    "Compilation", "Live", "Soundtrack",
    "Remix", "Mixtape", "Demo", "Other",
}
LOCAL_SOURCE = "local"
# 'local' is the placeholder anchor: an artist held only because the operator
# blocked the name and the collection has albums under it. It has no external
# identity, is never synced, and its albums are written from the filesystem.
VALID_SOURCES = {"discogs", "musicbrainz", "deezer", LOCAL_SOURCE}

# Worst rank in the source-priority ordering (lower = better; the three real
# sources occupy 0-2 via SOURCE_PRIORITY). A local album is evidence of files
# on disk, never a catalogue claim, so it must lose every tie.
LOCAL_SOURCE_PRIORITY = 99

_write_lock = threading.Lock()

# How many FTS matches the catalogue search scores before ranking. Bounds the
# worst case: bm25 ordering has no early termination, so an unbounded
# `ORDER BY bm25(...)` costs time proportional to the match set — 561 ms for a
# single common token at 1.41M albums, against 33 ms for the same match with no
# ordering. 500 is comfortably more than the 8 rows shown, so ranking quality
# only degrades for terms broad enough to exceed it (where any ordering is
# fairly arbitrary anyway).
_SEARCH_CANDIDATES = 500

#: Extensions a browser can decode, mirroring web._STREAM_TYPES. A queue must
#: never hand the player a file the stream endpoint will 404, so the two sets
#: are pinned equal by a test rather than kept in step by hand.
#:
#: NOT the same set as collectioninv.MUSIC_EXTENSIONS, and deliberately so.
#: That one decides "is this directory an album", and widening it would change
#: what the scan considers ownable. The practical consequence is that `.aac`
#: and `.oga` -- streamable, but absent from MUSIC_EXTENSIONS -- queue and play
#: fine from the album_files manifest while never receiving a title or
#: duration from the index. Filenames stand in, exactly as they do for an
#: album nobody has indexed yet.
PLAYABLE_EXTENSIONS = (
    ".mp3", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wav",
)

#: The scan signature cache's default collection identifier (m040). A
#: deployment with one collection has exactly one value for it. It must NEVER
#: be derived from the mount path or the collection mode -- that is precisely
#: the absolute-path keying m040 exists to replace.
DEFAULT_SCAN_ROOT_KEY = "default"

# --- Artist genre aggregation ------------------------------------------------
#
# An artist's genre set is *aggregated* from its albums' file-tag genres rather
# than taken as the raw union: a genre counts as the artist's only if it shows
# up on a meaningful share of their tagged albums, so a one-off collaboration or
# concept album doesn't graft an alien genre onto an artist's profile.
#
# Rule ("hybrid share"): a genre qualifies for an artist when it appears on at
# least SEEKR_GENRE_MIN_SHARE of that artist's genre-tagged albums. Artists with
# only SEEKR_GENRE_MIN_ALBUMS_FOR_AGG or fewer tagged albums keep every genre —
# too little data to aggregate, and a small owned catalog shouldn't be blanked
# out. Of the genres that qualify, only the SEEKR_GENRE_MAX_PER_ARTIST most
# popular (by how many of the artist's albums carry each) are kept, so a
# sprawling tag set still shows a tidy, representative handful. The same
# predicate drives the displayed tags, the genre filter, and the per-genre
# artist counts, so all three stay consistent (click a genre and you get exactly
# the artists whose shown tags include it).
#
# The three knobs are resolved at query time (DB override from the settings
# page -> environment -> default) by Database._genre_formula_params, so a UI
# edit takes effect on the next page load with no restart.
#
# The derived (artist_id, genre_id) relation is *materialized* into the
# artist_genres table (m010) rather than recomputed inline: the genre filter's
# predicate can't be pushed below the window function in the SQL below, so
# computing it per query meant full passes over album_genres on every
# genre-filtered library request. Reads (filter, tag hydration, counts) hit
# the table; writes keep it current:
#   - set_album_genres re-derives just its album's artist (one album's tags
#     only ever move that artist's rows) via the artist-scoped variant of
#     the aggregation SQL, so the refresh only reads that artist's albums;
#   - remove_artist is handled by the FK cascade (the aggregation is
#     per-artist, so no other artist's rows depend on the removed one);
#   - a settings write or a fresh process marks the whole table stale, and
#     the next read rebuilds it (_ensure_artist_genres).

# Derived (artist_id, genre_id) relation: the pairs that pass the rule above.
# `hits` = how many of the artist's albums carry the genre; `total` = how many
# of the artist's albums carry *any* genre (its tagged-album base). Genres that
# clear the share rule are ranked by popularity (`hits` desc, name as a stable
# tiebreak) and capped to the top SEEKR_GENRE_MAX_PER_ARTIST per artist.
# album_genres only has rows for owned/scanned albums, so this aggregates over
# a small slice of the catalog. Only the artist_genres maintenance paths run
# this SQL; queries read the materialized table.
#
# Two variants from one template. The whole-catalog form (empty scope, three
# bound params in placeholder order: min-albums-for-agg, min-share,
# max-per-artist — see _genre_formula_params) backs the full rebuild. The
# per-artist form scopes *both* inner GROUP BYs to one artist (two extra
# leading params, the artist id twice) and backs set_album_genres's targeted
# refresh: scoping only the outer query isn't enough, because SQLite pushes
# such a predicate into the hits subquery but still materializes the totals
# subquery over every album — O(catalog) per scanned album. The aggregation
# is per-artist, so the scoped form returns exactly the unscoped form's rows
# for that artist.
_ARTIST_GENRE_PAIRS_TEMPLATE = """
    SELECT artist_id, genre_id
    FROM (
        SELECT c.artist_id AS artist_id, c.genre_id AS genre_id,
               ROW_NUMBER() OVER (
                   PARTITION BY c.artist_id
                   ORDER BY c.hits DESC, g.name COLLATE NOCASE
               ) AS rank
        FROM (
            SELECT al.artist_id AS artist_id, ag.genre_id AS genre_id,
                   COUNT(DISTINCT ag.album_id) AS hits
            FROM album_genres ag
            JOIN albums al ON al.id = ag.album_id
            {scope}
            GROUP BY al.artist_id, ag.genre_id
        ) c
        JOIN (
            SELECT al.artist_id AS artist_id,
                   COUNT(DISTINCT ag.album_id) AS total
            FROM album_genres ag
            JOIN albums al ON al.id = ag.album_id
            {scope}
            GROUP BY al.artist_id
        ) t ON t.artist_id = c.artist_id
        JOIN genres g ON g.id = c.genre_id
        WHERE t.total <= ? OR c.hits * 1.0 / t.total >= ?
    )
    WHERE rank <= ?
"""

_ARTIST_GENRE_PAIRS_SQL = _ARTIST_GENRE_PAIRS_TEMPLATE.format(scope="")
_ARTIST_GENRE_PAIRS_ONE_ARTIST_SQL = _ARTIST_GENRE_PAIRS_TEMPLATE.format(
    scope="WHERE al.artist_id = ?"
)

# The "dead at source" count behind the library status strip. Module-level, and
# public, for one reason: its WHERE clause has to keep implying m022's partial
# index `idx_artists_dead_probe`, or SQLite drops to a full scan of `artists`
# (~31 MiB of bio text; 65-88 ms instead of 27 ms) while still returning the
# right answer. Tests assert EXPLAIN QUERY PLAN on this exact string, which only
# means anything if production executes the same string. See
# Database.count_dead_at_source and migrations._m022_artists_dead_probe_index.
DEAD_AT_SOURCE_SQL = """
    SELECT COUNT(*) FROM artists ar
     WHERE ar.synced_at IS NOT NULL
       AND (ar.discogs_id IS NOT NULL
            OR ar.mb_id IS NOT NULL
            OR ar.deezer_id IS NOT NULL)
       AND NOT EXISTS (
           SELECT 1 FROM albums al WHERE al.artist_id = ar.id
       )
"""


def _normalize_search(value: Optional[str]) -> Optional[str]:
    """Accent/ligature/case folding for artist-name storage and search.

    Delegates to :func:`matching.normalize_title` so the persisted
    ``artists.normalized_name`` column and the search needles bound against
    it fold text the same way album matching does. None passes through."""
    if value is None:
        return None
    return normalize_title(value)


def _blocked_predicate(alias: str = "artists") -> str:
    """SQL boolean: is this artist row on the operator's blocklist (m032)?

    THE definition of "blocked", derived rather than materialized. A block
    added or deleted on /ui/artist-blocks therefore takes effect everywhere at
    once, and unblocking restores a hidden discography with no repair pass --
    which is the whole reason there is no `artists.blocked` column to drift.

    Two halves, either sufficient on its own: the folded name (the same
    normalize_title folding artists.normalized_name and
    artist_blocks.match_key both store) and the MusicBrainz id, which catches
    a credit whose name is translated or unusual.

    The `!= ''` guards are load-bearing, not defensive. In artist_blocks the
    empty string is the "this row does not block by that key" marker, and
    artists.normalized_name is NOT NULL DEFAULT '' -- so without the guard
    every nameless artist row would match an id-only block.

    `alias` is the artists table's alias in the caller's FROM clause. It is
    interpolated into SQL, so callers pass a literal, never user input. Both
    subqueries seek their partial unique index; tests/test_artist_blocks.py
    asserts that on the real SQL string.
    """
    return (
        f"(EXISTS (SELECT 1 FROM artist_blocks b"
        f"          WHERE b.match_key = {alias}.normalized_name"
        f"            AND b.match_key != '')"
        f" OR EXISTS (SELECT 1 FROM artist_blocks b2"
        f"             WHERE b2.mb_id = {alias}.mb_id AND b2.mb_id != ''))"
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _similar_staleness(ttl_days: int) -> tuple[int, str]:
    """(force, cutoff) for the similar-backfill queries' staleness test,
    `(? OR s.newest IS NULL OR s.newest < ?)`.

    force is 1 when ttl_days <= 0: every artist is stale, as
    artist_similar_stale already says outright. Deriving that from a cutoff
    of "now" instead relied on the clock having moved since the last write,
    and one that has not (a 15.6 ms tick on Windows' Python 3.12) left a
    just-fetched artist out of a forced sweep.
    """
    force = 1 if ttl_days <= 0 else 0
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=max(0, ttl_days))
    ).isoformat()
    return force, cutoff


# How long the duration backfill leaves an album it has already asked the
# sources about (albums.durations_checked_at, m043) before asking again.
DURATION_RECHECK_DAYS = 30

# How long a track fetch leaves an album that no source had a tracklist for
# (albums.tracks_checked_at, m048) before asking again. Short, unlike the
# duration window: an album announced before release often gets its
# tracklist within days, and until it has one it cannot be downloaded.
TRACKS_RECHECK_DAYS = 7


# What upsert_albums' conflict arm writes into each column, ONE expression
# per column, used twice: as the SET, and in the WHERE that skips the update
# when no column would change. Both come from this table, so the skip test is
# the SET itself and cannot drift from it.
#
# Without the skip, every re-sync rewrote every album row once per source
# (and bumped updated_at, the stale-wanted diagnostic's clock): the SET
# always names title, and SQLite fires `UPDATE OF title` triggers on any
# update naming it (m049 guards those).
#
# release_type: MusicBrainz has the richest type vocabulary
# (Compilation/Live/Soundtrack/Remix/Mixtape/Demo/Other in addition to
# Album/EP/Single), so its label wins regardless of source_priority. "The row
# has MB's label" is read off the row having an MB release group, NOT
# albums.source: source is the PRIORITY winner, so with Deezer or Discogs
# outranking MB, a non-MB source upserted after MB (sync_artist's order is
# Discogs, MB, Deezer) used to overwrite MB's label on every sync -- and under
# the default order Discogs did, until MB restored it, or for good when MB
# failed that sync. If neither side is MB, source_priority decides.
_ALBUM_UPSERT_COLUMNS: dict[str, str] = {
    "title": """CASE
                        WHEN excluded.source_priority <= albums.source_priority
                        THEN excluded.title ELSE albums.title END""",
    "year": """CASE
                        WHEN albums.year IS NULL THEN excluded.year
                        WHEN excluded.source_priority <= albums.source_priority
                        THEN excluded.year ELSE albums.year END""",
    "release_type": """CASE
                        WHEN excluded.source = 'musicbrainz' THEN excluded.release_type
                        WHEN albums.source = 'musicbrainz'
                          OR albums.mb_release_group_id IS NOT NULL
                        THEN albums.release_type
                        WHEN excluded.source_priority <= albums.source_priority
                        THEN excluded.release_type ELSE albums.release_type END""",
    "thumb": """CASE
                        WHEN albums.thumb IS NULL OR albums.thumb = ''
                        THEN excluded.thumb
                        WHEN excluded.source_priority <= albums.source_priority
                        THEN excluded.thumb ELSE albums.thumb END""",
    "source": """CASE
                        WHEN excluded.source_priority <= albums.source_priority
                        THEN excluded.source ELSE albums.source END""",
    "source_priority":
        "MIN(albums.source_priority, excluded.source_priority)",
    "discogs_master_id":
        "COALESCE(excluded.discogs_master_id, albums.discogs_master_id)",
    "discogs_release_id":
        "COALESCE(excluded.discogs_release_id, albums.discogs_release_id)",
    "mb_release_group_id":
        "COALESCE(excluded.mb_release_group_id, albums.mb_release_group_id)",
    "deezer_album_id":
        "COALESCE(excluded.deezer_album_id, albums.deezer_album_id)",
}
_ALBUM_UPSERT_SET = (
    ",\n".join(f"                    {col} = {expr}"
               for col, expr in _ALBUM_UPSERT_COLUMNS.items())
    + ",\n                    updated_at = excluded.updated_at\n"
    + "                WHERE "
    + "\n                   OR ".join(f"({expr}) IS NOT albums.{col}"
                                     for col, expr in _ALBUM_UPSERT_COLUMNS.items())
)


def _epoch_now() -> int:
    """Whole seconds since the epoch, UTC. The claim-expiry clock.

    Claim expiry is COMPARED, never displayed, so it is stored and compared as
    an integer rather than as one of this schema's TEXT ISO timestamps.
    Comparing ISO strings lexicographically works only while both sides come out
    of the identical formatter; a space separator, seconds precision or a naive
    datetime on either side silently misorders every lease -- making them all
    immortal or all already dead -- and no test can catch that, because both
    sides would be equally wrong. An integer removes the failure mode instead of
    guarding it.
    """
    return int(datetime.now(timezone.utc).timestamp())


def _choose_survivor_keeping_catalogue(
    group: list[dict], catalogue: dict[int, int],
) -> dict:
    """dedupe.choose_survivor, but a cluster spanning two artist rows stays on
    whichever row holds the artist's catalogue.

    choose_survivor breaks ties on source_priority. With the default
    discogs,musicbrainz,deezer that lets a MusicBrainz album on a sparse,
    freshly-added twin outrank a Deezer album on the established row — measured
    on the operator's library, it moved 1,176 of 1,328 albums onto the twins.
    The duplicates still collapse either way and ownership is unaffected, but
    the artist's catalogue ends up split across two rows for no gain.

    An owned copy still outranks an unowned one: it carries the on-disk path,
    and losing that orphans the library link. But when *every* copy is owned,
    ownership no longer discriminates and the old rule falls through to
    source_priority — which is how 'Culture Shock' moved 26 albums off its
    established row (89 albums) onto its sparse twin (48). So narrow to the
    owned copies first, then let the catalogue decide among them. Carrying the
    path across is already handled by _merge_album_group, and owned_conflict
    guarantees at most one distinct owned path per cluster.

    `catalogue` is empty for the single-artist case, which therefore behaves
    exactly as it always has.
    """
    if len({a["artist_id"] for a in group}) < 2:
        return dedupe.choose_survivor(group)
    pool = [a for a in group if a.get("owned")] or group
    homes = {a["artist_id"] for a in pool}
    if len(homes) < 2:
        return dedupe.choose_survivor(pool)
    # Most albums wins; oldest row breaks a tie, so the choice never depends on
    # which of the twins happened to trigger this run.
    home = min(homes, key=lambda i: (-catalogue.get(i, 0), i))
    return dedupe.choose_survivor([a for a in pool if a["artist_id"] == home])


# Columns of the artists table — the allowlist for get_artists(columns=...),
# which interpolates names into the SELECT. Callers pass literals, but
# validating against this set keeps a typo (or any future caller) from
# building a broken or injected query.
_ARTIST_COLUMNS = frozenset({
    "id", "source", "source_artist_id", "name", "profile", "thumb",
    "discogs_id", "mb_id", "deezer_id", "monitor_mode", "added_at", "synced_at",
})


# The wanted-queue order, shared by get_all_wanted_missing and the claim query.
# Manual priority leads; otherwise FIFO by when the artist was first added, so a
# newly added artist lands at the back rather than jumping ahead by name.
_WANTED_ORDER_BY = """
        ORDER BY (ar.priority IS NULL) ASC, ar.priority ASC,
                 artist_added ASC, ar.id ASC,
                 al.added_at ASC, al.year ASC, al.title ASC
"""

# Pins a WHOLE-queue read to the partial index that holds exactly the queue.
# Left to itself, SQLite 3.46 (the image's) reaches the wanted rows artist by
# artist -- the window's PARTITION BY artist_id, or a GROUP BY ar.id, rewards
# artist order -- walking all 16k artists through
# idx_albums_artist_owned_monitored: 0.4-0.8 s on the production snapshot
# even with exact statistics, and 124 s through idx_albums_owned_release_key
# with sampled ones (see Database._FLAG_LED_INDEXES). Through this index:
# 0.005 s. INDEXED BY is SQLite's tool for a time-sensitive plan: if the
# index were ever dropped the statement fails to prepare instead of slowing
# down. Not for the per-artist or by-id forms, which have a better index.
_WANTED_INDEX = "INDEXED BY idx_albums_wanted"

def _claim_select_sql(id_count: int = 0, exclude_count: int = 0) -> str:
    """The claim SELECT, optionally narrowed to specific album ids.

    ONE string with one optional predicate, rather than two SQL statements: the
    resume path (claim_specific_albums) must apply exactly the same eligibility
    rules as the ordinary path -- still wanted, still monitored, not owned, not
    blocked, not held by another worker, and not the twin of an album another
    worker holds. A second hand-written statement would drift from this one
    silently, and the drift would show up as a stack importing an album it was
    no longer entitled to, which is the failure the resume path exists to stop.

    `id_count` > 0 adds `AND al.id IN (?, ?, ...)` and DROPS the LIMIT: a resume
    is bounded by the ids asked for, and it is finishing work already paid for
    rather than starting new work, so the admission window does not apply.

    Parameters, in order:
        id_count == 0:  now_epoch, worker, now_epoch, limit
        id_count  > 0:  now_epoch, worker, worker, now_epoch, *album_ids

    (The resume form takes `worker` twice: once to let this worker past its OWN
    live claim, once for the collision guard's `c2.worker <> ?`.)

    `exclude_count` > 0 (ordinary path only) adds `AND al.id NOT IN (?, ...)`:
    albums the worker has said it will not work right now. Parameters then:
        now_epoch, worker, now_epoch, *excluded_ids, limit
    Without it the string is exactly CLAIM_SELECT_SQL, whose plan is pinned.
    """
    # The resume form finds its albums by id; the others read the whole queue.
    body = _CLAIM_SELECT_BODY.replace(
        "/*WANTED_INDEX*/", _WANTED_INDEX if id_count <= 0 else "")
    if id_count <= 0 and exclude_count > 0:
        placeholders = ", ".join("?" for _ in range(exclude_count))
        return (body.replace("/*OWN_CLAIM_FILTER*/", "")
                + f"\n                  AND al.id NOT IN ({placeholders})"
                + f"\n{_WANTED_ORDER_BY}                LIMIT ?\n")
    if id_count <= 0:
        return (body.replace("/*OWN_CLAIM_FILTER*/", "")
                + f"\n{_WANTED_ORDER_BY}                LIMIT ?\n")
    placeholders = ", ".join("?" for _ in range(id_count))
    return (body.replace("/*OWN_CLAIM_FILTER*/", "AND c.worker <> ?")
            + f"\n                  AND al.id IN ({placeholders})"
            + f"\n{_WANTED_ORDER_BY}")


# The claim SELECT, as ONE named string, so tests can assert its query plan
# against the real statement instead of a copy that silently rots.
#
# Index regressions here are invisible by nature -- the query goes on returning
# correct rows, just slowly -- and this runs on every window refill of every
# stack in the fleet, so it is the last place that should degrade unnoticed.
# tests/test_album_claims.py::QueryPlanTest pins it.
#
# Parameters, in order: now_epoch, worker, now_epoch, limit.
_CLAIM_SELECT_BODY = f"""
                SELECT al.id, al.title, al.year, al.release_type,
                       al.mb_release_group_id,
                       ar.id AS artist_id, ar.name AS artist_name,
                       ar.priority AS artist_priority,
                       MIN(al.added_at) OVER (PARTITION BY al.artist_id)
                           AS artist_added
                FROM albums al /*WANTED_INDEX*/
                JOIN artists ar ON ar.id = al.artist_id
                WHERE al.wanted = 1
                  AND al.monitored = 1 AND al.owned = 0
                  AND NOT {_blocked_predicate('ar')}
                  -- Already leased to someone (possibly this worker).
                  --
                  -- The RESUME form narrows this to someone ELSE, by replacing
                  -- the marker below. The two questions genuinely differ: the
                  -- ordinary claim asks "give me albums I do not have", so
                  -- re-offering one this worker already holds would waste a
                  -- slot of its admission window; the resume asks "may I still
                  -- have these particular albums", and must answer yes to one
                  -- it is already holding, or a retry of the resume refuses the
                  -- album the first attempt just granted.
                  AND NOT EXISTS (
                      SELECT 1 FROM album_claims c
                      WHERE c.album_id = al.id AND c.expires_at > ?
                      /*OWN_CLAIM_FILTER*/
                  )
                  -- Spec 5.2.1. Two rows naming the same `Artist/Album` handed
                  -- to two workers is a guaranteed collision at the gather
                  -- stage, and neither stack can detect it: they are different
                  -- filesystems on different hosts. Keyed on the artist NAME,
                  -- because the collision source is duplicate ARTIST rows --
                  -- albums' UNIQUE(artist_id, normalized_title) means an
                  -- id-based key could never fire.
                  --
                  -- The c2.worker inequality below is load-bearing: ONE worker
                  -- holding both is fine and must stay fine, since its own
                  -- atomic beets publish already handles that case.
                  -- (Deliberately no '?' in this comment: SQLite ignores one
                  -- inside a comment, but it makes the placeholder count read
                  -- wrong to anyone auditing the parameter tuple.)
                  AND NOT EXISTS (
                      SELECT 1 FROM album_claims c2
                      JOIN albums  a2  ON a2.id  = c2.album_id
                      JOIN artists ar2 ON ar2.id = a2.artist_id
                      WHERE c2.worker <> ?
                        AND c2.expires_at > ?
                        AND ar2.normalized_name = ar.normalized_name
                        AND a2.normalized_title = al.normalized_title
                  )"""

# The whole-queue form (pinned to idx_albums_wanted), and still the string
# QueryPlanTest pins.
CLAIM_SELECT_SQL = _claim_select_sql()


class LastAdminError(Exception):
    """The write would leave no enabled admin: nobody could administer the
    instance. Raised from inside the write transaction (see
    Database._guard_last_admin), so the check and the write are atomic."""


class WorkerIdentityConflict(Exception):
    """A worker name is held by a different installation. Design D9.

    Not a validation error and not a race: it means two stacks are configured
    with one worker_name, which actively damages both -- they renew and release
    each other's claims, so each keeps losing albums it is still downloading.
    The presenting stack must exit rather than continue (D8).
    """

    def __init__(self, name: str, held_by: str, presented: str):
        super().__init__(
            f"worker {name!r} is held by instance {held_by!r}, "
            f"not {presented!r}")
        self.name = name
        self.held_by = held_by
        self.presented = presented


def album_year_sort_key(album: Mapping) -> tuple:
    """The artist page's "year" order: undated last, then year, then title
    folded with str.lower(), then id so exact ties still have one order.

    Shared with web._ALBUM_SORTS so the player's "next album" can never
    disagree with the page the operator is looking at. It is Python, not an
    ORDER BY, on purpose: SQLite's lower() folds ASCII only, so "Émile"
    would sort before "échec" in SQL and after it on the page.
    """
    return (album["year"] is None, album["year"] or 0,
            (album["title"] or "").lower(), album["id"])


# "An artist similar to the seed": the identity rule shared by the player's
# similar seed (queue_tracks) and auto-continue (next_owned_album), and the
# same join get_owned_related uses. A neighbour matches when its mbid matches
# an artist's mb_id OR its folded name matches normalized_name. Binds the
# seed artist id TWICE (its neighbour list, then "never the seed itself").
#
# DISTINCT: an artist can satisfy BOTH arms (one neighbour row carrying its
# mbid, another carrying its name), and the join emits it once per matching
# row. The callers' `IN (...)` would absorb a repeat anyway -- a join onto
# this once queued every track twice -- so it only keeps the list short.
#
# Resolved ON ITS OWN, before the albums are read, and not as a predicate
# inside the album query. That predicate (an EXISTS per album) left the
# planner to start from albums or files: 4.1 s on the production snapshot
# under exact statistics, scanning all 1.9M albums, and past 30 s when the
# statistics were 2x out of date, where it scanned 1.28M files and the
# ORDER BY defeated the LIMIT. From the seed outward it is the seed's
# neighbour list (40 rows at most in production) and an index seek per
# neighbour; the album query then reads those artists' albums by artist id.
_SIMILAR_ARTIST_IDS_SQL = """
    SELECT DISTINCT a.id
      FROM artist_similar s
      JOIN artists a
        ON (s.neighbor_mbid IS NOT NULL AND s.neighbor_mbid <> ''
            AND a.mb_id = s.neighbor_mbid)
        OR (s.neighbor_norm <> ''
            AND a.normalized_name = s.neighbor_norm)
     WHERE s.artist_id = ? AND a.id <> ?
     ORDER BY a.id
"""
# ...and the album read it feeds goes by artist, pinned. Without statistics
# SQLite prefers idx_albums_owned_release_key for any "these artists' owned
# albums" read (see Database.refresh_planner_stats), and here that is every
# owned album in the library, filtered afterwards.
_SIMILAR_ALBUMS_INDEX = "INDEXED BY idx_albums_artist_owned_monitored"


class Database:
    def __init__(self, path: str):
        self.path = path
        # One sqlite3 connection per Python thread, cached for the
        # thread's lifetime. SQLite connections are not safe to share
        # across threads without serialisation; thread-local storage
        # gives each worker its own without the per-call connect/PRAGMA
        # round-trip the original code paid. WAL mode lets these
        # connections read concurrently; writes are still serialised by
        # the module-level _write_lock.
        self._tls = threading.local()
        # Every connection handed out by _connect, paired with the thread it
        # belongs to, so a dead thread's connection can be closed explicitly.
        #
        # Thread-local storage alone does NOT release it. The connection is
        # held in a reference cycle, so it outlives its thread and is
        # reclaimed only by a *cyclic* GC pass — and each one holds three OS
        # file descriptors under WAL (the database, the -wal and the -shm).
        # Nothing bounds how many pile up between collections, because the
        # collector is triggered by allocation volume, not by descriptor
        # pressure. On the import path, which creates a fresh short-lived
        # pool per artist (sync_artist -> _fetch_tracks_for_artist), the
        # leak grows with the size of the import: measured at 225 live
        # connections after 100 artists and 696 after 1,000 — about 2,100
        # descriptors, against a default container limit of 1,024. The
        # result was `unable to open database file` raised by the WAL pragma
        # below, with getaddrinfo failing elsewhere in the same instant.
        self._conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
        self._conns_lock = threading.Lock()
        # Callbacks told the ids of albums that have just BECOME wanted (see
        # add_wanted_listener). The duration backfill registers one so a
        # queued album has its durations filled before the downloader reaches
        # it, rather than when the backlog gets round to it.
        self._wanted_listeners: list[Callable[[list[int]], None]] = []
        # Cached get_all_genres() result. The genre aggregation only changes
        # when album_genres does — set_album_genres and remove_artist (whose
        # cascade deletes link rows) invalidate it; nothing else writes that
        # table. None = stale/unset. Attribute swaps are atomic under the
        # GIL, so no lock: a racing reader at worst sees the previous list.
        self._genre_cache: Optional[list[dict]] = None
        # Cached genre-formula params (same pattern). Resolved from the
        # settings table / environment on first use; set_setting and
        # delete_setting invalidate it (and _genre_cache, whose contents
        # depend on these params) so a UI edit applies on the next query.
        self._genre_params_cache: Optional[list] = None
        # Cached collection_stats() result (same pattern as _genre_cache).
        # Its two numbers only change when album rows appear/disappear or
        # flip owned: upsert_albums, set_owned, and remove_artist (cascade)
        # invalidate it; no other writer touches the counted columns.
        self._stats_cache: Optional[dict] = None
        # Cached settings-table reads, keyed by settings key -> stored value
        # (None when the key has no row). get_setting populates it; every
        # write path (set_setting/delete_setting) clears it via
        # _invalidate_settings_caches. The settings table is tiny and rarely
        # written but read on hot paths (per art request, per page that
        # checks downloads), so a fresh SELECT each time was pure waste.
        # Cleared by atomic dict swap, like the other caches, so a racing
        # populate at worst writes into the discarded dict.
        self._settings_value_cache: dict = {}
        # Staleness tracking for the materialized artist_genres table (see
        # the aggregation comment above). A generation counter rather than a
        # bool so an invalidation can't be lost to a racing rebuild: writers
        # bump _artist_genres_gen, _ensure_artist_genres records the
        # generation it rebuilt to, and any bump that lands mid-rebuild
        # leaves the two unequal so the next read rebuilds again. Starts
        # unequal: the table is rebuilt on first use each process lifetime,
        # which also repairs drift from anything that wrote album_genres
        # while this process wasn't running.
        self._artist_genres_gen = 0
        self._artist_genres_built = -1
        # Per table, as of the last refresh_planner_stats: (max rowid seen,
        # rows at that rowid, rows the statistics describe). See
        # planner_stats_outgrown.
        self._planner_stats_marks: dict[str, tuple[int, int, int]] = {}

    # ------------------------------------------------------------------
    # Connection helpers
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        # synchronous=NORMAL is the durability-safe pairing with WAL: it drops
        # an fsync per commit (the ~3 ms cost set_album_genres_bulk fights with
        # batching, and every scan/import/sync write pays) while still being
        # corruption-safe — the only exposure is losing the *last* committed
        # transaction on an OS crash/power loss, never a damaged file. The rest
        # are pure read/scratch speedups: a larger per-connection page cache
        # (~16 MB), in-memory temp tables/sorts, and memory-mapped reads.
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16000")
        conn.execute("PRAGMA mmap_size=268435456")
        self._tls.conn = conn
        self._register(conn)
        return conn

    def _register(self, conn: sqlite3.Connection) -> None:
        """Track `conn` against the calling thread, then sweep.

        Called only on a cache miss — that is, once per thread — so the sweep
        runs exactly as often as connections are created, and the registry
        stays bounded by the number of live threads however long the process
        runs and however many threads pass through it.
        """
        with self._conns_lock:
            self._conns.append((threading.current_thread(), conn))
        self._sweep_dead()

    def _sweep_dead(self) -> None:
        """Close every registered connection whose thread is no longer alive.

        Closing another thread's connection is safe: they are opened with
        check_same_thread=False, the owning thread is gone so nothing can
        still be using it, and one left mid-transaction rolls back. The
        calling thread is skipped explicitly rather than by is_alive() so
        this stays correct if it is ever called off a worker thread.
        """
        me = threading.current_thread()
        dead: list[sqlite3.Connection] = []
        with self._conns_lock:
            live = []
            for thread, cached in self._conns:
                if thread is me or thread.is_alive():
                    live.append((thread, cached))
                else:
                    dead.append(cached)
            self._conns = live
        for cached in dead:
            try:
                cached.close()
            except Exception:
                # A connection we can't close is a leaked descriptor, not a
                # reason to fail the caller's query.
                log.exception("could not close a dead thread's connection")

    @contextmanager
    def _ro(self) -> Iterator[sqlite3.Connection]:
        """Read connection. No locking needed — WAL allows concurrent
        readers and each thread holds its own cached connection."""
        yield self._connect()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Write transaction. Holds the global write lock for its duration."""
        with _write_lock:
            conn = self._connect()
            with conn:
                yield conn

    def init(self) -> None:
        migrations.run(self._connect())

    # Rows ANALYZE samples per index. Bounded so the pass stays cheap however
    # big the library gets: 0.6 s over 1.27M albums on the production
    # snapshot. The estimates are approximate by design; all the planner
    # needs is the ORDER of magnitude between one artist's albums and all the
    # albums with a given `owned` -- and the second of those the sample gets
    # wrong by 600x, so it is restated (_FLAG_LED_INDEXES, below).
    _ANALYSIS_LIMIT = 1000

    # Indexes whose LEADING column is a flag. A sampled ANALYZE reads each
    # index from its first entry, so on these it sees only the first flag
    # value and records "every value has ~_ANALYSIS_LIMIT rows" -- `owned`
    # looks as selective as `wanted`. On the production snapshot sqlite_stat1
    # said `1274643 1001 2` where the truth is `1274643 637322 2`, and
    # SQLite 3.46 (the image's) then drove the claim SELECT and /wanted
    # through this index: 124 s and 93 s instead of 0.08 s and 0.009 s, the
    # claim holding the write lock throughout. refresh_planner_stats restates
    # their leading-column figure exactly.
    _FLAG_LED_INDEXES = ("idx_albums_owned_release_key",)
    # More distinct values than this and the column is no flag: leave the
    # sample's figure rather than walk it.
    _FLAG_MAX_VALUES = 16

    def _restate_flag_led_index(self, conn: sqlite3.Connection,
                                index: str) -> None:
        """Rewrite `index`'s second sqlite_stat1 field (rows per leading
        value) as ceil(rows / distinct values) -- what an unsampled ANALYZE
        writes -- counting the distinct values with one index seek each.

        ANALYZE counts NULL as one value, so a NULL group counts too. A
        partial index is left alone: its rows are not the table's, and the
        seeks below read the table's values."""
        row = conn.execute(
            "SELECT tbl, stat FROM sqlite_stat1 WHERE idx = ?", (index,)
        ).fetchone()
        info = conn.execute(
            "SELECT name FROM pragma_index_info(?) WHERE seqno = 0", (index,)
        ).fetchone()
        if row is None or info is None or info[0] is None:
            return
        table, fields, column = row[0], row[1].split(), info[0]
        if len(fields) < 2 or int(fields[0]) == 0:
            return
        partial = conn.execute(
            "SELECT partial FROM pragma_index_list(?) WHERE name = ?",
            (table, index)).fetchone()
        if partial is None or partial[0]:
            return
        # Pinned to `index`: its leading column is `column`, so each MIN is
        # one seek whatever the statistics just written say.
        source = f'"{table}" INDEXED BY "{index}"'
        distinct = 0 if conn.execute(
            f'SELECT 1 FROM {source} WHERE "{column}" IS NULL LIMIT 1'
        ).fetchone() is None else 1
        value = conn.execute(f'SELECT MIN("{column}") FROM {source}').fetchone()[0]
        while value is not None:
            distinct += 1
            if distinct > self._FLAG_MAX_VALUES:
                return
            value = conn.execute(
                f'SELECT MIN("{column}") FROM {source} WHERE "{column}" > ?',
                (value,)).fetchone()[0]
        if distinct == 0:
            return
        fields[1] = str(-(-int(fields[0]) // distinct))
        conn.execute("UPDATE sqlite_stat1 SET stat = ? WHERE idx = ?",
                     (" ".join(fields), index))

    def refresh_planner_stats(self, tables: list[str] | None = None) -> None:
        """Gather SQLite query-planner statistics (ANALYZE into sqlite_stat1).

        Without them SQLite cannot tell that `artist_id` is selective and
        `owned` is not, and picks idx_albums_owned_release_key for any
        `artist_id = ? AND owned = ?` query -- scanning every album with that
        owned value. Measured on the production snapshot: 14.3 s for one
        artist's unowned albums, 488 ms for its owned ones; with statistics,
        96 ms and 1.3 ms. (owned_album_titles' `+owned` predates this and
        is the same trap worked around one query at a time.)

        Not once in a migration: a new install migrates an empty database,
        and statistics gathered then describe nothing; the library grows into
        the trap afterwards. Startup gathers them only when there are none
        (ensure_planner_stats); after that, see planner_stats_outgrown.

        The sample is corrected for _FLAG_LED_INDEXES (see there), then
        reloaded: ANALYZE loads what it wrote, not a later edit, and
        `ANALYZE sqlite_schema` is SQLite's documented reload.

        Other connections -- every thread caches one -- never see a new
        sqlite_stat1 by themselves: SQLite loads statistics with the schema,
        and reloads them only when the schema changes. So the refresh makes
        one: an empty table created and dropped, which moves the schema
        cookie, and each connection reloads on its next statement, without
        a lock and without disturbing a cursor it has open.
        (`ANALYZE sqlite_schema` would not do: it takes the write lock, so a
        reader would wait out busy_timeout behind any writer.)

        All or nothing, in one savepoint: the legacy transaction mode opens
        no transaction for ANALYZE, which would commit on its own, and a
        restatement failing after it would leave the sample -- 600x wrong on
        `owned` -- as the statistics. On failure the previous statistics are
        kept, and reloaded, since the failed ANALYZE loaded its own.

        `tables` limits the pass to those tables (refresh_planner_stats_if_
        outgrown passes the ones that grew): analysis_limit bounds only the
        sampling, and ANALYZE still reads every table it counts -- 1.6 GB on
        the production database, minutes on a cold cache, all of it under
        the write lock. The other tables keep their statistics and their
        growth marks; resetting a mark would forget growth since it was set.
        """
        with self._tx() as conn:
            conn.execute("SAVEPOINT planner_stats")
            try:
                conn.execute(f"PRAGMA analysis_limit={self._ANALYSIS_LIMIT}")
                if tables is None:
                    conn.execute("ANALYZE")
                else:
                    for table in tables:
                        conn.execute(f'ANALYZE main."{table}"')
                for index in self._FLAG_LED_INDEXES:
                    if tables is not None:
                        # Restated already, if its table was not analyzed.
                        row = conn.execute(
                            "SELECT tbl_name FROM sqlite_schema"
                            " WHERE type = 'index' AND name = ?",
                            (index,)).fetchone()
                        if row is None or row[0] not in tables:
                            continue
                    self._restate_flag_led_index(conn, index)
                conn.execute("CREATE TABLE _planner_stats_reload (x)")
                conn.execute("DROP TABLE _planner_stats_reload")
            except BaseException:
                conn.execute("ROLLBACK TO planner_stats")
                conn.execute("RELEASE planner_stats")
                conn.execute("ANALYZE sqlite_schema")
                raise
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("RELEASE planner_stats")
            # Still under the write lock: nothing has grown since the ANALYZE.
            if tables is None:
                self._planner_stats_marks = self._planner_stats_marks_of(conn)
            else:
                self._planner_stats_marks.update(
                    self._planner_stats_marks_of(conn, tables))

    def ensure_planner_stats(self) -> list[str]:
        """Startup's statistics: adopt the stored ones when they cover every
        index, gather them (refresh_planner_stats) when they do not. Returns
        what was missing -- ["(never gathered)"] or the uncovered indexes --
        so empty means adopted.

        sqlite_stat1 lives in the database file, so the last process's
        statistics are still in force; gathering them again at every boot
        is what made startup slow. ANALYZE counts every table exactly, even
        under analysis_limit: 1.6 GB of reads on the 3.7 GB production
        database, 177 s with a cold page cache after a restart (0.3 s warm).
        Adopting them costs one rowid seek per table (_planner_stats_marks_of),
        and the planner-stats loop re-gathers when the library outgrows them.

        Gathered still when there are none (a new install, or a process that
        never got as far as refresh_planner_stats), and when an index on a
        non-empty table has no row: one a migration added since. ANALYZE
        writes a row for every index of a table with rows -- `0 0` for an
        empty partial one -- and none for an empty table, which needs none.
        """
        with self._ro() as conn:
            if conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name = 'sqlite_stat1'"
                    ).fetchone() is None:
                missing = ["(never gathered)"]
            else:
                missing = [
                    index for index, table in conn.execute(
                        "SELECT name, tbl_name FROM sqlite_schema"
                        " WHERE type = 'index'"
                        " AND tbl_name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
                        " AND name NOT IN"
                        " (SELECT idx FROM sqlite_stat1 WHERE idx IS NOT NULL)"
                    ).fetchall()
                    if conn.execute(
                        f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()]
            if not missing:
                self._planner_stats_marks = self._planner_stats_marks_of(conn)
                return []
        self.refresh_planner_stats()
        return missing

    # When a table holds this many times the rows its statistics describe,
    # they are gathered again. Measured on the production snapshot under
    # SQLite 3.46: statistics describing a library 2-20x smaller than the
    # real one cost at most 1.3 s (against 0.4 s) on any statement the suite
    # runs (bar queue_tracks' similar-artist form, fragile under any drift);
    # statistics from a near-empty one -- what a restart early in an import
    # leaves until the next restart -- sent 43 statement shapes past seconds,
    # many past 30 s: /wanted, the claim, the artists pages, search.
    _STATS_GROWTH_FACTOR = 2
    # ...and has gained at least this many rows, so a small table's normal
    # churn is no reason to re-gather everything.
    _STATS_GROWTH_MIN_ROWS = 1000

    @staticmethod
    def _planner_stats_marks_of(conn: sqlite3.Connection,
                                tables: list[str] | None = None) -> dict:
        """Per ordinary table (or just `tables`): (max rowid, rows, rows the
        statistics describe) as of now. The first field of a sqlite_stat1 row
        is the rows its index holds: the table's exact count for a full
        index, fewer for a partial one -- hence the largest. An empty table
        has no row."""
        described: dict[str, int] = {}
        for tbl, stat in conn.execute(
                "SELECT tbl, stat FROM sqlite_stat1 WHERE stat <> ''"):
            described[tbl] = max(described.get(tbl, 0), int(stat.split()[0]))
        marks = {}
        for (table,) in conn.execute(
                "SELECT name FROM pragma_table_list"
                " WHERE schema = 'main' AND type = 'table' AND wr = 0"
                " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'").fetchall():
            if tables is not None and table not in tables:
                continue
            top = conn.execute(
                f'SELECT max(rowid) FROM "{table}"').fetchone()[0] or 0
            rows = described.get(table, 0)
            marks[table] = (top, rows, rows)
        return marks

    def planner_stats_outgrown(self, min_rows: int | None = None) -> list[str]:
        """Tables that now hold _STATS_GROWTH_FACTOR times the rows their
        statistics describe (and `min_rows`, by default
        _STATS_GROWTH_MIN_ROWS, more).

        Statistics are gathered at startup and describe the library as it
        was then. A restart early in an import leaves statistics of an
        almost empty library in force while it grows to millions of rows,
        and SQLite 3.46 plans for the small one: one artist in the
        statistics put 25k real artists on the outside of the claim, 4-5 s a
        call holding the write lock.

        Cheap to call every minute: rows now are estimated from the rowid
        high-water mark (one index seek per table), and only a table the
        estimate says has grown is counted exactly. A count that disagrees
        -- rows inserted and deleted again, as claims are -- moves the mark
        up instead, so the same churn is not counted twice.
        """
        if min_rows is None:
            min_rows = self._STATS_GROWTH_MIN_ROWS
        marks = self._planner_stats_marks
        grown = []
        with self._ro() as conn:
            for table, (mark, rows_at_mark, described) in list(marks.items()):
                limit = max(described * self._STATS_GROWTH_FACTOR,
                            described + min_rows)
                try:
                    top = conn.execute(
                        f'SELECT max(rowid) FROM "{table}"').fetchone()[0] or 0
                    if rows_at_mark + max(0, top - mark) < limit:
                        continue
                    rows = conn.execute(
                        f'SELECT count(*) FROM "{table}"').fetchone()[0]
                except sqlite3.OperationalError:
                    continue  # dropped since the refresh
                if rows >= limit:
                    grown.append(table)
                else:
                    marks[table] = (top, rows, described)
        return grown

    def refresh_planner_stats_if_outgrown(self) -> list[str]:
        """refresh_planner_stats of the tables planner_stats_outgrown names,
        or of every table when no refresh has succeeded in this process yet
        (the startup one failed); returns the tables that set it off, or
        ["(never gathered)"]."""
        if not self._planner_stats_marks:
            self.refresh_planner_stats()
            return ["(never gathered)"]
        grown = self.planner_stats_outgrown()
        if grown:
            # Plans weigh tables against each other: albums re-gathered
            # against an artists table still described as 1 row (grown to
            # 120, under the row floor) puts artists on the outside of the
            # queue. The floor decides WHETHER to refresh; once refreshing,
            # every table past the growth factor goes too -- the small ones
            # the floor ignored are the cheap ones to read.
            self.refresh_planner_stats(sorted(
                set(grown) | set(self.planner_stats_outgrown(min_rows=1))))
        return grown

    def _genre_formula_params(self) -> list:
        """Bound params for ``_ARTIST_GENRE_PAIRS_SQL``, in placeholder order:
        min-albums-for-agg, min-share, max-per-artist. Each knob resolves as
        DB override -> environment -> default at query time (cached until a
        settings write), so edits from the UI apply live."""
        cached = self._genre_params_cache
        if cached is not None:
            return list(cached)
        params = [
            settings_catalog.resolve_typed(self, "SEEKR_GENRE_MIN_ALBUMS_FOR_AGG"),
            settings_catalog.resolve_typed(self, "SEEKR_GENRE_MIN_SHARE"),
            settings_catalog.resolve_typed(self, "SEEKR_GENRE_MAX_PER_ARTIST"),
        ]
        self._genre_params_cache = params
        return list(params)

    def _ensure_artist_genres(self) -> None:
        """Rebuild the materialized artist_genres table if a full rebuild is
        pending (first use this process, or the formula knobs changed).

        Every reader of artist_genres calls this first; it's a no-op integer
        compare when the table is current. The per-artist refresh in
        set_album_genres keeps the table correct between rebuilds, so this
        only fires on the rare whole-relation invalidations."""
        gen = self._artist_genres_gen
        if self._artist_genres_built == gen:
            return
        with self._tx() as conn:
            # Re-read under the write lock: another thread may have rebuilt
            # while we waited on it.
            gen = self._artist_genres_gen
            if self._artist_genres_built == gen:
                return
            conn.execute("DELETE FROM artist_genres")
            conn.execute(
                f"""
                INSERT INTO artist_genres (artist_id, genre_id)
                SELECT artist_id, genre_id FROM ({_ARTIST_GENRE_PAIRS_SQL})
                """,
                self._genre_formula_params(),
            )
        self._artist_genres_built = gen

    def warm_caches(self) -> None:
        """Pre-pay the lazy first-read work so no user request has to: the
        artist_genres rebuild (pending at every startup by design — the
        generation counter starts stale, see :meth:`_ensure_artist_genres`)
        plus the genre-list and stats caches the library page renders.
        Run from a background thread at startup. Racing real requests is
        fine — the rebuild serialises on the write lock and the caches are
        atomic attribute swaps — so a request that lands first simply does
        the work itself, exactly as before."""
        self._ensure_artist_genres()
        self.get_all_genres()
        self.collection_stats()

    def ping(self) -> None:
        """Cheap reachability probe for health checks. Raises on failure."""
        with self._ro() as conn:
            conn.execute("SELECT 1").fetchone()

    def close(self) -> None:
        """Close the calling thread's cached connection if one is open.

        Safe to call repeatedly. Dead threads' connections are swept here
        too, so a caller that closes its own is left holding nothing but the
        connections of threads still running. Live threads keep theirs.
        (This docstring used to say the others were "released when those
        threads exit" — they are not, which is what _sweep_dead exists to
        fix.) Mainly useful for tests that need to delete the underlying DB
        file — on Windows the file can't be removed while a handle is open.
        """
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            conn.close()
            self._tls.conn = None
            with self._conns_lock:
                self._conns = [
                    entry for entry in self._conns if entry[1] is not conn
                ]
        self._sweep_dead()

    # ------------------------------------------------------------------
    # Artists
    # ------------------------------------------------------------------

    def add_artist(
        self,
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
        origins: Optional[dict] = None,
    ) -> tuple[int, bool]:
        """Insert an artist anchored on one of the three sources.

        Returns ``(local_id, created)``. ``created`` is True when a new
        row was inserted, False when an existing row was returned
        instead — either because the exact (source, source_artist_id)
        was already present, or because a concurrent insert won a
        cross-ref race. Callers use ``created`` to decide whether an
        initial sync is needed: re-running it for an already-known
        artist is wasted work.

        `source_artist_id` is TEXT so it can hold both UUIDs (MB) and
        integer IDs (Discogs, Deezer) in the same column.

        `origins` maps a cross-ref column to where its value came from (see
        artistresolve.ORIGINS). An origin for a column being inserted as NULL
        is dropped rather than written, so a caller can pass one dict without
        first working out which ids it actually has.
        """
        if monitor_mode not in VALID_MONITOR_MODES:
            raise ValueError(f"invalid monitor_mode: {monitor_mode}")
        if source not in VALID_SOURCES:
            raise ValueError(f"invalid source: {source}")
        if not source_artist_id:
            raise ValueError("source_artist_id is required")
        origin_cols = self._origin_columns(
            origins, {"mb_id": mb_id, "discogs_id": discogs_id,
                      "deezer_id": deezer_id},
        )

        with self._tx() as conn:
            # Idempotency: if a row with this (source, source_artist_id)
            # already exists, return its id and skip the insert. The DB
            # also enforces this via UNIQUE constraint; doing it
            # explicitly here lets us return the id either way.
            existing = conn.execute(
                """
                SELECT id FROM artists
                WHERE source = ? AND source_artist_id = ?
                """,
                (source, source_artist_id),
            ).fetchone()
            if existing:
                return existing["id"], False

            try:
                # Origin columns are appended rather than named inline so the
                # fixed column list stays readable; _origin_columns has already
                # proved every key is one of _ARTIST_CROSS_REFS, which is what
                # makes interpolating them here safe.
                extra = "".join(f", {c}" for c in origin_cols)
                extra_ph = ", ?" * len(origin_cols)
                cur = conn.execute(
                    f"""
                    INSERT INTO artists
                        (source, source_artist_id, name, normalized_name,
                         profile, thumb, discogs_id, mb_id, deezer_id,
                         monitor_mode, added_at{extra})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{extra_ph})
                    """,
                    (source, source_artist_id, name,
                     _normalize_search(name) or "", profile, thumb,
                     discogs_id, mb_id, deezer_id,
                     monitor_mode, _now(), *origin_cols.values()),
                )
                return cur.lastrowid, True
            except sqlite3.IntegrityError:
                # A concurrent insert (necessarily from another process —
                # this process's writers serialize on _write_lock) landed
                # first. Find the row that conflicted and return its id —
                # the caller's intent ("ensure this artist is monitored")
                # is satisfied either way.
                existing_id = self._find_conflicting_artist(
                    conn,
                    source=source,
                    source_artist_id=source_artist_id,
                    discogs_id=discogs_id,
                    mb_id=mb_id,
                    deezer_id=deezer_id,
                )
                if existing_id is not None:
                    return existing_id, False
                # No matching row — something else violated a constraint
                # and we shouldn't swallow it.
                raise

    def add_local_artist(self, name: str) -> tuple[int, bool]:
        """Ensure the local placeholder row for `name`. Returns (id, created).

        The anchor is the folded name, so "V.A." and "VA" are one row and a
        re-scan is idempotent. Nothing external is contacted or stored: no
        cross-ref ids, monitor_mode 'none' (so no album under it is ever
        monitored, hence never wanted), and synced_at NULL forever.

        This does NOT check the blocklist. The doors do — see
        ``main.add_local_artist_endpoint`` — because the importers' pre-pool
        gate reads the list once for a whole operation, and re-reading it here
        per row is the very thing that gate exists to avoid.
        """
        folded = _normalize_search(name) or ""
        if not folded:
            raise ValueError("a local artist needs a name that folds to text")
        return self.add_artist(
            source=LOCAL_SOURCE, source_artist_id=folded,
            name=name.strip(), monitor_mode="none",
        )

    def upsert_local_albums(
        self, artist_id: int, albums: list[dict],
    ) -> list[dict]:
        """Create/refresh filesystem-derived albums under a local artist.

        Deliberately NOT :meth:`upsert_albums`: that one exists to merge a
        catalogue's claims across sources and writes album_provenance for the
        ids it carries. These rows carry no ids at all — they are "this folder
        is on disk" — so they get their own narrow statement and touch no
        provenance, no aliases and no cross-refs.

        owned=1 (there are files), monitored=0 and wanted=0 (there is nothing
        to fetch). Returns ``[{id, title, created}]`` in input order.
        """
        now = _now()
        out: list[dict] = []
        with self._tx() as conn:
            for rec in albums:
                title = (rec.get("title") or "").strip()
                if not title:
                    continue
                normalized = album_key(title)
                release_type = rec.get("release_type") or "Album"
                if release_type not in VALID_RELEASE_TYPES:
                    release_type = "Album"
                year = rec.get("year")
                try:
                    year = int(year) if year is not None else None
                except (TypeError, ValueError):
                    year = None
                existing = conn.execute(
                    "SELECT id FROM albums WHERE artist_id = ?"
                    " AND normalized_title = ?",
                    (artist_id, normalized),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE albums SET title = ?, year = COALESCE(?, year),"
                        " release_type = ?, owned = 1,"
                        " path = COALESCE(?, path), updated_at = ?"
                        " WHERE id = ?",
                        (title, year, release_type, rec.get("path"), now,
                         existing["id"]),
                    )
                    out.append({"id": existing["id"], "title": title,
                                "created": False})
                    continue
                cur = conn.execute(
                    """
                    INSERT INTO albums (
                        artist_id, title, normalized_title, year,
                        release_type, source, source_priority,
                        owned, monitored, monitor_override, wanted,
                        path, added_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 0, 0, ?, ?, ?)
                    """,
                    (artist_id, title, normalized, year, release_type,
                     LOCAL_SOURCE, LOCAL_SOURCE_PRIORITY, rec.get("path"),
                     now, now),
                )
                out.append({"id": cur.lastrowid, "title": title,
                            "created": True})
        return out

    @staticmethod
    def _find_conflicting_artist(
        conn: sqlite3.Connection,
        *,
        source: str,
        source_artist_id: str,
        discogs_id: Optional[int],
        mb_id: Optional[str],
        deezer_id: Optional[int],
    ) -> Optional[int]:
        """Locate the row a failed artist INSERT collided with.

        Two constraints can fire: UNIQUE(source, source_artist_id) — the
        exact re-add race — and the unique partial indexes on the cross-ref
        columns. The exact pair is checked first because it identifies the
        conflicting row unambiguously; the cross-ref probe can in principle
        match several rows when conflicting IDs are supplied, in which case
        the lowest (oldest) id wins for determinism.
        """
        row = conn.execute(
            """
            SELECT id FROM artists
            WHERE source = ? AND source_artist_id = ?
            """,
            (source, source_artist_id),
        ).fetchone()
        if row:
            return row["id"]

        row = conn.execute(
            """
            SELECT id FROM artists
            WHERE (? IS NOT NULL AND discogs_id = ?)
               OR (? IS NOT NULL AND mb_id = ?)
               OR (? IS NOT NULL AND deezer_id = ?)
            ORDER BY id
            LIMIT 1
            """,
            (discogs_id, discogs_id,
             mb_id, mb_id,
             deezer_id, deezer_id),
        ).fetchone()
        return row["id"] if row else None

    def get_artist(self, artist_id: int) -> Optional[dict]:
        """The full artist row plus a derived ``blocked`` flag (m032/m033).

        Every consumer that decides whether to offer a sync, a want or a
        discography reads it, so it travels with the row rather than being
        re-derived by each caller."""
        with self._ro() as conn:
            row = conn.execute(
                f"SELECT ar.*, {_blocked_predicate('ar')} AS blocked"
                f"  FROM artists ar WHERE ar.id = ?",
                (artist_id,),
            ).fetchone()
            if not row:
                return None
            out = dict(row)
            out["blocked"] = bool(out["blocked"])
            return out

    def is_artist_blocked(self, artist_id: int) -> bool:
        """Whether this artist is on the blocklist right now.

        The write-side gate for anything that would resolve, sync, fetch or
        want on an artist's behalf. Reads are filtered in SQL instead (see
        :func:`_blocked_predicate`); this is for the call sites that hold an
        id and are about to spend a source request on it.
        """
        with self._ro() as conn:
            row = conn.execute(
                f"SELECT {_blocked_predicate('ar')} AS blocked"
                f"  FROM artists ar WHERE ar.id = ?",
                (int(artist_id),),
            ).fetchone()
        return bool(row["blocked"]) if row else False

    def get_artist_art(self, artist_id: int) -> Optional[dict]:
        """Just the image URLs the art endpoint needs ({image, thumb}), or
        None when the artist doesn't exist. Avoids dragging ``profile`` (the
        multi-KB bio) through SQLite on every hero-image request — the
        narrow select is also covered outright by the artist's PK."""
        with self._ro() as conn:
            row = conn.execute(
                "SELECT image, thumb FROM artists WHERE id = ?",
                (artist_id,),
            ).fetchone()
            return dict(row) if row else None

    def _artist_filter(
        self,
        q: Optional[str],
        genre_ids: Optional[list[int]],
        letter: Optional[str],
    ) -> tuple[list[str], list]:
        """Build the shared WHERE clause + params for the artist list and its
        COUNT. Filters compose with AND:

          - ``q``: accent-insensitive substring match on ``name``. The query
            is folded through :func:`matching.normalize_title` (NFKD accent
            stripping, ligature folding, case folding) and matched against
            the persisted ``normalized_name`` column (same folding, written
            at insert / backfilled by m011) so "Sinead" matches "Sinéad" and
            "Trentemoller" matches "Trentemøller". A query that folds to
            nothing (e.g. punctuation only) drops the filter.
          - ``letter``: first-letter bucket for the A–Z jump rail. Matches
            the base-letter prefix of ``normalized_name`` ("Ágætis"->A,
            "Björk"->B); '#' buckets everything whose folded form does *not*
            start with a Latin letter (digits, symbols, non-Latin scripts).
          - ``genre_ids``: keep only artists for whom ANY of these genres is an
            aggregated genre (OR within the set) — i.e. it clears the share rule
            in ``_ARTIST_GENRE_PAIRS_SQL``, the same predicate that decides the
            displayed tags. Empty/None: no filter. Reads the materialized
            artist_genres table; callers that pass genre_ids must call
            :meth:`_ensure_artist_genres` before executing the query.
        """
        where: list[str] = []
        params: list = []

        if q:
            # normalize_title strips every LIKE metacharacter ('%', '_', '\')
            # as punctuation, so the folded needle is already a safe literal
            # substring — no ESCAPE handling needed.
            needle = _normalize_search(q)
            if needle:
                where.append("normalized_name LIKE ?")
                params.append(f"%{needle}%")

        if letter:
            # normalized_name is stored lowercase, so '#' tests against
            # [a-z] and the letter branch compares the lowercase letter.
            # The column's NOCASE collation lets the prefix LIKE use
            # idx_artists_normalized_name.
            if letter == "#":
                where.append("normalized_name NOT GLOB '[a-z]*'")
            else:
                where.append("normalized_name LIKE ?")
                params.append(f"{letter[:1].lower()}%")

        if genre_ids:
            placeholders = ",".join("?" * len(genre_ids))
            where.append(
                f"""
                id IN (
                    SELECT artist_id FROM artist_genres
                    WHERE genre_id IN ({placeholders})
                )
                """
            )
            params.extend(genre_ids)

        return where, params

    def count_artists(
        self,
        q: Optional[str] = None,
        genre_ids: Optional[list[int]] = None,
        letter: Optional[str] = None,
    ) -> int:
        """Total artists matching the same filters as :meth:`get_artists` —
        the page header's running tally, computed without paging the rows."""
        if genre_ids and len(genre_ids) == 1 and not q and not letter:
            # A single genre with no other filters — what the genres page's
            # chips produce. get_all_genres() already counts qualifying
            # artists per genre from the same artist_genres rows this would
            # COUNT, and it's cached; reuse it. A genre missing from that
            # list qualifies for no artist, so its tally is zero. (Multiple
            # genres can't reuse the counts — artists overlap across them.)
            for g in self.get_all_genres():
                if g["id"] == genre_ids[0]:
                    return g["artist_count"]
            return 0
        if genre_ids:
            self._ensure_artist_genres()
        where, params = self._artist_filter(q, genre_ids, letter)
        sql = "SELECT COUNT(*) AS n FROM artists"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._ro() as conn:
            return conn.execute(sql, params).fetchone()["n"]

    @staticmethod
    def _fts_query(query: str) -> str:
        """Turn free user input into a safe FTS5 MATCH expression.

        FTS5's query language treats `"`, `(`, `*`, `^`, `-`, `AND`, `OR` and
        `NEAR` as syntax, so raw user text raises OperationalError on a stray
        quote or on someone searching for the word "and". Every token is
        therefore double-quoted — a quoted token is a literal phrase, and an
        embedded `"` is escaped by doubling it — and the last token gets a
        trailing `*` so the search behaves like a prefix match as you type.

        A query that is only punctuation folds to nothing and returns "",
        which the caller reads as "no searchable terms".
        """
        tokens = [t for t in (query or "").replace('"', '""').split() if t]
        if not tokens:
            return ""
        quoted = [f'"{t}"' for t in tokens]
        # A trailing '*' on a quoted phrase is FTS5's prefix operator; it is
        # only valid outside the quotes.
        quoted[-1] = quoted[-1] + "*"
        return " ".join(quoted)

    def search_catalogue(self, query: str, *, limit: int = 10,
                         owned_only: bool = False) -> dict:
        """Artists and albums matching `query`, for the topbar search.

        Two different mechanisms on purpose. Artists reuse the same
        accent-folded substring match the library filter uses
        (:func:`_normalize_search` against ``normalized_name``) — 15k rows
        scan fine, and the topbar must not be stricter than the filter it
        supersedes. Albums go through the m021 FTS5 index, because a
        substring scan of 1.27M rows is a full table scan.

        Returns ``{"artists": [...], "albums": [...]}``; album rows carry
        their artist so a title alone is never ambiguous.

        ``owned_only`` restricts the albums to owned ones inside the FTS
        candidate slice, not after it, so the panel still fills. It is the downloader
        role's scope: that role sees owned albums only, everywhere.
        """
        term = (query or "").strip()
        if not term:
            return {"artists": [], "albums": []}
        match = self._fts_query(term)
        needle = _normalize_search(term)
        if not match and not needle:
            return {"artists": [], "albums": []}
        with self._ro() as conn:
            artists = []
            if needle:
                # Prefix bucket first: `normalized_name LIKE 'x%'` is sargable,
                # so this is an index range scan over
                # idx_artists_normalized_name and the shortest-name sort only
                # orders that small range. It is also the better-ranked half —
                # "radio" should reach Radiohead before The Radio Dept.
                artists = conn.execute(
                    """
                    SELECT id, name FROM artists
                     WHERE normalized_name LIKE ?
                     ORDER BY length(name), name COLLATE NOCASE
                     LIMIT ?
                    """,
                    (f"{needle}%", limit),
                ).fetchall()
                # Then fill from mid-name matches. A leading wildcard is not
                # sargable, but ordering by the indexed column lets SQLite walk
                # the index and stop at LIMIT instead of sorting every match —
                # the sort was measured at 71 ms over 18k artists for a common
                # substring, which alone nearly spent the whole latency budget.
                if len(artists) < limit:
                    artists = list(artists) + conn.execute(
                        """
                        SELECT id, name FROM artists
                         WHERE normalized_name LIKE ?
                           AND normalized_name NOT LIKE ?
                         ORDER BY normalized_name
                         LIMIT ?
                        """,
                        (f"%{needle}%", f"{needle}%", limit - len(artists)),
                    ).fetchall()
            albums = []
            if match:
                # Ordered owned, then wanted, then bm25. The candidate cap below
                # means a broad term's 8 shown rows come from an arbitrary slice
                # of its matches; ranking the albums you already have (or have
                # asked for) first makes that slice useful rather than arbitrary,
                # and in a personal library it is the likelier target. It costs
                # nothing: both columns are already joined, and the sort runs
                # over the capped candidate set, not over every match.
                #
                # Bounded candidate set. `ORDER BY bm25(...)` has to score every
                # match before LIMIT can apply, so on a common token like "the"
                # — a prefix term matching a large share of 1.41M albums — it
                # cost 561 ms against 33 ms for the same query without the
                # ORDER BY. Taking a capped slice first (no ORDER BY, so FTS5
                # stops early) and ranking only those bounds the work for any
                # term. The trade is real: this ranks the best of the first
                # _SEARCH_CANDIDATES matches by rowid, not the best overall.
                #
                # `owned_only` filters INSIDE the candidate slice. Filtering
                # after it would leave a downloader with no albums whenever a
                # broad term's first _SEARCH_CANDIDATES matches are all
                # unowned. The `NOT ? OR` form keeps the IN list a per-row
                # probe of a materialized set; a bare `rowid IN (...)` makes
                # the planner drive FTS5 from the owned ids, measured at
                # seconds on a broad term.
                albums = conn.execute(
                    """
                    WITH candidates AS (
                        SELECT rowid AS album_id,
                               bm25(album_search) AS score
                          FROM album_search
                         WHERE album_search MATCH ?
                           AND (NOT ? OR rowid IN (
                                   SELECT id FROM albums WHERE owned = 1))
                         LIMIT ?
                    )
                    SELECT a.id        AS id,
                           a.title     AS title,
                           a.year      AS year,
                           a.owned     AS owned,
                           a.wanted    AS wanted,
                           a.artist_id AS artist_id,
                           ar.name     AS artist_name
                      FROM candidates c
                      JOIN albums  a  ON a.id  = c.album_id
                      JOIN artists ar ON ar.id = a.artist_id
                     ORDER BY a.owned DESC, a.wanted DESC, c.score, a.year
                     LIMIT ?
                    """,
                    (match, int(owned_only), _SEARCH_CANDIDATES, limit),
                ).fetchall()
        return {"artists": list(artists), "albums": list(albums)}

    def get_artists(
        self,
        q: Optional[str] = None,
        genre_ids: Optional[list[int]] = None,
        letter: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        with_genres: bool = True,
        slim: bool = False,
        cross_ref: bool = False,
        columns: Optional[tuple[str, ...]] = None,
        exclude_blocked: bool = False,
        with_blocked: bool = False,
    ) -> list[dict]:
        """Return artists (filtered, name-sorted) each with a ``genres`` list
        attached (distinct genres across the artist's albums; empty for artists
        with no genre-tagged — in practice, no owned — albums).

        See :meth:`_artist_filter` for the filter semantics. ``limit``/``offset``
        page the result for the library view; ``limit=None`` returns every match
        (the callers that walk the whole collection rely on this).

        ``with_genres=False`` skips the genre hydration entirely — no
        ``genres`` key on the rows. Callers that only need the artist rows
        (the bulk sync walks all of them) use this to avoid both the
        aggregation query and its one-placeholder-per-artist IN list, which
        can exceed SQLite's bound-variable limit on older builds.

        ``slim=True`` selects only ``id`` and ``name`` — all the library
        index renders — instead of every column. The full row drags
        ``profile`` (multi-KB bios once the meta fetch has run) through
        SQLite for each of the page's rows just to be discarded; the slim
        select is also covered outright by ``idx_artists_name``.

        ``cross_ref=True`` selects the identity + cross-reference columns
        (``id, name, discogs_id, mb_id, deezer_id``) and nothing else — the
        shape the scan/import CLIs need to build their dedup lookup tables.
        Like ``slim`` it skips ``profile``; pair it with ``with_genres=False``
        so the whole-library fetch the importers do carries no bios and runs
        no genre hydration (nor its one-placeholder-per-artist IN list).
        ``cross_ref`` takes precedence over ``slim`` if both are set.

        ``columns`` selects an explicit column list (validated against
        ``_ARTIST_COLUMNS``) for callers that need a specific slim shape the
        flags above don't cover — e.g. the full-library sync walk, which wants
        only ``id, name, synced_at`` and must not drag every ``profile`` bio
        into the worker dispatch list. It takes precedence over both flags;
        pair it with ``with_genres=False``.

        ``exclude_blocked=True`` drops artists on the operator's blocklist.
        The full-library sync walk and the similar-artist backfill pass it: a
        blocked artist must never cost a source request. The UI's library
        index does NOT pass it — a blocked artist with albums is still part of
        the collection and must stay reachable.

        ``with_blocked=True`` adds an integer ``blocked`` column so a listing
        can badge the row. A separate flag rather than a column name because
        it has to compose with ``slim``/``cross_ref``/``columns``.
        """
        if genre_ids or with_genres:
            self._ensure_artist_genres()
        where, params = self._artist_filter(q, genre_ids, letter)

        if columns is not None:
            bad = [c for c in columns if c not in _ARTIST_COLUMNS]
            if bad:
                raise ValueError(f"unknown artist column(s): {bad}")
            cols = ", ".join(columns)
        elif cross_ref:
            cols = "id, name, discogs_id, mb_id, deezer_id"
        elif slim:
            cols = "id, name"
        else:
            cols = "*"
        if with_blocked:
            cols += f", {_blocked_predicate('artists')} AS blocked"
        if exclude_blocked:
            where.append(f"NOT {_blocked_predicate('artists')}")
        sql = f"SELECT {cols} FROM artists"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # Sorted on the folded name so the order agrees with the A-Z
        # rail, which filters the same column; m035's index covers
        # exactly this. See migrations.ARTIST_ORDER_BY.
        sql += f" ORDER BY {migrations.ARTIST_ORDER_BY}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        with self._ro() as conn:
            rows = conn.execute(sql, params).fetchall()
            artists = [dict(r) for r in rows]
            if with_genres:
                self._attach_genres(conn, artists)
            return artists

    def _attach_genres(self, conn: sqlite3.Connection, artists: list[dict]) -> None:
        """Populate each artist dict's ``genres`` key with its aggregated
        genres ([{id, name}], name-sorted) in a single grouped query. Reads
        the materialized artist_genres table — the share rule, not the raw
        album union; the caller has already run _ensure_artist_genres."""
        for a in artists:
            a["genres"] = []
        if not artists:
            return
        by_id = {a["id"]: a for a in artists}
        ids = list(by_id)
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"""
            SELECT ag.artist_id AS artist_id, g.id AS id, g.name AS name
            FROM artist_genres ag
            JOIN genres g ON g.id = ag.genre_id
            WHERE ag.artist_id IN ({placeholders})
            ORDER BY g.name COLLATE NOCASE
            """,
            ids,
        ).fetchall()
        for r in rows:
            by_id[r["artist_id"]]["genres"].append({"id": r["id"], "name": r["name"]})

    def attach_release_counts(self, artists: list[dict]) -> None:
        """Populate each artist dict's ``release_count`` / ``owned_count`` in a
        single grouped query (mirrors :meth:`_attach_genres`). Backs the
        library index's compact per-artist tally; hits
        ``idx_albums_artist_owned_monitored``. Bounded to one page of artists,
        so the IN list stays well under SQLite's bound-variable limit."""
        for a in artists:
            a["release_count"] = 0
            a["owned_count"] = 0
        if not artists:
            return
        by_id = {a["id"]: a for a in artists}
        ids = list(by_id)
        placeholders = ",".join("?" * len(ids))
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT artist_id AS artist_id,
                       COUNT(*)  AS releases,
                       SUM(owned) AS owned
                FROM albums
                WHERE artist_id IN ({placeholders})
                GROUP BY artist_id
                """,
                ids,
            ).fetchall()
        for r in rows:
            a = by_id[r["artist_id"]]
            a["release_count"] = r["releases"]
            a["owned_count"] = r["owned"] or 0

    def empty_artists(self) -> dict:
        """Artists carrying no useful albums, split into four buckets:

        - resyncable: zero albums, at least one source cross-ref id
          (discogs_id / mb_id / deezer_id), and never successfully synced
          (synced_at IS NULL) — a re-sync can still pull a discography.
        - dead: zero albums, has a cross-ref id, but a sync already completed
          (synced_at IS NOT NULL) and the source returned nothing — usually a
          wrong or empty artist link. Re-syncing can't help; delete only.
        - phantom: zero albums and no source id at all — re-sync can't help,
          only deletion.
        - shells: has releases but the collection owns none (owned_count == 0).

        Read-only; a full grouped scan of albums, run on demand from the
        admin maintenance page.
        """
        sql = f"""
            SELECT ar.id, ar.name, ar.discogs_id, ar.mb_id, ar.deezer_id,
                   ar.synced_at,
                   COUNT(al.id)               AS release_count,
                   COALESCE(SUM(al.owned), 0) AS owned_count
            FROM artists ar
            LEFT JOIN albums al ON al.artist_id = ar.id
            -- Blocked artists are not maintenance work. The sweep's remedy is
            -- a re-sync, which is exactly what a block forbids, and a local
            -- placeholder legitimately holds zero albums until a scan fills
            -- it -- so offering either here would only invite the operator to
            -- delete a row they deliberately kept.
            WHERE NOT {_blocked_predicate('ar')}
            GROUP BY ar.id
            HAVING release_count = 0 OR owned_count = 0
            -- ar.id as the tiebreaker, not a second ar.name: two artists
            -- sharing a name (which m033 placeholders and an unresolved
            -- duplicate both produce) tied under the first key and then
            -- tied again under the same column, leaving their order up to
            -- the query plan. The buckets below are rendered as checkbox
            -- lists the operator ticks, so a pair that swaps places between
            -- two renders is a pair they can select the wrong one of.
            ORDER BY ar.name COLLATE NOCASE, ar.id
        """
        out = {"resyncable": [], "dead": [], "phantom": [], "shells": []}
        with self._ro() as conn:
            for r in conn.execute(sql).fetchall():
                row = dict(r)
                if row["release_count"] == 0:
                    has_xref = any(
                        row.get(k) for k in ("discogs_id", "mb_id", "deezer_id")
                    )
                    if not has_xref:
                        out["phantom"].append(row)
                    elif row["synced_at"]:
                        out["dead"].append(row)
                    else:
                        out["resyncable"].append(row)
                else:
                    out["shells"].append(row)
        return out

    # ------------------------------------------------------------------
    # Thinly-owned artists — the Fill discographies page
    #
    # Sibling of empty_artists() above: the same grouped scan of albums,
    # with the HAVING moved one notch up. empty_artists owns owned_count
    # == 0; this owns 1..max_owned. The two must stay disjoint or the same
    # artist is offered by both pages with different remedies.
    # ------------------------------------------------------------------

    @staticmethod
    def _thin_artists_sql(
        max_owned: int, genre_id: Optional[int], exclude_wanted: bool,
        *, with_total: bool = False,
    ) -> tuple[str, list]:
        """The grouped SELECT behind both thin_artists entry points.

        `with_total` adds a COUNT(*) OVER () window column, which is how
        the preview gets the whole match count and its capped sample from
        ONE scan. The count used to be a second query over the same
        predicates; sharing the builder kept the two honest, but the window
        makes their agreement structural instead — the number the operator
        is shown and the set the sweep acts on are now literally the same
        result, and a drift between them is a lie about what is about to
        happen.

        Returns (sql, params). The caller appends ORDER BY / LIMIT.
        """
        # INNER join, unlike empty_artists': an artist with no album rows can
        # never satisfy owned_count >= 1, so there is nothing to preserve.
        where = [f"NOT {_blocked_predicate('ar')}"]
        params: list = []
        if genre_id is not None:
            # Callers MUST have run _ensure_artist_genres() first; see
            # thin_artists below.
            where.append(
                "ar.id IN (SELECT artist_id FROM artist_genres"
                "          WHERE genre_id = ?)"
            )
            params.append(genre_id)

        having = [
            "owned_count BETWEEN 1 AND ?",
            # What makes an artist actionable: at least one row the sweep can
            # actually flip. set_wanted_for_artist only touches
            # monitored = 1 AND owned = 0, so this predicate is that UPDATE's
            # WHERE clause counted ahead of time. It also does the excluding
            # the page needs, without special-casing any of it: local
            # placeholders (m033) whose albums are all owned, artists whose
            # sync never returned a discography, and artists the operator
            # pinned to monitor_mode='none' all land on zero here.
            "wantable_count > 0",
        ]
        having_params: list = [max_owned]
        if exclude_wanted:
            # A filter, not stored state: this page is deliberately
            # stateless, and this is what stops a repeat random batch
            # re-offering artists whose last sweep has not downloaded yet.
            having.append("wanted_count = 0")

        # Evaluated after GROUP BY/HAVING and before LIMIT, so it counts
        # every artist that QUALIFIES, not the page being returned. Empty
        # string when unwanted, so the sweep's call plans identically.
        total_col = ", COUNT(*) OVER () AS _total" if with_total else ""
        sql = f"""
            SELECT ar.id, ar.name,
                   COUNT(al.id) AS release_count,
                   COALESCE(SUM(al.owned), 0) AS owned_count,
                   SUM(CASE WHEN al.owned = 0 AND al.monitored = 1
                            THEN 1 ELSE 0 END) AS wantable_count,
                   -- The full queue predicate, not a bare SUM(al.wanted).
                   -- set_owned PRESERVES `wanted` across owning (so
                   -- un-owning restores the intent), which leaves flags on
                   -- owned rows that queue nothing -- and every other
                   -- wanted query in this file reads
                   -- `wanted = 1 AND monitored = 1 AND owned = 0` for
                   -- exactly that reason. Counting the raw flag made
                   -- exclude_wanted hide artists whose queue is empty,
                   -- which is precisely the artist this page is for.
                   SUM(CASE WHEN al.wanted = 1 AND al.owned = 0
                                 AND al.monitored = 1
                            THEN 1 ELSE 0 END) AS wanted_count
                   {total_col}
            FROM artists ar
            JOIN albums al ON al.artist_id = ar.id
            WHERE {' AND '.join(where)}
            GROUP BY ar.id
            HAVING {' AND '.join(having)}
        """
        return sql, params + having_params

    def thin_artists(
        self,
        *,
        max_owned: int = 1,
        genre_id: Optional[int] = None,
        exclude_wanted: bool = False,
        limit: Optional[int] = None,
        shuffle: bool = False,
    ) -> list[dict]:
        """Artists the collection barely owns but could own more of.

        `max_owned` is the inclusive ceiling on owned releases (1 by
        default — the artists represented by a single album).
        `genre_id` narrows to one aggregated artist genre, `exclude_wanted`
        drops artists already carrying a wanted album, and
        `shuffle` + `limit` draw a random batch.

        The LIMIT is applied after the HAVING, so a random batch is a sample
        of the artists that qualify — not a random slice of the catalogue
        that is then filtered down to a handful.

        Read-only; a full grouped scan of albums, run on demand.
        """
        rows, _total = self._thin_artists_query(
            max_owned=max_owned, genre_id=genre_id,
            exclude_wanted=exclude_wanted, limit=limit, shuffle=shuffle,
            with_total=False,
        )
        return rows

    def thin_artists_with_total(
        self,
        *,
        max_owned: int = 1,
        genre_id: Optional[int] = None,
        exclude_wanted: bool = False,
        limit: Optional[int] = None,
        shuffle: bool = False,
    ) -> tuple[list[dict], int]:
        """`(rows, total)` for one filter set, in a SINGLE scan.

        The preview needs both: the whole match count, and a capped sample
        to show. Asking twice meant two full grouped scans of `albums` per
        render, and left the number shown free to drift from the list under
        it if the two predicates were ever edited apart.

        COUNT(*) OVER () is evaluated after GROUP BY/HAVING and before
        LIMIT, so `total` counts every artist that qualifies, not the page
        returned. Agreement is therefore structural rather than a
        convention two separate methods have to keep.
        """
        return self._thin_artists_query(
            max_owned=max_owned, genre_id=genre_id,
            exclude_wanted=exclude_wanted, limit=limit, shuffle=shuffle,
            with_total=True,
        )

    def _thin_artists_query(
        self, *, max_owned: int, genre_id: Optional[int],
        exclude_wanted: bool, limit: Optional[int], shuffle: bool,
        with_total: bool,
    ) -> tuple[list[dict], int]:
        """Build and run the statement behind both public entry points, so
        the ordering, the limit and the genre rebuild cannot differ between
        them. Returns (rows, total); `total` is len(rows) when the caller
        did not ask for the window count.
        """
        if genre_id is not None:
            # Mandatory, and its failure is silent: artist_genres is
            # materialized and starts stale in every process, so a reader
            # that skips this gets an empty result set rather than an error
            # and the filter looks like it simply matched nothing.
            self._ensure_artist_genres()
        sql, params = self._thin_artists_sql(
            max_owned, genre_id, exclude_wanted, with_total=with_total)
        sql += (" ORDER BY RANDOM()" if shuffle
                else " ORDER BY ar.name COLLATE NOCASE, ar.id")
        if limit is not None:
            sql += " LIMIT ?"
            params = params + [limit]
        with self._ro() as conn:
            raw = [dict(r) for r in conn.execute(sql, params).fetchall()]
        if not with_total:
            return raw, len(raw)
        # Lift the window column off the rows: `total` describes the query,
        # not an artist, and leaving it on each row invites a template to
        # render it per line. An empty result carries no row to read it
        # from, and 0 is the honest answer there.
        total = raw[0]["_total"] if raw else 0
        for row in raw:
            del row["_total"]
        return raw, int(total)

    def artists_by_normalized_name(self, normalized_name: str) -> list[dict]:
        """Rows already holding this folded name, for an importer's ambiguity
        report — "you already have two of these" is what turns a refusal into
        something an operator can act on.

        Names its columns and **must never select `profile`** (~31 MiB of bio
        text across the table).

        All three cross-refs come back, not just `mb_id`: the collection scan
        uses this to decide WHICH of several identically-named rows a folder
        means, by intersecting the rows against the artist ids in the folder's
        own files, and a beets tag is as often a numeric Discogs/Deezer id as
        an MBID. Fetching them here keeps that narrowing to one query.
        `monitor_mode` is for the scan's twin-merge pass, which refuses a
        merge that would widen the survivor's monitoring.
        """
        if not (normalized_name or "").strip():
            return []
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, name, source, source_artist_id, mb_id,"
                "       discogs_id, deezer_id, monitor_mode"
                "  FROM artists WHERE normalized_name = ? ORDER BY id",
                (normalized_name,),
            )]

    def count_dead_at_source(self) -> int:
        """How many monitored artists completed a sync and still have no
        releases — the "dead at source" condition the Empty Artists page
        explains in full.

        Deliberately NOT empty_artists(): that query LEFT JOINs and GROUP BYs
        the entire albums table, which is right for an on-demand maintenance
        page and far too expensive for the library status strip, which runs on
        every page view. NOT EXISTS probes the albums(artist_id) index once per
        artist (~15k probes) and never touches the other 1.27M rows.

        Must stay in agreement with empty_artists()'s `dead` bucket: same three
        conditions, derived the cheap way.

        **The WHERE clause below must keep matching m022's partial index
        `idx_artists_dead_probe` verbatim in meaning.** SQLite only uses a
        partial index when the statement's WHERE implies the index's WHERE, and
        without it this is a full scan of `artists` — a table carrying ~31 MiB
        of `profile` bio text, so the scan pages all of it in. Measured on the
        real catalogue (1.41M albums / 18,165 artists):

            full table scan          65.5 ms
            with idx_artists_dead_probe  26.8 ms

        and for scale, the empty_artists() grouped scan this replaces is 283 ms.
        Reword these conditions and the strip silently gets slow rather than
        wrong, so the SQL lives in the module-level DEAD_AT_SOURCE_SQL and
        tests/test_db.py asserts EXPLAIN QUERY PLAN on that exact string still
        names the index.
        """
        with self._ro() as conn:
            return conn.execute(DEAD_AT_SOURCE_SQL).fetchone()[0]

    def collection_stats(self) -> dict:
        """Headline tallies for the library masthead: total releases and owned
        releases (artist + genre counts are already to hand in the view).

        Counts *releases*, not rows. An album is stored once per credited
        artist so it shows on each of their pages, so a collaboration occupies
        one row per contributor and a plain COUNT(*) over-reports — on the
        production library by ~7.8k of 76.6k owned. Rows are collapsed on the
        m020 ``release_key`` (first source release id the row carries, else the
        row's own id, so id-less rows stay distinct). A release counts as owned
        when *any* of its rows is owned: the scan binds a folder to a single
        artist, so only one contributor's row gets the flag.

        The GROUP BYs ride the m020 indexes as ordered index-only scans — the
        equivalent COUNT(DISTINCT) would build a temp b-tree over 1.4M rows and
        take ~35s instead of ~0.5s.

        Cached: still ~0.5s of scanning that is wasted on every library page
        load when nothing changed. The writers that can move either number
        (upsert_albums, set_owned, remove_artist) invalidate the cache, and
        startup pre-warms it off the request path. A copy is returned so a
        caller can't mutate the cached dict."""
        cached = self._stats_cache
        if cached is not None:
            return dict(cached)
        with self._ro() as conn:
            row = conn.execute(
                """
                SELECT (
                           SELECT COUNT(*) FROM (
                               SELECT 1 FROM albums GROUP BY release_key
                           )
                       ) AS albums,
                       (
                           SELECT COUNT(*) FROM (
                               SELECT 1 FROM albums WHERE owned = 1
                               GROUP BY release_key
                           )
                       ) AS owned
                """
            ).fetchone()
        result = {"albums": row["albums"], "owned": row["owned"]}
        self._stats_cache = result
        return dict(result)

    def find_artist_by_any_cross_ref(
        self,
        *,
        discogs_id: Optional[int] = None,
        mb_id: Optional[str] = None,
        deezer_id: Optional[int] = None,
    ) -> Optional[dict]:
        """Return the artist row matching ANY of the provided cross-refs,
        or None if no match.

        Raises ValueError if different cross-refs match different rows.
        That should be vanishingly rare in practice (same person tagged
        with conflicting IDs across sources) and a hard fail is safer
        than silently merging or duplicating.

        Used by the importer's dedup logic in Step 7: given a newly-
        resolved artist with one or more known IDs, find any existing
        row that matches, so we can attach albums to it rather than
        creating a duplicate.
        """
        criteria = []
        params: list = []
        if discogs_id is not None:
            criteria.append(("discogs_id = ?", discogs_id))
        if mb_id is not None:
            criteria.append(("mb_id = ?", mb_id))
        if deezer_id is not None:
            criteria.append(("deezer_id = ?", deezer_id))
        if not criteria:
            return None

        where = " OR ".join(c[0] for c in criteria)
        params = [c[1] for c in criteria]

        with self._ro() as conn:
            rows = conn.execute(
                f"SELECT * FROM artists WHERE {where}",
                params,
            ).fetchall()

        if not rows:
            return None
        if len(rows) == 1:
            return dict(rows[0])

        # Multiple rows matched — different cross-refs pointed at
        # different artists. Refuse to guess.
        ids = sorted({r["id"] for r in rows})
        raise ValueError(
            f"cross-ref conflict: provided IDs "
            f"(discogs_id={discogs_id!r}, mb_id={mb_id!r}, "
            f"deezer_id={deezer_id!r}) match multiple existing artist "
            f"rows: {ids}. Manual reconciliation required."
        )

    def remove_artist(self, artist_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM artists WHERE id = ?",
                (artist_id,),
            )
        # The cascade deleted the artist's album_genres links and its
        # materialized artist_genres rows; the aggregation is per-artist, so
        # no other artist's rows depend on the removed one — no rebuild.
        # It also deleted the artist's albums, so the masthead tallies moved.
        self._genre_cache = None
        self._stats_cache = None

    def remove_artists(self, ids: list[int]) -> int:
        """Delete many artists in one transaction (bulk-delete from the
        empty-artists maintenance page). Same cascade + cache invalidation as
        remove_artist, done once for the whole batch. Empty input is a no-op.
        Returns the count requested."""
        if not ids:
            return 0
        ids = list(ids)
        # Chunked under SQLite's bound-variable cap (32,766), still one
        # transaction: a bucket that size would otherwise raise "too many
        # SQL variables" and delete nothing.
        chunk = 1000
        with self._tx() as conn:
            for start in range(0, len(ids), chunk):
                part = ids[start:start + chunk]
                conn.execute(
                    "DELETE FROM artists WHERE id IN (%s)"
                    % ",".join("?" * len(part)),
                    part,
                )
        self._genre_cache = None
        self._stats_cache = None
        return len(ids)

    def update_artist_synced_at(self, artist_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE artists SET synced_at = ? WHERE id = ?",
                (_now(), artist_id),
            )

    def set_artist_discogs_id(
        self, artist_id: int, discogs_id: int,
        origin: str = artistresolve.ORIGIN_NAME,
    ) -> bool:
        """Attach a Discogs id to an artist that doesn't have one yet.

        Used by the Discogs back-fill (see sync.backfill_discogs_ids) to give
        existing MB/Deezer-anchored artists an outbound Discogs link. Only
        writes when discogs_id IS NULL, so it never clobbers an anchor or an
        already-resolved id, and returns whether a row was actually updated.

        discogs_id carries a UNIQUE constraint, so a value already claimed by
        another artist would raise IntegrityError — callers pre-check via
        find_artist_by_any_cross_ref and skip such collisions.

        `origin` defaults to 'name' because that is the only way this method
        is reached: the back-fill's whole job is resolving a Discogs id from
        an artist's name. A default of 'supplied' would be the one mistake
        that matters here — silently promoting a guess to a fact — so the
        honest default is the pessimistic one, and a caller with better
        knowledge says so explicitly. Written in the same statement as the
        id, and only when the id lands.
        """
        if origin not in artistresolve.ORIGINS:
            raise ValueError(f"unknown origin: {origin!r}")
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE artists SET discogs_id = ?, discogs_id_origin = ? "
                "WHERE id = ? AND discogs_id IS NULL",
                (discogs_id, origin, artist_id),
            )
            return cur.rowcount > 0

    def update_artist_meta(
        self,
        artist_id: int,
        *,
        thumb: Optional[str] = None,
        image: Optional[str] = None,
        profile: Optional[str] = None,
        bio_source: Optional[str] = None,
        touch_synced: bool = True,
    ) -> None:
        """Store fetched presentation metadata and stamp meta_synced_at.

        None fields keep their stored value (a source that supplied nothing
        must not blank out what another source filled earlier), so callers
        pass only what they actually fetched. meta_synced_at is stamped on
        a full refresh — the staleness gate keys on "we looked", not "we
        found something", so artists with no metadata anywhere aren't
        re-probed on every sync. ``touch_synced=False`` keeps the existing
        stamp: bio-only updates (a SEEKR_BIO_SOURCE switch) must not push
        the image-refresh window out.
        """
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE artists SET
                    thumb       = COALESCE(?, thumb),
                    image       = COALESCE(?, image),
                    profile     = COALESCE(?, profile),
                    bio_source  = COALESCE(?, bio_source),
                    meta_synced_at = COALESCE(?, meta_synced_at)
                WHERE id = ?
                """,
                (thumb, image, profile, bio_source,
                 _now() if touch_synced else None, artist_id),
            )

    def set_monitor_mode(self, artist_id: int, monitor_mode: str) -> bool:
        """Set an artist's monitor_mode and backfill albums.monitored.

        Returns False if no such artist exists, True otherwise.

        The album backfill mirrors the rule applied at insert time
        (see add_artist / upsert_albums): in 'all' mode every album is
        monitored; in 'selected'/'none' it is not. Rows with
        monitor_override = 1 are left untouched — that flag marks an
        album whose monitored state was set deliberately (currently by
        set_owned) and must not be clobbered by a mode flip.

        The `wanted` flag is deliberately NOT cleared when an album
        becomes unmonitored: the album simply drops off /wanted (which
        requires monitored = 1), and flipping the mode back to 'all'
        restores it. This preserves the user's wanted intent across a
        round-trip.
        """
        if monitor_mode not in VALID_MONITOR_MODES:
            raise ValueError(f"invalid monitor_mode: {monitor_mode}")

        with self._tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM artists WHERE id = ?",
                (artist_id,),
            ).fetchone()
            if not exists:
                return False

            self._write_monitor_mode(conn, artist_id, monitor_mode, _now())
            return True

    def _write_monitor_mode(self, conn, artist_id: int, monitor_mode: str,
                            now: str) -> None:
        """Set `artists.monitor_mode` and backfill `albums.monitored` to match.

        The two columns must move together — see set_monitor_mode's
        docstring for the 'all'/monitor_override rule — so this is the one
        place either of them is written. merge_artists also calls this
        (after its album moves land the victims' albums on the survivor)
        rather than duplicating the backfill, because a merge changes both
        the effective mode and which albums it applies to.
        """
        new_monitored = 1 if monitor_mode == "all" else 0
        conn.execute(
            "UPDATE artists SET monitor_mode = ? WHERE id = ?",
            (monitor_mode, artist_id),
        )
        conn.execute(
            """
            UPDATE albums SET monitored = ?, updated_at = ?
            WHERE artist_id = ? AND monitor_override = 0
            """,
            (new_monitored, now, artist_id),
        )

    # ------------------------------------------------------------------
    # Album upsert (batched)
    # ------------------------------------------------------------------

    def upsert_albums(
        self,
        artist_id: int,
        records: list[dict],
        *,
        source_artist_id: Optional[str] = None,
        origin: str = "sync",
    ) -> None:
        """
        Upsert a batch of albums in a single transaction.

        Each record must have the keys:
            title, year (or None), thumb (or None), release_type,
            source, source_priority,
            discogs_master_id (or None), discogs_release_id (or None),
            mb_release_group_id (or None), deezer_album_id (or None)

        Discogs contributes two ids because its listing has two item types:
        a master (canonical, de-duplicated tracklist) and a standalone
        release with no master page. Both are stored — see m025.

        `source_artist_id` is the id on the artist row that fetched this
        batch — every record in one call comes from a single source, which is
        how the three call sites in sync.py are shaped. Supplying it records
        provenance (m026); omitting it keeps the old behaviour, so existing
        callers and tests are unaffected.
        """
        if not records:
            return

        now = _now()
        # Validation and keying need no database, so they run before the
        # write lock is taken.
        prepared: list[tuple[dict, str, Optional[int]]] = []
        for rec in records:
            if rec["release_type"] not in VALID_RELEASE_TYPES:
                log.warning(
                    "Dropping album %r from %s: unknown release_type %r",
                    rec.get("title"), rec.get("source"), rec.get("release_type"),
                )
                continue
            year = rec.get("year")
            if year is not None:
                try:
                    y = int(year)
                except (TypeError, ValueError):
                    year = None
                else:
                    year = y if 1900 <= y <= 2100 else None
            prepared.append((rec, album_key(rec["title"]), year))

        if not prepared:
            return

        rows = []
        aliased: list[tuple] = []
        aliased_album_ids: list[int] = []

        with self._tx() as conn:
            # Read INSIDE the write transaction, not before it. A twin's
            # dedupe (sync._dedupe_artist_safe, across same-named artists)
            # can delete one of this artist's rows and record its alias
            # while this artist is being synced; an alias map read before
            # the lock would miss that alias, and the insert below would
            # re-create the row the dedupe had just merged away.
            mode_row = conn.execute(
                "SELECT monitor_mode FROM artists WHERE id = ?",
                (artist_id,),
            ).fetchone()
            # Title variants already merged away for this artist redirect onto
            # their canonical album instead of re-inserting a duplicate row.
            alias_map = {
                r["normalized_title"]: r["album_id"]
                for r in conn.execute(
                    "SELECT normalized_title, album_id FROM album_aliases "
                    "WHERE artist_id = ?",
                    (artist_id,),
                ).fetchall()
            }
            monitor_mode = mode_row["monitor_mode"] if mode_row else "all"
            default_monitored = 1 if monitor_mode == "all" else 0

            for rec, norm, year in prepared:
                canonical_id = alias_map.get(norm)
                if canonical_id is not None:
                    # Known duplicate title: don't create a second row. Just
                    # fold this source's cross-ref id into the canonical album
                    # so its track sync can use it; the canonical
                    # title/metadata stand.
                    aliased_album_ids.append(canonical_id)
                    aliased.append((
                        rec.get("discogs_master_id"),
                        rec.get("discogs_release_id"),
                        rec.get("mb_release_group_id"),
                        rec.get("deezer_album_id"),
                        now,
                        canonical_id,
                    ))
                    continue

                rows.append((
                    artist_id,
                    rec["title"],
                    norm,
                    year,
                    rec.get("thumb"),
                    rec["release_type"],
                    rec["source"],
                    rec["source_priority"],
                    default_monitored,
                    now,
                    now,
                    rec.get("discogs_master_id"),
                    rec.get("discogs_release_id"),
                    rec.get("mb_release_group_id"),
                    rec.get("deezer_album_id"),
                ))

            if aliased:
                conn.executemany(
                    """
                    UPDATE albums SET
                        discogs_master_id =
                            COALESCE(discogs_master_id, ?),
                        discogs_release_id =
                            COALESCE(discogs_release_id, ?),
                        mb_release_group_id =
                            COALESCE(mb_release_group_id, ?),
                        deezer_album_id =
                            COALESCE(deezer_album_id, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    aliased,
                )
            if rows:
                conn.executemany(
                    f"""
                INSERT INTO albums (
                    artist_id,
                    title, normalized_title,
                    year, thumb,
                    release_type,
                    source, source_priority,
                    owned, monitored, monitor_override,
                    added_at, updated_at,
                    tracks_synced_at,
                    discogs_master_id, discogs_release_id,
                    mb_release_group_id, deezer_album_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?, NULL, ?, ?, ?, ?)

                ON CONFLICT(artist_id, normalized_title) DO UPDATE SET
{_ALBUM_UPSERT_SET}
                    """,
                    rows,
                )
            if source_artist_id is not None:
                self._record_provenance(
                    conn,
                    self._provenance_rows_for_batch(
                        conn, artist_id, rows, aliased_album_ids, records,
                        source_artist_id,
                    ),
                    origin=origin,
                    now=now,
                )
        # New rows move the masthead's album tally (conflict-updates never
        # touch `owned`, but they don't change the count either — only the
        # insert arm matters, and telling them apart costs more than the
        # recompute).
        self._stats_cache = None

    # ------------------------------------------------------------------
    # Album provenance (m026)
    # ------------------------------------------------------------------

    # Precedence for R4: a fact from the audio outranks an import's claim,
    # which outranks a sync's. The PK does not encode this — it allows one row
    # per (album, source, source_artist_id) regardless of origin — so the
    # writer enforces it explicitly or a later sync silently demotes a fact.
    _PROVENANCE_RANK = {"sync": 0, "import": 1, "files": 2}

    def _provenance_rows_for_batch(
        self,
        conn: sqlite3.Connection,
        artist_id: int,
        rows: list[tuple],
        aliased_album_ids: list[int],
        records: list[dict],
        source_artist_id: str,
    ) -> list[tuple]:
        """Resolve the album ids this batch just wrote, for provenance.

        executemany returns no row ids — no lastrowid, no usable RETURNING —
        so the ids are recovered with one indexed SELECT per chunk on
        UNIQUE(artist_id, normalized_title), the same index the upsert itself
        used. A per-row INSERT ... RETURNING loop would give them directly and
        was rejected: this path carries 1.77M rows and the loop would add a
        Python round trip to each one.

        Every record in one call comes from a single source — that is how the
        three sync.py call sites are shaped — so one source_artist_id covers
        the batch.
        """
        source = records[0]["source"] if records else None
        if source is None:
            return []

        # rows[] holds the insert/conflict arm; index 2 is normalized_title.
        titles = [r[2] for r in rows]
        found: list[tuple] = []
        for start in range(0, len(titles), 500):
            chunk = titles[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            found.extend(
                (r["id"], source, source_artist_id)
                for r in conn.execute(
                    f"SELECT id FROM albums WHERE artist_id = ? "
                    f"AND normalized_title IN ({placeholders})",
                    [artist_id, *chunk],
                )
            )
        found.extend(
            (aid, source, source_artist_id) for aid in aliased_album_ids)
        return found

    def _record_provenance(
        self,
        conn: sqlite3.Connection,
        rows: list[tuple],
        *,
        origin: str,
        now: str,
    ) -> None:
        """Write provenance for (album_id, source, source_artist_id) triples
        inside the caller's transaction.

        Re-recording an existing key keeps its first_seen — that timestamp is
        when the album first arrived under this id, and a re-sync is not a new
        arrival. The origin only ever moves UP the precedence ladder.
        """
        if not rows:
            return
        rank = self._PROVENANCE_RANK.get(origin, 0)
        conn.executemany(
            """
            INSERT INTO album_provenance (
                album_id, source, source_artist_id, origin, quarantined,
                first_seen
            )
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(album_id, source, source_artist_id) DO UPDATE SET
                origin = CASE
                    WHEN ? > (
                        CASE album_provenance.origin
                            WHEN 'files'  THEN 2
                            WHEN 'import' THEN 1
                            ELSE 0
                        END
                    ) THEN excluded.origin
                    ELSE album_provenance.origin
                END
            """,
            [(a, s, str(sid), origin, now, rank) for (a, s, sid) in rows],
        )

    def get_album_provenance(self, album_id: int) -> list[dict]:
        """Every (source, source_artist_id) this album has arrived under."""
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM album_provenance WHERE album_id = ? "
                "ORDER BY source, source_artist_id",
                (album_id,),
            )]

    def record_import_drop(
        self, *, name: str, door: str, identifiers_tried: list,
    ) -> None:
        """Record an entry no source could place (R19).

        Keyed on (name, door) so a recurring import does not multiply rows --
        the record is evidence that this entry cannot be placed, not a tally
        of how often we retried it. times_seen still counts, because an entry
        that keeps reappearing is a stronger argument the drop rule is wrong.

        first_seen never moves: it is when this entry first defeated us.
        """
        now = _now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO import_drops
                    (name, door, identifiers_tried, first_seen, last_seen,
                     times_seen)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(name, door) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    times_seen = import_drops.times_seen + 1,
                    identifiers_tried = excluded.identifiers_tried
                """,
                (name, door, "\n".join(identifiers_tried or []), now, now),
            )

    def import_drop_summary(self, *, limit: int = 500) -> list[dict]:
        """Every recorded drop, most recent first. A log, not a queue —
        deliberately without a status or dismissed column (R18)."""
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT name, door, identifiers_tried, first_seen, last_seen,"
                " times_seen FROM import_drops "
                "ORDER BY last_seen DESC, name ASC LIMIT ?",
                (limit,),
            )]

    # ------------------------------------------------------------------
    # Artist blocklist (m032)
    # ------------------------------------------------------------------

    def blocked_artist_keys(self) -> tuple[frozenset, frozenset]:
        """The blocklist as (match_keys, mb_ids), for the refusal gates.

        Deliberately uncached. Every caller resolves this ONCE per operation
        -- ``sync.import_artists`` before its worker pool, the ``seekr`` CLI
        once per scan over the API -- so a per-call SELECT of ten rows buys
        nothing, and a cache here would need the invalidation machinery
        ``artist_genres`` carries to protect a read that is never hot.

        Resolving once per operation is not an optimization either: it is
        what stops an edit made mid-import from leaving one worker refusing
        a name another already admitted, the same reason ``popular_top_n`` is
        resolved before that pool rather than inside it.
        """
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT match_key, mb_id FROM artist_blocks"
            ).fetchall()
        return (
            frozenset(r["match_key"] for r in rows if r["match_key"]),
            frozenset(r["mb_id"] for r in rows if r["mb_id"]),
        )

    def artist_blocks(self) -> list[dict]:
        """Every block row, with how many library artists each one matches.

        The counts are informational only -- a block gates future adds and
        never touches a row that already exists (that deletion stays the
        operator's, through the normal artist-delete path). The page shows
        them so a name blocked while its artist is already held does not sit
        there looking effective when it is not.

        Both counts are indexed lookups, NOT scans: `match_key` is the same
        folding `artists.normalized_name` stores, so idx_artists_normalized_name
        serves it, and mb_id has its own index. This matters more than it
        looks -- `artists` carries ~31 MiB of bio text, and m021's lesson is
        that a per-page-view query which scans it is a multi-second page.
        tests/test_artist_blocks.py asserts EXPLAIN QUERY PLAN against these
        exact SQL strings, because an index that stops being used regresses
        silently.
        """
        with self._ro() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, name, match_key, mb_id, note, created_at"
                " FROM artist_blocks ORDER BY name COLLATE NOCASE"
            )]
            keys = [r["match_key"] for r in rows if r["match_key"]]
            ids = [r["mb_id"] for r in rows if r["mb_id"]]
            by_key: dict = {}
            if keys:
                by_key = {r[0]: r[1] for r in conn.execute(
                    "SELECT normalized_name, COUNT(*) FROM artists"
                    " WHERE normalized_name IN (%s)"
                    " GROUP BY normalized_name"
                    % ",".join("?" * len(keys)),
                    keys,
                )}
            by_id: dict = {}
            if ids:
                by_id = {r[0]: r[1] for r in conn.execute(
                    "SELECT mb_id, COUNT(*) FROM artists"
                    " WHERE mb_id IS NOT NULL AND mb_id IN (%s)"
                    " GROUP BY mb_id"
                    % ",".join("?" * len(ids)),
                    ids,
                )}
        for r in rows:
            r["in_library"] = (
                by_key.get(r["match_key"], 0) if r["match_key"]
                else by_id.get(r["mb_id"], 0)
            )
        return rows

    def add_artist_block(
        self, *, name: str = "", mb_id: str = "", note: str = "",
    ) -> int:
        """Block a name, an MBID, or both. Returns the row id.

        Blocking the same thing twice is not an error -- the existing row's id
        comes back -- because the operator adding a name they already blocked
        wants it blocked, which it is. What they must NOT get is a second row
        that a later unblock only half removes.

        A name+id add where only ONE half is already blocked FILLS IN the
        other half on the existing row. A plain INSERT OR IGNORE is wrong
        here: the unique index would swallow the whole statement over the
        half that collided, and the operator would leave the page believing
        they had blocked an id that nothing ever checks.

        Read-then-write is safe without extra care because ``_tx`` holds the
        global write lock for its whole duration.
        """
        name = (name or "").strip()
        mb_id = (mb_id or "").strip().lower()
        key = normalize_title(name) if name else ""
        if not key and not mb_id:
            raise ValueError("a block needs a name or a MusicBrainz id")
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, name, match_key, mb_id FROM artist_blocks"
                " WHERE (? != '' AND match_key = ?) OR (? != '' AND mb_id = ?)",
                (key, key, mb_id, mb_id),
            ).fetchall()
            if not rows:
                cur = conn.execute(
                    "INSERT INTO artist_blocks"
                    " (name, match_key, mb_id, note, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (name, key, mb_id, (note or "").strip(), _now()),
                )
                return int(cur.lastrowid)
            if len(rows) > 1:
                # The name is on one row and the id on another. Both are
                # already blocked, so there is nothing to add and merging
                # them would silently retire a row the operator can see.
                return int(rows[0]["id"])
            row = rows[0]
            # Fill blanks only. An existing value is the operator's earlier
            # decision and is not overwritten by a later add.
            conn.execute(
                "UPDATE artist_blocks SET"
                "   name = CASE WHEN name = '' THEN ? ELSE name END,"
                "   match_key = CASE WHEN match_key = '' THEN ? ELSE match_key END,"
                "   mb_id = CASE WHEN mb_id = '' THEN ? ELSE mb_id END,"
                "   note = CASE WHEN note = '' THEN ? ELSE note END"
                " WHERE id = ?",
                (name, key, mb_id, (note or "").strip(), row["id"]),
            )
            return int(row["id"])

    def remove_artist_block(self, block_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM artist_blocks WHERE id = ?", (int(block_id),)
            )

    def record_anchor_dispute(
        self, *, name: str, source: str, declared: str, proved: str,
        evidence: list,
    ) -> None:
        """The reference set proves an anchor id other than the declared one.

        R1's door two. An import is refused outright; an owned artist keeps
        its row -- it is backed by files on disk -- and the contradiction is
        recorded here instead, so a later pass and any human reader can see
        that the row's identity is disputed.

        Keyed on (source, declared, proved) so a recurring import does not
        multiply rows. Both ids are kept because WHICH id was proved is the
        evidence; a record saying only "these disagreed" could not be checked
        against anything. Two different proved answers for one declared
        anchor are two findings, not one seen twice.
        """
        now = _now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO anchor_disputes
                    (name, source, declared, proved, evidence, first_seen,
                     last_seen, times_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(source, declared, proved) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    times_seen = anchor_disputes.times_seen + 1,
                    evidence = excluded.evidence,
                    name = excluded.name
                """,
                (name, source, str(declared), str(proved),
                 "\n".join(evidence or []), now, now),
            )

    def anchor_dispute_summary(self, *, limit: int = 500) -> list[dict]:
        """Every recorded anchor dispute, most recent first. A log, not a
        queue — deliberately without a status or dismissed column (R18)."""
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT name, source, declared, proved, evidence, first_seen,"
                " last_seen, times_seen FROM anchor_disputes "
                "ORDER BY last_seen DESC, name ASC LIMIT ?",
                (limit,),
            )]

    def record_proved_collision(
        self, *, name: str, column: str, value: str,
        held_by_artist_id: Optional[int], evidence: list,
    ) -> None:
        """An id A5 proved is already held by another row.

        Under the old rules this was two guesses disagreeing. Under A5 it is
        evidence the two rows are one artist — which is why it is worth
        counting, and why nothing is merged on it here. R20 says merge; A9
        says report when both rows own albums; those contradict for exactly
        the population with the strongest evidence, so this makes the
        population countable and the rule gets chosen from data.

        Note what a collision actually looks like: `add_artist` catches the
        UNIQUE violation and returns the conflicting row with created=False,
        so the second artist is silently bound to the first and the caller is
        told "already known". This table is the only trace that it happened.

        `column` is validated against the fixed cross-ref tuple rather than
        trusted. It is stored, not interpolated, so this is not an injection
        guard — it is a counting guard: a junk column name makes the tally
        this table exists to produce meaningless.
        """
        if column not in self._ARTIST_CROSS_REFS:
            raise ValueError(f"unknown cross-ref column: {column!r}")
        now = _now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO proved_collisions
                    (name, column_name, value, held_by_artist_id, evidence,
                     first_seen, last_seen, times_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(column_name, value) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    times_seen = proved_collisions.times_seen + 1,
                    evidence = excluded.evidence,
                    name = excluded.name,
                    held_by_artist_id = excluded.held_by_artist_id
                """,
                (name, column, str(value), held_by_artist_id,
                 "\n".join(evidence or []), now, now),
            )

    def proved_collision_summary(self, *, limit: int = 500) -> list[dict]:
        """Every recorded proved-id collision, most recent first. A log, not
        a queue — deliberately without a status or dismissed column (R18).

        `column_name` is aliased back to `column` because that is the word
        every caller and the spec use; the table spells it differently only
        because `column` is a reserved-ish word in SQL and reads badly.
        """
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT name, column_name AS \"column\", value, "
                " held_by_artist_id, evidence, first_seen, last_seen, "
                " times_seen FROM proved_collisions "
                "ORDER BY last_seen DESC, name ASC LIMIT ?",
                (limit,),
            )]

    def quarantined_provenance_summary(
        self, *, limit: int = 500,
    ) -> list[dict]:
        """Catalogue attached under a PROVISIONAL id, grouped by that id.

        A5 attaches a provisional id so its catalogue is fetched -- refusing
        would discard real, downloadable releases -- and then flags every row
        it produced, so the catalogue contributes no evidence to any later
        identity decision. Nothing has ever shown an operator that this
        happened; the flag was readable only from sqlite3.

        Grouped by (source, source_artist_id) rather than listed per album
        because the id is what was quarantined. One id typically covers a
        whole discography, so a per-album list would be thousands of rows
        restating one fact.

        `owned_albums` is the column worth reading. A quarantined row that is
        OWNED is backed by audio on disk, so the identity behind it is about
        to be re-proved from a files reference set at the next scan (R11) --
        those resolve themselves. A quarantined row that is not owned is
        catalogue held on one release's word and nothing more.

        Joined through `albums` to reach the artist rather than mapping
        source -> cross-ref column: the album already carries `artist_id`, so
        the join is exact where a column mapping would have to assume the id
        still sits where it was attached.

        A LOG, NOT A QUEUE (R18). Ordered by size because that is a fact
        about the rows, and deliberately carrying no status, dismissal or
        suggested action.
        """
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                self._QUARANTINE_SUMMARY_SQL, (limit,))]

    #: Hoisted so the test can EXPLAIN the SHIPPED string rather than a copy.
    #: m031's index is PARTIAL, and SQLite silently abandons a partial index
    #: the moment a query's WHERE stops provably implying the index's -- which
    #: an innocent-looking edit here can do without changing a single result.
    #: The 2.4M-row scan it falls back to costs 3.1 s a page view (measured);
    #: a duplicated string in the test would keep passing through exactly that.
    _QUARANTINE_SUMMARY_SQL = """
                SELECT p.source,
                       p.source_artist_id,
                       COUNT(*)                              AS albums,
                       SUM(CASE WHEN a.owned = 1 THEN 1 ELSE 0 END)
                                                             AS owned_albums,
                       COUNT(DISTINCT a.artist_id)           AS artists,
                       GROUP_CONCAT(DISTINCT ar.name)        AS artist_names,
                       MIN(p.first_seen)                     AS first_seen
                  FROM album_provenance p
                  JOIN albums  a  ON a.id  = p.album_id
             LEFT JOIN artists ar ON ar.id = a.artist_id
                 WHERE p.quarantined = 1
              GROUP BY p.source, p.source_artist_id
              ORDER BY albums DESC, p.source ASC, p.source_artist_id ASC
                 LIMIT ?
                """

    def identity_overview(self) -> dict:
        """Total counts behind the identity page's four logs.

        Separate from the four `*_summary` readers because those are CAPPED
        (500 by default) so a page render cannot pull an unbounded table into
        memory. `len()` of a capped list is not a total, and a page that
        showed one as a total would understate the very thing it exists to
        report the moment a library passed the cap.

        `quarantined_ids` counts the distinct (source, source_artist_id)
        pairs -- the rows the summary above groups into -- while
        `quarantined_albums` counts the album rows they cover. Both are
        reported because one provisional id can carry a whole discography,
        so either number alone tells a misleading story about the size of it.
        """
        with self._ro() as conn:
            def _scalar(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0] or 0)

            return {
                "import_drops": _scalar("SELECT COUNT(*) FROM import_drops"),
                "anchor_disputes": _scalar(
                    "SELECT COUNT(*) FROM anchor_disputes"),
                "proved_collisions": _scalar(
                    "SELECT COUNT(*) FROM proved_collisions"),
                "quarantined_albums": _scalar(
                    self._QUARANTINE_COUNT_SQL),
                "quarantined_ids": _scalar(self._QUARANTINE_IDS_SQL),
            }

    #: Same partial-index dependency as _QUARANTINE_SUMMARY_SQL, and the same
    #: reason for living out here: these two scanned 2.4M rows to count 46
    #: (502 ms and 1,328 ms) before m031.
    _QUARANTINE_COUNT_SQL = (
        "SELECT COUNT(*) FROM album_provenance WHERE quarantined = 1"
    )
    _QUARANTINE_IDS_SQL = (
        "SELECT COUNT(*) FROM ("
        " SELECT 1 FROM album_provenance WHERE quarantined = 1"
        " GROUP BY source, source_artist_id)"
    )

    def albums_under_provenance(
        self, source: str, source_artist_id: str,
    ) -> list[int]:
        """Album ids that arrived under this (source, source_artist_id)."""
        with self._ro() as conn:
            return [r["album_id"] for r in conn.execute(
                "SELECT album_id FROM album_provenance "
                "WHERE source = ? AND source_artist_id = ?",
                (source, str(source_artist_id)),
            )]

    def artist_has_owned_albums(self, artist_id: int) -> bool:
        """Does this artist own any audio on disk?

        The guard on `drop_if_empty`. A row backed by files must never be
        deleted for having synced nothing — the sync failing to find a
        catalogue says something about the sources, not about whether the
        music exists.
        """
        with self._ro() as conn:
            return conn.execute(
                "SELECT 1 FROM albums WHERE artist_id = ? AND owned = 1 "
                "LIMIT 1",
                (artist_id,),
            ).fetchone() is not None

    def quarantine_provenance(self, source: str, source_artist_id: str) -> int:
        """Flag every provenance row that arrived under this id (R3/D4).

        The bulk form of set_provenance_quarantined, for A5: a provisional id
        is attached so its catalogue is FETCHED -- refusing would discard real
        downloadable catalogue -- and then every row it produced is flagged so
        it contributes no evidence to any identity decision.

        Uses idx_album_provenance_artist, the same index the retraction keys
        on. Returns the row count so the caller can report it.
        """
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE album_provenance SET quarantined = 1 "
                "WHERE source = ? AND source_artist_id = ?",
                (source, str(source_artist_id)),
            )
            return cur.rowcount

    def artists_with_proved_ids_and_owned_albums(
        self, *, limit: int = 500,
    ) -> list[dict]:
        """Rows holding a `proved` cross-ref AND at least one owned album.

        The population R14's re-verification can say anything about. Both
        halves are required: an unproved id was never given D3's wholesale
        trust, and an artist owning nothing offers no files-backed reference
        to overlap a catalogue against — checking those would spend a request
        each to learn nothing and would drown the result in 95.7% of the
        library.
        """
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(
                f"""
                SELECT id, name, mb_id, mb_id_origin, deezer_id,
                       deezer_id_origin, discogs_id, discogs_id_origin
                  FROM artists
                 WHERE ({" OR ".join(f"{c}_origin = ?"
                                     for c in self._ARTIST_CROSS_REFS)})
                   AND EXISTS (SELECT 1 FROM albums a
                                WHERE a.artist_id = artists.id AND a.owned = 1)
                 ORDER BY id
                 LIMIT ?
                """,
                (*([artistresolve.ORIGIN_PROVED] * len(self._ARTIST_CROSS_REFS)),
                 limit),
            )]

    # `+owned` is deliberate and load-bearing — do not "tidy" it away.
    #
    # Without it SQLite picks idx_albums_owned_release_key and searches on
    # `owned = 1` alone, which scans every owned album in the library (76,595
    # of them on the production snapshot) once PER ARTIST and then filters by
    # artist_id. Measured on real data: 256 ms per artist, so
    # reverify_proved_ids' default limit of 500 would spend ~128 seconds in
    # SQLite before making a single request.
    #
    # The unary `+` makes `owned` a plain expression rather than an indexable
    # term, so the planner is left with artist_id and uses
    # idx_albums_artist_owned_monitored. An artist has ~97 albums; filtering
    # `owned` over those is free.
    _OWNED_TITLES_SQL = (
        "SELECT normalized_title FROM albums "
        "WHERE artist_id = ? AND +owned = 1"
    )

    def owned_album_titles(self, artist_id: int) -> set:
        """Normalized titles of the albums this artist owns on disk.

        `normalized_title` is already stored, so this compares what
        `upsert_albums` compares rather than re-normalizing at read time —
        two spellings of one normalization would make a real overlap look
        like none.

        The SQL is a named constant so the query-plan test asserts the string
        this method actually runs: an index choice regresses silently, and a
        plan checked against a hand-retyped query proves nothing about this
        one.
        """
        with self._ro() as conn:
            return {r["normalized_title"] for r in conn.execute(
                self._OWNED_TITLES_SQL, (artist_id,),
            ) if r["normalized_title"]}

    def promote_provenance(self, source: str, source_artist_id: str) -> int:
        """Clear the quarantine on every row that arrived under this id.

        The inverse of `quarantine_provenance`, for §5.11 step 5's
        *promoting*: the catalogue was flagged because the id was a
        hypothesis, and re-proof against a grown reference set has settled
        it. A flag nothing can clear is a permanent one, and a permanent
        quarantine on a correct id is the completeness cost §0.3 forbids.
        """
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE album_provenance SET quarantined = 0 "
                "WHERE source = ? AND source_artist_id = ?",
                (source, str(source_artist_id)),
            )
            return cur.rowcount

    def set_cross_ref_origin(
        self, artist_id: int, column: str, origin: str,
    ) -> None:
        """Restate where a cross-ref id came from, without touching the id.

        Only used to PROMOTE: a provisional id whose re-proof agreed is the
        same id with stronger evidence, so the value does not move and the
        origin does. `set_artist_cross_refs` cannot do this — it refuses a
        column that already holds a value, deliberately, because an inference
        must never overwrite a fact.

        Column and origin are both validated against fixed tuples; the column
        reaches the SQL by interpolation, so it is provably a literal set
        rather than caller data.
        """
        if column not in self._ARTIST_CROSS_REFS:
            raise ValueError(f"unknown cross-ref column: {column!r}")
        if origin not in artistresolve.ORIGINS:
            raise ValueError(f"unknown origin: {origin!r}")
        with self._tx() as conn:
            conn.execute(
                f"UPDATE artists SET {column}_origin = ? "
                f"WHERE id = ? AND {column} IS NOT NULL",
                (origin, artist_id),
            )

    def set_provenance_quarantined(
        self, album_id: int, source: str, source_artist_id: str,
        *, quarantined: bool,
    ) -> None:
        """Flag or clear one provenance row (R3)."""
        with self._tx() as conn:
            conn.execute(
                "UPDATE album_provenance SET quarantined = ? "
                "WHERE album_id = ? AND source = ? AND source_artist_id = ?",
                (1 if quarantined else 0, album_id, source,
                 str(source_artist_id)),
            )

    # Which cross-ref column on `albums` each source populates. A retraction
    # must clear the refuted source's id from a surviving row, or track sync
    # keeps fetching from an id we have just declared wrong.
    _SOURCE_ALBUM_ID_COLUMNS = {
        "musicbrainz": ("mb_release_group_id",),
        "deezer": ("deezer_album_id",),
        "discogs": ("discogs_master_id", "discogs_release_id"),
    }

    # The retraction's entry query, and the reason idx_album_provenance_artist
    # exists. Named so the query-plan test asserts on the string the method
    # actually runs — a partial or composite index regresses silently, and a
    # plan checked against a hand-simplified query proves nothing about this
    # one. album_provenance is the order of `albums` itself (~1.9M rows), so a
    # SCAN here is not a slow path, it is an unusable one.
    _RETRACTION_CANDIDATES_SQL = (
        "SELECT album_id FROM album_provenance "
        "WHERE source = ? AND source_artist_id = ?"
    )

    def retract_provenance(
        self,
        source: str,
        source_artist_id: str,
        *,
        priorities: Mapping[str, int],
        dry_run: bool = False,
    ) -> dict:
        """Remove what arrived under a refuted (source, source_artist_id).

        NOT "delete every album carrying this provenance": upsert_albums
        COALESCEs several sources' ids onto one row, and 23.0% of album rows
        carry ids from two or more sources. Deleting those would take out
        albums still legitimately in a proved source's catalogue.

        An album is deleted only when the refuted id is its SOLE surviving
        non-quarantined provenance AND it is not owned. An owned album is
        backed by audio on disk and is never deleted. Everything else keeps
        its row, loses the refuted source's cross-ref id, and has its
        source/source_priority recomputed from the provenance that remains.

        `priorities` maps source -> rank, lower = better, as SourceRegistry
        builds it from SOURCE_PRIORITY. It has to be supplied: priority is
        user-configured at runtime, and albums.source_priority is already
        MIN-ed across sources so it cannot be decomposed back into one here.
        """
        source_artist_id = str(source_artist_id)
        with self._tx() as conn:
            candidates = [r["album_id"] for r in conn.execute(
                self._RETRACTION_CANDIDATES_SQL,
                (source, source_artist_id),
            )]
            if not candidates:
                # Same keys as every other return: a caller that reads
                # deleted_album_ids must not have to know that "nothing
                # matched" is shaped differently from "nothing was deleted".
                return {"albums_deleted": 0, "albums_kept": 0,
                        "provenance_rows_removed": 0, "artists_touched": [],
                        "deleted_album_ids": [], "kept_album_ids": []}

            placeholders = ",".join("?" * len(candidates))
            doomed = [r["id"] for r in conn.execute(
                f"""
                SELECT a.id FROM albums a
                WHERE a.id IN ({placeholders})
                  AND a.owned = 0
                  AND NOT EXISTS (
                    SELECT 1 FROM album_provenance q
                    WHERE q.album_id = a.id
                      AND NOT (q.source = ? AND q.source_artist_id = ?)
                      AND q.quarantined = 0
                  )
                """,
                [*candidates, source, source_artist_id],
            )]
            kept = [aid for aid in candidates if aid not in set(doomed)]

            # Collected before the delete — afterwards the rows are gone.
            artists = [r["artist_id"] for r in conn.execute(
                f"SELECT DISTINCT artist_id FROM albums "
                f"WHERE id IN ({placeholders})", candidates,
            )]

            if dry_run:
                return {
                    "albums_deleted": len(doomed),
                    "albums_kept": len(kept),
                    "provenance_rows_removed": len(candidates),
                    "artists_touched": artists,
                    # The ids, not just the counts, because a caller that has
                    # to be able to UNDO this must snapshot the rows before
                    # they are deleted, and it cannot ask afterwards. A dry
                    # run is the only chance to see them.
                    "deleted_album_ids": list(doomed),
                    "kept_album_ids": list(kept),
                }

            if doomed:
                doomed_ph = ",".join("?" * len(doomed))
                # tracks, album_genres, album_aliases and album_files cascade;
                # m021's album_search_ad trigger clears the FTS row.
                conn.execute(
                    f"DELETE FROM albums WHERE id IN ({doomed_ph})", doomed)

            # Delete the refuted provenance BEFORE recomputing the survivors'
            # labels, so "the provenance that survives" is literally what the
            # table holds. Recomputing first would let the subquery below pick
            # the refuted source as the new label, since its row is still
            # there. This also runs whether or not the album survived.
            conn.execute(
                "DELETE FROM album_provenance "
                "WHERE source = ? AND source_artist_id = ?",
                (source, source_artist_id),
            )

            if kept:
                kept_ph = ",".join("?" * len(kept))
                for column in self._SOURCE_ALBUM_ID_COLUMNS.get(source, ()):
                    conn.execute(
                        f"UPDATE albums SET {column} = NULL "
                        f"WHERE id IN ({kept_ph})", kept)

                # The row's source label and its priority rank are written as
                # a pair on every upsert arm, so they are recomputed as a pair
                # here. Ordering is by the caller's configured priority, NOT
                # by first_seen: first_seen is arrival order, while
                # source_priority is a preference ranking, and sorting a
                # preference by arrival time silently inverts it.
                #
                # Source names are bound, not interpolated: they arrive from a
                # caller-supplied mapping, and this is the one place here that
                # would otherwise build SQL from a dict key.
                ranked = sorted(priorities.items(), key=lambda kv: kv[1])
                case_sql = (
                    "CASE p.source "
                    + " ".join("WHEN ? THEN ?" for _ in ranked)
                    + " ELSE 99 END"
                )
                case_params = [
                    value for src, rank in ranked for value in (src, rank)]
                conn.execute(
                    f"""
                    UPDATE albums SET
                        source = COALESCE((
                            SELECT p.source FROM album_provenance p
                             WHERE p.album_id = albums.id
                               AND p.quarantined = 0
                             ORDER BY {case_sql} LIMIT 1
                        ), albums.source),
                        source_priority = COALESCE((
                            SELECT {case_sql} FROM album_provenance p
                             WHERE p.album_id = albums.id
                               AND p.quarantined = 0
                             ORDER BY {case_sql} LIMIT 1
                        ), albums.source_priority)
                    WHERE id IN ({kept_ph}) AND source = ?
                    """,
                    # Three copies: the first subquery's ORDER BY, then the
                    # second's SELECT and its ORDER BY, in textual order.
                    [*case_params, *case_params, *case_params,
                     *kept, source],
                )

            # artist_genres is materialised and nothing refreshes it when an
            # album's genre links cascade away. Done INSIDE the transaction,
            # matching every existing caller — so the deletion and the
            # re-derivation commit together and a crash between them cannot
            # leave the table describing albums that no longer exist.
            for artist_id in artists:
                self._refresh_artist_genres_for(conn, artist_id)

        # Album rows and their genre links moved, so both caches are stale.
        self._genre_cache = None
        self._stats_cache = None

        return {
            "albums_deleted": len(doomed),
            "albums_kept": len(kept),
            "provenance_rows_removed": len(candidates),
            "artists_touched": artists,
            "deleted_album_ids": list(doomed),
            "kept_album_ids": list(kept),
        }

    def _rehome_provenance(
        self,
        conn: sqlite3.Connection,
        survivor_id: int,
        victim_ids: list[int],
    ) -> None:
        """Move the victims' provenance onto the survivor before they are
        deleted, inside the caller's transaction.

        m026 cascades on album delete and _merge_album_group has the survivor
        absorb the victims' source ids just before deleting them — so without
        this the survivor ends up holding an id whose provenance no longer
        exists, and a later retraction of that id finds nothing. The id
        outlives the evidence for it. Same failure the `quarantined` flag would
        have had if it lived on `albums`; this is that argument applied to the
        merge path.

        DO NOTHING on conflict: when both rows arrived under the same id the
        survivor's row already says so, and it holds the older first_seen.
        `quarantined` is carried across per row rather than promoted — a
        quarantined provenance landing on a proved album is the coexistence
        the design defines, not evidence.
        """
        if not victim_ids:
            return
        placeholders = ",".join("?" * len(victim_ids))
        conn.execute(
            f"""
            INSERT INTO album_provenance (
                album_id, source, source_artist_id, origin, quarantined,
                first_seen
            )
            SELECT ?, source, source_artist_id, origin, quarantined,
                   first_seen
            FROM album_provenance
            WHERE album_id IN ({placeholders})
            ON CONFLICT(album_id, source, source_artist_id) DO NOTHING
            """,
            [survivor_id, *victim_ids],
        )

    # ------------------------------------------------------------------
    # Album reads
    # ------------------------------------------------------------------

    def get_album(self, album_id: int) -> Optional[dict]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM albums WHERE id = ?",
                (album_id,),
            ).fetchone()
            return dict(row) if row else None

    def resolve_album_id(self, album_id: int) -> Optional[int]:
        """The id an album is addressable by today: itself, or what it merged into.

        Returns `album_id` unchanged when the row still exists, the surviving id
        when it was merged away (following a chain of merges to the end), and None
        when the id is genuinely unknown — so a caller can still tell "gone" from
        "renumbered", which a bare 404 could not.

        The loop is bounded by the number of hops it has actually taken: a cycle
        would otherwise spin forever, and while the merge writer re-points old
        redirects to keep the graph a forest, a corrupted table must not be able
        to hang a request.
        """
        with self._ro() as conn:
            seen = set()
            current = album_id
            while True:
                if conn.execute(
                    "SELECT 1 FROM albums WHERE id = ?", (current,)
                ).fetchone():
                    return current
                row = conn.execute(
                    "SELECT survivor_album_id FROM album_merges WHERE old_album_id = ?",
                    (current,),
                ).fetchone()
                if row is None:
                    return None
                seen.add(current)
                current = row[0]
                if current in seen:
                    logger.warning(
                        "album_merges has a cycle at album %s; treating %s as unknown "
                        "rather than following it round.", current, album_id,
                    )
                    return None

    def get_album_art(self, album_id: int) -> Optional[dict]:
        """Just the fields the album-art endpoint needs ({owned, thumb,
        mb_release_group_id}), or None when the album doesn't exist. Skips
        the rest of the wide album row on a per-cover-image hot path."""
        with self._ro() as conn:
            row = conn.execute(
                """
                SELECT owned, thumb, mb_release_group_id
                FROM albums WHERE id = ?
                """,
                (album_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_albums_for_artist(
        self, artist_id: int, *, owned_only: bool = False,
    ) -> list[dict]:
        """Every album row for the artist, or only the owned ones.

        ``owned_only`` is what the artist page passes for a blocked artist:
        its unowned discography is hidden rather than deleted, and the hero's
        totals are computed over what comes back here — so the filter has to
        happen at the fetch, not after."""
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM albums WHERE artist_id = ?"
                + (" AND owned = 1" if owned_only else "")
                + " ORDER BY year ASC, title ASC",
                (artist_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # Columns the global lookup will search. Fixed allow-list, never
    # interpolated from caller input — these names go straight into SQL.
    _SOURCE_ID_COLUMNS = (
        "mb_release_group_id", "discogs_master_id", "discogs_release_id",
        "deezer_album_id",
    )

    def find_albums_by_source_id(
        self,
        *,
        mb_release_group_id: Optional[str] = None,
        discogs_master_id: Optional[int] = None,
        discogs_release_id: Optional[int] = None,
        deezer_album_id: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict]:
        """Find albums by source id across the WHOLE library, unbound by artist.

        The scan matches an album against the discography of the artist its
        folder bound to. A release credited to several artists is filed under
        whichever one the sync saw it as, which is routinely NOT the one the
        folder names — so a collaboration or multi-composer compilation reads
        back as "not in discography" while its exact id sits in the files'
        tags. This is the lookup that finds it.

        Criteria are OR-ed: any supplied id that hits is a hit. **Every** row
        carrying the id is returned, not just the first — the same release is
        often duplicated across contributor rows, and owning only one of them
        leaves the other unowned and re-wantable.

        Supplying no criteria returns [] rather than the whole table.
        Read-only.
        """
        clauses, params = [], []
        if mb_release_group_id:
            clauses.append("mb_release_group_id = ?")
            params.append(mb_release_group_id)
        if discogs_master_id is not None:
            clauses.append("discogs_master_id = ?")
            params.append(int(discogs_master_id))
        # Deliberately its own column, never OR-ed against the master one:
        # the two Discogs id spaces overlap and resolve to unrelated records.
        if discogs_release_id is not None:
            clauses.append("discogs_release_id = ?")
            params.append(int(discogs_release_id))
        if deezer_album_id is not None:
            clauses.append("deezer_album_id = ?")
            params.append(int(deezer_album_id))
        if not clauses:
            return []

        params.append(int(limit))
        with self._ro() as conn:
            rows = conn.execute(
                f"SELECT * FROM albums WHERE {' OR '.join(clauses)} "
                f"ORDER BY owned DESC, id ASC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def albums_needing_durations(
        self, limit: int, *, recheck_days: int = DURATION_RECHECK_DAYS,
    ) -> list[dict]:
        """Wanted albums with a track lacking a duration, for the backfill.

        Same eligibility as /wanted (wanted, monitored, not owned, artist not
        blocked -- no source may be asked about a blocked artist), plus: at
        least one stored track with NULL duration_s, and not checked within
        `recheck_days` (m043). Full album rows: the caller fetches from the
        sources by the ids on them.

        In QUEUE order (_WANTED_ORDER_BY, the order the downloader claims
        in), so the albums about to be downloaded are filled first. It was id
        order, which put a newly queued album -- a high id -- behind every
        older one still missing durations. A filled album is stamped and
        drops out, so successive batches still move down the list.

        The queue's per-artist FIFO key (`artist_added`) is computed over the
        whole wanted set and only then narrowed to the albums with gaps: a
        window over the narrowed set would rank artists by their oldest
        GAPPED album instead. (The claim query also leaves out albums already
        leased to a worker before computing it; with nothing leased the two
        orders are identical, and a lease only shifts which artist's albums
        come first by moments.)
        """
        cutoff = _epoch_now() - recheck_days * 86400
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                WITH queue AS (
                    SELECT al.id AS album_id,
                           MIN(al.added_at) OVER (PARTITION BY al.artist_id)
                               AS artist_added
                    FROM albums al {_WANTED_INDEX}
                    JOIN artists ar ON ar.id = al.artist_id
                    WHERE al.wanted = 1 AND al.monitored = 1 AND al.owned = 0
                      AND NOT {_blocked_predicate('ar')}
                )
                SELECT al.* FROM queue
                JOIN albums al ON al.id = queue.album_id
                JOIN artists ar ON ar.id = al.artist_id
                WHERE EXISTS (SELECT 1 FROM tracks t
                              WHERE t.album_id = al.id AND t.duration_s IS NULL)
                  AND (al.durations_checked_at IS NULL
                       OR al.durations_checked_at < ?)
                {_WANTED_ORDER_BY}
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def wanted_albums_to_fill(
        self, album_ids: list[int], *,
        recheck_days: int = DURATION_RECHECK_DAYS,
    ) -> list[dict]:
        """Of `album_ids`, the albums a just-wanted fill should work on, in
        the order given.

        Still wanted and downloadable (the /wanted eligibility, as in
        albums_needing_durations), and EITHER owed a tracklist (none stored,
        and not found tracklist-less by every source within
        TRACKS_RECHECK_DAYS -- the same test as the sync's work list) OR
        holding a track without a duration that was not checked within
        `recheck_days`. Anything else needs no source call, so a burst of
        re-wanted albums that are already complete costs one query.
        """
        if not album_ids:
            return []
        dur_cutoff = _epoch_now() - recheck_days * 86400
        found: dict[int, dict] = {}
        ids = list(dict.fromkeys(album_ids))
        with self._ro() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                for r in conn.execute(
                    f"""
                    SELECT al.* FROM albums al
                    JOIN artists ar ON ar.id = al.artist_id
                    WHERE al.id IN ({','.join('?' * len(chunk))})
                      AND al.wanted = 1 AND al.monitored = 1 AND al.owned = 0
                      AND NOT {_blocked_predicate('ar')}
                      AND (({self._NEEDS_TRACKS})
                           OR (al.tracks_synced_at IS NOT NULL
                               AND EXISTS (SELECT 1 FROM tracks t
                                           WHERE t.album_id = al.id
                                             AND t.duration_s IS NULL)
                               AND (al.durations_checked_at IS NULL
                                    OR al.durations_checked_at < ?)))
                    """,
                    (*chunk, self._tracks_recheck_cutoff(), dur_cutoff),
                ):
                    found[r["id"]] = dict(r)
        return [found[i] for i in ids if i in found]

    def albums_needing_durations_for_artist(
        self, artist_id: int, scope: str = "missing", *,
        recheck_days: int = DURATION_RECHECK_DAYS,
    ) -> list[dict]:
        """One artist's albums, in a sync track `scope` (see
        _TRACK_SCOPE_PREDICATES), that have a stored track without a duration
        and were not checked within `recheck_days` -- the full sync's
        fill_durations work list. Same gap and recheck rules as
        albums_needing_durations, which serves the wanted-album backfill."""
        predicate = self._track_scope_predicate(scope)
        cutoff = _epoch_now() - recheck_days * 86400
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM albums
                WHERE artist_id = ? AND ({predicate})
                  AND EXISTS (SELECT 1 FROM tracks t
                              WHERE t.album_id = albums.id AND t.duration_s IS NULL)
                  AND (durations_checked_at IS NULL OR durations_checked_at < ?)
                ORDER BY id
                """,
                (artist_id, cutoff),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_album_track_rows(self, album_id: int) -> list[dict]:
        """One album's stored tracks, flat, in (medium, position) order, with
        durations -- the shape the duration backfill aligns against."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT medium_number, position, title, duration_s
                FROM tracks WHERE album_id = ?
                ORDER BY medium_number, position
                """,
                (album_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def fill_track_durations(
        self, album_id: int, fills: list[tuple[int, int, int]],
    ) -> int:
        """Write (medium_number, position, duration_s) into tracks that have
        no duration yet. Never overwrites one, never touches titles or the
        tracklist's shape. Returns how many tracks were filled."""
        if not fills:
            return 0
        filled = 0
        with self._tx() as conn:
            for medium, position, duration in fills:
                filled += conn.execute(
                    """
                    UPDATE tracks SET duration_s = ?
                    WHERE album_id = ? AND medium_number = ? AND position = ?
                      AND duration_s IS NULL
                    """,
                    (duration, album_id, medium, position),
                ).rowcount
        return filled

    def mark_durations_checked(self, album_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE albums SET durations_checked_at = ? WHERE id = ?",
                (_epoch_now(), album_id),
            )

    def albums_needing_genres(
        self, limit: Optional[int] = None, *, include_owned: bool = False,
    ) -> list[dict]:
        """Albums that are candidates for the ListenBrainz genre backfill.

        Default: unowned albums that have a release-group mbid and no genres
        yet — the gap the backfill fills. With ``include_owned`` also every
        owned album that has a release-group mbid, regardless of existing
        genres (they are to be overwritten). Each row is
        ``{album_id, mb_release_group_id, owned}``, id-ordered so ``limit``
        yields a stable, resumable window. Read-only.
        """
        if include_owned:
            where = (
                "mb_release_group_id IS NOT NULL AND mb_release_group_id != '' "
                "AND (owned = 1 OR NOT EXISTS "
                "(SELECT 1 FROM album_genres g WHERE g.album_id = albums.id))"
            )
        else:
            where = (
                "owned = 0 AND mb_release_group_id IS NOT NULL "
                "AND mb_release_group_id != '' AND NOT EXISTS "
                "(SELECT 1 FROM album_genres g WHERE g.album_id = albums.id)"
            )
        sql = (
            "SELECT id AS album_id, mb_release_group_id, owned "
            f"FROM albums WHERE {where} ORDER BY id"
        )
        params: list = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # Track-fetch scopes. Maps a scope name to the SQL predicate selecting
    # which albums are candidates for track fetching:
    #   missing -> monitored, unowned albums (the historic default; owned
    #              albums were deliberately skipped to avoid lazy-loading
    #              tracks for music the user already has).
    #   owned   -> albums the user owns.
    #   all     -> the union of the two.
    _TRACK_SCOPE_PREDICATES = {
        "missing": "monitored = 1 AND owned = 0",
        "owned": "owned = 1",
        "all": "((monitored = 1 AND owned = 0) OR owned = 1)",
    }

    @classmethod
    def _track_scope_predicate(cls, scope: str) -> str:
        try:
            return cls._TRACK_SCOPE_PREDICATES[scope]
        except KeyError:
            raise ValueError(
                f"unknown track scope {scope!r}; "
                f"expected one of {sorted(cls._TRACK_SCOPE_PREDICATES)}"
            )

    def get_track_candidates(
        self, artist_id: int, scope: str = "missing",
    ) -> list[dict]:
        """Albums eligible for track fetching under `scope`.

        See _TRACK_SCOPE_PREDICATES for the scope semantics. This is the
        full candidate set, tracks or not; the sync's work list is
        get_albums_needing_tracks, which narrows it in SQL.
        """
        predicate = self._track_scope_predicate(scope)
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM albums
                WHERE artist_id = ?
                  AND {predicate}
                ORDER BY year ASC, title ASC
                """,
                (artist_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # An album still owed a track fetch: no tracklist yet, and not found
    # tracklist-less by every source within TRACKS_RECHECK_DAYS (m048). ONE
    # predicate, shared by the fetch's work list and the synced_at
    # completeness check, so an album the fetch would skip can never be the
    # one that keeps an artist unstamped. Takes the recheck cutoff as its
    # one parameter.
    _NEEDS_TRACKS = (
        "tracks_synced_at IS NULL "
        "AND (tracks_checked_at IS NULL OR tracks_checked_at < ?)"
    )

    @staticmethod
    def _tracks_recheck_cutoff() -> int:
        return _epoch_now() - TRACKS_RECHECK_DAYS * 86400

    def get_albums_needing_tracks(
        self, artist_id: int, scope: str = "missing",
    ) -> list[dict]:
        """The albums in `scope` (see _TRACK_SCOPE_PREDICATES) that a track
        fetch should ask about -- get_track_candidates narrowed to
        _NEEDS_TRACKS in SQL. The sync's work list: a re-sync typically finds
        a handful of these among thousands of candidates that already have
        tracks, so filtering them in Python built every candidate row for
        nothing (1.79M per full sync on the 2026-09-26 snapshot, to act on
        ~4k)."""
        predicate = self._track_scope_predicate(scope)
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM albums
                WHERE artist_id = ?
                  AND {predicate}
                  AND {self._NEEDS_TRACKS}
                ORDER BY year ASC, title ASC
                """,
                (artist_id, self._tracks_recheck_cutoff()),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_tracks_checked(self, album_id: int) -> None:
        """Record that every source answered and none had a tracklist for
        this album (m048). Only sync._confirm_no_tracklist calls this."""
        with self._tx() as conn:
            conn.execute(
                "UPDATE albums SET tracks_checked_at = ? WHERE id = ?",
                (_epoch_now(), album_id),
            )

    def discogs_known_types(self, artist_id: int) -> dict[str, str]:
        """{normalized_title: release_type} for this artist's typed Discogs rows.

        Feeds DiscogsClient.list_albums so a master's type lookup is paid once
        per album rather than on every sync. Restricted to rows carrying a
        discogs_release_id, which is the marker that the row has been through
        the collector that types masters: a row without one has never been
        asked, and replaying its default 'Album' would freeze the wrong
        answer in permanently.

        A lookup that failed transiently leaves 'Album' stored and, having
        set the release id, will not be retried. That is the accepted cost of
        not re-fetching the whole catalogue every sync; a re-sync of a
        recreated row still resolves it.

        Also every ALIAS title (album_aliases) of the artist, mapped to its
        canonical album's type. A Discogs master listed under a title that
        dedupe merged away is upserted through upsert_albums' alias arm,
        which never writes release_type -- so its type lookup bought nothing,
        and was paid on every sync because the alias is not a stored
        normalized_title. Any value stops the request; the canonical's is
        just the least surprising one to replay. Read-only.
        """
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT normalized_title, release_type FROM albums
                WHERE artist_id = ? AND discogs_release_id IS NOT NULL
                UNION ALL
                SELECT aa.normalized_title, al.release_type
                FROM album_aliases aa JOIN albums al ON al.id = aa.album_id
                WHERE aa.artist_id = ?
                """,
                (artist_id, artist_id),
            ).fetchall()
            known: dict[str, str] = {}
            for r in rows:
                # A stored row wins over an alias of the same key (the
                # albums arm comes first in the UNION).
                known.setdefault(r["normalized_title"], r["release_type"])
            return known

    def get_missing_albums_raw(self, artist_id: int) -> list[dict]:
        return self.get_track_candidates(artist_id, "missing")

    def artist_needs_track_sync(self, artist_id: int) -> bool:
        """Whether a monitored, unowned album is still owed a track fetch
        (_NEEDS_TRACKS). An album every source answered without a tracklist
        within TRACKS_RECHECK_DAYS is not: counting it kept the artist's
        synced_at unstamped forever (m048)."""
        with self._ro() as conn:
            row = conn.execute(
                f"""
                SELECT 1 FROM albums
                WHERE artist_id = ?
                  AND monitored = 1
                  AND owned = 0
                  AND {self._NEEDS_TRACKS}
                LIMIT 1
                """,
                (artist_id, self._tracks_recheck_cutoff()),
            ).fetchone()
            return row is not None

    # ------------------------------------------------------------------
    # Ownership / wanted
    # ------------------------------------------------------------------

    def set_owned(
        self, album_id: int, owned: bool, *,
        force_monitor: bool = False, path: Optional[str] = None,
    ) -> None:
        """Toggle an album's owned state.

        On owning, monitored is cleared (the album drops off /missing and
        /wanted) and monitor_override is set so a later monitor-mode flip
        leaves the album alone. On unowning, monitor_override is cleared
        and monitored is restored to whatever the artist's current
        monitor_mode prescribes ('all' -> 1, otherwise 0).

        The `wanted` flag is deliberately preserved across own/unown — the
        endpoints filter wanted on `monitored=1 AND owned=0` so an owned
        album with wanted=1 is invisible, but if the user un-owns it the
        wanted intent comes back. Mirrors the same preservation done by
        set_monitor_mode.

        `path` (the album dir relative to the music root, scan-reported) is
        only written when owning and a value is given; path=None leaves the
        column untouched so a web-UI own — which has no filesystem context —
        doesn't erase a scan-reported location. Un-own preserves it for the
        same reason `wanted` is preserved.
        """
        with self._tx() as conn:
            if owned:
                monitored = 1 if force_monitor else 0
                if path is not None:
                    conn.execute(
                        """
                        UPDATE albums SET
                            owned = 1, monitored = ?, monitor_override = 1,
                            path = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (monitored, path, _now(), album_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE albums SET
                            owned = 1, monitored = ?, monitor_override = 1,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (monitored, _now(), album_id),
                    )
            else:
                row = conn.execute(
                    """
                    SELECT ar.monitor_mode FROM albums a
                    JOIN artists ar ON ar.id = a.artist_id
                    WHERE a.id = ?
                    """,
                    (album_id,),
                ).fetchone()
                monitored = 1 if row and row["monitor_mode"] == "all" else 0
                conn.execute(
                    """
                    UPDATE albums SET
                        owned = 0, monitored = ?, monitor_override = 0,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (monitored, _now(), album_id),
                )
        self._stats_cache = None

    def set_owned_bulk(
        self, items: list[tuple[int, Optional[str]]],
    ) -> list[int]:
        """Mark many albums owned (with optional scan-reported paths) in one
        write transaction — the bulk form of the own/path branch of
        :meth:`set_owned` and :meth:`set_album_path`.

        The scan marks every matched album owned; doing that one album per
        transaction costs a WAL fsync each (~3 ms) plus an HTTP round trip,
        which dominates a first-time / post-rebuild scan of a large library.
        Batching commits once for the whole list.

        Per item ``(album_id, path)``:

        * a not-yet-owned album is owned (``monitored`` cleared,
          ``monitor_override`` set, exactly as ``set_owned(.., True)`` with the
          default ``force_monitor=False``); ``path`` is written when given.
        * an already-owned album is left owned and only its ``path`` is
          updated, and only when a non-empty value that differs is supplied —
          mirroring the ``mark_owned`` endpoint's already-owned branch so a
          web-UI own (no path) isn't clobbered.

        Albums that don't exist are skipped (the batch is not aborted) and
        their ids returned, so the API layer can report them without failing
        the rest of the batch."""
        missing: list[int] = []
        now = _now()
        with self._tx() as conn:
            for album_id, path in items:
                row = conn.execute(
                    "SELECT owned, path FROM albums WHERE id = ?",
                    (album_id,),
                ).fetchone()
                if row is None:
                    missing.append(album_id)
                    continue
                if row["owned"]:
                    # Already owned: only a changed, non-empty path is a write.
                    if path is not None and path != row["path"]:
                        conn.execute(
                            "UPDATE albums SET path = ?, updated_at = ? WHERE id = ?",
                            (path, now, album_id),
                        )
                    continue
                if path is not None:
                    conn.execute(
                        """
                        UPDATE albums SET
                            owned = 1, monitored = 0, monitor_override = 1,
                            path = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (path, now, album_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE albums SET
                            owned = 1, monitored = 0, monitor_override = 1,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, album_id),
                    )
        self._stats_cache = None
        return missing

    def set_album_path(self, album_id: int, path: str) -> None:
        """Update the scan-reported album directory path. Used when a scan
        finds an already-owned album at a new (or first-known) location."""
        with self._tx() as conn:
            conn.execute(
                "UPDATE albums SET path = ?, updated_at = ? WHERE id = ?",
                (path, _now(), album_id),
            )

    def set_album_release_group_id(self, album_id: int, rg_id: str) -> bool:
        """Backfill an album's MusicBrainz release-group id. Returns whether it
        was written.

        The scan's album matching binds on this column first, and half the
        library's rows never get one — they were supplied by Deezer or Discogs,
        which don't carry MB ids. Those rows can only be matched by folder
        title, which fails often enough that they are effectively never marked
        owned, and an unowned album is re-wanted by every artist-level sweep.
        The scan resolves the link through MusicBrainz once and writes it here,
        so the next scan binds on the id instead of paying that lookup again.

        Refused in two cases, both of which would make things worse:

        - The album already has a release-group id. That one came from its own
          sync and is authoritative; this one is inferred from a folder's tags.
          An inference must never overwrite a fact.
        - Another album of the same artist already claims it. Two rows sharing a
          release group makes the id tier ambiguous — it would bind whichever
          the candidate query happened to return first, which is worse than
          falling back to the title tier.
        """
        with self._tx() as conn:
            row = conn.execute(
                "SELECT artist_id, mb_release_group_id FROM albums WHERE id = ?",
                (album_id,),
            ).fetchone()
            if row is None or row["mb_release_group_id"]:
                return False
            clash = conn.execute(
                """
                SELECT 1 FROM albums
                WHERE artist_id = ? AND id != ? AND mb_release_group_id = ?
                LIMIT 1
                """,
                (row["artist_id"], album_id, rg_id),
            ).fetchone()
            if clash:
                return False
            conn.execute(
                "UPDATE albums SET mb_release_group_id = ?, updated_at = ? "
                "WHERE id = ?",
                (rg_id, _now(), album_id),
            )
        return True

    # The cross-ref columns a backfill may touch, in the order they are
    # reported. `source`/`source_artist_id` are the row's anchor and are
    # deliberately not backfillable — changing them would change its identity.
    _ARTIST_CROSS_REFS = ("mb_id", "discogs_id", "deezer_id")

    @classmethod
    def _origin_columns(
        cls, origins: Optional[dict], values: dict,
    ) -> "dict[str, str]":
        """Validate an `origins` mapping into `{origin_column: origin}`.

        Both the column names and the origin values are checked against fixed
        tuples rather than trusted, because the column names are interpolated
        into SQL — the same rule merge_artists applies to `keep_ids`.

        An origin whose column is being written as NULL is dropped: recording
        "this id was supplied" beside no id would be a lie, and dropping it
        lets a caller pass one dict without first working out which ids it
        actually has.
        """
        if not origins:
            return {}
        bad_cols = set(origins) - set(cls._ARTIST_CROSS_REFS)
        if bad_cols:
            raise ValueError(f"unknown cross-ref column(s): {sorted(bad_cols)}")
        bad_values = {v for v in origins.values()
                      if v not in artistresolve.ORIGINS}
        if bad_values:
            raise ValueError(f"unknown origin(s): {sorted(bad_values)}")
        return {
            f"{col}_origin": origin
            for col, origin in origins.items()
            if values.get(col) is not None
        }

    def set_artist_cross_refs(
        self,
        artist_id: int,
        *,
        mb_id: Optional[str] = None,
        discogs_id: Optional[int] = None,
        deezer_id: Optional[int] = None,
        origins: Optional[dict] = None,
    ) -> dict[str, bool]:
        """Backfill the cross-references an artist row is missing. Returns
        {column: written} for each cross-ref supplied.

        A row anchored on Discogs stores Discogs' *disambiguated* name —
        "Dubstar (2)", "DJ Tiësto", "Fool's Garden" — and carries no mb_id. The
        scan can reach such a row by none of its cheap tiers: the folder is
        named from beets so the name misses, the difference isn't a
        filesystem-replaced character so the path fold misses, there is no
        mb_id for the MB tag to match, and `_cache_hit_for_tag_id`'s numeric
        hit is rejected by the name guard. So it re-resolves the artist
        upstream on every single scan and throws the answer away. Storing it
        lets the next scan bind straight off the tag, and hands
        `_resolve_distinct` the mb_id it needs to prove a same-named artist
        distinct — a row without one can never be protected from fusion.

        Refused in two cases, mirroring set_album_release_group_id:

        - The column already holds a value. That one came from the row's own
          anchor or sync and is a fact; this one is inferred from a folder's
          tags. An inference must never overwrite a fact.
        - Another artist row already claims the value. Each cross-ref column
          carries a unique partial index, so writing it would raise — and the
          caller only ever wanted "make sure this artist is monitored", which
          is already true. Skip the column and keep the rest.
        """
        # Column names reach the SQL below by interpolation, so they are taken
        # from _ARTIST_CROSS_REFS rather than from the argument names — the
        # identifiers are then provably a fixed literal set, never caller data.
        by_name = {"mb_id": mb_id, "discogs_id": discogs_id,
                   "deezer_id": deezer_id}
        supplied = {c: by_name[c] for c in self._ARTIST_CROSS_REFS
                    if by_name[c] is not None}
        if not supplied:
            return {}

        written = {k: False for k in supplied}
        with self._tx() as conn:
            row = conn.execute(
                "SELECT mb_id, discogs_id, deezer_id FROM artists WHERE id = ?",
                (artist_id,),
            ).fetchone()
            if row is None:
                return {}
            staged: dict[str, Any] = {}
            for col, val in supplied.items():
                if row[col] is not None:
                    continue
                claimed = conn.execute(
                    f"SELECT id FROM artists WHERE {col} = ? AND id != ? LIMIT 1",
                    (val, artist_id),
                ).fetchone()
                if claimed:
                    # Two rows resolving to one cross-ref is a genuine data
                    # anomaly and the likeliest reason a backfill "did nothing",
                    # so say it at INFO rather than leaving it silent.
                    log.info(
                        "artist %d: not backfilling %s=%r — artist %d already "
                        "claims it", artist_id, col, val, claimed["id"],
                    )
                    continue
                staged[col] = val
                written[col] = True
            if staged:
                # Origins are staged for exactly the columns that were
                # written, never for the ones skipped above: a column the
                # backfill refused still holds the value (and the origin) it
                # already had, and overwriting the origin alone would
                # mislabel it.
                staged.update(self._origin_columns(origins, staged))
                assigns = ", ".join(f"{c} = ?" for c in staged)
                conn.execute(
                    f"UPDATE artists SET {assigns} WHERE id = ?",
                    (*staged.values(), artist_id),
                )
        return written

    def replace_artist_cross_ref(
        self,
        artist_id: int,
        column: str,
        new_value,
        *,
        origin: str,
        expected_current,
    ) -> dict:
        """Swap one cross-ref id for another, guarded on what it holds now.

        `set_artist_cross_refs` is a BACKFILL and refuses a column that
        already holds a value — "an inference must never overwrite a fact".
        Replacing a refuted id is the opposite operation and needs its own
        door, so this one is deliberately narrow: it is a compare-and-swap,
        and it refuses rather than guesses.

        Refused, with a reason, in three cases:

        - `held_moved`: the column no longer holds `expected_current`. The
          work list was computed against a snapshot, and a merge, a split or
          a re-add can move an id out from under it. Acting on a stale
          expectation would overwrite whatever arrived since.
        - `target_claimed`: another artist row already holds `new_value` in
          this column. Each cross-ref carries a unique partial index, so the
          write would raise — and this is not a rare accident here: B2′'s
          known false-overturn class is several rows proving the SAME id
          (C125), so this refusal is load-bearing, not defensive padding.
        - `missing`: no such artist row.

        Returns `{"ok": bool, "reason": str|None, "old_origin": str|None}`.
        Nothing is written unless `ok` is True.
        """
        if column not in self._ARTIST_CROSS_REFS:
            raise ValueError(f"unknown cross-ref column: {column!r}")
        origin_column = f"{column}_origin"
        with self._tx() as conn:
            row = conn.execute(
                f"SELECT {column} AS held, {origin_column} AS held_origin "
                f"FROM artists WHERE id = ?",
                (artist_id,),
            ).fetchone()
            if row is None:
                return {"ok": False, "reason": "missing", "old_origin": None}

            held = row["held"]
            if held is None or str(held) != str(expected_current):
                return {"ok": False, "reason": "held_moved",
                        "old_origin": row["held_origin"]}

            claimed = conn.execute(
                f"SELECT id FROM artists WHERE {column} = ? AND id != ? LIMIT 1",
                (new_value, artist_id),
            ).fetchone()
            if claimed:
                log.info(
                    "artist %d: not replacing %s=%r with %r — artist %d "
                    "already claims it", artist_id, column, held,
                    new_value, claimed["id"],
                )
                return {"ok": False, "reason": "target_claimed",
                        "old_origin": row["held_origin"]}

            # The origin is written in the same statement as the id it
            # describes. Writing them apart leaves a window where the column
            # holds a new id under the old id's origin, which is precisely
            # the mislabelling _origin_columns exists to prevent.
            #
            # `origin=None` writes NULL rather than being dropped: NULL is a
            # real origin here (it is the pre-gate guess, 99.7% of the
            # library), so an undo restoring a column to what it held must be
            # able to restore NULL too. _origin_columns cannot express that —
            # it drops origins for absent VALUES, a different question.
            if origin is None:
                staged = {origin_column: None}
            else:
                staged = self._origin_columns(
                    {column: origin}, {column: new_value})
            assigns = ", ".join(f"{c} = ?" for c in (column, *staged))
            conn.execute(
                f"UPDATE artists SET {assigns} WHERE id = ?",
                (new_value, *staged.values(), artist_id),
            )
        return {"ok": True, "reason": None, "old_origin": row["held_origin"]}

    # Appended to a wanted-setting UPDATE when (and only when) it turns the
    # flag ON. Wanting a blocked artist's album is refused at the last
    # possible moment -- in the statement itself -- because the callers are
    # many (the add doors' want_scope, the empty sweep, the UI buttons, the
    # importers) and every one of them treats the write as fire-and-forget.
    # CLEARING is never guarded: un-wanting is the repair action for rows
    # wanted before the block was added, and refusing it would strand them.
    _NOT_BLOCKED_ALBUM_GUARD = (
        " AND NOT EXISTS (SELECT 1 FROM artists ar"
        "                  WHERE ar.id = albums.artist_id"
        "                    AND " + _blocked_predicate("ar") + ")"
    )

    def add_wanted_listener(self, fn: Callable[[list[int]], None]) -> None:
        """Call `fn(album_ids)` after every write that turns albums WANTED,
        with only the albums whose flag actually flipped (re-wanting an
        already-wanted album reports nothing). Called after the transaction
        commits, on the writer's thread, so it must be cheap and must not
        write to the database itself: the duration backfill's listener only
        records the ids and wakes its own thread. An exception from a
        listener is logged and never fails the write."""
        self._wanted_listeners.append(fn)

    def _notify_wanted(self, album_ids: list[int]) -> None:
        if not album_ids:
            return
        for fn in list(self._wanted_listeners):
            try:
                fn(list(album_ids))
            except Exception:
                log.exception("wanted listener failed")

    def _newly_wanted(self, conn, where: str, params: tuple) -> list[int]:
        """Ids of albums matching `where` that are not yet wanted and that a
        wanting UPDATE with _NOT_BLOCKED_ALBUM_GUARD would flip. Read inside
        the writer's transaction, so it describes exactly that UPDATE."""
        if not self._wanted_listeners:
            return []
        return [r[0] for r in conn.execute(
            f"SELECT id FROM albums WHERE ({where}) AND wanted = 0"
            + self._NOT_BLOCKED_ALBUM_GUARD,
            params,
        )]

    def set_wanted_for_artist(self, artist_id: int, wanted: bool) -> None:
        """Flag/unflag every monitored, unowned album of this artist.

        Setting wanted TRUE is a silent no-op for a blocked artist; clearing
        always works. See :attr:`_NOT_BLOCKED_ALBUM_GUARD`."""
        guard = self._NOT_BLOCKED_ALBUM_GUARD if wanted else ""
        flipped: list[int] = []
        with self._tx() as conn:
            if wanted:
                flipped = self._newly_wanted(
                    conn, "artist_id = ? AND monitored = 1 AND owned = 0",
                    (artist_id,))
            conn.execute(
                """
                UPDATE albums SET wanted = ?, updated_at = ?
                WHERE artist_id = ?
                  AND monitored = 1 AND owned = 0
                """ + guard,
                (1 if wanted else 0, _now(), artist_id),
            )
        self._notify_wanted(flipped)

    def set_album_wanted(self, album_id: int, wanted: bool) -> None:
        guard = self._NOT_BLOCKED_ALBUM_GUARD if wanted else ""
        flipped: list[int] = []
        with self._tx() as conn:
            if wanted:
                flipped = self._newly_wanted(conn, "id = ?", (album_id,))
            conn.execute(
                "UPDATE albums SET wanted = ?, updated_at = ? WHERE id = ?"
                + guard,
                (1 if wanted else 0, _now(), album_id),
            )
        self._notify_wanted(flipped)

    def set_albums_wanted_bulk(self, album_ids: list[int], wanted: bool) -> None:
        """set_album_wanted for many albums in one write transaction.

        The release-centric importers flip batches of albums; doing that one
        album per transaction costs a WAL fsync each (~3 ms), which adds up
        on a wide fresh-releases import (see set_album_genres_bulk for the
        same reasoning). Ids that don't exist are silently ignored by the
        UPDATE — the batch is never aborted."""
        if not album_ids:
            return
        now = _now()
        flag = 1 if wanted else 0
        guard = self._NOT_BLOCKED_ALBUM_GUARD if wanted else ""
        flipped: list[int] = []
        with self._tx() as conn:
            if wanted:
                ids = list(album_ids)
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    flipped += self._newly_wanted(
                        conn, f"id IN ({','.join('?' * len(chunk))})",
                        tuple(chunk))
            conn.executemany(
                "UPDATE albums SET wanted = ?, updated_at = ? WHERE id = ?"
                + guard,
                [(flag, now, aid) for aid in album_ids],
            )
        self._notify_wanted(flipped)

    def reorder_wanted_artists(self, ordered_artist_ids: list[int]) -> None:
        """Set the manual Wanted-queue order from a full, top-to-bottom list of
        artist ids. Each artist gets ``priority`` = its 1-based position, so the
        whole visible set becomes densely ranked. Artists not in the list keep
        their existing priority; any artist later added to Wanted stays NULL and
        therefore sorts behind these — i.e. at the back of the queue."""
        with self._tx() as conn:
            conn.executemany(
                "UPDATE artists SET priority = ? WHERE id = ?",
                [(pos, aid) for pos, aid in enumerate(ordered_artist_ids, 1)],
            )

    def get_wanted_artists(self) -> list[dict]:
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT ar.id, ar.name, ar.thumb, ar.priority,
                       COUNT(al.id) AS wanted_albums
                FROM artists ar
                JOIN albums al {_WANTED_INDEX} ON al.artist_id = ar.id
                WHERE al.wanted = 1
                  AND al.monitored = 1 AND al.owned = 0
                  AND NOT {_blocked_predicate('ar')}
                GROUP BY ar.id
                -- Manually prioritized artists (priority NOT NULL) lead, in
                -- rank order; the rest fall back to FIFO by add date, so a
                -- newly added artist lands at the back of the queue rather
                -- than jumping ahead by alphabetical name.
                ORDER BY (ar.priority IS NULL) ASC, ar.priority ASC,
                         MIN(al.added_at) ASC, ar.id ASC
                """,
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Album presentation (with nested tracks)
    # ------------------------------------------------------------------

    @staticmethod
    def _album_summary(row: sqlite3.Row) -> dict:
        """The album fields the wanted/missing views share, minus tracks.
        ``_hydrate_albums_with_tracks`` builds on this to attach ``media``.

        **Do not return this from an endpoint the downloader reads.** Soularr's
        matcher indexes ``album["media"]`` unconditionally, so a summary payload
        raises ``KeyError`` in its admit worker — and that worker's crash path
        accounts the album as a miss, which UN-WANTS it. A payload missing this
        one key therefore deletes albums from the queue, quietly, while every
        other mechanic looks healthy. It happened once already, to
        ``claim_wanted_albums``; see
        ``docs/superpowers/handoffs/2026-08-31-claim-payload-contract-handoff.md``.

        Any new downloader-facing route returns
        :meth:`_hydrate_albums_with_tracks`, and pins itself against
        ``get_all_wanted_missing`` with a contract test.
        """
        return {
            "id": row["id"],
            "title": row["title"],
            "releaseDate": f"{row['year']}-01-01" if row["year"] else None,
            "release_type": row["release_type"],
            "artistId": row["artist_id"],
            "artistName": row["artist_name"],
            # Always present, null when the album has no id, so a key that
            # appeared only sometimes cannot make a consumer guess whether
            # absence meant "no id" or "old server". Soularr's tier A (resolving
            # it for `beet --search-id`) was removed 2026-09-23 -- it had never
            # run -- so no downloader reads it today; it stays as album identity.
            "mb_release_group_id": row["mb_release_group_id"],
        }

    @staticmethod
    def _media_by_album(track_rows: list[sqlite3.Row]) -> dict[int, list[dict]]:
        """Group track rows (album_id, medium_number, title) into the
        {mediumNumber, tracks: [...]} media lists the views render, keyed by
        album id."""
        grouped: dict[int, dict[int, list]] = {}
        for tr in track_rows:
            album_media = grouped.setdefault(tr["album_id"], {})
            mn = tr["medium_number"]
            album_media.setdefault(mn, []).append({
                "title": tr["title"],
                "albumId": tr["album_id"],
                "mediumNumber": mn,
                # Seconds, or None when the source gave none (m029). Soularr's
                # duration gate reads it; None there means "unknown", never 0.
                "durationSeconds": tr["duration_s"],
            })
        return {
            album_id: [
                {"mediumNumber": mn, "tracks": media[mn]}
                for mn in sorted(media)
            ]
            for album_id, media in grouped.items()
        }

    _TRACKS_FOR_ALBUMS_SQL = """
        SELECT album_id, medium_number, position, title, duration_s
        FROM tracks
        WHERE album_id IN ({placeholders})
        ORDER BY album_id, medium_number, position
    """

    def get_tracks_for_albums(
        self, album_ids: list[int]
    ) -> dict[int, list[dict]]:
        """Media track listings for many albums in one query, keyed by album
        id (absent when an album has no stored tracks). Same per-album shape
        as get_album_tracks — the artist page's expand-all renders every
        panel from this one fetch instead of one request per album."""
        if not album_ids:
            return {}
        with self._ro() as conn:
            rows = conn.execute(
                self._TRACKS_FOR_ALBUMS_SQL.format(
                    placeholders=",".join("?" * len(album_ids))
                ),
                album_ids,
            ).fetchall()
        return self._media_by_album(rows)

    def _hydrate_albums_with_tracks(
        self,
        conn: sqlite3.Connection,
        rows: list[sqlite3.Row],
    ) -> list[dict]:
        if not rows:
            return []

        ids = [row["id"] for row in rows]
        track_rows = conn.execute(
            self._TRACKS_FOR_ALBUMS_SQL.format(
                placeholders=",".join("?" * len(ids))
            ),
            ids,
        ).fetchall()
        media_by_album = self._media_by_album(track_rows)

        results = []
        for row in rows:
            album = self._album_summary(row)
            album["media"] = media_by_album.get(row["id"], [])
            results.append(album)
        return results

    def get_missing_albums(self, artist_id: int) -> list[dict]:
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT al.id, al.title, al.year, al.release_type,
                       al.mb_release_group_id,
                       ar.id AS artist_id, ar.name AS artist_name
                FROM albums al
                JOIN artists ar ON ar.id = al.artist_id
                WHERE al.artist_id = ?
                  AND al.monitored = 1 AND al.owned = 0
                ORDER BY al.year ASC, al.title ASC
                """,
                (artist_id,),
            ).fetchall()
            return self._hydrate_albums_with_tracks(conn, rows)

    def get_all_wanted_missing(self, with_tracks: bool = True,
                               artist_id: Optional[int] = None) -> list[dict]:
        """Wanted-but-missing albums across the whole library, grouped-friendly.

        ``artist_id`` narrows it to one artist -- the Queue page loads a
        group's rows when it is opened -- under exactly the same ordering and
        blocked-artist guard as the whole list.

        Artists are ordered by their manual queue ``priority`` when set, else
        FIFO by when they were first added; each artist's albums follow by their
        own add date, year, title.

        ``with_tracks`` hydrates each album's ``media`` track listing — the JSON
        ``/wanted`` API relies on it. The web Wanted page loads tracks lazily
        per-album, so it passes ``with_tracks=False`` to skip the extra track
        query entirely.
        """
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT al.id, al.title, al.year, al.release_type,
                       al.mb_release_group_id,
                       ar.id AS artist_id, ar.name AS artist_name,
                       ar.priority AS artist_priority,
                       MIN(al.added_at) OVER (PARTITION BY al.artist_id)
                           AS artist_added
                FROM albums al {_WANTED_INDEX if artist_id is None else ""}
                JOIN artists ar ON ar.id = al.artist_id
                WHERE al.wanted = 1
                  AND al.monitored = 1 AND al.owned = 0
                  -- A blocked artist's discography is hidden, not deleted:
                  -- the rows stay so unblocking restores the view, but
                  -- nothing here may reach the downloader. Soularr reads this
                  -- query through /wanted, so this one line is also what
                  -- keeps a frozen artist out of the download queue.
                  AND NOT {_blocked_predicate('ar')}
                  {"AND al.artist_id = ?" if artist_id is not None else ""}
                -- Manual priority (when set) leads, in rank order; otherwise
                -- FIFO by add date so a newly added artist lands at the back
                -- of the queue instead of jumping ahead by name. priority is
                -- per-artist, so it keeps each artist's rows contiguous; the
                -- ar.id tiebreak does the same when two artists share both a
                -- display name and add date, so the web view's per-artist
                -- groupby (keyed on artistId) buckets cleanly.
                ORDER BY (ar.priority IS NULL) ASC, ar.priority ASC,
                         artist_added ASC, ar.id ASC,
                         al.added_at ASC, al.year ASC, al.title ASC
                """,
                () if artist_id is None else (artist_id,),
            ).fetchall()
            if with_tracks:
                return self._hydrate_albums_with_tracks(conn, rows)
            return [self._album_summary(r) for r in rows]

    # ------------------------------------------------------------------
    # Claims (fleet phase 1)
    #
    # Which worker holds an album right now, and nothing else. The `wanted`
    # flag stays the queue and DELETE /albums/{id}/wanted stays its only exit,
    # so none of this may ever write `albums` -- see the fleet design's D5.
    # ------------------------------------------------------------------

    def claim_wanted_albums(
        self, worker: str, limit: int, ttl_seconds: int = 600,
        exclude: Optional[list[int]] = None,
    ) -> list[dict]:
        """Lease up to `limit` wanted albums to `worker`, in wanted order.

        `exclude`: album ids the worker will not work right now (it has already
        refused them this cycle). They are neither offered nor leased, so the
        rest of the fleet can have them and `limit` is filled from beyond them.

        Selection and insertion happen in ONE write transaction: the select
        alone would be a race, and album_claims' primary key is what makes the
        loser of that race fail loudly instead of producing a second
        valid-looking claim.

        This never writes `albums`. A claim is a lease, not a state change --
        the album stays wanted until the worker calls DELETE
        /albums/{id}/wanted exactly as it always has (design D5).
        """
        if limit <= 0:
            return []
        now = _now()
        now_epoch = _epoch_now()
        expires = now_epoch + ttl_seconds
        excluded = sorted({int(i) for i in (exclude or [])})
        if excluded:
            sql = _claim_select_sql(exclude_count=len(excluded))
            params = (now_epoch, worker, now_epoch, *excluded, limit)
        else:
            sql, params = CLAIM_SELECT_SQL, (now_epoch, worker, now_epoch, limit)
        with self._tx() as conn:
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return []
            conn.executemany(
                """
                INSERT INTO album_claims
                    (album_id, worker, claimed_at, renewed_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(album_id) DO UPDATE SET
                    worker = excluded.worker,
                    claimed_at = excluded.claimed_at,
                    renewed_at = excluded.renewed_at,
                    expires_at = excluded.expires_at
                -- Take over ONLY a lease that has already run out, compared
                -- against NOW. Comparing against excluded.expires_at instead
                -- would weigh the old expiry against the NEW one, which is
                -- later almost by definition, so a LIVE claim held by another
                -- worker would be silently stolen. The SELECT above already
                -- excludes live claims, so this is defence in depth against a
                -- second Seekr process rather than the primary guard.
                WHERE album_claims.expires_at <= ?
                """,
                [(r["id"], worker, now, now, expires, now_epoch) for r in rows],
            )
            # Hydrated, NOT _album_summary. A claim response must be the same
            # shape GET /wanted returns, because it is the same payload reaching
            # the same consumer: Soularr's matcher reads album["media"] to score
            # candidates, and _album_summary is deliberately "minus tracks".
            #
            # Getting this wrong is not a soft failure. The matcher raises
            # KeyError, the admit worker catches it as a crash, and the crash
            # path accounts the album as a miss -- which UN-WANTS it. So a
            # missing key here silently deletes albums from the queue.
            # tests/test_album_claims.py::ClaimPayloadContractTest pins the two
            # shapes together.
            return self._hydrate_albums_with_tracks(conn, rows)

    def claim_specific_albums(
        self, worker: str, album_ids: list[int], ttl_seconds: int = 600,
        release_others: bool = False,
    ) -> list[dict]:
        """Lease these PARTICULAR albums to `worker`, and say which it got.

        `release_others` also drops every OTHER claim `worker` holds, in the same
        transaction. For a stack's first word after a restart (POST
        /wanted/claim/adopt): whatever it held before that is not in its resumed
        set is a lease nothing will ever renew -- an album reconcile dropped, a
        journal the operator deleted, a crash's leftovers -- and Seekr's ordinary
        claim skips albums held by ANYONE, the holder included, so such an album
        is unclaimable fleet-wide until the TTL (config drive 2026-09-28, F-12).
        With it, an empty `album_ids` is meaningful: "I resume nothing".

        For a stack RESUMING work it already did. A stack that restarts finishes
        the albums sitting in its own staging tree, but a clean stop released
        those leases, so by the time it imports another stack may hold them --
        and the import is the irreversible act. It has to ask for the lease back
        rather than assume it, and skip the album if it cannot have it.

        MEASURED 2026-09-01 in the two-stack test environment: stack 1 imported
        album 340686 eight seconds after stack 2 claimed it, so stack 2 went on
        to re-download an album stack 1 had just filed.

        The eligibility rules are the ordinary claim's, not a relaxed set --
        same SQL body, so they cannot drift. An album that is no longer wanted
        is REFUSED, and that refusal is the point: it means some other stack
        already delivered it, and importing this copy would file a duplicate.

        Returns the granted albums, hydrated, in wanted order. Ids it could not
        grant are simply absent; the caller compares.
        """
        album_ids = [int(a) for a in album_ids]
        if not album_ids and not release_others:
            return []
        now = _now()
        now_epoch = _epoch_now()
        expires = now_epoch + ttl_seconds
        with self._tx() as conn:
            if release_others:
                placeholders = ",".join("?" * len(album_ids))
                keep_clause = (f" AND album_id NOT IN ({placeholders})"
                               if album_ids else "")
                conn.execute(
                    f"DELETE FROM album_claims WHERE worker = ?{keep_clause}",
                    (worker, *album_ids),
                )
                if not album_ids:
                    return []
            rows = conn.execute(
                _claim_select_sql(len(album_ids)),
                (now_epoch, worker, worker, now_epoch, *album_ids),
            ).fetchall()
            if not rows:
                return []
            # The same upsert the ordinary claim uses, including the
            # compare-against-NOW take-over guard. A worker re-claiming an album
            # it already holds hits the ON CONFLICT branch with its own name,
            # which is what makes a resume idempotent.
            conn.executemany(
                """
                INSERT INTO album_claims
                    (album_id, worker, claimed_at, renewed_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(album_id) DO UPDATE SET
                    worker = excluded.worker,
                    claimed_at = excluded.claimed_at,
                    renewed_at = excluded.renewed_at,
                    expires_at = excluded.expires_at
                WHERE album_claims.expires_at <= ?
                   OR album_claims.worker = excluded.worker
                """,
                [(r["id"], worker, now, now, expires, now_epoch) for r in rows],
            )
            # Hydrated, for the same reason the ordinary claim is: this payload
            # reaches Soularr's matcher, which indexes album["media"].
            return self._hydrate_albums_with_tracks(conn, rows)

    def renew_claims(
        self, worker: str, album_ids: list[int], ttl_seconds: int = 600,
    ) -> list[int]:
        """Extend this worker's claims. Returns the ids it does NOT hold.

        That return value is the fence: a worker calls this on a timer and
        abandons anything named in the result. An implementation that returns
        [] unconditionally disables self-fencing fleet-wide and would look
        correct in every single-worker test, which is why
        test_renew_reports_ids_this_worker_does_not_hold exists.

        An ALREADY-EXPIRED claim is not renewable. By the time a lease lapses
        the album may have been handed to someone else, so resurrecting it here
        would put two workers on one album -- exactly what the lease prevents.
        The holder is told it lost the album, which is the truth.
        """
        if not album_ids:
            return []
        now = _now()
        now_epoch = _epoch_now()
        expires = now_epoch + ttl_seconds
        placeholders = ",".join("?" * len(album_ids))
        with self._tx() as conn:
            conn.execute(
                f"""
                UPDATE album_claims
                   SET renewed_at = ?, expires_at = ?
                 WHERE worker = ? AND expires_at > ?
                   AND album_id IN ({placeholders})
                """,
                (now, expires, worker, now_epoch, *album_ids),
            )
            held = {
                r[0] for r in conn.execute(
                    f"""
                    SELECT album_id FROM album_claims
                     WHERE worker = ? AND expires_at > ?
                       AND album_id IN ({placeholders})
                    """,
                    (worker, now_epoch, *album_ids),
                ).fetchall()
            }
        return [i for i in album_ids if i not in held]

    def release_claims(self, worker: str, album_ids: list[int]) -> int:
        """Drop this worker's claims. Returns how many rows went.

        Carries no outcome on purpose (design D5): whether the album succeeded
        or could not be obtained is already recorded by whether the worker
        called DELETE /albums/{id}/wanted. A second account of that here could
        disagree with the first.
        """
        if not album_ids:
            return 0
        placeholders = ",".join("?" * len(album_ids))
        with self._tx() as conn:
            cur = conn.execute(
                f"""
                DELETE FROM album_claims
                 WHERE worker = ? AND album_id IN ({placeholders})
                """,
                (worker, *album_ids),
            )
            return cur.rowcount

    def expire_claims(self) -> int:
        """Drop claims whose lease has run out. Returns how many went.

        Touches album_claims and NOTHING ELSE. The album was and remains
        wanted; it simply becomes claimable again. Adding an `albums` write to
        this method -- for any reason -- breaks design D5: the reaper by
        definition never hears from the worker, so it cannot know whether an
        album was unobtainable, only that a stack went quiet.
        """
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM album_claims WHERE expires_at <= ?",
                (_epoch_now(),))
            return cur.rowcount

    # ------------------------------------------------------------------
    # Alert state (fleet phase 5b)
    #
    # What has already been announced about a subject. Read and written only
    # by fleet.alert_sweep, which uses it to alert on TRANSITIONS rather than
    # on every pass -- a condition that persists would otherwise notify once
    # per sweep until the operator muted the channel.
    # ------------------------------------------------------------------

    def get_alert_state(self, key: str) -> Optional[str]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT state FROM fleet_alerts WHERE key = ?", (key,)
            ).fetchone()
        return row["state"] if row else None

    def set_alert_state(self, key: str, state: str) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO fleet_alerts (key, state, changed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    state = excluded.state,
                    changed_at = excluded.changed_at
                """,
                (key, state, _now()),
            )

    def clear_alert_state(self, key: str) -> None:
        """Forget a subject. Absent is not an error: the caller clears on
        recovery and cannot know whether anything was ever recorded."""
        with self._tx() as conn:
            conn.execute("DELETE FROM fleet_alerts WHERE key = ?", (key,))

    def try_take_alert_lock(self, key: str, stamp: str,
                            stale_before: str) -> bool:
        """Take a short lock, or say somebody else holds it. Atomic.

        Two Seekr processes against one database would each see the same
        transition and each send, so the operator is paged N times for one
        event. One INSERT-or-conditional-UPDATE settles it: SQLite serialises
        the write, so exactly one caller sees rowcount 1.

        A GUARD AGAINST A STAMPEDE, NOT A DISTRIBUTED MUTEX. A process that
        dies holding it must not silence alerting for ever, so a lock stamped
        before `stale_before` is taken anyway. The cost of being wrong is one
        duplicate notification; the cost of a permanent lock is every future
        alert.
        """
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO fleet_alerts (key, state, changed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    state = excluded.state,
                    changed_at = excluded.changed_at
                WHERE fleet_alerts.state < ?
                """,
                (key, stamp, stamp, stale_before),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Worker registry (fleet phase 2)
    #
    # Which download stacks exist and where Seekr reaches them.
    #
    # SELF-REGISTERED SINCE m039 (design D7): `base_url`, `api_key` and
    # `host_key` are written by the STACK, through checkin_worker. See m039's
    # docstring for why the old operator-only prohibition was lifted and which
    # two controls (D9's collision rule, D10's tailnet bound) replace it.
    # ------------------------------------------------------------------

    def list_workers(self, enabled_only: bool = False) -> list[dict]:
        """Registered download stacks, ordered by name."""
        sql = "SELECT * FROM download_workers"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY name"
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    def upsert_worker(
        self, name: str, *, base_url: Optional[str] = None,
        api_key: Optional[str] = None, enabled: Optional[bool] = None,
        instance_id: Optional[str] = None,
    ) -> None:
        """Create or update a worker. OPERATOR-facing.

        A None argument means "leave unchanged", so setting `enabled` alone
        cannot silently blank a base_url the operator configured earlier --
        which a naive INSERT OR REPLACE would do.

        CLEARS departed_at (design D18), which is the one thing here that is
        not None-means-unchanged. A PUT is an operator stating that this worker
        is configured and current, and there is no reading of that which leaves
        it departed. It is also the only way back for a host PN retired as
        'unconfirmed': the documented recovery is to start the stack, and the
        case that produced that retirement is a host which would not answer.

        EXCEPT WHEN THE PUT IS DISABLING THE WORKER. `enabled=False` is the
        operator saying "take this stack OUT of the pool", and D18's reading --
        "configured and current" -- is the opposite of what that gesture means.
        Clearing departure there had a real effect on the far side: PN builds
        its Present set from departed_at alone, with no `enabled` filter (that
        is deliberate, D11), so disabling a departed row put the host back on
        PN's drain list and resumed SSH to a machine PN had finished with --
        possibly one already decommissioned, with its keys withdrawn.
        """
        now = _now()
        flag = None if enabled is None else (1 if enabled else 0)
        clear_departed = 0 if enabled is False else 1
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO download_workers
                    (name, base_url, api_key, enabled, first_seen, last_seen,
                     instance_id)
                VALUES (?, COALESCE(?, ''), COALESCE(?, ''), COALESCE(?, 1),
                        ?, ?, COALESCE(?, ''))
                ON CONFLICT(name) DO UPDATE SET
                    base_url    = COALESCE(?, download_workers.base_url),
                    api_key     = COALESCE(?, download_workers.api_key),
                    enabled     = COALESCE(?, download_workers.enabled),
                    instance_id = COALESCE(?, download_workers.instance_id),
                    departed_at = CASE WHEN ? THEN NULL
                                       ELSE download_workers.departed_at END
                """,
                (name, base_url, api_key, flag, now, now, instance_id,
                 base_url, api_key, flag, instance_id, clear_departed),
            )

    def checkin_worker(self, name: str, *, instance_id: str, base_url: str,
                       api_key: str, host_key: str,
                       overflow: Optional[dict] = None,
                       offload_mode: Optional[str] = None, now=None) -> str:
        """A stack registering itself. Design D7/D9. Returns what happened.

        The collision rule lives HERE rather than in the endpoint so it is
        unit-testable without HTTP and there is exactly one place to get it
        wrong:

          stored ''       -> ADOPT   (an operator row, or one touch_worker left)
          stored == given -> UPDATE  (idempotent; the address may move)
          stored != given -> REFUSE

        WRITES base_url, api_key, host_key, last_checkin, and CLEARS
        departed_at. Writes NEITHER enabled NOR last_seen:

          - `enabled` is the operator's switch for taking a stack out of the
            pool without deleting it. A stack re-enabling itself defeats it, so
            a check-in against a disabled row succeeds and updates the
            connection details while leaving it disabled.
          - `last_seen` means LAST TOOK WORK, and fleet.stale_workers reads it.
            A periodic check-in stamping it would keep a daemon that had
            stopped claiming looking alive and disable worker-down alerting
            fleet-wide. Check-in liveness is last_checkin, read only by the
            expiry sweep.

        A REFUSAL MUST WRITE NOTHING. The whole point of the rule is that a
        stack cannot move a row it does not hold; a refusal that had already
        written base_url would be the lateral-movement path D10 exists to close.
        Hence the SELECT-then-decide inside one transaction rather than an
        INSERT ... ON CONFLICT.

        ALSO WRITES the overflow_* columns (m046) from `overflow`, and None
        CLEARS them: a check-in states everything about the stack at once, so a
        stack that stopped declaring its storage box must not leave PN
        gathering from it on the strength of an old row.

        AND offload_mode (m051), None meaning 'pn': an older Soularr sends no
        mode, and it offloads the PN way.
        """
        stamp = now or _now()
        mode = offload_mode or "pn"
        ov = overflow or {}
        ov_vals = (str(ov.get("host") or ""), int(ov.get("port") or 0),
                   str(ov.get("user") or ""), str(ov.get("path") or ""),
                   str(ov.get("host_key") or ""))
        with self._tx() as conn:
            row = conn.execute(
                "SELECT instance_id FROM download_workers WHERE name = ?",
                (name,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO download_workers
                        (name, base_url, api_key, enabled, first_seen,
                         last_seen, instance_id, host_key, last_checkin,
                         overflow_host, overflow_port, overflow_user,
                         overflow_path, overflow_host_key, offload_mode)
                    VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, base_url, api_key, stamp, stamp, instance_id,
                     host_key, stamp, *ov_vals, mode),
                )
                return "created"

            held = (row["instance_id"] or "").strip()
            if held and held != instance_id:
                raise WorkerIdentityConflict(name, held, instance_id)

            conn.execute(
                """
                UPDATE download_workers
                   SET base_url = ?, api_key = ?, host_key = ?,
                       instance_id = ?, last_checkin = ?, departed_at = NULL,
                       overflow_host = ?, overflow_port = ?, overflow_user = ?,
                       overflow_path = ?, overflow_host_key = ?,
                       offload_mode = ?
                 WHERE name = ?
                """,
                (base_url, api_key, host_key, instance_id, stamp, *ov_vals,
                 mode, name),
            )
            return "adopted" if not held else "updated"

    def checkout_worker(self, name: str, *, instance_id: str,
                        now=None) -> str:
        """A stack announcing its departure. Design D13.

        DEPARTURE IS A STATE, NEVER A DELETE. C3's rule is that absent means
        disabled rather than deleted, and here it is load-bearing beyond that:
        a deleted row loses first_seen, loses the alert history m038 exists to
        keep, and loses the very fact PN needs -- that this stack DEPARTED
        rather than never existing. forget_worker remains the operator's real
        removal and is unchanged.

        Written by the holding instance ONLY, on the same rule as the check-in:
        otherwise any stack could retire any other stack's row, which is the
        D10 problem in a new place.

        A repeat keeps the ORIGINAL stamp, so departed_at answers "when did
        this stack leave" and not "when did it last say so" -- a restart loop
        would otherwise walk the stamp forward for ever.
        """
        stamp = now or _now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT instance_id, departed_at FROM download_workers"
                " WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise KeyError(name)
            held = (row["instance_id"] or "").strip()
            if held and held != instance_id:
                raise WorkerIdentityConflict(name, held, instance_id)
            if row["departed_at"]:
                return "already"
            conn.execute(
                "UPDATE download_workers SET departed_at = ? WHERE name = ?",
                (stamp, name),
            )
            return "departed"

    def expire_stale_checkins(self, cutoff_iso: str) -> list[str]:
        """Depart rows that stopped checking in. Design D16. Returns the names.

        NULL last_checkin is NEVER departed. A row that predates m039, or one
        an operator created by PUT, has no check-in history -- and an absence of
        history is not evidence of silence. Departing those would take every
        pre-existing row out of the fan-out on the first sweep after deploy.

        An already-departed row is left alone so its original stamp survives.

        STAMPS THE ROW'S last_checkin, NOT THE CUTOFF. departed_at answers
        "when do we last KNOW this stack was here", and the last check-in is
        the only moment anyone actually observed. The cutoff is a threshold,
        not an observation: stamping it asserts a departure time nobody saw,
        and its meaning would shift silently if WORKER_CHECKIN_EXPIRY_SECONDS
        were ever retuned -- so two identical rows would mean different things
        either side of a config change.

        NOTE the `AND last_checkin IS NOT NULL` above is REDUNDANT: SQLite's
        `NULL < value` is NULL, so a never-checked-in row is already excluded
        by the comparison. It is kept as explicit intent. The regression it
        guards is rewriting that comparison as COALESCE(last_checkin, ...),
        which would depart every pre-m039 row on the first sweep after deploy.

        A ROW THAT IS STILL TAKING WORK IS NEVER DEPARTED, whatever its
        check-in says. last_seen and last_checkin answer different questions
        (see checkin_worker), but they are two views of the same stack, and a
        fresh last_seen is direct evidence it is alive and serving the fleet.
        Departing it anyway drops it from the fan-out and hands a live host to
        PN's drain path -- and because stale_workers skips departed rows, it
        does so with worker-down alerting silenced. The `IS NULL` arm keeps a
        stack that registered and then never claimed departable, which is the
        case this sweep was built for.
        """
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT name, last_checkin FROM download_workers
                 WHERE departed_at IS NULL
                   AND last_checkin IS NOT NULL
                   AND last_checkin < ?
                   AND (last_seen IS NULL OR last_seen < ?)
                 ORDER BY name
                """, (cutoff_iso, cutoff_iso)).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE download_workers SET departed_at = ?"
                    " WHERE name = ?", (row["last_checkin"], row["name"]))
            return [r["name"] for r in rows]

    def forget_worker(self, name: str) -> bool:
        """Remove a worker. Returns True when a row went.

        Deliberately does NOT touch album_claims: a forgotten worker's claims
        stay until they expire, and the reaper frees them exactly as it would
        for a worker that went quiet. Deleting them here would hand the albums
        to another stack while the forgotten one may still be downloading.

        DOES remove what has been alerted about it. The alert state records
        what was last SAID about a subject so an alert fires on transitions
        only -- and a worker forgotten while marked "down" would leave that row
        behind, so re-registering the same name later reads as "already
        announced" and it would NEVER alert again, silently, for the life of
        the deployment. The registry row is going; the memory of what was said
        about it goes with it.
        """
        with self._tx() as conn:
            conn.execute("DELETE FROM fleet_alerts WHERE key = ?",
                         (f"worker:{name}",))
            return conn.execute(
                "DELETE FROM download_workers WHERE name = ?", (name,)
            ).rowcount > 0

    def touch_worker(self, name: str) -> None:
        """Stamp last_seen, creating the row if this worker is new.

        Called from the claim path, which is driven by a worker's own assertion
        of its name (D6). So it may create a row -- an unexpected stack must be
        VISIBLE to an operator -- but it must never write base_url or api_key,
        or a worker could point Seekr's control plane at a host of its choosing.

        CLEARS departed_at, because TAKING WORK IS THE STRONGEST EVIDENCE OF
        PRESENCE THERE IS -- stronger than the check-in this row may have
        stopped sending. Without this a departure was a ONE-WAY DOOR for a
        stack that kept claiming: D16's sweep departs on a stale last_checkin,
        and nothing on the claim path ever undid it. The row was then dropped
        from the fan-out (resolve_workers), skipped by worker-down alerting
        (stale_workers), and handed to PN's drain-and-retire path, while the
        stack went on downloading normally and no alert ever fired. Reachable
        by removing [Seekr] advertise_url from a stack that had registered, or
        by rolling its image back to one without registration.

        Not a hole in D13's clean departure: check_out is sent AFTER
        claims.release_all(), so a departing stack makes no further claims.
        """
        now = _now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO download_workers
                    (name, base_url, api_key, enabled, first_seen, last_seen)
                VALUES (?, '', '', 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET last_seen = excluded.last_seen,
                                                departed_at = NULL
                """,
                (name, now, now),
            )

    def claim_counts_by_worker(self) -> dict[str, int]:
        """How many albums each worker holds right now. For the fleet panel.

        LIVE claims only. An expired claim the reaper has not yet swept is not
        work in progress, and counting it would overstate a dead stack's load
        at exactly the moment an operator is trying to work out whether it is
        dead.
        """
        with self._ro() as conn:
            return {
                r[0]: r[1] for r in conn.execute(
                    "SELECT worker, COUNT(*) FROM album_claims "
                    "WHERE expires_at > ? GROUP BY worker",
                    (_epoch_now(),)).fetchall()
            }

    # ------------------------------------------------------------------
    # Genres (album-level, aggregated to artists)
    # ------------------------------------------------------------------

    def _write_album_genres(
        self, conn: sqlite3.Connection, album_id: int, genres: list[str],
    ) -> Optional[int]:
        """Rewrite one album's genre links inside the caller's transaction.

        Returns the album's artist_id — whose materialized aggregation the
        caller must refresh before committing — or None when the album
        doesn't exist (nothing written)."""
        row = conn.execute(
            "SELECT artist_id FROM albums WHERE id = ?", (album_id,)
        ).fetchone()
        if row is None:
            return None

        # Dedup by normalized key, preserving first-seen display name.
        seen: dict[str, str] = {}
        for raw in genres:
            name = (raw or "").strip()
            if not name:
                continue
            norm = normalize_genre(name)
            if not norm:
                continue
            seen.setdefault(norm, name)

        conn.execute(
            "DELETE FROM album_genres WHERE album_id = ?", (album_id,)
        )
        if seen:
            conn.executemany(
                """
                INSERT INTO genres (name, normalized_name)
                VALUES (?, ?)
                ON CONFLICT(normalized_name) DO NOTHING
                """,
                [(name, norm) for norm, name in seen.items()],
            )
            placeholders = ",".join("?" * len(seen))
            rows = conn.execute(
                f"""
                SELECT id FROM genres
                WHERE normalized_name IN ({placeholders})
                """,
                list(seen),
            ).fetchall()
            conn.executemany(
                """
                INSERT OR IGNORE INTO album_genres (album_id, genre_id)
                VALUES (?, ?)
                """,
                [(album_id, r["id"]) for r in rows],
            )
        return row["artist_id"]

    def _refresh_artist_genres_for(
        self, conn: sqlite3.Connection, artist_id: int,
    ) -> None:
        """Re-derive one artist's rows in the materialized artist_genres
        table, inside the caller's transaction (the share rule is computed
        per artist, so no other artist's rows move). The scoped SQL
        re-derives from just this artist's albums, so the call stays cheap
        even when a scan runs it once per album over a large catalog."""
        conn.execute(
            "DELETE FROM artist_genres WHERE artist_id = ?", (artist_id,)
        )
        conn.execute(
            f"""
            INSERT INTO artist_genres (artist_id, genre_id)
            SELECT artist_id, genre_id
            FROM ({_ARTIST_GENRE_PAIRS_ONE_ARTIST_SQL})
            """,
            [artist_id, artist_id, *self._genre_formula_params()],
        )

    def set_album_genres(self, album_id: int, genres: list[str]) -> None:
        """Replace an album's genre set with ``genres`` (the genre strings
        read from the album's file tags).

        Names are deduped by their normalized form (see normalize_genre), so
        casing/separator variants collapse onto one ``genres`` row; the
        first-seen display casing is kept as that row's ``name``. Passing an
        empty list (or one that normalizes to nothing) clears the album's
        genres. Idempotent: re-running with the same tags is a no-op beyond
        rewriting the link rows.
        """
        with self._tx() as conn:
            artist_id = self._write_album_genres(conn, album_id, genres)
            if artist_id is not None:
                self._refresh_artist_genres_for(conn, artist_id)
        self._genre_cache = None

    def set_album_genres_bulk(
        self, items: list[tuple[int, list[str]]],
    ) -> list[int]:
        """set_album_genres for many albums in one write transaction.

        The scan/importer clients push genres for every matched album; doing
        that one album per transaction costs a WAL fsync each (~3 ms), which
        dominates scan throughput on a large catalog. Batching commits once
        for the whole list, and the per-artist aggregation refresh runs once
        per distinct artist rather than once per album.

        Albums that don't exist are skipped (the batch is not aborted) and
        their ids returned, so the API layer can report them without failing
        the albums that did land."""
        missing: list[int] = []
        artist_ids: set[int] = set()
        with self._tx() as conn:
            for album_id, genres in items:
                artist_id = self._write_album_genres(conn, album_id, genres)
                if artist_id is None:
                    missing.append(album_id)
                else:
                    artist_ids.add(artist_id)
            for artist_id in artist_ids:
                self._refresh_artist_genres_for(conn, artist_id)
        self._genre_cache = None
        return missing

    # ------------------------------------------------------------------
    # Related artists (artist_similar edges)
    #
    # Persisted Last.fm+ListenBrainz similarity, one row per (artist ->
    # ranked neighbour). Ownership of a neighbour is resolved at query time
    # against the artists table using the same identity rule sync dedups on:
    # a MusicBrainz-id match OR a folded-name match (neighbor_norm vs
    # artists.normalized_name, both produced by matching.normalize_title).
    # ------------------------------------------------------------------

    def replace_artist_similar(
        self, artist_id: int, neighbors: list[dict],
    ) -> None:
        """Replace one artist's similar-artist edges with `neighbors`, a
        ranked ``[{name, mbid}]`` list (best first). Wholesale delete+insert
        in one transaction, stamping fetched_at now; rank is the list
        position. Blank-named entries are dropped.

        An empty list records the fetch without destroying data: existing
        edges are kept (stale similarity beats an empty strip when a source
        is down) with their fetched_at re-stamped, and an artist with no
        edges at all gets a single blank marker row — invisible to every
        reader (no mbid, empty norm) — so "fetched, sources have nothing"
        is remembered. Either way the artist reads as fresh until the TTL
        lapses; without the stamp, backfill and every sync would re-fetch
        such artists forever."""
        now = _now()
        rows: list[tuple] = []
        rank = 0
        for n in neighbors:
            name = (n.get("name") or "").strip()
            if not name:
                continue
            mbid = (n.get("mbid") or "").strip() or None
            rows.append(
                (artist_id, name, normalize_title(name) or "", mbid, rank, now)
            )
            rank += 1
        with self._tx() as conn:
            if rows:
                conn.execute(
                    "DELETE FROM artist_similar WHERE artist_id = ?",
                    (artist_id,),
                )
                conn.executemany(
                    """
                    INSERT INTO artist_similar
                        (artist_id, neighbor_name, neighbor_norm,
                         neighbor_mbid, rank, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            else:
                cur = conn.execute(
                    "UPDATE artist_similar SET fetched_at = ? "
                    "WHERE artist_id = ?",
                    (now, artist_id),
                )
                if cur.rowcount == 0:
                    conn.execute(
                        """
                        INSERT INTO artist_similar
                            (artist_id, neighbor_name, neighbor_norm,
                             neighbor_mbid, rank, fetched_at)
                        VALUES (?, '', '', NULL, 0, ?)
                        """,
                        (artist_id, now),
                    )

    def get_owned_related(
        self, artist_id: int, limit: int = 60,
    ) -> list[dict]:
        """Related artists this artist points at that are in the library, in
        similarity order. A neighbour is owned when its mbid matches an
        artist's mb_id or its folded name matches normalized_name. The artist
        itself is excluded, and each owned neighbour appears once (at its best
        rank). Returns rows with id, name, thumb."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT a.id AS id, a.name AS name, a.thumb AS thumb,
                       MIN(s.rank) AS rank
                FROM artist_similar s
                JOIN artists a
                  ON (s.neighbor_mbid IS NOT NULL AND s.neighbor_mbid <> ''
                      AND a.mb_id = s.neighbor_mbid)
                  OR (s.neighbor_norm <> ''
                      AND a.normalized_name = s.neighbor_norm)
                WHERE s.artist_id = ? AND a.id <> ?
                GROUP BY a.id
                ORDER BY rank ASC, a.name COLLATE NOCASE
                LIMIT ?
                """,
                (artist_id, artist_id, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_unowned_recommendations(
        self, limit: int = 100, offset: int = 0,
    ) -> list[dict]:
        """Library-wide discovery: neighbours no owned artist matches, ranked
        by how many distinct owned artists point at them (pointed_by), then by
        best rank. The same neighbour surfaced from many artists collapses to
        one row, grouped by mbid when present else folded name. Returns rows
        with name, mbid, pointed_by."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT MIN(s.neighbor_name) AS name,
                       MAX(NULLIF(s.neighbor_mbid, '')) AS mbid,
                       COUNT(DISTINCT s.artist_id) AS pointed_by,
                       MIN(s.rank) AS best_rank
                FROM (
                    SELECT artist_id, neighbor_name, neighbor_norm,
                           neighbor_mbid, rank,
                           COALESCE(NULLIF(neighbor_mbid, ''), neighbor_norm)
                               AS grp
                    FROM artist_similar
                ) s
                WHERE s.grp <> ''
                  AND NOT EXISTS (
                        SELECT 1 FROM artists a
                        WHERE (s.neighbor_mbid IS NOT NULL
                               AND s.neighbor_mbid <> ''
                               AND a.mb_id = s.neighbor_mbid)
                           OR (s.neighbor_norm <> ''
                               AND a.normalized_name = s.neighbor_norm)
                  )
                GROUP BY s.grp
                ORDER BY pointed_by DESC, best_rank ASC, name COLLATE NOCASE
                LIMIT ? OFFSET ?
                """,
                (max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
        return [dict(r) for r in rows]

    def artist_similar_stale(self, artist_id: int, ttl_days: int) -> bool:
        """True when the artist has no edges yet, or its newest edge is older
        than ttl_days (so a refresh should fetch). ttl_days <= 0 treats every
        artist as stale — the force-refresh convention the backfill endpoint
        documents."""
        with self._ro() as conn:
            row = conn.execute(
                "SELECT MAX(fetched_at) AS newest FROM artist_similar "
                "WHERE artist_id = ?",
                (artist_id,),
            ).fetchone()
        newest = row["newest"] if row else None
        if not newest or ttl_days <= 0:
            return True
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=ttl_days)
        ).isoformat()
        return newest < cutoff

    def artists_needing_similar(
        self, ttl_days: int, limit: int, after_id: int = 0,
    ) -> list[dict]:
        """The next batch of artists whose similar edges are missing or older
        than ttl_days, ordered by id. ttl_days <= 0 makes every artist stale
        (the cutoff collapses to now), i.e. a forced full re-fetch. `after_id`
        is a resume cursor — only artists with a larger id are considered —
        so a caller looping in batches always advances even when a batch's
        artists don't leave the stale set (ttl 0 re-fetches keep everything
        "stale" by definition). Returns id, name, mb_id."""
        force, cutoff = _similar_staleness(ttl_days)
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT a.id AS id, a.name AS name, a.mb_id AS mb_id
                FROM artists a
                LEFT JOIN (
                    SELECT artist_id, MAX(fetched_at) AS newest
                    FROM artist_similar GROUP BY artist_id
                ) s ON s.artist_id = a.id
                WHERE a.id > ?
                  AND (? OR s.newest IS NULL OR s.newest < ?)
                  -- Fetching neighbours is a source request like any other,
                  -- and a blocked artist may not cost one.
                  AND NOT {blocked}
                ORDER BY a.id
                LIMIT ?
                """.format(blocked=_blocked_predicate("a")),
                (max(0, int(after_id)), force, cutoff, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_artists_needing_similar(self, ttl_days: int) -> int:
        """How many artists still have missing/stale similar edges — the
        backfill's remaining count. As above, ttl_days <= 0 counts every
        artist."""
        force, cutoff = _similar_staleness(ttl_days)
        with self._ro() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM artists a
                LEFT JOIN (
                    SELECT artist_id, MAX(fetched_at) AS newest
                    FROM artist_similar GROUP BY artist_id
                ) s ON s.artist_id = a.id
                WHERE (? OR s.newest IS NULL OR s.newest < ?)
                  AND NOT {blocked}
                """.format(blocked=_blocked_predicate("a")),
                (force, cutoff),
            ).fetchone()
        return int(row["n"]) if row else 0

    def set_album_files_bulk(
        self, items: list[tuple[int, list[tuple[str, int, float]]]],
    ) -> list[int]:
        """Replace the file manifests of many albums in one write transaction.

        Each item is (album_id, [(relpath, size, mtime), ...]); an album's
        rows are rewritten wholesale (delete + insert) so a file removed on
        disk leaves no orphan. Albums that don't exist are skipped (the batch
        is not aborted) and their ids returned, so the scan can report them
        without losing the albums that did land — mirroring
        set_album_genres_bulk. Batching commits once for the whole list rather
        than paying a WAL fsync per album, which dominates a 600k-track scan."""
        missing: list[int] = []
        with self._tx() as conn:
            for album_id, files in items:
                exists = conn.execute(
                    "SELECT 1 FROM albums WHERE id = ?", (album_id,)
                ).fetchone()
                if exists is None:
                    missing.append(album_id)
                    continue
                conn.execute(
                    "DELETE FROM album_files WHERE album_id = ?", (album_id,)
                )
                if files:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO album_files
                            (album_id, relpath, size, mtime)
                        VALUES (?, ?, ?, ?)
                        """,
                        [(album_id, rel, size, mtime)
                         for rel, size, mtime in files],
                    )
        return missing

    def get_album_files(self, album_id: int) -> list[dict]:
        """One album's file manifest as ``{relpath, size, mtime}`` rows, sorted
        by relpath so the member index is stable (the audition/loose-file
        endpoints select a file by its position in this order). Empty when the
        album has no manifest — the remote backend then degrades that album,
        the local backend falls back to a live walk."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT relpath, size, mtime
                FROM album_files
                WHERE album_id = ?
                ORDER BY relpath
                """,
                (album_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------------
    # On-disk track index (m041) and its FTS5 mirror (m042)
    # ---------------------------------------------------------------------

    def set_album_track_tags_bulk(
        self, items: list[tuple[int, list[tuple]]],
    ) -> list[int]:
        """Replace the track index of many albums in one write transaction.

        Each item is (album_id, [(relpath, title, track_artist, disc_no,
        track_no, duration_s), ...]) and an album's rows are rewritten
        wholesale, so a file removed on disk leaves no stray. Albums that
        don't exist are skipped and their ids returned — the batch is not
        aborted — mirroring set_album_files_bulk and set_album_genres_bulk.
        Batched for the same reason those are: one commit for the list rather
        than a WAL fsync per album.

        DELETE-then-plain-INSERT, never INSERT OR REPLACE. m042's FTS mirror
        is maintained by row triggers, and a REPLACE reuses the row without
        firing the AFTER DELETE trigger unless recursive_triggers is on — the
        index would drift silently.
        """
        missing: list[int] = []
        with self._tx() as conn:
            for album_id, tags in items:
                exists = conn.execute(
                    "SELECT 1 FROM albums WHERE id = ?", (album_id,)
                ).fetchone()
                if exists is None:
                    missing.append(album_id)
                    continue
                conn.execute(
                    "DELETE FROM album_track_tags WHERE album_id = ?",
                    (album_id,),
                )
                if tags:
                    conn.executemany(
                        """
                        INSERT INTO album_track_tags
                            (album_id, relpath, title, track_artist,
                             disc_no, track_no, duration_s)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        [(album_id, rel, title, artist, disc, no, dur)
                         for rel, title, artist, disc, no, dur in tags],
                    )
        return missing

    def get_album_track_tags(self, album_id: int) -> dict[str, dict]:
        """One album's track index keyed by relpath, for the tracks panel.

        A dict rather than a list because the caller joins it onto the file
        manifest, which is the authority on WHICH files exist; this only says
        what is known about them.
        """
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT relpath, title, track_artist, disc_no, track_no,
                       duration_s
                  FROM album_track_tags
                 WHERE album_id = ?
                """,
                (album_id,),
            ).fetchall()
        return {r["relpath"]: dict(r) for r in rows}

    def _similar_artist_ids(self, seed: int) -> list[int]:
        """Ids of the artists similar to `seed`, never `seed` itself (see
        _SIMILAR_ARTIST_IDS_SQL). Any artist row: callers keep to owned
        albums themselves."""
        with self._ro() as conn:
            return [r[0] for r in conn.execute(
                _SIMILAR_ARTIST_IDS_SQL, (seed, seed))]

    def queue_tracks(
        self,
        *,
        album_id: Optional[int] = None,
        artist_id: Optional[int] = None,
        genre: Optional[str] = None,
        similar_to: Optional[int] = None,
        random_albums: int = 0,
        shuffle: bool = False,
        limit: int = 500,
    ) -> list[dict]:
        """Playable tracks for one player seed. Exactly one seed at a time.

        `album_files` is the authority on which files exist; the m041 index
        only says what is known about them. Hence the LEFT JOIN: an album
        nobody has indexed yet still produces a playable queue, just without
        titles or durations — the route fills the title from the filename
        stem.

        Ordered by (disc, track, relpath) with relpath as BOTH the tiebreak
        and the fallback, so an unindexed album comes out in exactly the
        order the tracks panel has always shown. Selection is by relpath
        everywhere, never by this ordinal: re-tagging may change the order
        without changing what any row plays.

        `shuffle` randomises IN THE QUERY, before the LIMIT, and that is why
        it lives here rather than being a random.shuffle over the result. A
        genre with more playable tracks than `limit`, or a discography
        longer than it, would otherwise only ever shuffle the first `limit`
        rows in album-id order — so the later albums could never come up at
        all, and "Shuffle" would draw from the same fixed set every time.

        Owned albums only, and no seed means no rows — never "everything",
        which is the difference between a mis-typed parameter and handing
        someone the entire collection.
        """
        where = ["al.owned = 1"]
        params: list = []
        join = ""
        albums_index = ""
        if album_id is not None:
            where.append("al.id = ?")
            params.append(album_id)
        elif artist_id is not None:
            where.append("al.artist_id = ?")
            params.append(artist_id)
        elif genre is not None:
            # artist_genres is MATERIALIZED, and every reader of it has to
            # rebuild first -- the generation counter starts stale at every
            # startup by design, and a genre-formula knob change invalidates
            # the whole relation. Without this the seed reads an empty or
            # stale table and hands back an empty queue for a genre whose
            # page is visibly full of artists. Called before _ro() because
            # the rebuild takes the write lock.
            self._ensure_artist_genres()
            join = ("JOIN artist_genres ag ON ag.artist_id = al.artist_id "
                    "JOIN genres g ON g.id = ag.genre_id")
            where.append("g.name = ?")
            params.append(genre)
        elif similar_to is not None:
            # Resolved first; see _SIMILAR_ARTIST_IDS_SQL for why.
            similar = self._similar_artist_ids(similar_to)
            if not similar:
                return []
            where.append(
                f"al.artist_id IN ({','.join('?' * len(similar))})")
            params.extend(similar)
            albums_index = _SIMILAR_ALBUMS_INDEX
        elif random_albums > 0:
            where.append(
                "al.id IN (SELECT id FROM albums WHERE owned = 1 "
                "ORDER BY RANDOM() LIMIT ?)")
            params.append(random_albums)
        else:
            return []

        # LOWER() on both sides: the collection holds '.FLAC' as readily as
        # '.flac', and a case-sensitive match would drop those silently.
        ext_clause = " OR ".join(
            ["LOWER(f.relpath) LIKE ?"] * len(PLAYABLE_EXTENSIONS))
        params.extend("%" + e for e in PLAYABLE_EXTENSIONS)
        params.append(limit)
        order = ("RANDOM()" if shuffle else
                 "al.id, COALESCE(t.disc_no, 1), "
                 "COALESCE(t.track_no, 999999), f.relpath")

        sql = f"""
            SELECT al.id        AS album_id,
                   al.artist_id AS artist_id,
                   f.relpath    AS relpath,
                   t.title      AS title,
                   t.duration_s AS duration_s,
                   COALESCE(t.track_artist, ar.name) AS artist,
                   al.title     AS album
              FROM album_files f
              JOIN albums  al {albums_index} ON al.id = f.album_id
              JOIN artists ar ON ar.id = al.artist_id
              {join}
              LEFT JOIN album_track_tags t
                     ON t.album_id = f.album_id AND t.relpath = f.relpath
             WHERE {' AND '.join(where)}
               AND ({ext_clause})
             ORDER BY {order}
             LIMIT ?
        """
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def next_owned_album(self, album_id: int,
                         exclude: Iterable[int] = ()) -> Optional[int]:
        """The owned album auto-continue plays after `album_id` (spec
        2026-09-24 §2.1), or None when nothing qualifies.

        1. The same artist's next owned album in the artist page's year
           order (album_year_sort_key -- in Python, see there). No wrap.
        2. A random owned album by a similar artist, never the anchor's.
        3. A random owned album.

        `exclude` (the albums the player already holds) and the anchor
        itself are never returned. An anchor that no longer exists skips
        straight to step 3.
        """
        skip = {int(x) for x in exclude}
        skip.add(album_id)
        anchor = self.get_album(album_id)
        if anchor is not None:
            key = album_year_sort_key(anchor)
            later = sorted(
                (a for a in self.get_albums_for_artist(
                    anchor["artist_id"], owned_only=True)
                 if a["id"] not in skip and album_year_sort_key(a) > key),
                key=album_year_sort_key)
            if later:
                return int(later[0]["id"])
        marks = ",".join("?" * len(skip))
        similar = (self._similar_artist_ids(anchor["artist_id"])
                   if anchor is not None else [])
        with self._ro() as conn:
            if similar:
                row = conn.execute(
                    f"SELECT id FROM albums {_SIMILAR_ALBUMS_INDEX}"
                    f" WHERE artist_id IN ({','.join('?' * len(similar))})"
                    f"   AND owned = 1 AND id NOT IN ({marks})"
                    " ORDER BY RANDOM() LIMIT 1",
                    [*similar, *skip],
                ).fetchone()
                if row is not None:
                    return int(row[0])
            row = conn.execute(
                f"SELECT id FROM albums WHERE owned = 1 AND id NOT IN ({marks})"
                " ORDER BY RANDOM() LIMIT 1",
                list(skip),
            ).fetchone()
        return int(row[0]) if row is not None else None

    def get_album_track_tags_bulk(
        self, album_ids: list[int]
    ) -> dict[int, dict[str, dict]]:
        """The track index for many albums at once, {album_id: {relpath: row}}.

        The expand-all path renders a whole page of albums, so the
        per-album accessor would be one query per row — the same reason
        get_tracks_for_albums exists beside get_album_tracks.
        """
        out: dict[int, dict[str, dict]] = {aid: {} for aid in album_ids}
        if not album_ids:
            return out
        # Chunked: SQLite's default SQLITE_MAX_VARIABLE_NUMBER is 999 on
        # older builds, and a page of albums can exceed that.
        with self._ro() as conn:
            for start in range(0, len(album_ids), 500):
                chunk = album_ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"""
                    SELECT album_id, relpath, title, track_artist, disc_no,
                           track_no, duration_s
                      FROM album_track_tags
                     WHERE album_id IN ({marks})
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    out[r["album_id"]][r["relpath"]] = dict(r)
        return out

    def search_tracks(self, query: str, *, limit: int = 10) -> list[dict]:
        """Tracks matching `query`, for the topbar search's Tracks section.

        Owned albums only, and joined to `album_files` so a tag row whose
        file has since gone is invisible (spec §3.2: no cascade, no eager
        delete).

        The capped-candidates shape is copied from search_catalogue and is
        not optional: `ORDER BY bm25(...)` has no early termination, so an
        unbounded ordering costs time proportional to the match set. Measured
        2026-09-21 at 816k index rows: 19 ms capped against 205 ms unbounded.
        Taking a bounded slice first and ranking only that bounds the work
        for any term, at the cost of ranking the best of the first
        _SEARCH_CANDIDATES matches by rowid rather than the best overall.
        """
        match = self._fts_query(query)
        if not match:
            return []
        with self._ro() as conn:
            rows = conn.execute(
                """
                WITH candidates AS (
                    SELECT rowid AS tag_rowid,
                           bm25(track_search) AS score
                      FROM track_search
                     WHERE track_search MATCH ?
                     LIMIT ?
                )
                SELECT t.album_id     AS album_id,
                       al.artist_id   AS artist_id,
                       t.relpath      AS relpath,
                       t.title        AS title,
                       t.track_artist AS track_artist,
                       t.duration_s   AS duration_s,
                       al.title       AS album_title,
                       ar.name        AS artist_name
                  FROM candidates c
                  JOIN album_track_tags t  ON t.rowid = c.tag_rowid
                  JOIN albums  al ON al.id = t.album_id
                  JOIN artists ar ON ar.id = al.artist_id
                  JOIN album_files f
                    ON f.album_id = t.album_id AND f.relpath = t.relpath
                 WHERE al.owned = 1
                 ORDER BY c.score, t.album_id, t.relpath
                 LIMIT ?
                """,
                (match, _SEARCH_CANDIDATES, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------------
    # Scan signature cache (m040)
    # ---------------------------------------------------------------------

    def get_scan_signatures(self, root_key: str,
                            artist_dirs: Optional[list] = None) -> dict:
        """Every cached album signature for one collection, by album relpath.

        Values come back as TUPLES, matching what collectioninv.album_signature
        produces, because the caller compares them directly to decide whether
        an album changed. A list would never compare equal and --incremental
        would silently stop skipping anything -- no error, just a full scan
        every run, for ever.

        `artist_dirs` limits it to the albums under those top-level folders,
        for a targeted scan that would otherwise load the whole table (~70k
        rows) to use a handful. Each folder is a primary-key range: every
        relpath under `A/` sorts between `A/` and `A0` ('0' follows '/').
        """
        with self._ro() as conn:
            if artist_dirs is None:
                rows = conn.execute(
                    """
                    SELECT album_relpath, file_count, total_size, newest_mtime
                    FROM album_scan_signatures
                    WHERE root_key = ?
                    """,
                    (root_key,),
                ).fetchall()
            else:
                rows = []
                for artist in artist_dirs:
                    rows.extend(conn.execute(
                        """
                        SELECT album_relpath, file_count, total_size,
                               newest_mtime
                        FROM album_scan_signatures
                        WHERE root_key = ?
                          AND album_relpath >= ? AND album_relpath < ?
                        """,
                        (root_key, artist + "/", artist + "0"),
                    ).fetchall())
        return {
            r["album_relpath"]:
                (r["file_count"], r["total_size"], r["newest_mtime"])
            for r in rows
        }

    def set_scan_signatures(
        self, root_key: str, entries: list,
    ) -> None:
        """Record album signatures for one collection, in one transaction.

        Each entry is (album_relpath, (file_count, total_size, newest_mtime)).
        Batched for the same reason set_album_files_bulk is: a 600k-track scan
        pays a WAL fsync per commit, and per-album commits dominate the run.

        ONLY directories that actually matched should be passed here. A folder
        that matched no album row must stay uncached so the next run retries it
        (retry-on-no-match) -- and a run that could not reach the collection
        must write nothing at all, or it teaches the cache to skip folders it
        never looked at.
        """
        if not entries:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO album_scan_signatures
                    (root_key, album_relpath,
                     file_count, total_size, newest_mtime, scanned_at)
                VALUES (?, ?, ?, ?, ?, datetime('now'))
                """,
                [(root_key, relpath, sig[0], sig[1], sig[2])
                 for relpath, sig in entries],
            )

    def forget_scan_signatures(self, root_key: str, relpaths: list) -> None:
        """Drop the cached signature of each album in `relpaths`, so the
        next incremental scan sends none for it and reads it in full.

        The scan uses this for an album the agent stubbed at a signature
        the cache disagrees with. Leaving the entry in place would resend
        the same signature, get the same stub and refuse it again on every
        run, for ever."""
        if not relpaths:
            return
        with self._tx() as conn:
            conn.executemany(
                "DELETE FROM album_scan_signatures "
                "WHERE root_key = ? AND album_relpath = ?",
                [(root_key, rel) for rel in relpaths],
            )

    def clear_scan_signatures(self, root_key: str) -> None:
        """Forget one collection's cache, forcing the next scan to be full."""
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM album_scan_signatures WHERE root_key = ?",
                (root_key,),
            )

    def get_all_genres(self) -> list[dict]:
        """Genres that are actually in use, for the genres subpage / filter.

        Each row is ``{id, name, artist_count}`` — artist_count is how many
        distinct artists have this as an *aggregated* genre (clears the share
        rule in ``_ARTIST_GENRE_PAIRS_SQL``), so the count matches the artists
        the filter actually returns. A genre that is only ever a one-off (never
        qualifies for any artist) drops off the list entirely.

        Cached: this is rendered on every library page, but its inputs only
        change on set_album_genres / remove_artist, which invalidate the
        cache. A shallow copy is returned so a caller can't mutate the
        cached list itself."""
        cached = self._genre_cache
        if cached is not None:
            return list(cached)
        self._ensure_artist_genres()
        with self._ro() as conn:
            # artist_genres pairs are unique (composite PK), so COUNT(*) per
            # genre is the distinct-artist tally.
            rows = conn.execute(
                """
                SELECT g.id AS id, g.name AS name,
                       COUNT(*) AS artist_count
                FROM genres g
                JOIN artist_genres ag ON ag.genre_id = g.id
                GROUP BY g.id
                ORDER BY g.name COLLATE NOCASE
                """
            ).fetchall()
            result = [dict(r) for r in rows]
        self._genre_cache = result
        return list(result)

    def get_genres_for_artist(self, artist_id: int) -> list[dict]:
        """One artist's aggregated genres ([{id, name}], name-sorted) — the
        genres that clear the share rule in ``_ARTIST_GENRE_PAIRS_SQL``, the
        same set shown on the library rows and matched by the genre filter."""
        self._ensure_artist_genres()
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT g.id AS id, g.name AS name
                FROM artist_genres ag
                JOIN genres g ON g.id = ag.genre_id
                WHERE ag.artist_id = ?
                ORDER BY g.name COLLATE NOCASE
                """,
                (artist_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_genres_for_album(self, album_id: int) -> list[dict]:
        """Genres ([{id, name}], name-sorted) tagged on one album."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT g.id AS id, g.name AS name
                FROM album_genres ag
                JOIN genres g ON g.id = ag.genre_id
                WHERE ag.album_id = ?
                ORDER BY g.name COLLATE NOCASE
                """,
                (album_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Settings (key/value)
    # ------------------------------------------------------------------

    def get_setting(self, key: str) -> Optional[str]:
        cache = self._settings_value_cache
        if key in cache:
            return cache[key]
        with self._ro() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            value = row["value"] if row else None
        cache[key] = value
        return value

    def set_setting(self, key: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _now()),
            )
        self._invalidate_settings_caches()

    def delete_setting(self, key: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        self._invalidate_settings_caches()

    def _invalidate_settings_caches(self) -> None:
        """A settings write may have changed the genre-formula knobs, which
        feed the cached params, every cached aggregation built from them, and
        the materialized artist_genres table — drop/stale all of them
        unconditionally (writes are rare, recompute is cheap) rather than
        pattern-matching on the key."""
        self._genre_params_cache = None
        self._genre_cache = None
        self._artist_genres_gen += 1
        # Drop cached settings reads (atomic swap, not .clear(), so a
        # concurrent reader either sees the old full dict or the new empty
        # one — never a half-cleared one).
        self._settings_value_cache = {}

    # ------------------------------------------------------------------
    # Users (accounts + permission roles)
    # ------------------------------------------------------------------

    def get_user(self, user_id: int) -> Optional[dict]:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[dict]:
        """Look up by username, case-insensitively (the column is NOCASE)."""
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY username COLLATE NOCASE"
            ).fetchall()
            return [dict(r) for r in rows]

    def count_users(self) -> int:
        with self._ro() as conn:
            return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def count_admins(self) -> int:
        """Admin headcount — callers use it to refuse removing the last one."""
        with self._ro() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = ?", ("admin",)
            ).fetchone()[0]

    def count_enabled_admins(self) -> int:
        """Count admins that can still actually sign in (role=admin AND not
        disabled). The delete/demote/disable guards use this so a disabled
        admin can't mask the last *usable* one — leaving no one able to
        administer the instance."""
        with self._ro() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = ? AND disabled = 0",
                ("admin",),
            ).fetchone()[0]

    def get_user_by_login(self, identifier: str) -> Optional[dict]:
        """Look up by username first, then by email (both NOCASE). A username
        always beats an email that happens to spell the same."""
        user = self.get_user_by_username(identifier)
        if user is not None:
            return user
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ? COLLATE NOCASE",
                (identifier,),
            ).fetchone()
            return dict(row) if row else None

    def create_user(
        self, username: str, password_hash: str, role: str, name: str,
        *, email: Optional[str] = None, temporary: bool = False,
    ) -> int:
        """Insert a user and return its id. Raises sqlite3.IntegrityError if
        the username (or email, case-insensitively) already exists.
        `temporary` marks the password as one the user must replace."""
        now = _now()
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO users (username, password_hash, role, name,
                                   created_at, email, must_change_password,
                                   temp_password_set_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (username, password_hash, role, name, now, email,
                 1 if temporary else 0, now if temporary else None),
            )
            return int(cur.lastrowid)

    @staticmethod
    def _invalidate_reset_tokens(conn, user_id: int, now: float) -> None:
        """Retire the user's unused tokens. Rows stay (used_at is set), so the
        per-hour issue count survives."""
        conn.execute(
            "UPDATE password_reset_tokens SET used_at = ? "
            "WHERE user_id = ? AND used_at IS NULL",
            (now, user_id),
        )

    def _write_password(self, conn, user_id: int, password_hash: str,
                        temporary: bool, *,
                        now: Optional[float] = None) -> None:
        """Write the password and spend every unused reset token of the
        account (stamped `now`, default the current time) -- including the
        one consume_reset_token is spending."""
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = ?, "
            "temp_password_set_at = ? WHERE id = ?",
            (password_hash, 1 if temporary else 0,
             _now() if temporary else None, user_id),
        )
        self._invalidate_reset_tokens(
            conn, user_id, time.time() if now is None else now)

    def update_user_password(self, user_id: int, password_hash: str,
                             *, temporary: bool = False) -> None:
        """The only way a password gets written. Any outstanding reset link
        dies in the same transaction."""
        with self._tx() as conn:
            self._write_password(conn, user_id, password_hash, temporary)

    def update_user_email(self, user_id: int, email: Optional[str]) -> None:
        """Store the email as given (callers normalise). Raises
        sqlite3.IntegrityError on a case-insensitive duplicate. A real change
        (compared case-insensitively) retires any pending reset link: it was
        mailed to the old address."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT email FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            conn.execute(
                "UPDATE users SET email = ? WHERE id = ?", (email, user_id)
            )
            old = row["email"] if row is not None else None
            if (old or "").lower() != (email or "").lower():
                self._invalidate_reset_tokens(conn, user_id, time.time())

    def issue_reset_token(self, user_id: int, token_hash: str, *,
                          ttl_seconds: int = 3600, max_per_hour: int = 3,
                          now: Optional[float] = None) -> bool:
        """Store a new reset token. False (nothing written) when the user
        already has `max_per_hour` tokens created within the last hour."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            recent = conn.execute(
                "SELECT COUNT(*) FROM password_reset_tokens "
                "WHERE user_id = ? AND created_at > ?",
                (user_id, now - 3600),
            ).fetchone()[0]
            if recent >= max_per_hour:
                return False
            self._invalidate_reset_tokens(conn, user_id, now)
            conn.execute(
                "INSERT INTO password_reset_tokens "
                "(user_id, token_hash, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, token_hash, now, now + ttl_seconds),
            )
            conn.execute(
                "DELETE FROM password_reset_tokens WHERE created_at < ?",
                (now - 86400,),
            )
            return True

    def get_valid_reset_token(self, token_hash: str, *,
                              now: Optional[float] = None) -> Optional[dict]:
        """The token row, only if unused and unexpired."""
        now = time.time() if now is None else now
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM password_reset_tokens "
                "WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
                (token_hash, now),
            ).fetchone()
            return dict(row) if row else None

    def consume_reset_token(self, token_hash: str, password_hash: str, *,
                            allowed_roles: Iterable[str],
                            now: Optional[float] = None) -> Optional[int]:
        """Atomically spend a token and set the (non-temporary) password.
        Returns the user id, or None when the token is not valid -- unused,
        unexpired, AND its account enabled with a role in `allowed_roles`,
        all read in the same write transaction as the spend, so a disable or
        a role change can't slip between a caller's check and the write.
        A refusal on the account leaves the token as it was."""
        now = time.time() if now is None else now
        roles = list(allowed_roles)
        if not roles:
            return None
        marks = ", ".join("?" * len(roles))
        with self._tx() as conn:
            row = conn.execute(
                "SELECT t.id, t.user_id FROM password_reset_tokens t "
                "JOIN users u ON u.id = t.user_id "
                "WHERE t.token_hash = ? AND t.used_at IS NULL "
                "AND t.expires_at > ? AND u.disabled = 0 "
                f"AND u.role IN ({marks})",
                (token_hash, now, *roles),
            ).fetchone()
            if row is None:
                return None
            # Spends this token too: _write_password marks every unused
            # token of the account used.
            self._write_password(conn, row["user_id"], password_hash, False,
                                 now=now)
            return int(row["user_id"])

    def update_user_username(self, user_id: int, username: str) -> None:
        """Rename a user's login handle. Raises sqlite3.IntegrityError if the
        username is already taken (UNIQUE COLLATE NOCASE)."""
        with self._tx() as conn:
            conn.execute(
                "UPDATE users SET username = ? WHERE id = ?", (username, user_id)
            )

    @staticmethod
    def _guard_last_admin(conn, user_id: int) -> None:
        """Raise LastAdminError if `user_id` is the only enabled admin.

        Called inside the write transaction of every change that can take an
        admin away (demote, disable, delete), because the callers used to count
        first and write second: two admins demoting each other at once both
        passed the count and left none. _tx holds the global write lock, so
        here the read and the write cannot interleave with another writer.

        Fires only for an ENABLED admin. The callers' old guard fired for any
        admin, so a disabled admin could not be deleted or demoted while one
        other admin remained -- "can't delete the only admin", about an
        account that could not sign in anyway.
        """
        row = conn.execute(
            "SELECT role, disabled FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None or row["role"] != "admin" or row["disabled"]:
            return
        enabled = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0"
        ).fetchone()[0]
        if enabled <= 1:
            raise LastAdminError(user_id)

    def update_user_role(self, user_id: int, role: str) -> None:
        """Raises LastAdminError when demoting the only enabled admin. A real
        role change retires any pending reset link (whether the account may
        reset by email at all depends on its role)."""
        with self._tx() as conn:
            if role != "admin":
                self._guard_last_admin(conn, user_id)
            row = conn.execute(
                "SELECT role FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            conn.execute(
                "UPDATE users SET role = ? WHERE id = ?", (role, user_id)
            )
            if row is not None and row["role"] != role:
                self._invalidate_reset_tokens(conn, user_id, time.time())

    def update_user_name(self, user_id: int, name: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE users SET name = ? WHERE id = ?", (name, user_id)
            )

    def set_user_disabled(self, user_id: int, disabled: bool) -> None:
        """Suspend (disabled=True) or restore (False) an account. Suspended
        accounts can't log in and have their live sessions revoked on the next
        request; nothing else about the row changes. Raises LastAdminError
        when suspending the only enabled admin. Suspending also retires any
        pending reset link, so re-enabling never revives one."""
        with self._tx() as conn:
            if disabled:
                self._guard_last_admin(conn, user_id)
            conn.execute(
                "UPDATE users SET disabled = ? WHERE id = ?",
                (1 if disabled else 0, user_id),
            )
            if disabled:
                self._invalidate_reset_tokens(conn, user_id, time.time())

    def delete_user(self, user_id: int) -> None:
        """Raises LastAdminError when deleting the only enabled admin."""
        with self._tx() as conn:
            self._guard_last_admin(conn, user_id)
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    # ------------------------------------------------------------------
    # Player state (m044): one opaque JSON document per user
    # ------------------------------------------------------------------

    def get_player_state(self, user_id: int) -> Optional[dict]:
        """The user's saved player state, or None when they have none.

        `state` is None when the stored JSON does not parse -- a corrupt row
        must read as "nothing saved", never as a 500 on every page load.
        """
        with self._ro() as conn:
            row = conn.execute(
                "SELECT state_json, position_s, revision, updated_at "
                "  FROM player_state WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            state = json.loads(row["state_json"])
        except ValueError:
            state = None
        return {"state": state, "position_s": row["position_s"],
                "revision": row["revision"], "updated_at": row["updated_at"]}

    def save_player_state(self, user_id: int, state: dict,
                          position_s: float = 0.0) -> int:
        """Replace the user's state and return its new revision.

        A queue save always wins -- last write wins across tabs and devices
        (spec §4.4) -- and always bumps the revision, which is what lets
        save_player_position refuse a stale tab's heartbeat.
        """
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO player_state
                    (user_id, state_json, position_s, revision, updated_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    state_json = excluded.state_json,
                    position_s = excluded.position_s,
                    revision   = player_state.revision + 1,
                    updated_at = excluded.updated_at
                """,
                (user_id, json.dumps(state, separators=(",", ":")),
                 float(position_s), _now()),
            )
            return int(conn.execute(
                "SELECT revision FROM player_state WHERE user_id = ?",
                (user_id,),
            ).fetchone()[0])

    def save_player_position(self, user_id: int, revision: int, index: int,
                             position_s: float) -> bool:
        """Write the playing index and position, IF `revision` is current.

        Returns False, writing nothing, when the user has no row, when
        another save has bumped the revision since the caller last saw it,
        or when `index` is not a slot in the stored queue. The revision does
        not move: a position is not a queue change.
        """
        with self._tx() as conn:
            row = conn.execute(
                "SELECT state_json, revision FROM player_state "
                " WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None or row["revision"] != revision:
                return False
            try:
                state = json.loads(row["state_json"])
            except ValueError:
                return False
            if not 0 <= index < len(state.get("queue") or []):
                return False
            state["index"] = index
            conn.execute(
                "UPDATE player_state SET state_json = ?, position_s = ?, "
                "       updated_at = ? WHERE user_id = ?",
                (json.dumps(state, separators=(",", ":")), float(position_s),
                 _now(), user_id),
            )
            return True

    # ------------------------------------------------------------------
    # Download activity log (who downloaded what, how much, from where)
    # ------------------------------------------------------------------

    def start_download_log(
        self,
        *,
        user_id: Optional[int],
        username: str,
        role: str,
        ip: str,
        user_agent: str,
        kind: str,
        target_id: int,
        title: str,
        file_count: int,
        planned_bytes: int,
    ) -> int:
        """Record the start of a download and return the row id. The row is
        closed out by finish_download_log when the stream ends. username/title
        are snapshots so the row survives the user or album being deleted."""
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO download_log
                    (user_id, username, role, ip, user_agent, kind, target_id,
                     title, file_count, planned_bytes, bytes_sent, status,
                     started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'started', ?)
                """,
                (user_id, username, role, ip, user_agent, kind, target_id,
                 title, file_count, planned_bytes, _now()),
            )
            return int(cur.lastrowid)

    def finish_download_log(
        self, log_id: int, bytes_sent: int, status: str,
        ended_at: Optional[str] = None,
    ) -> None:
        """Close out a download_log row with the actual bytes delivered and
        the final disposition (completed | aborted | error). `ended_at` is
        when the stream ended, in _now()'s format; it defaults to now, and
        differs from it when the write was deferred (web._stream_done_queue).
        """
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE download_log
                SET bytes_sent = ?, status = ?, finished_at = ?
                WHERE id = ?
                """,
                (bytes_sent, status, ended_at or _now(), log_id),
            )

    def add_download_log_bytes(
        self, log_id: int, extra: int, status: str,
        ended_at: Optional[str] = None,
    ) -> bool:
        """Add `extra` bytes to an open row rather than opening another one.

        For the audition stream, where one track is many HTTP requests: the
        browser re-requests with a Range on every seek, so a player skipping
        an album would write a row per skip plus a row per scrub and bury
        the account-sharing monitor's signal in its own noise.

        The monitor reads GB-per-user, so the total stays exact. What it
        loses is the ability to count individual Range requests, which it
        never used.

        **Returns False when the row is gone**, and the caller must react
        rather than shrug: :meth:`prune_download_log` deletes rows past the
        retention window, so a caller holding an id across that sweep would
        otherwise accumulate into nothing and silently lose the bytes from
        the audit log — the opposite of what this log is for.

        The row's status and finished_at describe the request that ENDED
        last. `ended_at` (when this request's stream ended, in _now()'s
        format; defaults to now) is what orders them: an aborted stream's
        write is deferred to a writer thread, so it can land after a later
        request's, and must not overwrite that. The bytes always add.
        """
        ended = ended_at or _now()
        with self._tx() as conn:
            # Every SET expression reads the row's OLD values, so both CASEs
            # compare against the finished_at stored before this write.
            cur = conn.execute(
                """
                UPDATE download_log
                   SET bytes_sent  = bytes_sent + ?,
                       status      = CASE WHEN finished_at IS NULL
                                           OR finished_at <= ?
                                          THEN ? ELSE status END,
                       finished_at = CASE WHEN finished_at IS NULL
                                           OR finished_at <= ?
                                          THEN ? ELSE finished_at END
                 WHERE id = ?
                """,
                (extra, ended, status, ended, ended, log_id),
            )
            return cur.rowcount > 0

    def list_download_log(
        self,
        *,
        limit: int = 500,
        offset: int = 0,
        user_id: Optional[int] = None,
        since: Optional[str] = None,
    ) -> list[dict]:
        """Newest-first download rows, optionally filtered to one user and/or
        to rows started at or after the ISO timestamp `since`."""
        clauses: list[str] = []
        params: list = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if since is not None:
            clauses.append("started_at >= ?")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM download_log
                {where}
                ORDER BY started_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def download_log_ip_summary(
        self, *, since: Optional[str] = None
    ) -> list[dict]:
        """Per-account rollup for spotting account sharing: distinct IP count,
        download count, and total bytes delivered, busiest accounts first.
        Restricted to rows started at or after `since` when given.

        Rows with a NULL user_id (deleted accounts — FK SET NULL — and keyless
        API callers) are grouped by their username snapshot rather than fused
        into one bucket: merging two deleted users' histories would combine
        their IP sets into a single row under one arbitrary name — a false
        account-sharing flag."""
        where = "WHERE started_at >= ?" if since is not None else ""
        params: list = [since] if since is not None else []
        with self._ro() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    user_id,
                    MAX(username)                AS username,
                    COUNT(DISTINCT ip)           AS distinct_ips,
                    COUNT(*)                     AS download_count,
                    COALESCE(SUM(bytes_sent), 0) AS total_bytes
                FROM download_log
                {where}
                GROUP BY user_id,
                         CASE WHEN user_id IS NULL THEN username ELSE '' END
                ORDER BY distinct_ips DESC, total_bytes DESC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def abort_stale_download_logs(self) -> int:
        """Close out rows left in 'started' by a crash or restart; return the
        count. A stream's finish callback never ran, so the row would show as
        in-flight forever. Safe to call at startup only: seekr runs a single
        worker (Dockerfile pins --workers 1), so a fresh process can have no
        live streams — anything still 'started' is from a dead one. bytes_sent
        keeps its last recorded value (0 — per-chunk counts are only written
        at finish)."""
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE download_log
                SET status = 'aborted', finished_at = ?
                WHERE status = 'started'
                """,
                (_now(),),
            )
            return cur.rowcount

    def prune_download_log(self, days: int) -> int:
        """Delete download rows started more than `days` ago; return the count
        removed. A non-positive `days` is a no-op (retain everything)."""
        if days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM download_log WHERE started_at < ?", (cutoff,)
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # Tracks
    # ------------------------------------------------------------------

    def get_album_tracks(self, album_id: int) -> list[dict]:
        """Return one album's tracks grouped by medium, in the same
        {mediumNumber, tracks: [{title, ...}]} shape that
        _hydrate_albums_with_tracks produces for the list views."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT medium_number, position, title, duration_s
                FROM tracks
                WHERE album_id = ?
                ORDER BY medium_number, position
                """,
                (album_id,),
            ).fetchall()

        media: dict[int, list] = {}
        for tr in rows:
            mn = tr["medium_number"]
            media.setdefault(mn, []).append({
                "title": tr["title"],
                "albumId": album_id,
                "mediumNumber": mn,
                "durationSeconds": tr["duration_s"],
            })
        return [
            {"mediumNumber": mn, "tracks": media[mn]}
            for mn in sorted(media)
        ]

    def save_tracks(self, album_id: int, tracks: list[dict]) -> bool:
        """Replace all tracks for an album and stamp tracks_synced_at.
        Returns False, writing nothing, when the album no longer exists.

        Positions are renumbered per medium when the source produced
        duplicate or non-positive positions. This is a safety net for
        ALL sources: the unique key on (album_id, medium_number,
        position) would otherwise let a plain INSERT collide. The
        MusicBrainz and Deezer parsers emit position=0 for unparseable
        values and do no per-medium renumbering of their own, so without
        this guard a colliding track would be silently lost.

        Renumbering preserves input order and only kicks in for a medium
        that actually has a collision or a non-positive position — a
        clean tracklist keeps its source positions verbatim.

        `duration_s` is read with `.get`, not indexed: it arrives from three
        call sites and one of them predating the key must store NULL rather
        than raise. NULL is also what an absent duration MEANS — 0 is a
        duration, and would compare equal to every other missing one (m029).
        """
        # Group by medium, preserving input order within each medium.
        by_medium: dict[int, list[dict]] = {}
        for t in tracks:
            by_medium.setdefault(t["medium_number"], []).append(t)

        normalized: list[tuple] = []
        for medium, items in by_medium.items():
            positions = [t["position"] for t in items]
            needs_renumber = (
                len(positions) != len(set(positions))
                or any(p <= 0 for p in positions)
            )
            for i, t in enumerate(items, start=1):
                pos = i if needs_renumber else t["position"]
                normalized.append((album_id, medium, pos, t["title"],
                                   t.get("duration_s")))

        with self._tx() as conn:
            # The album can be gone by the time its tracks arrive: a twin
            # artist's sync dedupes across same-named artists and may merge
            # this row away while its tracklist was being fetched. Inserting
            # anyway fails the foreign key, which surfaced as a "track fetch
            # failed" traceback blaming the source.
            if conn.execute("SELECT 1 FROM albums WHERE id = ?",
                            (album_id,)).fetchone() is None:
                return False
            conn.execute("DELETE FROM tracks WHERE album_id = ?", (album_id,))
            if normalized:
                conn.executemany(
                    """
                    INSERT INTO tracks
                        (album_id, medium_number, position, title, duration_s)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    normalized,
                )
            now = _now()
            conn.execute(
                "UPDATE albums SET tracks_synced_at = ?, updated_at = ? "
                "WHERE id = ?",
                (now, now, album_id),
            )
        return True

    def update_album_source_id(
        self,
        album_id: int,
        column: str,
        value,
    ) -> None:
        valid = {
            "discogs_master_id", "discogs_release_id",
            "mb_release_group_id", "deezer_album_id",
        }
        if column not in valid:
            raise ValueError(f"invalid column: {column}")
        with self._tx() as conn:
            conn.execute(
                f"UPDATE albums SET {column} = ?, updated_at = ? WHERE id = ?",
                (value, _now(), album_id),
            )

    # ------------------------------------------------------------------
    # Cross-source album dedup
    #
    # Two sources can spell the same release differently ("Splitting The
    # Atom" vs "Splitting The Atom EP"), so the (artist_id, normalized_title)
    # key lets both land as rows. Once their tracklists prove identical (see
    # dedupe.py for the merge rule), the rows are collapsed into one and each
    # merged-away title is recorded in album_aliases so a future sync's upsert
    # redirects it instead of re-creating the duplicate.
    # ------------------------------------------------------------------

    # A cross-row merge needs a shared release at least this deep to prove the
    # two rows are one artist. What it must exclude is the one-track release,
    # whose signature is just the single's title: the tracklist test degenerates
    # there and only the title gate is left, and two genuinely different
    # same-named artists can each have a single of the same name. Measured on
    # the operator's library: 11 same-named pairs share nothing but one-track
    # singles, and 54 of 171 pairs are genuinely distinct artists.
    #
    # Two is the operator's setting. It keeps the pairs whose deepest shared
    # release is 2-3 tracks (14 of them) — two tracks in the same order under
    # the same normalized titles is still a real fingerprint, just a shorter
    # one. Raising it to 4 drops those 14 pairs; the one-track exclusion, which
    # is the part that actually guards against distinct namesakes, holds at any
    # value above 1.
    _PAIR_PROOF_MIN_TRACKS = 2

    @staticmethod
    def _same_named_artist_ids(
        conn: sqlite3.Connection, artist_id: int,
    ) -> list[int]:
        """`artist_id` plus every other row sharing its normalized name.

        MusicBrainz carries duplicate entities for one artist and the discovery
        importers add them by MBID, so a library accumulates same-named twins
        whose catalogues overlap. Rows with a blank normalized_name are excluded
        rather than collapsed into one pseudo-artist (a few production rows
        predate the column being populated).
        """
        row = conn.execute(
            "SELECT normalized_name FROM artists WHERE id = ?", (artist_id,),
        ).fetchone()
        if row is None or not (row["normalized_name"] or "").strip():
            return [artist_id]
        return [
            r["id"] for r in conn.execute(
                "SELECT id FROM artists WHERE normalized_name = ?"
                " ORDER BY id", (row["normalized_name"],),
            )
        ]

    def _drop_unproven_partners(
        self,
        conn: sqlite3.Connection,
        artist_id: int,
        album_rows: list,
    ) -> list:
        """Keep only the same-named rows that share a *substantial* release
        with `artist_id`, plus `artist_id`'s own albums.

        Identical tracklists prove two rows hold the same release; they prove
        the two rows are the same ARTIST only when the tracklist is long enough
        to be a fingerprint. So each partner row must earn its place once, with
        a shared release of at least _PAIR_PROOF_MIN_TRACKS tracks. After that
        its singles merge on the ordinary rule. A partner that shares nothing
        but one-track singles is dropped: the pair may well be two different
        artists who each released a song of the same name.

        Proof is per pair, and deliberately not transitive — a deep match with
        one twin says nothing about a third row.
        """
        by_artist: dict[int, list] = {}
        for r in album_rows:
            by_artist.setdefault(r["artist_id"], []).append(r)
        anchor = by_artist.get(artist_id, [])
        if not anchor or len(by_artist) < 2:
            return album_rows

        ids = [r["id"] for r in album_rows]
        tracks: dict[int, list] = {i: [] for i in ids}
        ph = ",".join("?" * len(ids))
        for t in conn.execute(
            f"""
            SELECT album_id, medium_number, position, title
            FROM tracks WHERE album_id IN ({ph})
            """,
            ids,
        ):
            tracks[t["album_id"]].append(dict(t))

        def deep_sig(row):
            sig = dedupe.track_signature(tracks[row["id"]])
            return sig if len(sig) >= self._PAIR_PROOF_MIN_TRACKS else None

        anchor_deep: dict[tuple, list] = {}
        for r in anchor:
            sig = deep_sig(r)
            if sig:
                anchor_deep.setdefault(sig, []).append(r)

        kept = list(anchor)
        for other, rows in by_artist.items():
            if other == artist_id:
                continue
            proven = any(
                (sig := deep_sig(r)) in anchor_deep
                and any(dedupe.titles_match(r["title"], a["title"])
                        for a in anchor_deep[sig])
                for r in rows
            )
            if proven:
                kept.extend(rows)
            else:
                log.debug(
                    "dedupe: artist %d shares no %d+ track release with "
                    "same-named artist %d — not pairing them",
                    artist_id, self._PAIR_PROOF_MIN_TRACKS, other,
                )
        return kept

    def dedupe_artist(
        self, artist_id: int, *, dry_run: bool = False,
        across_same_named: bool = False,
    ) -> list[dict]:
        """Find and (unless dry_run) merge same-release duplicate albums for
        one artist.

        Only albums whose tracks are synced participate — the merge rule
        compares tracklists. Returns one plan dict per duplicate cluster:
        ``{"survivor": <album dict>, "victims": [<album dict>, ...],
        "tracks": <int>}``. With ``dry_run`` the DB is untouched and the plans
        are purely advisory (what the cleanup script prints for review).

        Safe to call after every track sync: when no cluster is found it does a
        single tracks read and returns ``[]``.

        With ``across_same_named`` the candidate pool widens to every artist row
        sharing this one's normalized name. That is what catches the same
        release held under a same-named twin — the largest identified cause of
        albums the collection owns still reading ``owned = 0``, and therefore of
        albums being re-wanted and re-downloaded. It stays sound even when the
        two rows are genuinely different artists, because the merge rule tests
        the *release* (identical tracklist plus a title match), not the artist;
        merging the artist rows themselves would not be sound, since a third of
        same-named pairs share no release at all.
        """
        with self._ro() as conn:
            artist_ids = (
                self._same_named_artist_ids(conn, artist_id)
                if across_same_named else [artist_id]
            )
            ph = ",".join("?" * len(artist_ids))
            album_rows = conn.execute(
                f"""
                SELECT * FROM albums
                WHERE artist_id IN ({ph}) AND tracks_synced_at IS NOT NULL
                """,
                artist_ids,
            ).fetchall()
            catalogue: dict[int, int] = {}
            if len(artist_ids) > 1:
                album_rows = self._drop_unproven_partners(
                    conn, artist_id, album_rows)
                # Full catalogue size per row (not just the track-synced albums
                # above) — the tie-break below keeps a cluster on whichever row
                # actually holds the artist's catalogue.
                catalogue = {
                    r["artist_id"]: r["n"] for r in conn.execute(
                        f"SELECT artist_id, count(*) AS n FROM albums"
                        f" WHERE artist_id IN ({ph}) GROUP BY artist_id",
                        artist_ids,
                    )
                }
            if len(album_rows) < 2:
                return []
            albums = {r["id"]: dict(r) for r in album_rows}
            for a in albums.values():
                a["tracks"] = []
            placeholders = ",".join("?" * len(albums))
            for t in conn.execute(
                f"""
                SELECT album_id, medium_number, position, title
                FROM tracks WHERE album_id IN ({placeholders})
                """,
                list(albums),
            ).fetchall():
                albums[t["album_id"]]["tracks"].append(dict(t))

        groups = dedupe.find_duplicate_groups(list(albums.values()))
        if not groups:
            return []

        plans: list[dict] = []
        for group in groups:
            if dedupe.owned_conflict(group):
                log.info(
                    "dedupe: artist %d has %d owned copies of the same "
                    "release on different paths; leaving for manual review: %s",
                    artist_id, sum(1 for a in group if a.get("owned")),
                    [a["title"] for a in group],
                )
                continue
            survivor = _choose_survivor_keeping_catalogue(group, catalogue)
            victims = [a for a in group if a["id"] != survivor["id"]]
            plans.append({
                "survivor": survivor,
                "victims": victims,
                "tracks": len(survivor.get("tracks") or ()),
            })

        if not plans or dry_run:
            return plans

        now = _now()
        with self._tx() as conn:
            touched = {artist_id}
            for plan in plans:
                self._merge_album_group(
                    conn, plan["survivor"], plan["victims"], now,
                )
                touched.add(plan["survivor"]["artist_id"])
                touched.update(v["artist_id"] for v in plan["victims"])
            for aid in sorted(touched):
                self._refresh_artist_genres_for(conn, aid)
        # Victims were deleted (their album_genres links cascaded away) and the
        # survivor absorbed their genres, so the per-genre artist tally and the
        # album count both moved — mirror remove_artist and drop both caches.
        self._genre_cache = None
        self._stats_cache = None
        return plans

    def _merge_album_group(
        self,
        conn: sqlite3.Connection,
        survivor: dict,
        victims: list[dict],
        now: str,
    ) -> None:
        """Collapse `victims` into `survivor` inside the caller's transaction.

        The survivor keeps its title (it's the canonical one a future sync's
        alias redirect points at), but absorbs the best of the cluster: the
        highest-priority source label, any owned/monitored/wanted flag, filled
        gaps in year/thumb, and every source cross-ref id and genre. Each
        victim's normalized title is recorded as an alias before the victim is
        deleted (its tracks and genre links cascade away).

        A victim may belong to a *different* artist row than the survivor when
        the caller deduped across same-named twins, so each alias is written
        under the victim's own artist_id — that is the artist whose next sync
        would otherwise re-create the row, which would undo the merge."""
        members = [survivor, *victims]

        # Best source = lowest source_priority number; ties keep the survivor.
        best = min(
            members,
            key=lambda a: (a.get("source_priority", 1_000_000),
                           0 if a is survivor else 1),
        )
        # MusicBrainz owns the richest release-type vocabulary, so its label
        # wins regardless of priority — mirrors upsert_albums.
        mb = next((a for a in members if a.get("source") == "musicbrainz"), None)
        release_type = (mb or best)["release_type"]

        def first(field):
            for a in (survivor, *victims):
                v = a.get(field)
                if v not in (None, "", 0):
                    return v
            return survivor.get(field)

        # The survivor MUST keep the cluster's on-disk path or the merged
        # (owned) row would point at nothing — orphaning the library link and
        # every download/audition of it. choose_survivor prefers an owned row
        # but ignores whether it carries a path, so an owned-but-pathless
        # survivor (owned via the web UI / API) can outrank an owned victim
        # that was scan-owned WITH a path. owned_conflict guarantees at most one
        # distinct owned path in the cluster, so carry that single path onto the
        # survivor: its own when set, else the victim that holds it (whose file
        # manifest is moved too so remote-collection listings survive).
        merged_path = survivor.get("path")
        path_victim = None
        if not merged_path:
            for v in victims:
                if v.get("path"):
                    merged_path = v["path"]
                    path_victim = v
                    break

        conn.execute(
            """
            UPDATE albums SET
                source              = ?,
                source_priority     = ?,
                release_type        = ?,
                year                = ?,
                thumb               = ?,
                owned               = ?,
                monitored           = ?,
                wanted              = ?,
                monitor_override    = ?,
                path                = ?,
                discogs_master_id   = ?,
                discogs_release_id  = ?,
                mb_release_group_id = ?,
                deezer_album_id     = ?,
                updated_at          = ?
            WHERE id = ?
            """,
            (
                best["source"],
                min(a.get("source_priority", 1_000_000) for a in members),
                release_type,
                survivor.get("year") if survivor.get("year") is not None
                else first("year"),
                survivor.get("thumb") or first("thumb"),
                1 if any(a.get("owned") for a in members) else 0,
                1 if any(a.get("monitored") for a in members) else 0,
                1 if any(a.get("wanted") for a in members) else 0,
                1 if any(a.get("monitor_override") for a in members) else 0,
                merged_path,
                first("discogs_master_id"),
                first("discogs_release_id"),
                first("mb_release_group_id"),
                first("deezer_album_id"),
                now,
                survivor["id"],
            ),
        )

        victim_ids = [v["id"] for v in victims]
        placeholders = ",".join("?" * len(victim_ids))

        # When the survivor adopts a victim's on-disk path, move that victim's
        # file manifest too (its rows otherwise cascade away on delete, leaving
        # a remote-collection listing empty until the next full scan). PK
        # (album_id, relpath) — OR IGNORE keeps any rows the survivor already
        # had. Only the path-owning victim can carry a manifest worth adopting.
        if path_victim is not None:
            conn.execute(
                """
                INSERT OR IGNORE INTO album_files (album_id, relpath, size, mtime)
                SELECT ?, relpath, size, mtime FROM album_files WHERE album_id = ?
                """,
                (survivor["id"], path_victim["id"]),
            )

        # Union the victims' genres onto the survivor before they cascade away.
        conn.execute(
            f"""
            INSERT OR IGNORE INTO album_genres (album_id, genre_id)
            SELECT ?, genre_id FROM album_genres
            WHERE album_id IN ({placeholders})
            """,
            [survivor["id"], *victim_ids],
        )

        # Remember every merged-away title so the next upsert redirects it, and
        # re-home any aliases that already pointed at a victim.
        conn.executemany(
            """
            INSERT INTO album_aliases
                (artist_id, normalized_title, album_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(artist_id, normalized_title)
                DO UPDATE SET album_id = excluded.album_id,
                              created_at = excluded.created_at
            """,
            [(v["artist_id"], v["normalized_title"], survivor["id"], now)
             for v in victims],
        )
        conn.execute(
            f"UPDATE album_aliases SET album_id = ? "
            f"WHERE album_id IN ({placeholders})",
            [survivor["id"], *victim_ids],
        )

        # Where each victim's ID went, which the alias table cannot say: it keys
        # on (artist_id, normalized_title), so a caller holding the old id has
        # nothing to ask. Without this, every endpoint addressed by that id 404s
        # forever — and Soularr holds an album id for the whole download, so a
        # merge landing mid-flight leaves the SURVIVOR wanted and re-downloaded.
        conn.executemany(
            """
            INSERT INTO album_merges (old_album_id, survivor_album_id, merged_at)
            VALUES (?, ?, ?)
            ON CONFLICT(old_album_id)
                DO UPDATE SET survivor_album_id = excluded.survivor_album_id,
                              merged_at = excluded.merged_at
            """,
            [(vid, survivor["id"], now) for vid in victim_ids],
        )
        # A victim may itself have been an earlier merge's survivor. Re-point
        # those redirects at the new survivor, or they name a row that is about
        # to be deleted — a 404 by a longer route.
        conn.execute(
            f"UPDATE album_merges SET survivor_album_id = ? "
            f"WHERE survivor_album_id IN ({placeholders})",
            [survivor["id"], *victim_ids],
        )

        # Provenance moves before the delete, or m026's cascade destroys it
        # while the survivor keeps the source ids absorbed above.
        self._rehome_provenance(conn, survivor["id"], victim_ids)

        conn.execute(
            f"DELETE FROM albums WHERE id IN ({placeholders})", victim_ids,
        )

    def merge_artists(
        self,
        survivor_id: int,
        victim_ids: list[int],
        *,
        keep_ids: Optional[dict] = None,
        dry_run: bool = False,
    ) -> dict:
        """Collapse `victim_ids` into `survivor_id` — one artist, one row.

        Authorised by the operator, not by a release-level proof. dedupe_artist
        merges same *releases* and needs an identical tracklist to do it; that
        proof cannot decide whether two ROWS are one artist, because
        cross-source tracklists differ cosmetically (Deezer folds featured
        credits into track titles). So an operator decides from evidence
        Seekr does not hold — a source catalogue, the file tags,
        MusicBrainz's own disambiguation — and this method executes that
        decision. Nothing in Seekr picks the rows: the page that ranked
        same-named groups for it was retired by B5 of the provenance work,
        because comparing two Seekr rows to each other is the question that
        failed four times.

        The ordering below is load-bearing. idx_artists_mb_id,
        idx_artists_deezer_id and idx_artists_discogs_id are UNIQUE partial
        indexes, so the survivor cannot take a victim's id until the victim row
        is gone — hence identity is written last, after the deletes.

        `keep_ids` maps a cross-ref column to the value the merged row keeps;
        an omitted column keeps the survivor's. With `dry_run` nothing is
        written and the plan is returned for preview — the same plan the real
        run executes, built by the same call.
        """
        keep_ids = dict(keep_ids or {})
        bad = set(keep_ids) - set(artistmerge.XREF_COLUMNS)
        if bad:
            # Column names are interpolated into SQL below, so they are checked
            # against the fixed tuple rather than trusted from the caller.
            raise ValueError(f"unknown cross-ref column(s): {sorted(bad)}")
        # Omitting a column already means "keep the survivor's value", so a
        # None here cannot be an intentional request — but build_plan reads a
        # present None as "clear this id", which this method never exposes.
        # Refuse rather than silently clearing a cross-ref id the caller most
        # likely meant to leave alone.
        none_cols = [col for col, value in keep_ids.items() if value is None]
        if none_cols:
            raise ValueError(f"keep_ids cannot be None: {sorted(none_cols)}")
        victim_ids = list(dict.fromkeys(victim_ids))
        if survivor_id in victim_ids:
            raise ValueError(
                f"artist {survivor_id} cannot be both survivor and victim")
        if not victim_ids:
            raise ValueError("a merge needs at least one victim row")

        all_ids = [survivor_id, *victim_ids]
        with self._ro() as conn:
            ph = ",".join("?" * len(all_ids))
            rows = {
                r["id"]: dict(r) for r in conn.execute(
                    f"SELECT * FROM artists WHERE id IN ({ph})", all_ids)
            }
            missing = [i for i in all_ids if i not in rows]
            if missing:
                raise ValueError(f"no such artist(s): {missing}")

            for col, value in keep_ids.items():
                owner = conn.execute(
                    f"SELECT id FROM artists WHERE {col} = ?", (value,),
                ).fetchone()
                if owner is not None and owner["id"] not in rows:
                    # Refuse here rather than letting the UNIQUE index raise
                    # mid-transaction, so the operator learns which row holds it.
                    raise ValueError(
                        f"{col}={value!r} belongs to artist {owner['id']}, "
                        f"which is not part of this merge"
                    )

            survivor_albums = [dict(r) for r in conn.execute(
                "SELECT * FROM albums WHERE artist_id = ?", (survivor_id,))]
            vph = ",".join("?" * len(victim_ids))
            victim_albums = [dict(r) for r in conn.execute(
                f"SELECT * FROM albums WHERE artist_id IN ({vph})",
                victim_ids)]
            # An alias is only usable as a collision target when it points at an
            # album the SURVIVOR holds. A redirect aimed at a victim's album
            # would make that album its own collision target and delete it; one
            # aimed at a third artist's album cannot be resolved at all. Both
            # are ordinary states — dedupe_artist writes the first shape
            # whenever a shared release stayed on the sparse twin. Dropping them
            # loses nothing: an alias pointing at a victim album is redundant,
            # because that album claims its own title when it is walked.
            survivor_album_ids = {a["id"] for a in survivor_albums}
            alias_titles = {
                r["normalized_title"]: r["album_id"] for r in conn.execute(
                    "SELECT normalized_title, album_id FROM album_aliases"
                    " WHERE artist_id = ?", (survivor_id,))
                if r["album_id"] in survivor_album_ids
            }

        plan = artistmerge.build_plan(
            rows[survivor_id], [rows[i] for i in victim_ids],
            survivor_albums, alias_titles, victim_albums, keep_ids,
        )
        if plan["source_artist_id"] is not None:
            # The keep_ids ownership check above only guards the cross-ref
            # column itself. Moving the anchor also re-points
            # UNIQUE(source, source_artist_id), and a row from migration 002
            # (mb_id/deezer_id/discogs_id NULLed, source_artist_id left
            # intact — migrations.py:208-234) can already occupy that pair.
            # Refuse here, before dry_run even hands back a preview, rather
            # than let the identity UPDATE raise mid-transaction.
            with self._ro() as conn:
                owner = conn.execute(
                    "SELECT id FROM artists WHERE source = ?"
                    " AND source_artist_id = ?",
                    (rows[survivor_id]["source"], plan["source_artist_id"]),
                ).fetchone()
            if owner is not None and owner["id"] not in rows:
                raise ValueError(
                    f"source_artist_id={plan['source_artist_id']!r} for "
                    f"source={rows[survivor_id]['source']!r} belongs to "
                    f"artist {owner['id']}, which is not part of this merge"
                )
        if dry_run:
            return plan

        by_album_id = {a["id"]: a for a in (*survivor_albums, *victim_albums)}
        now = _now()
        with self._tx() as conn:
            # 1. Collisions first, so the UPDATE below can never violate
            #    UNIQUE(artist_id, normalized_title).
            #
            #    Grouped by target: two victims can both collide with one
            #    survivor album, and _merge_album_group reads its survivor dict
            #    to decide the merged flags. Calling it twice would hand it a
            #    snapshot taken before the first call's write, so an `owned`
            #    picked up from the first victim would be overwritten by the
            #    second call's `owned = 0`. One call per surviving album, with
            #    all its victims, is also what the function's signature asks
            #    for.
            grouped: dict[int, list[dict]] = {}
            for coll in plan["collisions"]:
                grouped.setdefault(coll["survivor_album_id"], []).append(
                    by_album_id[coll["victim_album_id"]])
            for target_id, victim_albums_for_target in grouped.items():
                self._merge_album_group(
                    conn, by_album_id[target_id], victim_albums_for_target, now,
                )

            # 2. Move the rest. UPDATE (not delete+insert) keeps each album id,
            #    so tracks/genres/files/aliases stay attached, and naming
            #    artist_id in the SET list fires m021's album_search_au trigger
            #    to reindex the row under the survivor's name.
            move_ids = [m["album_id"] for m in plan["moves"]]
            for i in range(0, len(move_ids), 500):
                chunk = move_ids[i:i + 500]
                cph = ",".join("?" * len(chunk))
                conn.execute(
                    f"UPDATE albums SET artist_id = ?, updated_at = ?"
                    f" WHERE id IN ({cph})",
                    [survivor_id, now, *chunk],
                )

            # 3. Re-home the aliases _merge_album_group wrote under each
            #    victim's artist_id. They would cascade away with the victim,
            #    and the redirect that stops the next sync re-creating the
            #    merged-away album would go with them. OR IGNORE because a
            #    colliding key means the survivor already answers that title;
            #    that row stays on the victim and cascades away as intended.
            conn.execute(
                f"UPDATE OR IGNORE album_aliases SET artist_id = ?"
                f" WHERE artist_id IN ({vph})",
                [survivor_id, *victim_ids],
            )

            # Two alias shapes are unusable, and the blind re-home just above
            # is exactly how both arrive. Every album has reached the survivor
            # by this point, so this sees the final set.
            #
            # (a) Shadowing a real album of the same artist: the upsert
            #     consults aliases, so a redirect sitting on a title the
            #     survivor genuinely holds — and pointing at a DIFFERENT album
            #     — would misroute every future sync of that release. An alias
            #     pointing AT the album that owns the title is merely redundant
            #     (the upsert's ON CONFLICT would do the same) and is left
            #     alone.
            # (b) Redirecting to an album some OTHER artist owns. dedupe_artist
            #     merges albums across same-named twins and writes the alias
            #     under the victim's artist_id, so a victim can carry a
            #     redirect onto a third row's album; re-homing it hands the
            #     survivor a redirect it cannot resolve. This is the same row
            #     shape alias_titles refuses to READ above — and the cost of
            #     keeping it is worse than losing it: upsert_albums folds the
            #     incoming release into that third artist's album and never
            #     creates it under the survivor, so the merged artist silently
            #     loses the release for good. Dropping it only risks a
            #     duplicate row the ordinary dedup can still collapse.
            conn.execute(
                """
                DELETE FROM album_aliases AS al
                 WHERE al.artist_id = ?
                   AND (
                       EXISTS (
                           SELECT 1 FROM albums a
                            WHERE a.artist_id = al.artist_id
                              AND a.normalized_title = al.normalized_title
                              AND a.id <> al.album_id
                       )
                       OR NOT EXISTS (
                           SELECT 1 FROM albums a
                            WHERE a.id = al.album_id
                              AND a.artist_id = al.artist_id
                       )
                   )
                """,
                (survivor_id,),
            )

            # 4. artist_similar is keyed (artist_id, rank), so a blind move
            #    collides. Only the unambiguous case is worth handling: the
            #    survivor has no edges and exactly one victim does. Otherwise
            #    keep the survivor's and let the rest cascade — the next sync's
            #    refresh hook rebuilds them.
            #
            #    `neighbor_name != ''` excludes replace_artist_similar's blank
            #    marker row, which records "fetched, sources had nothing". It is
            #    not an edge, and counting it would make a survivor that merely
            #    came up empty refuse a victim's real neighbours.
            edge_probe = (
                "SELECT 1 FROM artist_similar"
                " WHERE artist_id = ? AND neighbor_name != '' LIMIT 1"
            )
            if conn.execute(edge_probe, (survivor_id,)).fetchone() is None:
                donors = [
                    vid for vid in victim_ids
                    if conn.execute(edge_probe, (vid,)).fetchone() is not None
                ]
                if len(donors) == 1:
                    # Delete any marker row first: it holds rank 0, which the
                    # donor's best neighbour also holds.
                    conn.execute(
                        "DELETE FROM artist_similar WHERE artist_id = ?",
                        (survivor_id,),
                    )
                    conn.execute(
                        "UPDATE artist_similar SET artist_id = ?"
                        " WHERE artist_id = ?", (survivor_id, donors[0]),
                    )

            # Everything the plan accounted for has moved or been merged away by
            # now, so a victim still holding albums means rows appeared after the
            # plan was built — the cascade below would delete them with no error.
            # Refuse instead; the operator re-runs against a fresh plan.
            leftover = conn.execute(
                f"SELECT COUNT(*) AS n FROM albums WHERE artist_id IN ({vph})",
                victim_ids,
            ).fetchone()["n"]
            if leftover:
                raise RuntimeError(
                    f"{leftover} album(s) appeared under the merged rows after "
                    f"the merge was planned; nothing was changed — re-run it"
                )

            # 5. Now cascade-safe: no albums and no aliases left under them.
            conn.execute(
                f"DELETE FROM artists WHERE id IN ({vph})", victim_ids)

            # 6. Identity, only now that the unique cross-ref indexes are free.
            #    Metadata is gap-filled — the survivor's value always wins where
            #    it has one, so a merge never overwrites what is already there.
            survivor_row = rows[survivor_id]
            victim_rows = [rows[i] for i in victim_ids]
            assignments = {
                col: plan["ids"][col] for col in artistmerge.XREF_COLUMNS
            }
            # An origin describes the id sitting beside it, so it has to travel
            # with that id. A merge is the one place a cross-ref column changes
            # to a value from ANOTHER row: keep_ids lets the operator take a
            # victim's mb_id precisely because the survivor's was a guess. Leave
            # the origin behind and the column starts lying in both directions —
            # a kept guess labelled 'supplied', or a fact labelled 'name' — on
            # the same page that renders it. A column whose value did not change
            # keeps the origin it already had, which falls out of the lookup:
            # the row that holds the value is then the survivor itself. Each
            # cross-ref column is UNIQUE, so at most one row can match.
            for col in artistmerge.XREF_COLUMNS:
                value = assignments[col]
                assignments[f"{col}_origin"] = None if value is None else next(
                    (row.get(f"{col}_origin") for row in
                     (survivor_row, *victim_rows) if row.get(col) == value),
                    None,
                )
            if plan["source_artist_id"] is not None:
                assignments["source_artist_id"] = plan["source_artist_id"]
            # bio_source names which source produced `profile`'s text, so the
            # two can only travel together — gap-filling them independently
            # can leave bio_source naming a source that never supplied the
            # survivor's actual bio, which sync.py:553-557 trusts to decide
            # whether the bio needs refetching. If the survivor already has a
            # profile, its own bio_source stands even when that is NULL.
            if not str(survivor_row.get("profile") or "").strip():
                for victim in victim_rows:
                    value = victim.get("profile")
                    if value is not None and str(value).strip():
                        assignments["profile"] = value
                        assignments["bio_source"] = victim.get("bio_source")
                        break
            # meta_synced_at is deliberately NOT gap-filled: adopting a
            # victim's timestamp would make sync._meta_is_fresh
            # (sync.py:531-543) treat a still-missing image/bio as freshly
            # checked and skip the refetch that would actually fill it in.
            # Leaving it unfilled means the merged artist re-syncs its
            # metadata on the next pass, which is the right outcome here.
            for col in ("thumb", "image", "priority"):
                current = survivor_row.get(col)
                if current is not None and str(current).strip():
                    continue
                for victim in victim_rows:
                    value = victim.get(col)
                    if value is not None and str(value).strip():
                        assignments[col] = value
                        break
            sets = ", ".join(f"{col} = ?" for col in assignments)
            conn.execute(
                f"UPDATE artists SET {sets} WHERE id = ?",
                [*assignments.values(), survivor_id],
            )

            # Monitor mode and albums.monitored must move together (see
            # _write_monitor_mode) and this must run even when the mode is
            # unchanged, because the albums that just moved in step 2 arrive
            # carrying the victims' monitored state, not the survivor's.
            self._write_monitor_mode(
                conn, survivor_id, plan["monitor_mode"], now)

            self._refresh_artist_genres_for(conn, survivor_id)

        # Albums moved and merged, so the per-genre artist tally and the album
        # counts both shifted — same invalidation as dedupe_artist.
        self._genre_cache = None
        self._stats_cache = None
        return plan

    def split_artist(
        self,
        artist_id: int,
        *,
        move_xrefs: list[str],
        move_album_ids: list[int],
        target: dict,
        dry_run: bool = False,
    ) -> dict:
        """Move a namesake's releases and ids off `artist_id` onto their own row.

        The mirror of merge_artists, and the remedy merge_artists cannot
        provide: a row that holds two artists needs separating, not collapsing.
        Neither artist is ever deleted — the source keeps every album and id
        not named here, which is why a split that would move *everything* is
        refused rather than silently emptying a row.

        `move_xrefs` names the `artists` columns moving across; `target` is
        either {"artist_id": int} for an existing row or
        {"source", "source_artist_id", "name"} to create one.

        **The ordering is load-bearing.** idx_artists_mb_id,
        idx_artists_deezer_id and idx_artists_discogs_id are UNIQUE partial
        indexes, so the source must release an id before the target can take
        it — identity moves last, and in that order.

        With `dry_run` nothing is written and the plan is returned, built by
        this same call so a caller that already knows its target and its albums
        cannot drift from what the write would do. The merge/split page's
        split preview is NOT such a caller — it renders before the operator
        has chosen either — so it derives its own view from artistsplit and
        warns about collisions per candidate target instead.
        """
        bad = set(move_xrefs) - set(artistmerge.XREF_COLUMNS)
        if bad:
            # Interpolated into SQL below, so validated rather than trusted.
            raise ValueError(f"unknown cross-reference column(s): {sorted(bad)}")

        source_row = self.get_artist(artist_id)
        if source_row is None:
            raise ValueError(f"artist {artist_id} not found")

        for col in move_xrefs:
            if not source_row.get(col):
                raise ValueError(
                    f"{col} cannot move: artist {artist_id} does not hold one")

        album_ids = list(dict.fromkeys(move_album_ids))
        all_albums = self.get_albums_for_artist(artist_id)
        by_id = {a["id"]: a for a in all_albums}
        for aid in album_ids:
            if aid not in by_id:
                raise ValueError(
                    f"album {aid} does not belong to artist {artist_id}")

        moving_set = set(album_ids)
        remaining_albums = [a for a in all_albums if a["id"] not in moving_set]
        remaining_xrefs = [
            c for c in artistmerge.XREF_COLUMNS
            if source_row.get(c) and c not in move_xrefs
        ]
        if not remaining_albums and not remaining_xrefs:
            raise ValueError(
                "this split would leave nothing behind — every album and every "
                "cross-reference id would move. Use the merge page if the two "
                "rows are one artist, or move fewer releases.")

        existing_target_id = target.get("artist_id")
        if existing_target_id == artist_id:
            raise ValueError("an artist cannot be split into itself")

        plan: dict = {
            "source": source_row,
            "target": None,
            "moves": [{"album_id": i, "title": by_id[i]["title"]}
                      for i in album_ids],
            "collisions": [],
            # What step 2 below actually collapsed, filled by the write.
            # `collisions` is the prediction; this is the record, and it is
            # what the operator must be told -- a collapsed album is the one
            # case where a "split" removes an album row.
            "collapsed": [],
            "xrefs": [{"column": c, "value": source_row[c]} for c in move_xrefs],
            "created": existing_target_id is None,
            "warnings": [],
        }

        # Collisions are computed against the target's current titles, so the
        # preview names them before anything is written.
        if existing_target_id is not None:
            target_row = self.get_artist(existing_target_id)
            if target_row is None:
                raise ValueError(f"artist {existing_target_id} not found")
            for col in move_xrefs:
                if target_row.get(col) and target_row[col] != source_row[col]:
                    raise ValueError(
                        f"{col} cannot move: artist {existing_target_id} "
                        f"already holds {target_row[col]!r}")
            plan["target"] = target_row
            target_titles = {
                a["normalized_title"]: a
                for a in self.get_albums_for_artist(existing_target_id)
            }
            plan["collisions"] = [
                {"source_album": by_id[i],
                 "target_album": target_titles[by_id[i]["normalized_title"]]}
                for i in album_ids
                if by_id[i]["normalized_title"] in target_titles
            ]
        else:
            # A new row is anchored on target["source_artist_id"]. When that
            # same source's artist id is ALSO moving across, the two have to be
            # the same id: step 5 stamps the source row's value onto the target
            # afterwards, so a different anchor leaves a row whose provenance
            # names one entity while every sync fetches another. Both are
            # namesakes by construction here, so nothing downstream would look
            # wrong — which is exactly why it must be refused rather than
            # resolved.
            anchor = artistsplit.XREF_OF_SOURCE.get(target["source"])
            if anchor in move_xrefs and (
                str(source_row[anchor]) != str(target["source_artist_id"])
            ):
                raise ValueError(
                    f"the chosen {target['source']} artist "
                    f"{target['source_artist_id']!r} is not the id being moved "
                    f"({source_row[anchor]!r}). Pick the artist that id belongs "
                    f"to, or leave {anchor} where it is.")
            plan["target"] = {
                "id": None,
                "name": target["name"],
                "source": target["source"],
                "source_artist_id": target["source_artist_id"],
            }

        owned_moving = [i for i in album_ids if by_id[i].get("owned")]
        if owned_moving:
            plan["warnings"].append(
                f"{len(owned_moving)} release(s) you own are moving; the files "
                "stay where they are and the next scan re-binds them.")

        if dry_run:
            return plan

        now = _now()
        with self._tx() as conn:
            # 1. Create the target row if needed. monitor_mode is inherited so
            #    the moved albums keep behaving as they did.
            monitor_mode = source_row.get("monitor_mode") or "all"
            if existing_target_id is None:
                # Anchor the row on its own source's cross-ref column as well
                # as source_artist_id. Writing only the latter left the row
                # invisible to everything keyed on mb_id/deezer_id/discogs_id
                # — the merge page's identity display and disambiguation
                # fetch, and cross-source resolution — and made it a prime
                # candidate to have that id GUESSED onto it by name later,
                # which is the hazard fix/mb-resolution-guard exists to
                # prevent. In production it produced the only MB-sourced row
                # of 17,430 with a NULL mb_id.
                #
                # Skipped when the same column is moving: step 5 stamps the
                # source row's value on afterwards, and it must release the id
                # first because the cross-ref indexes are UNIQUE partial ones.
                # The guard above has already refused the case where the two
                # ids disagree, so both paths land the same value.
                anchor = artistsplit.XREF_OF_SOURCE.get(target["source"])
                anchor_cols = {}
                if anchor and anchor not in move_xrefs:
                    raw = target["source_artist_id"]
                    anchor_cols[anchor] = (
                        str(raw) if anchor == "mb_id" else int(raw))
                extra = "".join(f", {c}" for c in anchor_cols)
                extra_ph = ", ?" * len(anchor_cols)
                cur = conn.execute(
                    f"""
                    INSERT INTO artists
                        (source, source_artist_id, name, normalized_name,
                         monitor_mode, added_at{extra})
                    VALUES (?, ?, ?, ?, ?, ?{extra_ph})
                    """,
                    (target["source"], str(target["source_artist_id"]),
                     target["name"], _normalize_search(target["name"]) or "",
                     monitor_mode, now, *anchor_cols.values()),
                )
                target_id = cur.lastrowid
            else:
                target_id = existing_target_id
                monitor_mode = (
                    plan["target"].get("monitor_mode") or "all")

            # 2. Collapse colliding titles first, so the UPDATE below can never
            #    violate UNIQUE(artist_id, normalized_title).
            moving = [by_id[i] for i in album_ids]
            target_titles = {
                r["normalized_title"]: dict(r) for r in conn.execute(
                    "SELECT * FROM albums WHERE artist_id = ?", (target_id,))
            }
            collapsed: set[int] = set()
            for album in moving:
                twin = target_titles.get(album["normalized_title"])
                if twin is None:
                    continue
                self._merge_album_group(conn, twin, [album], now)
                collapsed.add(album["id"])
                plan["collapsed"].append(
                    {"album_id": album["id"], "title": album["title"]})

            # 3. Move what is left, by UPDATE. Never delete-and-insert: the
            #    album id is the album_search FTS rowid and the parent of
            #    album_files, album_genres, tracks and album_aliases. The m021
            #    album_search_au trigger fires on UPDATE OF artist_id, so the
            #    moved rows reindex under the target's name automatically.
            remaining_ids = [a["id"] for a in moving if a["id"] not in collapsed]
            if remaining_ids:
                ph = ",".join("?" * len(remaining_ids))
                conn.execute(
                    f"UPDATE albums SET artist_id = ?, updated_at = ? "
                    f"WHERE id IN ({ph})",
                    [target_id, now, *remaining_ids],
                )

                # 4. Aliases follow their album, or the source's next sync
                #    recreates the release it just gave away. UPDATE OR IGNORE
                #    because the target may already answer that title; the
                #    loser stays under the source, which is the intended
                #    outcome — the target already has an answer.
                conn.execute(
                    f"UPDATE OR IGNORE album_aliases SET artist_id = ? "
                    f"WHERE album_id IN ({ph})",
                    [target_id, *remaining_ids],
                )

            # 5. Identity last — the source releases each id before the target
            #    takes it, because the unique partial indexes forbid overlap.
            #    The origin is 'supplied': an operator chose this id, which is
            #    a stronger claim than anything a name search produces.
            for col in move_xrefs:
                value = source_row[col]
                conn.execute(
                    f"UPDATE artists SET {col} = NULL WHERE id = ?",
                    (artist_id,),
                )
                conn.execute(
                    f"UPDATE artists SET {col} = ?, {col}_origin = ? "
                    f"WHERE id = ?",
                    (value, artistresolve.ORIGIN_SUPPLIED, target_id),
                )

            # Monitor mode and albums.monitored move together (see
            # _write_monitor_mode). This must run even when the mode is
            # unchanged: albums that just arrived carry the SOURCE's monitored
            # state, which is wrong the moment the target's mode differs.
            self._write_monitor_mode(conn, target_id, monitor_mode, now)

            self._refresh_artist_genres_for(conn, artist_id)
            self._refresh_artist_genres_for(conn, target_id)

        self._genre_cache = None
        self._stats_cache = None
        plan["target"] = self.get_artist(target_id)
        return plan
