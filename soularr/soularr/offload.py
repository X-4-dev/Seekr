"""
Overflow offload: while the disk-headroom pause is set, move just enough of
processed_dir to an SFTP storage box that PN gathers from at a lower priority.

Spec: docs/superpowers/specs/2026-09-26-soularr-overflow-offload-design.md,
amended by docs/superpowers/specs/2026-09-27-overflow-box-quota-probe-design.md
(capacity is the box's quota; a probe gates the first pass).
Plan deviations (phases instead of album comparison) are recorded in
docs/superpowers/plans/2026-09-26-soularr-overflow-offload.md.

THE CLAIM IS A RENAME, exactly as PN's is: a unit is renamed into
processed_dir/.pn-offload/<id>/ before anything is copied, so PN and this module
can never both own it. PN never lists a top-level .pn-* entry.

COPY, NEVER MOVE. The local copy stays whole until the box holds a verified copy,
so every failure before finalize can be undone by one rename back.
"""
import base64
import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections import namedtuple

import soularr
from soularr import diskguard
# Imported, not re-implemented: the claim rename and Soularr's own publish into
# processed_dir must be mutually exclusive, and publish holds exactly this lock.
from soularr.beets_import import _beets_lock, _is_audio
from soularr.persistence import _atomic_write

logger = logging.getLogger("soularr")

_GB = 1024 ** 3
OFFLOAD_DIR = ".pn-offload"
INCOMING_DIR = ".pn-incoming"
HELPER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "offload_helper.sh")
_SSH_TIMEOUT = 120
# held walks the whole overflow root with du; give it longer.
_HELD_TIMEOUT = 600


class RemoteError(Exception):
    """The storage box did not give a usable answer."""


class BoxRefused(RemoteError):
    """The box ANSWERED, with OFFLOAD_ERR: it is reachable and says no. Distinct
    from a transport failure so the probe gate can tell "this box cannot be
    used" (invalid) from "cannot reach it right now" (unreachable)."""


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #
def fingerprint_digest(fingerprint):
    """The SHA256 digest part of a WinSCP fingerprint, without 'SHA256:'."""
    tokens = (fingerprint or "").split()
    if not tokens:
        return ""
    digest = tokens[-1]
    return digest[7:] if digest.startswith("SHA256:") else digest


def normalise_path(path):
    p = (path or "").strip()
    while "//" in p:
        p = p.replace("//", "/")
    if len(p) > 1:
        p = p.rstrip("/")
    return p


def overflow_key(fingerprint, path):
    """A box's identity: host-key digest + normalised path, never the host name.

    Must match PN's Get-PnOverflowKey exactly; the parity vector is in both
    suites. Seekr's panel dedupes the overflow backlog on it.
    """
    return f"{fingerprint_digest(fingerprint)}|{normalise_path(path)}"


def known_hosts_digests(path):
    """SHA256 digests (unpadded base64, as ssh and WinSCP print them) of every
    key PINNED in a known_hosts file. @revoked / @cert-authority lines are not
    pins and are skipped."""
    out = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text or text.startswith("#") or text.startswith("@"):
                continue
            parts = text.split()
            if len(parts) < 3:
                continue
            try:
                blob = base64.b64decode(parts[2], validate=True)
            except ValueError:
                continue
            out.add(base64.b64encode(hashlib.sha256(blob).digest())
                    .decode("ascii").rstrip("="))
    return out


def parse_reply(text, command):
    """The helper's output lines before its sentinel. A reply with no sentinel
    is a FAILURE -- a truncated answer must never read as an empty one."""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    if not lines:
        raise RemoteError(f"{command}: no sentinel (empty reply)")
    last = lines[-1].strip()
    if last == "OFFLOAD_OK":
        return lines[:-1]
    if last.startswith("OFFLOAD_ERR"):
        raise BoxRefused(f"{command}: {last[len('OFFLOAD_ERR'):].strip()}")
    raise RemoteError(f"{command}: no sentinel in reply {last[:200]!r}")


# --------------------------------------------------------------------------- #
# The remote
# --------------------------------------------------------------------------- #
def _nss_wrapper_lib():
    """Path of libnss_wrapper.so (Debian package libnss-wrapper), or None."""
    import glob
    hits = sorted(glob.glob("/usr/lib/*/libnss_wrapper.so")
                  + glob.glob("/usr/lib/libnss_wrapper.so"))
    return hits[0] if hits else None


class SshRemote:
    """The storage box, over ssh (control) and rclone (bytes)."""

    def __init__(self, *, host, port, user, key_file, known_hosts_file, path,
                 run=None, popen=None):
        self.host, self.port, self.user = host, int(port or 22), user
        self.key_file, self.known_hosts_file = key_file, known_hosts_file
        self.path = normalise_path(path)
        self._run = run or subprocess.run
        self._popen = popen or subprocess.Popen

    def _ssh_argv(self):
        return ["ssh", "-i", self.key_file, "-p", str(self.port),
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={self.known_hosts_file}",
                "-o", "ConnectTimeout=20", f"{self.user}@{self.host}"]

    def _ssh_env(self):
        """The environment for the ssh CLI.

        OpenSSH EXITS ("No user exists for uid 1000") when the running uid has
        no passwd entry -- and compose runs Soularr as a bare `user: 1000:1000`
        that the image does not name. Found by the test-environment drive; every
        unit test mocks subprocess and could not see it. rclone is unaffected (Go
        ssh never asks). So for such a uid, and only for the ssh subprocess, a
        one-line passwd/group pair is served through nss_wrapper.
        """
        env = dict(os.environ)
        getuid = getattr(os, "getuid", None)
        if getuid is None:                       # Windows: no uid, nothing to do
            return env
        uid, gid = os.getuid(), os.getgid()
        import pwd
        try:
            pwd.getpwuid(uid)
            return env
        except KeyError:
            pass
        lib = _nss_wrapper_lib()
        if lib is None:
            raise RemoteError(
                f"uid {uid} has no passwd entry, so ssh refuses to run, and "
                f"libnss_wrapper is not installed to supply one. Rebuild the "
                f"image (it installs libnss-wrapper) or run as a named user.")
        tmp = tempfile.gettempdir()
        passwd = os.path.join(tmp, f"soularr-offload-passwd-{uid}")
        group = os.path.join(tmp, f"soularr-offload-group-{gid}")
        with open(passwd, "w", encoding="utf-8") as fh:
            fh.write(f"soularr:x:{uid}:{gid}:soularr:{tmp}:/usr/sbin/nologin\n")
        with open(group, "w", encoding="utf-8") as fh:
            fh.write(f"soularr:x:{gid}:\n")
        env.update(LD_PRELOAD=lib, NSS_WRAPPER_PASSWD=passwd,
                   NSS_WRAPPER_GROUP=group, HOME=tmp)
        return env

    def helper(self, command, *args, timeout=_SSH_TIMEOUT):
        # ssh joins its remote argv into ONE string that the remote shell parses,
        # so every argument is quoted for that shell.
        remote = "bash -s -- " + " ".join(
            shlex.quote(str(a)) for a in (command, self.path, *args))
        with open(HELPER_PATH, "rb") as fh:
            # A CRLF checkout on Windows must not reach bash as '\r' in every line.
            script = fh.read().replace(b"\r\n", b"\n")
        try:
            proc = self._run(self._ssh_argv() + [remote], input=script,
                             capture_output=True, timeout=timeout,
                             env=self._ssh_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteError(f"{command}: {exc}") from None
        text = proc.stdout.decode("utf-8", "replace")
        try:
            return parse_reply(text, command)
        except RemoteError as exc:
            err = proc.stderr.decode("utf-8", "replace").strip()[-300:]
            raise type(exc)(f"{exc}{' -- ' + err if err else ''}") from None

    def free_bytes(self):
        lines = self.helper("df")
        try:
            return int(lines[0])
        except (IndexError, ValueError):
            raise RemoteError(f"df: unreadable answer {lines!r}") from None

    def state(self, oid):
        return self.helper("state", oid)[0]

    def finalize(self, oid):
        return self.helper("finalize", oid)

    def ack(self, oid):
        self.helper("ack", oid)

    def sweep(self, prefix, keep, age_minutes):
        return int(self.helper("sweep", prefix, str(int(age_minutes)),
                               *sorted(keep))[0])

    def held(self):
        lines = self.helper("held", timeout=_HELD_TIMEOUT)
        vals = dict(l.split(None, 1) for l in lines if " " in l)
        try:
            return int(vals["ALBUMS"]), int(vals["BYTES"])
        except (KeyError, ValueError):
            raise RemoteError(f"held: unreadable answer {lines!r}") from None

    def probe(self):
        """The box's requirements check (spec 2026-09-27 §5): its INFO/WARN
        lines. BoxRefused when the box fails a check."""
        return self.helper("probe")

    def copy(self, local_dir, oid, unit, should_stop):
        """rclone copy local_dir into the box's hidden incoming dir. Raises
        RemoteError on failure or when should_stop() turns true mid-copy."""
        # The incoming dir is keyed on the unit NAME, so every claim of that name
        # reuses it (final review C1/C2). prepare clears a stale receipt and any
        # sibling a failed earlier claim left; SYNC (not copy) then makes the
        # unit's dir match this claim exactly -- resuming what is already there,
        # deleting what is not ours any more (an album PN took meanwhile).
        self.helper("prepare", oid, unit)
        dest = f":sftp:{self.path}/{INCOMING_DIR}/{oid}/{unit}"
        argv = ["rclone", "sync", local_dir, dest, "--transfers", "4",
                "--retries", "3", "--low-level-retries", "10",
                "--stats", "0", "--log-level", "NOTICE"]
        env = dict(os.environ,
                   RCLONE_CONFIG=os.devnull,
                   RCLONE_SFTP_HOST=self.host,
                   RCLONE_SFTP_PORT=str(self.port),
                   RCLONE_SFTP_USER=self.user,
                   RCLONE_SFTP_KEY_FILE=self.key_file,
                   RCLONE_SFTP_KNOWN_HOSTS_FILE=self.known_hosts_file)
        problem = run_rclone(argv, env, self._popen, should_stop)
        if problem is None:
            raise RemoteError("copy stopped: shutting down")
        if problem:
            raise RemoteError(problem)


def run_rclone(argv, env, popen, should_stop, sleep=None, on_tick=None,
               log_path=None, on_output=None):
    """Run one rclone command to the end. '' on success, the reason on failure,
    None when should_stop() turned true and rclone was terminated. Shared by
    SshRemote.copy and rclone_offload (mode = rclone). on_tick runs after each
    1s poll. With log_path, rclone's output is appended to that file as it runs
    and kept, rather than going to a temporary one. on_output gets this run's
    whole output once rclone has exited."""
    sleep = sleep or time.sleep
    # stderr to a FILE, not a pipe: a long copy that logs retries would fill
    # a pipe's buffer and block rclone for ever. A log that cannot be opened
    # must not stop the move: a temporary file then.
    errlog = None
    if log_path:
        try:
            errlog = open(log_path, "a+b")
        except OSError as exc:
            logger.warning("offload: cannot write rclone's log %s: %s", log_path, exc)
    with errlog or tempfile.TemporaryFile() as errlog:
        errlog.seek(0, os.SEEK_END)
        start = errlog.tell()
        try:
            proc = popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=errlog)
        except OSError as exc:
            return f"cannot start rclone: {exc}"
        while proc.poll() is None:
            if should_stop():
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                return None
            sleep(1)
            if on_tick is not None:
                on_tick()
        errlog.seek(start)
        output = errlog.read().decode("utf-8", "replace")
        if on_output is not None:
            on_output(output)
        if proc.returncode == 0:
            return ""
        # The FIRST error, not the tail: at INFO level the tail is progress
        # lines and the retry summary, and the file that failed is at the top.
        errors = [line.split(" ERROR : ", 1)[1] for line in output.splitlines()
                  if " ERROR : " in line]
        tail = errors[0][:500] if errors else output.strip()[-500:]
        hint = ""
        if "knownhosts: key mismatch" in output:
            # Go's ssh negotiates its OWN preferred host-key type, unlike
            # OpenSSH, so a known_hosts pinning only one type fails here
            # even when that key is right.
            hint = (" -- known_hosts_file must hold every host key the "
                    "box offers: use `ssh-keyscan -p <port> <box>` "
                    "without -t")
        return f"rclone exited {proc.returncode}: {tail}{hint}"


# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #
Unit = namedtuple("Unit", "name path bytes newest")

# Unit names already reported as larger than a whole pass may move.
_oversize_logged = set()


def _raise(exc):
    raise exc


def _measure(path):
    """(bytes, newest mtime) of a tree, or (None, None) when any part cannot be
    read. Unreadable is NOT empty: a unit we cannot measure is never moved."""
    try:
        newest = os.lstat(path).st_mtime
        total = 0
        for dirpath, dirnames, filenames in os.walk(path, onerror=_raise):
            for n in dirnames:
                newest = max(newest, os.lstat(os.path.join(dirpath, n)).st_mtime)
            for n in filenames:
                st = os.lstat(os.path.join(dirpath, n))
                newest = max(newest, st.st_mtime)
                total += st.st_size
        return total, newest
    except OSError:
        return None, None


def list_units(root):
    """processed_dir's top-level entries that could be moved, NEWEST FIRST.

    A unit is a top-level directory -- PN's packing unit, which PN never splits --
    so moving whole units keeps that rule intact on both sides. Dot-entries are
    claim state (.pn-claim, .pn-offload), never units.
    """
    try:
        names = os.listdir(root)
    except OSError:
        logger.exception("offload: cannot list %s", root)
        return []
    units = []
    for name in names:
        if name.startswith("."):
            continue
        path = os.path.join(root, name)
        if os.path.islink(path) or not os.path.isdir(path):
            continue
        size, newest = _measure(path)
        if not size:
            continue
        units.append(Unit(name, path, size, newest))
    units.sort(key=lambda u: (-u.newest, u.name))
    return units


def next_unit(units, *, moved, cap, remote_room, skip):
    """The newest unit that fits this pass's cap and the box's room, or None.

    SKIPS, never stops, at a unit that does not fit: the goal is space, not order.
    """
    for u in units:
        if u.name in skip:
            continue
        if u.bytes > cap:
            if u.name not in _oversize_logged:
                _oversize_logged.add(u.name)
                logger.info("offload: %s (%.1fGB) is larger than max_gb_per_pass "
                            "and is never offloaded; PN gathers it from this stack.",
                            u.name, u.bytes / _GB)
            continue
        if moved + u.bytes > cap or u.bytes > remote_room:
            continue
        return u
    return None


def target_free_bytes():
    """disk_resume_gb, clamped up to disk_headroom_gb exactly as the gate clamps
    it, plus margin_gb (spec O4)."""
    resume_gb = max(soularr.disk_resume_gb or 0, soularr.disk_headroom_gb or 0)
    return int((resume_gb + (soularr.offload_margin_gb or 0)) * _GB)


# --------------------------------------------------------------------------- #
# Moving one unit
# --------------------------------------------------------------------------- #
_MAX_SUFFIX = 20
_status_lock = threading.Lock()
_status = {"state": "off"}


def _set_status(**fields):
    with _status_lock:
        _status.update(fields)


def offload_dir():
    return os.path.join(soularr.processed_dir, OFFLOAD_DIR)


def unit_id(name):
    """<worker_name>+<12 hex>. Derived from the unit NAME so a retry of the same
    unit resumes into the same incoming dir. '+' is the separator because names
    may contain '-' (PN's rule)."""
    # surrogateescape: os.listdir hands back a name that is not valid UTF-8 with
    # surrogate escapes, which a strict encode raises on -- every pass, for ever.
    digest = hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    return f"{soularr.worker_name}+{digest}"


def _state_path(oid):
    # A SIBLING of the claim dir, not inside it: a unit could be called state.json.
    return os.path.join(offload_dir(), oid + ".json")


def _write_state(oid, unit, phase):
    _atomic_write(_state_path(oid),
                  lambda fh: json.dump({"id": oid, "unit": unit, "phase": phase}, fh))


def _read_state(oid):
    try:
        with open(_state_path(oid), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) and data.get("unit") else None
    except (OSError, ValueError):
        return None


def _discard_claim(oid):
    try:
        os.rmdir(os.path.join(offload_dir(), oid))
    except FileNotFoundError:
        pass
    except OSError:
        logger.error("offload: %s still holds files; leaving it for the operator",
                     os.path.join(offload_dir(), oid))
        return
    try:
        os.remove(_state_path(oid))
    except FileNotFoundError:
        pass


_NOT_NEEDED = object()


def claim(unit, still_needed=None):
    """Rename the unit into .pn-offload/<oid>/. Returns oid; None if it is
    already gone (PN, or anything else, took it first) or an unfinished claim of
    the same name is still there; _NOT_NEEDED if still_needed() says the space
    came back while this waited for the beets lock.

    The state file is written BEFORE the claim dir exists, and both before the
    rename, so a crash never leaves a claim dir or a claimed unit without one."""
    oid = unit_id(unit.name)
    parent = os.path.join(offload_dir(), oid)
    with _beets_lock:
        # Re-checked HERE: the lock may have been held by an import for minutes.
        if still_needed is not None and not still_needed():
            return _NOT_NEEDED
        if not os.path.isdir(unit.path):
            return None
        if os.path.lexists(_state_path(oid)) or os.path.lexists(parent):
            # A claim of this NAME that is not finished (stuck finalizing, say).
            # Overwriting its state would lose the record of where it stands.
            logger.warning("offload: not claiming %s: an unfinished claim of that "
                           "name (%s) is still in %s", unit.name, oid, offload_dir())
            return None
        os.makedirs(offload_dir(), exist_ok=True)
        _write_state(oid, unit.name, "claimed")
        os.makedirs(parent)
        try:
            os.rename(unit.path, os.path.join(parent, unit.name))
        except FileNotFoundError:
            _discard_claim(oid)
            return None
    return oid


def _free_name(path):
    for n in range(2, _MAX_SUFFIX + 1):
        cand = f"{path} ({n})"
        if not os.path.exists(cand):
            return cand
    raise OSError(f"no free name for {path} after {_MAX_SUFFIX} tries")


def _holds_files(path):
    for _dirpath, _dirnames, filenames in os.walk(path):
        if filenames:
            return True
    return False


def _is_album(path):
    """Whether a unit directory IS one album rather than an artist folder of
    albums: it directly holds audio (PN's own test -- an album is a directory
    holding tracks), or it holds files and no subdirectories at all. A loose
    artist.jpg or .DS_Store beside album folders does NOT make it one album.
    The box-side helper's is_album applies the same rule."""
    files = dirs = False
    for e in os.scandir(path):
        if e.is_dir(follow_symlinks=False):
            dirs = True
        elif e.is_file(follow_symlinks=False):
            if _is_audio(e.name):
                return True
            files = True
    return files and not dirs


def restore(oid):
    """Put a claimed unit back into processed_dir. Only ever called before
    finalize began, so the local copy is whole. A name published meanwhile is
    merged album by album, the same ' (n)' rule Soularr's publish uses.

    True when the claim is gone. False when it could not be put back: it stays
    claimed, whole, and is shown as stuck (review minor 2) -- never raised into
    the pass, where it read as "pass failed" with nothing on the panel."""
    st = _read_state(oid)
    if st is None:
        logger.error("offload: cannot restore %s: its state file is unreadable", oid)
        _set_status(state="stuck", detail=f"{oid}.json is unreadable; the claim "
                                           "is left for the operator")
        return False
    unit = st["unit"]
    claimed = os.path.join(offload_dir(), oid, unit)
    target = os.path.join(soularr.processed_dir, unit)
    try:
        with _beets_lock:
            if os.path.isdir(claimed):
                if not os.path.exists(target):
                    os.rename(claimed, target)
                elif _is_album(claimed):
                    os.rename(claimed, _free_name(target))
                else:
                    for entry in os.listdir(claimed):
                        dest = os.path.join(target, entry)
                        if os.path.exists(dest):
                            dest = _free_name(dest)
                        os.rename(os.path.join(claimed, entry), dest)
                    os.rmdir(claimed)
    except OSError as exc:
        logger.error("offload: cannot put %s back into %s (%s); it stays claimed, "
                     "whole, in %s", unit, soularr.processed_dir, exc,
                     os.path.join(offload_dir(), oid))
        _set_status(state="stuck",
                    detail=f"{unit}: cannot put it back into processed_dir ({exc})")
        return False
    _discard_claim(oid)
    return True


def _delete_local(oid):
    """Delete a claim whose unit the box holds (phase finalized). False when
    the local copy is still there: the claim stays finalized and is STUCK, so
    the pass does not re-arm the immediate re-run and retry it every poll."""
    path = os.path.join(offload_dir(), oid)
    if os.path.isdir(path):
        if not soularr._safe_to_delete(path):
            logger.error("offload: refusing to delete %s", path)
            _set_status(state="stuck", detail=f"refusing to delete {path}")
            return False
        try:
            shutil.rmtree(path)
        except OSError as exc:
            # Raised, this aborted every later pass at reconcile() -- before
            # validate, the sweep and the figures -- with nothing on the panel.
            # The state stays "finalized", so the next pass simply retries.
            logger.error("offload: cannot delete %s (%s); retried next pass",
                         path, exc)
            _set_status(state="stuck", detail=f"cannot delete {path} ({exc})")
            return False
    try:
        os.remove(_state_path(oid))
    except FileNotFoundError:
        pass
    return True


def finish(remote, oid, unit_name):
    """finalize -> finalized -> delete local -> ack. Idempotent, so a stuck unit
    is simply finished again on the next pass."""
    try:
        remote.finalize(oid)
    except Exception as exc:                              # noqa: BLE001
        logger.warning("offload: finalizing %s on the box failed (%s); it stays "
                       "claimed and is retried next pass.", unit_name, exc)
        _set_status(state="stuck", detail=f"{unit_name}: {exc}")
        return "stuck"
    _write_state(oid, unit_name, "finalized")
    if not _delete_local(oid):
        return "stuck"        # the box holds it; the next pass retries the delete
    try:
        remote.ack(oid)
    except Exception as exc:                              # noqa: BLE001
        logger.info("offload: ack of %s failed (%s); the box keeps a receipt only",
                    oid, exc)
    return "moved"


def move_unit(remote, unit, should_stop, still_needed=None):
    oid = claim(unit, still_needed)
    if oid is _NOT_NEEDED:
        return "not_needed"
    if oid is None:
        return "gone"
    claimed = os.path.join(offload_dir(), oid, unit.name)
    if not _holds_files(claimed):
        # PN emptied it between our listing and our claim (final review I3). An
        # empty unit copies nothing and finalizes nothing -- claimed, it would be
        # stuck for ever. Hand the shell back; PN's sweep removes it.
        return "gone" if restore(oid) else "stuck"
    try:
        _write_state(oid, unit.name, "copying")
        remote.copy(claimed, oid, unit.name, should_stop)
    except Exception as exc:                              # noqa: BLE001
        # COPY, NOT MOVE: the local unit is still whole, so undo is one rename.
        logger.warning("offload: copying %s failed (%s); returning it to %s",
                       unit.name, exc, soularr.processed_dir)
        return "restored" if restore(oid) else "stuck"
    # Written BEFORE finalize is called: from here on, never restore locally.
    _write_state(oid, unit.name, "finalizing")
    return finish(remote, oid, unit.name)


# --------------------------------------------------------------------------- #
# Validation, status, the pass, service
# --------------------------------------------------------------------------- #
_lock = threading.Lock()
_worker = None
_last_pass_at = None
_last_kind = ["refresh"]          # list: mutated by the worker thread
_stop = threading.Event()
_full_logged = [False]
_invalid_logged = [""]
_probed = [None]                  # the box (_box_id) whose probe passed in this process


def reset():
    """A new process's state (test hook)."""
    global _worker, _last_pass_at
    with _lock:
        _worker = None
        _last_pass_at = None
    _last_kind[0] = "refresh"
    _stop.clear()
    _full_logged[0] = False
    _invalid_logged[0] = ""
    _probed[0] = None
    _oversize_logged.clear()
    with _status_lock:
        _status.clear()
        _status["state"] = "off"


def configured():
    return bool(soularr.offload_sftp_host)


def declaration():
    """What check-in declares to Seekr. Sent whenever a host is configured,
    REGARDLESS of `enabled`, so a retired box keeps being drained by PN."""
    if not configured():
        return None
    # mode = rclone moves to a box no PN gathers from: nothing to declare.
    if soularr.rclone_offload.active():
        return None
    # A half-filled section is not declared. Seekr answers an incomplete
    # declaration with a 422, which registration treats as FATAL -- so a
    # disabled [Offload] still being filled in would stop the whole stack at
    # the next check-in. validate() names the missing key at ERROR instead.
    if not (soularr.offload_sftp_user and soularr.offload_path
            and soularr.offload_host_key_fingerprint):
        return None
    return {"host": soularr.offload_sftp_host,
            "port": int(soularr.offload_sftp_port or 22),
            "user": soularr.offload_sftp_user or "",
            "path": soularr.offload_path or "",
            "host_key": soularr.offload_host_key_fingerprint or ""}


def _overflow_acknowledged():
    return soularr.registration.overflow_acknowledged()


def _has_joined():
    return soularr.registration.has_joined()


# Not a fault: every startup runs a pass before the first check-in answers.
# Logged at INFO, not as "offload is OFF" (review minor 1).
AWAITING_CHECKIN = "waiting for this stack's first check-in with Seekr"


def _same_device(a, b):
    return os.stat(a).st_dev == os.stat(b).st_dev


def config_problem(keys, action):
    """The local checks both modes share: '' or the reason. `keys` are the
    [Offload] keys that must be set; `action` names what a pause would start."""
    for key in keys:
        if not getattr(soularr, "offload_" + key):
            return f"[Offload] {key} is not set"
    if not normalise_path(soularr.offload_path).startswith("/"):
        return "[Offload] path must be absolute"
    if not soularr.processed_dir:
        return "[Slskd] processed_dir is not set; there is nothing to offload from"
    if (soularr.disk_headroom_gb or 0) <= 0:
        return ("[Download Settings] disk_headroom_gb is 0, so there is no disk "
                f"pause and nothing would ever start a {action}")
    try:
        if not _same_device(soularr.processed_dir, soularr.slskd_download_dir):
            return ("processed_dir and download_dir are on different devices; "
                    "freeing one would not move the free space the gate measures")
    except OSError as exc:
        return f"cannot stat processed_dir/download_dir: {exc}"
    return ""


def validate():
    """'' when offloading may run, else the reason, naming the fix. Fail-closed."""
    if not configured():
        return "no [Offload] sftp_host"
    problem = config_problem(("sftp_user", "sftp_key_file", "known_hosts_file",
                              "host_key_fingerprint", "path"), "pass")
    if problem:
        return problem
    try:
        pinned = known_hosts_digests(soularr.offload_known_hosts_file)
    except OSError as exc:
        return f"cannot read [Offload] known_hosts_file: {exc}"
    if fingerprint_digest(soularr.offload_host_key_fingerprint) not in pinned:
        return ("[Offload] host_key_fingerprint does not match any key in "
                "known_hosts_file; Soularr and PN would pin different machines")
    if not _overflow_acknowledged():
        if not _has_joined():
            return AWAITING_CHECKIN
        return ("Seekr has not acknowledged this stack's overflow box at check-in "
                "(an older Seekr, or this stack has not joined the fleet); PN "
                "could not see anything moved there")
    return ""


def make_remote():
    return SshRemote(host=soularr.offload_sftp_host, port=soularr.offload_sftp_port,
                     user=soularr.offload_sftp_user,
                     key_file=soularr.offload_sftp_key_file,
                     known_hosts_file=soularr.offload_known_hosts_file,
                     path=soularr.offload_path)


def status_fields():
    """Merged into the drivers' update_status calls, like disk_pause_fields."""
    with _status_lock:
        return {"offload": dict(_status)}


def _stopping():
    return _stop.is_set() or soularr.shutdown_event.is_set()


def _space_still_short():
    """Whether local free space is still below the target. Asked again inside
    the claim, under the beets lock: an import may have held that lock for
    minutes and freed the space meanwhile (review minor 7). An unmeasurable
    disk reads as "no": never claim on a guess."""
    free = diskguard.disk_free_bytes(soularr.slskd_download_dir)
    return free is not None and free < target_free_bytes()


def run_pass(remote):
    """Move units, newest first, until free space reaches the target, the cap is
    spent, the box has no room, or nothing else fits."""
    target = target_free_bytes()
    cap = int(soularr.offload_max_gb_per_pass * _GB)
    min_free = int(soularr.offload_remote_min_free_gb * _GB)
    units = list_units(soularr.processed_dir)
    moved, skip = 0, set()
    pass_target = None
    while not _stopping():
        free = diskguard.disk_free_bytes(soularr.slskd_download_dir)
        if free is None:
            _set_status(state="idle", detail="local free space cannot be measured")
            return
        need = target - free
        if need <= 0:
            break
        if pass_target is None:
            pass_target = min(need, cap)
        try:
            room = remote.free_bytes() - min_free
        except RemoteError as exc:
            _set_status(state="unreachable", detail=str(exc))
            logger.warning("offload: the storage box is unreachable: %s", exc)
            return
        if room <= 0:
            _set_status(state="overflow_full", detail="")
            if not _full_logged[0]:
                _full_logged[0] = True
                logger.info("offload: the storage box is below remote_min_free_gb; "
                            "not offloading until PN drains it.")
            return
        _full_logged[0] = False
        _set_status(state="offloading", detail="",
                    pass_target_gb=round(pass_target / _GB, 1),
                    pass_moved_gb=round(moved / _GB, 1))
        unit = next_unit(units, moved=moved, cap=cap, remote_room=room, skip=skip)
        if unit is None:
            break
        skip.add(unit.name)
        outcome = move_unit(remote, unit, _stopping, still_needed=_space_still_short)
        if outcome == "not_needed":
            break             # the space came back while the claim waited on beets
        if outcome == "moved":
            moved += unit.bytes
            logger.info("offload: moved %s (%.1fGB) to the storage box", unit.name,
                        unit.bytes / _GB)
        elif outcome in ("stuck", "restored"):
            return            # the box is failing; retry after retry_interval
    _set_status(state="idle", pass_moved_gb=round(moved / _GB, 1))


def _refresh_figures(remote):
    # held first and on its own: a box whose df refuses (an unreadable quota)
    # still shows what it holds -- PN is draining that backlog regardless.
    try:
        albums, nbytes = remote.held()
    except RemoteError as exc:
        _figures_failed(exc)
        return
    _set_status(held_albums=albums, held_gb=round(nbytes / _GB, 1),
                key=overflow_key(soularr.offload_host_key_fingerprint,
                                 soularr.offload_path))
    try:
        free = remote.free_bytes()
    except RemoteError as exc:
        _figures_failed(exc)
        return
    _set_status(remote_free_gb=round(free / _GB, 1))


def _figures_failed(exc):
    # stuck and a refused probe are the more specific states; keep them.
    with _status_lock:
        if _status.get("state") not in ("stuck", "invalid"):
            _status.update(state="unreachable", detail=str(exc))


def _leftovers():
    try:
        return bool(soularr.processed_dir) and bool(os.listdir(offload_dir()))
    except OSError:
        return False


def _local_ids():
    try:
        return {n[:-5] for n in os.listdir(offload_dir()) if n.endswith(".json")}
    except OSError:
        return set()


def _box_id():
    """Which box a probe vouches for. [Offload] reloads live, so a pass for one
    box must not carry over to the next one configured."""
    return (soularr.offload_sftp_host, soularr.offload_sftp_port,
            soularr.offload_sftp_user, soularr.offload_path)


def _probe(remote, show=True):
    """True once the box probe has passed in this process (spec 2026-09-27 §6).

    A box that answers and fails a check is `invalid` (one latched ERROR, the
    same line an invalid configuration logs); a box that cannot be reached is
    `unreachable` and simply retried. Only a PASS is latched, and only for the
    box it ran against. show=False logs but leaves the status alone (stuck
    claims own it)."""
    box = _box_id()
    if _probed[0] == box:
        return True
    try:
        lines = remote.probe()
    except BoxRefused as exc:
        problem = f"box {exc}"            # exc reads "probe: <reason>"
        if problem != _invalid_logged[0]:
            _invalid_logged[0] = problem
            logger.error("offload is OFF: %s", problem)
        if show:
            _set_status(state="invalid", detail=problem)
        return False
    except RemoteError as exc:
        if show:
            _set_status(state="unreachable", detail=str(exc))
        logger.warning("offload: the storage box is unreachable: %s", exc)
        return False
    for line in lines:
        kind, _, text = line.partition(" ")
        (logger.warning if kind == "WARN" else logger.info)(
            "offload: box probe: %s", text)
    _probed[0] = box
    return True


def _work():
    try:
        remote = make_remote() if configured() else None
        stuck = reconcile(remote)
        problem = validate()
        if problem:
            if problem != _invalid_logged[0]:
                _invalid_logged[0] = problem
                if problem == AWAITING_CHECKIN:
                    logger.info("offload: %s; not offloading until it answers", problem)
                else:
                    logger.error("offload is OFF: %s", problem)
            _set_status(state="invalid" if configured() else "off", detail=problem)
            # "held", not "refresh": only a HEALTHY refresh arms the immediate
            # re-run on a pause, or an invalid/stuck offloader would ssh to the
            # box on every 5s poll for as long as the stack is paused (review I1).
            _last_kind[0] = "held"
            if problem == AWAITING_CHECKIN and not stuck:
                # Not a fault, and nothing here touched the box: let the next
                # poll after the check-in answers start a pass on a pause,
                # rather than holding a stack that restarted FULL for a whole
                # retry_interval.
                _last_kind[0] = "refresh"
            return
        # A failing probe refuses new MOVES only: the sweep and the held
        # figures below still run, because PN keeps draining a box the stack
        # may not move to (a retired one), and its backlog must stay visible.
        # Stuck claims keep their own state and detail.
        probed = _probe(remote, show=not stuck)
        if probed:
            _invalid_logged[0] = ""
        if stuck:
            _set_status(state="stuck")
            _last_kind[0] = "held"
        elif not probed:
            # Parent review I1: an unusable box waits retry_interval, never
            # the next 5s poll.
            _last_kind[0] = "held"
        elif soularr.offload_enabled and soularr.disk_pause_event.is_set():
            _last_kind[0] = "move"
            run_pass(remote)
        else:
            _last_kind[0] = "refresh"
            _set_status(state="idle", detail="")
        try:
            remote.sweep(f"{soularr.worker_name}+", _local_ids(), 1440)
        except RemoteError as exc:
            logger.info("offload: sweep of stale incoming copies failed: %s", exc)
        _refresh_figures(remote)
    except Exception:                                     # noqa: BLE001
        logger.exception("offload: pass failed; the daemon is unaffected")


def service(now=None):
    """Start a pass if one is due. Non-blocking; never raises. Same shape as
    reaper.service: the clock is stamped BEFORE the pass so a raising pass
    cannot hot-loop."""
    global _worker, _last_pass_at
    if soularr.rclone_offload.active():
        return soularr.rclone_offload.service(now)
    try:
        if not (configured() or _leftovers()):
            return False
        now = time.time() if now is None else now
        interval = max(60, soularr.offload_retry_interval or 600)
        with _lock:
            if _worker is not None and _worker.is_alive():
                return False
            due = (_last_pass_at is None or now - _last_pass_at >= interval
                   or (soularr.disk_pause_event.is_set()
                       and soularr.offload_enabled
                       and _last_kind[0] == "refresh"))
            if not due:
                return False
            _last_pass_at = now
            _worker = threading.Thread(target=_work, name="offload", daemon=True)
            worker = _worker
        worker.start()
        return True
    except Exception:                                     # noqa: BLE001
        logger.exception("offload: service failed; the daemon is unaffected")
        return False


def join(timeout=None):
    with _lock:
        worker = _worker
    if worker is not None:
        worker.join(timeout)


def shutdown(timeout=10):
    """Stop at the next safe point. An in-flight copy is killed and its unit
    restored before the worker exits (move_unit's except path).

    A SHORT wait (final review I2): cli calls this first, and the container's
    stop grace is 60s -- waiting that long here would let Docker SIGKILL the
    process before claims are released and the stack checks out. A worker
    still inside a helper call or waiting on _beets_lock is simply abandoned
    (a daemon thread); every phase it can be in is recovered by reconcile()."""
    _stop.set()
    # ONE timeout for both workers (both are alive only after a live mode
    # switch): sequential full waits would double it.
    deadline = time.monotonic() + timeout
    soularr.rclone_offload.shutdown(timeout)
    join(max(0.0, deadline - time.monotonic()))


def reconcile(remote):
    """Resolve every claim left in .pn-offload. Returns how many are still stuck.

    By PHASE (plan deviation 1):
      claimed / copying -> restore: the local copy is whole (copy, not move)
      finalizing        -> finish: some albums may already be visible to PN on
                           the box, so restoring would duplicate them
      finalized         -> delete the local copy; ack if the box answers
    Runs at the start of EVERY pass, so a stuck unit is retried each pass.
    """
    if not soularr.processed_dir:
        return 0
    try:
        names = os.listdir(offload_dir())
    except FileNotFoundError:
        return 0
    stuck = 0
    for name in sorted(names):
        if not name.endswith(".json"):
            continue
        oid = name[:-5]
        st = _read_state(oid)
        if st is None:
            logger.error("offload: %s is unreadable; leaving %s for the operator",
                         name, os.path.join(offload_dir(), oid))
            _set_status(state="stuck", detail=f"{name} is unreadable; the claim "
                                              "is left for the operator")
            stuck += 1
            continue
        phase, unit = st.get("phase"), st["unit"]
        if phase in ("claimed", "copying"):
            if not restore(oid):
                stuck += 1
        elif phase == "finalizing":
            if remote is None:
                _set_status(state="stuck",
                            detail=f"{unit}: no storage box configured to finish it")
                logger.warning("offload: %s was being finalized and no box is "
                               "configured to finish it; it stays claimed.", unit)
                stuck += 1
            elif finish(remote, oid, unit) == "stuck":
                stuck += 1
        elif phase == "finalized":
            if not _delete_local(oid):
                stuck += 1
            elif remote is not None:
                try:
                    remote.ack(oid)
                except Exception:                         # noqa: BLE001
                    pass
        else:
            logger.error("offload: %s has unknown phase %r; leaving it", name, phase)
            stuck += 1
    # A claim directory with no state file. This module writes the state first,
    # but an older build made the directory first, so a kill could leave one
    # EMPTY: nothing to lose, so it is removed (it was logged every pass for
    # ever). One that holds anything is named, never touched.
    for name in names:
        if not name.endswith(".json") and f"{name}.json" not in names:
            path = os.path.join(offload_dir(), name)
            if name.endswith(".tmp") and os.path.isfile(path):
                # A temp file _atomic_write left when killed mid-write. Only this
                # thread writes here, so none is live. Not a claim directory:
                # rmdir on it failed and was logged as one every pass for ever.
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            try:
                os.rmdir(path)
                logger.info("offload: removed %s, an empty claim directory with "
                            "no state file", path)
            except OSError:
                logger.error("offload: %s has no state file; leaving it for the "
                             "operator", path)
    return stuck
