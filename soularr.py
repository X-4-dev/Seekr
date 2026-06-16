#!/usr/bin/env python
import argparse
import re
import os
import sys
import time
import random
import shutil
import difflib
import configparser
import logging
import json
from datetime import datetime
import music_tag
import slskd_api
import requests
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed


class _SlskdClientProxy:
    """
    Thread-aware proxy around slskd_api.SlskdClient.

    slskd_api builds one SlskdClient on a single requests.Session and shares it
    across every sub-API. requests.Session is not thread-safe, so when the search
    and match phases run in parallel (search_workers > 1) we must not let multiple
    worker threads hammer one shared Session. This proxy lazily creates a separate
    SlskdClient — and therefore a separate Session/connection pool — per thread,
    forwarding all attribute access (slskd.searches, slskd.users, ...) to the
    calling thread's own client. Construction is cheap (no network call when an
    API key is used), so the per-thread cost is just an extra Session.
    """

    def __init__(self):
        self._local = threading.local()
        self._kwargs = None

    def configure(self, **kwargs):
        """Store the connection settings and drop any previously built clients."""
        self._kwargs = kwargs
        self._local = threading.local()

    def _client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            if self._kwargs is None:
                raise RuntimeError("slskd client used before initialize_api_clients()")
            client = slskd_api.SlskdClient(**self._kwargs)
            self._local.client = client
        return client

    def __getattr__(self, name):
        # Only reached for names not set on the proxy itself (e.g. "searches"),
        # so this forwards real API access to the per-thread client without
        # shadowing configure()/_client()/_local/_kwargs.
        return getattr(self._client(), name)


class EnvInterpolation(configparser.ExtendedInterpolation):
    """
    Interpolation which expands environment variables in values.
    Borrowed from https://stackoverflow.com/a/68068943
    """
    def before_read(self, parser, section, option, value):
        value = super().before_read(parser, section, option, value)
        return os.path.expandvars(value)
# Allows backwards compatibility for users updating an older version of Soularr
# without using the new [Logging] section in the config.ini file.
DEFAULT_LOGGING_CONF = {
    "level": "INFO",
    "format": "[%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s",
    "datefmt": "%Y-%m-%dT%H:%M:%S%z",
}
# === API Clients & Logging ===
# Thread-local proxy: each thread gets its own SlskdClient/Session so parallel
# search and match workers don't share a non-thread-safe requests.Session.
slskd = _SlskdClientProxy()
config = None
logger = logging.getLogger("soularr")
# === Configuration Constants ===
slskd_api_key = None
slskd_download_dir = None
slskd_host_url = None
discogsr_host_url = None
delete_searches = None
stalled_speed_threshold = None
stalled_speed_polls = None
slskd_url_base = None
ignored_users = []
download_filtering = None
use_extension_whitelist = None
extensions_whitelist = []
minimum_match_ratio = None
max_albums_per_run = None
remove_wanted_on_failure = None
enable_search_denylist = None
max_search_failures = None
search_workers = None
search_min_interval = None
per_artist_search = None
broad_search_concurrency = None
artist_search_min_albums = None
artist_search_response_limit = None
artist_search_file_limit = None
artist_search_timeout = None
artist_search_min_response_file_count = None
folder_cache_max_folders = 5000
max_user_rejections = None
rejection_decay_hours = None
allowed_filetypes = []
lock_file_path = None
config_file_path = None
failure_file_path = None
denylist_file_path = None
search_blacklist = []
title_blacklist = []
# === Runtime State & Caches ===
search_cache = {}
folder_cache = {}
# Negative cache of (username, file_dir) pairs whose directory fetch returned an
# HTTP 500 from slskd. A 500 is a peer-side path-parsing failure (e.g. malformed
# paths like @@ysjlc\...), not a connectivity issue, and reliably recurs for the
# same folder. Without remembering it, every album that lists the same peer dir
# re-fetches and re-500s, spinning the same folder endlessly. Kept in memory for
# the run only (not persisted) and guarded by folder_cache_lock.
failed_folders = set()
# Single-flight registry: (username, file_dir) -> threading.Event for a fetch
# currently in progress. When search_workers > 1, many album workers list the
# same popular peer and would each fire an identical (and heavy) directory fetch
# before any of them populates folder_cache. The first thread to want a folder
# registers an Event here and does the network fetch; the others wait on it and
# then read the cached result instead of issuing a duplicate request. Guarded by
# folder_cache_lock.
inflight_fetches = {}
broken_user = []
user_load = {}
# Maps username -> list of ISO timestamps, one per rejected download. Persisted
# across runs and pruned to a sliding decay window so old rejections age out and
# only the recent count is compared against max_user_rejections.
user_rejections = {}
# Locks guarding shared mutable state when the search/match phases run in
# parallel (search_workers > 1). folder_cache_lock guards folder_cache,
# failed_folders, inflight_fetches and broken_user; enqueue_lock guards the
# user_load candidate selection + load
# reservation so concurrent albums don't all pile onto the same peer. Both are
# held only around in-memory dict ops, never around slskd network calls.
folder_cache_lock = threading.Lock()
enqueue_lock = threading.Lock()
# Guards the immediate search-failure handling (denylist read/increment/save,
# failure_list.txt append, and the discogsr wanted DELETE) so concurrent search
# workers don't corrupt the denylist file or interleave failure-list writes.
search_failure_lock = threading.Lock()
# Paces slskd search-creation calls. slskd (or a proxy in front of it)
# rate-limits the search endpoint, and parallel waves can burst several
# search_text calls at once. search_throttle_lock + _last_search_time enforce a
# configurable minimum gap (search_min_interval seconds) between consecutive
# search creations across all worker threads, proactively avoiding 429s rather
# than only reacting to them with backoff. _last_search_time is a monotonic
# timestamp, so it is never compared against wall-clock time.
search_throttle_lock = threading.Lock()
_last_search_time = 0.0
rejected_users_path = None
rejections_path = None
folder_cache_path = None
grab_list_file_path = None
# Memoized result of the slskd version check. The slskd version cannot change
# during a single run, so we only query it once instead of on every folder fetch.
slskd_version_supported = None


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


# ===========================================================================
# Matching & Filtering
# ===========================================================================

def _match_ratio(wanted_filename, prepended_filename, slskd_filename, full_matcher):
    """
    Match ratio for one wanted name against one candidate file, tried as a
    chain of variants: exact name first, then with the junk prefix split off
    (" " and "_" separators), then the same three with the album title
    prepended. The chain stops at the first variant that reaches
    minimum_match_ratio.

    Cheap quick-ratio upper bounds gate the expensive full ratio computation:
    if even the upper bound can't reach the minimum, the bound (necessarily
    below the minimum) stands in for the exact value, which never changes the
    match outcome since sub-minimum ratios all fail the same way.
    """
    variants = (
        (wanted_filename, None),
        (wanted_filename, " "),
        (wanted_filename, "_"),
        (prepended_filename, None),
        (prepended_filename, " "),
        (prepended_filename, "_"),
    )
    ratio = 0.0
    for wanted, separator in variants:
        if separator is None:
            matcher = full_matcher
            matcher.set_seq1(wanted)
        else:
            # Split off the junk at the start of the candidate filename: keep
            # only as many trailing separator-chunks as the wanted name has words.
            word_count = len(wanted.split())
            truncated = " ".join(slskd_filename.split(separator)[-word_count:])
            matcher = difflib.SequenceMatcher(None, wanted, truncated)
        ratio = matcher.real_quick_ratio()
        if ratio < minimum_match_ratio:
            continue
        ratio = matcher.quick_ratio()
        if ratio < minimum_match_ratio:
            continue
        ratio = matcher.ratio()
        if ratio >= minimum_match_ratio:
            return ratio
    return ratio


def album_match(wanted_tracks, slskd_tracks, username, filetype, album_title):
    if not wanted_tracks:
        return False
    total_match = 0.0
    extension = filetype.split(" ")[0]
    # One matcher per candidate file with the filename bound as seq2.
    # SequenceMatcher caches its seq2 preprocessing, so matching several
    # wanted names against the same file only pays that cost once.
    file_matchers = []
    for slskd_track in slskd_tracks:
        matcher = difflib.SequenceMatcher()
        matcher.set_seq2(slskd_track["filename"])
        file_matchers.append((slskd_track["filename"], matcher))
    for wanted_track in wanted_tracks:
        wanted_filename = wanted_track["title"] + "." + extension
        prepended_filename = album_title + " " + wanted_filename
        best_match = 0.0
        for slskd_filename, matcher in file_matchers:
            ratio = _match_ratio(wanted_filename, prepended_filename, slskd_filename, matcher)
            if ratio > best_match:
                best_match = ratio
        if best_match <= minimum_match_ratio:
            # Every wanted track must match, so one miss fails the album —
            # no point scoring the remaining tracks.
            return False
        total_match += best_match
    logger.info(f"Found match from user: {username} for {len(wanted_tracks)} tracks! Track attributes: {filetype}")
    logger.info(f"Average sequence match ratio: {total_match / len(wanted_tracks)}")
    logger.info("SUCCESSFUL MATCH")
    return True


def album_track_num(directory):
    files = directory["files"]
    allowed_filetypes_no_attributes = [item.split(" ")[0] for item in allowed_filetypes]
    count = 0
    index = -1
    filetype = ""
    for file in files:
        if file["filename"].split(".")[-1] in allowed_filetypes_no_attributes:
            new_index = allowed_filetypes_no_attributes.index(file["filename"].split(".")[-1])
            if index == -1:
                index = new_index
                filetype = allowed_filetypes_no_attributes[index]
            elif new_index != index:
                filetype = ""
                break
            count += 1
    return_data = {"count": count, "filetype": filetype}
    return return_data


def sanitize_folder_name(folder_name):
    valid_characters = re.sub(r'[<>:."/\\|?*]', "", folder_name)
    return valid_characters.strip()


RESOURCE_FORK_PATTERNS = ("@SynoResource", "@eaDir", "._")

def is_resource_fork(filename):
    """Returns True for Synology and macOS resource fork files that should never be downloaded."""
    bare = filename.split("\\")[-1]
    return any(bare.startswith(p) or bare.endswith(p) for p in RESOURCE_FORK_PATTERNS)


# File fields the matching/enqueue pipeline actually reads from cached peer
# directory listings: filename (matching, enqueue paths), size (enqueue), and
# the audio attributes consulted by filetype checks. Everything else slskd
# returns is dropped before caching to keep folder_cache small.
CACHED_FILE_FIELDS = ("filename", "size", "bitRate", "sampleRate", "bitDepth")

def slim_directory(directory):
    """
    Returns a slimmed copy of a slskd directory listing containing only the
    fields the rest of the pipeline reads. Peer libraries are large and
    folder_cache is held in memory for the whole run and persisted to disk,
    so unused fields are pure overhead.
    """
    return {
        "name": directory.get("name", ""),
        "files": [
            {k: f[k] for k in CACHED_FILE_FIELDS if k in f}
            for f in directory.get("files", [])
        ],
    }


def download_filter(allowed_filetype, directory):
    """
    Filters the directory listing from SLSKD using the filetype whitelist.
    If not using the whitelist it will only return the audio files of the allowed filetype.
    This is to prevent downloading m3u,cue,txt,jpg,etc. files that are sometimes stored in
    the same folders as the music files.
    Returns a new directory dict; the input is never mutated, so cached
    listings from folder_cache can be passed in directly.
    """
    logger.debug("download_filtering")
    # Always strip resource fork files regardless of download_filtering setting
    files = []
    for file in directory["files"]:
        if is_resource_fork(file["filename"]):
            logger.debug(f"Stripping resource fork file: {file['filename']}")
        else:
            files.append(file)
    if download_filtering:
        allowed_extensions = {allowed_filetype.split(" ")[0].lower()}
        if use_extension_whitelist:
            allowed_extensions.update(e.lower() for e in extensions_whitelist)
        logger.debug(f"Accepted extensions: {sorted(allowed_extensions)}")
        kept = []
        for file in files:
            if file["filename"].rsplit(".", 1)[-1].lower() in allowed_extensions:
                kept.append(file)
            else:
                logger.debug(f"Unwanted file: {file['filename']}")
        files = kept
    return {**directory, "files": files}


def is_blacklisted(title: str) -> bool:
    title_lower = title.lower()
    for word in title_blacklist:
        if word in title_lower:
            logger.info(f"Skipping {title} due to blacklisted word: {word}")
            return True
    return False


def filter_list(albums):
    # Album records are only ever read downstream, so the filtered list can
    # share the original dicts — no defensive copies needed.
    if enable_search_denylist:
        candidates = []
        denylist = load_search_denylist(denylist_file_path)
        for album in albums:
            if not is_search_denylisted(denylist, album["id"], max_search_failures):
                candidates.append(album)
            else:
                logger.info(
                    f"Skipping denylisted album: {album['artistName']} - {album['title']} (ID: {album['id']})")
    else:
        candidates = albums
    list_to_download = []
    for album in candidates:
        if is_blacklisted(album["title"]):
            logger.info(f"Skipping blacklisted album: {album['artistName']} - {album['title']} (ID: {album['id']})")
            continue
        list_to_download.append(album)
    if len(list_to_download) > 0:
        return list_to_download
    else:
        return None


# ===========================================================================
# File Type Verification
# ===========================================================================

def verify_filetype(file, allowed_filetype):
    current_filetype = file["filename"].split(".")[-1]
    bitdepth = None
    samplerate = None
    bitrate = None
    if "bitRate" in file:
        bitrate = file["bitRate"]
    if "sampleRate" in file:
        samplerate = file["sampleRate"]
    if "bitDepth" in file:
        bitdepth = file["bitDepth"]
    # Check if the types match up for the current files type and the current type from the config
    if current_filetype == allowed_filetype.split(" ")[0]:
        # Check if the current type from the config specifies other attributes than the filetype (bitrate etc)
        if " " in allowed_filetype:
            selected_attributes = allowed_filetype.split(" ")[1]
            # If it is a bitdepth/samplerate pair instead of a simple bitrate
            if "/" in selected_attributes:
                selected_bitdepth = selected_attributes.split("/")[0]
                try:
                    # round() rather than int() so float values like 88.2 * 1000
                    # don't truncate a hertz low due to IEEE-754 representation.
                    selected_samplerate = str(round(float(selected_attributes.split("/")[1]) * 1000))
                except (ValueError, IndexError):
                    logger.warning("Invalid samplerate in selected_attributes")
                    return False
                if bitdepth and samplerate:
                    return str(bitdepth) == str(selected_bitdepth) and str(samplerate) == str(selected_samplerate)
                else:
                    return False
            # If it is a bitrate
            else:
                selected_bitrate = selected_attributes
                if bitrate:
                    return str(bitrate) == str(selected_bitrate)
                else:
                    return False
        # If no bitrate or other info then it is a match so return true
        else:
            return True
    else:
        return False


# ===========================================================================
# SLSKD Interactions
# ===========================================================================

def cancel_and_delete(files):
    affected_dirs = set()
    for file in files:
        try:
            slskd.transfers.cancel_download(username=file["username"], id=file["id"])
        except Exception:
            logger.warning(f"Failed to cancel download {file['filename']} for {file['username']}", exc_info=True)
        delete_dir = file["file_dir"].split("\\")[-1]
        delete_path = os.path.join(slskd_download_dir, delete_dir)
        affected_dirs.add(delete_path)
        # Delete only the specific file we downloaded rather than rmtree-ing the
        # whole directory. Two different albums whose remote folders share the
        # same basename map to the same local path, so a blind rmtree could wipe
        # a co-located album's files.
        local_file = os.path.join(delete_path, file["filename"].split("\\")[-1])
        if os.path.exists(local_file):
            try:
                os.remove(local_file)
            except Exception:
                logger.warning(f"Failed to delete file {local_file}", exc_info=True)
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
      ("skip", None)      - HTTP 500 (peer-side path error); negative-cached
      ("broken", None)    - other error; user marked broken, abort this user
    """
    logger.info(f"User: {username} Folder: {file_dir} not in cache. Fetching from SLSKD")
    version_check = is_slskd_version_supported()
    try:
        if version_check:
            directory = slskd.users.directory(username=username, directory=file_dir)[0]
        else:
            directory = slskd.users.directory(username=username, directory=file_dir)
    except requests.exceptions.HTTPError as e:
        # SLSKD returns a 500 when it cannot parse or resolve a peer's directory
        # path (e.g. malformed paths like @@uvcff\...). This is a known peer-side
        # issue, not a connectivity problem, so skip this folder without marking
        # the user broken and without printing a full traceback.
        logger.warning(
            f'SLSKD returned HTTP {e.response.status_code} fetching directory '
            f'"{file_dir}" from "{username}" — skipping this folder.'
        )
        # Remember the failure so other albums listing this same peer dir
        # don't re-fetch it and trigger the same 500 over and over.
        with folder_cache_lock:
            failed_folders.add((username, file_dir))
        return "skip", None
    except Exception:
        logger.exception(f'Error getting directory from user: "{username}"')
        with folder_cache_lock:
            if username not in broken_user:
                broken_user.append(username)
        logger.debug(f"Updated broken users {broken_user}")
        return "broken", None
    # Slim before caching/matching: only the fields the pipeline reads
    # are kept, so the cache stays small in memory and on disk.
    directory = slim_directory(directory)
    with folder_cache_lock:
        # setdefault avoids a lost-update race where one thread resets
        # folder_cache[username] to {} after another has stored a dir.
        folder_cache.setdefault(username, {})[file_dir] = directory
    return "ok", directory


def get_or_fetch_directory(username, file_dir):
    """
    Return the slskd directory listing for (username, file_dir), fetching it once
    across all worker threads. Concurrent callers wanting the same folder coalesce
    onto a single network fetch via inflight_fetches rather than each issuing their
    own (which is what produced the repeated "not in cache" fetches per folder).

    Returns one of ("cached"|"ok", directory), ("skip", None), ("broken", None).
    """
    while True:
        with folder_cache_lock:
            cached = folder_cache.get(username, {}).get(file_dir)
            if cached is not None:
                return "cached", cached
            if (username, file_dir) in failed_folders:
                return "skip", None
            if username in broken_user:
                return "broken", None
            event = inflight_fetches.get((username, file_dir))
            if event is None:
                # No fetch in flight for this folder: claim it.
                event = threading.Event()
                inflight_fetches[(username, file_dir)] = event
                am_fetcher = True
            else:
                am_fetcher = False
        if am_fetcher:
            try:
                return _fetch_directory(username, file_dir)
            finally:
                # Wake waiters and clear the slot whether the fetch succeeded,
                # 500'd, or marked the user broken — the result is now recorded in
                # folder_cache / failed_folders / broken_user, so waiters re-read it.
                with folder_cache_lock:
                    inflight_fetches.pop((username, file_dir), None)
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


def check_for_match(tracks, allowed_filetype, file_dirs, username, album_title, prefilter_dirs=False):
    """
    Does the actual match checking on a single disk/album.

    prefilter_dirs (per-artist broad path only): skip folders whose name can't be
    this album before fetching them, to bound the directory-fetch fan-out.
    """
    logger.debug(f"Current broken users {broken_user}")
    with folder_cache_lock:
        if username in broken_user:
            return False, {}, ""
    for file_dir in file_dirs:
        if prefilter_dirs and not _dir_name_matches_album(file_dir, album_title):
            logger.debug(f"Pre-filter skip (name mismatch): {username} / {file_dir}")
            continue
        status, directory = get_or_fetch_directory(username, file_dir)
        if status == "broken":
            return False, {}, ""
        if status == "skip":
            # Folder already known-bad (500) or otherwise unusable; move on.
            continue
        if status == "cached":
            logger.debug(f"User: {username} Folder: {file_dir} in cache. Using cached value")
        # Cached directories are shared read-only: matching only reads them and
        # download_filter/try_enqueue copy rather than mutate, so no defensive
        # deepcopy is needed.
        track_num = len(tracks)
        tracks_info = album_track_num(directory)
        if tracks_info["count"] == track_num and tracks_info["filetype"] != "":
            if album_match(tracks, directory["files"], username, allowed_filetype, album_title):
                return True, directory, file_dir
            else:
                continue
    return False, {}, ""


def slskd_do_enqueue(username, files, file_dir):
    """
    Takes a list of files to download and returns a list of files that were successfully added to the download queue.
    It also adds to each file the details needed to track that specific file.
    After enqueue, any files SLSKD queued from the same directory that weren't in the requested
    list (e.g. .nfo, .jpg queued because SLSKD operates at directory level) are cancelled.
    """
    downloads = []
    try:
        enqueue = slskd.transfers.enqueue(username=username, files=files)
    except Exception:
        logger.debug("Enqueue failed", exc_info=True)
        return None
    if not enqueue:
        return None
    requested_filenames = {f["filename"] for f in files}
    # Poll for slskd to register the enqueued transfers rather than relying on a
    # single fixed sleep. Under parallel load slskd is slower to surface newly
    # enqueued downloads, and a one-shot sleep would frequently find nothing —
    # making a successful enqueue look like a failure and leaving the album
    # un-tracked. Poll until our directory shows up with at least one requested
    # file, or give up after a bounded wait.
    deadline = time.time() + 30
    target_dir = None
    while True:
        time.sleep(2)
        try:
            download_list = slskd.transfers.get_downloads(username=username)
        except Exception:
            logger.warning(f"Failed to get download status for {username} after enqueue", exc_info=True)
            if time.time() > deadline:
                return None
            continue
        target_dir = None
        for directory in download_list.get("directories", []):
            if directory["directory"] == file_dir:
                target_dir = directory
                break
        if target_dir is not None and any(
            f["filename"] in requested_filenames for f in target_dir["files"]
        ):
            break
        if time.time() > deadline:
            logger.warning(
                f"Enqueued files for {username} did not appear in slskd downloads "
                f"within timeout (dir: {file_dir}) — treating as failed enqueue."
            )
            return None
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
        else:
            # SLSKD queued this file but we didn't request it — cancel it
            logger.debug(f"Cancelling unrequested file: {slskd_file['filename']}")
            try:
                slskd.transfers.cancel_download(username=username, id=slskd_file["id"])
            except Exception:
                logger.debug(f"Could not cancel unrequested file: {slskd_file['filename']}", exc_info=True)
    return downloads


def slskd_download_status(downloads):
    """
    Takes a list of files and gets the status of each file and packs it into the file object.
    """
    ok = True
    for file in downloads:
        try:
            status = slskd.transfers.get_download(file["username"], file["id"])
            file["status"] = status
        except Exception:
            logger.exception(f"Error getting download status of {file['filename']}")
            file["status"] = None
            ok = False
    return ok


def downloads_all_done(downloads):
    """
    Checks the status of all the files in an album and returns a flag if all
    done as well as a list of files with errors to check (None if no errors).
    """
    all_done = True
    error_list = []
    for file in downloads:
        if file["status"] is not None:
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


# ===========================================================================
# Search & Enqueue
# ===========================================================================

def _throttle_search():
    """
    Enforce search_min_interval seconds between consecutive slskd search-creation
    calls across all worker threads. With parallel waves several workers may try
    to create searches at the same instant; pacing them here proactively avoids
    slskd's rate limit (429) instead of only reacting to it with backoff. A value
    of 0 (the default) disables the throttle. The wait is taken while holding
    search_throttle_lock so the gap is enforced globally, not per-thread.
    """
    global _last_search_time
    if not search_min_interval or search_min_interval <= 0:
        return
    with search_throttle_lock:
        wait = search_min_interval - (time.monotonic() - _last_search_time)
        if wait > 0:
            time.sleep(wait)
        _last_search_time = time.monotonic()


def _search_text_with_retry(**kwargs):
    """
    Create a slskd search, retrying on HTTP 429 (Too Many Requests).

    slskd (or a reverse proxy in front of it) rate-limits the search-creation
    endpoint. A 429 is transient and usually carries a Retry-After hint, so we
    back off and retry rather than letting it bubble up as a permanent search
    failure. That matters most in per-artist parallel mode: a wave fires several
    broad searches at once, and if one 429s and is treated as a miss, every album
    of that artist falls back to its own per-album search — bursting even more
    searches at the same already-overloaded endpoint and compounding the rate
    limiting. Backing off here keeps one transient 429 from cascading into a
    search storm.
    """
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        try:
            _throttle_search()
            return slskd.searches.search_text(**kwargs)
        except requests.exceptions.HTTPError as ex:
            response = getattr(ex, "response", None)
            status = getattr(response, "status_code", None)
            if status != 429 or attempt == max_attempts:
                raise
            # Honour Retry-After when slskd sends it; otherwise exponential
            # backoff capped at 30s. Add jitter so concurrent workers don't retry
            # in lockstep and immediately re-collide on the same rate-limit window.
            delay = None
            if response is not None:
                retry_after = response.headers.get("Retry-After")
                if retry_after is not None:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = None
            if delay is None:
                delay = min(2 ** attempt, 30)
            delay += random.uniform(0, 1)
            logger.warning(
                f"slskd rate-limited search creation (HTTP 429), attempt "
                f"{attempt}/{max_attempts}; backing off {delay:.1f}s"
            )
            time.sleep(delay)


def _run_search(query, *, search_timeout, file_limit=10000, response_limit=100, min_response_file_count=1, label="album"):
    """
    Run a single Soulseek search and return its raw responses list.

    Wraps the slskd search_text call, the settle sleep, the poll-to-"Completed"
    loop (with both deadlines and queued-state handling), the responses fetch,
    and the delete_searches cleanup. Returns the responses list, or None on
    timeout/failure/empty. Behaviour for the per-album path is identical to the
    original inline implementation; the broad per-artist path raises the limit
    params. `label` only flavours the opening log line ("album" vs "artist").
    """
    logger.info(f"Searching for {label}: {query}")
    search_start = time.time()
    try:
        search = _search_text_with_retry(
            searchText=query,
            searchTimeout=search_timeout,
            fileLimit=file_limit,
            filterResponses=True,
            maximumPeerQueueLength=config.getint("Search Settings", "maximum_peer_queue", fallback=50),
            minimumPeerUploadSpeed=config.getint("Search Settings", "minimum_peer_upload_speed", fallback=0),
            minimumResponseFileCount=min_response_file_count,
            responseLimit=response_limit,
        )
    except Exception:
        logger.exception(f"Failed to perform search via SLSKD: {query}")
        return None
    # Short settle before the first poll — slskd sometimes doesn't register the
    # search immediately after creation.
    time.sleep(2)
    search_timeout_ms = search_timeout
    # Wait for slskd to actually finish the search. A search progresses through
    # "Requested"/"Queued" -> "InProgress" -> a terminal state, which Soulseek.NET
    # always reports as "Completed, <reason>" (TimedOut, Errored, Cancelled,
    # ResponseLimitReached, FileLimitReached). slskd only runs a couple of network
    # searches at once; anything beyond that limit sits in the "Queued" state until
    # a slot frees up. The only safe terminal signal is "Completed" in the state —
    # so we keep polling on everything else (Queued/Requested/InProgress).
    #
    # Two deadlines: `poll_deadline` enforces slskd's own searchTimeout (plus grace)
    # but only once the search is actually active — while it's still queued behind
    # the concurrency limit we keep pushing it forward, since that wait isn't the
    # search timing out. `hard_deadline` is a last-resort cap so a permanently stuck
    # search can't pin a worker forever.
    grace_seconds = (search_timeout_ms / 1000) + 30
    poll_deadline = time.time() + grace_seconds
    hard_deadline = time.time() + grace_seconds + 1800
    state_obj = {}
    while True:
        try:
            state_obj = slskd.searches.state(search["id"], False)
            state = state_obj["state"]
        except Exception:
            # A transient read failure (e.g. search not registered yet) shouldn't
            # end the wait — keep polling until the deadline.
            logger.debug(f"Failed to read search state for {query}; retrying", exc_info=True)
            state = "InProgress"
            state_obj = {}
        if "Completed" in state:
            break
        if "InProgress" not in state:
            # Still queued/requested behind slskd's search concurrency limit; the
            # per-search timeout shouldn't run down while we're only waiting for a
            # slot, so defer it.
            poll_deadline = time.time() + grace_seconds
        if time.time() > poll_deadline or time.time() > hard_deadline:
            # The search overran our poll window. A popular broad query (e.g. the
            # per-artist artist-name search) can stay "InProgress" indefinitely as
            # responses keep trickling in, never self-completing. slskd does not
            # expose any responses while a search is InProgress — only once it
            # reaches a terminal state — so discarding here throws away the
            # hundreds of responses already gathered. Instead, stop the search to
            # force it terminal, then fall through to harvest what it collected.
            logger.info(
                f"Search exceeded the poll window (last state: {state}); stopping "
                f"to harvest partial results: {query}"
            )
            try:
                slskd.searches.stop(search["id"])
            except Exception:
                logger.debug(f"Failed to stop search {search['id']}", exc_info=True)
            # Wait briefly for slskd to finalize the search so its responses become
            # fetchable.
            stop_deadline = time.time() + 15
            while time.time() < stop_deadline:
                try:
                    state_obj = slskd.searches.state(search["id"], False)
                    state = state_obj["state"]
                except Exception:
                    state_obj = {}
                    state = "InProgress"
                if "Completed" in state:
                    break
                time.sleep(1)
            break
        time.sleep(1)
    # slskd flips a search to "Completed" before its matched responses are fully
    # available from the responses endpoint. For large searches (the broad
    # per-artist ones especially — hundreds of responses, thousands of files) an
    # immediate fetch returns an empty or partial list, which _run_search would
    # otherwise misread as "no results" and return None. If we got fewer than the
    # responseCount slskd reported in the state, give the payload a moment to
    # materialise, stopping as soon as it stops growing (filterResponses can
    # legitimately cap the final count below responseCount, so we can't simply
    # wait to reach it) or after a short deadline.
    expected = state_obj.get("responseCount", 0) if isinstance(state_obj, dict) else 0
    search_results = slskd.searches.search_responses(search["id"])
    if len(search_results) < expected:
        settle_deadline = time.time() + 10
        while time.time() < settle_deadline:
            time.sleep(1)
            refreshed = slskd.searches.search_responses(search["id"])
            if len(refreshed) <= len(search_results):
                break
            search_results = refreshed
            if len(search_results) >= expected:
                break
    logger.info(
        f"Search returned {len(search_results)} results "
        f"(final state: '{state}', waited {time.time() - search_start:.1f}s): {query}"
    )
    if delete_searches:
        try:
            slskd.searches.delete(search["id"])
            logger.debug(f"Deleted search: {search['id']}")
        except Exception:
            logger.warning(f"Failed to delete search {search['id']} from SLSKD", exc_info=True)
    if not len(search_results) > 0:
        return None
    return search_results


def _index_responses(search_results):
    """
    Build a fresh result index from a raw responses list, keyed by user and
    filetype: {username: {uploadSpeed, hasFreeUploadSlot, filetype: [dirs]}}.
    Mirrors the original search_for_album indexing loop and is result-source
    agnostic, so it serves both the per-album cache and the per-artist shared set.

    Upload-speed filtering (minimum_peer_upload_speed) is applied by slskd
    server-side in _run_search, so it is intentionally not repeated here. Users
    left with no directories matching a configured filetype/quality are pruned,
    so the retained index holds only users that can actually yield a candidate.
    """
    results = {}
    for result in search_results:
        username = result["username"]
        if username not in results:
            results[username] = {}
        results[username]["uploadSpeed"] = result.get("uploadSpeed", 0)
        results[username]["hasFreeUploadSlot"] = result.get("hasFreeUploadSlot", False)
        logger.debug(f"Caching and truncating results for user: {username}")
        init_files = result["files"]
        for file in init_files:
            file_dir = file["filename"].rsplit("\\", 1)[0]
            for allowed_filetype in allowed_filetypes:
                if verify_filetype(file, allowed_filetype):
                    # Per-filetype dirs are accumulated in a dict used as an ordered
                    # set: O(1) dedup (vs. the previous O(dirs) `not in list` scan,
                    # which was quadratic for users returning many directories on a
                    # broad search) while preserving first-seen order. Converted to a
                    # compact tuple below.
                    results[username].setdefault(allowed_filetype, {})[file_dir] = None
    # Convert the ordered-set dicts to tuples and drop users left with no directory
    # matching any configured filetype/quality: they keep only the
    # uploadSpeed/hasFreeUploadSlot stub, can never yield a candidate, and would
    # otherwise be iterated (and skipped) for every album.
    indexed_results = {}
    for username, indexed in results.items():
        filetypes = {
            allowed_filetype: tuple(indexed[allowed_filetype])
            for allowed_filetype in allowed_filetypes
            if allowed_filetype in indexed
        }
        if not filetypes:
            continue
        filetypes["uploadSpeed"] = indexed["uploadSpeed"]
        filetypes["hasFreeUploadSlot"] = indexed["hasFreeUploadSlot"]
        indexed_results[username] = filetypes
    return indexed_results


def _build_search_query(raw_query):
    """Apply the configured search_blacklist stripping and double-space cleanup."""
    query = raw_query
    original_query = query
    for word in search_blacklist:
        if word:
            pattern = re.compile(re.escape(word), re.IGNORECASE)
            query = pattern.sub("", query)
    # Clean up double spaces
    query = " ".join(query.split())
    if query != original_query:
        logger.info(f"Filtered search query: '{original_query}' -> '{query}'")
    return query


def search_for_album(album):
    album_title = album["title"]
    artist_name = album["artistName"]
    album_id = album["id"]
    if len(album_title) == 1:
        raw_query = artist_name + " " + album_title
    else:
        raw_query = artist_name + " " + album_title if config.getboolean("Search Settings", "album_prepend_artist", fallback=False) else album_title
    query = _build_search_query(raw_query)
    results = _run_search(query, search_timeout=config.getint("Search Settings", "search_timeout", fallback=5000))
    if results is None:
        return False
    search_cache[album_id] = _index_responses(results)
    return True


def search_for_artist(artist_name):
    """
    Run a single broad, artist-only search with raised result limits and return
    the indexed result set (the same shape as a search_cache entry). Returns None
    on timeout/failure/empty. Does NOT touch search_cache — the caller shares the
    returned dict across all of the artist's albums.
    """
    query = _build_search_query(artist_name)
    results = _run_search(
        query,
        search_timeout=artist_search_timeout,
        file_limit=artist_search_file_limit,
        response_limit=artist_search_response_limit,
        min_response_file_count=artist_search_min_response_file_count,
        label="artist",
    )
    if results is None:
        return None
    indexed = _index_responses(results)
    # The raw broad-search payload (the per-artist memory driver: up to
    # artist_search_response_limit responses x artist_search_file_limit file
    # dicts) is no longer needed once indexed down to directory strings. Drop it
    # and hint the allocator to release the pages now, before returning, so only
    # the small indexed dict is retained and RSS doesn't park at the per-search
    # high-water mark across the rest of the run.
    del results
    trim_memory()
    return indexed


def _release_reservations(usernames):
    """
    Release user_load slots that were reserved during candidate selection but
    whose enqueue ultimately failed (or whose multi-disk album was rolled back).
    """
    if not usernames:
        return
    with enqueue_lock:
        for username in usernames:
            user_load[username] = max(0, user_load.get(username, 0) - 1)


def try_enqueue(album, all_tracks, results, allowed_filetype, prefilter_dirs=False):
    """
    Single album match and enqueue.
    Collects all valid matches then picks the least-loaded user
    to distribute bandwidth across peers.
    """
    album_title = album["title"]
    artist_name = album["artistName"]
    candidates = []
    for username in results:
        if username in ignored_users:
            logger.debug(f"Skipping ignored user: {username}")
            continue
        if allowed_filetype not in results[username]:
            continue
        logger.debug(f"Parsing result from user: {username}")
        file_dirs = results[username][allowed_filetype]
        found, directory, file_dir = check_for_match(all_tracks, allowed_filetype, file_dirs, username, album_title, prefilter_dirs)
        if found:
            candidates.append((username, directory, file_dir))
    if not candidates:
        logger.debug(f"No candidates found for {artist_name} - {album_title}")
        return False, None
    logger.info(f"Found {len(candidates)} candidate(s) for {artist_name} - {album_title}")
    # Try candidates least-loaded first. The sort (which reads user_load) and the
    # load reservation (incrementing user_load) run together under enqueue_lock so
    # concurrent albums don't all select the same peer. The slow enqueue itself
    # runs outside the lock; a failed enqueue releases the reservation and the
    # next-best candidate is tried.
    # Sort key: current load (asc), free slot (free first), upload speed (fastest first), username (stable)
    remaining = list(candidates)
    while remaining:
        with enqueue_lock:
            remaining.sort(key=lambda c: (
                user_load.get(c[0], 0),
                not results[c[0]].get("hasFreeUploadSlot", False),
                -results[c[0]].get("uploadSpeed", 0),
                c[0],
            ))
            username, directory, file_dir = remaining.pop(0)
            user_load[username] = user_load.get(username, 0) + 1
        logger.info(
            f"Selecting least-loaded candidate: {username} (load now {user_load[username]}, "
            f"speed {results[username].get('uploadSpeed', 0)}, "
            f"free slot {results[username].get('hasFreeUploadSlot', False)})"
        )
        filtered = download_filter(allowed_filetype, directory)
        # Build the full remote paths on copies — the file dicts are shared
        # with folder_cache and must not be mutated.
        files = [dict(f, filename=file_dir + "\\" + f["filename"]) for f in filtered["files"]]
        try:
            downloads = slskd_do_enqueue(username=username, files=files, file_dir=file_dir)
            if downloads is not None and len(downloads) > 0:
                logger.info(f"Assigned to user: {username} (load now {user_load[username]})")
                return True, downloads
            else:
                _release_reservations([username])
                logger.info(
                    f"Failed to enqueue download to slskd for "
                    f"{artist_name} - {album_title} from {username}, trying next candidate..."
                )
        except Exception as e:
            _release_reservations([username])
            logger.warning(f"Exception enqueueing tracks: {e}")
            logger.info(
                f"Exception enqueueing download to slskd for "
                f"{artist_name} - {album_title} from {username}, trying next candidate..."
            )
    logger.info(f"All candidates exhausted for {artist_name} - {album_title}")
    return False, None


def try_multi_enqueue(album, results, allowed_filetype, prefilter_dirs=False):
    """
    Multi-disk/media path. Collects all valid per-disk candidates
    and assigns each disk to the least-loaded available user.
    """
    album_title = album["title"]
    artist_name = album["artistName"]
    media = album["media"]
    split_release = []
    for medium in media:
        disk = {
            "source": None,
            "tracks": medium["tracks"],
            "disk_no": medium["mediumNumber"],
            "disk_count": len(media),
        }
        split_release.append(disk)
    total = len(split_release)
    # Users reserved (user_load incremented) during assignment. Released if the
    # album fails to enqueue fully so a rolled-back album doesn't inflate load.
    reserved_users = []
    for disk in split_release:
        disk_candidates = []
        for username in results:
            if username in ignored_users:
                logger.debug(f"Skipping ignored user: {username}")
                continue
            if allowed_filetype not in results[username]:
                continue
            file_dirs = results[username][allowed_filetype]
            found, directory, file_dir = check_for_match(disk["tracks"], allowed_filetype, file_dirs, username, album_title, prefilter_dirs)
            if found:
                disk_candidates.append((username, directory, file_dir))
        if not disk_candidates:
            _release_reservations(reserved_users)
            return False, None
        # Sort + reserve under the lock so concurrent albums don't all pick the
        # same least-loaded peer for their disks.
        with enqueue_lock:
            disk_candidates.sort(key=lambda c: (
                user_load.get(c[0], 0),
                not results[c[0]].get("hasFreeUploadSlot", False),
                -results[c[0]].get("uploadSpeed", 0),
                c[0],
            ))
            username, directory, file_dir = disk_candidates[0]
            user_load[username] = user_load.get(username, 0) + 1
            reserved_users.append(username)
        directory = download_filter(allowed_filetype, directory)
        disk["source"] = (username, directory, file_dir)
        logger.info(
            f"Disk {disk['disk_no']}: {len(disk_candidates)} candidate(s), "
            f"assigned to least-loaded user: {username} (load now {user_load[username]}, "
            f"speed {results[username].get('uploadSpeed', 0)}, "
            f"free slot {results[username].get('hasFreeUploadSlot', False)})"
        )
    # All disks have a source — enqueue them
    all_downloads = []
    enqueued = 0
    for disk in split_release:
        username, directory, file_dir = disk["source"]
        # Build the full remote paths on copies — the file dicts are shared
        # with folder_cache and must not be mutated.
        files = [dict(f, filename=file_dir + "\\" + f["filename"]) for f in directory["files"]]
        try:
            downloads = slskd_do_enqueue(username=username, files=files, file_dir=file_dir)
            if downloads is not None and len(downloads) > 0:
                for file in downloads:
                    file["disk_no"] = disk["disk_no"]
                    file["disk_count"] = disk["disk_count"]
                all_downloads.extend(downloads)
                enqueued += 1
            else:
                logger.info(
                    f"Failed to enqueue download to slskd for "
                    f"{artist_name} - {album_title} from {username}"
                )
                if len(all_downloads) > 0:
                    cancel_and_delete(all_downloads)
                _release_reservations(reserved_users)
                return False, None
        except Exception:
            logger.exception("Exception enqueueing tracks")
            logger.info(
                f"Exception enqueueing download to slskd for "
                f"{artist_name} - {album_title} from {username}"
            )
            if len(all_downloads) > 0:
                cancel_and_delete(all_downloads)
            _release_reservations(reserved_users)
            return False, None
    if enqueued == total:
        return True, all_downloads
    else:
        if len(all_downloads) > 0:
            cancel_and_delete(all_downloads)
        _release_reservations(reserved_users)
        return False, None


def find_download(album, grab_list, results=None):
    """
    Main loop over search results and user directories. Tries the single-album
    path first; falls back to the multi-disk path if the album has more than
    one medium.

    `results` defaults to the album's own search_cache entry (per-album path);
    the per-artist path passes a shared result set so a broad-matched album never
    creates a search_cache entry.
    """
    album_id = album["id"]
    # results passed in == per-artist broad shared set; None == this album's own
    # per-album search cache. Only the broad set needs the directory-name
    # pre-filter: it holds every artist-mentioning folder, whereas the per-album
    # cache is already narrowed by the album-specific search query.
    prefilter_dirs = results is not None
    results = search_cache[album_id] if results is None else results
    media = album["media"]
    # Flatten all tracks from all media for the single-album path
    all_tracks = [track for medium in media for track in medium["tracks"]]
    for allowed_filetype in allowed_filetypes:
        logger.info(f"Checking for Quality: {allowed_filetype}")
        found, downloads = try_enqueue(album, all_tracks, results, allowed_filetype, prefilter_dirs)
        if not found and len(media) > 1:
            found, downloads = try_multi_enqueue(album, results, allowed_filetype, prefilter_dirs)
        if found:
            grab_list[album_id] = {
                "files": downloads,
                "filetype": allowed_filetype,
                "title": album["title"],
                "artist": album["artistName"],
                # releaseDate may be absent or null for some Discogsr records;
                # fall back to an empty year rather than crashing the whole run.
                "year": (album.get("releaseDate") or "")[0:4],
                "release_type": album.get("release_type", "Album"),
            }
            return True
    logger.info(f"No valid match found for {album['title']} - {album['artistName']}")
    return False


def search_and_queue(albums):
    grab_list = {}
    failed_grab = []
    failed_search = []

    if per_artist_search:
        return _search_and_queue_per_artist(albums, grab_list, failed_search, failed_grab)

    if search_workers <= 1:
        # Original sequential behavior: search and enqueue interleaved per album.
        for album in albums:
            if search_for_album(album):
                if not find_download(album, grab_list):
                    failed_grab.append(album)
            else:
                # Account for (and possibly remove) the album right away so a
                # restart mid-cycle won't re-search it.
                handle_search_failure(album)
                failed_search.append(album)
        return grab_list, failed_search, failed_grab

    # Parallel path: each worker runs the full search -> match -> enqueue pipeline
    # for a single album, mirroring the sequential per-album flow. This keeps
    # downloads starting as soon as an album matches instead of deferring all
    # matching until every search finishes. Shared state is safe: search_for_album
    # writes only its own search_cache[album_id] key; find_download's folder_cache
    # /broken_user and user_load access is guarded by folder_cache_lock and
    # enqueue_lock; grab_list is written per-album_id (distinct keys, GIL-safe).
    # The failed_* lists are appended here on the main thread as futures
    # complete, so they're never mutated concurrently from workers.
    logger.info(f"Processing albums with {search_workers} parallel workers")

    def process_album(album):
        try:
            if not search_for_album(album):
                # Account for (and possibly remove) the album right away so a
                # restart mid-cycle won't re-search it. Thread-safe.
                handle_search_failure(album)
                return "failed_search", album
            if find_download(album, grab_list):
                return "queued", album
            return "failed_grab", album
        except Exception:
            # A crashed worker must not abort the batch; record it and continue.
            logger.exception(
                f"Worker crashed processing {album['artistName']} - {album['title']}"
            )
            return "failed_grab", album

    with ThreadPoolExecutor(max_workers=search_workers) as executor:
        # as_completed rather than executor.map: map yields in submission
        # order, so one slow album would delay failure accounting for every
        # album behind it. process_album catches its own exceptions, so
        # result() never raises here.
        futures = [executor.submit(process_album, album) for album in albums]
        for future in as_completed(futures):
            outcome, album = future.result()
            if outcome == "failed_search":
                failed_search.append(album)
            elif outcome == "failed_grab":
                failed_grab.append(album)
    return grab_list, failed_search, failed_grab


def _search_and_queue_per_artist(albums, grab_list, failed_search, failed_grab):
    """
    Hybrid per-artist search (opt-in via per_artist_search). Group wanted albums
    by artist; for artists with >= artist_search_min_albums wanted albums run one
    broad search and match every album against the shared result set, falling
    back to the per-album search for any album not matched. Smaller groups go
    straight to the per-album path.

    The per-album fallback mirrors the non-per-artist behaviour exactly, so recall
    is never worse than today.
    """

    # Capture-rate instrumentation. Counts, for broad-eligible albums only, how
    # often the single broad artist search actually contained the album (a "hit",
    # no per-album search needed) vs. how often the album fell back to a per-album
    # search (a "miss"). This is the metric that decides whether per-artist mode
    # pays off for a given library: a broad search only beats per-album when it
    # produces more hits than it costs searches. Guarded by a lock because
    # _process_album runs in worker threads under search_workers > 1.
    stats = {"broad_hit": 0, "broad_miss": 0, "no_broad_set": 0,
             "fallback_recovered": 0, "fallback_failed": 0}
    stats_lock = threading.Lock()

    def _bump(key):
        with stats_lock:
            stats[key] += 1

    def _per_album_fallback(album):
        # Today's exact per-album flow: search, match, account for failures.
        if search_for_album(album):
            if find_download(album, grab_list):
                return "queued"
            return "failed_grab"
        # Account for (and possibly remove) the album right away so a restart
        # mid-cycle won't re-search it. Thread-safe.
        handle_search_failure(album)
        return "failed_search"

    def _process_album(album, shared_results):
        # Matched in the broad pass — no extra per-album search. find_download
        # only reads `shared_results`, so it is safe to share across the artist's
        # albums concurrently.
        if shared_results is not None and find_download(album, grab_list, shared_results):
            _bump("broad_hit")
            return "queued"
        # Broad miss (or no broad results): fall back to the per-album search.
        if shared_results is None:
            _bump("no_broad_set")
        _bump("broad_miss")
        outcome = _per_album_fallback(album)
        _bump("fallback_recovered" if outcome == "queued" else "fallback_failed")
        return outcome

    # Preserve wanted-list order while grouping by artist.
    groups = {}
    for album in albums:
        groups.setdefault(album["artistName"], []).append(album)

    # Broad-eligible: enough wanted albums to justify a broad search even if it
    # misses (each miss still costs a fallback per-album search). Direct: smaller
    # groups that skip the broad search entirely.
    broad_groups = {}
    direct_groups = {}
    for artist, group_albums in groups.items():
        if len(group_albums) >= artist_search_min_albums:
            broad_groups[artist] = group_albums
        else:
            direct_groups[artist] = group_albums

    def _record(outcome, album):
        if outcome == "failed_search":
            failed_search.append(album)
        elif outcome == "failed_grab":
            failed_grab.append(album)

    def _log_capture_summary():
        # Reports the broad-search capture rate and the net search economics vs.
        # pure per-album mode. Called on the main thread after all album work for
        # the run has completed, so reads of `stats` need no lock.
        broad_albums = stats["broad_hit"] + stats["broad_miss"]
        if broad_albums == 0:
            # No broad-eligible artists this run — nothing to report.
            return
        broad_searches = len(broad_groups)
        direct_albums = sum(len(g) for g in direct_groups.values())
        hit_pct = 100.0 * stats["broad_hit"] / broad_albums
        # Each broad-eligible album that missed, plus every direct (small-group)
        # album, costs one per-album search. Broad hits cost none (they reuse the
        # shared set). The broad searches themselves cost one each.
        per_album_searches = stats["broad_miss"] + direct_albums
        total_searches = broad_searches + per_album_searches
        total_albums = broad_albums + direct_albums
        # Pure per-album mode would run exactly one search per album.
        net = total_albums - total_searches
        if net > 0:
            verdict = f"saved {net} search(es)"
        elif net < 0:
            verdict = f"cost {-net} extra search(es)"
        else:
            verdict = "broke even"
        no_set = (f", {stats['no_broad_set']} had no usable broad result set"
                  if stats["no_broad_set"] else "")
        logger.info(
            f"Per-artist capture: {stats['broad_hit']}/{broad_albums} broad-eligible "
            f"album(s) matched the broad search ({hit_pct:.1f}%) across {broad_searches} "
            f"artist search(es); {stats['broad_miss']} fell back to per-album "
            f"({stats['fallback_recovered']} then found, {stats['fallback_failed']} not "
            f"found{no_set})."
        )
        if direct_albums:
            logger.info(
                f"Per-artist: {direct_albums} album(s) in small groups "
                f"(< artist_search_min_albums) used per-album search directly."
            )
        logger.info(
            f"Per-artist search economics: {broad_searches} broad + {per_album_searches} "
            f"per-album = {total_searches} search(es) this run, vs {total_albums} in pure "
            f"per-album mode — {verdict}."
        )

    if search_workers <= 1:
        # Sequential: iterate groups in order. A broad-eligible group runs one
        # artist search, then matches each album against the shared dict (which is
        # released when the group finishes). Direct groups go straight to the
        # per-album fallback.
        for artist, group_albums in groups.items():
            if artist in broad_groups:
                try:
                    shared = search_for_artist(artist)
                except Exception:
                    # A crashed broad search must not abort the run; treat it as a
                    # miss so every album of the artist falls back per-album (same
                    # as the parallel phase-1 handling below).
                    logger.exception(f"Broad search failed for artist: {artist}")
                    shared = None
                for album in group_albums:
                    _record(_process_album(album, shared), album)
            else:
                for album in group_albums:
                    _record(_per_album_fallback(album), album)
        _log_capture_summary()
        return grab_list, failed_search, failed_grab

    # Parallel, memory-bounded waves. A single flat two-phase pool would maximize
    # album parallelism but has to hold *every* artist's indexed result set from
    # the moment its broad search finishes until the whole run ends — with broad,
    # extensive discographies that retained set, not the transient payload, is the
    # RAM driver. Instead we process broad artists in waves of
    # broad_search_concurrency: run the wave's broad searches, drain all of their
    # albums through the flat per-album pool, then drop the wave's result sets
    # before the next wave. Peak retained memory is bounded to ~one wave of result
    # sets (matching the raw-payload bound), and because the old design was already
    # strictly two-phase (album work never overlapped broad searches) total
    # throughput is unchanged — only the first download starts sooner.
    #
    # Thread-safety (unchanged): search_for_artist returns a fresh dict and touches
    # no shared mutable state; a wave's shared dict is read-only during matching;
    # fallback search_for_album writes only its own search_cache[id];
    # user_load/folder_cache/broken_user stay lock-guarded; grab_list is keyed per
    # album_id; failed_* are appended on the main thread.
    logger.info(f"Processing albums per-artist with {search_workers} parallel workers")

    def _run_album_pool(tasks):
        # tasks: list of (album, shared_results, is_broad). One small task per album
        # across the full search_workers pool; matching only reads shared_results,
        # so albums of the same artist run concurrently safely. A single huge artist
        # can't pin the pool because each album is its own task.
        def process_album(album, shared_results, broad):
            try:
                if broad:
                    return _process_album(album, shared_results), album
                return _per_album_fallback(album), album
            except Exception:
                # A crashed worker must not abort the batch; record it and continue.
                logger.exception(
                    f"Worker crashed processing {album['artistName']} - {album['title']}"
                )
                return "failed_grab", album

        with ThreadPoolExecutor(max_workers=search_workers) as executor:
            futures = [
                executor.submit(process_album, album, shared, broad)
                for album, shared, broad in tasks
            ]
            for future in as_completed(futures):
                outcome, album = future.result()
                _record(outcome, album)

    broad_artists = list(broad_groups)
    # Effective concurrency is min(search_workers, broad_search_concurrency): the
    # broad phase shares the same worker budget as the album phase, and running
    # more concurrent broad searches than search_workers would exceed the
    # documented bound and inflate the in-flight raw-payload peak this wave size is
    # meant to cap. Clamped to >= 1 so a wave always makes progress.
    wave_size = max(1, min(search_workers, broad_search_concurrency))
    if broad_artists:
        wave_count = (len(broad_artists) + wave_size - 1) // wave_size
        logger.info(
            f"Running {len(broad_artists)} broad artist search(es) in "
            f"{wave_count} wave(s) of up to {wave_size}"
        )
    for i in range(0, len(broad_artists), wave_size):
        wave = broad_artists[i:i + wave_size]
        # Phase 1 (this wave): broad searches. Concurrency is already capped at
        # wave_size, so each in-flight raw payload is bounded too.
        wave_results = {}
        with ThreadPoolExecutor(max_workers=wave_size) as executor:
            broad_futures = {
                executor.submit(search_for_artist, artist): artist
                for artist in wave
            }
            for future in as_completed(broad_futures):
                artist = broad_futures[future]
                try:
                    wave_results[artist] = future.result()
                except Exception:
                    # A crashed broad search must not abort the batch; treat it as
                    # a miss so every album of the artist falls back per-album.
                    logger.exception(f"Worker crashed running broad search for artist: {artist}")
                    wave_results[artist] = None
        # Phase 2 (this wave): drain every album of the wave's artists through the
        # flat pool, then release the wave's result sets before the next wave.
        tasks = [
            (album, wave_results.get(artist), True)
            for artist in wave
            for album in broad_groups[artist]
        ]
        _run_album_pool(tasks)
        del tasks
        wave_results.clear()
        trim_memory()

    # Direct (non-broad) groups carry no shared result set, so they have no
    # retained-memory cost; run them all through one final flat pool.
    direct_tasks = [
        (album, None, False)
        for group_albums in direct_groups.values()
        for album in group_albums
    ]
    if direct_tasks:
        _run_album_pool(direct_tasks)

    _log_capture_summary()
    return grab_list, failed_search, failed_grab


# ===========================================================================
# Import & Post-Download Processing
# ===========================================================================

def _failed_entry_from_album_data(album_data):
    """Build a minimal failed_grab-shaped dict (id/title/artistName) from in-flight album_data."""
    return {
        "id": album_data["album_id"],
        "title": album_data["title"],
        "artistName": album_data["artist"],
    }


def move_files_to_import_folder(album_data, import_folder_fullpath, failed_grab):
    """
    Moves all album files into the staging import folder.
    Returns (rm_dirs, success). On failure, rolls back all moved files and cleans up.
    """
    rm_dirs = []
    moved_files_history = []
    for file in album_data["files"]:
        file_folder = file["file_dir"].split("\\")[-1]
        filename = file["filename"].split("\\")[-1]
        src_folder = os.path.join(slskd_download_dir, file_folder)
        if src_folder not in rm_dirs:
            rm_dirs.append(src_folder)
        src_file = os.path.join(src_folder, filename)
        if "disk_no" in file and "disk_count" in file and file["disk_count"] > 1:
            filename = f"Disk {file['disk_no']} - {filename}"
        dst_file = os.path.join(import_folder_fullpath, filename)
        file["import_path"] = dst_file
        try:
            shutil.move(src_file, dst_file)
            moved_files_history.append((src_file, dst_file))
        except FileNotFoundError:
            # Source file is missing — most likely already moved by an external
            # tool (e.g. beets). Log a clean warning and skip this file so the
            # rest of the album can still be imported normally.
            logger.warning(
                f"Source file not found, skipping (may have been imported externally): {src_file}"
            )
            continue
        except Exception:
            logger.exception(f"Failed to move: {file['filename']} to staging folder. Rolling back...")
            for src, dst in reversed(moved_files_history):
                try:
                    shutil.move(dst, src)
                except Exception:
                    logger.exception(f"Critical failure during rollback: could not move {dst} back to {src}")
            try:
                os.rmdir(import_folder_fullpath)
            except OSError:
                logger.warning(f"Could not remove staging directory {import_folder_fullpath}")
            failed_grab.append(_failed_entry_from_album_data(album_data))
            return rm_dirs, False
    return rm_dirs, True


def cleanup_source_dirs(rm_dirs, import_folder_fullpath):
    """Removes source directories after a successful file move, skipping non-empty ones."""
    for rm_dir in rm_dirs:
        if not rm_dir == import_folder_fullpath:
            try:
                os.rmdir(rm_dir)
            except OSError:
                logger.warning(f"Skipping removal of {rm_dir} because it's not empty.")


def write_audio_tags(album_data):
    """Writes album-level metadata tags to all audio files in the import folder."""
    audio_extension = album_data["filetype"].split(" ")[0]
    for file in album_data["files"]:
        if not file["import_path"].lower().endswith(f".{audio_extension}"):
            logger.debug(f"Skipping tag writing for non-audio file: {file['import_path']}")
            continue
        try:
            song = music_tag.load_file(file["import_path"])
            if "disk_no" in file:
                song["discnumber"] = file["disk_no"]
                song["totaldiscs"] = file["disk_count"]
            song["albumartist"] = album_data["artist"]
            song["album"] = album_data["title"]
            song.save()
        except Exception:
            logger.exception(f"Error writing tags for: {file['import_path']}")


def process_completed_album(album_data, failed_grab):
    release_type = album_data.get("release_type", "Album")
    folder_name = album_data["artist"] + " - " + album_data["title"]
    # Year may be blank when the source record had no releaseDate — skip the
    # empty "()" segment in that case.
    if album_data["year"]:
        folder_name += " (" + album_data["year"] + ")"
    if release_type and release_type != "Album":
        folder_name += f" [{release_type}]"
    import_folder_name = sanitize_folder_name(folder_name)
    import_folder_fullpath = os.path.join(slskd_download_dir, import_folder_name)
    album_data["import_folder"] = import_folder_fullpath
    os.makedirs(import_folder_fullpath, exist_ok=True)
    rm_dirs, move_ok = move_files_to_import_folder(album_data, import_folder_fullpath, failed_grab)
    if not move_ok:
        return
    cleanup_source_dirs(rm_dirs, import_folder_fullpath)
    write_audio_tags(album_data)
    logger.info(
        f"Staged for import: {album_data['artist']} - {album_data['title']} "
        f"({release_type}) at {import_folder_fullpath}"
    )
    delete_from_wanted(album_data["album_id"])


# ===========================================================================
# Download Monitoring
# ===========================================================================

def classify_album_state(album_entry):
    """
    Classifies the current download state of an album into one of three states:
    - "not_started": no file has any bytes transferred and none is InProgress.
      The album is queued locally or remotely. Defer to the next run.
    - "downloading": at least one InProgress file is transferring bytes faster
      than stalled_speed_threshold, or the stall poll counter hasn't been
      exceeded yet. Keep monitoring.
    - "stalled": all InProgress files have transferred bytes slower than
      stalled_speed_threshold for stalled_speed_polls consecutive poll cycles.
      Cancel and remove the album.
    Progress is measured as the delta of bytesTransferred between poll cycles
    (tracked via "last_bytes"/"last_bytes_time" on each file) rather than
    slskd's averageSpeed, which is a lifetime average: a download that started
    fast and then froze keeps a high averageSpeed forever and would never be
    flagged as stalled.
    The stall counter ("stall_polls") is stored directly on album_entry and
    incremented each poll cycle where no file is making sufficient progress.
    It is reset to zero as soon as any file is making progress. The first
    sighting of an InProgress file only records a baseline — no judgement is
    made until a second sample exists.
    """
    files = album_entry["files"]
    # Determine whether any file has progressed beyond being purely queued.
    # A file counts as "started" if it has transferred bytes, is InProgress, or
    # has reached a terminal "Completed, ..." state. The terminal case matters
    # for failures that never transfer a byte — most importantly "Completed,
    # Rejected", where a peer denies the queue request before any transfer. Such
    # files have bytesTransferred == 0 and are not InProgress, so without the
    # terminal check the album would be misclassified as "not_started" and the
    # monitor loop would defer it forever, never running the rejection / error
    # handlers (and never blocking a repeatedly-rejecting user).
    any_started = any(
        f.get("status") and (
            f["status"].get("bytesTransferred", 0) > 0
            or "InProgress" in f["status"].get("state", "")
            or "Completed" in f["status"].get("state", "")
        )
        for f in files
    )
    if not any_started:
        return "not_started"
    # Check whether any InProgress file is making sufficient progress
    in_progress_files = [
        f for f in files
        if f.get("status") and "InProgress" in f["status"].get("state", "")
    ]
    if not in_progress_files:
        # All files are either done or in a terminal state — not stalled, let
        # the normal completion/error handlers deal with it
        return "downloading"
    now = time.time()
    any_measurable = False
    making_progress = False
    for f in in_progress_files:
        bytes_now = f["status"].get("bytesTransferred", 0)
        last_bytes = f.get("last_bytes")
        last_time = f.get("last_bytes_time")
        f["last_bytes"] = bytes_now
        f["last_bytes_time"] = now
        if last_bytes is None or last_time is None:
            # First sighting of this file in progress — baseline recorded,
            # nothing to compare against yet.
            continue
        any_measurable = True
        elapsed = max(now - last_time, 1e-9)
        if (bytes_now - last_bytes) / elapsed >= stalled_speed_threshold:
            making_progress = True
    if not any_measurable:
        # Can't judge progress until a second sample exists; leave the stall
        # counter untouched either way.
        return "downloading"
    if making_progress:
        album_entry["stall_polls"] = 0
        return "downloading"
    album_entry["stall_polls"] = album_entry.get("stall_polls", 0) + 1
    if album_entry["stall_polls"] >= stalled_speed_polls:
        return "stalled"
    logger.debug(
        f"Slow/stalled poll {album_entry['stall_polls']}/{stalled_speed_polls} "
        f"for: {album_entry['title']} - {album_entry['artist']}"
    )
    return "downloading"


def monitor_downloads(grab_list, failed_grab):
    save_grab_list(grab_list_file_path, grab_list)
    import_threads = []
    failed_grab_lock = threading.Lock()

    def threaded_import(album_data):
        # Only touches album_data (already removed from grab_list) and failed_grab.
        # It must never read or serialize grab_list — that stays exclusively on the
        # main thread so its nested dicts are never mutated mid-serialization.
        thread_failed = []
        process_completed_album(album_data, thread_failed)
        if thread_failed:
            with failed_grab_lock:
                failed_grab.extend(thread_failed)

    def delete_album(reason):
        cancel_and_delete(grab_list[album_id]["files"])
        logger.info(f"{reason} Album: {grab_list[album_id]['title']} Artist: {grab_list[album_id]['artist']}")
        failed_grab.append({
            "id": album_id,
            "title": grab_list[album_id]["title"],
            "artistName": grab_list[album_id]["artist"],
        })
        del grab_list[album_id]
        save_grab_list(grab_list_file_path, grab_list)

    def handle_cancelled_or_aborted(file, problems):
        """
        Removes the cancelled/aborted file from tracking so it stops re-appearing
        each poll cycle. Deletes the whole album only if every file was cancelled.
        Returns True if the album was deleted and the outer loop should break.
        """
        if len(problems) == len(grab_list[album_id]["files"]):
            delete_album("Failed grab of")
            return True
        logger.info(f"Download cancelled/aborted, removing file from tracking: {file['filename']}")
        grab_list[album_id]["files"] = [
            f for f in grab_list[album_id]["files"] if f["filename"] != file["filename"]
        ]
        return False

    def handle_timed_out_or_errored(file, problems):
        """
        Retries the file up to 5 times before giving up. Uses a non-blocking
        30s back-off: on first detection the file is given a "retry_after"
        timestamp and we return immediately so the monitor loop keeps polling
        every other album. The actual requeue happens on a later poll cycle once
        the back-off has elapsed.
        Returns True if the album was deleted and the outer loop should break.
        """
        if len(problems) == len(grab_list[album_id]["files"]):
            delete_album("Failed grab of")
            return True
        for download_file in grab_list[album_id]["files"]:
            if file["filename"] == download_file["filename"]:
                now = time.time()
                # First time we see this error: schedule a delayed requeue
                # instead of blocking the whole loop with a sleep.
                if "retry_after" not in download_file:
                    download_file["retry_after"] = now + 30
                    logger.info(f"Download error, scheduling requeue in 30s: {file['filename']}")
                    return False
                # Back-off not elapsed yet — leave it for a future poll cycle.
                if now < download_file["retry_after"]:
                    return False
                # Back-off elapsed: perform the requeue now.
                del download_file["retry_after"]
                if "retry" not in download_file:
                    download_file["retry"] = 0
                download_file["retry"] += 1
                if download_file["retry"] < 5:
                    size = file["size"]
                    data_dict = [{"filename": file["filename"], "size": size}]
                    logger.info(
                        f"Download error (attempt {download_file['retry']}/5). Requeue file: {file['filename']}")
                    requeue = slskd_do_enqueue(
                        file["username"],
                        data_dict,
                        file["file_dir"],
                    )
                    if requeue is not None:
                        download_file["id"] = requeue[0]["id"]
                        _ = slskd_download_status(grab_list[album_id]["files"])
                    else:
                        delete_album("Failed grab of")
                        return True
                else:
                    delete_album("Failed grab of")
                    return True
        return False

    def handle_rejected(file, problems):
        """
        On any rejection, immediately increments the rejecting user's rejection count
        and blocks them if the threshold is reached. Then deletes the album so it will
        be re-searched on the next run and a different user can be tried.
        Returns True always — a rejection always ends monitoring of this album.
        """
        rejecting_user = file["username"]
        # Drop rejections that have aged out of the decay window, then record this
        # one. The effective tally is the number of recent timestamps.
        recent = prune_old_rejections(user_rejections.get(rejecting_user, []), rejection_decay_hours)
        recent.append(datetime.now().strftime(REJECTION_TS_FORMAT))
        user_rejections[rejecting_user] = recent
        rejection_count = len(recent)
        # Persist immediately so the tally survives across runs (and a mid-run
        # crash) rather than only living in memory for this invocation.
        save_rejections(rejections_path, user_rejections)
        logger.info(
            f"User {rejecting_user} rejected a download "
            f"({rejection_count}/{max_user_rejections}): {file['filename']}"
        )
        if rejection_count >= max_user_rejections:
            if rejecting_user not in ignored_users:
                ignored_users.append(rejecting_user)
                save_rejected_users(
                    rejected_users_path,
                    load_rejected_users(rejected_users_path) + [rejecting_user]
                )
                logger.warning(
                    f"User {rejecting_user} has been auto-added to ignored_users "
                    f"after {rejection_count} rejected download(s)"
                )
        delete_album("Rejected download, re-queuing for next search run:")
        return True

    poll_count = 0
    while True:
        # Heap freed by completed imports and status polling otherwise stays
        # resident for the rest of this (potentially hours-long) loop; trim it
        # back to the OS every ~5 minutes of polling.
        poll_count += 1
        if poll_count % 60 == 0:
            trim_memory()
        # Whether any album classified as "downloading" this cycle and is still
        # being tracked after its handlers ran. classify_album_state mutates the
        # stall counter as a side effect, so it must be called exactly once per
        # album per cycle — re-classifying for the exit check would double-count
        # stall polls (halving the effective stall window) and could detect a
        # stall without running the cancellation path.
        any_downloading = False
        for album_id in list(grab_list.keys()):
            if not slskd_download_status(grab_list[album_id]["files"]):
                continue
            album_done, problems = downloads_all_done(grab_list[album_id]["files"])
            state = classify_album_state(grab_list[album_id])
            if state == "not_started":
                logger.debug(
                    f"Album not yet started, deferring: "
                    f"{grab_list[album_id]['title']} - {grab_list[album_id]['artist']}"
                )
                continue
            if state == "stalled":
                delete_album("Stalled (no transfer progress) for")
                continue
            # state == "downloading": handle problems or completion normally
            if problems is not None:
                logger.debug(f"Download problems detected for album_id: {album_id}")
                for file in problems:
                    logger.debug(f"Checking {file['filename']}")
                    match file["status"]["state"]:
                        case ("Completed, Cancelled" | "Completed, Aborted"):
                            if handle_cancelled_or_aborted(file, problems):
                                break
                        case ("Completed, TimedOut" | "Completed, Errored"):
                            if handle_timed_out_or_errored(file, problems):
                                break
                        case "Completed, Rejected":
                            if handle_rejected(file, problems):
                                break
            else:
                if album_done:
                    album_data = grab_list[album_id]
                    album_data["album_id"] = album_id
                    logger.info(f"Completed download of Album: {album_data['title']} Artist: {album_data['artist']}")
                    del grab_list[album_id]
                    save_grab_list(grab_list_file_path, grab_list)
                    t = threading.Thread(
                        target=threaded_import,
                        args=(album_data,),
                        daemon=True
                    )
                    t.start()
                    import_threads.append(t)
            # Deleted/imported albums are gone from grab_list by now; anything
            # still tracked here was "downloading" and needs another cycle.
            if album_id in grab_list:
                any_downloading = True
        # Exit once no album is actively downloading.
        # not_started albums that survived are persisted to grab_list.json
        # below and will be resumed on the next run.
        if not any_downloading:
            if grab_list:
                logger.info(
                    f"{len(grab_list)} album(s) deferred (queued but not yet started) — "
                    "persisting for next run."
                )
                save_grab_list(grab_list_file_path, grab_list)
            break
        time.sleep(5)
    logger.info(f"All downloads complete. Waiting for {len(import_threads)} import(s) to finish...")
    for t in import_threads:
        t.join()
    logger.info("All imports complete.")
    if import_threads:
        try:
            slskd.transfers.remove_completed_downloads()
            logger.info("Removed completed downloads from SLSKD.")
        except Exception:
            logger.warning("Failed to remove completed downloads from SLSKD.", exc_info=True)


def grab_most_wanted(albums):
    """
    This is the "main loop" that calls all the functions to do all the work.
    Basic flow per item is as follows:
    Perform coarse search -> check search results for a match -> enqueue download.
    After that has happened for all downloads it shifts to monitoring:
    Monitor download, perform retries and/or requeues.
    When all completed, files are staged in slskd_download_dir for an external
    importer (e.g. beets) to pick up.
    Successful albums are deleted from discogsr's wanted list at staging time.
    Search failures are accounted for and removed immediately (see
    handle_search_failure) so a mid-cycle restart won't re-search them. Download
    failures are deleted from discogsr here only when remove_wanted_on_failure is
    set AND (denylist disabled OR the album has hit max_search_failures).
    """
    grab_list, failed_search, failed_grab = search_and_queue(albums)
    # The search phase churns through large search-response payloads that are
    # garbage by now; release them before the (potentially hours-long)
    # monitoring phase pins the high-water mark as resident memory.
    trim_memory()
    log_grab_summary(grab_list, failed_grab)
    logger.info(f"Waiting for downloads... monitor at: {''.join([slskd_host_url, slskd_url_base, 'downloads'])}")
    monitor_downloads(grab_list, failed_grab)
    failed_grab = deduplicate_failed_grab(failed_grab)
    log_failures(failed_search, failed_grab)
    # Search failures were already handled (denylist + wanted removal) the instant
    # they happened in search_and_queue, so only download failures remain to
    # process here. grab_list successes are still cleared from the denylist.
    if enable_search_denylist:
        update_denylist_from_results(failed_grab, grab_list)
    if remove_wanted_on_failure and len(failed_grab) > 0:
        purge_failed_from_wanted(failed_grab)
    return len(failed_search) + len(failed_grab)


def reset_failure_list():
    """
    Truncates failure_list.txt at the start of a process run so it reflects only
    the current invocation. Both handle_search_failure (during the search phase)
    and purge_failed_from_wanted (for download failures) append to it as failures
    occur, so it must be cleared up front rather than overwritten at the end.
    """
    try:
        open(failure_file_path, "w").close()
    except IOError as ex:
        logger.warning(f"Could not reset failure list at {failure_file_path}: {ex}")


def handle_search_failure(album):
    """
    Accounts for a failed search the instant it happens instead of deferring to
    the end-of-run purge. This makes a mid-cycle stop/start safe: an album we've
    already given up on this run won't be fetched and re-searched again.

    Increments the album's denylist failure count immediately and removes it from
    discogsr's wanted list right away — but only once it has reached
    max_search_failures (or whenever the denylist is disabled), so a single
    transient failure still won't permanently drop an album when the denylist is
    on. Thread-safe; safe to call from parallel search workers.
    """
    with search_failure_lock:
        should_delete = remove_wanted_on_failure
        if enable_search_denylist:
            denylist = load_search_denylist(denylist_file_path)
            update_search_denylist(denylist, album["id"], False)
            save_search_denylist(denylist_file_path, denylist)
            if should_delete:
                should_delete = is_search_denylisted(denylist, album["id"], max_search_failures)
            else:
                logger.info(
                    f"Search failed for album {album['id']}; left in discogsr wanted list "
                    f"(remove_wanted_on_failure is off)"
                )
        if should_delete and delete_from_wanted(album["id"]):
            with open(failure_file_path, "a") as f:
                f.write(f"{album['artistName']} - {album['title']}\n")


def purge_failed_from_wanted(all_failed):
    """
    Deletes failed albums from discogsr's wanted list. If the denylist is
    enabled, only deletes albums that have now hit max_search_failures —
    a single transient failure won't permanently drop an album.
    Writes a record of every DELETE'd album to failure_list.txt.
    """
    if enable_search_denylist:
        denylist = load_search_denylist(denylist_file_path)
        to_delete = [
            album for album in all_failed
            if is_search_denylisted(denylist, album["id"], max_search_failures)
        ]
        if len(to_delete) < len(all_failed):
            logger.info(
                f"{len(all_failed) - len(to_delete)} failure(s) below max_search_failures "
                f"threshold — leaving in discogsr wanted list for retry"
            )
    else:
        to_delete = all_failed
    if not to_delete:
        return
    deleted = []
    for album in to_delete:
        if delete_from_wanted(album["id"]):
            deleted.append(album)
    if deleted:
        # Append: the failure list is reset once per run (reset_failure_list) and
        # search failures may already have written entries earlier in the cycle.
        with open(failure_file_path, "a") as f:
            for album in deleted:
                f.write(f"{album['artistName']} - {album['title']}\n")
        logger.info(f"Removed {len(deleted)} failed album(s) from discogsr wanted list; record written to {failure_file_path}")


def log_grab_summary(grab_list, failed_grab):
    """Logs the queued downloads and initial failed grabs after search_and_queue."""
    total_albums = len(grab_list)
    logger.info(f"Total downloads queued: {total_albums}")
    for album_id in grab_list:
        logger.info(f"Album: {grab_list[album_id]['title']} Artist: {grab_list[album_id]['artist']}")
    logger.info(f"Failed to find in search: {len(failed_grab)}")
    for album in failed_grab:
        logger.info(f"Album: {album['title']} Artist: {album['artistName']}")


def deduplicate_failed_grab(failed_grab):
    """Removes duplicate albums from failed_grab by album ID."""
    seen_ids = set()
    unique_failed_grab = []
    for album in failed_grab:
        if album["id"] not in seen_ids:
            seen_ids.add(album["id"])
            unique_failed_grab.append(album)
    if len(unique_failed_grab) != len(failed_grab):
        logger.info(f"Deduplicated failed_grab from {len(failed_grab)} to {len(unique_failed_grab)} entries")
    return unique_failed_grab


def log_failures(failed_search, failed_grab):
    """Logs all search and download failures."""
    for album in failed_search:
        logger.info(f"Search failed for Album: {album['title']} - Artist: {album['artistName']}")
    for album in failed_grab:
        logger.info(f"Download failed for Album: {album['title']} - Artist: {album['artistName']}")


def update_denylist_from_results(all_failed, grab_list):
    """Updates and saves the search denylist based on this run's successes and failures."""
    denylist = load_search_denylist(denylist_file_path)
    for album in all_failed:
        update_search_denylist(denylist, album["id"], False)
    for album_id in grab_list:
        update_search_denylist(denylist, album_id, True)
    save_search_denylist(denylist_file_path, denylist)


# ===========================================================================
# Discogsr Wanted Records
# ===========================================================================

def delete_from_wanted(album_id):
    """
    Removes an album from discogsr's wanted list. Never raises — a discogsr
    blip should not crash the run. Returns True on success, False otherwise.
    """
    url = discogsr_host_url.rstrip("/") + f"/albums/{album_id}/wanted"
    try:
        response = requests.delete(url, timeout=10)
        response.raise_for_status()
        logger.info(f"Removed album {album_id} from discogsr wanted list")
        return True
    except requests.exceptions.RequestException as ex:
        logger.warning(f"Failed to remove album {album_id} from discogsr wanted list: {ex}")
        return False


def get_records() -> list:
    """
    Fetches the full wanted list from discogsr. The endpoint returns the
    entire list in a single JSON response with no pagination; if max_albums_per_run
    is configured we truncate the result locally.
    """
    url = discogsr_host_url.rstrip("/") + "/wanted"
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        records = response.json()
    except requests.exceptions.RequestException as ex:
        logger.error(f"Failed to fetch wanted records from discogsr at {url}: {ex}")
        return []
    except ValueError as ex:
        logger.error(f"Discogsr returned invalid JSON from {url}: {ex}")
        return []
    if not isinstance(records, list):
        logger.error(f"Discogsr returned unexpected payload type {type(records).__name__}; expected list")
        return []
    logger.info(f"Fetched {len(records)} wanted record(s) from discogsr")
    if max_albums_per_run > 0 and len(records) > max_albums_per_run:
        logger.info(f"Truncating to first {max_albums_per_run} record(s) per max_albums_per_run setting")
        records = records[:max_albums_per_run]
    return records


# ===========================================================================
# Persistence (Denylist, Rejected Users, Folder Cache, Grab List)
# ===========================================================================

def load_search_denylist(file_path):
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as file:
            return json.load(file)
    except (json.JSONDecodeError, IOError) as ex:
        logger.warning(f"Error loading search denylist: {ex}. Starting with empty denylist.")
        return {}


def save_search_denylist(file_path, denylist):
    try:
        with open(file_path, "w") as file:
            json.dump(denylist, file, indent=2)
    except IOError as ex:
        logger.error(f"Error saving search denylist: {ex}")


def is_search_denylisted(denylist, album_id, max_failures):
    album_key = str(album_id)
    if album_key in denylist:
        return denylist[album_key]["failures"] >= max_failures
    return False


def update_search_denylist(denylist, album_id, success):
    album_key = str(album_id)
    current_datetime = datetime.now()
    current_datetime_str = current_datetime.strftime("%Y-%m-%dT%H:%M:%S")
    if success:
        if album_key in denylist:
            logger.info("Removing album from denylist: %s", denylist[album_key]["album_id"])
            del denylist[album_key]
    else:
        if album_key in denylist:
            denylist[album_key]["failures"] += 1
            denylist[album_key]["last_attempt"] = current_datetime_str
            logger.info(f"Incremented denylist failures for album {album_key} (now {denylist[album_key]['failures']})")
        else:
            logger.info(f"Adding album to denylist: {album_key}")
            denylist[album_key] = {
                "failures": 1,
                "last_attempt": current_datetime_str,
                "album_id": album_id,
            }


def load_rejected_users(file_path):
    if not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "r") as f:
            return [line.strip() for line in f if line.strip()]
    except IOError as ex:
        logger.warning(f"Error loading rejected users: {ex}")
        return []


def save_rejected_users(file_path, users):
    try:
        with open(file_path, "w") as f:
            for user in users:
                f.write(f"{user}\n")
    except IOError as ex:
        logger.error(f"Error saving rejected users: {ex}")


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


def load_rejections(file_path, decay_hours):
    """
    Loads the persisted per-user rejection timestamps so a user's tally
    accumulates across runs rather than resetting each invocation, while old
    rejections outside the decay window age out. Returns {} on a missing/corrupt
    file. Each value is a list of ISO timestamps; an int value from the older
    countonly format is accepted and treated as that many rejections "now".
    """
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as f:
            data = json.load(f)
    except (json.JSONDecodeError, IOError) as ex:
        logger.warning(f"Error loading rejections: {ex}. Starting with no rejections.")
        return {}
    if not isinstance(data, dict):
        logger.warning("Rejections file had unexpected shape; starting with no rejections.")
        return {}
    rejections = {}
    expired = 0
    for user, value in data.items():
        # Backward compatibility with the earlier count-only format.
        if isinstance(value, int):
            now = datetime.now().strftime(REJECTION_TS_FORMAT)
            value = [now] * value
        if not isinstance(value, list):
            logger.warning(f"Ignoring malformed rejection entry for user {user!r}: {value!r}")
            continue
        kept = prune_old_rejections(value, decay_hours)
        if kept:
            rejections[user] = kept
        elif value:
            expired += 1
    if expired:
        logger.info(f"Rejections: aged out all entries for {expired} user(s) outside the decay window")
    return rejections


def save_rejections(file_path, rejections):
    try:
        with open(file_path, "w") as f:
            json.dump(rejections, f, indent=2)
    except IOError as ex:
        logger.error(f"Error saving rejections: {ex}")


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


def load_folder_cache(file_path, ttl_hours=24, max_folders=5000):
    """
    Loads the persisted folder cache from disk, discarding any entries
    older than ttl_hours to prevent stale peer directory data building up.
    """
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, IOError) as ex:
        logger.warning(f"Error loading folder cache: {ex}. Starting with empty cache.")
        return {}
    cutoff = datetime.now().timestamp() - (ttl_hours * 3600)
    cleaned = {}
    expired = 0
    for username, folders in raw.items():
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
    cleaned = cap_folder_cache(cleaned, max_folders)
    logger.info(f"Loaded folder cache with {len(cleaned)} user entr(ies)")
    return cleaned


def save_folder_cache(file_path, cache, max_folders=5000):
    """
    Saves the folder cache to disk, injecting a cached_at timestamp into each
    entry that doesn't have one yet so TTL can be enforced on the next load.
    Entries loaded from a previous run keep their original timestamp —
    re-stamping them here would reset the TTL on every save, so entries on a
    regularly-scheduled instance would never expire.
    """
    try:
        stamped = {}
        now = datetime.now().timestamp()
        for username, folders in cache.items():
            stamped[username] = {}
            for folder, data in folders.items():
                entry = dict(data)
                entry.setdefault("cached_at", now)
                stamped[username][folder] = entry
        stamped = cap_folder_cache(stamped, max_folders)
        with open(file_path, "w") as f:
            json.dump(stamped, f, indent=2)
        logger.info(f"Saved folder cache with {len(stamped)} user entr(ies)")
    except IOError as ex:
        logger.error(f"Error saving folder cache: {ex}")


def save_grab_list(file_path, grab_list):
    try:
        with open(file_path, "w") as f:
            json.dump(grab_list, f, indent=2)
    except IOError as ex:
        logger.error(f"Error saving grab list: {ex}")


def load_grab_list(file_path):
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r") as f:
            raw = json.load(f)
        # JSON keys are always strings; coerce album IDs back to int to match
        # what the Lidarr API and the rest of the code expect
        return {int(k): v for k, v in raw.items()}
    except (json.JSONDecodeError, IOError, ValueError) as ex:
        logger.warning(f"Error loading grab list: {ex}. Starting with empty grab list.")
        return {}


# ===========================================================================
# Utilities
# ===========================================================================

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
    if os.path.exists(lock_file_path):
        try:
            with open(lock_file_path, "r") as f:
                pid = int(f.read().strip())
        except (ValueError, IOError):
            pid = None
        if _pid_running(pid):
            return False
        logger.info(f"Removing stale lock file (process {pid} is not running).")
    with open(lock_file_path, "w") as f:
        f.write(str(os.getpid()))
    return True


def slskd_version_check(version, target="0.22.2"):
    def parse(v):
        parts = []
        for component in v.split(".")[:3]:
            # Strip anything non-numeric (handles "0.22.2-rc1", "0.22.2+build", etc.)
            digits = re.match(r"\d+", component)
            parts.append(int(digits.group()) if digits else 0)
        # Pad to 3 components in case of short versions like "0.22"
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)
    try:
        return parse(version) > parse(target)
    except Exception:
        return False


def is_slskd_version_supported():
    """
    Returns whether the connected slskd is newer than 0.22.2, memoizing the
    result so the version endpoint is only queried once per run. The directory
    API response shape changed after 0.22.2, so callers use this to decide
    whether to index into the result.
    """
    global slskd_version_supported
    if slskd_version_supported is None:
        version = slskd.application.version()
        slskd_version_supported = slskd_version_check(version)
        if not slskd_version_supported:
            logger.info(
                f"Error checking slskd version number: {version}. Version check > 0.22.2: "
                f"{slskd_version_supported}. This would most likely be fixed by updating your slskd."
            )
    return slskd_version_supported


def setup_logging(config):
    if "Logging" in config:
        valid_keys = {"level", "format", "datefmt", "filename", "filemode"}
        log_config = {k: v for k, v in config["Logging"].items() if k in valid_keys}
    else:
        log_config = DEFAULT_LOGGING_CONF
    logging.basicConfig(**log_config)


# ===========================================================================
# Startup: Argument Parsing, Config & Settings Loading
# ===========================================================================

def parse_args():
    """Parse and return command-line arguments."""
    parser = argparse.ArgumentParser(
        description="""Soularr reads all of your "wanted" albums from discogsr and downloads them using Slskd"""
    )
    default_data_directory = os.getcwd()
    if is_docker():
        default_data_directory = "/data"
    parser.add_argument(
        "-c", "--config-dir",
        default=default_data_directory,
        const=default_data_directory,
        nargs="?",
        type=str,
        help="Config directory (default: %(default)s)",
    )
    parser.add_argument(
        "-v", "--var-dir",
        default=default_data_directory,
        const=default_data_directory,
        nargs="?",
        type=str,
        help="Var directory (default: %(default)s)",
    )
    parser.add_argument(
        "--no-lock-file",
        action="store_false",
        dest="lock_file",
        default=True,
        help="Disable lock file creation",
    )
    return parser.parse_args()


def setup_file_paths(args):
    """Set all global file path variables derived from the parsed args."""
    global lock_file_path, config_file_path, failure_file_path
    global denylist_file_path, rejected_users_path, rejections_path
    global folder_cache_path, grab_list_file_path
    lock_file_path = os.path.join(args.var_dir, ".soularr.lock")
    config_file_path = os.path.join(args.config_dir, "config.ini")
    failure_file_path = os.path.join(args.var_dir, "failure_list.txt")
    denylist_file_path = os.path.join(args.var_dir, "search_denylist.json")
    rejected_users_path = os.path.join(args.var_dir, "rejected_users.txt")
    rejections_path = os.path.join(args.var_dir, "rejections.json")
    folder_cache_path = os.path.join(args.var_dir, "folder_cache.json")
    grab_list_file_path = os.path.join(args.var_dir, "grab_list.json")


def load_and_validate_config():
    """
    Reads config.ini from disk. Logs a helpful error and exits if the file is missing.
    Returns the populated ConfigParser object on success.
    """
    cfg = configparser.ConfigParser(interpolation=EnvInterpolation())
    if os.path.exists(config_file_path):
        cfg.read(config_file_path)
        return cfg
    if is_docker():
        logger.error(
            'Config file does not exist! Please mount "/data" and place your "config.ini" file there. '
            'Alternatively, pass `--config-dir /directory/of/your/liking` as post arguments to store the config somewhere else.'
        )
    else:
        logger.error(
            "Config file does not exist! Please place it in the working directory. "
            "Alternatively, pass `--config-dir /directory/of/your/liking` as post arguments to store the config somewhere else."
        )
    logger.error("See: https://github.com/mrusse/soularr/blob/main/config.ini for an example config file.")
    if os.path.exists(lock_file_path) and not is_docker():
        os.remove(lock_file_path)
    # Non-zero so schedulers (cron/systemd/healthchecks) see the failure.
    sys.exit(1)


def load_settings(cfg):
    """Read all user-facing settings from the config into global variables."""
    global slskd_api_key, slskd_download_dir
    global slskd_host_url, discogsr_host_url
    global stalled_speed_threshold, stalled_speed_polls
    global delete_searches, slskd_url_base, ignored_users, max_user_rejections
    global search_blacklist, title_blacklist, download_filtering
    global use_extension_whitelist, extensions_whitelist
    global minimum_match_ratio, max_albums_per_run, remove_wanted_on_failure
    global enable_search_denylist, max_search_failures
    global allowed_filetypes, config, search_workers, rejection_decay_hours, search_min_interval
    global per_artist_search, artist_search_min_albums, artist_search_response_limit, broad_search_concurrency
    global artist_search_file_limit, artist_search_timeout, artist_search_min_response_file_count

    config = cfg

    slskd_api_key = cfg["Slskd"]["api_key"]
    slskd_download_dir = cfg["Slskd"]["download_dir"]
    slskd_host_url = cfg["Slskd"]["host_url"]
    discogsr_host_url = cfg["Discogsr"]["host_url"]
    # Minimum transfer speed (bytes/sec) a file must maintain between poll
    # cycles — measured from bytesTransferred deltas — to not count as stalled.
    # Default: 100 bytes/sec — anything slower counts as no progress.
    stalled_speed_threshold = cfg.getint("Slskd", "stalled_speed_threshold", fallback=100)
    # Number of consecutive poll cycles all InProgress files must be below
    # stalled_speed_threshold before the album is declared stalled and cancelled.
    # At the 5-second poll interval, the default of 12 means ~60 seconds of no progress.
    stalled_speed_polls = cfg.getint("Slskd", "stalled_speed_polls", fallback=12)
    delete_searches = cfg.getboolean("Slskd", "delete_searches", fallback=True)
    slskd_url_base = cfg.get("Slskd", "url_base", fallback="/")

    raw_ignored = cfg.get("Search Settings", "ignored_users", fallback="").split(",")
    persisted_rejected = load_rejected_users(rejected_users_path)
    ignored_users = [u for u in list(set(raw_ignored + persisted_rejected)) if u]
    if persisted_rejected:
        logger.info(f"Loaded {len(persisted_rejected)} previously rejected user(s): {persisted_rejected}")

    max_user_rejections = cfg.getint("Search Settings", "max_user_rejections", fallback=3)
    # How long (in hours) a rejection counts toward max_user_rejections before it
    # ages out. 0 disables decay (rejections accumulate forever). Default: 7 days.
    rejection_decay_hours = cfg.getint("Search Settings", "rejection_decay_hours", fallback=168)
    search_blacklist = [w.strip() for w in cfg.get("Search Settings", "search_blacklist", fallback="").split(",") if w.strip()]
    title_blacklist = [w.strip().lower() for w in cfg.get("Search Settings", "title_blacklist", fallback="").split(",") if w.strip()]
    download_filtering = cfg.getboolean("Download Settings", "download_filtering", fallback=False)
    use_extension_whitelist = cfg.getboolean("Download Settings", "use_extension_whitelist", fallback=False)
    extensions_whitelist = [e.strip() for e in cfg.get("Download Settings", "extensions_whitelist", fallback="txt,jpg").split(",") if e.strip()]
    minimum_match_ratio = cfg.getfloat("Search Settings", "minimum_filename_match_ratio", fallback=0.5)
    # Cap on how many wanted records we'll process per run (0 = unlimited).
    # Discogsr returns the full list in one response, so this just caps locally.
    max_albums_per_run = cfg.getint("Search Settings", "max_albums_per_run", fallback=0)
    remove_wanted_on_failure = cfg.getboolean("Search Settings", "remove_wanted_on_failure", fallback=True)
    enable_search_denylist = cfg.getboolean("Search Settings", "enable_search_denylist", fallback=False)
    max_search_failures = cfg.getint("Search Settings", "max_search_failures", fallback=3)
    # Number of album searches to run concurrently. 1 = original sequential behavior.
    # Clamp to >= 1 so a bad/zero/negative config value can't disable searching.
    search_workers = max(1, cfg.getint("Search Settings", "search_workers", fallback=1))
    # Minimum seconds enforced between consecutive slskd search-creation calls,
    # across all workers, to proactively avoid slskd's search-endpoint rate limit
    # (429). 0 (the default) disables the throttle. Floored at 0 so a negative
    # value can't be read as "wait forever". Useful with search_workers > 1 /
    # per-artist waves when slskd or a fronting proxy rate-limits searches.
    search_min_interval = max(0.0, cfg.getfloat("Search Settings", "search_min_interval", fallback=0.0))
    # Opt-in hybrid per-artist search. When False, behaviour is identical to the
    # per-album search path. When True, artists with at least
    # artist_search_min_albums wanted albums get one broad artist search (with the
    # raised limits below) shared across all of their albums, falling back to the
    # per-album search for any album the broad pass misses.
    per_artist_search = cfg.getboolean("Search Settings", "per_artist_search", fallback=False)
    # Cap on simultaneous broad artist searches. Each in-flight broad search holds
    # a full raw response payload in RAM (the per-artist memory driver), so this
    # bounds peak memory to ~this many payloads independently of search_workers,
    # letting artist_search_file_limit stay high. Clamped to >= 1; the effective
    # value is min(search_workers, broad_search_concurrency).
    broad_search_concurrency = max(1, cfg.getint("Search Settings", "broad_search_concurrency", fallback=2))
    # Clamp to >= 2: a value below 2 makes every single-album artist "broad
    # eligible", so each such album pays a broad artist search AND a per-album
    # fallback on a miss — a guaranteed double search that defeats the feature.
    artist_search_min_albums = max(2, cfg.getint("Search Settings", "artist_search_min_albums", fallback=3))
    artist_search_response_limit = cfg.getint("Search Settings", "artist_search_response_limit", fallback=250)
    # artist_search_file_limit is the memory driver for broad searches: more files
    # held per response = more RAM, especially in the parallel two-phase path.
    artist_search_file_limit = cfg.getint("Search Settings", "artist_search_file_limit", fallback=50000)
    artist_search_timeout = cfg.getint("Search Settings", "artist_search_timeout", fallback=60000)
    artist_search_min_response_file_count = cfg.getint("Search Settings", "artist_search_min_response_file_count", fallback=1)

    raw_filetypes = cfg.get("Search Settings", "allowed_filetypes", fallback="flac,mp3")
    allowed_filetypes = [f.strip() for f in raw_filetypes.split(",") if f.strip()]


def initialize_runtime_state(cfg):
    """Reset in-memory caches and load the persisted folder cache."""
    global search_cache, broken_user, user_load, user_rejections, folder_cache
    global folder_cache_max_folders, failed_folders, inflight_fetches
    search_cache = {}
    failed_folders = set()
    inflight_fetches = {}
    broken_user = []
    user_load = {}
    # Persisted across runs so a user's rejection tally accumulates over time
    # rather than resetting every invocation; entries outside the decay window
    # are pruned on load so old rejections age out.
    user_rejections = load_rejections(rejections_path, rejection_decay_hours)
    # Total folder entries kept across all users (0 = unlimited). Full peer
    # directory listings are heavy, so this bounds memory regardless of TTL.
    folder_cache_max_folders = cfg.getint("Slskd", "folder_cache_max_folders", fallback=5000)
    folder_cache = load_folder_cache(
        folder_cache_path,
        ttl_hours=cfg.getint("Slskd", "folder_cache_ttl_hours", fallback=24),
        max_folders=folder_cache_max_folders,
    )
    # Parsing a large cache spikes the heap well past its steady-state size;
    # hand the freed pages back so RSS reflects what's actually live.
    trim_memory()


def initialize_api_clients():
    """Configure the thread-local SLSKD client proxy with the connection settings."""
    slskd.configure(host=slskd_host_url, api_key=slskd_api_key, url_base=slskd_url_base)


def resume_in_progress_downloads():
    """
    If a grab_list was persisted from a previous run, resume monitoring those
    downloads before starting a new search cycle.
    """
    persisted_grab_list = load_grab_list(grab_list_file_path)
    if not persisted_grab_list:
        return
    logger.info(f"Resuming {len(persisted_grab_list)} in-progress download(s) from previous run")
    resume_failed = []
    monitor_downloads(persisted_grab_list, resume_failed)
    if os.path.exists(grab_list_file_path):
        os.remove(grab_list_file_path)
    # Record failures from the resumed run the same way a normal cycle does, so
    # they aren't silently dropped (denylist accounting + optional wanted purge).
    resume_failed = deduplicate_failed_grab(resume_failed)
    if resume_failed:
        log_failures([], resume_failed)
        if enable_search_denylist:
            denylist = load_search_denylist(denylist_file_path)
            for album in resume_failed:
                update_search_denylist(denylist, album["id"], False)
            save_search_denylist(denylist_file_path, denylist)
        if remove_wanted_on_failure:
            purge_failed_from_wanted(resume_failed)


def collect_wanted_records():
    """Fetch the wanted records from discogsr."""
    return get_records()


def run_grab_cycle(wanted_records):
    """Filter the wanted list then run the full search-download-import cycle."""
    filtered = filter_list(wanted_records)
    if filtered is None:
        logger.info("No releases wanted that aren't on the deny list and/or blacklisted")
        return 0
    return grab_most_wanted(filtered)


def report_final_results(failed_count):
    """Log the final outcome message after a grab cycle completes."""
    if failed_count == 0:
        logger.info("Soularr finished. Exiting...")
    elif remove_wanted_on_failure:
        logger.info(
            f'{failed_count}: releases failed to find a match in the search results. '
            f'View "{failure_file_path}" for the list of failed albums.'
        )
    else:
        logger.info(f"{failed_count}: releases failed to find a match in the search results and are still wanted.")


# ===========================================================================
# Entry Point
# ===========================================================================

def main():
    folder_cache_loaded = False
    lock_acquired = False

    args = parse_args()
    setup_file_paths(args)

    if not is_docker() and args.lock_file:
        if not acquire_lock_file():
            logger.info("Soularr instance is already running.")
            sys.exit(1)
        lock_acquired = True

    try:
        cfg = load_and_validate_config()
        setup_logging(cfg)
        load_settings(cfg)
        initialize_runtime_state(cfg)
        folder_cache_loaded = True
        initialize_api_clients()

        try:
            # Clear last run's failure record up front: failures are now appended
            # as they happen (search failures immediately, download failures at the
            # end), covering both the resume and the new cycle in one invocation.
            reset_failure_list()
            resume_in_progress_downloads()
            wanted_records = collect_wanted_records()
            if len(wanted_records) > 0:
                failed_count = run_grab_cycle(wanted_records)
                report_final_results(failed_count)
            else:
                logger.info("No releases wanted. Exiting...")
        except Exception:
            # Lock file and folder cache are handled by the outer finally.
            # Non-zero so schedulers (cron/systemd/healthchecks) see the failure.
            logger.exception("Fatal error! Exiting...")
            sys.exit(1)

    finally:
        if folder_cache_loaded:
            save_folder_cache(folder_cache_path, folder_cache, max_folders=folder_cache_max_folders)
        # Only remove a lock this process actually acquired — a --no-lock-file
        # run must not delete the lock of a concurrently running instance.
        if lock_acquired and os.path.exists(lock_file_path):
            os.remove(lock_file_path)


if __name__ == "__main__":
    main()
    