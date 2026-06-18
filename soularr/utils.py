"""
Process-level utilities: memory trimming, Docker detection, the single-instance
lock file, and logging configuration.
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


def acquire_lock_file():
    """
    Attempts to take the lock by writing this process's PID to the lock file.
    Returns True on success. A lock file left behind by a crashed or killed
    process (its PID no longer running) is treated as stale and replaced, so
    a hard kill doesn't require manually deleting the lock. Unreadable
    contents (e.g. the pre-PID "locked" format from older versions) are also
    treated as stale.
    """
    if os.path.exists(soularr.lock_file_path):
        try:
            with open(soularr.lock_file_path, "r") as f:
                pid = int(f.read().strip())
        except (ValueError, IOError):
            pid = None
        if soularr._pid_running(pid):
            return False
        logger.info(f"Removing stale lock file (process {pid} is not running).")
    with open(soularr.lock_file_path, "w") as f:
        f.write(str(os.getpid()))
    return True


def resolve_log_path(filename=None):
    """
    Resolve the path of the persistent log file. Defaults to
    soularr.log_file_path (``<var_dir>/soularr.log``, set by setup_file_paths).
    An explicit [Logging] filename overrides it: an absolute path is used as-is,
    a relative path is resolved against the var dir so it lands alongside the
    other runtime files (and inside the mounted /data dir under Docker). The
    WebUI log viewer resolves the path the same way so writer and reader always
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
    file handler. The file is written regardless of whether the WebUI is enabled
    so a persistent soularr.log always exists for after-the-fact inspection and
    for the WebUI log viewer to tail.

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

    level = log_config.get("level", DEFAULT_LOGGING_CONF["level"])
    fmt = log_config.get("format", DEFAULT_LOGGING_CONF["format"])
    datefmt = log_config.get("datefmt", DEFAULT_LOGGING_CONF["datefmt"])
    filemode = log_config.get("filemode", "a")

    formatter = logging.Formatter(fmt=fmt, datefmt=datefmt)
    handlers = [logging.StreamHandler()]

    log_path = resolve_log_path(log_config.get("filename"))
    try:
        log_dir = os.path.dirname(log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_path,
                mode=filemode,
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
