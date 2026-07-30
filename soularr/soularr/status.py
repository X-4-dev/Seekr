"""
Daemon status reporting (Phase 4.3).

The long-running daemon writes a small ``status.json`` describing what it is
doing — a heartbeat plus the live download-window counts — so the API server's
``/api/status`` endpoint (and an optional Docker HEALTHCHECK) can observe it without
tailing the log. Like the rest of the package this is gated behind a flag
(``soularr._status_enabled``, set only by the daemon) so run-once/batch runs and
the test suite never emit a status file.

The writer is deliberately best-effort: a status file is purely observational, so
a failed write must never disturb the download pipeline. It mirrors
persistence._atomic_write's tmp-file + os.replace scheme so a reader always sees a
complete file, but swallows every error instead of raising.
"""
import os
import json
import logging
import subprocess
from datetime import datetime, timezone

import soularr

logger = logging.getLogger("soularr")


def write_status(path, status):
    """
    Best-effort atomic write of the `status` dict to `path` as JSON, stamping an
    ISO-8601 `updated_at`. Never raises (a status write failure must not disturb
    the pipeline); returns True on success, False otherwise. A falsy `path` is a
    no-op returning False.
    """
    if not path:
        return False
    payload = dict(status)
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        return True
    except Exception:
        logger.debug("Failed to write status file", exc_info=True)
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False


def update_status(**fields):
    """
    Merge `fields` into the live daemon status and write it out. A no-op unless the
    daemon enabled reporting (soularr._status_enabled) AND a status_file_path is
    configured — so run-once/batch runs and the test suite emit nothing. Always
    refreshes the `heartbeat` epoch so a stale (crashed/hung) daemon is detectable.
    """
    if not soularr._status_enabled or not soularr.status_file_path:
        return
    soularr._status.update(fields)
    soularr._status["heartbeat"] = soularr.time.time()
    write_status(soularr.status_file_path, soularr._status)


QUEUE_FILENAME = "queue.json"


def write_queue(path, albums):
    """
    Best-effort atomic write of the live per-album queue snapshot.

    Separate from status.json on purpose: status.json is small and read on every
    health poll, while this list scales with the admitted window and is read only
    when an operator has the Queue page open. Keeping them apart means the
    frequent read stays cheap.

    Same contract as write_status — never raises, returns True/False, and writes
    tmp-then-replace so a reader never sees a half-written file.
    """
    if not path:
        return False
    payload = {
        "albums": list(albums),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            # Compact, unlike write_status's indented payload: this list grows with
            # the admitted window and nothing reads it by eye.
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        return True
    except Exception:
        logger.debug("Failed to write queue file", exc_info=True)
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False


def _queue_entry(album_id, entry, state):
    """
    Project one grab_list entry into the wire shape Seekr's Queue page consumes.
    Tolerant by design: a queue snapshot is observational, so a junk entry yields
    zeroes rather than raising into the poll loop.
    """
    album = entry.get("album") or {}
    files = entry.get("files") or []
    return {
        # The grab_list key IS the Seekr album id (search.py: album_id =
        # album["id"]), so the queue keys on an id and Seekr needs no name
        # matching to join these rows.
        "album_id": album_id,
        "artist": entry.get("artist") or album.get("artistName"),
        "title": entry.get("title") or album.get("title"),
        "state": state,
        "files": len(files),
        # bytesTransferred lives on the per-file "status" sub-dict that
        # slskd_download_status packs in; it is absent until the first poll reads
        # it. "size" is on the file itself, recorded at enqueue.
        "bytes_done": sum((f.get("status") or {}).get("bytesTransferred") or 0
                          for f in files),
        "bytes_total": sum(f.get("size") or 0 for f in files),
    }


def update_queue(grab_list, state_by_id):
    """
    Publish the current grab_list as a per-album queue snapshot. A no-op unless
    the daemon enabled reporting and a status_file_path is configured, so
    run-once/batch runs and the test suite emit nothing — same gate as
    update_status.

    `state_by_id` is the classification the monitor's poll cycle already
    computed. It is passed in rather than re-derived because
    monitor.classify_album_state mutates each album's stall counter as a side
    effect and must be called exactly once per album per cycle. An album absent
    from it (status unreadable this cycle, or import in flight) publishes a null
    state — unknown, not guessed.
    """
    if not soularr._status_enabled or not soularr.status_file_path:
        return False
    path = os.path.join(os.path.dirname(soularr.status_file_path),
                        QUEUE_FILENAME)
    # Snapshot under the lock: a background admit worker may be inserting a new
    # entry concurrently (see monitor._poll_cycle's identical guard).
    with soularr.grab_list_lock:
        items = list(grab_list.items())
    albums = [_queue_entry(album_id, entry, state_by_id.get(album_id))
              for album_id, entry in items]
    return write_queue(path, albums)


def _resolve_version():
    """
    Best-effort Soularr version string for the status payload: the SOULARR_VERSION
    env var if set (the natural place for a build to stamp it), else the short git
    SHA of the working tree, else "unknown". Resolved once at daemon start; never
    raises.
    """
    env = os.environ.get("SOULARR_VERSION")
    if env:
        return env.strip()
    try:
        repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, cwd=repo_dir,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        logger.debug("Could not resolve git sha for status version", exc_info=True)
    return "unknown"
