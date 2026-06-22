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
        with open(tmp_path, "w") as f:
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
