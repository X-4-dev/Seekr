"""
On-disk persistence: search denylist, rejected users, per-user rejection
timestamps, the peer folder cache, and the grab list.
"""
import os
import json
import logging
import threading
import itertools
from datetime import datetime

import soularr

logger = logging.getLogger("soularr")

# Per-process monotonic counter making each _atomic_write's temp filename unique
# even for concurrent writers in the SAME process. itertools.count().__next__ is
# atomic under the GIL, so no lock is needed.
_tmp_seq = itertools.count()


def _atomic_write(file_path, write_fn):
    """
    Write file_path atomically: write to a sibling temp file, flush + fsync it,
    then os.replace it onto the target. A reader (and the next run) therefore
    always sees either the previous complete file or the new complete file,
    never a half-written one.

    These files are rewritten frequently — the grab list on every monitor poll —
    and the process can be stopped at any moment (scheduler, container restart,
    OOM). A plain open("w") + json.dump truncates the file before rewriting it,
    so an interruption mid-write leaves corrupt JSON; the loaders then silently
    reset that file to empty, losing in-flight download / denylist / rejection
    state. os.replace closes that window.

    The temp file is a sibling of the target (same directory), so the replace
    stays on one filesystem — a cross-device rename is not atomic and would
    raise. It is created with a plain open() that fails fast if the directory is
    unwritable (unlike tempfile.mkstemp, which retries TMP_MAX times on Windows).
    The pid suffix keeps two Soularr instances sharing the same files from
    colliding on the temp name. Phase 4.8: grab_list is now saved concurrently
    from multiple threads (import threads remove their album and re-save on
    completion, alongside the driver's own saves), so the temp name also carries a
    thread id + a per-process monotonic counter — otherwise two concurrent writers
    would share one ``{file}.{pid}.tmp`` path, truncating each other mid-write and
    leaving a corrupt/half-written file or losing a save to a failed os.replace.
    The snapshot is taken under grab_list_lock (save_grab_list_locked), so
    each writer serializes the snapshot itself onto its own temp file.
    """
    tmp_path = f"{file_path}.{os.getpid()}.{threading.get_ident()}.{next(_tmp_seq)}.tmp"
    try:
        # encoding is explicit on both sides of every persisted file (see
        # read_text_file): rejected_users.txt writes Soulseek usernames raw, and
        # the locale that would otherwise decide the format is not set anywhere.
        with open(tmp_path, "w", encoding="utf-8") as f:
            write_fn(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    except BaseException:
        # Don't leave the temp file behind if writing or replacing failed.
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------- #
# Reading a persisted file, with the three failures told apart
#
# Nearly every defect found in this module came from one conflation: an
# `except OSError` (or `except (JSONDecodeError, IOError)`) that returned the same
# empty structure whether the file was missing, unreachable, or garbage. Those are
# three different facts and callers act on them differently, so the classification
# is done ONCE here and each caller applies its own policy to the answer.
#
#   "absent"     - no such file. The empty answer is the TRUE answer.
#   "unreadable" - it exists but an OSError stopped us. The content is UNKNOWN;
#                  the bytes on disk may be perfectly good. Never write over this.
#   "corrupt"    - the bytes were read and are unusable (bad JSON, or not
#                  decodable as UTF-8). The state really is gone.
#   "ok"         - value is the file's content.
#
# Getting this right by hand is easy to get subtly wrong — UnicodeDecodeError is a
# ValueError and NOT an OSError, and os.path.exists() races the open() that
# follows it. Both are handled here so no caller has to remember them.
#
# encoding="utf-8" is explicit rather than inherited. The JSON files are immune
# either way (json.dump defaults to ensure_ascii=True, so they are pure ASCII on
# disk), but rejected_users.txt and failure_list.txt write Soulseek usernames and
# artist/album names raw, and those are routinely non-ASCII. Today the container
# survives that only because its C/POSIX locale makes Python enable UTF-8 mode by
# itself (PEP 540) — nothing in the image or the code asks for it. Setting LANG,
# or an image that ships locales, would silently change the on-disk format.
ABSENT, UNREADABLE, CORRUPT, OK = "absent", "unreadable", "corrupt", "ok"


def read_text_file(file_path):
    """Read a text file. Returns (state, text, error); see the states above."""
    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            return OK, fh.read(), None
    except FileNotFoundError:
        # Also covers losing a race with a delete after an exists() check.
        return ABSENT, None, None
    except UnicodeDecodeError as ex:
        return CORRUPT, None, ex
    except OSError as ex:
        return UNREADABLE, None, ex


def read_json_file(file_path):
    """Read and parse a JSON file. Returns (state, value, error)."""
    state, text, error = read_text_file(file_path)
    if state != OK:
        return state, None, error
    try:
        return OK, json.loads(text), None
    except ValueError as ex:
        return CORRUPT, None, ex


# ---------------------------------------------------------------------------- #
# "Don't overwrite what you failed to load"
#
# The accumulated-state files below (search denylist, download blocklist, peer
# auto-bans, rejection history) all have loaders that return an empty structure
# when they cannot read the file, and savers that later write the current state
# back over it. Chained together, those two reasonable-looking behaviours turn a
# MOMENTARY read error into PERMANENT loss: the load yields {}, the run proceeds
# with no denylist/blocklist/bans, and the first save replaces months of
# accumulated tallies with the empty structure the failed load invented.
#
# The fix rests on a distinction the loaders did not previously draw:
#
#   absent      -> {} is the true answer. Nothing was ever recorded. Save freely.
#   unparseable -> the bytes WERE read and are unusable, so the state really is
#                  gone. {} is as good as it gets, and saving over it is right.
#   unreadable  -> an OSError. The bytes may be perfectly intact; we just could
#                  not reach them (permissions, a dropped mount, EIO). {} is a
#                  guess, and saving over the file destroys the real thing.
#
# Only the third case is guarded. The path is remembered and every save to it is
# refused until some later load succeeds — which happens on its own for the bans
# (refresh_ignored_users re-loads them each cycle) and otherwise on the next
# restart, so the guard lifts itself once the underlying problem is fixed.
#
# Deliberately NOT applied to the folder cache: it is a cache, every entry is
# re-fetchable, and refusing to save it would stop a long-lived daemon persisting
# the listings it works for. Nor to the grab list, which raises instead — it is
# correctness-critical, not accumulated statistics. See load_grab_list.
#
# Written by loaders (startup and the ban refresh) and read by savers on worker
# threads, so it is lock-guarded like every other shared mutable here.
_unread_paths = set()
_unread_paths_lock = threading.Lock()


def _mark_unread(file_path, what):
    """Remember that `file_path` could not be READ, and refuse saves to it."""
    with _unread_paths_lock:
        _unread_paths.add(file_path)
    logger.error(
        f"Could not read the {what} at {file_path}. Continuing with an empty one, "
        f"but REFUSING to save over the file — it may still hold the real state. "
        f"Fix the permissions/mount; the next successful load lifts this."
    )


def _clear_unread(file_path):
    """A load succeeded (or the file is legitimately absent): allow saves again."""
    with _unread_paths_lock:
        _unread_paths.discard(file_path)


def _save_refused(file_path, what):
    """True when writing `file_path` would overwrite state we failed to read."""
    with _unread_paths_lock:
        refused = file_path in _unread_paths
    if refused:
        logger.warning(
            f"Not saving the {what}: {file_path} could not be read, so writing now "
            f"would replace whatever it holds with state built from an empty one."
        )
    return refused


DENYLIST_TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def prune_expired_denylist(denylist, decay_hours):
    """
    Returns only the denylist entries whose most recent failure (last_attempt)
    falls within the decay window (now - decay_hours). decay_hours <= 0 disables
    decay and keeps every entry.

    This lets an album that was denylisted long ago become eligible for searching
    again after a quiet period, instead of being blocked forever until a
    successful grab clears it — a denylisted album is never searched, so without
    decay it could never earn that clearing success. An entry with a missing or
    malformed last_attempt is kept (we can't prove it's stale).
    """
    if not denylist:
        return {}
    if decay_hours is None or decay_hours <= 0:
        return denylist
    cutoff = datetime.now().timestamp() - (decay_hours * 3600)
    kept = {}
    expired = 0
    for album_key, entry in denylist.items():
        last_attempt = entry.get("last_attempt") if isinstance(entry, dict) else None
        try:
            when = datetime.strptime(last_attempt, DENYLIST_TS_FORMAT).timestamp()
        except (ValueError, TypeError):
            # Unparseable/absent timestamp: keep it rather than guess it's stale.
            kept[album_key] = entry
            continue
        if when >= cutoff:
            kept[album_key] = entry
        else:
            expired += 1
    if expired:
        logger.info(f"Search denylist: aged out {expired} album(s) not retried within {decay_hours}h")
    return kept


def _load_guarded_json(file_path, what):
    """
    Read one of the accumulated-state JSON files under the don't-overwrite guard.

    Returns the parsed object, or None when there is nothing usable — the caller
    then starts from its own empty structure. Applying the guard here is what
    keeps all four files treating "unreadable" identically; getting one of them
    wrong is invisible until the day it quietly erases that file.
    """
    state, value, error = read_json_file(file_path)
    if state == UNREADABLE:
        _mark_unread(file_path, what)
        logger.warning(f"Error loading {what}: {error}. Starting empty.")
        return None
    # Absent, corrupt and ok all mean the file may be written: nothing was ever
    # recorded, or what was recorded is unrecoverable anyway.
    _clear_unread(file_path)
    if state == CORRUPT:
        logger.warning(f"Could not parse the {what} at {file_path}: {error}. Starting empty.")
        return None
    return None if state == ABSENT else value


def load_parked_imports(file_path):
    """Albums parked after repeatedly failing to import.

    A SEPARATE store from grab_list.json, not a state within it, and the
    separation is load-bearing. grab_list is the live in-flight working set: the
    monitor polls every entry it does not recognise as "importing"
    (monitor._poll_cycle), so a parked album left in there would be re-polled,
    re-classified as complete and re-imported on EVERY poll -- the same unbounded
    retry the ceiling exists to stop, only faster.

    Unlike grab_list, an unreadable file here is NOT fatal. Nothing in flight
    depends on it: losing it returns the albums to ordinary retrying, which is
    exactly the behaviour that predates parking. It goes through the same
    don't-overwrite-what-you-could-not-read guard as the other accumulated-state
    files.
    """
    # Unconfigured is a legitimate caller state, not an error: report_parked_imports
    # runs on every recovery pass, including run-once invocations and embedded uses
    # that never resolved a var_dir. Nothing can be parked without a path to park
    # into, so the honest answer is "none".
    if not file_path:
        return {}
    parked = _load_guarded_json(file_path, "parked imports")
    if not isinstance(parked, dict):
        return {}
    try:
        # JSON keys are strings; album ids are ints everywhere else, exactly as
        # load_grab_list coerces them.
        return {int(k): v for k, v in parked.items() if isinstance(v, dict)}
    except (TypeError, ValueError) as ex:
        logger.warning(
            f"The parked-import store at {file_path} has a non-numeric album id "
            f"({ex}). Starting empty; those albums return to ordinary retrying."
        )
        return {}


def save_parked_imports(file_path, parked):
    """Returns True only if the store now holds `parked`.

    The caller REMOVES a parked album from the live journal, so a silent failure
    here would drop the album out of both stores — losing the very thing parking
    exists to preserve. Every failure path therefore returns False, and the
    album stays journaled and retrying instead.
    """
    if not file_path:
        logger.error(
            "No parked-import store is configured, so %d album(s) cannot be "
            "parked. They stay in the journal and keep retrying.",
            len(parked or {}),
        )
        return False
    if _save_refused(file_path, "parked imports"):
        return False
    try:
        _atomic_write(file_path, lambda file: json.dump(parked, file, indent=2))
    except OSError as ex:
        logger.error(f"Error saving parked imports: {ex}")
        return False
    return True


def load_search_denylist(file_path, decay_hours=0):
    denylist = _load_guarded_json(file_path, "search denylist")
    if denylist is None:
        return {}
    return soularr.prune_expired_denylist(denylist, decay_hours)


def save_search_denylist(file_path, denylist):
    if _save_refused(file_path, "search denylist"):
        return
    try:
        _atomic_write(file_path, lambda file: json.dump(denylist, file, indent=2))
    except OSError as ex:
        logger.error(f"Error saving search denylist: {ex}")


def is_search_denylisted(denylist, album_id, max_failures):
    album_key = str(album_id)
    if album_key in denylist:
        return denylist[album_key]["failures"] >= max_failures
    return False


def update_search_denylist(denylist, album_id, success):
    album_key = str(album_id)
    current_datetime = datetime.now()
    current_datetime_str = current_datetime.strftime(DENYLIST_TS_FORMAT)
    if success:
        if album_key in denylist:
            logger.info("Removing album from denylist: %s",
                        soularr.album_label(album_key))
            del denylist[album_key]
    else:
        if album_key in denylist:
            denylist[album_key]["failures"] += 1
            denylist[album_key]["last_attempt"] = current_datetime_str
            logger.info(
                f"Incremented denylist failures for album "
                f"{soularr.album_label(album_key)} (now "
                f"{denylist[album_key]['failures']})")
        else:
            logger.info(f"Adding album to denylist: {soularr.album_label(album_key)}")
            denylist[album_key] = {
                "failures": 1,
                "last_attempt": current_datetime_str,
                "album_id": album_id,
            }


DOWNLOAD_BLOCK_TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def _download_block_key(album_id, username):
    # album_id is always an int (no '|'), so the key is unique per (album, user)
    # pair. We never split it back apart — album_id and username are also stored
    # in the value — so a '|' inside a username is harmless.
    return f"{album_id}|{username}"


def prune_expired_download_blocks(blocklist, decay_hours):
    """
    Returns only the album+peer blocks whose blocked_at falls within the decay
    window (now - decay_hours). decay_hours <= 0 disables decay and keeps every
    block. An entry with a missing or unparseable blocked_at is kept.

    A block records that downloading a specific album from a specific peer failed,
    so that peer is skipped for that album on subsequent runs — without giving up
    on the album itself (other peers are still tried, and the album stays wanted).
    Decay lets a peer that had a transient problem become eligible for that album
    again later. Mirrors prune_expired_denylist.
    """
    if not blocklist:
        return {}
    if decay_hours is None or decay_hours <= 0:
        return blocklist
    cutoff = datetime.now().timestamp() - (decay_hours * 3600)
    kept = {}
    expired = 0
    for key, entry in blocklist.items():
        blocked_at = entry.get("blocked_at") if isinstance(entry, dict) else None
        try:
            when = datetime.strptime(blocked_at, DOWNLOAD_BLOCK_TS_FORMAT).timestamp()
        except (ValueError, TypeError):
            # Unparseable/absent timestamp: keep it rather than guess it's stale.
            kept[key] = entry
            continue
        if when >= cutoff:
            kept[key] = entry
        else:
            expired += 1
    if expired:
        logger.info(f"Download blocklist: aged out {expired} album+peer block(s) past the decay window")
    return kept


def load_download_blocklist(file_path, decay_hours=0):
    blocklist = _load_guarded_json(file_path, "download blocklist")
    if blocklist is None:
        return {}
    return soularr.prune_expired_download_blocks(blocklist, decay_hours)


def save_download_blocklist(file_path, blocklist):
    # Under download_blocklist_lock: json.dump with indent=2 uses json's
    # pure-Python encoder, which yields the GIL while iterating, so a concurrent
    # block_album_user insert raised "dictionary changed size during iteration"
    # here. That is not an OSError, so it escaped the handler below — and where it
    # was caught, the save was silently dropped and the on-disk blocklist fell
    # behind memory.
    if _save_refused(file_path, "download blocklist"):
        return
    try:
        with soularr.download_blocklist_lock:
            _atomic_write(file_path, lambda file: json.dump(blocklist, file, indent=2))
    except OSError as ex:
        logger.error(f"Error saving download blocklist: {ex}")


def is_album_user_blocked(blocklist, album_id, username, threshold=1):
    """
    True when album_id from username has accumulated at least `threshold` failed
    transfers within the decay window — i.e. the peer should be skipped for this
    album. A peer below the threshold has failed before but is still retried, so a
    single transient failure (a brief peer/slskd blip) no longer locks it out for
    the whole decay window.

    Entries written before per-peer counting existed have no "failures" key; they
    are treated as a single failure, so on upgrade an old block stops blocking once
    threshold > 1 (it gets a fresh chance) and keeps blocking under threshold 1.
    """
    entry = blocklist.get(_download_block_key(album_id, username))
    if not isinstance(entry, dict):
        return False
    return entry.get("failures", 1) >= threshold


def count_blocked_peers(blocklist, album_id, threshold=1):
    """
    Number of distinct peers currently blocked for album_id — counting only peers
    that have reached `threshold` failures (i.e. are genuinely skipped during
    search), not peers that have merely failed once and are still being retried.
    Because expired blocks are pruned on load, this is the count of distinct
    blocked peers within the decay window — the signal the album-level download
    give-up threshold (max_download_failures) checks.
    """
    # Under the lock: this iterates the dict an import thread may be inserting
    # into, which raises "dictionary changed size during iteration" — and unlike
    # the save path there is no except here to swallow it, so it would surface as
    # a hard failure in whichever caller happened to be counting.
    with soularr.download_blocklist_lock:
        return sum(
            1 for entry in blocklist.values()
            if isinstance(entry, dict)
            and entry.get("album_id") == album_id
            and entry.get("failures", 1) >= threshold
        )


def block_album_user(blocklist, album_id, username, threshold=1, failures=1):
    """
    Records a failed transfer of album_id from username, incrementing that
    album+peer pair's failure counter and (re)starting the decay window. The peer
    is only skipped for the album once the counter reaches max_peer_download_failures
    (see is_album_user_blocked) — one failed transfer is no longer enough, so a
    transient blip doesn't lock out an otherwise-good peer. `threshold` is used only
    for the log message. Mutates blocklist.

    `failures` is how many failures this one event counts for, and exists for
    conditions that are DETERMINISTIC rather than transient — a peer whose folder
    is short of the release tracklist will be short again on every retry, so
    callers pass the threshold to exclude it from the album immediately instead of
    re-downloading the same short folder until the counter creeps up.
    """
    key = _download_block_key(album_id, username)
    now = datetime.now().strftime(DOWNLOAD_BLOCK_TS_FORMAT)
    # Tolerate an unset/garbage caller value (e.g. an unconfigured threshold passed
    # straight through) rather than letting it corrupt the counter.
    failures = failures if isinstance(failures, int) and failures > 1 else 1
    # The read-modify-write below is why this needs the lock: the monitor thread
    # and an import thread can both be recording a failure for the same album+peer,
    # and interleaving them loses one of the increments — so a peer that has
    # actually failed enough times to be blocked keeps being handed the album.
    with soularr.download_blocklist_lock:
        if key in blocklist:
            failures = blocklist[key].get("failures", 1) + failures
            blocklist[key]["failures"] = failures
            blocklist[key]["blocked_at"] = now
        else:
            blocklist[key] = {
                "album_id": album_id, "username": username,
                "failures": failures, "blocked_at": now,
            }
    if failures >= threshold:
        logger.info(
            f"Blocking downloads of album {soularr.album_label(album_id)} from peer "
            f"{username} (transfer failed, {failures}/{threshold})"
        )
    else:
        logger.info(
            f"Recorded download failure {failures}/{threshold} for album "
            f"{soularr.album_label(album_id)} from peer {username} (still eligible "
            f"for retry)"
        )


REJECTED_USER_TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def prune_expired_bans(bans, decay_hours, label="Rejected users"):
    """
    Returns only the auto-bans whose banned_at falls within the decay window
    (now - decay_hours). decay_hours <= 0 disables decay and keeps every ban
    (the original permanent behaviour). An entry with an unparseable timestamp
    is kept.

    An auto-ban is the harshest action Soularr takes against a peer — it is
    global (that peer is skipped for EVERY album), unlike the per album+peer
    download blocklist. Decaying it means a peer that had a bad spell (a full
    upload queue, a period offline) eventually gets another chance instead of
    being written off for good. Mirrors prune_expired_download_blocks.
    """
    if not bans:
        return {}
    if decay_hours is None or decay_hours <= 0:
        return bans
    cutoff = datetime.now().timestamp() - (decay_hours * 3600)
    kept = {}
    expired = []
    for username, banned_at in bans.items():
        try:
            when = datetime.strptime(banned_at, REJECTED_USER_TS_FORMAT).timestamp()
        except (ValueError, TypeError):
            # Unparseable/absent timestamp: keep it rather than guess it's stale.
            kept[username] = banned_at
            continue
        if when >= cutoff:
            kept[username] = banned_at
        else:
            expired.append(username)
    if expired:
        logger.info(
            f"{label}: {len(expired)} auto-ban(s) aged out past {decay_hours}h "
            f"— eligible for downloads again: {', '.join(sorted(expired))}"
        )
    return kept


def _load_ban_file(file_path, decay_hours, what, label):
    """
    Load auto-banned peers as {username: banned_at}, dropping bans that have
    decayed past decay_hours.

    The on-disk format is one ``username<TAB>banned_at`` line per ban, so the file
    stays hand-editable: deleting a line releases that peer immediately, which is
    the documented way to undo a ban early.

    Migration: a legacy bare-username line (written before bans carried a
    timestamp, when they were permanent) has no start time. It is stamped with the
    current time and the file rewritten ONCE, so the ban decays from the upgrade
    rather than lasting forever. The rewrite is what makes the stamp stick — a
    failed write is harmless but leaves the entry to be re-stamped next load, i.e.
    it falls back to the old never-decaying behaviour rather than losing the ban.
    """
    # Bans ratchet up over weeks and this file is the only record of them, so an
    # empty read must never be written back. Line-based rather than JSON, so
    # "corrupt" here can only mean undecodable bytes — a malformed line is simply
    # skipped below. Cleared before the legacy migration, which saves through the
    # guard.
    state, text, error = read_text_file(file_path)
    if state == UNREADABLE:
        _mark_unread(file_path, what)
        logger.warning(f"Error loading the {what}: {error}")
        return {}
    _clear_unread(file_path)
    if state != OK:
        if state == CORRUPT:
            logger.warning(f"Could not decode the {what} at {file_path}: {error}.")
        return {}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    bans = {}
    legacy = []
    now = datetime.now().strftime(REJECTED_USER_TS_FORMAT)
    for line in lines:
        username, _, banned_at = line.partition("\t")
        username = username.strip()
        if not username:
            continue
        banned_at = banned_at.strip()
        if not banned_at:
            banned_at = now
            legacy.append(username)
        bans[username] = banned_at
    if legacy:
        logger.info(
            f"{label}: {len(legacy)} legacy permanent ban(s) stamped with the "
            f"current time and will now decay like any other auto-ban "
            f"({', '.join(sorted(legacy))}). Delete a line from {file_path} to "
            f"release a peer sooner."
        )
        _save_ban_file(file_path, bans, what)
    return soularr.prune_expired_bans(bans, decay_hours, label=label)


def _save_ban_file(file_path, bans, what):
    """
    Persist auto-banned peers as ``username<TAB>banned_at`` lines.

    Accepts the {username: banned_at} mapping load_rejected_users returns. A bare
    iterable of usernames is also accepted and stamped with the current time, so a
    caller that only knows *who* to ban doesn't have to build timestamps.
    """
    if _save_refused(file_path, what):
        return
    if not isinstance(bans, dict):
        now = datetime.now().strftime(REJECTED_USER_TS_FORMAT)
        bans = {username: now for username in bans}

    def _write(f):
        for username, banned_at in bans.items():
            f.write(f"{username}\t{banned_at}\n")
    try:
        _atomic_write(file_path, _write)
    except OSError as ex:
        logger.error(f"Error saving the {what}: {ex}")


def load_rejected_users(file_path, decay_hours=0):
    """Auto-banned peers (rejections) as {username: banned_at}; see _load_ban_file."""
    return _load_ban_file(file_path, decay_hours, "rejected users list", "Rejected users")


def load_corrupt_users(file_path, decay_hours=0):
    """Peers banned for serving corrupt files, as {username: banned_at}. Same
    format and guard as rejected_users.txt; decays per corruption_ban_decay_hours."""
    return _load_ban_file(file_path, decay_hours, "corrupt users list", "Corrupt users")


def save_rejected_users(file_path, bans):
    """Persist auto-banned peers (rejections); see _save_ban_file."""
    _save_ban_file(file_path, bans, "rejected users list")


def save_corrupt_users(file_path, bans):
    """Persist peers banned for serving corrupt files; see _save_ban_file."""
    _save_ban_file(file_path, bans, "corrupt users list")


REJECTION_TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def prune_old_rejections(timestamps, decay_hours):
    """
    Returns only the rejection timestamps that fall within the decay window
    (now - decay_hours). decay_hours <= 0 disables decay and keeps everything.
    Malformed timestamps are dropped.
    """
    if not timestamps:
        return []
    if decay_hours is None or decay_hours <= 0:
        # Decay disabled: keep every well-formed timestamp.
        kept = []
        for ts in timestamps:
            if isinstance(ts, str):
                kept.append(ts)
        return kept
    cutoff = datetime.now().timestamp() - (decay_hours * 3600)
    kept = []
    for ts in timestamps:
        try:
            when = datetime.strptime(ts, REJECTION_TS_FORMAT).timestamp()
        except (ValueError, TypeError):
            continue
        if when >= cutoff:
            kept.append(ts)
    return kept


def _load_strike_file(file_path, decay_hours, what, label):
    """
    Loads the persisted per-user strike (rejection / corruption) timestamps so a user's tally
    accumulates across runs rather than resetting each invocation, while old
    rejections outside the decay window age out. Returns {} on a missing/corrupt
    file. Each value is a list of ISO timestamps; an int value from the older
    countonly format is accepted and treated as that many rejections "now".
    """
    data = _load_guarded_json(file_path, what)
    if data is None:
        return {}
    if not isinstance(data, dict):
        logger.warning(f"The {what} had unexpected shape; starting empty.")
        return {}
    rejections = {}
    expired = 0
    for user, value in data.items():
        # Backward compatibility with the earlier count-only format.
        if isinstance(value, int):
            now = datetime.now().strftime(REJECTION_TS_FORMAT)
            value = [now] * value
        if not isinstance(value, list):
            logger.warning(f"Ignoring malformed {what} entry for user {user!r}: {value!r}")
            continue
        kept = soularr.prune_old_rejections(value, decay_hours)
        if kept:
            rejections[user] = kept
        elif value:
            expired += 1
    if expired:
        logger.info(f"{label}: aged out all entries for {expired} user(s) outside the decay window")
    return rejections


def _save_strike_file(file_path, data, what):
    if _save_refused(file_path, what):
        return
    try:
        _atomic_write(file_path, lambda f: json.dump(data, f, indent=2))
    except OSError as ex:
        logger.error(f"Error saving the {what}: {ex}")


def load_rejections(file_path, decay_hours):
    """Per-user rejection timestamps backing max_user_rejections."""
    return _load_strike_file(file_path, decay_hours, "rejection history", "Rejections")


def save_rejections(file_path, rejections):
    _save_strike_file(file_path, rejections, "rejection history")


def load_corruptions(file_path, decay_hours):
    """Per-user corrupt-file strike timestamps backing max_user_corruptions."""
    return _load_strike_file(file_path, decay_hours, "corruption history", "Corruptions")


def save_corruptions(file_path, corruptions):
    _save_strike_file(file_path, corruptions, "corruption history")


def record_corrupt_peers(usernames, album_label=""):
    """
    Charge each peer that served a corrupt file one strike on the global corrupt
    tally, and ban (ignored_users + corrupt_users.txt, decaying after
    corruption_ban_decay_hours) any peer that reaches max_user_corruptions
    strikes inside corruption_decay_hours. The same sequence as handle_rejected's
    rejection tally (spec D4): one bad file is not proof of a bad peer; a peer
    serving corrupt files across several albums is.

    One strike per peer per call: the caller passes the peers of ONE album, so
    two corrupt files from one peer in one album are one strike.

    Runs on import threads, several at once, so the read-modify-save is under
    user_corruptions_lock. The save is inside the lock too: json.dump with
    indent=2 iterates in pure Python and would otherwise race a mutation.
    """
    peers = sorted({u for u in usernames if u})
    if not peers:
        return
    where = f" ({album_label})" if album_label else ""
    with soularr.user_corruptions_lock:
        to_ban = []
        for username in peers:
            recent = soularr.prune_old_rejections(
                soularr.user_corruptions.get(username, []), soularr.corruption_decay_hours)
            recent.append(datetime.now().strftime(REJECTION_TS_FORMAT))
            soularr.user_corruptions[username] = recent
            logger.info(
                f"User {username} served a corrupt file{where} "
                f"({len(recent)}/{soularr.max_user_corruptions})")
            if (len(recent) >= soularr.max_user_corruptions
                    and username not in soularr.ignored_users):
                to_ban.append(username)
        soularr.save_corruptions(soularr.corruptions_path, soularr.user_corruptions)
        if not to_ban:
            return
        # Reload first so a ban recorded elsewhere -- and any that has since
        # decayed -- is reconciled, not clobbered (as handle_rejected does).
        bans = soularr.load_corrupt_users(
            soularr.corrupt_users_path, soularr.corruption_ban_decay_hours)
        now = datetime.now().strftime(REJECTED_USER_TS_FORMAT)
        decay = soularr.corruption_ban_decay_hours
        for username in to_ban:
            soularr.ignored_users.append(username)
            bans[username] = now
            logger.warning(
                f"User {username} has been auto-added to ignored_users after "
                f"{soularr.max_user_corruptions} corrupt download(s); "
                + (f"the ban lifts after {decay}h" if decay and decay > 0
                   else "the ban is permanent (corruption_ban_decay_hours = 0)"))
        soularr.save_corrupt_users(soularr.corrupt_users_path, bans)


def load_chat_captcha_state(file_path):
    """
    Load the record of captcha challenges we have already answered, as
    {"answered": {username: {"word": ..., "at": epoch, "message_id": ...}}}.

    This file is load-bearing, not a convenience. slskd replays unacknowledged
    private messages from its own database after a restart (they come back with
    wasReplayed=true), so without this record the responder would re-answer
    every historical prompt every time slskd restarts.
    """
    data = _load_guarded_json(file_path, "chat captcha state")
    if not isinstance(data, dict):
        return {"answered": {}}
    answered = data.get("answered")
    if not isinstance(answered, dict):
        return {"answered": {}}
    return {"answered": answered}


def save_chat_captcha_state(file_path, state):
    if _save_refused(file_path, "chat captcha state"):
        return
    try:
        _atomic_write(file_path, lambda f: json.dump(state, f, indent=2))
    except OSError as ex:
        logger.error(f"Error saving chat captcha state: {ex}")


def cap_folder_cache(cache, max_folders):
    """
    Evicts the oldest folder entries (by cached_at) until the cache holds at
    most max_folders entries across all users. Bounds the cache's memory and
    on-disk size regardless of TTL or how many albums are processed per run.
    0 (or less) = unlimited. Mutates and returns the cache.
    """
    if max_folders <= 0:
        return cache
    total = sum(len(folders) for folders in cache.values())
    if total <= max_folders:
        return cache
    all_entries = [
        (data.get("cached_at", 0), username, folder)
        for username, folders in cache.items()
        for folder, data in folders.items()
    ]
    all_entries.sort()
    for _, username, folder in all_entries[: total - max_folders]:
        del cache[username][folder]
        if not cache[username]:
            del cache[username]
    logger.info(
        f"Folder cache: evicted {total - max_folders} oldest folder entr(ies) "
        f"to stay under the {max_folders} entry cap"
    )
    return cache


def prune_folder_cache(cache, ttl_hours):
    """
    Return a new folder cache with every entry older than ttl_hours (by cached_at)
    dropped. ttl_hours <= 0 disables pruning and returns the cache unchanged (keep
    forever) — matching the read-time TTL semantics in
    slskd_ops.get_or_fetch_directory. Shared by load_folder_cache and the daemon's
    periodic prune (Phase 4.5) so a long-lived process expires stale peer-directory
    listings mid-run, not only at the next load.

    A user left with no fresh folders is dropped entirely; a user with some stale
    and some fresh folders keeps only the fresh ones.

    DELIBERATE DIVERGENCE: an entry with a missing/None cached_at is treated as
    age-unknown and DROPPED here. This bulk-maintenance sweep treats unknown age as
    stale (preserving the original load-time behaviour where a missing cached_at
    read as 0 = expired), whereas the per-lookup read-time check KEEPS an undated
    cache hit (a single lookup shouldn't force a redundant re-fetch). After Phase
    4.5 every fetched/saved entry carries cached_at, so the undated case is purely
    defensive on both sides.
    """
    if ttl_hours is None or ttl_hours <= 0:
        return cache
    cutoff = datetime.now().timestamp() - (ttl_hours * 3600)
    cleaned = {}
    expired = 0
    for username, folders in cache.items():
        valid_folders = {
            folder: data for folder, data in folders.items()
            if data.get("cached_at", 0) >= cutoff
        }
        if valid_folders:
            cleaned[username] = valid_folders
        else:
            expired += 1
    if expired:
        logger.info(f"Folder cache: expired {expired} user entr(ies) older than {ttl_hours}h")
    return cleaned


def load_folder_cache(file_path, ttl_hours=24, max_folders=5000):
    """
    Loads the persisted folder cache from disk, discarding any entries
    older than ttl_hours to prevent stale peer directory data building up.
    """
    # Deliberately unguarded and never raises: every entry is a peer directory
    # listing that can simply be re-fetched, so an empty cache costs time and
    # nothing else. This is the one persisted file where all three failures really
    # do mean the same thing to the caller.
    state, raw, error = read_json_file(file_path)
    if state != OK:
        if state != ABSENT:
            logger.warning(f"Error loading folder cache: {error}. Starting with empty cache.")
        return {}
    cleaned = soularr.prune_folder_cache(raw, ttl_hours)
    cleaned = soularr.cap_folder_cache(cleaned, max_folders)
    logger.info(f"Loaded folder cache with {len(cleaned)} user entr(ies)")
    return cleaned


def save_folder_cache(file_path, cache, max_folders=5000):
    """
    Saves the folder cache to disk, injecting a cached_at timestamp into each
    entry that doesn't have one yet so TTL can be enforced on the next load.
    Entries loaded from a previous run keep their original timestamp —
    re-stamping them here would reset the TTL on every save, so entries on a
    regularly-scheduled instance would never expire. Returns True on success,
    False otherwise — the periodic maintenance flush uses this to keep the
    cache marked dirty (and retry) after a failed write.

    Serialization is sized for large caches (folder_cache_max_folders can be
    six figures): entries that already carry cached_at — since Phase 4.5,
    every entry fetched or previously saved — are referenced as-is instead of
    copied, and the JSON is written compact (no indent; the file is machine-
    read only). At a 125k-folder cap, indent=2 alone added ~60% file size and
    ~30% dump CPU on top of the per-entry copies.
    """
    try:
        stamped = {}
        now = datetime.now().timestamp()
        for username, folders in cache.items():
            stamped[username] = {}
            for folder, data in folders.items():
                if "cached_at" not in data:
                    # Copy-on-stamp so the caller's (live) entry isn't mutated.
                    data = dict(data)
                    data["cached_at"] = now
                stamped[username][folder] = data
        stamped = soularr.cap_folder_cache(stamped, max_folders)
        _atomic_write(file_path, lambda f: json.dump(stamped, f, separators=(",", ":")))
        logger.info(f"Saved folder cache with {len(stamped)} user entr(ies)")
        return True
    except OSError as ex:
        logger.error(f"Error saving folder cache: {ex}")
        return False


def save_grab_list(file_path, grab_list):
    try:
        _atomic_write(file_path, lambda f: json.dump(grab_list, f, indent=2))
    except OSError as ex:
        logger.error(f"Error saving grab list: {ex}")


def _snapshot_json(value):
    """
    An independent copy of a JSON-shaped structure that another thread may be
    mutating in place, safe without that thread's cooperation.

    Each container is first copied by ONE C-level call -- dict(value) or
    list(value) -- which CPython completes without a thread switch (the journal's
    keys are str/int, so no Python __hash__/__eq__ runs mid-copy). Only that
    private copy is then walked, so no other thread can change a container while
    it is being iterated. Consistency is per container, the same as deepcopy gave
    when it did not raise; the poll's own next save writes the settled state.
    """
    if isinstance(value, dict):
        return {k: _snapshot_json(v) for k, v in dict(value).items()}
    if isinstance(value, list):
        return [_snapshot_json(v) for v in list(value)]
    if isinstance(value, tuple):
        return tuple(_snapshot_json(v) for v in value)
    return value


def save_grab_list_locked(file_path, grab_list, lock=None):
    """
    Thread-safe grab_list save for the windowed/pooled path (Phase 4.4).

    A background admit worker inserting into grab_list mid-``json.dump`` corrupts
    the file (and ``json.dump`` iterating the dict while it grows raises
    "dictionary changed size during iteration"). To serialize safely without
    holding a lock across the disk write, take ``lock`` only long enough to make a
    full copy of grab_list (the values are nested dicts the poll mutates in place,
    so a shallow copy is not enough), then write the snapshot outside the lock.
    The admit insert (enqueue_plan) takes the same lock, so it is excluded for the
    duration of the snapshot and never lands mid-copy.

    lock defaults to soularr.grab_list_lock. In the inline (enqueue_workers == 1)
    path the lock is uncontended, so this behaves exactly like save_grab_list.

    The lock does NOT exclude the poll loop, which edits entries in place without
    it -- so the copy itself must survive an entry changing size underneath it.
    copy.deepcopy did not: it walks each dict in Python, a thread switch can land
    mid-walk, and on 2026-09-24 it raised "dictionary changed size during
    iteration" out of an admit worker's save after the album was already
    enqueued. See _snapshot_json.
    """
    if lock is None:
        lock = soularr.grab_list_lock
    with lock:
        snapshot = _snapshot_json(grab_list)
    # Resolve through the package namespace so tests patching soularr.save_grab_list
    # still intercept the windowed/pooled path's writes.
    soularr.save_grab_list(file_path, snapshot)


def journal_beets_started(grab_list, album_id, file_path=None):
    """
    Record on the LIVE journal entry that a beets import of `album_id` is about to
    run, and write the journal before returning.

    The importer cannot do this itself: every import path hands it a COPY of the
    entry, so its own album_data["beets_import_started"] never reaches disk, and a
    restart that killed beets mid-import found no evidence that beets had ever run.
    The recovery guard in move_files_to_import_folder then read the files beets had
    already moved into the library as lost, and re-downloaded the album.

    The entry is mutated under grab_list_lock, which is what save_grab_list_locked
    snapshots under, so a concurrent snapshot never sees it change size. A missing
    entry (already popped by another path) is left alone rather than re-created.
    """
    if file_path is None:
        file_path = soularr.grab_list_file_path
    with soularr.grab_list_lock:
        entry = grab_list.get(album_id)
        if not isinstance(entry, dict):
            return
        entry["beets_import_started"] = True
    soularr.save_grab_list_locked(file_path, grab_list)


def load_grab_list(file_path):
    """
    Load the persisted in-flight journal (grab_list.json).

    A MISSING file is a genuine empty answer: nothing was in flight. A file that
    exists but cannot be read or parsed is NOT the same answer, and the two must
    not be returned as the same value.

    reconcile_in_flight treats this journal as the source of truth for the
    album <-> file <-> Seekr linkage that slskd does not know, and it
    short-circuits on an empty list (`if not loaded: return {}`) before it ever
    queries slskd. Returning {} for an unreadable journal therefore told every
    caller "nothing was in flight" while slskd was still holding the transfers:
    those downloads ran on unmonitored and unimported, an album interrupted
    mid-import was never re-driven by recover_pending_imports, and the same albums
    were re-searched and re-downloaded on top of the bytes already on disk —
    producing exactly the slskd write-conflict renames that
    `python -m soularr.orphans` exists to clean up.

    So a read/parse failure raises, per the house rule that a failure must be
    distinguishable from a result (see get_records(raise_on_error=True): "its
    default failure mode (return []) is indistinguishable from a genuinely empty
    wanted list"). No new recovery path is invented: all three callers
    (cli.main, run_daemon, _run_continuous) already wrap this in
    try/except -> log -> abort the cycle, which leaves the journal and the live
    transfers untouched for the operator instead of acting on a false clean slate.
    """
    state, raw, error = read_json_file(file_path)
    if state == ABSENT:
        return {}
    if state != OK:
        # Unreadable AND corrupt both raise here — unlike the guarded files above,
        # where corrupt means the state is genuinely gone. A corrupt journal still
        # means slskd may be holding transfers this process is about to forget.
        raise RuntimeError(
            f"Could not read the in-flight grab list at {file_path}: {error}. Refusing "
            f"to continue as if nothing were in flight — slskd may still be holding "
            f"those transfers. Fix the file, or delete it to deliberately start clean."
        ) from error
    if not isinstance(raw, dict):
        raise RuntimeError(
            f"The in-flight grab list at {file_path} holds a "
            f"{type(raw).__name__}, not an object of album ids. Fix the file, or "
            f"delete it to deliberately start clean."
        )
    try:
        # JSON keys are always strings; coerce album IDs back to int to match
        # what the Seekr API and the rest of the code expect.
        loaded = {int(k): v for k, v in raw.items()}
    except (TypeError, ValueError) as ex:
        # One unparseable key used to discard every OTHER in-flight album with it.
        raise RuntimeError(
            f"The in-flight grab list at {file_path} has a non-numeric album id: "
            f"{ex}. Fix the file, or delete it to deliberately start clean."
        ) from ex
    # On a restart this journal is the ONLY place the names of the in-flight
    # albums exist yet -- the wanted list has not been fetched -- and the import
    # and removal log lines for exactly those albums are written before it is.
    soularr.remember_grab_list(loaded)
    return loaded
