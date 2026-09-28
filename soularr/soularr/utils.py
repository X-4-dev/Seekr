"""
Process-level utilities: memory trimming, Docker detection, the single-instance
lock file, logging configuration, and the guard every automated deletion goes
through (_safe_to_delete).
"""
import os
import logging
import logging.handlers

import soularr

logger = logging.getLogger("soularr")

# Allows backwards compatibility for users updating an older version of Soularr
# without using the new [Logging] section in the config.ini file.
DEFAULT_LOGGING_CONF = {
    "level": "INFO",
    "format": "[%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s",
    "datefmt": "%Y-%m-%dT%H:%M:%S%z",
}

# Rotation bounds for the always-on persistent log file. The file is appended to
# across every per-cycle process restart (see run.sh), so without rotation it
# would grow unbounded. ~5 MB x 3 backups keeps recent history without filling
# the mounted data volume.
LOG_MAX_BYTES = 5_000_000
LOG_BACKUP_COUNT = 3


def trim_memory():
    """
    Asks glibc to return freed heap pages to the OS (malloc_trim). CPython's
    allocator + glibc otherwise keep the process RSS parked at its high-water
    mark, which matters here because the search phase churns through large
    search-response/directory payloads and the process then sits in the
    download-monitoring loop for hours. No-op on non-glibc platforms.
    """
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def is_docker():
    return os.getenv("IN_DOCKER") is not None


def _pid_running(pid):
    """Best-effort check whether a process with the given PID is alive."""
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) is NOT a liveness probe on Windows — any signal other
        # than the CTRL_* events unconditionally terminates the target process.
        import ctypes
        STILL_ACTIVE = 259
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but belongs to another user.
        return True
    except OSError:
        return False
    return True


# Open fd of the lock we currently own, kept open for the whole process lifetime
# so the kernel keeps the advisory lock held. None when we don't hold the lock.
_lock_fd = None

# Windows byte-range locks are mandatory (they block reads of the locked bytes),
# so lock a single byte at a high offset that never holds data — the diagnostic
# PID written at offset 0 then stays readable by other handles. The offset is
# arbitrary but fixed so all instances contend on the same byte. (POSIX flock is
# advisory and whole-file, so it ignores this.)
_WIN_LOCK_OFFSET = 0x10000000


def _try_lock_fd(fd):
    """
    Take a non-blocking exclusive OS advisory lock on ``fd`` (flock on POSIX,
    msvcrt on Windows). Returns True if acquired, False if another open handle
    already holds it. The lock is tied to the open file, so the kernel releases
    it automatically when the holder dies — even on SIGKILL — which is exactly
    what makes it safe against a hard-killed process leaving a stale lock.
    """
    if os.name == "nt":
        import msvcrt
        try:
            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def acquire_lock_file():
    """
    Take the single-instance lock with an OS-level advisory lock held open for
    the whole process lifetime. Returns True on success, False if another live
    instance already holds it.

    This deliberately does NOT rely on the PID written in the file to decide
    whether the lock is held. A PID check is unreliable inside a container: PIDs
    there are small and recycled, so a restarted daemon routinely reclaims the
    dead instance's PID (or the always-running API server occupies it), making a
    stale lock look "live". The daemon then mistakes itself for a second
    instance and exits before logging is even configured — an instant,
    log-less crash-loop. The kernel advisory lock sidesteps this entirely: it is
    released automatically when the previous holder dies (including SIGKILL), so
    a non-graceful container kill never leaves a lock that blocks the next start.
    The PID is still written, but for human diagnostics only.
    """
    global _lock_fd
    if _lock_fd is not None:
        return True
    fd = os.open(soularr.lock_file_path, os.O_RDWR | os.O_CREAT, 0o644)
    if not _try_lock_fd(fd):
        os.close(fd)
        return False
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        os.fsync(fd)
    except OSError:
        # Writing the diagnostic PID is best-effort; we still hold the lock.
        pass
    _lock_fd = fd
    return True


def release_lock_file():
    """
    Release a lock previously taken by ``acquire_lock_file`` and remove the lock
    file. No-op if this process doesn't hold the lock, so it is safe to call
    unconditionally on shutdown (and a ``--no-lock-file`` run won't touch a
    concurrent instance's lock).
    """
    global _lock_fd
    if _lock_fd is None:
        return
    try:
        os.close(_lock_fd)
    except OSError:
        pass
    _lock_fd = None
    try:
        if os.path.exists(soularr.lock_file_path):
            os.remove(soularr.lock_file_path)
    except OSError:
        pass


def resolve_log_path(filename=None):
    """
    Resolve the path of the persistent log file. Defaults to
    soularr.log_file_path (``<var_dir>/soularr.log``, set by setup_file_paths).
    An explicit [Logging] filename overrides it: an absolute path is used as-is,
    a relative path is resolved against the var dir so it lands alongside the
    other runtime files (and inside the mounted /data dir under Docker). The
    The API server's /stream endpoint resolves the path the same way so writer and reader always
    agree.
    """
    default_path = soularr.log_file_path or "soularr.log"
    var_dir = os.path.dirname(default_path) or os.getcwd()
    if not filename:
        return default_path
    if os.path.isabs(filename):
        return filename
    return os.path.join(var_dir, filename)


def setup_logging(config):
    """
    Configure the root logger with a console handler plus an always-on rotating
    file handler. The file is written regardless of whether the API server is enabled
    so a persistent soularr.log always exists for after-the-fact inspection and
    for the API server to tail via /stream.

    Honours the optional [Logging] section (level / format / datefmt) and, for
    the file, an optional `filename` (see resolve_log_path) and `filemode`
    (default "a" — append, so the log survives the per-cycle process restarts
    run.sh performs). If the file can't be opened, logging falls back to
    console-only rather than crashing the run.
    """
    if "Logging" in config:
        valid_keys = {"level", "format", "datefmt", "filename", "filemode"}
        log_config = {k: v for k, v in config["Logging"].items() if k in valid_keys}
    else:
        log_config = dict(DEFAULT_LOGGING_CONF)

    # Problems found in [Logging] itself, reported once logging is up.
    complaints = []
    # Case-insensitive, and an unknown name falls back to INFO: basicConfig
    # accepts only upper-case names, and `level = debug` used to raise before
    # anything else ran, so the daemon exited and the container restart-looped
    # (config drive 2026-09-28, F-09).
    level = str(log_config.get("level", DEFAULT_LOGGING_CONF["level"])).strip().upper()
    if level not in logging.getLevelNamesMapping():
        complaints.append(f"[Logging] level = {level!r} is not a logging level "
                          f"(DEBUG, INFO, WARNING, ERROR, CRITICAL); using INFO.")
        level = "INFO"
    fmt = log_config.get("format", DEFAULT_LOGGING_CONF["format"])
    datefmt = log_config.get("datefmt", DEFAULT_LOGGING_CONF["datefmt"])
    filemode = str(log_config.get("filemode", "a")).strip().lower()
    if filemode not in ("a", "w"):
        complaints.append(f"[Logging] filemode = {filemode!r} is not \"a\" or \"w\"; "
                          f"appending.")
        filemode = "a"

    formatter = logging.Formatter(fmt=fmt, datefmt=datefmt)
    handlers = [logging.StreamHandler()]

    log_path = resolve_log_path(log_config.get("filename"))
    try:
        log_dir = os.path.dirname(log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        if filemode == "w":
            # Truncate here: RotatingFileHandler forces mode "a" whenever
            # maxBytes > 0, so passing "w" to it was silently ignored (F-08).
            open(log_path, "w", encoding="utf-8").close()
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_path,
                mode="a",
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
        )
    except OSError:
        logger.warning("Could not open log file %s; logging to console only.", log_path)

    for handler in handlers:
        handler.setFormatter(formatter)

    # force=True replaces any handlers left by a previous basicConfig/setup so a
    # repeated call (e.g. in tests, or a re-run in the same interpreter) doesn't
    # double-log or leave a stale file handle attached.
    logging.basicConfig(level=level, handlers=handlers, force=True)
    for complaint in complaints:
        logger.warning(complaint)


# --------------------------------------------------------------------------- #
# Deletion safety
# --------------------------------------------------------------------------- #
# Config globals naming a directory the pipeline files albums INTO. None of them
# may ever be the target of an automated deletion: removing one destroys a queue
# rather than one album, and each is optional, so an unset key must protect
# nothing rather than normalise into a path that matches something unrelated.
_PROTECTED_DIR_GLOBALS = (
    "slskd_download_dir",
    "slskd_incomplete_dir",
    "processed_dir",
    "needs_review_dir",
    "duplicates_dir",
    # The reaper empties its CONTENTS on the discard retention window, but the
    # directory itself is a configured destination the plugin keeps filing into.
    "discard_dir",
    "dupe_quarantine_dir",
    "beets_staging_dir",
    "beets_config_dir",
)


def _path_key(path):
    """Comparable form of a path: absolute, normalised, case-folded on Windows."""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def protected_dirs():
    """
    The set of directories no automated sweep may delete, as comparison keys.

    Read at call time, never cached: the config globals are assigned during
    startup and reassigned by every test, and a set built at import time would
    protect whatever happened to be configured first.
    """
    paths = [getattr(soularr, name, None) for name in _PROTECTED_DIR_GLOBALS]
    if soularr.slskd_download_dir:
        # Albums a live import is midway through. Not a configured key of its
        # own, but exactly as destructive to remove.
        paths.append(os.path.join(
            soularr.slskd_download_dir, soularr.importer.STAGING_SUBDIR))
    return {_path_key(p) for p in paths if p}


def _safe_to_delete(path):
    """
    True when an automated sweep may remove `path`.

    This is the single guard in front of every deletion Soularr performs without
    an operator asking (duplicate disposal and the reaper). It answers "is this
    positively a disposable entry INSIDE one of our directories", and anything it
    cannot answer that way is refused — a false refusal leaves crud on disk,
    which the operator sees; a false permit empties a queue, which they do not.

    Refuses, and says which:
      - an empty/None path: a caller reading an unset config key;
      - a filesystem root;
      - a mount point: somebody else's volume, and in the shipped compose every
        configured directory is one;
      - a configured directory itself (see _PROTECTED_DIR_GLOBALS), or the
        .staging subdir;
      - any path that CONTAINS a configured directory — download_dir,
        processed_dir and needs_review_dir share one parent mount by design, so
        a target one level up takes all three.
    """
    if not path:
        logger.warning(
            "Refusing to delete an empty path — a configured directory is unset.")
        return False
    key = _path_key(path)
    if os.path.dirname(key) == key:
        logger.warning("Refusing to delete %s: it is a filesystem root.", path)
        return False
    try:
        if os.path.ismount(path):
            logger.warning(
                "Refusing to delete %s: it is a mount point, so it is a whole "
                "volume rather than an album.", path)
            return False
    except OSError:
        logger.warning(
            "Refusing to delete %s: could not determine whether it is a mount "
            "point.", path)
        return False
    for protected in protected_dirs():
        if key == protected:
            logger.warning(
                "Refusing to delete %s: it is one of the directories the import "
                "pipeline files albums into.", path)
            return False
        if protected.startswith(key + os.sep):
            logger.warning(
                "Refusing to delete %s: it contains %s.", path, protected)
            return False
    return True
