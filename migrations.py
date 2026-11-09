"""
migrations.py - SQLite schema migrations for seekr.

The migration system is small, idempotent, and append-only. Each migration
has a stable name; when it has been applied to a DB, its name is recorded
in the `schema_migrations` table so it never runs twice.

History note: this file previously contained migrations 001-006 which
incrementally evolved an older Discogs-only schema. Those migrations have
been folded into the current `_m001_initial_schema` ahead of public
release; the production schema is now defined in one place. Future schema
changes are appended as m002, m003, etc.

Schema overview:
  - artists: source-agnostic. A row exists for each unique
    (source, source_artist_id) pair, where source is one of
    'discogs' | 'musicbrainz' | 'deezer'. Cross-reference columns
    `discogs_id`, `mb_id`, `deezer_id` are populated opportunistically by
    sync when an artist can be resolved on additional sources.
  - albums: keyed by local `id`, referencing artists via `artist_id`
    (the artists local PK, not any external ID).
  - tracks: keyed by local `id`, referencing albums via `album_id`.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timezone
from typing import Callable

from matching import album_key, normalize_title

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The artist listing's sort key
# ---------------------------------------------------------------------------
#
# The library sorts on `normalized_name` — the accent/punctuation-folded form
# m011 stores — rather than on the raw `name`, so that the sort agrees with
# the A-Z rail, which has always filtered on that same column. Raw `name`
# ordering disagreed with the rail for every folded name: the rail files
# "Ágætis" under A and "#Compilations" under C, while a `name COLLATE NOCASE`
# sort put the first past Z and the second ahead of A, each under its own
# stray "#" band. `web._initial` folds through the same function, so the
# printed divider, the rail and the sort now cannot disagree.
#
# `name` breaks ties: two artists can share a fold ("V.A." / "VA"), and a
# paged listing with a non-deterministic total order pages wrongly.
#
# The trailing `name` is also why m035 widened idx_artists_normalized_name to
# cover it. MEASURED on a production-shaped table (18k artists, 31 MiB of
# bios), fetching one 120-row page:
#
#                       page 1   offset 2400   offset 9000
#   1-column index      0.16 ms     19.85 ms      73.19 ms
#   2-column covering   0.08 ms      0.11 ms       0.21 ms
#
# The narrow index sorts from the index but reads `name` from the table, so
# every row skipped by OFFSET is a lookup through the bio text — which is the
# infinite-scroll path, degrading the further you scroll. The wide index is
# covering (`id` is the rowid and rides along), so the page never touches the
# table at all. `db.get_artists` interpolates ARTIST_ORDER_BY and m035 indexes
# exactly it; tests/test_artist_display_sort.py asserts the plan, because
# nothing else reports the difference.
ARTIST_ORDER_BY = "normalized_name, name"


# ---------------------------------------------------------------------------
# Migration tracking
# ---------------------------------------------------------------------------


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    """Create the schema_migrations bookkeeping table if missing."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )


def _already_applied(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?", (name,)
    ).fetchone()
    return row is not None


def _record(conn: sqlite3.Connection, name: str) -> None:
    conn.execute(
        "INSERT INTO schema_migrations (name) VALUES (?)", (name,)
    )


# ---------------------------------------------------------------------------
# Migration 001: initial schema (consolidated)
# ---------------------------------------------------------------------------


def _m001_initial_schema(conn: sqlite3.Connection) -> None:
    """Create the full seekr schema on a fresh DB.

    Idempotent via IF NOT EXISTS — re-running is safe, but the migration
    runner also gates this via schema_migrations so it normally won't.
    """
    conn.executescript(
        """
        -- ------------------------------------------------------------
        -- artists
        --
        -- Source-agnostic. Each row represents a single artist as
        -- known to one specific source. The local `id` is the PK that
        -- albums (and any future tables) reference. `discogs_id`,
        -- `mb_id`, `deezer_id` are cross-references populated when the
        -- artist can be resolved on the respective service; they're
        -- always nullable.
        -- ------------------------------------------------------------
        CREATE TABLE IF NOT EXISTS artists (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            source            TEXT    NOT NULL,
            source_artist_id  TEXT    NOT NULL,
            name              TEXT    NOT NULL,
            profile           TEXT,
            thumb             TEXT,
            discogs_id        INTEGER,
            mb_id             TEXT,
            deezer_id         INTEGER,
            monitor_mode      TEXT    NOT NULL DEFAULT 'all',
            added_at          TEXT    NOT NULL,
            synced_at         TEXT,
            UNIQUE(source, source_artist_id),
            CHECK(monitor_mode IN ('all','selected','none')),
            CHECK(source IN ('discogs','musicbrainz','deezer'))
        );

        -- Helpful partial indexes on the cross-reference columns so we
        -- can quickly find an existing artist by any known ID during
        -- import-time dedup.
        CREATE INDEX IF NOT EXISTS idx_artists_discogs_id
            ON artists(discogs_id) WHERE discogs_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_artists_mb_id
            ON artists(mb_id) WHERE mb_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_artists_deezer_id
            ON artists(deezer_id) WHERE deezer_id IS NOT NULL;

        -- ------------------------------------------------------------
        -- albums
        --
        -- Many-to-one to artists via artist_id. (Multi-artist
        -- collaborations are represented by inserting the same album
        -- under each contributing artist; the UNIQUE constraint on
        -- (artist_id, normalized_title) lets the same release exist
        -- once per contributing artist without conflict.)
        -- ------------------------------------------------------------
        CREATE TABLE IF NOT EXISTS albums (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            artist_id           INTEGER NOT NULL
                REFERENCES artists(id) ON DELETE CASCADE,
            title               TEXT    NOT NULL,
            normalized_title    TEXT    NOT NULL,
            year                INTEGER,
            thumb               TEXT,
            release_type        TEXT    NOT NULL,
            source              TEXT    NOT NULL,
            source_priority     INTEGER NOT NULL,
            owned               INTEGER NOT NULL DEFAULT 0,
            monitored           INTEGER NOT NULL DEFAULT 0,
            monitor_override    INTEGER NOT NULL DEFAULT 0,
            added_at            TEXT    NOT NULL,
            tracks_synced_at    TEXT,
            discogs_master_id   INTEGER,
            mb_release_group_id TEXT,
            deezer_album_id     INTEGER,
            wanted              INTEGER NOT NULL DEFAULT 0,
            updated_at          TEXT,
            UNIQUE(artist_id, normalized_title),
            CHECK(release_type IN (
                'Album','EP','Single',
                'Compilation','Live','Soundtrack',
                'Remix','Mixtape','Demo','Other'
            ))
        );

        CREATE INDEX IF NOT EXISTS idx_albums_artist_owned_monitored
            ON albums(artist_id, monitored, owned);

        -- Partial index: only the wanted-album working set, which is
        -- what most wanted-listing queries touch.
        CREATE INDEX IF NOT EXISTS idx_albums_wanted
            ON albums(wanted, monitored, owned)
            WHERE wanted = 1;

        -- ------------------------------------------------------------
        -- tracks
        --
        -- Many-to-one to albums. medium_number + position uniquely
        -- identify a track within its album.
        -- ------------------------------------------------------------
        CREATE TABLE IF NOT EXISTS tracks (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            album_id      INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            medium_number INTEGER NOT NULL DEFAULT 1,
            position      INTEGER NOT NULL,
            title         TEXT    NOT NULL,
            UNIQUE(album_id, medium_number, position)
        );

        CREATE INDEX IF NOT EXISTS idx_tracks_album_id ON tracks(album_id);
        """
    )


# ---------------------------------------------------------------------------
# Migration 002: enforce uniqueness on artist cross-references
#
# m001 had plain (non-unique) partial indexes on discogs_id / mb_id /
# deezer_id. That left it possible to have two `artists` rows pointing at
# the same external artist when concurrent POST /artists requests both
# passed the application-level pre-check before either commit landed —
# common during collection imports where collaborations cause the same
# contributing artist to be resolved from multiple albums in parallel.
#
# The structural fix is a UNIQUE partial index per cross-ref column so
# the second insert hard-fails at the DB level and the caller can
# re-lookup to recover the existing row's id.
# ---------------------------------------------------------------------------


def _m002_unique_cross_refs(conn: sqlite3.Connection) -> None:
    # A DB that lived through the pre-m002 race can already hold the very
    # duplicates this migration guards against, and CREATE UNIQUE INDEX
    # would then fail and brick startup. Clear the cross-ref on all but the
    # oldest row per duplicated value first — the duplicate artist rows (and
    # their albums) stay intact, they just lose the redundant pointer — and
    # log them so the user can merge manually.
    for col in ("discogs_id", "mb_id", "deezer_id"):
        dupes = conn.execute(
            f"""
            SELECT id, {col} AS val FROM artists
            WHERE {col} IS NOT NULL
              AND id NOT IN (
                  SELECT MIN(id) FROM artists
                  WHERE {col} IS NOT NULL
                  GROUP BY {col}
              )
            """
        ).fetchall()
        if not dupes:
            continue
        # Positional access: not every caller's connection has a Row factory.
        ids = [r[0] for r in dupes]
        log.warning(
            "migration 002: %d artist row(s) share a %s with an older row; "
            "clearing the duplicate cross-ref on artist id(s) %s. The rows "
            "themselves are kept — review and merge/remove them manually.",
            len(ids), col, ids,
        )
        placeholders = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE artists SET {col} = NULL WHERE id IN ({placeholders})",
            ids,
        )

    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_artists_discogs_id;
        DROP INDEX IF EXISTS idx_artists_mb_id;
        DROP INDEX IF EXISTS idx_artists_deezer_id;

        CREATE UNIQUE INDEX idx_artists_discogs_id
            ON artists(discogs_id) WHERE discogs_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_artists_mb_id
            ON artists(mb_id) WHERE mb_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_artists_deezer_id
            ON artists(deezer_id) WHERE deezer_id IS NOT NULL;
        """
    )


# ---------------------------------------------------------------------------
# Migration 003: key/value settings
#
# A small server-side store for runtime state that isn't artist/album data.
# Kept generic (key/value) so settings don't each need a column or migration.
# ---------------------------------------------------------------------------


def _m003_settings(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key        TEXT PRIMARY KEY,
            value      TEXT,
            updated_at TEXT NOT NULL
        );
        """
    )


# ---------------------------------------------------------------------------
# Migration 004: album genres
#
# Genres are an album-level attribute read from the user's file tags (the
# beets-written ID3 genre frame) during `seekr scan` / `import-collection`.
# They are modelled relationally rather than as a CSV column so the library's
# genre filter is a plain `genre_id IN (...)` and genre names dedup cleanly:
#
#   - genres: one row per distinct genre, keyed for dedup on a normalized
#     form (so "Hip-Hop" / "Hip Hop" / "hip_hop" collapse to one row) while
#     preserving the first-seen display casing in `name`.
#   - album_genres: many-to-many between albums and genres. ON DELETE CASCADE
#     on both sides means removing an album or artist cleans up its links.
#
# An artist's genre set is derived by aggregating its albums' genres. It is
# not the raw union: a genre counts for an artist only if it appears on a
# meaningful share of their tagged albums (the "hybrid share" rule in
# db._ARTIST_GENRE_PAIRS_SQL), so a one-off collaboration doesn't graft an
# alien genre on. Coverage is owned albums only (the only ones with files to
# read tags from); artists with no owned music simply have no genres. The
# aggregation was originally computed at query time; m010 materializes it
# into the artist_genres table.
# ---------------------------------------------------------------------------


def _m004_genres(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS genres (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT NOT NULL,
            normalized_name TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS album_genres (
            album_id INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            genre_id INTEGER NOT NULL
                REFERENCES genres(id) ON DELETE CASCADE,
            PRIMARY KEY (album_id, genre_id)
        );

        -- Reverse lookup (genre -> albums/artists) for the library filter.
        -- The composite PK already covers album -> genres lookups.
        CREATE INDEX IF NOT EXISTS idx_album_genres_genre
            ON album_genres(genre_id);
        """
    )


# ---------------------------------------------------------------------------
# Migration 005: index on artists(name)
#
# The library view (and its COUNT) orders every page by name COLLATE NOCASE,
# and the bulk-sync path lists all artists the same way. Without an index
# that's a full-table sort per request; this makes the common unfiltered
# listing index-ordered. The COLLATE must match the query's for the index
# to be usable.
# ---------------------------------------------------------------------------


def _m005_artists_name_index(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_artists_name
            ON artists(name COLLATE NOCASE);
        """
    )


# ---------------------------------------------------------------------------
# Migration 006: artist presentation metadata
#
# Columns backing the artwork/bio display work. `thumb` and `profile` have
# existed since m001 (thumb = small image URL, profile = bio text — long
# unpopulated, now written by the sync meta fetch). New here:
#   - image: full-size artist image URL for the detail-page hero; `thumb`
#     keeps the small one for list-scale rendering.
#   - bio_source: which source `profile` came from ('discogs'/'lastfm'),
#     for the attribution link the bio renders with.
#   - meta_synced_at: when images/bio were last refreshed. Sync re-fetches
#     metadata only when this is older than SEEKR_META_REFRESH_DAYS, so the
#     per-artist meta calls don't tax every discography sync.
# ---------------------------------------------------------------------------


def _m006_artist_meta(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        ALTER TABLE artists ADD COLUMN image TEXT;
        ALTER TABLE artists ADD COLUMN bio_source TEXT;
        ALTER TABLE artists ADD COLUMN meta_synced_at TEXT;
        """
    )


# ---------------------------------------------------------------------------
# Migration 007: album directory path
#
# `path` is the album's directory relative to the music root, in POSIX form
# (e.g. 'Pink Floyd/Animals (1977)'). Written by `seekr scan` and
# `seekr import-collection` when they match a directory to an album row;
# read by the web UI's ZIP download endpoints, which join it against the
# server-side SEEKR_MUSIC_ROOT mount. NULL = location unknown (downloads
# unavailable for that album). Deliberately preserved across un-own (like
# `wanted`): a web-UI un-own/re-own can't re-learn the path, and a stale
# path only ever costs a 404 at download time.
# ---------------------------------------------------------------------------


def _m007_album_path(conn: sqlite3.Connection) -> None:
    conn.executescript("ALTER TABLE albums ADD COLUMN path TEXT;")


# ---------------------------------------------------------------------------
# Migration 008: user accounts + permission roles
#
# Replaces the single shared SEEKR_UI_PASSWORD with named accounts, each
# carrying a role that decides what the web UI exposes:
#
#   - admin      — full access (everything the UI did before).
#   - downloader — Library + artist pages, owned albums and downloads only.
#
# `username` is unique case-insensitively (COLLATE NOCASE) so "Admin" and
# "admin" can't both exist. `password_hash` is a self-describing string of
# the form "pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>" (see
# webauth.hash_password) so the work factor travels with each hash and can be
# raised later without a schema change. No rows are seeded here — main.py
# bootstraps an `admin` from SEEKR_UI_PASSWORD on startup when the table is
# empty, which keeps existing single-password deployments working.
# ---------------------------------------------------------------------------


def _m008_users(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role          TEXT NOT NULL,
            created_at    TEXT NOT NULL
        );
        """
    )


# ---------------------------------------------------------------------------
# Migration 009: rename the "users" permission group to "user"
#
# The middle role briefly shipped as the awkwardly plural "users" (webauth
# ROLE_USER). Sessions whose role the build doesn't recognise are logged out
# by the auth middleware, so any row still carrying the old literal must be
# renamed or its account becomes unusable.
# ---------------------------------------------------------------------------


def _m009_user_role_rename(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE users SET role = 'user' WHERE role = 'users'")


# ---------------------------------------------------------------------------
# Migration 010: materialized artist↔genre pairs
#
# The artist-level genre aggregation (the share rule documented at
# db._ARTIST_GENRE_PAIRS_SQL) used to be computed inline by every query that
# needed it. The genre filter can't push its predicate below the window
# function in that SQL, so each genre-filtered library request paid full
# passes over album_genres. This table materializes the derived relation;
# db.Database keeps it current (per-artist refresh on set_album_genres, full
# rebuild when the formula knobs change — see _ensure_artist_genres).
#
# Created empty: populating it needs the formula knobs, which resolve through
# the settings catalog (DB override -> env -> default) that migrations can't
# see. The first read after startup builds it.
# ---------------------------------------------------------------------------


def _m010_artist_genres(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS artist_genres (
            artist_id INTEGER NOT NULL
                REFERENCES artists(id) ON DELETE CASCADE,
            genre_id  INTEGER NOT NULL
                REFERENCES genres(id) ON DELETE CASCADE,
            PRIMARY KEY (artist_id, genre_id)
        );

        -- Reverse lookup (genre -> artists) for the library filter; carries
        -- artist_id so the lookup is index-only. The composite PK already
        -- covers artist -> genres.
        CREATE INDEX IF NOT EXISTS idx_artist_genres_genre
            ON artist_genres(genre_id, artist_id);
        """
    )


# ---------------------------------------------------------------------------
# Registry
#
# Each entry is (name, fn, manages_own_tx). The manages_own_tx flag is
# reserved for future migrations that need to toggle PRAGMA foreign_keys
# (which can't be done inside a transaction). When True, the migration is
# responsible for its own BEGIN/COMMIT/ROLLBACK and for calling _record().
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Migration 011: persisted normalized artist name
#
# The library search and A–Z letter rail used to fold names at query time via
# the seekr_normalize SQL function — a per-row callback into Python, so every
# search keystroke full-scanned the artists table through the interpreter
# (and twice per request: page rows + header COUNT). The folded form is
# deterministic, so persist it instead: matching.normalize_title output,
# written on insert and backfilled here.
#
# COLLATE NOCASE on the column lets SQLite's (case-insensitive) LIKE prefix
# optimization use the index for the letter rail; stored values are already
# lowercase, so NOCASE never changes a comparison's outcome.
#
# Invariant: any future path that writes artists.name must write
# normalized_name in step (today add_artist is the only name writer).
# ---------------------------------------------------------------------------


def _m011_artists_normalized_name(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        ALTER TABLE artists ADD COLUMN normalized_name
            TEXT NOT NULL DEFAULT '' COLLATE NOCASE;
        CREATE INDEX IF NOT EXISTS idx_artists_normalized_name
            ON artists(normalized_name);
        """
    )
    # Backfill in Python: the folding lives in matching.normalize_title and
    # this must not depend on the caller's connection having the (now
    # removed) seekr_normalize SQL function registered.
    rows = conn.execute("SELECT id, name FROM artists").fetchall()
    conn.executemany(
        "UPDATE artists SET normalized_name = ? WHERE id = ?",
        [(normalize_title(r[1]) or "", r[0]) for r in rows],
    )


# ---------------------------------------------------------------------------
# Migration 012: human-friendly display name on accounts
#
# Accounts shipped with only a login handle (username). The UI now shows a
# display name in the header and the users table, so add a required name
# column. DEFAULT '' lets the ALTER satisfy NOT NULL on existing rows; the
# backfill then seeds each current account's name from its username. New
# inserts always supply a non-empty name (validated by webauth.valid_name).
# ---------------------------------------------------------------------------


def _m012_users_name(conn: sqlite3.Connection) -> None:
    conn.execute(
        "ALTER TABLE users ADD COLUMN name TEXT NOT NULL DEFAULT ''"
    )
    conn.execute("UPDATE users SET name = username WHERE name = ''")


# ---------------------------------------------------------------------------
# Migration 013: download activity log
#
# Records one row per album/discography download so the operator can attribute
# data volume to an account and spot account sharing (one login streaming from
# many IPs/devices). user_id is ON DELETE SET NULL — a deleted account's history
# must survive for audit — and username/title are denormalized snapshots so the
# row stays legible after the user or album row is gone. A row is inserted when
# the stream starts (status='started') and updated to completed/aborted/error
# with the actual bytes delivered when it ends; bytes_sent is the true transfer
# volume, planned_bytes the pre-stream estimate. IP and user_agent are PII, so
# old rows are pruned on startup per the download_log_retention_days setting.
# ---------------------------------------------------------------------------


def _m013_download_log(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS download_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
            username      TEXT    NOT NULL DEFAULT '',
            role          TEXT    NOT NULL DEFAULT '',
            ip            TEXT    NOT NULL DEFAULT '',
            user_agent    TEXT    NOT NULL DEFAULT '',
            kind          TEXT    NOT NULL,
            target_id     INTEGER NOT NULL,
            title         TEXT    NOT NULL DEFAULT '',
            file_count    INTEGER NOT NULL DEFAULT 0,
            planned_bytes INTEGER NOT NULL DEFAULT 0,
            bytes_sent    INTEGER NOT NULL DEFAULT 0,
            status        TEXT    NOT NULL DEFAULT 'started',
            started_at    TEXT    NOT NULL,
            finished_at   TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_download_log_user
            ON download_log(user_id);
        CREATE INDEX IF NOT EXISTS idx_download_log_started
            ON download_log(started_at);
        """
    )


# ---------------------------------------------------------------------------
# Migration 014: manual Wanted-queue priority
#
# The Wanted queue defaults to date-added (FIFO) order. `priority` lets the user
# override that by dragging artist groups into a manual order on /ui/wanted.
# NULL means "automatic" (fall back to added_at); a non-NULL value is the manual
# rank, lower = higher in the queue. So an all-NULL table is pure date order, and
# an artist newly added to Wanted after a manual reorder stays NULL and therefore
# sorts behind the ranked ones — i.e. lands at the back of the queue.
# ---------------------------------------------------------------------------


def _m014_artist_priority(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE artists ADD COLUMN priority INTEGER")


# ---------------------------------------------------------------------------
# Migration 015: album title aliases (cross-source dedup memory)
#
# When two sources spell the same release differently ("Splitting The Atom" vs
# "Splitting The Atom EP"), the (artist_id, normalized_title) UNIQUE key lets
# both land as separate rows; the dedup pass merges them once their tracklists
# prove identical. This table remembers each merged-away variant so the *next*
# sync's upsert redirects it onto the canonical row instead of re-creating it
# (and re-fetching its tracks through the rate-limited proxy).
#
#   (artist_id, normalized_title) -> album_id  (the surviving canonical album)
#
# The PK mirrors the albums UNIQUE key so an upsert can resolve a variant title
# with a single keyed lookup. Both FKs cascade: dropping an artist or the
# canonical album clears its aliases, so a re-added album can't be shadowed by
# a stale redirect.
# ---------------------------------------------------------------------------


def _m015_album_aliases(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_aliases (
            artist_id        INTEGER NOT NULL
                REFERENCES artists(id) ON DELETE CASCADE,
            normalized_title TEXT    NOT NULL,
            album_id         INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            created_at       TEXT    NOT NULL,
            PRIMARY KEY (artist_id, normalized_title)
        );

        CREATE INDEX IF NOT EXISTS idx_album_aliases_album
            ON album_aliases(album_id);
        """
    )


# ---------------------------------------------------------------------------
# Migration 016: disable/enable accounts without deleting them
#
# `disabled` flags an account as suspended: it can't log in, and any live
# session is revoked on its next request (the auth middleware re-reads the row
# and treats a disabled user like a revoked one). Non-destructive — the row,
# role, name, password hash, and download-log references are untouched, so
# re-enabling restores access. DEFAULT 0 leaves every existing account active.
# ---------------------------------------------------------------------------


def _m016_users_disabled(conn: sqlite3.Connection) -> None:
    conn.execute(
        "ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0"
    )


# ---------------------------------------------------------------------------
# Migration 017: per-album file manifest (the remote-collection listing source)
#
# The download/audition serving layer needs, per owned album, the list of files
# that make up its directory (audio plus cover art, cues, logs — everything the
# ZIP carries) with each file's size. A local mount answers that with a live
# os.walk + stat; a remote collection reached over the tailnet cannot afford a
# per-file round trip at 600k tracks. The scanner already walks every album
# during `seekr scan`, so it records the manifest here and the remote backend
# serves listings and size previews straight from the DB — leaving the remote
# host responsible only for streaming bytes.
#
#   (album_id, relpath) -> size, mtime   relpath is POSIX, relative to the
#                                        album directory (not the music root),
#                                        so it's independent of albums.path and
#                                        the download's arc prefix.
#
# The FK cascades: dropping an album clears its manifest. A re-scan replaces an
# album's rows wholesale (delete + insert) so a removed file leaves no orphan.
# ---------------------------------------------------------------------------


def _m017_album_files(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_files (
            album_id INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            relpath  TEXT    NOT NULL,
            size     INTEGER NOT NULL,
            mtime    REAL    NOT NULL,
            PRIMARY KEY (album_id, relpath)
        );

        CREATE INDEX IF NOT EXISTS idx_album_files_album
            ON album_files(album_id);
        """
    )


# ---------------------------------------------------------------------------
# Migration 018: related-artists similarity edges (the Related Artists feature)
#
# Last.fm and ListenBrainz both expose a per-artist "similar artists" ranking,
# which sync unions into one list. Until now those edges were used only to seed
# imports and then discarded. This table persists them so the artist page can
# list the related artists you *own* (join to artists) and a discovery page can
# rank the related artists you *don't* own by how many of your artists point at
# them — without re-hitting the rate-limited APIs on every view.
#
#   one row per (owned source artist -> ranked neighbour)
#
# The neighbour is stored by name (+ its normalized form, matching
# artists.normalized_name so ownership can be resolved by a case/accent-folded
# name match) and its MusicBrainz id when the source supplied one (Last.fm often
# omits it). `rank` is the 0-based position in the merged similar list, which
# already encodes similarity ordering — no score is stored. A refresh replaces
# an artist's rows wholesale (delete + insert), like the other materialized
# tables; a fetch that yields nothing instead keeps any existing rows (with
# fetched_at re-stamped) or writes a single blank marker row, so the attempt
# is recorded and the artist isn't re-fetched until the TTL lapses (see
# Database.replace_artist_similar). The FK cascades: dropping an artist
# clears its edges.
# ---------------------------------------------------------------------------


def _m018_artist_similar(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS artist_similar (
            artist_id     INTEGER NOT NULL
                REFERENCES artists(id) ON DELETE CASCADE,
            neighbor_name TEXT    NOT NULL,
            neighbor_norm TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
            neighbor_mbid TEXT,
            rank          INTEGER NOT NULL,
            fetched_at    TEXT    NOT NULL,
            PRIMARY KEY (artist_id, rank)
        );

        -- Ownership resolution + discovery aggregation lookups (neighbour ->
        -- matching owned artist by mbid or folded name).
        CREATE INDEX IF NOT EXISTS idx_artist_similar_mbid
            ON artist_similar(neighbor_mbid);
        CREATE INDEX IF NOT EXISTS idx_artist_similar_norm
            ON artist_similar(neighbor_norm);
        """
    )


def _m019_album_source_id_indexes(conn: sqlite3.Connection) -> None:
    """Indexes for the scan's global album-id lookup.

    The scan's per-artist tiers can only see the bound artist's rows, so a
    release filed under a different contributor is invisible to them. The
    global lookup resolves an album by source id across the whole library,
    which without these is a full scan of ~1.4M rows per unmatched album.

    Partial (``WHERE ... IS NOT NULL``) because most rows hold at most one of
    the three: roughly half the library has no release-group id at all, and
    the Discogs/Deezer columns are sparser still.
    """
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_albums_deezer_album_id
            ON albums(deezer_album_id)
            WHERE deezer_album_id IS NOT NULL;

        CREATE INDEX IF NOT EXISTS idx_albums_discogs_master_id
            ON albums(discogs_master_id)
            WHERE discogs_master_id IS NOT NULL;

        CREATE INDEX IF NOT EXISTS idx_albums_mb_release_group_id
            ON albums(mb_release_group_id)
            WHERE mb_release_group_id IS NOT NULL;
        """
    )


def _m020_album_release_key(conn: sqlite3.Connection) -> None:
    """A per-row "which release is this" key, so tallies can count releases
    rather than rows.

    An album is filed once per credited artist (UNIQUE(artist_id,
    normalized_title)), which is what makes an artist page work — a
    collaboration has to appear under each contributor. The cost is that a
    release with N credited artists occupies N rows, so counting rows
    over-reports the library. On the production DB that is ~7.8k of 76.6k
    owned rows: compilations and classical anthologies credit up to ten
    artists apiece.

    The key is the first source release id the row carries, in
    MusicBrainz > Discogs > Deezer order, falling back to the row's own id so
    a row with no ids at all stays distinct from every other row (two albums
    that merely share a title are NOT the same release). The prefixes keep the
    id spaces from colliding — Discogs master 42 and Deezer album 42 are
    unrelated.

    The column is VIRTUAL (ALTER TABLE cannot add a STORED one) and costs
    nothing at write time; the indexes materialize it. Both are needed:
    COUNT(DISTINCT <expression>) builds a temp b-tree over every row (~35s at
    1.4M rows), while GROUP BY over these indexes is an ordered index-only
    scan (~0.5s). The (owned, release_key) index makes the owned tally a range
    scan of just the owned rows.

    Deliberately NOT a merge: dedupe.py collapses duplicate *rows*, and these
    are not duplicates — each is a real credit that must keep showing on its
    artist's page. This only changes how they are counted.
    """
    conn.executescript(
        """
        ALTER TABLE albums ADD COLUMN release_key TEXT
            GENERATED ALWAYS AS (
                COALESCE(
                    'mb:' || mb_release_group_id,
                    'dg:' || discogs_master_id,
                    'dz:' || deezer_album_id,
                    'row:' || id
                )
            ) VIRTUAL;

        CREATE INDEX IF NOT EXISTS idx_albums_release_key
            ON albums(release_key);

        CREATE INDEX IF NOT EXISTS idx_albums_owned_release_key
            ON albums(owned, release_key);
        """
    )


def _m021_album_search_index(conn: sqlite3.Connection) -> None:
    """Full-text index over album title + artist name, so the UI can search
    the catalogue rather than only the 15k artist names.

    Why FTS5 and not LIKE: the production catalogue is ~1.27M albums. A
    leading-wildcard `LIKE '%term%'` cannot use an index and scans every row;
    only a prefix match ('radioh%') would be fast, which is not the question
    the search box exists to answer. FTS5 also matches word-order-independently,
    so "dark side moon" finds "The Dark Side of the Moon".

    Why a self-contained table and not `content='albums'`: an external-content
    FTS5 table fetches column values from its content table, so every column it
    declares must exist there. The searchable text spans two tables — the album
    title and its artist's name — and `artist_name` is not a column of
    `albums`, so external content cannot serve it: even `SELECT COUNT(*)`
    fails with "no such column: T.artist_name". Pointing `content=` at a
    joining view would work, but then every read re-runs that join, including
    the ones FTS5 does internally. A plain table stores its own copy of two
    short strings per album, which is a few tens of MB at 1.27M rows and buys
    a search index that is self-sufficient.

    Why triggers and not a Python refresh call: `albums` has ~20 write sites
    in db.py. A derived table that depends on every writer remembering to
    refresh it has already gone stale in this codebase once (see the
    artist_genres materialization). A trigger fires in the database whatever
    wrote the row, so a future writer cannot forget.

    The UPDATE trigger is scoped `OF title, artist_id` so the ordinary
    hot-path writes — wanted, owned, monitored, path, updated_at — cost
    nothing. The artists trigger re-indexes an artist's albums when they are
    renamed, which is rare and worth the scan.
    """
    conn.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS album_search USING fts5(
            title,
            artist_name,
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS album_search_ai
        AFTER INSERT ON albums BEGIN
            INSERT INTO album_search(rowid, title, artist_name)
            VALUES (new.id, new.title,
                    (SELECT name FROM artists WHERE id = new.artist_id));
        END;

        CREATE TRIGGER IF NOT EXISTS album_search_ad
        AFTER DELETE ON albums BEGIN
            DELETE FROM album_search WHERE rowid = old.id;
        END;

        CREATE TRIGGER IF NOT EXISTS album_search_au
        AFTER UPDATE OF title, artist_id ON albums BEGIN
            DELETE FROM album_search WHERE rowid = old.id;
            INSERT INTO album_search(rowid, title, artist_name)
            VALUES (new.id, new.title,
                    (SELECT name FROM artists WHERE id = new.artist_id));
        END;

        CREATE TRIGGER IF NOT EXISTS album_search_artist_rename
        AFTER UPDATE OF name ON artists BEGIN
            DELETE FROM album_search
             WHERE rowid IN (SELECT id FROM albums WHERE artist_id = old.id);
            INSERT INTO album_search(rowid, title, artist_name)
            SELECT a.id, a.title, new.name
              FROM albums a WHERE a.artist_id = new.id;
        END;
        """
    )
    # Backfill, batched by id so a 1.27M-row catalogue does not build one
    # enormous statement. (FTS5's 'rebuild' command only works for an
    # external-content table, which this deliberately is not — see above.)
    #
    # Positional indexing throughout: migrations.run() is handed whatever
    # connection the caller has, and only db.Database sets row_factory=Row.
    # A migration that assumed named access would break for any other caller.
    row = conn.execute("SELECT COUNT(*) FROM album_search").fetchone()
    if row is not None and row[0]:
        return  # already populated (idempotent re-run)
    last_id = 0
    while True:
        rows = conn.execute(
            """
            SELECT a.id, a.title, ar.name
              FROM albums a JOIN artists ar ON ar.id = a.artist_id
             WHERE a.id > ?
             ORDER BY a.id
             LIMIT 5000
            """,
            (last_id,),
        ).fetchall()
        if not rows:
            break
        conn.executemany(
            "INSERT INTO album_search(rowid, title, artist_name) "
            "VALUES (?, ?, ?)",
            [(r[0], r[1], r[2]) for r in rows],
        )
        last_id = rows[-1][0]


def _m022_artists_dead_probe_index(conn: sqlite3.Connection) -> None:
    """Make the library status strip's "dead at source" count affordable.

    ``db.count_dead_at_source()`` runs on every library page view. Without this
    index it is a full ``SCAN`` of ``artists``, and that table carries ~31 MiB
    of ``profile`` bio text, so the scan pages all of it in: measured 65-88 ms
    at 18,165 artists / 1.41M albums, against a 50 ms budget. The album half was
    never the problem — it already resolves through the covering index
    ``idx_albums_artist_owned_monitored``.

    Partial, on exactly the predicate that query uses, for two reasons: the
    index holds only the rows the count can possibly care about, and SQLite can
    then satisfy the whole artist side from the index. Measured on a snapshot of
    the real catalogue:

        full table scan (before)                  65.5 ms
        covering index on the four columns        50.3 ms   (on the line)
        this partial index                        26.8 ms

    A plain covering index over (synced_at, discogs_id, mb_id, deezer_id) also
    works and lands right on the 50 ms line, which is no margin at all. This
    shape is 2.4x better and smaller.

    **The predicate must keep matching the query.** SQLite only uses a partial
    index when the statement's WHERE implies the index's WHERE. If
    ``count_dead_at_source``'s conditions are reworded, SQLite silently falls
    back to the full scan and the strip gets slow again rather than wrong —
    which is why ``tests/test_db.py`` asserts the query plan names this index.
    """
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_artists_dead_probe
            ON artists(id)
            WHERE synced_at IS NOT NULL
              AND (discogs_id IS NOT NULL
                   OR mb_id IS NOT NULL
                   OR deezer_id IS NOT NULL);
        """
    )


# ---------------------------------------------------------------------------
# Migration 023: where each artist cross-reference id came from
#
# A cross-ref id on `artists` can be a fact the caller supplied (an MBID typed
# into Add, or one Last.fm gave us) or a guess this codebase made by searching
# the source's catalogue for the artist's *name*. Nothing recorded which, and
# the two are not interchangeable:
#
#   - sync's `_resolve_distinct` refuses to attach a sibling id whose owning
#     row carries a contradicting `mb_id`. That refusal is only as good as the
#     mb_id it trusts, and a name-resolved one is a guess.
#   - `add_and_sync_artist` promotes the mb_id it was handed to
#     `authoritative_mb_id`. The name-based importers hand it a guess, which is
#     then granted the power to decide which sibling ids are attached.
#   - the merge page asks an operator to judge which rows are one artist.
#     "This id was guessed from a name" is the single most useful thing it
#     can tell them, and it could not. (That page ranked candidates when this
#     migration was written; B5 retired the ranking, and the marker moved to
#     the merge preview, which is where the id is actually chosen.)
#
#   'supplied' -> given by the caller       (a fact)
#   'name'     -> resolved from a name      (a guess)
#   'overlap'  -> resolved from a name, then confirmed by catalogue overlap
#   NULL       -> unknown; every row predating this migration
#
# No CHECK constraint: SQLite cannot add one with ALTER TABLE ADD COLUMN, and
# rebuilding `artists` (~31 MiB of bio text, several unique partial indexes)
# to gain one is not worth it. db.py validates against a fixed tuple instead,
# which it must do anyway because these column names are interpolated into SQL.
# ---------------------------------------------------------------------------


def _m023_artist_cross_ref_origin(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        ALTER TABLE artists ADD COLUMN mb_id_origin TEXT;
        ALTER TABLE artists ADD COLUMN deezer_id_origin TEXT;
        ALTER TABLE artists ADD COLUMN discogs_id_origin TEXT;
        """
    )


def _m024_artist_split_findings(conn: sqlite3.Connection) -> None:
    """Rows that sync observed holding two artists' catalogues.

    **Dropped again by m030.** Kept as written because migrations are replayed,
    not rewritten: a fresh database still creates this table and then drops it
    one step later. Nothing has written a finding since B5 retired the
    detection — see _m030_drop_artist_split_findings for why.

    One row per artist (PK on artist_id): a later sync restates the same
    question rather than adding a second one, so the upsert in db.py overwrites.
    `signature` names the cross-reference id pair the finding is about, which is
    what makes a dismissal precise — if either id changes the row is a different
    question and the dismissal lapses. The writer that rule lived in
    (db.record_split_finding) went with the detection; see m030.

    `evidence` is a JSON blob rather than columns: it is display-only, never
    queried, and its shape is artistsplit's business.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS artist_split_findings (
            artist_id    INTEGER PRIMARY KEY
                REFERENCES artists(id) ON DELETE CASCADE,
            signature    TEXT NOT NULL,
            detected_at  TEXT NOT NULL,
            evidence     TEXT NOT NULL,
            dismissed_at TEXT
        );

        -- The page lists open findings only; this keeps that an index seek
        -- rather than a scan of every finding ever recorded.
        CREATE INDEX IF NOT EXISTS idx_split_findings_open
            ON artist_split_findings(detected_at)
            WHERE dismissed_at IS NULL;
        """
    )


def _m025_album_discogs_release_id(conn: sqlite3.Connection) -> None:
    """The Discogs release id, for releases that have no master page.

    Discogs `/artists/{id}/releases` returns two item types. A `master` has a
    master page and a canonical, de-duplicated tracklist at /masters/{id}. A
    `release` is a standalone edition — singles, splits, promos — with no
    master, and its tracklist lives only at /releases/{id}. On a large artist
    the second kind is roughly half the catalogue.

    sync only ever stored the master id, so a standalone release landed with
    no source id in any column. _fetch_tracks_for_album then had nothing to
    call: it made no request, logged nothing, and returned no tracks, which
    left the album's tracks_synced_at NULL forever. Because
    artist_needs_track_sync counts such a row as outstanding work, the artist
    could never be stamped synced_at — defeating --skip-synced-within and
    making every sync redo the whole library.

    Nothing is back-filled: the id is not derivable from what is already
    stored, and the next sync of each artist fills it from the listing that
    was already being fetched. Existing rows stay NULL until then.

    The index mirrors m019's: partial, because most rows will never carry
    this id (MusicBrainz- and Deezer-anchored albums never do).
    """
    conn.executescript(
        """
        ALTER TABLE albums ADD COLUMN discogs_release_id INTEGER;

        CREATE INDEX IF NOT EXISTS idx_albums_discogs_release_id
            ON albums(discogs_release_id)
            WHERE discogs_release_id IS NOT NULL;
        """
    )


def _m026_album_provenance(conn: sqlite3.Connection) -> None:
    """Which (source, source_artist_id) each album arrived under.

    upsert_albums merges by (artist_id, normalized_title) and COALESCEs every
    source's ids onto one row, so after the merge "MusicBrainz returned this"
    and "Deezer returned this" are indistinguishable on `albums`. That is why
    a mis-resolved Deezer id was untraceable: 95.7% of album rows come from a
    sync, and nothing recorded which id fetched them.

    The key includes source_artist_id so an album keeps a record of EVERY id
    it has arrived under. That is not the collaboration case — albums.artist_id
    is a single FK with UNIQUE(artist_id, normalized_title), so a collaboration
    produces separate rows and could never collide here. The real cases are an
    artist's id changing, a quarantine promote/discard, and a merge re-homing
    albums.

    `quarantined` lives here rather than on `albums` for the same reason the
    table exists: a flag on `albums` would be laundered away by the COALESCE
    merge, while a flag per (album, source, source_artist_id) survives it.

    Nothing is back-filled. Which existing rows came from a guess is not
    knowable retroactively — m023's origin columns are NULL for all 18,188
    artists — so provenance starts accumulating from the next sync forward.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_provenance (
            album_id          INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            source            TEXT    NOT NULL,
            source_artist_id  TEXT    NOT NULL,
            origin            TEXT    NOT NULL,
            quarantined       INTEGER NOT NULL DEFAULT 0,
            first_seen        TEXT    NOT NULL,
            PRIMARY KEY (album_id, source, source_artist_id)
        );

        CREATE INDEX IF NOT EXISTS idx_album_provenance_artist
            ON album_provenance(source, source_artist_id);
        """
    )


def _m027_import_drops(conn: sqlite3.Connection) -> None:
    """Entries an import could not place, and what was tried (R19).

    R18 drops them rather than queueing them: an artist no source can place
    has no discography to fetch, and a row with no releases is an empty shell
    the operator has to delete by hand, which defeats the point of adding it.
    But a drop with no record makes the rule unfalsifiable -- the residue
    would be discarded with no way to ever check the assumption that
    justifies discarding it.

    Deliberately NOT a work queue. No status, no dismissed_at, no assignee.
    Recording is not escalating; the moment this grows an actionable column
    it has become the review list R18 exists to forbid.

    Keyed on (name, door) so a recurring import does not multiply rows --
    which door failed is part of the evidence, since an entry Spotify cannot
    place may be trivially placeable from Last.fm.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS import_drops (
            name               TEXT NOT NULL,
            door               TEXT NOT NULL,
            identifiers_tried  TEXT NOT NULL DEFAULT '',
            first_seen         TEXT NOT NULL,
            last_seen          TEXT NOT NULL,
            times_seen         INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (name, door)
        );
        """
    )


def _m028_identity_findings(conn: sqlite3.Connection) -> None:
    """Two things A5 found and deliberately did NOT act on.

    Both are logs, not queues. No status, no dismissed_at, no assignee --
    the same rule m027 carries, and for the same reason: the moment either
    grows an actionable column it has become the review list R18 forbids, by
    accretion rather than by decision.

    `anchor_disputes` — the reference set proves an artist id that is not the
    one the row was created under (R1, door two). For an import the add is
    refused; for an owned artist the row must exist because it is backed by
    files on disk, so the contradiction is recorded instead. Keyed on
    (source, declared, proved) so a recurring import does not multiply rows,
    and both ids are kept because "which wrong id" is the evidence.

    `proved_collisions` — an id A5 PROVED is already held by another row.
    Under the old rules that was two guesses disagreeing; under A5 it is
    evidence the two rows are one artist. Nothing is merged on it. R20 says
    merge and A9 says report when both rows own albums, and those contradict
    for exactly the population with the strongest evidence — so this makes
    the population countable and the rule gets chosen from data instead of
    from argument.

    Worth knowing what a collision looks like today, because it is not an
    error: db.add_artist catches the UNIQUE violation and returns the
    conflicting row with created=False, so the second artist is silently
    bound to the first and the caller is told "already known". This table is
    the only trace that anything happened.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS anchor_disputes (
            name        TEXT NOT NULL,
            source      TEXT NOT NULL,
            declared    TEXT NOT NULL,
            proved      TEXT NOT NULL,
            evidence    TEXT NOT NULL DEFAULT '',
            first_seen  TEXT NOT NULL,
            last_seen   TEXT NOT NULL,
            times_seen  INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (source, declared, proved)
        );

        CREATE TABLE IF NOT EXISTS proved_collisions (
            name               TEXT NOT NULL,
            column_name        TEXT NOT NULL,
            value              TEXT NOT NULL,
            held_by_artist_id  INTEGER,
            evidence           TEXT NOT NULL DEFAULT '',
            first_seen         TEXT NOT NULL,
            last_seen          TEXT NOT NULL,
            times_seen         INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (column_name, value)
        );
        """
    )


def _m029_track_duration(conn: sqlite3.Connection) -> None:
    """The per-track duration every source was already sending us.

    Deezer returns `duration` (integer seconds) in the same `/album/{id}/tracks`
    item the parser took `disk_number`, `track_position` and `title` from;
    Discogs writes it as "m:ss" text on each tracklist entry; MusicBrainz sends
    `length` in milliseconds on the track and again on its recording. All three
    parsers read the other fields out of those payloads and dropped this one,
    which is why 5.7.1 records stage 3 as unbuildable for want of durations to
    compare -- the data was fetched and paid for the whole time.

    NULL, not 0, for a track whose source gives no duration. The distinction is
    load-bearing rather than tidy: `identityproof._durationed` drops a track
    that carries no duration, because a title-only comparison is a name
    judgement wearing a tracklist's clothes -- but a zero would NOT be dropped,
    and would compare equal to every other zero. A DEFAULT 0 here would quietly
    make every un-synced track a zero-second one.

    Nothing is back-filled. The value is not derivable from what is stored, and
    the next track sync of each album fills it from the payload already being
    fetched -- the same rule m025 states for `discogs_release_id`.

    No index. Nothing looks a track up BY its duration; stage 3 reads a whole
    album's tracklist by `album_id`, which `idx_tracks_album_id` already serves.
    """
    conn.executescript(
        """
        ALTER TABLE tracks ADD COLUMN duration_s INTEGER;
        """
    )


def _m030_drop_artist_split_findings(conn: sqlite3.Connection) -> None:
    """Drop m024's table: nothing writes findings any more.

    B5 of the provenance work retired the sync-time detection that filled it.
    That detection compared the per-source release lists sync had just fetched
    and recorded a finding when two of them shared no title — one Seekr row's
    sources ranked against each other to decide identity, which §0.5 rule 6 of
    `docs/superpowers/specs/2026-08-02-collection-provenance-design.md`
    forbids. The remedy it fed (db.split_artist) is untouched and still
    reachable; only the automatic accusation is gone.

    **This destroys data and is not reversible.** The findings were derived
    observations, re-derivable in principle by re-running detection — except
    that detection no longer exists, so in practice they are gone. That is
    intended, and it is what the last snapshot held: 1,246 findings over
    18,235 artists, **not one of them with `dismissed_at` set**. Be exact
    about what that proves: a completed split deleted its own finding, so the
    table cannot show that no split ever ran. What it shows is that the page
    was never triaged — 1,246 open accusations and zero operator rulings
    among them — so no recorded judgement is lost here.

    The index goes with the table — SQLite drops an index when its table is
    dropped — but it is named explicitly so a reader does not have to know
    that, and so the statement is correct if the table was somehow already
    gone.
    """
    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_split_findings_open;
        DROP TABLE IF EXISTS artist_split_findings;
        """
    )


def _m031_provenance_quarantined_index(conn: sqlite3.Connection) -> None:
    """Make the quarantined rows findable without scanning the table.

    `album_provenance` is the LARGEST table in this schema -- 2,408,037 rows
    against `albums`' 1,753,596 on the 2026-08-15 production snapshot, because
    one album accumulates a row per id it has arrived under -- and
    `quarantined` had no index at all, because until the identity page nothing
    ever SELECTed on it. Writes reached it by primary key or by
    idx_album_provenance_artist; only a reader asking "what is quarantined?"
    pays for its absence.

    MEASURED on that snapshot before building this, against the page's real
    SQL rather than a simplified stand-in:

        quarantined_albums count      502 ms
        quarantined_ids count       1,328 ms
        the grouped summary     1,501-4,914 ms
        ------------------------------------
        whole page render       3.3-7.5 SECONDS, every view

    All three read the same 2.4M rows to find 46. PARTIAL on
    `WHERE quarantined = 1` so the index holds only those 46 -- the flag is
    overwhelmingly 0, so a full index would be 2.4M entries to answer a
    question about a handful, and would cost every provenance write.

    The column order is (source, source_artist_id) because the summary GROUPs
    by exactly that pair, so the grouping reads the index in order instead of
    building a temp b-tree; `album_id` rides along to keep the join's lookup
    off the table for the ids it needs.

    Cheap to BUILD, which is not a given here: the repo has a recorded case of
    a single CREATE INDEX costing ~33 s on this database, because SQLite scans
    every row to evaluate a partial index's WHERE even when almost none match.
    Measured on the same snapshot, this one takes **809 ms** over all 2,408,037
    rows -- comfortably inside the container's 90 s healthcheck start_period,
    so it does not put a deploy at risk.

    PARTIAL INDEXES REGRESS SILENTLY. SQLite uses one only when the query's
    WHERE provably implies the index's, so an innocuous edit to the predicate
    -- `quarantined` instead of `quarantined = 1`, or a wrapping function --
    drops it back to the 2.4M-row scan with no error and no warning, exactly
    the m022 lesson. tests/test_identity_page.py asserts EXPLAIN QUERY PLAN
    against the SHIPPED query string for this reason; do not relax it into a
    check that merely counts rows correctly, because the slow plan does too.
    """
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_album_provenance_quarantined
            ON album_provenance(source, source_artist_id, album_id)
         WHERE quarantined = 1;
        """
    )


def _m032_artist_blocks(conn: sqlite3.Connection) -> None:
    """The blocklist, moved out of three hardcoded sets and under the operator.

    Until now "Various Artists is blocked" meant three separate constants that
    could not be edited without a rebuild and had already drifted apart:

      * `trackbridge._VA_NAMES` (7 names), consumed by the pre-pool refusal in
        `sync.import_artists` -- the gate that keeps a 289,533-release-group
        compilation credit from holding a whole import for 1.2-2.1 hours.
      * `seekr._SKIP_ARTIST_NAMES` (8 names), the collection scan's bucket
        folder skip.
      * `seekr._VA_MB_UUIDS` (1 id), the same skip by MusicBrainz id.

    The first compared with a plain `.strip().lower()` and the other two with
    `artist_lookup_key`, so the same name could be blocked at one door and not
    the next. This table is one list behind all three.

    NOT a settings key. `settings.py`'s `csv` type splits on commas and
    validates against a fixed `choices` tuple, so it can hold neither
    "Earth, Wind & Fire" nor an MBID.

    `match_key` is `matching.normalize_title`, deliberately the SAME folding
    the `artists.normalized_name` column already stores (m011). That buys two
    things: the page's "already in your library" count is an indexed lookup on
    idx_artists_normalized_name rather than a scan of `artists` (31 MiB of bio
    text, which m021's lesson says a per-page-view query must never touch),
    and "V.A." / "VA" fold to one row instead of two. It IS more aggressive
    than the `artist_lookup_key` the scan used before -- punctuation is
    stripped and '&' folds to 'and' -- so the folder skip now catches a little
    more. That is the trade the operator control buys back: an over-block is
    one row-delete away, which it never was when the set was a constant.

    A row carries a name, an mb_id, or both. The partial unique indexes are
    what keep "block this twice" from becoming two rows; they are partial
    because the empty string is the "this row does not block by that key"
    marker and must be allowed to repeat.

    Seeded with the union of all three constants (15 raw names folding to 9
    distinct keys, plus the VA id) as ORDINARY ROWS. No builtin flag, no
    floor: the operator can delete any of them, including "Various Artists".
    Deleting that one re-admits the entry the pre-pool gate exists to refuse,
    which is why the page warns on it -- but the decision is theirs.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS artist_blocks (
            id         INTEGER PRIMARY KEY,
            name       TEXT NOT NULL DEFAULT '',
            match_key  TEXT NOT NULL DEFAULT '',
            mb_id      TEXT NOT NULL DEFAULT '',
            note       TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_artist_blocks_match_key
            ON artist_blocks(match_key) WHERE match_key != '';
        CREATE UNIQUE INDEX IF NOT EXISTS idx_artist_blocks_mb_id
            ON artist_blocks(mb_id) WHERE mb_id != '';
        """
    )

    now = datetime.now(timezone.utc).isoformat()
    # Display forms, in the order the page will show them. The folding
    # collapses "V.A."->"va" and "#Compilations"->"compilations", so the two
    # constants' 15 entries seed 9 name rows; INSERT OR IGNORE against the
    # partial unique index is what absorbs the overlap rather than a
    # hand-maintained de-duplicated list.
    seed_names = (
        ("Various Artists", "MusicBrainz holds 289,533 release groups here."),
        ("Various", ""),
        ("VA", ""),
        ("V.A.", ""),
        ("Various Artist", ""),
        ("Verschiedene", ""),
        ("Compilation", ""),
        ("Compilations", ""),
        ("#Compilations", ""),
        ("Non-Album", "beets' singleton bucket."),
        ("Verschillende artiesten", "beets' Dutch various-artists label."),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO artist_blocks"
        " (name, match_key, mb_id, note, created_at) VALUES (?, ?, '', ?, ?)",
        [(name, normalize_title(name), note, now)
         for name, note in seed_names],
    )
    conn.execute(
        "INSERT OR IGNORE INTO artist_blocks"
        " (name, match_key, mb_id, note, created_at) VALUES (?, '', ?, ?, ?)",
        ("Various Artists (MusicBrainz)",
         "89ad4ac3-39f7-470e-963a-56509c546377",
         "The MusicBrainz various-artists id, blocked by id so a translated "
         "or unusual credit name still gets caught.",
         now),
    )


def _m033_artists_local_source(conn: sqlite3.Connection) -> None:
    """Admit `source='local'` on artists: a row with no external identity.

    A blocked name is no longer only refused. When it has albums on disk --
    a "Various Artists" bucket folder -- the scan now holds it as a local
    placeholder so those albums stay listenable and downloadable, while the
    row is never resolved, synced or wanted. That row needs a source value
    that is honestly not one of the three catalogues; giving it a synthetic
    MusicBrainz id instead would hand a fake UUID to identityproof,
    artistresolve and the mb_id cross-ref lookups.

    SQLite cannot ALTER a CHECK, so the table is rebuilt. Three things make
    that more delicate than it looks, and all three are asserted by
    tests/test_migrations_local_source.py:

      * The new DDL is derived from sqlite_master rather than typed out.
        Later migrations appended eight columns (image, bio_source,
        meta_synced_at, normalized_name, priority and the three *_origin
        columns); a hand-written CREATE TABLE would silently drop whichever
        the author forgot, and `INSERT INTO new SELECT * FROM old` would
        still succeed if the count happened to line up.
      * `ALTER TABLE ... RENAME TO artists` re-parses every trigger in the
        schema, and album_search_ai (on `albums`) reads FROM artists -- which
        does not exist at that instant. Without legacy_alter_table=ON the
        rename fails outright with "error in trigger album_search_ai".
      * PRAGMA foreign_keys is a no-op INSIDE a transaction, and four tables
        (albums, artist_genres, album_aliases, artist_similar) cascade-delete
        from artists. Hence manages_own_tx=True, the commit before the
        pragmas, and the explicit BEGIN after them: dropping the old table
        with foreign keys still on would take the library with it.
    """
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table'"
        " AND name = 'artists'"
    ).fetchone()
    if ddl_row is None:                     # pragma: no cover - no such table
        return
    ddl = ddl_row[0]
    if "'local'" in ddl:                    # pragma: no cover - already wide
        return

    # Everything attached to the table that the DROP will take with it. Auto
    # indexes (UNIQUE(source, source_artist_id)) carry sql IS NULL and are
    # recreated by the new table's own constraint, so they are excluded.
    extras = [r[0] for r in conn.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name = 'artists'"
        " AND type IN ('index', 'trigger') AND sql IS NOT NULL"
    )]

    new_ddl, n = re.subn(
        r"CHECK\s*\(\s*source\s+IN\s*\([^)]*\)\s*\)",
        "CHECK(source IN ('discogs','musicbrainz','deezer','local'))",
        ddl,
    )
    if n != 1:
        raise RuntimeError(
            "m033: expected exactly one source CHECK on artists, found %d" % n
        )
    new_ddl = new_ddl.replace(
        "CREATE TABLE artists", "CREATE TABLE artists_m033_new", 1)

    conn.commit()                       # leave any implicit transaction
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("PRAGMA legacy_alter_table=ON")
    try:
        conn.execute("BEGIN")
        conn.execute(new_ddl)
        conn.execute("INSERT INTO artists_m033_new SELECT * FROM artists")
        conn.execute("DROP TABLE artists")
        conn.execute("ALTER TABLE artists_m033_new RENAME TO artists")
        for stmt in extras:
            conn.execute(stmt)
        _record(conn, "033_artists_local_source")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA legacy_alter_table=OFF")
        conn.execute("PRAGMA foreign_keys=ON")

    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise RuntimeError(f"m033: foreign_key_check failed: {bad!r}")


def _m034_album_merges(conn: sqlite3.Connection) -> None:
    """Where a merged-away album id went, so a caller holding it is not stranded.

    `album_aliases` (m015) keys on `(artist_id, normalized_title)` and exists to
    stop a future sync RE-CREATING a merged-away row. It cannot answer the other
    question -- "album 123 is gone, what replaced it?" -- because the old id is
    not in it. So every endpoint addressed by a victim's id 404s forever, and the
    404 is indistinguishable from a genuinely unknown album.

    That is not hypothetical: Soularr holds an album id for the whole download,
    and calls `DELETE /albums/<id>/wanted` when the import finishes. If a dedupe
    merge lands in that window the DELETE can never succeed, so the SURVIVOR stays
    wanted and is offered, downloaded and thrown away again.

    `old_album_id` deliberately carries NO foreign key -- the row it names is gone,
    which is the entire point. `survivor_album_id` cascades: if the survivor is
    itself deleted there is nothing left to redirect to, and a dangling redirect
    would be a 404 by a longer route.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_merges (
            old_album_id      INTEGER PRIMARY KEY,
            survivor_album_id INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            merged_at         TEXT    NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_album_merges_survivor
            ON album_merges(survivor_album_id);
        """
    )


def _m035_artists_sort_index(conn: sqlite3.Connection) -> None:
    """Widen idx_artists_normalized_name to (normalized_name, name).

    The library listing now sorts by ARTIST_ORDER_BY — `normalized_name, name`
    — so the rail, the divider bands and the row order all agree (see the
    comment on that constant). The narrow m011 index orders the first term but
    not the second, so SQLite read `name` back from the table for every row
    OFFSET skipped: 73 ms for one page at offset 9000, against 0.21 ms once
    `name` is in the index, because `artists` carries ~31 MiB of bio text.

    Same NAME as m011's index, one more column. Every prefix probe that used
    it — the A-Z rail, the topbar search, the blocklist's "already in your
    library" count — keeps working on the identical leading column, and gains
    a covering read for the `id, name` those queries select. So this replaces
    the index rather than adding a second one overlapping it.
    """
    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_artists_normalized_name;
        CREATE INDEX idx_artists_normalized_name
            ON artists(normalized_name, name);
        """
    )


def _m036_album_claims(conn: sqlite3.Connection) -> None:
    """Which worker currently holds an album. Fleet phase 1.

    `album_id` is the PRIMARY KEY, not a plain column: one claim per album is
    then enforced by the schema rather than by application logic, so two workers
    racing to claim the same album produce an IntegrityError instead of two
    valid-looking rows. Do not "relax" this into a compound key with `worker`.

    Deliberately NOT a retry ledger. There is no attempt count, no outcome and
    no backoff column, because failure still un-wants the album exactly as it
    always has (see the design's D5) -- so the only question this table answers
    is who holds what right now. A column recording failure here would create a
    second, competing account of an album's fate.

    ON DELETE CASCADE: a dedupe merge that deletes an album row takes its claim
    with it. A claim naming a row that no longer exists could never be released
    by its holder.

    `expires_at` is an INTEGER epoch, NOT the TEXT ISO timestamp the rest of the
    schema uses, because it is the one column here that is COMPARED rather than
    displayed. A lexicographic comparison of ISO strings happens to work only
    while both sides are produced by the identical formatter -- change one to a
    space separator, or to seconds precision, or to a naive datetime, and every
    lease silently becomes immortal or already dead, with no test able to catch
    it because both sides would be equally wrong. An integer cannot be got wrong
    that way. claimed_at/renewed_at stay TEXT: they are read by humans debugging
    a fleet, never compared.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_claims (
            album_id   INTEGER PRIMARY KEY
                           REFERENCES albums(id) ON DELETE CASCADE,
            worker     TEXT    NOT NULL,
            claimed_at TEXT    NOT NULL,
            renewed_at TEXT    NOT NULL,
            expires_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_album_claims_expiry
            ON album_claims(expires_at);
        CREATE INDEX IF NOT EXISTS idx_album_claims_worker
            ON album_claims(worker);
        """
    )


def _m037_download_workers(conn: sqlite3.Connection) -> None:
    """The fleet's download stacks. Phase 2.

    SELF-REGISTERED SINCE m039 (design D7). `base_url`, `api_key` and
    `host_key` are written by the STACK, via
    POST /downloader/workers/{name}/checkin, not by an operator.

    This deliberately lifts the prohibition this docstring used to state --
    that a worker may never write its own base_url, because identity is
    asserted rather than authenticated (D6). D6 ALREADY accepts that a worker
    can assert its own name and steal another's claims, on the grounds that the
    fleet sits on the tailnet behind the same boundary that protects the
    collection agent. The base_url guard was a narrower belt added at
    implementation time, beyond what D6 itself claimed, and the operator
    accepted the residual explicitly (2026-09-02): a compromised download node
    being able to drive Seekr's control functions is not the problem you have
    once that node is compromised.

    TWO CONTROLS REMAIN, and they are the ones that matter:
      - D9: a check-in naming a row held by a DIFFERENT instance_id is refused,
        so a stack cannot move another stack's base_url at all.
        THIS HOLDS ONLY WHILE instance_id IS NOT READABLE BY A STACK. It is not
        a secret and must not be treated as one, but it IS the discriminator,
        and every stack presents the same SEEKR_API_KEY -- so an endpoint that
        returns it hands the answer to exactly the party the rule exists to
        stop. main._clean_worker withholds it from GET /downloader/workers for
        that reason, and any new reader of this table has the same obligation.
      - D10: a self-asserted base_url is bounded to the tailnet, because
        downloader.py sends the ROW's api_key to the ROW's base_url on the
        queue and command paths -- so an unbounded assertion is lateral
        movement BETWEEN stacks, not merely "this node is compromised".
    The operator PUT is NOT bounded: an operator may legitimately point Seekr
    anywhere, and that path was always operator-only.

    A row may still be CREATED by a claim (touch_worker), so an operator can
    see a stack that has started talking; such a row has an empty base_url and
    an empty instance_id, which makes it ADOPTABLE by the first check-in that
    presents its name.

    `enabled` lets an operator take a stack out of the fan-out without deleting
    its row and losing first_seen. A disabled worker is not queried and not
    shown as unhealthy; it is simply not part of the pool.

    No foreign key to album_claims.worker on purpose: claims are keyed on a
    name that may have no registry row yet, and a claim must never fail because
    the operator has not registered the stack.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS download_workers (
            name       TEXT    PRIMARY KEY,
            base_url   TEXT    NOT NULL DEFAULT '',
            api_key    TEXT    NOT NULL DEFAULT '',
            enabled    INTEGER NOT NULL DEFAULT 1,
            first_seen TEXT    NOT NULL,
            last_seen  TEXT    NOT NULL
        );
        """
    )


def _m038_fleet_alerts(conn: sqlite3.Connection) -> None:
    """What has already been said, so it is not said again. Phase 5b.

    An alert about a condition that persists must fire on the TRANSITION, not
    on every sweep, or the operator mutes the channel and every future alert
    goes with it. That needs somewhere to remember the last state announced for
    each subject, and it has to survive a restart -- otherwise every boot
    re-announces every stack that was already known to be down.

    Keyed by an opaque string (`worker:<name>`) rather than a foreign key to
    download_workers: an alert about a worker that has since been forgotten is
    still a thing that was said, and a CASCADE would erase the record of it and
    re-announce on re-registration. The prefix also leaves room for other
    subjects without a migration.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS fleet_alerts (
            key        TEXT PRIMARY KEY,
            state      TEXT NOT NULL,
            changed_at TEXT NOT NULL
        );
        """
    )


def _m039_worker_identity_and_departure(conn: sqlite3.Connection) -> None:
    """Who a registered stack IS, and whether it is still here. Design D7-D10, D16.

    Self-registration means the stack writes its own row, so Seekr needs to
    tell "the same stack coming back" (idempotent -- accept the new address)
    from "a different stack taking the name" (refuse). `instance_id` is that
    discriminator. It is NOT a secret and must never be documented as one: the
    moment it is treated as a credential it becomes the enrolment story D7
    rejected.

    DEFAULT '' IS THE ADOPTION PATH. A row an operator registered by PUT before
    this migration has an empty instance_id, and the first check-in presenting
    that name claims it -- keeping first_seen and the alert history m038 exists
    to preserve. Without the default this migration would strand the existing
    production stack under a name it could never re-take.

    `departed_at` is NULL = present, a timestamp = this stack announced it was
    leaving (D13). A STATE, NEVER A DELETE: C3's rule is that absent means
    disabled, not deleted, and PN specifically needs to know that this stack
    DEPARTED rather than never existing.

    `host_key` is the SSH host key of the machine this stack runs on, declared
    in the stack's own config.ini and passed through so PN can pin the host
    before gathering from it. Soularr never uses it.

    `last_checkin` is liveness for the CHECK-IN, and it is deliberately not
    last_seen. last_seen means LAST TOOK WORK and fleet.stale_workers reads it;
    a periodic check-in stamping it would keep a daemon that had stopped
    claiming looking alive and disable worker-down alerting fleet-wide. NULL
    means never checked in, which is not evidence of silence -- the expiry
    sweep (D16) skips a NULL rather than departing a row that predates this.
    """
    conn.executescript(
        """
        ALTER TABLE download_workers
            ADD COLUMN instance_id TEXT NOT NULL DEFAULT '';
        ALTER TABLE download_workers ADD COLUMN departed_at TEXT;
        ALTER TABLE download_workers
            ADD COLUMN host_key TEXT NOT NULL DEFAULT '';
        ALTER TABLE download_workers ADD COLUMN last_checkin TEXT;
        """
    )


def _m040_album_scan_signatures(conn: sqlite3.Connection) -> None:
    """The incremental scan's signature cache, moved out of a JSON file.

    It lived at $XDG_CACHE_HOME/seekr/scan-state-<hash>.json on whichever host
    ran the CLI, keyed on the ABSOLUTE album path. That made the same album a
    different entry under the agent's /music than under a host mount, so
    switching collection mode silently invalidated the entire cache with no
    indication it had happened -- the next run simply re-walked everything and
    nobody could tell that from a slow disk. `album_relpath` is the only key
    stable across both backends, and it is the same spelling `album_files`
    already uses, so one album has one spelling everywhere in the schema.

    Living in the database also means a REBUILD DROPS IT along with everything
    else. That closes a real trap: `--incremental` reacts only to filesystem
    changes, so after a drop-and-reimport it skipped precisely the folders the
    rebuild had un-owned, and the operator had to remember to run one full scan
    to reconverge. Now there is no stale cache left to mislead it.

    `root_key` distinguishes COLLECTIONS, not mounts. A deployment that scans
    one collection has exactly one value for it; it exists so a second
    collection root cannot collide with the first. **It must never be derived
    from the mount path or the collection mode** -- doing so reintroduces the
    absolute-path bug this migration exists to fix.

    `newest_mtime` is in NANOSECONDS (st_mtime_ns), which overflows 32 bits.
    SQLite INTEGER is 64-bit so the column is fine as declared; the note is
    here because a reader that narrows it corrupts every signature silently.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_scan_signatures (
            root_key      TEXT    NOT NULL,
            album_relpath TEXT    NOT NULL,
            file_count    INTEGER NOT NULL,
            total_size    INTEGER NOT NULL,
            newest_mtime  INTEGER NOT NULL,
            scanned_at    TEXT    NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (root_key, album_relpath)
        );
        """
    )


# ---------------------------------------------------------------------------
# Migration 041: the on-disk track index
#
# What the FILES say, per file -- as against `tracks`, which is what the
# SOURCES say a release contains. Two different facts from two different
# places, so two different tables; nothing here reconciles them.
#
#   (album_id, relpath) -> title, track_artist, disc_no, track_no, duration_s
#
# `relpath` is POSIX and relative to the album directory: the same spelling
# `album_files` stores, which is what makes the two joinable. A test asserts
# that identity against the parser, because it is the whole join key.
#
# Every tag column is NULLABLE and UNDEFAULTED, for the reason m029 gives
# about `tracks.duration_s`: a DEFAULT 0 would quietly turn every unindexed
# track into a zero-second one, and zero compares equal to zero.
#
# The FK cascades from `albums`, matching album_files/tracks/album_genres:
# dropping an album clears its index.
#
# There is deliberately NO foreign key to album_files(album_id, relpath),
# tempting as the composite is. `set_album_files_bulk` rewrites an album's
# manifest wholesale -- DELETE then INSERT -- on every scan that touches the
# album, including a scan run with the index flag OFF. A cascade from there
# would destroy an index a previous run paid ten hours to build. Instead the
# index is read only through a JOIN to album_files, so a row whose file has
# gone is invisible, and re-indexing an album replaces its set wholesale,
# which prunes the strays at the moment the truth is next known.
#
# No separate index on album_id: the composite primary key is a left-prefix
# index on it already.
# ---------------------------------------------------------------------------


def _m041_album_track_tags(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS album_track_tags (
            album_id     INTEGER NOT NULL
                REFERENCES albums(id) ON DELETE CASCADE,
            relpath      TEXT    NOT NULL,
            title        TEXT,
            track_artist TEXT,
            disc_no      INTEGER,
            track_no     INTEGER,
            duration_s   INTEGER,
            PRIMARY KEY (album_id, relpath)
        );
        """
    )


# ---------------------------------------------------------------------------
# Migration 042: FTS5 over the track index
#
# Same tokenizer and the same trigger-maintained shape as m021's
# `album_search`, for the reason m021 states: a trigger fires whatever wrote
# the row, so a writer added later cannot forget to reindex.
#
# `rowid` mirrors album_track_tags' implicit rowid. FTS5 has no composite
# rowid, and (album_id, relpath) is a composite, so the implicit one is the
# only handle -- which is also why the writer must DELETE-then-plain-INSERT
# rather than INSERT OR REPLACE: a replace reuses the row without firing the
# delete trigger unless recursive_triggers is on, and the FTS would drift.
#
# (A foreign-key CASCADE from `albums` DOES fire the row-level AFTER DELETE
# trigger even at recursive_triggers=0 -- verified against SQLite directly,
# not assumed -- so dropping an album clears its FTS rows too.)
#
# `album_title` and `artist_name` are denormalised at write time so a track
# can be found by the album or artist it belongs to. Denormalised means
# staleable, so the two UPDATE triggers on `albums`/`artists` re-index a
# renamed album's or artist's tracks -- bounded by the OWNED albums an artist
# has, because nothing else is ever indexed.
#
# No backfill: album_track_tags is created empty one migration earlier, so
# there is nothing yet to index.
# ---------------------------------------------------------------------------


def _m042_track_search(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS track_search USING fts5(
            title,
            track_artist,
            album_title,
            artist_name,
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS track_search_ai
        AFTER INSERT ON album_track_tags BEGIN
            INSERT INTO track_search
                (rowid, title, track_artist, album_title, artist_name)
            VALUES (
                new.rowid,
                COALESCE(new.title, ''),
                COALESCE(new.track_artist, ''),
                COALESCE((SELECT title FROM albums WHERE id = new.album_id), ''),
                COALESCE((SELECT ar.name FROM albums al
                            JOIN artists ar ON ar.id = al.artist_id
                           WHERE al.id = new.album_id), '')
            );
        END;

        CREATE TRIGGER IF NOT EXISTS track_search_ad
        AFTER DELETE ON album_track_tags BEGIN
            DELETE FROM track_search WHERE rowid = old.rowid;
        END;

        CREATE TRIGGER IF NOT EXISTS track_search_au
        AFTER UPDATE OF title, track_artist ON album_track_tags BEGIN
            UPDATE track_search
               SET title        = COALESCE(new.title, ''),
                   track_artist = COALESCE(new.track_artist, '')
             WHERE rowid = new.rowid;
        END;

        -- Scoped `OF title, artist_id` so the hot-path album writes (owned,
        -- wanted, monitored, path, updated_at) cost nothing, exactly as m021
        -- scopes its own albums trigger.
        CREATE TRIGGER IF NOT EXISTS track_search_album_au
        AFTER UPDATE OF title, artist_id ON albums BEGIN
            UPDATE track_search
               SET album_title = COALESCE(new.title, ''),
                   artist_name = COALESCE((SELECT name FROM artists
                                            WHERE id = new.artist_id), '')
             WHERE rowid IN (SELECT rowid FROM album_track_tags
                              WHERE album_id = new.id);
        END;

        CREATE TRIGGER IF NOT EXISTS track_search_artist_au
        AFTER UPDATE OF name ON artists BEGIN
            UPDATE track_search
               SET artist_name = COALESCE(new.name, '')
             WHERE rowid IN (SELECT t.rowid FROM album_track_tags t
                               JOIN albums a ON a.id = t.album_id
                              WHERE a.artist_id = new.id);
        END;
        """
    )


def _m043_album_durations_checked_at(conn: sqlite3.Connection) -> None:
    """When the duration backfill last asked the sources about this album.

    m029 said "nothing is back-filled; the next track sync fills it". There is
    no next sync: an album with a tracklist is never fetched again (only
    tracks_synced_at IS NULL is), so every album synced before m029 kept NULL
    durations. MEASURED 2026-09-23 on a copy of the production library: 14% of
    tracks had one, and household-name studio albums had none, although every
    source now returns them. sync.backfill_wanted_durations fills the wanted
    albums in place; this stamp stops it re-asking about an album no source can
    help, for DURATION_RECHECK_DAYS.

    Epoch seconds, like album_claims.expires_at: it is compared, never shown.
    NULL = never checked. No index: the backfill's query is driven by the
    wanted-album index and reads this per candidate.
    """
    conn.executescript(
        """
        ALTER TABLE albums ADD COLUMN durations_checked_at INTEGER;
        """
    )


def _m044_player_state(conn: sqlite3.Connection) -> None:
    """The global player's queue, per user (spec 2026-09-24 §4).

    Reverses the v1 music-player non-goal "no server-side queue": v1 was an
    audition player, and a queue that dies with the tab is the wrong shape
    for a player people use.

    state_json is OPAQUE client state -- the queue, its index, the loop mode
    and whether the player is closed. Nothing queries into it and nothing
    joins it, which is why it is a blob and not a player_queue_items table.
    position_s has its own column because it is written far more often than
    the rest (a heartbeat while playing). revision counts queue saves; a
    position save carries the revision it belongs to and is ignored when it
    is stale, so an old tab cannot write its index into a newer queue.

    ON DELETE CASCADE: foreign_keys is on for every connection (db.py
    _connect), so deleting a user drops their queue.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS player_state (
            user_id     INTEGER PRIMARY KEY
                        REFERENCES users(id) ON DELETE CASCADE,
            state_json  TEXT    NOT NULL,
            position_s  REAL    NOT NULL DEFAULT 0,
            revision    INTEGER NOT NULL DEFAULT 0,
            updated_at  TEXT    NOT NULL
        );
        """
    )


def _m045_symbol_album_keys(conn: sqlite3.Connection) -> None:
    """Re-key albums whose title folded to the empty normalized_title.

    normalize_title strips all punctuation, so every symbol-only title ("+",
    "×", "÷") was stored under "" and, the albums table being UNIQUE on
    (artist_id, normalized_title), an artist's symbol-only albums were upserted
    into ONE row. matching.album_key now keeps the symbols. Such an artist has
    at most one "" row; re-keying it from its current title lets the next sync
    reattach that row and insert the albums it had swallowed, rather than
    creating a duplicate of it. A title that still keys to "" is left alone.
    """
    rows = conn.execute(
        "SELECT id, title FROM albums WHERE normalized_title = ''"
    ).fetchall()
    conn.executemany(
        "UPDATE albums SET normalized_title = ? WHERE id = ?",
        [(album_key(r[1] or ""), r[0]) for r in rows
         if album_key(r[1] or "")],
    )


def _m046_worker_overflow(conn: sqlite3.Connection) -> None:
    """Where a download stack offloads completed albums when its disk fills.

    Written by the STACK at check-in, exactly like host_key (m039), and read by
    PN, which derives one gather source per DISTINCT storage box from these
    columns. '' / 0 means the stack declares no overflow. See
    docs/superpowers/specs/2026-09-26-soularr-overflow-offload-design.md §4.
    """
    conn.executescript(
        """
        ALTER TABLE download_workers
            ADD COLUMN overflow_host TEXT NOT NULL DEFAULT '';
        ALTER TABLE download_workers
            ADD COLUMN overflow_port INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE download_workers
            ADD COLUMN overflow_user TEXT NOT NULL DEFAULT '';
        ALTER TABLE download_workers
            ADD COLUMN overflow_path TEXT NOT NULL DEFAULT '';
        ALTER TABLE download_workers
            ADD COLUMN overflow_host_key TEXT NOT NULL DEFAULT '';
        """
    )


def _m047_forget_unindexed_scan_signatures(conn: sqlite3.Connection) -> None:
    """Forget cached scan signatures whose album has no track index.

    Every scan now maintains the track index (m041), and an incremental scan
    skips the tag read for any album still at its cached signature -- that
    skip is what makes indexing on every scan affordable. But until now
    indexing was the opt-in `--index-tracks`, so the cache holds signatures
    recorded by scans that never read tags. Left in place, each would keep
    its album unindexed for good: its files never change, so it is never
    re-read.

    Forgetting a signature costs one re-read of that album on the next
    incremental scan and nothing else -- the scan only ever adds ownership.
    An album that already has index rows keeps its signature. Kept even
    though its index might be stale (changed between an indexing scan and a
    non-indexing one): that needs a scan without the flag after a change,
    and a non-incremental scan rebuilds the whole index if it ever matters.
    """
    # Uncorrelated on purpose: albums.path has no index, so a correlated
    # EXISTS would scan every album once per cached signature (~70k). This
    # builds the indexed-path set once. `path IS NOT NULL` is load-bearing:
    # a single NULL in a NOT IN list makes the test NULL for every row, and
    # the DELETE would silently remove nothing.
    conn.execute(
        """
        DELETE FROM album_scan_signatures
         WHERE album_relpath NOT IN (
            SELECT a.path FROM albums a
             WHERE a.path IS NOT NULL
               AND EXISTS (SELECT 1 FROM album_track_tags t
                            WHERE t.album_id = a.id))
        """
    )


def _m048_album_tracks_checked_at(conn: sqlite3.Connection) -> None:
    """When a track fetch last found that no source has a tracklist for this
    album, with every source answering.

    artist_needs_track_sync counts any monitored, unowned album with
    tracks_synced_at NULL as outstanding work, and sync_artist stamps
    synced_at only when there is none. An album no source can give a
    tracklist for -- no source id left at all, or every source answering
    empty -- therefore blocked its artist's synced_at forever, and every
    --skip-synced-within sync re-pulled that artist's whole discography.
    MEASURED 2026-10-02 on the 2026-09-26 snapshot: 1,545 such albums with no
    source id at all, in 302 artists holding 293k albums between them
    (Mozart, Beethoven, Bach, ...). m025 fixed one cause of the id-less rows;
    these are rows the sources no longer list under that title, so no sync
    refills their ids.

    Written only after a strict pass in which every source answered (see
    sync._confirm_no_tracklist), so an outage is never recorded as a verdict.
    An album checked within TRACKS_RECHECK_DAYS is not outstanding work.
    Epoch seconds, like durations_checked_at (m043). NULL = never checked.
    """
    conn.executescript(
        """
        ALTER TABLE albums ADD COLUMN tracks_checked_at INTEGER;
        """
    )


def _m049_title_triggers_skip_unchanged(conn: sqlite3.Connection) -> None:
    """Fire the albums title triggers only when the title or artist CHANGES.

    SQLite fires `AFTER UPDATE OF title` whenever `title` is in the SET list,
    whether or not its value changed. db.upsert_albums' conflict arm always
    sets title (to a CASE that usually keeps the old one), so every album a
    sync re-upserted -- once per source, under the global write lock --
    rewrote its album_search row and the track_search row of every
    album_track_tags row it has. MEASURED 2026-10-02 on a scratch DB: 2,000
    unchanged albums with 12 tag rows each re-upserted in 325 ms with the old
    triggers, 47 ms with these.

    Same bodies as m021 and m042; only the WHEN clause is new. `IS NOT`
    because either side may be NULL.
    """
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS album_search_au;
        CREATE TRIGGER album_search_au
        AFTER UPDATE OF title, artist_id ON albums
        WHEN old.title IS NOT new.title OR old.artist_id IS NOT new.artist_id
        BEGIN
            DELETE FROM album_search WHERE rowid = old.id;
            INSERT INTO album_search(rowid, title, artist_name)
            VALUES (new.id, new.title,
                    (SELECT name FROM artists WHERE id = new.artist_id));
        END;

        DROP TRIGGER IF EXISTS track_search_album_au;
        CREATE TRIGGER track_search_album_au
        AFTER UPDATE OF title, artist_id ON albums
        WHEN old.title IS NOT new.title OR old.artist_id IS NOT new.artist_id
        BEGIN
            UPDATE track_search
               SET album_title = COALESCE(new.title, ''),
                   artist_name = COALESCE((SELECT name FROM artists
                                            WHERE id = new.artist_id), '')
             WHERE rowid IN (SELECT rowid FROM album_track_tags
                              WHERE album_id = new.id);
        END;
        """
    )


def _m050_new_source_id_clears_checked_stamps(conn: sqlite3.Connection) -> None:
    """A new source id on an album clears its "every source answered" stamps.

    durations_checked_at (m043) and tracks_checked_at (m048) each record that
    the sources were asked about an album and this was their answer, and keep
    it off the work list for 30 days. Both answers were given by the sources
    the album had ids for AT THE TIME. An id that arrives later -- an artist
    newly linked to MusicBrainz, a Deezer id resolved by title, a Discogs
    master found by a later listing -- names a source that was never asked,
    so the stamp no longer describes the album. Since 2026-10-03 a tracklist
    fetch stamps durations_checked_at too, which made this common: a sync
    that fetched the tracks before the album's MusicBrainz id existed parked
    it for 30 days.

    A trigger rather than code in each writer: four paths write these ids
    (db.upsert_albums' conflict arm and its COALESCE update,
    update_album_source_id, set_album_release_group_id), and any new one
    would have to remember. Fires only on a value that is new and not NULL,
    so the upsert re-writing an unchanged id costs nothing. The body updates
    neither id column, so it cannot fire itself.
    """
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS albums_new_source_id_clears_checked;
        CREATE TRIGGER albums_new_source_id_clears_checked
        AFTER UPDATE OF discogs_master_id, discogs_release_id,
                        mb_release_group_id, deezer_album_id ON albums
        WHEN (new.discogs_master_id IS NOT NULL
              AND new.discogs_master_id IS NOT old.discogs_master_id)
          OR (new.discogs_release_id IS NOT NULL
              AND new.discogs_release_id IS NOT old.discogs_release_id)
          OR (new.mb_release_group_id IS NOT NULL
              AND new.mb_release_group_id IS NOT old.mb_release_group_id)
          OR (new.deezer_album_id IS NOT NULL
              AND new.deezer_album_id IS NOT old.deezer_album_id)
        BEGIN
            UPDATE albums
               SET durations_checked_at = NULL, tracks_checked_at = NULL
             WHERE id = new.id
               AND (durations_checked_at IS NOT NULL
                    OR tracks_checked_at IS NOT NULL);
        END;
        """
    )


def _m051_worker_offload_mode(conn: sqlite3.Connection) -> None:
    """How a download stack offloads: 'pn' or 'rclone' ([Offload] mode).

    Written by the STACK at check-in, like the overflow_* columns (m046), and
    read by PN, which does not gather from a stack in mode = rclone: that
    stack's own rclone move empties it. 'pn' for every existing row, because
    every stack registered before this column was gathered from.
    """
    conn.execute(
        "ALTER TABLE download_workers "
        "ADD COLUMN offload_mode TEXT NOT NULL DEFAULT 'pn'"
    )


def _m052_password_reset(conn: sqlite3.Connection) -> None:
    """Email password reset, temporary passwords, My account.

    users.email is optional and unique case-insensitively (partial index, so
    any number of NULLs). must_change_password / temp_password_set_at mark an
    admin-issued temporary password. Reset tokens store only a SHA-256 hex and
    use epoch-second REALs: db._now() isoformat strings are not fixed width
    and cannot be compared as text. Invalidated tokens keep their row (used_at
    set) because the per-hour issue cap counts them.
    """
    conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    conn.execute(
        "ALTER TABLE users ADD COLUMN must_change_password "
        "INTEGER NOT NULL DEFAULT 0"
    )
    conn.execute("ALTER TABLE users ADD COLUMN temp_password_set_at TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX users_email_nocase "
        "ON users(email COLLATE NOCASE) WHERE email IS NOT NULL"
    )
    conn.execute(
        """
        CREATE TABLE password_reset_tokens (
            id          INTEGER PRIMARY KEY,
            user_id     INTEGER NOT NULL
                        REFERENCES users(id) ON DELETE CASCADE,
            token_hash  TEXT NOT NULL UNIQUE,
            created_at  REAL NOT NULL,
            expires_at  REAL NOT NULL,
            used_at     REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX idx_reset_tokens_user_created "
        "ON password_reset_tokens(user_id, created_at)"
    )


MIGRATIONS: list[tuple[str, Callable[[sqlite3.Connection], None], bool]] = [
    ("001_initial_schema", _m001_initial_schema, False),
    ("002_unique_cross_refs", _m002_unique_cross_refs, False),
    ("003_settings", _m003_settings, False),
    ("004_genres", _m004_genres, False),
    ("005_artists_name_index", _m005_artists_name_index, False),
    ("006_artist_meta", _m006_artist_meta, False),
    ("007_album_path", _m007_album_path, False),
    ("008_users", _m008_users, False),
    ("009_user_role_rename", _m009_user_role_rename, False),
    ("010_artist_genres", _m010_artist_genres, False),
    ("011_artists_normalized_name", _m011_artists_normalized_name, False),
    ("012_users_name", _m012_users_name, False),
    ("013_download_log", _m013_download_log, False),
    ("014_artist_priority", _m014_artist_priority, False),
    ("015_album_aliases", _m015_album_aliases, False),
    ("016_users_disabled", _m016_users_disabled, False),
    ("017_album_files", _m017_album_files, False),
    ("018_artist_similar", _m018_artist_similar, False),
    ("019_album_source_id_indexes", _m019_album_source_id_indexes, False),
    ("020_album_release_key", _m020_album_release_key, False),
    ("021_album_search_index", _m021_album_search_index, False),
    ("022_artists_dead_probe_index", _m022_artists_dead_probe_index, False),
    ("023_artist_cross_ref_origin", _m023_artist_cross_ref_origin, False),
    ("024_artist_split_findings", _m024_artist_split_findings, False),
    ("025_album_discogs_release_id", _m025_album_discogs_release_id, False),
    ("026_album_provenance", _m026_album_provenance, False),
    ("027_import_drops", _m027_import_drops, False),
    ("028_identity_findings", _m028_identity_findings, False),
    ("029_track_duration", _m029_track_duration, False),
    ("030_drop_artist_split_findings", _m030_drop_artist_split_findings,
     False),
    ("031_provenance_quarantined_index", _m031_provenance_quarantined_index,
     False),
    ("032_artist_blocks", _m032_artist_blocks, False),
    ("033_artists_local_source", _m033_artists_local_source, True),
    ("034_album_merges", _m034_album_merges, False),
    ("035_artists_sort_index", _m035_artists_sort_index, False),
    ("036_album_claims", _m036_album_claims, False),
    ("037_download_workers", _m037_download_workers, False),
    ("038_fleet_alerts", _m038_fleet_alerts, False),
    ("039_worker_identity_and_departure",
     _m039_worker_identity_and_departure, False),
    ("040_album_scan_signatures", _m040_album_scan_signatures, False),
    ("041_album_track_tags", _m041_album_track_tags, False),
    ("042_track_search", _m042_track_search, False),
    ("043_album_durations_checked_at", _m043_album_durations_checked_at, False),
    ("044_player_state", _m044_player_state, False),
    ("045_symbol_album_keys", _m045_symbol_album_keys, False),
    ("046_worker_overflow", _m046_worker_overflow, False),
    ("047_forget_unindexed_scan_signatures",
     _m047_forget_unindexed_scan_signatures, False),
    ("048_album_tracks_checked_at", _m048_album_tracks_checked_at, False),
    ("049_title_triggers_skip_unchanged", _m049_title_triggers_skip_unchanged,
     False),
    ("050_new_source_id_clears_checked_stamps",
     _m050_new_source_id_clears_checked_stamps, False),
    ("051_worker_offload_mode", _m051_worker_offload_mode, False),
    ("052_password_reset", _m052_password_reset, False),
]


def run(conn: sqlite3.Connection) -> None:
    """Run all pending migrations in order."""
    _ensure_migrations_table(conn)

    for entry in MIGRATIONS:
        # Tolerate the legacy 2-tuple form for forward compatibility with
        # any external callers (defaults to managed transaction).
        if len(entry) == 3:
            name, fn, manages_own_tx = entry
        else:
            name, fn = entry  # type: ignore[misc]
            manages_own_tx = False

        if _already_applied(conn, name):
            continue
        log.info("Applying migration: %s", name)

        if manages_own_tx:
            # Migration handles its own transactional safety and is
            # responsible for calling _record() on success.
            fn(conn)
            # Safety net: if a self-managed migration forgot to record
            # itself, do it here so we never silently re-run it.
            if not _already_applied(conn, name):
                with conn:
                    _record(conn, name)
        else:
            _run_atomically(conn, fn, name)


def _run_atomically(conn: sqlite3.Connection, fn, name: str) -> None:
    """Apply one managed migration and record it, all or nothing.

    `with conn:` alone is not atomic here: nearly every migration uses
    executescript(), which in legacy transaction mode COMMITs first and then
    runs each statement on its own. A migration failing partway used to leave
    its earlier DDL applied but unrecorded, and a re-run of a non-idempotent
    ALTER TABLE ... ADD COLUMN then failed on every boot. With autocommit=False
    executescript does no transaction control, so the script, the _record()
    and the commit share one transaction and a failure rolls all of it back.
    """
    prior = conn.autocommit
    if conn.in_transaction:
        conn.commit()  # executescript used to commit this anyway
    conn.autocommit = False
    try:
        fn(conn)
        _record(conn, name)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.autocommit = prior
        # autocommit=False reopens a transaction after commit/rollback, and
        # restoring legacy mode leaves it open. This is the DB's cached
        # per-thread connection, so close it rather than pin a snapshot.
        if conn.in_transaction:
            conn.commit()
