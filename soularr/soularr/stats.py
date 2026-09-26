"""
Optional SQLite statistics capture served to Seekr via /api/stats.

Records three grains of data per Soularr run:
  - runs:      one summary row per cycle (timings + counts).
  - albums:    one row per album outcome (imported / search_failed / no_match /
               download_failed / deferred / needs_review / duplicate), with quality and peer
               aggregates.
  - transfers: one row per file (peer, size, bytes, speed, final state, retries).

Everything here is strictly best-effort. The recorder is created only when
enable_stats is set; otherwise soularr.stats_recorder is None and every capture
function below is a no-op. Crucially, no failure in this module may ever abort a
download run, so every public entry point swallows its own exceptions — a
broken/locked/unwritable stats DB must not cost a single download. The FIRST
failure per entry point is logged at warning and the rest at debug, so a DB that
breaks after startup is discoverable without the volume growing with the run
(see _log_stats_failure).

Concurrency: completed-album imports run on worker threads
(monitor.threaded_import), so record_album is called off the main thread. A single
connection (check_same_thread=False) is shared and every write is serialised by a
lock. WAL journal mode lets the separate API server process read while a run writes.
"""
import os
import sqlite3
import logging
import threading
from datetime import datetime, timedelta

import soularr

logger = logging.getLogger("soularr")

TS_FORMAT = "%Y-%m-%dT%H:%M:%S"
SCHEMA_VERSION = 5

# Wall-clock windows the /api/stats read API buckets by (rolling back from now).
# "all" means no cutoff (lifetime). Unknown windows fall back to DEFAULT_WINDOW.
DEFAULT_WINDOW = "7d"

# Depth of the recent imports/review/failures lists /api/stats serves. The
# default is what the panel rendered before it could page; the ceiling is what
# stops a hand-typed ?limit=100000 turning one poll into a whole-history dump
# on every stack, every 60 seconds.
RECENT_LIMIT_DEFAULT = 25
RECENT_LIMIT_MAX = 250
WINDOW_DELTAS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "all": None,
}


def recent_limit(limit):
    """Clamp a caller-supplied recent-list depth to [1, RECENT_LIMIT_MAX].

    Absent, junk or non-positive values fall back to RECENT_LIMIT_DEFAULT: like
    `window`, this arrives from a query param, and the read path must never fail
    a stats fetch over one a caller typed wrong.
    """
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return RECENT_LIMIT_DEFAULT
    if value < 1:
        return RECENT_LIMIT_DEFAULT
    return min(value, RECENT_LIMIT_MAX)


def _window_cutoff(window):
    """TS_FORMAT cutoff string for a window, or None for 'all' (no filter).

    recorded_at is stored as a zero-padded local-time string, so a lexicographic
    recorded_at >= cutoff comparison is a correct chronological one. Unknown
    windows fall back to DEFAULT_WINDOW rather than erroring — the read path must
    never fail a stats fetch over a bad query param.
    """
    if window not in WINDOW_DELTAS:
        window = DEFAULT_WINDOW
    delta = WINDOW_DELTAS[window]
    if delta is None:
        return None
    return (datetime.now() - delta).strftime(TS_FORMAT)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at           TEXT,
    finished_at          TEXT,
    duration_seconds     REAL,
    wanted_count         INTEGER,
    filtered_count       INTEGER,
    in_flight_count      INTEGER,
    searched_count       INTEGER,
    queued_count         INTEGER,
    imported_count       INTEGER,
    failed_search_count  INTEGER,
    no_match_count       INTEGER,
    failed_download_count INTEGER,
    deferred_count       INTEGER,
    needs_review_count   INTEGER,
    duplicate_count      INTEGER,
    discarded_count      INTEGER,
    corrupt_count        INTEGER,
    bytes_downloaded     INTEGER,
    search_seconds       REAL,
    monitor_seconds      REAL,
    exit_status          TEXT
);
CREATE TABLE IF NOT EXISTS albums (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER,
    album_id      INTEGER,
    artist        TEXT,
    title         TEXT,
    year          TEXT,
    release_type  TEXT,
    filetype      TEXT,
    track_count   INTEGER,
    match_ratio   REAL,
    outcome       TEXT,
    file_count    INTEGER,
    bytes         INTEGER,
    peer_count    INTEGER,
    retries       INTEGER,
    recorded_at   TEXT
);
CREATE TABLE IF NOT EXISTS transfers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER,
    album_row_id      INTEGER,
    filename          TEXT,
    file_dir          TEXT,
    username          TEXT,
    size              INTEGER,
    bytes_transferred INTEGER,
    average_speed     INTEGER,
    state             TEXT,
    retry             INTEGER,
    disk_no           INTEGER
);
CREATE INDEX IF NOT EXISTS idx_albums_run ON albums(run_id);
CREATE INDEX IF NOT EXISTS idx_albums_album ON albums(album_id);
CREATE INDEX IF NOT EXISTS idx_transfers_run ON transfers(run_id);
CREATE INDEX IF NOT EXISTS idx_transfers_user ON transfers(username);
"""

# Outcome counts derived back into the runs row at finish time.
_OUTCOME_COLUMNS = {
    "imported": "imported_count",
    "search_failed": "failed_search_count",
    "no_match": "no_match_count",
    "download_failed": "failed_download_count",
    "deferred": "deferred_count",
    # beets backend: downloaded fine but MusicBrainz couldn't confidently match
    # it, so the album was parked in needs_review_dir for a manual `beet import`.
    "needs_review": "needs_review_count",
    # beets backend: matched confidently, but the library already had it, so the
    # import was skipped and the album diverted to duplicates_dir. This is a
    # download that was paid for and thrown away -- the wasted-bandwidth signal.
    "duplicate": "duplicate_count",
    # beets backend: downloaded fine, but the best match was not worth a
    # human's review, so the discard plugin disposed of it. Like `duplicate`
    # this is bandwidth that was paid for and thrown away -- and unlike
    # `needs_review` there is no folder left to find it in, so the count here
    # is the only record that it happened.
    "discarded": "discarded_count",
    # Downloaded in full, but a file failed audio validation (importer.
    # _validation_ok, enforce mode), so the album was rolled back, its files
    # deleted, and it went back to wanted. Bandwidth paid for and thrown away.
    "corrupt": "corrupt_count",
}

# EVERY outcome string written by stats_record_grab / stats_record_wanted must be
# a key above, or it is recorded in albums.outcome and then never rolled up: no
# runs column, no /api/stats figure, nothing in the UI. `duplicate` sat in that
# blind spot for months and made the duplicate-divert rate unmeasurable exactly
# when it was needed. tests/test_stats.py::TestOutcomeCoverage source-scans the
# call sites and fails if a new outcome appears without a column here.


class StatsRecorder:
    """Owns the SQLite connection and the in-progress run row. Thread-safe."""

    def __init__(self, conn):
        self._conn = conn
        self._lock = threading.Lock()
        self._run_id = None
        # Run-summary fields populated by different layers (cli/grab cycle) as the
        # values become known; merged into the runs row at finish_run.
        self._run_fields = {}

    def start_run(self):
        now = datetime.now().strftime(TS_FORMAT)
        with self._lock:
            # Idempotent: startup recovery opens the run before the cycle's own
            # start_run (recovered outcomes must land inside an open run or
            # record_album drops them); the cycle's later call joins that run
            # instead of starting a second row.
            if self._run_id is not None:
                return
            # Close out runs a hard-killed process (SIGKILL, power loss) left
            # unfinished — without this they read as "running" forever, with a
            # live-computed duration that grows without bound. The true end time
            # is unknowable, so duration_seconds stays NULL.
            self._conn.execute(
                "UPDATE runs SET finished_at = ?, exit_status = 'aborted' "
                "WHERE finished_at IS NULL",
                (now,),
            )
            cur = self._conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now,))
            self._run_id = cur.lastrowid
            self._run_fields = {}
            self._conn.commit()

    def set_run_fields(self, **fields):
        with self._lock:
            self._run_fields.update(fields)
            # Write immediately so the in-progress run row is readable before
            # finish_run. finish_run still writes these as a safety net.
            if self._run_id is not None and fields:
                cols = ", ".join(f"{k} = ?" for k in fields)
                self._conn.execute(
                    f"UPDATE runs SET {cols} WHERE id = ?",
                    (*fields.values(), self._run_id),
                )
                self._conn.commit()

    def record_album(self, *, outcome, album_id, artist, title, year="",
                     release_type="", filetype="", files=None,
                     track_count=None, match_ratio=None):
        files = files or []
        peers = {f.get("username") for f in files if f.get("username")}
        total_bytes = 0
        retries = 0
        for f in files:
            status = f.get("status") or {}
            total_bytes += status.get("bytesTransferred") or 0
            retries += f.get("retry") or 0
        with self._lock:
            if self._run_id is None:
                return
            try:
                cur = self._conn.execute(
                    "INSERT INTO albums (run_id, album_id, artist, title, year, "
                    "release_type, filetype, track_count, match_ratio, outcome, "
                    "file_count, bytes, peer_count, retries, recorded_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self._run_id, album_id, artist, title, year, release_type,
                     filetype, track_count, match_ratio, outcome, len(files),
                     total_bytes, len(peers), retries,
                     datetime.now().strftime(TS_FORMAT)),
                )
                album_row_id = cur.lastrowid
                for f in files:
                    status = f.get("status") or {}
                    self._conn.execute(
                        "INSERT INTO transfers (run_id, album_row_id, filename, "
                        "file_dir, username, size, bytes_transferred, average_speed, "
                        "state, retry, disk_no) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (self._run_id, album_row_id, f.get("filename"),
                         f.get("file_dir"), f.get("username"), f.get("size"),
                         status.get("bytesTransferred"), status.get("averageSpeed"),
                         status.get("state"), f.get("retry") or 0, f.get("disk_no")),
                    )
                self._conn.commit()
            except Exception:
                # Drop the half-written album/transfer rows so a later commit on
                # this shared connection can't persist a partial album (album row
                # without its transfers). Re-raise for the caller's wrapper to log.
                self._conn.rollback()
                raise

    def finish_run(self, exit_status="ok", retention_runs=0, retention_days=0):
        with self._lock:
            if self._run_id is None:
                return
            run_id = self._run_id
            # Derive outcome counts and total bytes from the album rows just written
            # rather than threading them through every caller.
            counts = {col: 0 for col in _OUTCOME_COLUMNS.values()}
            bytes_downloaded = 0
            for outcome, n, b in self._conn.execute(
                "SELECT outcome, COUNT(*), COALESCE(SUM(bytes), 0) "
                "FROM albums WHERE run_id = ? GROUP BY outcome", (run_id,)
            ):
                col = _OUTCOME_COLUMNS.get(outcome)
                if col:
                    counts[col] = n
                if outcome == "imported":
                    bytes_downloaded = b
            row = self._conn.execute(
                "SELECT started_at FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            now = datetime.now()
            duration = None
            if row and row[0]:
                try:
                    duration = (now - datetime.strptime(row[0], TS_FORMAT)).total_seconds()
                except (ValueError, TypeError):
                    duration = None
            fields = {
                "finished_at": now.strftime(TS_FORMAT),
                "duration_seconds": duration,
                "bytes_downloaded": bytes_downloaded,
                "exit_status": exit_status,
                **counts,
                **self._run_fields,
            }
            cols = ", ".join(f"{k} = ?" for k in fields)
            self._conn.execute(
                f"UPDATE runs SET {cols} WHERE id = ?",
                (*fields.values(), run_id),
            )
            if retention_days and retention_days > 0:
                self._prune_by_days(retention_days)
            if retention_runs and retention_runs > 0:
                self._prune(retention_runs)
            self._conn.commit()
            self._run_id = None

    def prune(self, retention_runs=0, retention_days=0):
        """Apply the configured retention caps outside a run boundary — called on
        the daemon's periodic maintenance tick so a long continuous session (one
        run spanning weeks) stays bounded without waiting for the next restart.
        A no-op when neither cap is set."""
        with self._lock:
            if retention_days and retention_days > 0:
                self._prune_by_days(retention_days)
            if retention_runs and retention_runs > 0:
                self._prune(retention_runs)
            self._conn.commit()

    def _prune_by_days(self, retention_days):
        """Delete albums/transfers older than retention_days (by recorded_at),
        plus any finished run row past the cutoff that has no albums left. The
        open run (finished_at IS NULL) and its rows are always kept."""
        cutoff = (datetime.now() - timedelta(days=retention_days)).strftime(TS_FORMAT)
        self._conn.execute(
            "DELETE FROM transfers WHERE album_row_id IN "
            "(SELECT id FROM albums WHERE recorded_at < ?)",
            (cutoff,),
        )
        self._conn.execute("DELETE FROM albums WHERE recorded_at < ?", (cutoff,))
        # Drop now-empty finished runs so discrete mode's per-cycle run rows don't
        # accumulate unboundedly; keep the currently-open run regardless.
        self._conn.execute(
            "DELETE FROM runs WHERE finished_at IS NOT NULL AND finished_at < ? "
            "AND id NOT IN (SELECT DISTINCT run_id FROM albums WHERE run_id IS NOT NULL)",
            (cutoff,),
        )

    def _prune(self, retention_runs):
        """Keep only the newest retention_runs runs, cascading albums/transfers."""
        row = self._conn.execute(
            "SELECT id FROM runs ORDER BY id DESC LIMIT 1 OFFSET ?",
            (retention_runs,),
        ).fetchone()
        if not row:
            return
        cutoff = row[0]
        self._conn.execute("DELETE FROM transfers WHERE run_id <= ?", (cutoff,))
        self._conn.execute("DELETE FROM albums WHERE run_id <= ?", (cutoff,))
        self._conn.execute("DELETE FROM runs WHERE id <= ?", (cutoff,))

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


def init_stats_db(path):
    """Open (creating if needed) the stats DB and ensure the schema exists."""
    conn = sqlite3.connect(path, check_same_thread=False)
    # PRAGMA journal_mode reports failure by VALUE, never by exception: it returns
    # the mode actually in effect, so a rejected WAL is indistinguishable from a
    # successful one unless the result is read. Some filesystems — network mounts
    # especially — cannot do WAL, and SQLite quietly stays on rollback journalling.
    #
    # That matters because this module's whole cross-process design rests on WAL
    # (see the module docstring): under rollback journalling a writer takes an
    # EXCLUSIVE lock that blocks readers, so the API server's reads start hitting
    # "database is locked" after the 5s default timeout, _read_rows swallows the
    # sqlite3.Error and returns [], and the stats page reads as empty exactly while
    # a run is writing. Nothing else would ever say why, so say it here.
    row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    mode = (row[0] if row else "") or ""
    if mode.lower() != "wal":
        logger.warning(
            f"stats: could not enable WAL journal mode on {path} (it is "
            f"'{mode or 'unknown'}'). This usually means the filesystem does not "
            f"support WAL — a network mount, typically. Statistics will still be "
            f"recorded, but a run writing to the DB now blocks the API from "
            f"reading it, so the statistics page may appear empty while a run is "
            f"active. Putting the stats DB on local storage restores it."
        )
    conn.executescript(_SCHEMA)
    # v1 -> v2: CREATE TABLE IF NOT EXISTS doesn't touch a pre-existing runs
    # table, so add columns introduced after v1 in place. Column-presence is the
    # real check (idempotent, works even if user_version was never advanced).
    existing = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
    if "needs_review_count" not in existing:
        conn.execute("ALTER TABLE runs ADD COLUMN needs_review_count INTEGER")
    # v2 -> v3: same treatment for duplicate_count. Rows written before it
    # existed stay NULL; stats_recent_runs COALESCEs to a count over albums, so
    # the history reads correctly rather than as a run of zeros.
    if "duplicate_count" not in existing:
        conn.execute("ALTER TABLE runs ADD COLUMN duplicate_count INTEGER")
    # v3 -> v4: same treatment for discarded_count.
    if "discarded_count" not in existing:
        conn.execute("ALTER TABLE runs ADD COLUMN discarded_count INTEGER")
    # v4 -> v5: same treatment for corrupt_count.
    if "corrupt_count" not in existing:
        conn.execute("ALTER TABLE runs ADD COLUMN corrupt_count INTEGER")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
    return conn


def create_stats_recorder(path):
    """
    Build a StatsRecorder backed by the DB at path, or return None if the DB
    can't be opened — stats are optional and must never block a run from starting.
    """
    try:
        return StatsRecorder(init_stats_db(path))
    except (sqlite3.Error, OSError) as ex:
        logger.warning(f"Statistics disabled: could not open stats DB at {path}: {ex}")
        return None


# --------------------------------------------------------------------------- #
# Capture entry points — safe no-ops when stats are disabled or on any error.
# Callers invoke these unconditionally as soularr.<name>; the recorder lookup and
# error handling live here so the rest of the codebase stays free of stats guards.
# --------------------------------------------------------------------------- #

# Entry points that have already reported a failure at warning level.
#
# Everything here swallows at debug so a broken stats DB can never cost a
# download or spam the log of an otherwise healthy run. But debug is not shown in
# production, so a DB that breaks AFTER startup was completely invisible:
# create_stats_recorder warns only at open time, and every capture below then
# dropped its record with no signal at all. The stats page would simply stop
# advancing and nothing would say why.
#
# The FIRST failure per entry point is promoted to warning — enough for an
# operator to learn once that telemetry stopped — and the rest stay at debug so
# the volume stays bounded no matter how long the run is.
#
# Not reset on a later success: that would mean touching every success path for
# the marginal case of a DB that breaks, recovers, and breaks again. The set is a
# process-lifetime "telemetry has failed at least once" mark, and the recorder is
# rebuilt on the next start anyway.
#
# record_album runs on monitor worker threads, so this is written from more than
# one thread and takes a lock like every other shared mutable in this codebase.
_warned_failures = set()
_warned_failures_lock = threading.Lock()


def _log_stats_failure(what):
    """Log a swallowed stats failure: once at warning, thereafter at debug."""
    with _warned_failures_lock:
        first = what not in _warned_failures
        _warned_failures.add(what)
    if first:
        logger.warning(
            f"stats: {what} failed — statistics may be incomplete from here on. "
            f"Downloads are unaffected. Further stats failures log at debug.",
            exc_info=True,
        )
    else:
        logger.debug(f"stats: {what} failed", exc_info=True)


def stats_start_run():
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.start_run()
    except Exception:
        _log_stats_failure("start_run")


def stats_set_run_fields(**fields):
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.set_run_fields(**fields)
    except Exception:
        _log_stats_failure("set_run_fields")


def stats_finish_run(exit_status="ok"):
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.finish_run(
            exit_status=exit_status,
            retention_runs=soularr.stats_retention_runs or 0,
            retention_days=soularr.stats_retention_days or 0,
        )
    except Exception:
        _log_stats_failure("finish_run")


def stats_prune():
    """Apply retention caps mid-session (daemon maintenance tick). No-op when
    stats are disabled or neither retention cap is configured."""
    rec = soularr.stats_recorder
    if rec is None:
        return
    if not (soularr.stats_retention_days or soularr.stats_retention_runs):
        return
    try:
        rec.prune(
            retention_runs=soularr.stats_retention_runs or 0,
            retention_days=soularr.stats_retention_days or 0,
        )
    except Exception:
        _log_stats_failure("prune")


def stats_close():
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.close()
    except Exception:
        _log_stats_failure("close")


def _track_count(album):
    """Total tracks across all media of a wanted record (defensive)."""
    try:
        return sum(len(medium.get("tracks", [])) for medium in album.get("media", []))
    except (TypeError, AttributeError):
        return None


def stats_record_wanted(album, outcome, track_count=None):
    """Record an album outcome from a Seekr wanted record (no files queued)."""
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.record_album(
            outcome=outcome,
            album_id=album.get("id"),
            artist=album.get("artistName", ""),
            title=album.get("title", ""),
            year=(album.get("releaseDate") or "")[0:4],
            release_type=album.get("release_type", "Album"),
            track_count=track_count if track_count is not None else _track_count(album),
        )
    except Exception:
        _log_stats_failure("record_wanted")


def stats_record_grab(album_data, outcome, album_id=None):
    """Record an album outcome from a grab_list entry (queued, has files+status)."""
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.record_album(
            outcome=outcome,
            album_id=album_id if album_id is not None else album_data.get("album_id"),
            artist=album_data.get("artist", ""),
            title=album_data.get("title", ""),
            year=album_data.get("year", ""),
            release_type=album_data.get("release_type", "Album"),
            filetype=album_data.get("filetype", ""),
            files=album_data.get("files", []),
            track_count=album_data.get("track_count"),
            match_ratio=album_data.get("match_ratio"),
        )
    except Exception:
        _log_stats_failure("record_grab")


# --------------------------------------------------------------------------- #
# Read API for /api/stats. Works from a separate process and
# tolerates a missing/empty DB by returning empties. Each read accepts either a
# DB path (opens a short-lived connection for that one query) or an already-open
# connection, so the endpoint can serve every panel from a single connection via
# stats_overview() instead of opening one per query.
# --------------------------------------------------------------------------- #

# Whether the read path is currently unable to reach the DB.
#
# Every failed read used to log its own warning. One /api/stats request runs six
# panel queries, so a DB the reader cannot open produced a warning per query per
# request for as long as it lasted — 84 lines in one short observed window, none
# of which said what the reader should conclude. This reports the START of an
# outage once and then drops to debug, so the log says "reads are broken" rather
# than repeating "a read broke".
#
# Unlike the capture-side _warned_failures, this RESETS on a successful read.
# That side is a process-lifetime mark on a recorder that is rebuilt at the next
# start; this side lives in the long-running API process and the fault genuinely
# clears on its own (the DB becomes readable again the moment whatever held it
# lets go). An operator wants the recovery as well as the onset, and wants a
# second outage reported rather than swallowed because a first one happened
# hours ago.
_read_failing = False
_read_failing_lock = threading.Lock()


def _note_read_failure(error):
    """First failure of an outage logs at warning; the rest at debug."""
    global _read_failing
    with _read_failing_lock:
        first = not _read_failing
        _read_failing = True
    if first:
        logger.warning(
            f"stats: cannot read the statistics DB: {error}. The statistics page "
            f"will show as empty until this clears — downloads are unaffected. "
            f"Further read failures log at debug until it recovers."
        )
    else:
        logger.debug(f"stats: read query failed: {error}")


def _note_read_success():
    """Re-arm the warning, and say so once when an outage ends."""
    global _read_failing
    with _read_failing_lock:
        recovered = _read_failing
        _read_failing = False
    if recovered:
        logger.info("stats: the statistics DB is readable again.")


def _read_rows(db, query, params=()):
    if isinstance(db, sqlite3.Connection):
        try:
            rows = [dict(r) for r in db.execute(query, params)]
        except sqlite3.Error as ex:
            _note_read_failure(ex)
            return []
        _note_read_success()
        return rows
    path = db
    if not path or not os.path.exists(path):
        # Neither a failure nor a successful read: an absent DB is a definite
        # answer, so it must not clear an outage flag or raise one.
        return []
    try:
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(query, params)]
        finally:
            conn.close()
    except sqlite3.Error as ex:
        _note_read_failure(ex)
        return []
    _note_read_success()
    return rows


def stats_recent_runs(db, limit=50):
    # For in-progress runs (finished_at IS NULL), derive live values:
    #   duration_seconds — elapsed seconds from started_at using localtime so
    #     the comparison is correct regardless of the host's UTC offset (started_at
    #     is stored as local time via datetime.now()).
    #   imported_count / bytes_downloaded — aggregated from the albums table since
    #     those columns are only written to runs at finish_run time.
    # set_run_fields writes wanted_count immediately; searched_count is written at
    # end-of-stream in windowed mode, so a live COUNT(*) from albums is used as a
    # fallback for in-progress runs.
    return _read_rows(
        db,
        "SELECT r.id, r.started_at, r.finished_at, "
        # Live-elapsed fallback ONLY for genuinely in-progress rows: an aborted
        # run (closed by the next start_run) keeps duration NULL, it must not
        # read as a figure that grows with every refresh.
        "COALESCE(r.duration_seconds, "
        "    CASE WHEN r.finished_at IS NULL THEN "
        "    CAST((julianday('now', 'localtime') - julianday(r.started_at)) * 86400 AS INTEGER)"
        "    END"
        ") AS duration_seconds, "
        "r.wanted_count, r.filtered_count, r.in_flight_count, "
        "COALESCE(r.searched_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id)"
        ") AS searched_count, "
        "r.queued_count, "
        "COALESCE(r.imported_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'imported')"
        ") AS imported_count, "
        "COALESCE(r.failed_search_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'search_failed')"
        ") AS failed_search_count, "
        "COALESCE(r.no_match_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'no_match')"
        ") AS no_match_count, "
        "COALESCE(r.failed_download_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'download_failed')"
        ") AS failed_download_count, "
        "COALESCE(r.deferred_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'deferred')"
        ") AS deferred_count, "
        "COALESCE(r.needs_review_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'needs_review')"
        ") AS needs_review_count, "
        "COALESCE(r.duplicate_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'duplicate')"
        ") AS duplicate_count, "
        "COALESCE(r.discarded_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'discarded')"
        ") AS discarded_count, "
        "COALESCE(r.corrupt_count, "
        "    (SELECT COUNT(*) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'corrupt')"
        ") AS corrupt_count, "
        "COALESCE(r.bytes_downloaded, "
        "    (SELECT COALESCE(SUM(a.bytes), 0) FROM albums a WHERE a.run_id = r.id AND a.outcome = 'imported')"
        ") AS bytes_downloaded, "
        "r.search_seconds, r.monitor_seconds, r.exit_status "
        "FROM runs r ORDER BY r.id DESC LIMIT ?",
        (limit,),
    )


def stats_totals(db, cutoff=None):
    # "imported" and "bytes_downloaded" are read directly from the albums table
    # (like "failed") so the current in-progress run is reflected before
    # finish_run commits the summary columns to the runs table.
    # "failed" must be a distinct-album count — a failed album returns to the
    # wanted list and is retried every run/cycle, so counting rows would re-count
    # the same album and balloon the figure; DISTINCT keeps it honest within the
    # window too. Imported / needs_review albums leave the wanted list after the
    # first success and can't recur, so a plain COUNT(*) is safe and accurate.
    # cutoff (a recorded_at floor, or None) scopes every count to the selected
    # wall-clock window; the (:cutoff IS NULL OR ...) form makes it a no-op for
    # the lifetime ("all") window.
    rows = _read_rows(
        db,
        "SELECT "
        "(SELECT COUNT(*) FROM albums WHERE outcome = 'imported' "
        "   AND (:cutoff IS NULL OR recorded_at >= :cutoff)) AS imported, "
        "(SELECT COUNT(DISTINCT album_id) FROM albums "
        " WHERE outcome IN ('search_failed', 'no_match', 'download_failed', 'corrupt') "
        " AND album_id IS NOT NULL "
        " AND (:cutoff IS NULL OR recorded_at >= :cutoff)) AS failed, "
        # needs_review: download succeeded, only the autotag is pending — not
        # counted as "failed".
        "(SELECT COUNT(*) FROM albums WHERE outcome = 'needs_review' "
        "   AND (:cutoff IS NULL OR recorded_at >= :cutoff)) AS needs_review, "
        # discarded: also a successful download, and also not "failed" — but
        # unlike needs_review no folder is left anywhere, so this count is the
        # only surviving record that the album was ever here.
        "(SELECT COUNT(*) FROM albums WHERE outcome = 'discarded' "
        "   AND (:cutoff IS NULL OR recorded_at >= :cutoff)) AS discarded, "
        # corrupt: rejected by audio validation. COUNT(*), not DISTINCT: every
        # rejection is a separate download that was thrown away.
        "(SELECT COUNT(*) FROM albums WHERE outcome = 'corrupt' "
        "   AND (:cutoff IS NULL OR recorded_at >= :cutoff)) AS corrupt, "
        "(SELECT COALESCE(SUM(bytes), 0) FROM albums WHERE outcome = 'imported' "
        "   AND (:cutoff IS NULL OR recorded_at >= :cutoff)) AS bytes_downloaded",
        {"cutoff": cutoff},
    )
    return rows[0] if rows else {}


def stats_quality_breakdown(db, cutoff=None):
    return _read_rows(
        db,
        "SELECT filetype, COUNT(*) AS albums, COALESCE(SUM(bytes), 0) AS bytes "
        "FROM albums WHERE outcome = 'imported' AND filetype != '' "
        "AND (:cutoff IS NULL OR recorded_at >= :cutoff) "
        "GROUP BY filetype ORDER BY albums DESC",
        {"cutoff": cutoff},
    )


def stats_top_peers(db, limit=20, cutoff=None):
    # Join to albums and keep only imported-album transfers: a failed or deferred
    # album also writes transfer rows (with partial/zero bytes), and a deferred
    # album re-imported on a later run would otherwise have both runs' rows summed
    # here. Restricting to outcome='imported' keeps this consistent with
    # stats_totals/stats_quality_breakdown and counts each delivered file once.
    # Transfers carry no timestamp of their own, so the window filter applies to
    # the parent album's recorded_at via the join.
    return _read_rows(
        db,
        "SELECT t.username AS username, COUNT(*) AS files, "
        "COALESCE(SUM(t.bytes_transferred), 0) AS bytes, "
        "CAST(AVG(NULLIF(t.average_speed, 0)) AS INTEGER) AS avg_speed "
        "FROM transfers t JOIN albums a ON a.id = t.album_row_id "
        "WHERE t.username IS NOT NULL AND a.outcome = 'imported' "
        "AND (:cutoff IS NULL OR a.recorded_at >= :cutoff) "
        "GROUP BY t.username ORDER BY bytes DESC LIMIT :limit",
        {"cutoff": cutoff, "limit": limit},
    )


def stats_recent_imports(db, limit=25):
    return _read_rows(
        db,
        "SELECT artist, title, year, filetype, bytes, file_count, recorded_at "
        "FROM albums WHERE outcome = 'imported' "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    )


def stats_recent_review(db, limit=25):
    """Albums parked in needs_review_dir (beets couldn't confidently match them),
    newest first — the operator's manual `beet import` to-do queue."""
    return _read_rows(
        db,
        "SELECT artist, title, year, filetype, bytes, file_count, recorded_at "
        "FROM albums WHERE outcome = 'needs_review' "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    )


def stats_recent_failures(db, limit=50):
    return _read_rows(
        db,
        "SELECT run_id, album_id, artist, title, outcome, recorded_at FROM albums "
        "WHERE outcome IN ('search_failed', 'no_match', 'download_failed', 'corrupt') "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    )


def stats_overview(path, window=DEFAULT_WINDOW, peers_limit=15,
                   limit=None, runs_limit=25):
    """
    Read everything the /api/stats endpoint needs over a single short-lived
    connection, instead of one connect/close per panel. Returns the response
    shape the /api/stats endpoint serves, including "exists". Tolerates a
    missing/unopenable DB by reporting exists=False with empty sections.

    window (24h/7d/30d/all) scopes the aggregate panels — totals, quality
    breakdown, top peers — to a rolling wall-clock window; "window" is echoed
    back so the UI can reflect the resolved (normalised) value. The recent
    runs/imports/review/failures lists stay "recent N" (they are inherently
    time-ordered, and runs carries the in-progress one, which any window would
    have to special-case), not windowed.

    limit sets that N for imports/review/failures together — they are three
    views of one recent-history depth, and a UI paging through one of them wants
    the same depth in all three. Clamped by recent_limit; absent, it is the 25
    the panel served before it could page, so an older caller sees no change.
    """
    window = window if window in WINDOW_DELTAS else DEFAULT_WINDOW
    limit = recent_limit(limit)
    empty = {"exists": False, "window": window, "totals": {}, "quality": [],
             "peers": [], "runs": [], "imports": [], "review": [], "failures": []}
    if not path or not os.path.exists(path):
        return empty
    try:
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as ex:
        # Same outage, reported by the same rule as the per-query failures below.
        _note_read_failure(ex)
        return empty
    cutoff = _window_cutoff(window)
    try:
        return {
            "exists": True,
            "window": window,
            "totals": stats_totals(conn, cutoff=cutoff),
            "quality": stats_quality_breakdown(conn, cutoff=cutoff),
            "peers": stats_top_peers(conn, limit=peers_limit, cutoff=cutoff),
            # Per-cycle history. Its live-value COALESCE fallbacks only evaluate
            # for the in-progress run (finished runs have the summary columns
            # written), and each falls back to an idx_albums_run lookup, so the
            # cost is a handful of indexed probes rather than a scan per row.
            "runs": stats_recent_runs(conn, limit=runs_limit),
            "imports": stats_recent_imports(conn, limit=limit),
            "review": stats_recent_review(conn, limit=limit),
            "failures": stats_recent_failures(conn, limit=limit),
        }
    finally:
        conn.close()
