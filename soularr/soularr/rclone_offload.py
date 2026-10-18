"""
Simple offload ([Offload] mode = rclone): while the disk-headroom pause is set,
empty processed_dir onto an SFTP storage box with one `rclone move`.

The alternative to offload.py's PN overflow box, for a box that only speaks SFTP
(a chroot, no shell) and that no PN pipeline gathers from. No helper on the box,
no claims or receipts there, nothing declared to Seekr. The operator processes
what lands on the box by hand.

THE CLAIM IS A RENAME, under _beets_lock: every top-level entry of processed_dir
is renamed into processed_dir/.pn-rclone/<batch>/ before rclone starts, so a
publish can never land in a folder rclone is emptying, and an album is either
wholly here or wholly in the batch. `.pn-` because PN never lists a top-level
.pn-* entry. rclone deletes each local file only once its upload succeeded, so a
failed or interrupted move leaves the rest in its batch; batches left over are
moved first on the next run, pause or not.
"""
import logging
import os
import subprocess
import threading
import time

import soularr
from soularr import offload
from soularr.beets_import import _beets_lock

logger = logging.getLogger("soularr")

CLAIM_DIR = ".pn-rclone"
_GB = 1024 ** 3
# A clean run is followed by at least this long before the next: a stack still
# paused and still publishing waits a minute, rather than re-launching rclone on
# every 5s poll for whatever single album landed meanwhile.
MIN_GAP = 60
# How often the moved-GB figure is re-measured while rclone runs.
_PROGRESS_EVERY = 30

# Seams for the tests.
_popen = subprocess.Popen
_sleep = time.sleep

_lock = threading.Lock()
_worker = None
_last_run_at = None
# How long the last run took (monotonic seconds). The gap before the next run
# counts from its END: a failing upload that ran past retry_interval must still
# wait retry_interval, not restart on the next poll.
_last_duration = [0.0]
_last_failed = [False]
_invalid_logged = [""]
_stop = threading.Event()


def reset():
    """A new process's state (test hook)."""
    global _worker, _last_run_at
    with _lock:
        _worker = None
        _last_run_at = None
    _last_duration[0] = 0.0
    _last_failed[0] = False
    _invalid_logged[0] = ""
    _stop.clear()


def active():
    """Whether [Offload] hands the stack to this module rather than offload.py.
    Any mode other than `pn` does: an unknown one is refused here, by name."""
    return (soularr.offload_mode or "pn") != "pn"


def claim_root():
    return os.path.join(soularr.processed_dir, CLAIM_DIR)


def validate():
    """'' when a move may run, else the reason, naming the fix. Fail-closed."""
    if soularr.offload_mode != "rclone":
        return f"[Offload] mode {soularr.offload_mode!r} is not pn or rclone"
    return offload.config_problem(
        ("sftp_host", "sftp_user", "sftp_key_file", "known_hosts_file", "path"), "move")


def _new_entries():
    """processed_dir's top-level entries a move takes: everything not hidden and
    not a symlink. rclone skips a symlink, so a claimed one would sit in its
    batch for ever."""
    root = soularr.processed_dir
    try:
        return sorted(n for n in os.listdir(root)
                      if not n.startswith(".") and not os.path.islink(os.path.join(root, n)))
    except OSError:
        return []


def _batches():
    try:
        return sorted(os.listdir(claim_root()))
    except OSError:
        return []


def _next_batch():
    """The next batch's path: a zero-padded sequence number one past the highest
    left over. Not a timestamp: a clock stepped back would sort a new batch
    before older leftovers, and leftovers go first."""
    seqs = [int(n) for n in _batches() if n.isdigit()]
    return os.path.join(claim_root(), f"{max(seqs, default=0) + 1:06d}")


def _tree_bytes(path):
    """Bytes under path. Tolerant: rclone deletes files while this walks."""
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _claim():
    """Rename every new top-level entry into a fresh batch. Under _beets_lock,
    so no publish is half-way through a rename into processed_dir."""
    with _beets_lock:
        names = _new_entries()
        if not names:
            return
        batch = _next_batch()
        os.makedirs(batch)
        for name in names:
            try:
                os.rename(os.path.join(soularr.processed_dir, name),
                          os.path.join(batch, name))
            except FileNotFoundError:
                pass


def _drop_skipped_links(batch):
    """After a clean move, remove the symlinks rclone skipped (it does not follow
    one without -L, and still exits 0), then the folders they kept alive. Left
    there, the batch could never empty, and holds_admission would keep the stack
    paused for good. Only the links go: what they pointed at is untouched."""
    links = 0
    for dirpath, dirs, files in os.walk(batch, topdown=False):
        for name in files + dirs:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                try:
                    os.unlink(path)
                    links += 1
                except OSError:
                    pass
        if dirpath != batch:
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
    if links:
        logger.warning("offload: %d symlink(s) in %s were not moved (rclone does "
                       "not follow them) and have been removed", links, batch)


def build_argv(src):
    return ["rclone", "move", src, f":sftp:{offload.normalise_path(soularr.offload_path)}",
            "--delete-empty-src-dirs",
            "--transfers", "4", "--retries", "3", "--low-level-retries", "10",
            "--stats", "0", "--log-level", "NOTICE"]


def build_env():
    return dict(os.environ,
                RCLONE_CONFIG=os.devnull,
                RCLONE_SFTP_HOST=soularr.offload_sftp_host,
                RCLONE_SFTP_PORT=str(soularr.offload_sftp_port or 22),
                RCLONE_SFTP_USER=soularr.offload_sftp_user,
                RCLONE_SFTP_KEY_FILE=soularr.offload_sftp_key_file,
                RCLONE_SFTP_KNOWN_HOSTS_FILE=soularr.offload_known_hosts_file,
                # The box has no shell (a chroot that allows SFTP only): rclone
                # must not try to run md5sum, sha1sum or df there.
                RCLONE_SFTP_SHELL_TYPE="none",
                RCLONE_SFTP_DISABLE_HASHCHECK="true")


class _Stopped(Exception):
    pass


def _stopping():
    return _stop.is_set() or soularr.shutdown_event.is_set()


def _move(batch, on_progress):
    """rclone move one batch. Returns '' on success, else the reason. Raises
    _Stopped when a shutdown terminated rclone."""
    last = [time.monotonic()]

    def tick():
        if time.monotonic() - last[0] >= _PROGRESS_EVERY:
            last[0] = time.monotonic()
            on_progress()

    problem = offload.run_rclone(build_argv(batch), build_env(), _popen, _stopping,
                                 sleep=_sleep, on_tick=tick)
    if problem is None:
        raise _Stopped()
    return problem


def _gb(n):
    return round(n / _GB, 1)


def _work():
    started = time.monotonic()
    try:
        _run_once()
    finally:
        # Whole seconds: a sub-second run changes nothing worth waiting for.
        _last_duration[0] = float(int(max(0.0, time.monotonic() - started)))


def _run_once():
    try:
        # New albums are claimed only while a pause asks for space. A run that
        # exists to drain leftovers (the pause has cleared, or `enabled` was
        # turned off) must not take albums nobody needed moved.
        if soularr.offload_enabled and soularr.disk_pause_event.is_set():
            _claim()
        total = _tree_bytes(claim_root())

        def progress():
            offload._set_status(pass_moved_gb=_gb(max(0, total - _tree_bytes(claim_root()))))

        offload._set_status(state="offloading", detail="", pass_target_gb=_gb(total),
                            pass_moved_gb=0.0)
        logger.info("offload: moving %.1fGB from %s to %s:%s", total / _GB,
                    soularr.processed_dir, soularr.offload_sftp_host,
                    soularr.offload_path)
        problem = ""
        try:
            # Every batch is tried even after one fails: a batch that can never
            # finish (a file rclone keeps refusing) must not hold every batch
            # claimed after it on this stack, and the disk full, for ever.
            for name in _batches():
                batch = os.path.join(claim_root(), name)
                failed = _move(batch, progress)
                if not failed:
                    _drop_skipped_links(batch)
                    try:
                        os.rmdir(batch)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        failed = f"{batch} is not empty after rclone reported success"
                problem = problem or failed
        except _Stopped:
            progress()
            offload._set_status(state="idle", detail="stopped at shutdown; the rest "
                                                     "moves on the next run")
            logger.info("offload: move stopped at shutdown; the rest stays in %s",
                        claim_root())
            return
        progress()
        if problem:
            _last_failed[0] = True
            offload._set_status(state="stuck", detail=problem)
            logger.warning("offload: move to %s failed (%s); what did not arrive "
                           "stays in %s and is retried in %ss", soularr.offload_sftp_host,
                           problem, claim_root(), soularr.offload_retry_interval)
            return
        _last_failed[0] = False
        try:
            os.rmdir(claim_root())
        except OSError:
            pass
        offload._set_status(state="idle", detail="")
        logger.info("offload: moved %.1fGB to %s:%s", total / _GB,
                    soularr.offload_sftp_host, soularr.offload_path)
    except Exception as exc:                              # noqa: BLE001
        _last_failed[0] = True
        offload._set_status(state="stuck", detail=f"move failed: {exc}")
        logger.exception("offload: move failed; the daemon is unaffected")


def service(now=None):
    """Start a move if one is due. Non-blocking; never raises."""
    global _worker, _last_run_at
    try:
        if not soularr.offload_sftp_host:
            _report_stranded()
            return False
        now = time.time() if now is None else now
        problem = validate()
        if problem:
            if problem != _invalid_logged[0]:
                _invalid_logged[0] = problem
                logger.error("offload is OFF: %s", problem)
            offload._set_status(state="invalid", detail=problem)
            return False
        if _invalid_logged[0] or offload.status_fields()["offload"].get("state") in (
                "invalid", "off"):
            _invalid_logged[0] = ""
            offload._set_status(state="idle", detail="")
        with _lock:
            if _worker is not None and _worker.is_alive():
                return False
            gap = (max(60, soularr.offload_retry_interval or 600)
                   if _last_failed[0] else MIN_GAP)
            if (_last_run_at is not None
                    and now - _last_run_at - _last_duration[0] < gap):
                return False
            # Leftovers go whether or not the disk is still short, and even with
            # `enabled` off (PN mode drains a retired box the same way): once
            # claimed, an album is committed to the box, and .pn-rclone is hidden
            # from everything else.
            if not (_batches() or (soularr.offload_enabled
                                   and soularr.disk_pause_event.is_set()
                                   and _new_entries())):
                return False
            _last_run_at = now
            _worker = threading.Thread(target=_work, name="rclone-offload", daemon=True)
            worker = _worker
        worker.start()
        return True
    except Exception:                                     # noqa: BLE001
        logger.exception("offload: service failed; the daemon is unaffected")
        return False


def holds_admission():
    """Whether a disk pause must stay set although free space is back at the
    resume threshold: a move is running, or batches it claimed wait for a retry.
    rclone frees space file by file, so the threshold is crossed long before a
    move ends, and admitting then would refill the disk it is emptying. Only
    while a move CAN finish: unconfigured or invalid, nothing will ever empty
    the batches, and holding would wedge the stack for good. validate() covers
    pn mode and a missing sftp_host as well."""
    if validate():
        return False
    return _running() or bool(_batches())


def _running():
    with _lock:
        return _worker is not None and _worker.is_alive()


def _report_stranded():
    """With no sftp_host there is nowhere to move leftovers to; say so rather
    than leave them hidden in .pn-rclone with nothing on the panel."""
    if not soularr.processed_dir:
        return
    batches = _batches()
    if not batches:
        return
    problem = (f"{len(batches)} batch(es) of albums wait in {claim_root()} but "
               f"[Offload] sftp_host is not set; set it, or move them back into "
               f"processed_dir by hand")
    if problem != _invalid_logged[0]:
        _invalid_logged[0] = problem
        logger.error("offload is OFF: %s", problem)
    offload._set_status(state="invalid", detail=problem)


def join(timeout=None):
    with _lock:
        worker = _worker
    if worker is not None:
        worker.join(timeout)


def shutdown(timeout=10):
    """Stop rclone at once. What it already uploaded is gone locally; the rest
    stays in its batch for the next run."""
    _stop.set()
    join(timeout)
