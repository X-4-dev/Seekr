"""
Process-level utilities: memory trimming, Docker detection, the single-instance
lock file, and logging configuration.
"""
import os
import logging

import soularr

logger = logging.getLogger("soularr")

# Allows backwards compatibility for users updating an older version of Soularr
# without using the new [Logging] section in the config.ini file.
DEFAULT_LOGGING_CONF = {
    "level": "INFO",
    "format": "[%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s",
    "datefmt": "%Y-%m-%dT%H:%M:%S%z",
}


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


def setup_logging(config):
    if "Logging" in config:
        valid_keys = {"level", "format", "datefmt", "filename", "filemode"}
        log_config = {k: v for k, v in config["Logging"].items() if k in valid_keys}
    else:
        log_config = DEFAULT_LOGGING_CONF
    logging.basicConfig(**log_config)
