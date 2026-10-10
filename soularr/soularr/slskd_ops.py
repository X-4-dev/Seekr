"""
Direct SLSKD interactions: cancelling/deleting downloads, fetching and caching
peer directory listings, matching against them, and enqueueing/polling downloads.
"""
import os
import re
import time
import threading
import logging
import contextlib
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import requests

import soularr

logger = logging.getLogger("soularr")

# Consecutive slskd_do_enqueue polls that may pass WITHOUT a newly registered file
# before the grab is abandoned. Counted in polls rather than wall time so the budget
# tracks observations of slskd, and reset by progress (a new high-water mark of
# registered files) — this bounds a stalled registration, not a large or slow one.
# At the 2s poll interval below, ~30s.
ENQUEUE_STALL_POLLS = 15

# How long a transfer slskd ended by SHUTTING DOWN is held as unreadable before
# it is handled as a failure. slskd ends its transfers on the way down and
# re-enqueues each under a new id once it is back -- measured ~20-25s after it
# answers -- so for a while the old record reads ended and there is no copy to
# adopt. Measured shutdown markers: "Completed, Errored" with exception
# "Application shut down", and "Completed, Cancelled" (whose "A task was
# canceled." is ALSO what a manual cancel says -- so a manual cancel waits this
# long before it is handled, which is the whole cost).
REENQUEUE_GRACE_SECONDS = 90
SHUTDOWN_EXCEPTION = "Application shut down"


def _ended_by_shutdown(record):
    """True when `record` may have been ended by slskd restarting (see above)."""
    return (record.get("state") == "Completed, Cancelled"
            or SHUTDOWN_EXCEPTION in (record.get("exception") or ""))


def remote_segments(remote):
    """
    A remote Soulseek path's segments. The one place the local-path rule splits a
    remote path: peers' clients write either separator, and slskd splits on both and
    drops empty segments (FileSafety.GetDirectoryNameSafely), so this does too.
    """
    return [p for p in str(remote or "").replace("/", "\\").split("\\") if p]


def local_download_path(file):
    """The local directory slskd downloads `file` into (its remote folder basename)."""
    segments = remote_segments(file["file_dir"])
    return os.path.join(soularr.slskd_download_dir, segments[-1] if segments else "")


def local_file_for(remote_filename):
    """Where slskd writes a download: <download dir>/<remote folder leaf>/<basename>,
    or None for a path with no folder, or with no download dir configured."""
    segments = remote_segments(remote_filename)
    if len(segments) < 2 or not soularr.slskd_download_dir:
        return None
    return os.path.join(soularr.slskd_download_dir, segments[-2], segments[-1])


def remove_local_file_and_orphans(folder, local_name):
    """
    Delete `folder/local_name` and every slskd write-conflict rename of it.

    Deliberately narrow: only this one file's exact name and the
    "<stem>_<ticks><ext>" variants of that same stem. Two different albums whose
    remote folders share a basename map to the same local path, so anything broader
    (an rmtree, a glob on the folder) could wipe a co-located album's files.

    slskd renames rather than overwrites, so leaving these behind both poisons the
    folder for a re-download and, once they reach a staging folder, parks the album.
    Best-effort: returns the number of files removed and never raises.
    """
    removed = 0
    local_file = os.path.join(folder, local_name)
    if os.path.exists(local_file):
        try:
            os.remove(local_file)
            removed += 1
        except Exception:
            logger.warning(f"Failed to delete file {local_file}", exc_info=True)
    for orphan in soularr.find_renamed_orphans(folder, local_name):
        try:
            os.remove(orphan)
            removed += 1
            logger.info(f"Removed slskd-renamed orphan {orphan}")
        except Exception:
            logger.warning(f"Failed to delete orphan {orphan}", exc_info=True)
    return removed


# Transfer states in which slskd's EnqueueAsync task for that file is still
# running. Cancelling in this window is what strands a transfer: slskd's Soulseek
# client keeps it, slskd's own store never records it, and every later enqueue of
# that file is refused with "tracked by the Soulseek client but not slskd" -- with
# no id and no presence in get_downloads(), so Soularr can neither see nor cancel
# it. It survives until slskd restarts.
#
# Measured on Downloader1 (2026-09-20, 2970 transitions): at the mass cancel
# exactly one file was 'Queued, Locally' and it is the only one that ghosted, the
# other 51 live files were 'Queued, Remotely' and cancelled cleanly; and across
# 189 files the enqueue task never completed before the transfer had left
# 'Requested' -- 189 of 189. So this pair is exactly "enqueue still in flight".
MID_ENQUEUE_STATES = frozenset(("Queued, Locally", "Requested"))

# Seconds between polls while waiting for a transfer to leave those states.
CANCEL_SETTLE_POLL = 1


def wait_out_mid_enqueue(files, grace=None):
    """
    Block until no file in `files` is still being enqueued by slskd, or until
    cancel_settle_grace elapses.

    Called before every cancel. Normal transfers leave the mid-enqueue window in
    under two seconds, so in the common case this costs one slskd read and
    returns; the wait only bites on a transfer slskd is genuinely slow to place,
    which is precisely the one a cancel would strand.

    PAST THE GRACE WE CANCEL ANYWAY and accept the ghost. Leaving a live transfer
    uncancelled would mean an untracked download filling a folder no album owns --
    exactly what _abandon() exists to prevent, and a worse failure than a ghost
    now that a ghost no longer costs the album (_charge_unaccepted_peer).

    Best-effort: an unreadable slskd returns immediately rather than holding the
    caller, because this sits on the shutdown and operator-stop paths.
    """
    grace = soularr.cancel_settle_grace if grace is None else grace
    if not grace or not files:
        return
    wanted = {}
    for file in files:
        username, filename = file.get("username"), file.get("filename")
        if username and filename:
            wanted.setdefault(username, set()).add(filename)
    if not wanted:
        return
    deadline = time.monotonic() + grace
    waited_for = None
    while True:
        pending = []
        expired = False
        for username, filenames in wanted.items():
            # Checked per PEER, not merely per sweep. An operator stop makes one
            # cancel_and_delete call across every album at once (backlog's
            # release path), so `wanted` can hold a couple of dozen peers; a
            # deadline tested only after the whole sweep would let the grace
            # overrun by however long those reads take, on the one path where
            # someone is waiting at a terminal.
            if time.monotonic() >= deadline:
                expired = True
                break
            try:
                download_list = soularr.slskd.transfers.get_downloads(username=username)
            except Exception:
                logger.debug(
                    f"Could not read {username}'s downloads while waiting for enqueues "
                    f"to settle; cancelling without the wait", exc_info=True)
                return
            for directory in download_list.get("directories", []):
                for slskd_file in directory.get("files", []):
                    if (slskd_file.get("filename") in filenames
                            and slskd_file.get("state") in MID_ENQUEUE_STATES):
                        pending.append(slskd_file.get("filename"))
        if not pending and not expired:
            if waited_for is not None:
                logger.debug(
                    f"Waited for {waited_for} transfer(s) to finish enqueueing before "
                    f"cancelling")
            return
        if expired or time.monotonic() >= deadline:
            # The one line that says a ghost is about to be created, and for which
            # files. Warning, not debug: this is a real (if now survivable) cost,
            # and slskd must be restarted to clear what it leaves behind.
            #
            # "at least", because running out of time part-way through the peer
            # sweep leaves the rest unread -- the count is what was seen, not what
            # is out there. Claiming a total we never measured would be worse than
            # the vaguer phrasing.
            named = sorted(p.split(chr(92))[-1] for p in pending)[:5]
            logger.warning(
                f"At least {len(pending)} transfer(s) were still being enqueued by slskd "
                f"after {grace}s{' (' + ', '.join(named) + ')' if named else ''}; "
                f"cancelling anyway. slskd may keep them in its Soulseek client but not "
                f"its own store, which blocks re-enqueueing them until slskd restarts."
            )
            return
        waited_for = len(pending)
        time.sleep(CANCEL_SETTLE_POLL)


def _transfer_is_finished(file, exc):
    """
    After a cancel that RAISED: is this transfer definitely not being written any
    more? Only a definite answer counts as True.

    A 404 means slskd no longer holds the transfer at all, so nothing can be
    writing the file. Otherwise re-read the record: any Completed state is ended.
    A read that itself fails leaves us unable to tell, and "unable to tell" must
    not be treated as finished -- deleting a file slskd is still writing is the
    whole bug (H3).
    """
    if _download_is_missing(file, exc):
        return True
    try:
        record = soularr.slskd.transfers.get_download(file["username"], file["id"])
    except Exception as read_exc:
        # A 404 here is an ANSWER, not a failure: slskd no longer holds the
        # transfer. It arrives as an exception because slskd answers a missing
        # transfer with an empty body and slskd_api installs a session-wide
        # raise_for_status hook (measured live 2026-09-20). _download_is_missing's
        # own slow probe goes through that same hooked session, so it can never
        # observe the 404 either -- only its fast path, reading the status off the
        # cancel's own exception, sees one. This must not depend on which fired.
        response = getattr(read_exc, "response", None)
        if getattr(response, "status_code", None) == 404:
            return True
        logger.debug(
            f"Could not re-read {file['filename']} after a failed cancel; "
            f"treating it as still live", exc_info=True)
        return False
    state = (record or {}).get("state") or ""
    return state.startswith("Completed")


def _cancel_one(file):
    """
    Cancel one transfer. Returns True only when it is CONFIRMED no longer live --
    either the cancel succeeded, or it failed and the transfer turns out to be
    gone or ended anyway. False means slskd may still be writing the file, and
    the caller must leave the bytes alone.

    This return value is the whole H3 fix. Previously every exception was
    swallowed here and the caller deleted the local file regardless; with slskd
    still transferring, it then re-creates that file under its CLEAN name with
    nothing tracking it, which is copy A of the double-download shape. Observed
    live 2026-09-20 as a 500 from slskd's cancel endpoint.
    """
    if file.get("id") is None:
        # Tracked by name and still not in slskd (resolve_transfer_ids; one it
        # could not look up is held back by cancel_and_delete): nothing is
        # transferring it, so nothing can be writing the file.
        return True
    try:
        soularr.slskd.transfers.cancel_download(username=file["username"], id=file["id"], remove=True)
        return True
    except Exception as exc:
        logger.warning(f"Failed to cancel download {file['filename']} for {file['username']}", exc_info=True)
        return _transfer_is_finished(file, exc)


def cancel_and_delete(files, workers=1):
    """
    Cancel each file's slskd transfer, then delete what it left on disk.

    slskd's cancel blocks until the transfer winds down -- measured at 3-10s per
    file under search load -- so `workers` > 1 issues the cancels concurrently
    (the slskd client is per-thread). The default stays serial: one album, with
    nobody waiting on it, is every other caller.

    A file's local copy is deleted ONLY once its cancel is confirmed (see
    _cancel_one). This used to promise that "every cancel completes before any
    delete, so a file is never removed while slskd may still write it" -- which
    was true only when the cancel succeeded. A cancel that raised was swallowed
    and the delete went ahead anyway; slskd, still transferring, then re-created
    the file under its clean name with nothing tracking it. The decision is per
    file, so one unconfirmed cancel does not spare the rest of the album.
    """
    files = list(files)
    # A file tracked by name only gets its id now; one slskd never registered has
    # no transfer to cancel, only (at most) bytes to delete.
    unknown = (resolve_transfer_ids(files)
               if any(f.get("id") is None for f in files) else set())
    # Never cancel a transfer slskd is still enqueueing -- that is what strands it.
    wait_out_mid_enqueue(files)
    if workers > 1 and len(files) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(files)),
                                thread_name_prefix="cancel") as pool:
            confirmed = list(pool.map(_cancel_one, files))
    else:
        confirmed = [_cancel_one(file) for file in files]
    # Could not tell whether slskd holds it: as unconfirmed as a failed cancel.
    confirmed = [ok and (f.get("username"), f.get("filename")) not in unknown
                 for f, ok in zip(files, confirmed)]
    affected_dirs = set()
    kept = []
    for file, is_confirmed in zip(files, confirmed):
        delete_path = soularr.local_download_path(file)
        affected_dirs.add(delete_path)
        if not is_confirmed:
            # slskd may still be writing this file. Leaving the bytes costs disk
            # the reaper will reclaim; deleting them costs an untracked re-created
            # copy for the next grab to collide with.
            kept.append(file["filename"].split("\\")[-1])
            continue
        soularr.remove_local_file_and_orphans(
            delete_path, file["filename"].split("\\")[-1])
    if kept:
        logger.warning(
            f"Kept the local copy of {len(kept)} file(s) whose cancel could not be "
            f"confirmed ({', '.join(sorted(kept)[:5])}): slskd may still be writing "
            f"them, and deleting a live transfer's file makes slskd re-create it "
            f"untracked. The reaper will clean them up."
        )
    # Remove source directories that are now empty; leave non-empty ones
    # (partial downloads or a co-located album still occupying the folder).
    for delete_path in affected_dirs:
        if os.path.isdir(delete_path):
            try:
                os.rmdir(delete_path)
            except OSError:
                pass


# How long a waiting thread blocks on an in-flight fetch of the same folder
# before giving up and fetching itself. The fetcher's own slskd call has its own
# network timeout; this is just a safety valve so a wedged fetcher can't pin a
# waiter forever.
DIRECTORY_FETCH_WAIT = 60


def _fetch_directory(username, file_dir):
    """
    Perform the actual slskd directory fetch for a single (user, folder) and
    record the outcome in the shared caches. Returns one of:
      ("ok", directory)   - fetched and cached, usable for matching
      ("skip", None)      - this folder is unusable (HTTP 500 peer-side path error,
                            or a transient fetch error that survived retries);
                            negative-cached so it isn't re-fetched this run
      ("broken", None)    - this peer has now failed broken_user_threshold folders;
                            it is marked broken and the caller aborts it

    Transient (non-HTTP) failures — connection resets, read timeouts, the kind an
    overloaded slskd throws under search load — are retried folder_fetch_retries
    times before giving up. Even then the default is to skip only the failing
    folder, not the whole peer: a peer is sidelined (broken_user) only after it has
    failed broken_user_threshold distinct folders, so one transient blip no longer
    discards a peer that may hold the valid match.
    """
    logger.info(f"User: {username} Folder: {file_dir} not in cache. Fetching from SLSKD")
    attempts = (soularr.folder_fetch_retries or 0) + 1
    last_error = None
    for attempt in range(1, attempts + 1):
        # False until the version probe has answered. The HTTPError handler below is
        # specifically about slskd's 500 on an unparseable PEER path; without this
        # flag a 5xx from slskd's own /application/version would be charged to the
        # peer, negative-caching a folder that never failed.
        probed_version = False
        try:
            # is_slskd_version_supported() is a network call too (it GETs
            # /application/version once per process); it tells the operator their
            # slskd is old. It used to be the first
            # statement of this function, ABOVE the loop, so a blip on that endpoint
            # raised straight out of _fetch_directory: the folder never reached
            # failed_folders, user_fetch_failures was never tallied, and none of the
            # folder_fetch_retries attempts applied — the album was simply failed
            # (and on the sequential search path the whole cycle aborted). This
            # function is painstaking about transient failures everywhere else, so
            # the probe belongs inside the loop that provides that care.
            soularr.is_slskd_version_supported()
            probed_version = True
            # Cap total simultaneous browse calls across all album workers so the
            # per-album fan-out can't overwhelm slskd. The semaphore is held only
            # around the network call, never during the back-off sleep below.
            with (soularr.directory_fetch_semaphore or contextlib.nullcontext()):
                directory = soularr.slskd.users.directory(username=username, directory=file_dir)
            # slskd after 0.22.2 wraps the listing in a list; older ones return it
            # bare. Read the shape off the response, not off the version number:
            # a self-built slskd reports the placeholder 0.0.1.65534, which parses
            # as "old", so the version said dict while the payload was a list and
            # every browse raised AttributeError in slim_directory -- a worker
            # crash, which is accounted as a miss and UN-WANTS the album.
            if isinstance(directory, list):
                directory = directory[0]
        except requests.exceptions.HTTPError as e:
            if probed_version:
                # SLSKD returns a 500 when it cannot parse or resolve a peer's directory
                # path (e.g. malformed paths like @@uvcff\...). This is a known peer-side
                # issue, not a connectivity problem, so skip this folder without marking
                # the user broken and without printing a full traceback. Not retried —
                # it reliably recurs for the same folder.
                logger.warning(
                    f'SLSKD returned HTTP {e.response.status_code} fetching directory '
                    f'"{file_dir}" from "{username}" — skipping this folder.'
                )
                # Remember the failure so other albums listing this same peer dir
                # don't re-fetch it and trigger the same 500 over and over.
                with soularr.folder_cache_lock:
                    soularr.failed_folders.add((username, file_dir))
                return "skip", None
            # The version endpoint failed, not the peer's directory. Treat it as the
            # transient error it is and let the retry path below handle it.
            last_error = e
        except Exception as e:
            last_error = e
        else:
            # Slim before caching/matching: only the fields the pipeline reads
            # are kept, so the cache stays small in memory and on disk.
            directory = soularr.slim_directory(directory)
            # Phase 4.5: stamp the fetch time on the in-memory entry so the read-time
            # TTL check (get_or_fetch_directory) and the periodic prune can age it
            # out. Previously cached_at was injected only at save time, so a freshly
            # fetched entry had no age until the next persist. soularr.time.time()
            # for testability (matches the read-side comparison).
            directory["cached_at"] = soularr.time.time()
            with soularr.folder_cache_lock:
                # setdefault avoids a lost-update race where one thread resets
                # folder_cache[username] to {} after another has stored a dir.
                soularr.folder_cache.setdefault(username, {})[file_dir] = directory
                # Mark the cache changed so the next periodic maintenance pass
                # persists it (an unchanged cache skips the expensive flush).
                soularr.folder_cache_dirty = True
                # A success clears the peer's failure tally so earlier transient
                # blips don't accumulate toward sidelining a now-healthy peer.
                soularr.user_fetch_failures.pop(username, None)
            return "ok", directory
        # Only reached on a retryable failure: the success path and the peer-side
        # 500 path both return above.
        if attempt < attempts:
            # Short, capped back-off so a busy slskd has a moment to recover
            # without pinning the fetcher (and any waiters on it) for long.
            delay = min(2 ** attempt, 8)
            logger.warning(
                f'Error fetching directory "{file_dir}" from "{username}" '
                f'(attempt {attempt}/{attempts}); retrying in {delay}s: {last_error}'
            )
            time.sleep(delay)
    # Retries exhausted on a transient error. Negative-cache the folder so it isn't
    # retried this run, then decide whether the peer as a whole has failed enough
    # folders to be sidelined.
    logger.warning(
        f'Giving up on directory "{file_dir}" from "{username}" after {attempts} '
        f'attempt(s): {last_error}'
    )
    with soularr.folder_cache_lock:
        soularr.failed_folders.add((username, file_dir))
        threshold = soularr.broken_user_threshold or 0
        if threshold > 0:
            failures = soularr.user_fetch_failures.get(username, 0) + 1
            soularr.user_fetch_failures[username] = failures
            if failures >= threshold and username not in soularr.broken_user:
                soularr.broken_user.append(username)
                logger.warning(
                    f'Peer "{username}" failed {failures} folder fetch(es) this run '
                    f'(>= broken_user_threshold={threshold}); sidelining it for the rest of the run.'
                )
                return "broken", None
    return "skip", None


def _cache_entry_expired(entry):
    """
    True when a folder_cache entry is older than folder_cache_ttl_hours (Phase 4.5).
    folder_cache_ttl_hours <= 0 disables expiry. An entry with a missing/None
    cached_at is KEPT (returns False): a single cache lookup shouldn't trigger a
    redundant re-fetch just because the age is unknown. This diverges deliberately
    from prune_folder_cache, which drops undated entries during bulk maintenance —
    after Phase 4.5 every fetched/saved entry is stamped, so this is purely defensive.
    """
    ttl = soularr.folder_cache_ttl_hours
    if not ttl or ttl <= 0:
        return False
    cached_at = entry.get("cached_at")
    if cached_at is None:
        return False
    return cached_at < soularr.time.time() - ttl * 3600


def get_or_fetch_directory(username, file_dir):
    """
    Return the slskd directory listing for (username, file_dir), fetching it once
    across all worker threads. Concurrent callers wanting the same folder coalesce
    onto a single network fetch via inflight_fetches rather than each issuing their
    own (which is what produced the repeated "not in cache" fetches per folder).

    Returns one of ("cached"|"ok", directory), ("skip", None), ("broken", None).

    Phase 4.5: a cache hit older than folder_cache_ttl_hours is treated as a miss —
    the stale entry is dropped and the folder re-fetched — so a long-lived daemon
    never serves an out-of-date listing for a peer that reorganised/removed a folder.
    """
    while True:
        with soularr.folder_cache_lock:
            cached = soularr.folder_cache.get(username, {}).get(file_dir)
            if cached is not None:
                if not soularr._cache_entry_expired(cached):
                    return "cached", cached
                # Expired: drop the stale entry and fall through to re-fetch so the
                # listing is refreshed rather than served stale.
                user_folders = soularr.folder_cache.get(username)
                if user_folders is not None:
                    user_folders.pop(file_dir, None)
                    if not user_folders:
                        soularr.folder_cache.pop(username, None)
            if (username, file_dir) in soularr.failed_folders:
                return "skip", None
            if username in soularr.broken_user:
                return "broken", None
            event = soularr.inflight_fetches.get((username, file_dir))
            if event is None:
                # No fetch in flight for this folder: claim it.
                event = threading.Event()
                soularr.inflight_fetches[(username, file_dir)] = event
                am_fetcher = True
            else:
                am_fetcher = False
        if am_fetcher:
            try:
                return soularr._fetch_directory(username, file_dir)
            finally:
                # Wake waiters and clear the slot whether the fetch succeeded,
                # 500'd, or marked the user broken — the result is now recorded in
                # folder_cache / failed_folders / broken_user, so waiters re-read it.
                with soularr.folder_cache_lock:
                    soularr.inflight_fetches.pop((username, file_dir), None)
                event.set()
        else:
            # Another worker is already fetching this exact folder. Wait for it and
            # loop to read the recorded result. If it wedges past the timeout, the
            # next iteration finds the slot cleared and we fetch it ourselves.
            event.wait(timeout=DIRECTORY_FETCH_WAIT)


def _dir_name_matches_album(file_dir, album_title):
    """
    Cheap name-only pre-filter for the per-artist broad path. A broad artist
    search returns every folder that merely mentions the artist — compilations,
    DJ sets, year mixes, unrelated albums — and fetching each one to compare its
    track list is the per-artist cost driver (one slskd directory call per
    candidate). Decide from the folder NAME alone whether it could plausibly hold
    this album, so only promising folders are fetched.

    Deliberately lenient: a broad miss falls back to a per-album search, so the
    only cost of dropping a real album folder here is one extra search, never a
    lost download. Keep a folder if at least half of the album title's
    significant (>= 3 char) words appear in its name.
    """
    basename = file_dir.rsplit("\\", 1)[-1].lower()
    norm_dir = re.sub(r"[^a-z0-9]+", " ", basename)
    tokens = [t for t in re.sub(r"[^a-z0-9]+", " ", album_title.lower()).split() if len(t) >= 3]
    if not tokens:
        # Title too short to filter on (all stop-words/short tokens) — don't prune.
        return True
    present = sum(1 for t in tokens if t in norm_dir)
    return present / len(tokens) >= 0.5


def _with_known_lengths(files, file_dir, known_lengths):
    """Copies of a browse listing's files, each missing `length` filled from the
    search results' {full remote path: seconds} map. A length the listing already
    carries is kept. The input is never mutated: it is the shared folder_cache
    entry, and a length learned from one search is not the listing's to keep."""
    if not known_lengths:
        return files
    filled = []
    for f in files:
        known = known_lengths.get(file_dir + "\\" + f["filename"])
        filled.append(dict(f, length=known) if known and not f.get("length") else f)
    return filled


def _tally(match_out, key, n):
    if match_out is not None and n:
        match_out[key] = match_out.get(key, 0) + n


def check_for_match(tracks, allowed_filetype, file_dirs, username, album_title, prefilter_dirs=False, match_out=None,
                    known_lengths=None):
    """
    Does the actual match checking on a single disk/album.

    prefilter_dirs (per-artist broad path only): skip folders whose name can't be
    this album before fetching them, to bound the directory-fetch fan-out.

    known_lengths (optional dict): {full remote path: seconds} from this peer's
    search results, filling the `length` its browse listing often omits so the
    duration gate has something to read (see search._index_responses).

    match_out (optional dict): receives the average match ratio of the folder
    returned, on a successful match, so callers can rank and record match quality.
    Also receives "examined" (folders fetched and looked at) and "unreadable"
    (candidate folders that could not be fetched: a failed or negative-cached
    browse, or a sidelined peer), so a no-match can be told apart from a match
    nobody could check -- see search._folders_unreadable.

    Returns the peer's BEST matching folder, not its first: a peer holding the
    album twice -- a mislabelled folder listed first, the clean rip second -- was
    otherwise represented by the worse one. The scan stops at the first STRONG
    match (matching.STRONG_MATCH_RATIO), because every further folder is a network
    browse and nothing can beat strong by enough to matter to the ranking.
    """
    logger.debug(f"Current broken users {soularr.broken_user}")
    candidates = []
    for file_dir in file_dirs:
        if prefilter_dirs and not soularr._dir_name_matches_album(file_dir, album_title):
            logger.debug(f"Pre-filter skip (name mismatch): {username} / {file_dir}")
            continue
        candidates.append(file_dir)
    with soularr.folder_cache_lock:
        if username in soularr.broken_user:
            _tally(match_out, "unreadable", len(candidates))
            return False, {}, ""
    best = None  # (ratio, directory, file_dir)

    def _result():
        if best is None:
            return False, {}, ""
        if match_out is not None and best[0] is not None:
            match_out["ratio"] = best[0]
        return True, best[1], best[2]

    for index, file_dir in enumerate(candidates):
        status, directory = soularr.get_or_fetch_directory(username, file_dir)
        if status == "broken":
            # This folder and every one after it go unread: the peer is sidelined.
            # A folder already matched was fetched and scored before that, and is
            # still a real candidate.
            _tally(match_out, "unreadable", len(candidates) - index)
            return _result()
        if status == "skip":
            # Folder already known-bad (500) or otherwise unusable; move on.
            _tally(match_out, "unreadable", 1)
            continue
        _tally(match_out, "examined", 1)
        if status == "cached":
            logger.debug(f"User: {username} Folder: {file_dir} in cache. Using cached value")
        # Cached directories are shared read-only: matching only reads them and
        # download_filter/try_enqueue copy rather than mutate, so no defensive
        # deepcopy is needed.
        track_num = len(tracks)
        tracks_info = soularr.album_track_num(directory)
        if tracks_info["count"] == track_num and tracks_info["filetype"] != "":
            folder_out = {}
            files = _with_known_lengths(directory["files"], file_dir, known_lengths)
            if soularr.album_match(tracks, files, username, allowed_filetype, album_title, match_out=folder_out):
                ratio = folder_out.get("ratio")
                if best is None or (ratio or 0) > (best[0] or 0):
                    best = (ratio, directory, file_dir)
                if ratio is not None and ratio >= soularr.STRONG_MATCH_RATIO:
                    break
        elif track_num == 1 and tracks_info["count"] > 1 and tracks_info["filetype"] != "":
            # A single inside an ALBUM folder: take its one file, on exact-duration
            # evidence (matching.pick_single_from_folder). The candidate is a COPY
            # of the listing holding only that file, so the enqueue downloads the
            # single and never the album; the cached listing is left whole.
            files = _with_known_lengths(directory["files"], file_dir, known_lengths)
            pick = soularr.pick_single_from_folder(
                tracks[0], files, allowed_filetype, album_title)
            if pick is not None:
                single_file, ratio = pick
                logger.info(
                    f"Single {tracks[0]['title']!r} found inside album folder "
                    f"{file_dir!r} ({tracks_info['count']} files) from {username}: "
                    f"{single_file['filename']!r}, {single_file.get('length')}s against "
                    f"{tracks[0].get('durationSeconds')}s")
                if best is None or (ratio or 0) > (best[0] or 0):
                    # single_from_album rides through to the grab entry's files, so
                    # the importer knows to retag the file as the single before
                    # beets (importer.retag_single_from_album).
                    best = (ratio, {**directory, "files": [single_file],
                                    "single_from_album": True}, file_dir)
                if ratio >= soularr.STRONG_MATCH_RATIO:
                    break
    return _result()


def _cancel_slskd_file(username, slskd_file, why):
    """Cancel-and-remove one slskd transfer, best-effort. remove=True so it also
    leaves slskd's Downloads page: these transfers are never tracked afterwards, so
    this is the only chance to clean them up."""
    logger.debug(f"Cancelling {why}: {slskd_file['filename']}")
    try:
        soularr.slskd.transfers.cancel_download(
            username=username, id=slskd_file["id"], remove=True)
    except Exception:
        logger.debug(f"Could not cancel {why}: {slskd_file['filename']}", exc_info=True)


def _charge_unaccepted_peer(username, album_id, never_accepted, file_dir):
    """
    Charge `username` the FULL per-peer threshold for album_id after slskd refused
    to accept part of the requested set, so the re-search picks a different
    candidate instead of the same doomed one.

    The threshold rather than one failure, unlike importer._block_rollback_peers:
    this condition is deterministic, not transient. The usual cause is a transfer
    slskd still tracks in its Soulseek client but not in its own store -- it logs
    "Ignoring concurrent download enqueue attempt; transfer for <file> from <peer>
    is tracked by the Soulseek client but not slskd" -- which has no slskd id, never
    appears in transfers.get_downloads(), and so can be neither seen nor cancelled
    from here. It survives until slskd restarts, so every retry of this album from
    this peer registers the same short set and stalls exactly the same way. That is
    the case block_album_user's `failures` argument exists for.

    Scoped to album+peer: the peer keeps serving every OTHER album normally, and the
    entry decays like any other. Best-effort; never raises into the admit path.
    """
    if not album_id or not soularr.enable_download_blocklist:
        return
    try:
        soularr.block_album_user(
            soularr.download_blocklist, album_id, username,
            soularr.max_peer_download_failures,
            failures=soularr.max_peer_download_failures,
        )
        soularr.save_download_blocklist(
            soularr.download_blocklist_path, soularr.download_blocklist)
    except Exception:
        logger.warning(
            f"Could not record a download failure against {username} after slskd "
            f"refused {len(never_accepted)} file(s) of {file_dir}; the re-search may "
            f"pick this peer again", exc_info=True)


def _unaccepted_summary(never_accepted, limit=5):
    """Basenames of the files slskd never registered, capped for the log line.

    Capped because a peer that registers nothing puts the entire tracklist in one
    line -- 95 paths on the box set this was diagnosed from.
    """
    names = sorted(f.split("\\")[-1] for f in never_accepted)
    shown = ", ".join(names[:limit])
    if len(names) > limit:
        shown += f", +{len(names) - limit} more"
    return shown


def slskd_do_enqueue(username, files, file_dir, keep_filenames=None, album_id=None,
                      optional_files=None, extras_out=None):
    """
    Takes a list of files to download and returns a list of files that were successfully added to the download queue.
    It also adds to each file the details needed to track that specific file.
    After enqueue, any files SLSKD queued from the same directory that weren't in the requested
    list (e.g. .nfo, .jpg queued because SLSKD operates at directory level) are cancelled.

    Returns None unless the WHOLE requested set was registered by slskd — a
    partially-registered grab is abandoned (its transfers cancelled) so the caller
    falls through to the next candidate. See the polling loop for why.

    keep_filenames: extra filenames exempt from that cancellation sweep. A
    single-file requeue (monitor.handle_failed_file) shares its directory with the
    album's OTHER tracked transfers — in-progress, queued, or already succeeded —
    and without this exemption the sweep would cancel-and-remove every one of them,
    killing the rest of the album on each retry.

    album_id: the album this grab is for, if any. Supplied, a stalled registration
    in which slskd accepted only PART of the requested set charges this peer a
    download failure for that album, so the re-search moves to another candidate
    instead of re-picking one slskd will refuse identically (see
    _charge_unaccepted_peer). monitor.handle_failed_file passes none: its requeue is
    a single file, so a shortfall leaves `registered` empty and takes the other exit,
    which says nothing about the peer.

    optional_files: files sent in the SAME enqueue POST but never required: the
    grab is admitted on `files` alone, and none is ever charged to the peer. Each
    one is appended to extras_out (a list the caller owns) -- tracked like the
    rest, but outside the returned set, so never polled for completion; one slskd
    has not listed by then is tracked by name with id None (resolve_transfer_ids
    finds the id when it is needed). One
    POST instead of a second enqueue: no second folder preparation or registration
    poll, and no sibling sweep cancelling the file a moment before it is asked for
    again (the album's cover image, search.try_enqueue).

    Two guards against untracked transfers (untracked.py) wrap the whole call: the
    target folder is cleared of leftovers no tracked album owns before anything is
    enqueued (a leftover under a tracked name is what the new download collides
    with), and the requested files count as tracked until this returns, so the
    untracked-transfer sweep never cancels an admission in progress.
    """
    required = {f["filename"] for f in files or []}
    optional_files = [f for f in optional_files or []
                      if f["filename"] not in required] if files else []
    if optional_files:
        # Never ask for an optional file another album already tracks (a parked
        # album's cover from this same peer folder, say): slskd skips it as
        # "already in progress", the old record is what registration then finds
        # by name, and two albums would own one transfer -- whichever ended first
        # cancelling it under the other. Unknown ownership (None) goes ahead.
        owned = soularr.tracked_keys()
        if owned:
            taken = [f for f in optional_files if (username, f["filename"]) in owned]
            if taken:
                logger.info(f"Not asking for {len(taken)} optional file(s) another "
                            f"album already tracks (dir: {file_dir})")
                optional_files = [f for f in optional_files if f not in taken]
    # The folder is prepared for the required files only: a leftover image there
    # must never turn the album away (importer.stage_artwork finds the cover under
    # slskd's "<stem>_<ticks>" rename instead).
    if files and not soularr.prepare_download_folder(file_dir, [f["filename"] for f in files]):
        return None
    names = [f["filename"] for f in (files or []) + optional_files]
    with soularr.enqueue_in_flight(username, names):
        extras = []
        downloads = _enqueue_and_register(username, files, file_dir, keep_filenames, album_id,
                                          optional_files, extras)
        if downloads:
            # Taken before enqueue_in_flight lets go, so there is no gap: under an
            # admission_hold these stay tracked until the album is in grab_list.
            soularr.hold_until_admitted(username, [d["filename"] for d in downloads + extras])
            if extras_out is not None:
                extras_out.extend(extras)
        return downloads


def _abandon_after_failed_enqueue(username, file_dir, requested_filenames, keep_filenames):
    """
    The enqueue call raised, but slskd may have registered the files anyway (a 500 or
    a timeout after it had written some of them): cancel whatever of the requested
    set it now holds. Best-effort; what this cannot reach, the untracked-transfer
    sweep cancels once it has stayed untracked for its grace period.

    slskd enqueues whole directories, so it may hold unrequested siblings too. Those
    go as well unless some album tracks them (the same peer folder can be another
    album's grab); when what is tracked cannot be told, only the requested set goes.
    The requested files themselves are in flight, hence "tracked", until this returns.
    """
    try:
        download_list = soularr.slskd.transfers.get_downloads(username=username)
    except Exception:
        logger.debug(f"Could not read {username}'s downloads after a failed enqueue", exc_info=True)
        return
    tracked = soularr.tracked_keys()

    def doomed_name(name):
        if name in keep_filenames:
            return False
        if name in requested_filenames:
            return True
        return tracked is not None and (username, name) not in tracked

    for directory in (download_list or {}).get("directories", []):
        if directory.get("directory") != file_dir:
            continue
        doomed = [dict(f, username=username) for f in directory.get("files", [])
                  if doomed_name(f.get("filename"))]
        if not doomed:
            return
        logger.warning(f"The enqueue call for {username} failed after slskd registered "
                       f"{len(doomed)} of its file(s) (dir: {file_dir}); cancelling them.")
        wait_out_mid_enqueue(doomed)
        for slskd_file in doomed:
            _cancel_slskd_file(username, slskd_file, "a failed enqueue's transfer")
        return


# Polls an optional file may add after the required set has registered: slskd
# registers a batch gradually, and the optional one is last in the POST.
OPTIONAL_GRACE_POLLS = 1


def _enqueue_and_register(username, files, file_dir, keep_filenames, album_id,
                          optional_files=(), extras=None):
    """slskd_do_enqueue's body; see its docstring. Registered optional files are
    appended to `extras`."""
    keep_filenames = keep_filenames or frozenset()
    optional_files = list(optional_files or [])
    downloads = []
    if not files:
        # Nothing to grab. Reachable when download_filter keeps none of a candidate
        # folder's files (its uniform filetype isn't the one being tried), and the
        # "whole requested set registered" test below is trivially true for an empty
        # set — which would break out of the poll on the first pass, before slskd has
        # listed anything, and dereference a directory that isn't there.
        logger.debug(f"No files to enqueue for {username} (dir: {file_dir})")
        return None
    try:
        enqueue = soularr.slskd.transfers.enqueue(username=username,
                                                  files=files + optional_files)
    except Exception:
        logger.debug("Enqueue failed", exc_info=True)
        # Not "nothing was queued": observed 2026-09-27, a POST that took minutes under
        # slskd database locks and then errored had registered the files, which slskd
        # later downloaded with nothing tracking them.
        _abandon_after_failed_enqueue(
            username, file_dir, {f["filename"] for f in files + optional_files},
            keep_filenames)
        return None
    if not enqueue:
        return None
    requested_filenames = {f["filename"] for f in files}
    optional_filenames = {f["filename"] for f in optional_files}
    optional_grace = OPTIONAL_GRACE_POLLS
    # Poll for slskd to register the enqueued transfers rather than relying on a
    # single fixed sleep. Under parallel load slskd is slower to surface newly
    # enqueued downloads, and a one-shot sleep would frequently find nothing —
    # making a successful enqueue look like a failure and leaving the album
    # un-tracked.
    #
    # Wait for the WHOLE requested set, not merely the first file to show up.
    # slskd registers a batch gradually and is slowest exactly when several albums
    # are admitted at once, so breaking on the first sighting tracked only the files
    # visible in that one snapshot and silently dropped the rest. Nothing downstream
    # could tell: the truncated set became "the album", every tracked file arrived,
    # the completeness check passed, and it reached the tagger several tracks short
    # to be parked for "missing tracks" — while the untracked remainder kept
    # downloading into the same folder as surplus for the staging guard to sweep.
    #
    # The stall budget is reset by every newly registered file, so this bounds a
    # STALLED enqueue rather than a merely slow or large one: a grab that is still
    # making progress is allowed to finish however long it legitimately takes.
    stalled = 0
    target_dir = None
    registered = set()
    # High-water mark of registered files, and the ONLY thing that counts as
    # progress. `registered` is recomputed from a live slskd snapshot every poll and
    # can SHRINK: another grab of the same peer folder cancel-and-removes rows from
    # it (two albums resolving to one folder is common enough that try_multi_enqueue
    # carries a claimed_sources guard for it), and slskd drops transfers of its own
    # accord. Resetting the budget on "more than the previous poll" therefore lets a
    # set that merely flaps between two sizes reset it forever — an unbounded loop
    # that pins an admit worker and, through admit_pool.shutdown(wait=True), blocks
    # shutdown for good. Requiring a NEW high-water mark caps the resets at the size
    # of the requested set, so the wait is provably finite while a genuinely
    # progressing registration is still never cut short.
    high_water = 0

    def _abandon():
        # Cancel everything we are walking away from, including any unrequested
        # files slskd queued alongside. Left running they would keep filling the
        # source folder for an album this peer is no longer supplying, with nothing
        # tracking them — which is just as true when we give up because slskd went
        # unreadable as when registration stalled, so both exits come through here.
        #
        # The most dangerous cancel in the codebase: these files were enqueued
        # seconds ago, so they are the MOST likely to still be mid-enqueue. This is
        # the path that produced the batch ghosts — 12 files of one album at once.
        #
        # Another album's transfers in the same folder (a parked album's, say) are
        # spared: walking away from this grab is no reason to end theirs.
        spared = keep_filenames | _tracked_elsewhere(
            username, requested_filenames | optional_filenames)
        doomed = [dict(slskd_file, username=username)
                  for slskd_file in (target_dir or {}).get("files", [])
                  if slskd_file["filename"] not in spared]
        wait_out_mid_enqueue(doomed)
        for slskd_file in doomed:
            _cancel_slskd_file(username, slskd_file, "abandoned transfer")

    while True:
        time.sleep(2)
        try:
            download_list = soularr.slskd.transfers.get_downloads(username=username)
        except Exception:
            logger.warning(f"Failed to get download status for {username} after enqueue", exc_info=True)
            stalled += 1
            if stalled > ENQUEUE_STALL_POLLS:
                # Anything the last readable poll saw registered is now untracked;
                # walk it back rather than leaving it downloading into a folder no
                # album owns.
                _abandon()
                return None
            continue
        target_dir = None
        for directory in download_list.get("directories", []):
            if directory["directory"] == file_dir:
                target_dir = directory
                break
        if target_dir is not None:
            registered = {f["filename"] for f in target_dir["files"]} & requested_filenames
        if target_dir is not None and len(registered) == len(requested_filenames):
            seen = {f["filename"] for f in target_dir["files"]}
            if optional_filenames - seen and optional_grace > 0:
                optional_grace -= 1
                continue
            break
        if len(registered) > high_water:
            high_water = len(registered)
            stalled = 0
            continue
        stalled += 1
        if stalled > ENQUEUE_STALL_POLLS:
            if registered:
                never_accepted = requested_filenames - registered
                logger.warning(
                    f"Only {len(registered)} of {len(requested_filenames)} enqueued file(s) "
                    f"for {username} registered in slskd before registration stalled "
                    f"(dir: {file_dir}). slskd never accepted {len(never_accepted)} of them "
                    f"({_unaccepted_summary(never_accepted)}) - most likely a transfer it "
                    f"still tracks in its Soulseek client but not in slskd, which no later "
                    f"enqueue can replace and Soularr can neither see nor cancel; restart "
                    f"slskd to clear it. Abandoning the whole grab rather than tracking a "
                    f"partial album that would import short."
                )
                _charge_unaccepted_peer(username, album_id, never_accepted, file_dir)
            else:
                logger.warning(
                    f"Enqueued files for {username} did not appear in slskd downloads "
                    f"within timeout (dir: {file_dir}) — treating as failed enqueue."
                )
            _abandon()
            return None
    spared = None  # read only if slskd listed something unrequested
    for slskd_file in target_dir["files"]:
        if slskd_file["filename"] in requested_filenames:
            # This is a file we wanted — track it
            downloads.append({
                "filename": slskd_file["filename"],
                "id": slskd_file["id"],
                "file_dir": file_dir,
                "username": username,
                "size": slskd_file["size"],
            })
        elif slskd_file["filename"] in optional_filenames:
            # Registered in time: tracked, outside the required set.
            if extras is not None:
                extras.append({
                    "filename": slskd_file["filename"],
                    "id": slskd_file["id"],
                    "file_dir": file_dir,
                    "username": username,
                    "size": slskd_file["size"],
                })
        elif slskd_file["filename"] in keep_filenames:
            # A transfer the caller already tracks (another file of the same
            # album) — leave it alone.
            continue
        else:
            if spared is None:
                spared = _tracked_elsewhere(username, requested_filenames | optional_filenames)
            if slskd_file["filename"] in spared:
                # Another album tracks it (same peer folder): not ours to cancel.
                continue
            # SLSKD queued this file but we didn't request it — cancel it.
            _cancel_slskd_file(username, slskd_file, "unrequested file")
    if extras is not None:
        # Not listed yet: tracked by NAME (id None) all the same. slskd was asked for
        # it and may list it any moment; untracked, it would download into the
        # album's folder with no owner, and the untracked sweep -- which goes by
        # name -- would cancel it out from under the album. The id is looked up
        # when it is needed (resolve_transfer_ids); one slskd never registered has
        # nothing to cancel.
        listed = {e["filename"] for e in extras}
        extras.extend({"filename": f["filename"], "id": None, "file_dir": file_dir,
                       "username": username, "size": f.get("size")}
                      for f in optional_files if f["filename"] not in listed)
    return downloads


def _tracked_elsewhere(username, mine):
    """Filenames of `username`'s transfers some OTHER tracked or in-flight grab owns
    (everything tracked but `mine`, this grab's own requested names, which count as
    in flight while it registers). Empty when ownership cannot be told."""
    owned = soularr.tracked_keys() or ()
    return {name for user, name in owned if user == username and name not in mine}


def resolve_transfer_ids(files):
    """
    Fill in the slskd id of each file tracked by name only (id None: an optional
    file slskd had not listed at admission, slskd_do_enqueue), from one downloads
    read per peer, in place, so the entry keeps it. A file slskd still does not
    list keeps None: there is no transfer to cancel. Never raises. Returns the
    (username, filename) of each file it could not look up (slskd unreadable):
    for those, None says nothing about whether a transfer exists.
    """
    pending = [f for f in files if f.get("id") is None and f.get("username")]
    unknown = set()
    for username in {f["username"] for f in pending}:
        try:
            download_list = soularr.slskd.transfers.get_downloads(username=username)
        except Exception:
            logger.debug(f"Could not read {username}'s downloads to resolve transfer "
                         f"ids", exc_info=True)
            unknown.update((username, f["filename"]) for f in pending
                           if f["username"] == username)
            continue
        ids = {}
        for directory in (download_list or {}).get("directories", []):
            for slskd_file in directory.get("files", []):
                ids.setdefault(slskd_file.get("filename"), slskd_file.get("id"))
        for f in pending:
            if f["username"] == username and ids.get(f["filename"]) is not None:
                f["id"] = ids[f["filename"]]
    return unknown


def _download_is_missing(file, exc):
    """
    Decide whether a failed get_download means the transfer genuinely no longer
    exists in slskd (HTTP 404) versus a transient read failure.

    slskd_api's get_download calls response.json() without raise_for_status(), so
    a real 404 with an empty body surfaces as a requests.JSONDecodeError whose
    .response is None — the status code is lost. We therefore can't rely on the
    raised exception carrying the status. Fast path: honour exc.response.status_code
    when present (e.g. a wrapped HTTPError). Otherwise probe the endpoint directly
    once to read the actual HTTP status; only a definitive 404 counts as missing.
    A probe that itself errors out (slskd unreachable) is treated as transient.
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) if response is not None else None
    if status is None:
        try:
            transfers = soularr.slskd.transfers
            url = f"{transfers.api_url}/transfers/downloads/{quote(str(file['username']))}/{file['id']}"
            status = transfers.session.get(url).status_code
        except Exception:
            return False
    return status == 404


class DownloadsIndex(dict):
    """
    {(username, file id): transfer}, plus ``by_name``: {(username, remote
    filename): [every transfer slskd holds for it]}.

    The id is what every caller looks up by, but it is not stable: slskd
    re-enqueues its queued downloads under NEW ids when it restarts (see
    _reenqueued_copy). The filename is, so by_name is how a journaled file finds
    its transfer again. A dict subclass so every existing reader is unaffected.
    """

    def __init__(self):
        super().__init__()
        self.by_name = {}


def index_all_downloads(payload):
    """
    Index a transfers.get_all_downloads payload by (username, file id), with the
    by-filename view alongside (DownloadsIndex). The payload is a list of per-user
    objects: [{username, directories: [{directory, files: [{id, state, ...}]}]}],
    where each file object is the same transfer shape the per-file GET returns.
    Tolerates missing keys (returns what it can). Shared by reconcile_in_flight
    and the monitor's per-poll bulk status read.
    """
    index = DownloadsIndex()
    for user in payload or []:
        uname = user.get("username")
        for directory in user.get("directories", []) or []:
            for file in directory.get("files", []) or []:
                index[(uname, file.get("id"))] = file
                index.by_name.setdefault((uname, file.get("filename")), []).append(file)
    return index


def adopt_reenqueued(file, index):
    """
    If slskd re-enqueued `file` under a new id, point the journal at that copy and
    return its transfer; otherwise return the record under the journaled id (or
    None). An index without a by_name view (a hand-built dict) never adopts.

    Adopting also drops a pending retry: the requeue it is waiting to perform
    would enqueue a THIRD copy while the adopted one downloads. Attempts already
    spent stay counted.
    """
    current = index.get((file.get("username"), file.get("id")))
    by_name = getattr(index, "by_name", None)
    if by_name is None:
        return current
    copy = _reenqueued_copy(
        by_name.get((file.get("username"), file.get("filename"))), current)
    if copy is None:
        return current
    logger.info(
        f"slskd re-enqueued {file.get('filename')} under a new id "
        f"({file.get('id')} -> {copy.get('id')}); adopting it.")
    file["id"] = copy.get("id")
    file.pop("retry_after", None)
    return copy


def fetch_downloads_index():
    """
    One bulk read of every download slskd currently tracks, indexed by
    (username, file id) for slskd_download_status. Returns None when slskd can't
    be queried — a transient outage, distinct from an empty index ({}), which
    means slskd answered and holds no transfers.
    """
    try:
        live = soularr.slskd.transfers.get_all_downloads()
    except Exception as ex:
        logger.warning(f"Could not read downloads from slskd for this poll: {ex}")
        return None
    return index_all_downloads(live)


def mark_statuses_unreadable(downloads):
    """
    The bulk downloads read failed, so every file's state is unknown this cycle:
    set status None WITHOUT the missing flag — exactly slskd_download_status's
    transient-error outcome — and return False. The monitor then defers the
    album for a cycle instead of failing it (an slskd blip hitting every album
    at once must never fail them), and no per-file requests are attempted
    against an slskd that is already struggling.
    """
    for file in downloads:
        file["status"] = None
        file.pop("status_missing", None)
    return False


def slskd_download_status(downloads, index=None):
    """
    Takes a list of files and gets the status of each file and packs it into the
    file object. Returns False if any file's status could not be read.

    A failed read is classified so the monitor can react appropriately:
      - slskd returns HTTP 404: the transfer no longer exists — it was removed
        out from under us (manual removal in the slskd UI, or an slskd restart
        that dropped the queue) and will never resume on its own. The file is
        flagged "status_missing" so the monitor can eventually fail the album for
        re-search instead of skipping it forever. EXCEPTION: a file that already
        reached "Completed, Succeeded" is downloaded and on disk; slskd cleaning
        up its finished transfer is normal, so its success is preserved and it is
        not treated as missing.
      - any other error (slskd briefly unreachable, a 5xx): transient. No
        status_missing flag is set, so the monitor only skips the album for this
        cycle — a momentary blip, or a full slskd outage hitting every album at
        once, never fails the album.

    index: optional {(username, file id): transfer} mapping built from ONE
    successful bulk get_all_downloads read (fetch_downloads_index). Every file
    found in it is resolved locally with no HTTP — the monitor polls every
    tracked file each 5s cycle, so per-file GETs sustain ~N_files/5 requests
    per second (a full 50-album window is ~100 req/s around the clock), which
    dominated idle CPU in both the Soularr and slskd containers. A file ABSENT
    from the index falls through to the per-file read below, so the rare cases
    (a vanished transfer, or a transfer admitted concurrently with the bulk
    snapshot) keep the exact 404-vs-transient classification and finished-file
    exception documented above, at ~one extra request per absent file per
    cycle. A failed bulk read must NOT be passed here as an empty index —
    that's what mark_statuses_unreadable is for.
    """
    ok = True
    for file in downloads:
        if index is not None:
            entry = adopt_reenqueued(file, index)
            if entry is not None and _ended_by_shutdown(entry):
                # Probably slskd restarting, with the re-enqueued copy not there
                # yet: hold it as unreadable (the monitor defers the album, fails
                # nothing) until the copy is adopted or the grace runs out.
                first = file.get("cancelled_seen_at")
                if first is None:
                    first = file["cancelled_seen_at"] = time.time()
                    logger.info(
                        f"{file['filename']} was ended by slskd "
                        f"({entry.get('state')}: {entry.get('exception')}); waiting "
                        f"up to {REENQUEUE_GRACE_SECONDS}s for slskd to re-enqueue "
                        f"it before treating it as failed.")
                if time.time() - first < REENQUEUE_GRACE_SECONDS:
                    file["status"] = None
                    file.pop("status_missing", None)
                    ok = False
                    continue
            elif entry is not None:
                file.pop("cancelled_seen_at", None)
            if entry is not None:
                file["status"] = entry
                file.pop("status_missing", None)
                continue
        try:
            file["status"] = soularr.slskd.transfers.get_download(file["username"], file["id"])
            file.pop("status_missing", None)
        except Exception as e:
            is_missing = _download_is_missing(file, e)
            prev = file.get("status")
            if is_missing and isinstance(prev, dict) and prev.get("state") == "Completed, Succeeded":
                # Finished transfer cleaned up by slskd — the file is already
                # downloaded, so keep the success and don't fail the album over it.
                file.pop("status_missing", None)
                continue
            file["status"] = None
            ok = False
            if is_missing:
                file["status_missing"] = True
                logger.warning(
                    f"Transfer for {file['filename']} no longer exists in slskd "
                    f"(HTTP 404) — it was removed or lost from the queue."
                )
            else:
                file.pop("status_missing", None)
                logger.exception(f"Error getting download status of {file['filename']}")
    return ok


def _reenqueued_copy(records, current):
    """
    The live transfer to adopt for a journaled file from `records`, every transfer
    slskd holds for the same (username, filename), or None.

    slskd re-enqueues its queued downloads when it restarts, and each comes back
    under a NEW id; the journal's id then names nothing, or a record slskd itself
    marked "Completed, Cancelled" in the process. Adopted in order of preference:
    a transfer still moving, then one that already succeeded -- newest first
    within each -- never a failed one (that is what the id we hold already says).
    `current` is the record under the journaled id, if any: a live or succeeded
    one needs no replacing.
    """
    def usable(rec):
        state = rec.get("state") or ""
        return not state.startswith("Completed") or state == "Completed, Succeeded"

    if current is not None and usable(current):
        return None
    candidates = [r for r in records or [] if usable(r) and r is not current]
    if not candidates:
        return None
    return max(candidates, key=lambda r: (
        not (r.get("state") or "").startswith("Completed"), r.get("requestedAt") or ""))


def reconcile_in_flight(loaded):
    """
    Validate a persisted grab list (grab_list.json) against what slskd actually
    holds before resuming it, instead of blindly trusting the file (Phase 2).

    slskd is the source of truth for *transfer existence*; the journal is the
    source of truth for the album <-> file <-> Seekr linkage (which slskd doesn't
    know). On restart a persisted album is only safe to resume if its transfers
    are still in slskd: between runs slskd may have been restarted (dropping its
    queue), had transfers removed in the UI, or finished+cleaned them up. Blindly
    re-monitoring such an album would either spin forever waiting on a transfer
    that will never resume, or — worse — import a partial/phantom album.

    For each loaded album: keep it only if at least one of its files still exists
    in slskd AND no still-unfinished file has vanished. If any unfinished file is
    gone the album can never complete, so cancel whatever survivors remain (best
    effort) and drop it — it stays wanted in Seekr and is re-searched next cycle.

    Trade-off (deliberate): an album that genuinely finished but whose transfers
    slskd already cleaned up before import becomes a re-download. That is rare and
    strictly safer than importing a phantom/partial album. A file already recorded
    as "Completed, Succeeded" in the journal is treated as on-disk, so its absence
    from slskd does NOT count as a vanished-unfinished file.

    If slskd can't be queried at all (a transient blip), fall back to trusting the
    loaded list unchanged rather than dropping in-flight state over a momentary
    error.
    """
    if not loaded:
        return {}
    try:
        live = soularr.slskd.transfers.get_all_downloads()
    except Exception:
        logger.warning(
            "Could not query slskd downloads for resume reconcile; "
            "trusting the persisted grab list unchanged.", exc_info=True
        )
        return loaded
    # Index every live transfer by (username, file_id) — shared helper with the
    # monitor's per-poll bulk status read.
    index = index_all_downloads(live)
    reconciled = {}
    dropped = 0
    for album_id, entry in loaded.items():
        # Phase 4.8: an album whose import was interrupted (marked "importing") has
        # completed transfers that are likely already gone from slskd, but it must
        # survive reconcile so recover_pending_imports can re-drive it — otherwise it
        # would be dropped here as "vanished" before recovery ever runs. Keep it
        # without cancelling anything.
        if isinstance(entry, dict) and entry.get("import_state") == "importing":
            reconciled[album_id] = entry
            continue
        # Start the wait-for-the-bytes clock fresh (monitor._album_bytes_landed).
        # It is a wall-clock stamp that gets persisted with the entry, so a resumed
        # album would otherwise arrive with a clock set before the restart --
        # already past files_settle_grace for any downtime longer than it, which
        # is most of them. That would skip the wait entirely and import straight
        # back into the race this exists to close, on exactly the albums a restart
        # makes riskiest. A fresh grace costs nothing when the bytes are already
        # there: the first poll finds every file whole and never waits at all.
        entry.pop("all_succeeded_at", None)
        files = entry.get("files", []) or []
        present = []
        absent_done = []
        missing_unfinished = False
        for file in files:
            # Adopts a copy slskd re-enqueued under a new id; see adopt_reenqueued.
            if adopt_reenqueued(file, index) is not None:
                present.append(file)
            else:
                # Absent from slskd. Only a problem if it wasn't already a success —
                # a finished, on-disk file that slskd has since cleaned up is fine.
                status = file.get("status")
                already_done = (
                    isinstance(status, dict)
                    and status.get("state") == "Completed, Succeeded"
                )
                if already_done:
                    absent_done.append(file)
                else:
                    missing_unfinished = True
        # Keep the album when nothing unfinished vanished AND it still has something
        # to account for — either transfers slskd is still holding, or files that
        # already finished on disk (slskd cleaned the transfer up, but the monitor
        # will see the preserved success and import them). An album whose every
        # file is gone-and-unfinished, or that has no files at all, can't complete.
        if not missing_unfinished and (present or absent_done):
            reconciled[album_id] = entry
        else:
            # Can't complete this album: cancel any survivors, drop it, leave it
            # wanted (it will be re-searched on the next cycle).
            if present:
                try:
                    soularr.cancel_and_delete(present)
                except Exception:
                    logger.warning(
                        f"Resume: failed to cancel survivors of album "
                        f"{soularr.album_label(entry, album_id)}",
                        exc_info=True,
                    )
            dropped += 1
            logger.info(
                f"Resume: dropping album {soularr.album_label(entry, album_id)} — "
                f"transfers no longer in slskd; it will be re-searched."
            )
    if dropped:
        logger.info(
            f"Resume reconcile: kept {len(reconciled)} in-flight album(s), "
            f"dropped {dropped} whose transfers are gone from slskd."
        )
    # H4: folder_claims is in-memory, the grab list is persisted. The albums
    # that survive reconciliation still own their download folders, so rebuild
    # the claim table before anything new is admitted -- otherwise the first
    # admission after a restart could be handed a folder already in use.
    soularr.rebuild_folder_claims(reconciled)
    return reconciled


def downloads_all_done(downloads):
    """
    Checks the status of all the files in an album and returns a flag if all
    done as well as a list of files with errors to check (None if no errors).
    """
    all_done = True
    error_list = []
    for file in downloads:
        if file.get("stranded"):
            # slskd says Succeeded, but the bytes are stuck in its incomplete dir
            # (monitor._album_bytes_landed). Not done, and a problem the per-file
            # retry ladder re-downloads, whatever the transfer state claims.
            all_done = False
            error_list.append(file)
            continue
        if file["status"] is None:
            # Status couldn't be read — not done, not a reportable error state.
            all_done = False
            continue
        if not file["status"]["state"] == "Completed, Succeeded":
            all_done = False
        if file["status"]["state"] in [
            "Completed, Cancelled",
            "Completed, TimedOut",
            "Completed, Errored",
            "Completed, Rejected",
            "Completed, Aborted",
        ]:
            error_list.append(file)
    if not len(error_list) > 0:
        error_list = None
    return all_done, error_list


def find_in_incomplete(files):
    """
    Locate tracked files still sitting in slskd's incomplete dir.
    Returns {local basename: (full path, size in bytes)}; empty when none are
    there, when the dir is unset, or when anything at all goes wrong.

    It also decides behaviour now: a file found here is re-downloaded on its own
    (monitor._album_bytes_landed) instead of the album being imported short. The
    empty answer on any error is therefore the SAFE one -- the album falls back
    to the old path, a visible rollback -- never a reason to requeue.

    It answers the question the log could not. On nl3,
    2026-09-19, an import reported "Source file missing at import" for
    `0106 - The Truth.flac`; two hours later the reaper removed that exact file
    from `slskd_incomplete/jrcjrc90/Musica/Terri Walker/Terri Walker - Album -
    2006 - I Am/` at 33.1 MB. slskd had reported the transfer succeeded and then
    never moved the bytes across, so the album was permanently a track short --
    a completely different fault from the settle race, wearing the same log line.
    Saying so at the moment it happens is the difference between a diagnosis and
    an afternoon of archaeology.

    Matched on the remote FOLDER LEAF, never on the peer, exactly as
    reaper.reap_incomplete_files matches: "the peer dir on disk need not spell
    the username the API reports". slskd nests the whole remote path under a peer
    directory, so the leaf is the only component we can rely on -- and requiring
    it (rather than the basename alone) is what stops a co-located album's
    identically-named track being reported as ours.

    `slskd_incomplete_dir` is unset by default: it is slskd's own volume and is
    not mounted into Soularr unless the operator adds it, so this returns {} on
    most installs and the caller simply omits the clause.
    """
    root = soularr.slskd_incomplete_dir
    if not root:
        return {}
    wanted = {}
    for file in files:
        leaf = file["file_dir"].split("\\")[-1]
        if leaf:
            wanted[(os.path.normcase(leaf), file["filename"].split("\\")[-1])] = None
    if not wanted:
        return {}
    found = {}
    try:
        if not os.path.isdir(root):
            return {}
        for dirpath, _dirs, names in os.walk(root, followlinks=False):
            leaf = os.path.normcase(os.path.basename(dirpath))
            for name in names:
                if (leaf, name) not in wanted:
                    continue
                path = os.path.join(dirpath, name)
                try:
                    found[name] = (path, os.path.getsize(path))
                except OSError:
                    continue
            if len(found) == len(wanted):
                break
    except Exception:
        # Never let a diagnostic break the import path.
        logger.debug("Could not search the incomplete dir %s", root, exc_info=True)
        return {}
    return found


def _expected_local_size(file):
    """
    slskd's own byte count for a tracked file, live transfer record first.

    NOT the search result's size: that is the peer's claim about the file and can
    differ from what slskd actually received. The live record is also the only
    correct source for a file adopted from a re-enqueued copy after an slskd
    restart, whose journaled size predates the adoption.
    """
    status = file.get("status")
    if isinstance(status, dict) and status.get("size"):
        return status["size"]
    return file.get("size")


def unlanded_files(files):
    """
    The tracked files that are not yet whole in the slskd download dir, by local
    basename. Empty means the album's bytes are all on disk.

    "Completed, Succeeded" does not mean the file is in the downloads directory.
    slskd downloads into its `incomplete` dir and moves the finished file across
    to `downloads`; those are separate mounts in the shipped compose, so the move
    is a cross-device COPY that takes time. Measured against a real slskd, the
    downloads-dir file was still absent 1.2-1.8s after the state flipped in two of
    three runs, and present at 1.18 MB of 27 MB in the third.

    Soularr addresses files by their exact local path, so staging in that window
    either raises FileNotFoundError or moves a half-written file -- both roll the
    album back, return it to the wanted list, and leave the (by then complete)
    copy in the download folder for the re-search to collide with. That collision
    is what fills a folder with "<stem>_<ticks><ext>" files.

    The lookup mirrors move_files_to_import_folder exactly, including its order:
    the clean remote basename first, and the slskd write-conflict rename when that
    is ABSENT -- or holds the wrong size beside exactly one right-sized rename,
    which is what importer._sized_source stages (a leftover under the clean name,
    the real download renamed). Read as not-landed, that album waited out the
    whole settle grace, and a same-named partial in the incomplete dir marked the
    file stranded: the retry deleted the good rename and downloaded it again. A
    wrong-sized clean-name file with no such rename still counts as not-landed. An
    unknown expected size falls back to mere existence -- there is nothing to
    compare against and inventing a reason to hold the album would be worse than
    the race.
    """
    pending = []
    for file in files:
        folder = local_download_path(file)
        basename = file["filename"].split("\\")[-1]
        expected = _expected_local_size(file)
        path = os.path.join(folder, basename)
        try:
            if os.path.isfile(path):
                landed = (not expected or os.path.getsize(path) == expected
                          or soularr.find_renamed_source(folder, basename, expected) is not None)
            else:
                landed = expected and soularr.find_renamed_source(
                    folder, basename, expected) is not None
        except OSError:
            landed = False
        if not landed:
            pending.append(basename)
    return pending
