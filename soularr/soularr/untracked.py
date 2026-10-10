"""
Untracked slskd transfers, and the files they leave behind.

A transfer slskd holds that no album in grab_list tracks downloads into a folder no
album owns. Traced live on the test stack 2026-09-27 (two reproductions, stock and
perf slskd), it gets there three ways:

  - a cancel that did not take (slskd restarting or erroring): cancel_and_delete keeps
    the local bytes, rightly, but the album is dropped and nothing retries the cancel;
  - an enqueue call that RAISED after slskd had registered the files (a 500 under
    database locks, a timeout): slskd_do_enqueue returned as if nothing was queued;
  - slskd restarting: it re-requests every still-queued transfer under a NEW id, so
    both of the above come back to life and download with nothing tracking them.

What they leave then lands under the same local folder name as the album's next
grab. slskd never overwrites, so the new download is written "<name>_<ticks>" beside
the leftover, and the leftover (another edition, or a different rip) is what sat
under the tracked name -- a good download lost to beets over a wrong track.

This module closes that from three sides:

  sweep_untracked_transfers  every untracked_sweep_interval seconds: cancel any LIVE
                             transfer that has stayed untracked for
                             untracked_transfer_grace seconds, and dispose of the files
                             ENDED untracked transfers left in the download dir (and
                             their partials in slskd's incomplete dir).
  prepare_download_folder    before any enqueue: clear the target folder of leftovers
                             no tracked album owns, so the grab cannot collide.
  enqueue_in_flight          what slskd_do_enqueue is registering right now counts as
                             tracked, so the sweep never races an admission;
  admission_hold             and what it registered stays tracked until the album
                             is in grab_list (every disc of a multi-disc album).

"Tracked" means a file of an album in the active grab_list, or a key an enqueue is
registering; with no grab_list registered (outside the monitor) nothing is touched,
because nothing can be told apart. It is deliberately broad: ANY live transfer no
album tracks is cancelled, including one queued by hand in slskd's UI -- the
operator's call (2026-09-27): do manual downloads while Soularr is stopped.
"""
import contextlib
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import soularr
from soularr.persistence import OK, UNREADABLE, read_json_file
from soularr.staging_guard import _quarantine as _quarantine_file

logger = logging.getLogger("soularr")

# The grab_list the running monitor loop owns (set_active_grab_list). None outside it.
_active = {"grab_list": None}
# (username, remote filename) -> number of enqueues currently registering it.
_in_flight = {}
# (username, remote filename) -> monotonic time the sweep first saw it live and untracked.
_first_seen = {}
# Ended untracked keys whose partial the sweep has already looked for: each look is a
# walk of the whole incomplete dir, and slskd keeps ended records until they are swept.
_partials_done = set()
_state_lock = threading.Lock()
_last_sweep = {"at": None}
# Per admitting thread: the keys admission_hold keeps tracked until the album is in
# grab_list (hold_until_admitted). None outside a hold.
_admission = threading.local()


def set_active_grab_list(grab_list):
    """Register (or with None, clear) the grab_list the monitor loop is driving."""
    _active["grab_list"] = grab_list


def reset_untracked_state():
    """Forget everything; for tests."""
    with _state_lock:
        _in_flight.clear()
        _first_seen.clear()
        _partials_done.clear()
    _last_sweep["at"] = None
    _active["grab_list"] = None
    _admission.keys = None


def _acquire(keys):
    with _state_lock:
        for key in keys:
            _in_flight[key] = _in_flight.get(key, 0) + 1


def _release(keys):
    """Let go of `keys`; the sweep's grace for each restarts from now."""
    with _state_lock:
        for key in keys:
            left = _in_flight.get(key, 0) - 1
            if left > 0:
                _in_flight[key] = left
            else:
                _in_flight.pop(key, None)
            _first_seen.pop(key, None)


@contextlib.contextmanager
def enqueue_in_flight(username, filenames):
    """
    Hold (username, filename) for each of `filenames` as tracked while the block runs.

    slskd_do_enqueue wraps its whole registration in this: from the POST until it
    returns, the transfers exist in slskd but no album holds them yet. What it
    registered stays held past that return when an admission_hold is open
    (hold_until_admitted); otherwise the sweep's grace period covers the gap to the
    grab_list insert, and is restarted here so it is measured from the release.
    """
    keys = [(username, name) for name in filenames]
    _acquire(keys)
    try:
        yield
    finally:
        _release(keys)


@contextlib.contextmanager
def admission_hold():
    """
    Keep what this thread's enqueues register tracked until the block exits.

    enqueue_in_flight ends when slskd_do_enqueue returns, but an album enters
    grab_list only once its caller has enqueued EVERY folder of it. A multi-disc
    album's first disc was untracked for as long as the other discs took to
    register -- minutes under slskd lock storms, past the grace -- so the sweep
    cancelled it, and disposed of any of its tracks that had already finished (the
    ended-transfer branch has no grace). enqueue_plan wraps the whole admission, the
    grab_list insert included, in this. Nested holds defer to the outermost.
    """
    if getattr(_admission, "keys", None) is not None:
        yield
        return
    _admission.keys = []
    try:
        yield
    finally:
        keys, _admission.keys = _admission.keys, None
        _release(keys)


def hold_until_admitted(username, filenames):
    """Keep these keys tracked until the enclosing admission_hold exits (no-op outside one)."""
    held = getattr(_admission, "keys", None)
    if held is None:
        return
    keys = [(username, name) for name in filenames]
    _acquire(keys)
    held.extend(keys)


def _norm(path):
    return os.path.normcase(os.path.normpath(path))


def _parked_files():
    """
    The files of every album parked in place, or None when the parked store could
    not be READ. load_parked_imports turns an unreadable file into {} (right for its
    callers: the albums return to ordinary retrying), but here {} would make every
    parked album's audio look untracked, and the sweep would dispose of it. Absent
    and unparseable still mean none, as they do there. Read directly, so this
    once-a-minute look neither sets nor lifts the store's save guard.
    """
    path = soularr.parked_imports_file_path
    if not path:
        return []
    state, parked, error = read_json_file(path)
    if state == UNREADABLE:
        logger.warning(f"Could not read the parked imports at {path} ({error}); "
                       f"leaving leftovers alone until it can be read.")
        return None
    if state != OK or not isinstance(parked, dict):
        return []
    # Its cover image ("extras") too: parked with the album, un-parked with it.
    return [f for entry in parked.values() if isinstance(entry, dict)
            for f in (entry.get("files") or []) + (entry.get("extras") or [])]


def _owned(grab_list=None):
    """
    (keys, paths) spoken for by tracked or in-flight transfers, or None when that
    cannot be told: no grab_list given or registered, or the parked store unreadable.
    A path covers its "<stem>_<ticks>" renames too: when a leftover holds the clean
    name, the tracked download IS the renamed copy.

    Albums PARKED in place count as tracked too. They left grab_list for the parked
    store with their audio still in the download dir and their slskd records never
    removed, and parking promises not to delete a byte: a force import un-parks them.
    """
    if grab_list is None:
        grab_list = _active["grab_list"]
    if grab_list is None:
        return None
    parked = _parked_files()
    if parked is None:
        return None
    keys = set()
    with soularr.grab_list_lock:
        for entry in list(grab_list.values()):
            # Its cover image (search.artwork_files) belongs to the album too.
            for f in (entry.get("files") or []) + (entry.get("extras") or []):
                keys.add((f.get("username"), f.get("filename")))
    for f in parked:
        keys.add((f.get("username"), f.get("filename")))
    with _state_lock:
        keys.update(_in_flight)
    paths = set()
    for _user, name in keys:
        local = soularr.local_file_for(name)
        if local:
            paths.add(_norm(local))
    return keys, paths


def tracked_keys():
    """The (username, remote filename) keys tracked or in flight right now, or None
    when that cannot be told (see _owned)."""
    owned = _owned()
    return None if owned is None else owned[0]


def _is_owned_path(path, owned_paths):
    """True for a tracked file's path or any slskd rename of it."""
    if _norm(path) in owned_paths:
        return True
    m = soularr.importer._TICKS_RE.match(os.path.basename(path))
    if m:
        clean = os.path.join(os.path.dirname(path), m.group("stem") + m.group("ext"))
        return _norm(clean) in owned_paths
    return False


def dispose_residue(paths, why):
    """
    Quarantine (default) or delete `paths` per residue_action; returns how many went.
    Quarantine files go under dupe_quarantine_dir/<folder>/, where the reaper ages
    them out. With quarantine chosen but no dupe_quarantine_dir configured, the files
    are left where they are: deleting was not asked for.
    """
    done = 0
    action = soularr.residue_action or "quarantine"
    for path in paths:
        if not os.path.isfile(path):
            continue
        if action == "delete":
            try:
                os.remove(path)
                done += 1
            except OSError:
                logger.warning(f"Could not delete residue {path}", exc_info=True)
        elif soularr.dupe_quarantine_dir:
            if _quarantine_file(path, os.path.dirname(path), soularr.dupe_quarantine_dir):
                done += 1
        else:
            logger.warning(f"Leaving residue {path}: residue_action is quarantine but "
                           f"dupe_quarantine_dir is not set.")
    if done:
        verb = "Deleted" if action == "delete" else "Quarantined"
        logger.info(f"{verb} {done} leftover file(s) ({why}): "
                    f"{', '.join(os.path.basename(p) for p in paths[:5])}")
    return done


def _delete_partials(username, remote_filename):
    """Delete this transfer's partial file from slskd's incomplete dir, if mounted."""
    parts = remote_filename.split("\\")
    if len(parts) < 2:
        return 0
    found = soularr.find_in_incomplete([{"file_dir": "\\".join(parts[:-1]), "filename": remote_filename}])
    removed = 0
    for path, _size in found.values():
        try:
            os.remove(path)
            removed += 1
        except OSError:
            logger.warning(f"Could not delete partial {path}", exc_info=True)
    return removed


def _is_live(record):
    return not str(record.get("state") or "").startswith("Completed")


def _force_import_active():
    """
    A force import is queued or running. Its disk half imports exactly the folders
    no album claims, so the sweep leaves their files alone meanwhile: disposing of
    them would pull audio out from under a beets run, and the paused-and-drained
    sweep that fires when the force import's drain completes would empty the folders
    it is about to import.
    """
    try:
        return soularr.tasks.snapshot().get("state") != soularr.tasks.IDLE
    except Exception:
        # Cannot tell: dispose of nothing this pass (the next one asks again).
        return True


def _finished_albums_in_download_dir():
    """
    Finished albums may be sitting in the download dir itself: the legacy (music_tag)
    import files them there, as download_dir/<"Artist - Title">, when processed_dir
    is unset (use_beets refuses to run without one). No grab_list entry owns them,
    so "audio no album tracks" stops meaning "leftover". The sweep then disposes of
    nothing in the download dir, and prepare_download_folder clears only the names
    the grab is about to write.
    """
    return not soularr.processed_dir


def _requested_leftovers(folder, names, requested_filenames):
    """The files in `folder` a grab of `requested_filenames` would collide with: the
    same names, and slskd's "<stem>_<ticks>" renames of them."""
    wanted = {os.path.normcase(os.path.basename(soularr.local_file_for(r) or ""))
              for r in requested_filenames or []}
    wanted.discard("")
    hits = []
    for name in names:
        m = soularr.importer._TICKS_RE.match(name)
        clean = m.group("stem") + m.group("ext") if m else name
        if os.path.normcase(clean) in wanted:
            hits.append(os.path.join(folder, name))
    return hits


def _recently_ended_by_shutdown(records, now_wall):
    """
    True while slskd may still re-request a transfer it ended by restarting (it does,
    20-70s after it answers). Its partial is left alone until then; the re-requested
    copy is live and untracked, so the next sweep cancels it.
    """
    for record in records:
        if not soularr.slskd_ops._ended_by_shutdown(record):
            continue
        ended = record.get("endedAt") or ""
        try:
            ended_at = datetime.fromisoformat(ended.replace("Z", "+00:00"))
            if ended_at.tzinfo is None:
                ended_at = ended_at.replace(tzinfo=timezone.utc)
        except ValueError:
            # Unknown is not "long ago": hold it, and the reaper has it later if need be.
            return True
        if now_wall - ended_at.timestamp() < soularr.REENQUEUE_GRACE_SECONDS:
            return True
    return False


def sweep_untracked_transfers(index=None, now=None, grab_list=None):
    """
    One pass: cancel live untracked transfers past the grace period, and dispose of
    the files ended untracked transfers left behind. Returns (cancelled, disposed).

    `grab_list` overrides the registered one: the monitor's final sweep runs after the
    loop has let go of it, just before slskd's finished records are cleared (without
    them, a leftover can no longer be traced to its transfer).

    Never raises: a sweep is housekeeping, and must not be the reason the monitor
    loop stops. Does nothing without a grab_list or while slskd is unreadable.
    """
    try:
        return _sweep(index, now, grab_list)
    except Exception:
        logger.exception("Untracked-transfer sweep failed; will retry next interval")
        return 0, 0


def _sweep(index, now, grab_list):
    if grab_list is None and _active["grab_list"] is None:
        return 0, 0
    if index is None:
        index = soularr.fetch_downloads_index()
    by_name = getattr(index, "by_name", None)
    if by_name is None:
        return 0, 0
    # What is tracked is read AFTER slskd's list, never before: a transfer in that
    # list was registered before it was read, so by now its admission is either
    # still held or already in grab_list. Read first, an admission that registered
    # (and finished a small file) during the read would look untracked.
    owned = _owned(grab_list)
    if owned is None:
        return 0, 0
    owned_keys, owned_paths = owned
    now = time.monotonic() if now is None else now
    now_wall = time.time()
    grace = soularr.untracked_transfer_grace or 0
    disposing = not _force_import_active()
    # Partials in slskd's incomplete dir are never a finished album; the download
    # dir's files may be (_finished_albums_in_download_dir).
    clearing_downloads = disposing and not _finished_albums_in_download_dir()
    disposed = 0
    folder_exists = {}
    emptied = set()
    to_cancel = []
    for key, records in by_name.items():
        username, remote_filename = key
        if key in owned_keys:
            with _state_lock:
                _first_seen.pop(key, None)
                _partials_done.discard(key)
            continue
        live = [r for r in records if _is_live(r)]
        if live:
            # Cancelling a transfer slskd is still enqueueing is what strands it as a
            # ghost (slskd_ops.MID_ENQUEUE_STATES); it leaves that state in seconds.
            if any(r.get("state") in soularr.MID_ENQUEUE_STATES for r in live):
                continue
            with _state_lock:
                first = _first_seen.setdefault(key, now)
                _partials_done.discard(key)
            if now - first < grace:
                continue
            to_cancel.extend((username, remote_filename, record) for record in live)
            continue
        with _state_lock:
            _first_seen.pop(key, None)
        local = soularr.local_file_for(remote_filename)
        if not local or not disposing or _recently_ended_by_shutdown(records, now_wall):
            continue
        folder = os.path.dirname(local)
        if clearing_downloads and folder not in folder_exists:
            folder_exists[folder] = os.path.isdir(folder)
        if clearing_downloads and folder_exists[folder]:
            candidates = ([local] if os.path.isfile(local) else []) + soularr.find_renamed_orphans(
                folder, os.path.basename(local))
            leftovers = [p for p in candidates if not _is_owned_path(p, owned_paths)]
            if leftovers and dispose_residue(leftovers, f"untracked transfer from {username}"):
                disposed += len([p for p in leftovers if not os.path.exists(p)])
                emptied.add(folder)
        # NOT behind the download folder's existence: a transfer that never finished
        # left nothing there, only its partial -- which is the case this is for.
        if (soularr.slskd_incomplete_dir and key not in _partials_done
                and not _is_owned_path(local, owned_paths)):
            _delete_partials(username, remote_filename)
            with _state_lock:
                _partials_done.add(key)
    for folder in emptied:
        # Only if nothing is left: rmdir refuses a non-empty directory.
        try:
            os.rmdir(folder)
        except OSError:
            pass
    with _state_lock:
        # Keys slskd no longer holds at all (removed): nothing left to time.
        for key in [k for k in _first_seen if k not in by_name]:
            del _first_seen[key]
        _partials_done.intersection_update(by_name)
    results = _cancel_all(to_cancel)
    if disposing and soularr.slskd_incomplete_dir:
        # A confirmed cancel leaves the partial behind in slskd's incomplete dir, and
        # with remove=True no later sweep sees an ended record to clear it by.
        for (username, remote_filename, _record), ok in zip(to_cancel, results):
            local = soularr.local_file_for(remote_filename)
            if ok and local and not _is_owned_path(local, owned_paths):
                _delete_partials(username, remote_filename)
    return sum(results), disposed


def _cancel_one(job):
    username, remote_filename, record = job
    try:
        soularr.slskd.transfers.cancel_download(
            username=username, id=record.get("id"), remove=True)
    except Exception:
        logger.warning(f"Could not cancel untracked transfer {remote_filename} from "
                       f"{username}; will retry next sweep", exc_info=True)
        return False
    logger.info(f"Cancelled untracked transfer {remote_filename} from {username} "
                f"({record.get('state')}): no album tracks it.")
    return True


def _cancel_all(jobs):
    """
    Cancel concurrently. The sweep runs in the monitor loop, and slskd's cancel blocks
    until the transfer winds down (3-10s per file under load): after an slskd restart
    resurrects a few dozen, one at a time would stall polling for minutes. Same bound
    as the operator Stop's cancel (backlog.STOP_CANCEL_WORKERS). Returns one bool per
    job: whether its cancel went through.
    """
    if len(jobs) <= 1:
        return [_cancel_one(job) for job in jobs]
    with ThreadPoolExecutor(max_workers=min(soularr.STOP_CANCEL_WORKERS, len(jobs)),
                            thread_name_prefix="untracked-cancel") as pool:
        return list(pool.map(_cancel_one, jobs))


def maybe_sweep_untracked_transfers():
    """
    Run a sweep if untracked_sweep_interval has elapsed since the last one (0 = off).

    The sweep reads slskd's list itself rather than reusing the poll's: a poll cycle
    can run for minutes (serial requeues after an slskd restart block in enqueue),
    and a list that old showed a finished transfer as live -- the sweep cancelled
    it with remove=True, and its file was left with no record to dispose of it by
    (seen on the test stack 2026-09-28). One extra read per interval is cheap
    beside the poll's one every POLL_INTERVAL_SECONDS.
    """
    interval = soularr.untracked_sweep_interval or 0
    if interval <= 0:
        return None
    now = time.monotonic()
    last = _last_sweep["at"]
    if last is not None and now - last < interval:
        return None
    _last_sweep["at"] = now
    return sweep_untracked_transfers(now=now)


def prepare_download_folder(file_dir, requested_filenames):
    """
    Clear the local folder a grab from `file_dir` will download into of leftover AUDIO
    no tracked album owns, before the grab is enqueued. Returns False when the folder
    could not be made safe (a live untracked transfer into it would not cancel), so
    the caller moves on to another candidate instead of colliding.

    Leftovers are the grab's collision: slskd writes a file whose name is taken as
    "<name>_<ticks>", and staging then finds the leftover under the tracked name.
    Non-audio files are left alone (beets ignores them). Without a registered
    grab_list, or with an unreadable slskd, nothing is touched and the grab proceeds.

    Where finished albums may live in the download dir (_finished_albums_in_download_dir)
    only `requested_filenames` and their renames are cleared: a leftover of another
    edition then survives, but a finished album that shares the folder name does too.
    """
    if not soularr.remote_segments(file_dir) or not soularr.slskd_download_dir:
        return True
    folder = soularr.local_download_path({"file_dir": file_dir})
    leaf = os.path.basename(folder)
    if not os.path.isdir(folder):
        return True
    # Unreadable slskd: nothing can be told apart, so touch nothing (the enqueue that
    # follows will meet the same slskd and fail on its own). slskd's list AND the
    # folder are read BEFORE what is tracked, for the reason _sweep gives: a transfer
    # listed, or a file on disk, was registered before it was seen, so by the time
    # _owned() reads, its admission is still held or already in grab_list.
    index = soularr.fetch_downloads_index()
    by_name = getattr(index, "by_name", None)
    if by_name is None:
        return True
    try:
        names = os.listdir(folder)
    except OSError:
        return True
    owned = _owned()
    if owned is None:
        return True
    owned_keys, owned_paths = owned
    if _finished_albums_in_download_dir():
        candidates = _requested_leftovers(folder, names, requested_filenames)
    else:
        candidates = [os.path.join(folder, n) for n in names
                      if soularr.beets_import._is_audio(n)]
    leftovers = [p for p in candidates
                 if os.path.isfile(p) and not _is_owned_path(p, owned_paths)]
    # A live untracked transfer into this folder would land in it mid-grab: stop it.
    for (username, remote_filename), records in by_name.items():
        if (username, remote_filename) in owned_keys:
            continue
        local = soularr.local_file_for(remote_filename)
        if not local or _norm(os.path.dirname(local)) != _norm(folder):
            continue
        for record in (r for r in records if _is_live(r)):
            if record.get("state") in soularr.MID_ENQUEUE_STATES:
                logger.info(f"Folder {leaf!r} has an untracked transfer still being "
                            f"enqueued ({remote_filename}); not grabbing into it now.")
                return False
            try:
                soularr.slskd.transfers.cancel_download(
                    username=username, id=record.get("id"), remove=True)
                logger.info(f"Cancelled untracked transfer {remote_filename} from "
                            f"{username} before grabbing into {leaf!r}.")
            except Exception:
                logger.warning(f"Could not cancel untracked transfer {remote_filename} from "
                               f"{username}; not grabbing into {leaf!r} now.", exc_info=True)
                return False
    if leftovers:
        dispose_residue(leftovers, f"leftovers in {leaf!r} before a new grab")
        left = [p for p in leftovers if os.path.exists(p)]
        if left and (soularr.residue_action == "delete" or soularr.dupe_quarantine_dir):
            # A delete or a quarantine move that failed: the grab would collide with
            # what is still there, so try another candidate.
            return False
        if left:
            # quarantine without a quarantine dir: the files stay, and the grab would
            # collide with them. Say so rather than fail every candidate for ever.
            logger.warning(f"{len(left)} leftover file(s) remain in {leaf!r}; the grab may "
                           f"collide with them (set dupe_quarantine_dir, or residue_action = delete).")
    return True


__all__ = [
    "set_active_grab_list", "reset_untracked_state", "enqueue_in_flight", "admission_hold",
    "hold_until_admitted", "tracked_keys", "dispose_residue", "sweep_untracked_transfers",
    "maybe_sweep_untracked_transfers", "prepare_download_folder",
]
