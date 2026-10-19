"""
Simple offload ([Offload] mode = rclone): while the disk-headroom pause is set,
empty processed_dir onto an SFTP storage box with one `rclone move`.

The alternative to offload.py's PN overflow box, for a box that only speaks SFTP
(a chroot, no shell) and that no PN pipeline gathers from. No helper on the box,
no claims or receipts there, no box declared to Seekr. Check-in sends the mode,
so PN does not gather from this stack either. The operator processes what lands
on the box by hand.

THE CLAIM IS A RENAME, under _beets_lock: every top-level entry of processed_dir
is renamed into processed_dir/.pn-rclone/<batch>/ before rclone starts, so a
publish can never land in a folder rclone is emptying, and an album is either
wholly here or wholly in the batch. `.pn-` because PN never lists a top-level
.pn-* entry. rclone deletes each local file only once its upload succeeded, so a
failed or interrupted move leaves the rest in its batch; batches left over are
moved first on the next run, pause or not.
"""
import hashlib
import json
import logging
import os
import re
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
# Whether "the box is below remote_min_free_gb" has been logged for this spell.
_full_logged = [False]
# What a PN pipeline left on this stack before it switched to mode = rclone
# (_report_pn_leftovers): when to look next, the counts last said, and the
# batch folders already counted.
_pn_leftovers = {"next": None, "claims": 0, "failed": 0, "stranded": frozenset()}
# How often processed_dir/.pn-claim and .pn-failed are looked at.
_PN_LEFTOVERS_EVERY = 3600
# A claim whose BATCH folder PN has not touched for this long is reported. PN
# dates a claim the same way (the folder's mtime is its last activity there).
# This is NOT a guarantee that no batch will finish it: PnBatchCeilingHours
# bounds only one Platinum Notes run or transfer pass, and a batch stays in
# flight across a stopped, drained or disabled watcher, or a PN that cannot
# reach this stack -- so the warning tells the operator to check PN first.
STRANDED_AFTER = 24 * 3600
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
    _full_logged[0] = False
    _pn_leftovers.update(next=None, claims=0, failed=0, stranded=frozenset())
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


def _claim(budget):
    """Rename new top-level entries into a fresh batch, as many as fit in
    `budget` bytes (the box's room); True when one was left for want of room.
    Under _beets_lock, so no publish is half-way through a rename into
    processed_dir."""
    with _beets_lock:
        names, used, left = [], 0, False
        for name in _new_entries():
            # Not walked when the check is off: this holds _beets_lock.
            size = 0 if budget == float("inf") else _tree_bytes(
                os.path.join(soularr.processed_dir, name))
            if used + size <= budget:
                names.append(name)
                used += size
            else:
                left = True     # a smaller one after it may still fit
        if not names:
            return left
        batch = _next_batch()
        os.makedirs(batch)
        for name in names:
            try:
                os.rename(os.path.join(soularr.processed_dir, name),
                          os.path.join(batch, name))
            except FileNotFoundError:
                pass
        return left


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


# --------------------------------------------------------------------------- #
# Names the box refuses
# --------------------------------------------------------------------------- #
# The box's sftp-server answers SSH_FX_BAD_MESSAGE when it cannot create a path
# under that name: on Windows (Win32-OpenSSH) EINVAL for a character Windows
# refuses or a trailing dot or space, ENAMETOOLONG for a path past about 260
# UTF-8 bytes (prod: 263 bytes, only 135 characters). rclone
# retries it 3 times and fails the batch, and every later run fails it the same
# way. So a refused file or folder is renamed HERE, on the stack, to a name the
# box can take, and the batch is tried again at once. Only what the box refused:
# no name is changed on a guess.
#
# A slightly shorter path -- a lower limit, which presumably counts the box's
# own chroot folder in front of `path` -- comes back as the catch-all
# SSH_FX_FAILURE instead. Also in BYTES: prod refused a 249-character and a
# 119-character path with it, both 251 UTF-8 bytes (2026-10-18 and -19). That
# code means anything at all, so it counts only for a path of LONG_PATH bytes.
#
# Either code counts only when rclone failed to CREATE something: the file
# ("Update Create failed") or a folder above it ("Put mkParentDir failed",
# rclone 1.60.1 backend/sftp). A failed write, close or mtime says nothing about
# the name.
_REFUSED = re.compile(r" ERROR : (.+?): (?:Failed to copy|Not deleting source as "
                      r"copy failed): (Update Create failed|Put mkParentDir failed)"
                      r".*\((SSH_FX_BAD_MESSAGE|SSH_FX_FAILURE)\)")
LONG_PATH = 200
_WINDOWS_BAD = re.compile(r'[<>:"\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL",
                     *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
# A refused name with nothing Windows rejects is cut to this many UTF-8 bytes
# (a file keeps its extension), for a path the box found too long: 40 ASCII
# characters, 13 Japanese ones.
SHORT_STEM = 40
# Renaming rounds per batch per run. One step per refused path per round: the
# Windows-safe names, then the file cut, then each long folder the box does not
# have yet, then a hashed file name. A path refused after all of them is left,
# and is stuck.
_RENAME_ROUNDS = 5
_HASHED = re.compile(r"[\d\s._-]*[0-9a-f]{8}")


def _size(name):
    """name's length in UTF-8 bytes, the unit the box's limits are in."""
    return len(name.encode("utf-8", "surrogateescape"))


def _cut(name):
    """name cut to at most SHORT_STEM UTF-8 bytes, on a character boundary,
    without the trailing dots and spaces Windows refuses."""
    size = 0
    for i, ch in enumerate(name):
        size += _size(ch)
        if size > SHORT_STEM:
            name = name[:i]
            break
    return name.rstrip(" .")


def _sftp_bytes(rel):
    """The length, in UTF-8 bytes, of rel's path on the box."""
    return _size(f"{offload.normalise_path(soularr.offload_path)}/{rel}")


def _refusals(output):
    """{batch-relative path: (SSH_FX code, whether a FOLDER could not be made)}
    for what the box refused by name."""
    found = {}
    for m in map(_REFUSED.search, output.splitlines()):
        if not m:
            continue
        rel, cause, code = m.groups()
        if code == "SSH_FX_FAILURE" and _sftp_bytes(rel) < LONG_PATH:
            continue
        found[rel] = (code, cause == "Put mkParentDir failed")
    return found


def refused_paths(output):
    """The batch-relative paths the box refused by name (see _REFUSED)."""
    return sorted(_refusals(output))


def windows_safe(name):
    """name with what Windows refuses replaced: the reserved characters, a
    trailing dot or space, a device name (CON, NUL, COM1...)."""
    new = _WINDOWS_BAD.sub("_", name).rstrip(" .") or "_"
    if new.split(".")[0].upper() in _WINDOWS_RESERVED:
        new = "_" + new
    return new


def _shortened(name):
    """The next, shorter name for a file the box refused although Windows-safe:
    the stem cut to SHORT_STEM, then its leading track number and a hash. None
    when it already is the hashed form: nothing shorter is left to try."""
    stem, ext = os.path.splitext(name)
    if _size(stem) > SHORT_STEM:
        return _cut(stem) + ext
    if _HASHED.fullmatch(stem):
        return None
    prefix = re.match(r"[\d\s._-]*", stem).group(0)
    return prefix + hashlib.sha1(name.encode("utf-8", "surrogateescape")).hexdigest()[:8] + ext


def _box_has(rel):
    """True when the box holds `path`/rel already, False when it does not, None
    when it cannot say. rclone's exit 3 and 4 are "directory not found" and
    "file not found"."""
    remote = f":sftp:{offload.normalise_path(soularr.offload_path)}/{rel}"
    try:
        proc = _popen(["rclone", "lsjson", "--stat", remote], env=build_env(),
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    try:
        rc = proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()             # not left running, holding an SSH session
        proc.wait()
        return None
    return True if rc == 0 else False if rc in (3, 4) else None


def _box_holds_files(rel):
    """True when the box holds any file under `path`/rel, False when it holds
    none (no such folder, or an empty one: rclone's Put makes the folder before
    it creates the file, so a file the box refused leaves its folder there,
    empty), None when it cannot say."""
    remote = f":sftp:{offload.normalise_path(soularr.offload_path)}/{rel}"
    try:
        proc = _popen(["rclone", "lsjson", "-R", "--files-only", "--no-modtime",
                       "--no-mimetype", remote], env=build_env(),
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _err = proc.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()             # not left running, holding an SSH session
        proc.communicate()
        return None
    if proc.returncode in (3, 4):
        return False
    if proc.returncode != 0:
        return None
    try:
        return bool(json.loads(out))
    except ValueError:
        return None


def _free_name(batch, dirpath, name, is_dir=False):
    """name, or name (2), (3)... : the first that neither this stack nor THE BOX
    holds. The box matters: rclone has already moved this folder's other files
    there, and a rename onto one of their names would overwrite it (or, for a
    folder, merge into another album). When the box cannot say, a hashed name
    nobody else has."""
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    for n in range(1, 100):
        candidate = name if n == 1 else f"{stem} ({n}){ext}"
        if os.path.lexists(os.path.join(dirpath, candidate)):
            continue
        rel = os.path.relpath(os.path.join(dirpath, candidate), batch).replace(os.sep, "/")
        on_box = _box_has(rel)
        if on_box is False:
            return candidate
        if on_box is None:
            break
    # Never one already on the stack: two refused names that map to the same
    # safe name would otherwise get the same hash, and the second rename would
    # overwrite the first.
    for salt in range(100):
        key = os.path.join(dirpath, name) + (f"\0{salt}" if salt else "")
        tag = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:8]
        candidate = f"{stem} {tag}{ext}"
        if not os.path.lexists(os.path.join(dirpath, candidate)):
            return candidate
    return None


def _unsafe_parts(parts):
    """[(index into parts, Windows-safe name)] for every part Windows cannot hold."""
    return [(i, safe) for i, safe in ((i, windows_safe(p)) for i, p in enumerate(parts))
            if safe != parts[i]]


def _plan(parts, folder_failed):
    """This round's step for one refused path, as [(index into parts, new
    name)]: the first of these that applies.

    1. Every part Windows cannot hold, made Windows-safe.
    2. The file's stem cut to SHORT_STEM -- unless it was a FOLDER that could
       not be made, which no file name can fix.
    3. The longest folder over SHORT_STEM under which the box holds no file
       yet, cut to SHORT_STEM. Only one without files there: if some of the
       album's files already are, renaming it here would split the album
       across two folders on the box. A folder rclone could not create is never
       there, and one it made just before the box refused the file in it is
       empty, so a too-long album folder is always fixable.
    4. A hashed file name (file failures only).
    """
    unsafe = _unsafe_parts(parts)
    if unsafe:
        return unsafe
    last = len(parts) - 1
    stem = os.path.splitext(parts[last])[0]
    if not folder_failed and _size(stem) > SHORT_STEM:
        return [(last, _shortened(parts[last]))]
    folders = sorted(((_size(parts[i]), i) for i in range(last)
                      if _size(parts[i]) > SHORT_STEM), reverse=True)
    for _bytes, i in folders:
        if _box_holds_files("/".join(parts[:i + 1])) is False:
            return [(i, _cut(parts[i]) or "_")]
    if not folder_failed:
        hashed = _shortened(parts[last])
        if hashed:
            return [(last, hashed)]
    return []


def _rename_refused(batch, output):
    """Rename what the box refused in this run's rclone output. Returns how many
    renames were made: 0 means another try would fail the same way."""
    renamed = 0
    # Paths renamed earlier in this round, old -> new: the other refused files
    # under a renamed folder are found at its new name, this round.
    moved = {}
    for rel, (code, folder_failed) in sorted(_refusals(output).items()):
        parts, cur = [], batch
        for part in rel.split("/"):
            cur = moved.get(os.path.join(cur, part), os.path.join(cur, part))
            parts.append(os.path.basename(cur))
        if not os.path.lexists(cur):
            continue
        if any(cur.startswith(new + os.sep) for new in moved.values()):
            # A folder above it was renamed this round, which may be all it
            # needed: only what Windows can never hold is renamed now (and the
            # box is not asked about folders for a plan that would be dropped).
            plan = _unsafe_parts(parts)
        else:
            plan = _plan(parts, folder_failed)
        for i, new in plan:
            parent = os.path.join(batch, *parts[:i])
            old = os.path.join(parent, parts[i])
            new = _free_name(batch, parent, new, is_dir=i < len(parts) - 1)
            if new is None or os.path.lexists(os.path.join(parent, new)):
                logger.warning("offload: no free name to rename %s to, which the box "
                               "refused", old)
                break
            try:
                os.rename(old, os.path.join(parent, new))
            except OSError as exc:
                logger.warning("offload: could not rename %s, which the box refused: "
                               "%s", old, exc)
                break
            renamed += 1
            moved[old] = os.path.join(parent, new)
            logger.warning("offload: the box refused %s (%s); renamed %r to %r",
                           rel, code, parts[i], new)
            parts[i] = new
    return renamed


# --------------------------------------------------------------------------- #
# rclone
# --------------------------------------------------------------------------- #
# rclone's log is set aside (one generation kept) once it passes this size.
LOG_KEEP_BYTES = 20 * 1024 ** 2
# How many of a failed run's ERROR lines are copied into Soularr's own log.
_LOGGED_ERRORS = 20


def _rotate_log():
    path = soularr.rclone_log_path
    try:
        if path and os.path.getsize(path) > LOG_KEEP_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def build_argv(src):
    # INFO: each file copied and deleted, and a one-line progress figure every
    # minute, into rclone_log_path -- the record of what went to the box.
    return ["rclone", "move", src, f":sftp:{offload.normalise_path(soularr.offload_path)}",
            "--delete-empty-src-dirs",
            "--transfers", "6", "--retries", "3", "--low-level-retries", "10",
            "--stats", "1m", "--stats-one-line", "--log-level", "INFO"]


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
    """rclone move one batch. Returns (problem, output): problem is '' on
    success, else the reason; output is what rclone logged. Raises _Stopped when
    a shutdown terminated rclone."""
    last = time.monotonic()
    output = ""

    def tick():
        nonlocal last
        if time.monotonic() - last >= _PROGRESS_EVERY:
            last = time.monotonic()
            on_progress()

    def keep(text):
        nonlocal output
        output = text

    problem = offload.run_rclone(build_argv(batch), build_env(), _popen, _stopping,
                                 sleep=_sleep, on_tick=tick,
                                 log_path=soularr.rclone_log_path, on_output=keep)
    if problem is None:
        raise _Stopped()
    if problem:
        # Into Soularr's own log too: the panel has room for one line only.
        errors = [line for line in output.splitlines() if " ERROR : " in line]
        for line in errors[:_LOGGED_ERRORS]:
            logger.warning("rclone: %s", line.strip())
        if len(errors) > _LOGGED_ERRORS:
            logger.warning("rclone: ... %d more error line(s) in %s",
                           len(errors) - _LOGGED_ERRORS, soularr.rclone_log_path)
    return problem, output


def _gb(n):
    return round(n / _GB, 1)


def _work():
    started = time.monotonic()
    try:
        _run_once()
    finally:
        # Whole seconds: a sub-second run changes nothing worth waiting for.
        _last_duration[0] = float(int(max(0.0, time.monotonic() - started)))


def _box_free():
    """(free bytes on the box, '') or (None, the reason). `rclone about` reads
    the SFTP server's statvfs@openssh.com extension, which OpenSSH answers on
    Linux (statvfs) and on Windows (GetDiskFreeSpace) alike, and which needs no
    shell on the box. `path` first; the chroot root when that fails (`path`
    does not exist yet: a stack's first move). A timeout or an answer without
    a figure is final: the root would only wait or answer the same way."""
    reason = ""
    for target in (offload.normalise_path(soularr.offload_path), "/"):
        try:
            proc = _popen(["rclone", "about", f":sftp:{target}", "--json"],
                          env=build_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            return None, f"cannot start rclone: {exc}"
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return None, "rclone about timed out"
        if proc.returncode == 0:
            try:
                free = json.loads(out).get("free")
            except (ValueError, AttributeError):
                free = None
            if isinstance(free, int) and free >= 0:
                return free, ""
            return None, "rclone about gave no free-space figure"
        reason = (err.decode("utf-8", "replace").strip().splitlines() or [""])[-1][:300] \
            or f"rclone about exited {proc.returncode}"
    return None, reason


def _box_room():
    """Bytes the box may still take above remote_min_free_gb, or None when its
    free space cannot be read (the status then says why): fail closed, never
    move on a guess. remote_min_free_gb = 0 turns the check off."""
    floor = int((soularr.offload_remote_min_free_gb or 0) * _GB)
    if floor <= 0:
        return float("inf")
    free, reason = _box_free()
    if free is None:
        offload._set_status(state="unreachable",
                            detail=f"cannot read the storage box's free space: {reason}")
        logger.warning("offload: cannot read the free space on %s (%s); not moving "
                       "anything until it can be read", soularr.offload_sftp_host, reason)
        return None
    offload._set_status(remote_free_gb=_gb(free))
    return free - floor


def _report_full():
    free = offload.status_fields()["offload"].get("remote_free_gb")
    detail = (f"{free}GB free on the storage box; remote_min_free_gb is "
              f"{soularr.offload_remote_min_free_gb:g}")
    offload._set_status(state="overflow_full", detail=detail)
    if not _full_logged[0]:
        _full_logged[0] = True
        logger.info("offload: %s, so albums stay on this stack until the box has room",
                    detail)


def _run_once():
    try:
        room = _box_room()
        if room is None:
            _last_failed[0] = True
            return
        # New albums are claimed only while a pause asks for space. A run that
        # exists to drain leftovers (the pause has cleared, or `enabled` was
        # turned off) must not take albums nobody needed moved. Only as many as
        # the box has room for, after the leftovers.
        held_back = False
        if soularr.offload_enabled and soularr.disk_pause_event.is_set():
            held_back = _claim(room - _tree_bytes(claim_root()))
        total = _tree_bytes(claim_root())
        if not total and held_back:
            _last_failed[0] = True
            _report_full()
            return

        def progress():
            offload._set_status(pass_moved_gb=_gb(max(0, total - _tree_bytes(claim_root()))))

        offload._set_status(state="offloading", detail="", pass_target_gb=_gb(total),
                            pass_moved_gb=0.0)
        _rotate_log()
        logger.info("offload: moving %.1fGB from %s to %s:%s (rclone's log: %s)",
                    total / _GB, soularr.processed_dir, soularr.offload_sftp_host,
                    soularr.offload_path, soularr.rclone_log_path)
        problem = ""
        try:
            # Every batch is tried even after one fails: a batch that can never
            # finish (a file rclone keeps refusing) must not hold every batch
            # claimed after it on this stack, and the disk full, for ever.
            for n, name in enumerate(_batches()):
                batch = os.path.join(claim_root(), name)
                # Measured again before every batch after the first: another
                # stack may be filling the same box.
                if n:
                    room = _box_room()
                    if room is None:
                        progress()
                        _last_failed[0] = True
                        return          # _box_room has said why
                if _tree_bytes(batch) > room:
                    held_back = True
                    continue
                failed, output = _move(batch, progress)
                for _ in range(_RENAME_ROUNDS):
                    if not failed or not _rename_refused(batch, output):
                        break
                    failed, output = _move(batch, progress)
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
        if held_back:
            try:
                os.rmdir(claim_root())      # empty unless a batch waits for room
            except OSError:
                pass
            _last_failed[0] = True
            _report_full()
            return
        _full_logged[0] = False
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
        now = time.time() if now is None else now
        _report_pn_leftovers(now)
        if not soularr.offload_sftp_host:
            _report_stranded()
            return False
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


def _report_pn_leftovers(now):
    """Say what a PN pipeline left on this stack before it switched to mode =
    rclone, and nothing moves now. PN stops gathering from such a stack once its
    last batch from it is done (Get-PnWorkingSources keeps it for that batch),
    and the move never touches a dot-folder, so unsaid these would stay for good:

    - .pn-claim: albums PN claimed and never committed. Counted only in a batch
      folder PN has not touched for STRANDED_AFTER -- a younger one PN may be
      pulling right now, and moving it back would race that. Once counted, a
      batch folder stays counted: moving one album back out of it (as the
      warning asks) touches the folder, and must not hide the rest for a day.
    - .pn-failed: albums PN could not pull. PN expires them, but only on a stack
      it visits.

    Only said, never moved: PN's own release logic belongs to PN. Looked at
    hourly, and said again only when a count changes. ONLY IN mode = rclone: an
    unknown mode is declared to Seekr as pn, so PN still gathers from the stack
    and every claim there is live. And, on a stack in the fleet, only once
    Seekr has ANSWERED a check-in with mode rclone: having joined is not
    enough, since an old Seekr drops the mode (and PN still gathers here) and
    a live reload to rclone is not in Seekr until the next check-in."""
    reg = soularr.registration
    if (not soularr.processed_dir or soularr.offload_mode != "rclone"
            or not reg.has_joined()
            or (reg.is_configured() and reg.offload_mode_acknowledged() != "rclone")):
        return
    if _pn_leftovers["next"] is not None and now < _pn_leftovers["next"]:
        return
    _pn_leftovers["next"] = now + _PN_LEFTOVERS_EVERY
    claims_root = os.path.join(soularr.processed_dir, ".pn-claim")
    failed_root = os.path.join(soularr.processed_dir, ".pn-failed")
    cutoff = time.time() - STRANDED_AFTER
    claims = 0
    stranded = set()
    try:
        for pipeline in _subdirs(claims_root):
            for batch in _subdirs(pipeline.path):
                if batch.path not in _pn_leftovers["stranded"]:
                    mtime = _mtime(batch)
                    if mtime is None or mtime >= cutoff:
                        continue
                stranded.add(batch.path)
                # a0, a1...: one album each. .committed holds what PN has
                # already pulled, and PN deletes that itself.
                claims += sum(1 for slot in _subdirs(batch.path)
                              if re.fullmatch(r"a\d+", slot.name))
        failed = sum(len(_subdirs(day.path)) for day in _subdirs(failed_root))
    except OSError as exc:
        logger.warning("offload: could not look in %s: %s", soularr.processed_dir, exc)
        return
    if claims and claims != _pn_leftovers["claims"]:
        logger.warning(
            "offload: %d album(s) a PN pipeline claimed and has not touched for a day "
            "are still in %s. PN does not gather from a stack in [Offload] mode = "
            "rclone once its last batch from it is done, and this offload does not "
            "move them. First check that no PN batch is still in flight (a stopped, "
            "drained or disabled watcher resumes it). Then each a<N> folder there is "
            "one album; move it back to the path in its a<N>.rel file, under "
            "processed_dir, and the next move takes it.", claims, claims_root)
    if failed and failed != _pn_leftovers["failed"]:
        logger.warning(
            "offload: %d album(s) PN could not pull wait in %s. PN expires them only "
            "on a stack it gathers from, and not on one in [Offload] mode = rclone: "
            "delete them, or move one back to the path in its .rel file, under "
            "processed_dir, for the next move.", failed, failed_root)
    _pn_leftovers.update(claims=claims, failed=failed, stranded=frozenset(stranded))


def _mtime(entry):
    """entry's mtime, or None when it is gone (PN removed it meanwhile)."""
    try:
        return entry.stat(follow_symlinks=False).st_mtime
    except FileNotFoundError:
        return None


def _subdirs(path):
    """The directories directly under `path`, symlinks excluded; none when it
    is gone. PN removes a finished batch while this looks, and that one
    vanishing must not cost the count of the rest."""
    try:
        with os.scandir(path) as entries:
            return [e for e in entries if e.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return []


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
