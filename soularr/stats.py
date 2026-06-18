"""
Optional SQLite statistics capture for the WebUI's statistics page.

Records three grains of data per Soularr run:
  - runs:      one summary row per cycle (timings + counts).
  - albums:    one row per album outcome (imported / search_failed / no_match /
               download_failed / deferred), with quality and peer aggregates.
  - transfers: one row per file (peer, size, bytes, speed, final state, retries).

Everything here is strictly best-effort. The recorder is created only when
enable_stats is set; otherwise soularr.stats_recorder is None and every capture
function below is a no-op. Crucially, no failure in this module may ever abort a
download run, so every public entry point swallows its own exceptions and logs at
debug level — a broken/locked/unwritable stats DB must not cost a single download.

Concurrency: completed-album imports run on worker threads
(monitor.threaded_import), so record_album is called off the main thread. A single
connection (check_same_thread=False) is shared and every write is serialised by a
lock. WAL journal mode lets the separate WebUI process read while a run writes.
"""
import os
import sqlite3
import logging
import threading
from datetime import datetime

import soularr

logger = logging.getLogger("soularr")

TS_FORMAT = "%Y-%m-%dT%H:%M:%S"
SCHEMA_VERSION = 1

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
}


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
            cur = self._conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now,))
            self._run_id = cur.lastrowid
            self._run_fields = {}
            self._conn.commit()

    def set_run_fields(self, **fields):
        with self._lock:
            self._run_fields.update(fields)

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

    def finish_run(self, exit_status="ok", retention_runs=0):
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
            if retention_runs and retention_runs > 0:
                self._prune(retention_runs)
            self._conn.commit()
            self._run_id = None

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
            except sqlite3.Error:
                pass


def init_stats_db(path):
    """Open (creating if needed) the stats DB and ensure the schema exists."""
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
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
def stats_start_run():
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.start_run()
    except sqlite3.Error:
        logger.debug("stats: start_run failed", exc_info=True)


def stats_set_run_fields(**fields):
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.set_run_fields(**fields)
    except sqlite3.Error:
        logger.debug("stats: set_run_fields failed", exc_info=True)


def stats_finish_run(exit_status="ok"):
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.finish_run(exit_status=exit_status, retention_runs=soularr.stats_retention_runs or 0)
    except sqlite3.Error:
        logger.debug("stats: finish_run failed", exc_info=True)


def stats_close():
    rec = soularr.stats_recorder
    if rec is None:
        return
    try:
        rec.close()
    except sqlite3.Error:
        logger.debug("stats: close failed", exc_info=True)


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
    except sqlite3.Error:
        logger.debug("stats: record_wanted failed", exc_info=True)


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
    except sqlite3.Error:
        logger.debug("stats: record_grab failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Read API for the WebUI statistics page. Each opens its own short-lived
# connection so it works from a separate process, and tolerates a missing/empty
# DB by returning empties.
# --------------------------------------------------------------------------- #
def _read_rows(path, query, params=()):
    if not path or not os.path.exists(path):
        return []
    try:
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(query, params)]
        finally:
            conn.close()
    except sqlite3.Error as ex:
        logger.warning(f"stats: read query failed: {ex}")
        return []


def stats_recent_runs(path, limit=50):
    return _read_rows(path, "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))


def stats_totals(path):
    rows = _read_rows(
        path,
        "SELECT COUNT(*) AS runs, "
        "COALESCE(SUM(imported_count), 0) AS imported, "
        "COALESCE(SUM(failed_search_count + no_match_count + failed_download_count), 0) AS failed, "
        "COALESCE(SUM(bytes_downloaded), 0) AS bytes_downloaded FROM runs",
    )
    return rows[0] if rows else {}


def stats_quality_breakdown(path):
    return _read_rows(
        path,
        "SELECT filetype, COUNT(*) AS albums, COALESCE(SUM(bytes), 0) AS bytes "
        "FROM albums WHERE outcome = 'imported' AND filetype != '' "
        "GROUP BY filetype ORDER BY albums DESC",
    )


def stats_top_peers(path, limit=20):
    return _read_rows(
        path,
        "SELECT username, COUNT(*) AS files, "
        "COALESCE(SUM(bytes_transferred), 0) AS bytes, "
        "CAST(AVG(NULLIF(average_speed, 0)) AS INTEGER) AS avg_speed "
        "FROM transfers WHERE username IS NOT NULL "
        "GROUP BY username ORDER BY bytes DESC LIMIT ?",
        (limit,),
    )


def stats_recent_failures(path, limit=50):
    return _read_rows(
        path,
        "SELECT run_id, album_id, artist, title, outcome, recorded_at FROM albums "
        "WHERE outcome IN ('search_failed', 'no_match', 'download_failed') "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    )
