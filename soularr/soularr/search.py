"""
Search & enqueue: running Soulseek searches (per-album and broad per-artist),
indexing responses, selecting least-loaded peers, and enqueueing downloads.
"""
import re
import time
import random
import threading
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

import soularr

logger = logging.getLogger("soularr")


def _throttle_search():
    """
    Enforce search_min_interval seconds between consecutive slskd search-creation
    calls across all worker threads. With parallel waves several workers may try
    to create searches at the same instant; pacing them here proactively avoids
    slskd's rate limit (429) instead of only reacting to it with backoff. A value
    of 0 (the default) disables the throttle. The wait is taken while holding
    search_throttle_lock so the gap is enforced globally, not per-thread.
    """
    if not soularr.search_min_interval or soularr.search_min_interval <= 0:
        return
    with soularr.search_throttle_lock:
        wait = soularr.search_min_interval - (time.monotonic() - soularr._last_search_time)
        if wait > 0:
            time.sleep(wait)
        soularr._last_search_time = time.monotonic()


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
            soularr._throttle_search()
            return soularr.slskd.searches.search_text(**kwargs)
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


# After slskd reports a search terminal with responseCount > 0, how long to wait
# for the responses endpoint to serve them: SETTLE_SECONDS once any have arrived
# (stop when they stop growing), SERVE_WAIT_SECONDS while none has.
SETTLE_SECONDS = 10
SERVE_WAIT_SECONDS = 30


def _run_search(query, *, search_timeout, file_limit=10000, response_limit=100, min_response_file_count=1, label="album"):
    """
    Run a single Soulseek search and return its raw responses list.

    Wraps the slskd search_text call, the settle sleep, the poll-to-"Completed"
    loop (with both deadlines and queued-state handling), the responses fetch,
    and the delete_searches cleanup. Returns the responses list, or None when the
    search genuinely found nothing. Behaviour for the per-album path is identical
    to the original inline implementation; the broad per-artist path raises the
    limit params. `label` only flavours the opening log line ("album" vs "artist").

    Raises SearchDisrupted when the slskd interaction was cut short, because the
    caller treats None as "this album has no results" and acts on it. The rule:
    an EMPTY harvest is evidence about the album only if slskd confirmed the
    search reached a terminal state and nothing failed while fetching its
    responses. A non-empty harvest is always usable — partial results are still
    real results, which is what the overrun path below deliberately salvages.
    """
    # A query can come back empty (e.g. an album title made up entirely of
    # search_blacklist words, stripped to nothing by _build_search_query).
    # slskd would reject or wildly over-match an empty-text search, so treat it
    # as a failed search rather than issuing it.
    if not query or not query.strip():
        logger.warning(f"Skipping {label} search: empty query after filtering")
        return None
    logger.info(f"Searching for {label}: {query}")
    search_start = time.time()
    try:
        search = soularr._search_text_with_retry(
            searchText=query,
            searchTimeout=search_timeout,
            fileLimit=file_limit,
            filterResponses=True,
            maximumPeerQueueLength=soularr.config.getint("Search Settings", "maximum_peer_queue", fallback=50),
            minimumPeerUploadSpeed=soularr.config.getint("Search Settings", "minimum_peer_upload_speed", fallback=0),
            minimumResponseFileCount=min_response_file_count,
            responseLimit=response_limit,
        )
    except Exception as ex:
        # No search was ever created, so there is nothing to conclude about the
        # album — including when slskd is up and rejected the request. Treated as
        # a disruption rather than a miss: nothing about a failure to ASK is
        # evidence about the answer.
        logger.exception(f"Failed to perform search via SLSKD: {query}")
        raise soularr.SearchDisrupted(f"could not create the search for {query}") from ex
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
    # Did slskd ever confirm the search reached a terminal state? A read failure on
    # its own means nothing (slskd often hasn't registered the search on the first
    # poll), but never getting a terminal answer at all is how an slskd restart
    # looks from here — and it is the difference between "found nothing" and
    # "never finished asking".
    terminal_seen = False

    def _confirms_a_real_search(state_text):
        """
        Whether a terminal state means the search actually ran to a conclusion.

        Soulseek.NET reports every terminal state as "Completed, <reason>", but
        the reasons are not equivalent. TimedOut / ResponseLimitReached /
        FileLimitReached mean it ran and this is what there was — an empty result
        is a real miss. "Completed, Errored" means the search itself failed, which
        is exactly what slskd reports for a search that was in flight when slskd
        restarted (observed live), and is also what an slskd not logged in to the
        Soulseek network returns for everything. Treating that as "no results"
        drops the album for a miss that was never established.
        """
        return "Errored" not in state_text

    while True:
        try:
            state_obj = soularr.slskd.searches.state(search["id"], False)
            state = state_obj["state"]
        except Exception:
            # A transient read failure (e.g. search not registered yet) shouldn't
            # end the wait — keep polling until the deadline.
            logger.debug(f"Failed to read search state for {query}; retrying", exc_info=True)
            state = "InProgress"
            state_obj = {}
        if "Completed" in state:
            terminal_seen = _confirms_a_real_search(state)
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
                soularr.slskd.searches.stop(search["id"])
            except Exception:
                logger.debug(f"Failed to stop search {search['id']}", exc_info=True)
            # Wait briefly for slskd to finalize the search so its responses become
            # fetchable.
            stop_deadline = time.time() + 15
            while time.time() < stop_deadline:
                try:
                    state_obj = soularr.slskd.searches.state(search["id"], False)
                    state = state_obj["state"]
                except Exception:
                    state_obj = {}
                    state = "InProgress"
                if "Completed" in state:
                    terminal_seen = _confirms_a_real_search(state)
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
    try:
        search_results = soularr.slskd.searches.search_responses(search["id"])
    except Exception as ex:
        # No answer at all. Previously this propagated as a bare exception into the
        # callers' generic handlers, which accounted the album as a failure.
        logger.warning(f"Could not fetch responses for search {query}: {ex}")
        raise soularr.SearchDisrupted(f"could not fetch responses for {query}") from ex
    # A failure while waiting for the payload to materialise may have truncated it,
    # so an empty list here is not a confirmed-empty result set either.
    harvest_errored = False
    if len(search_results) < expected:
        settle_start = time.time()
        # Two budgets. Once responses are ARRIVING, 10s of grow-then-stop is
        # ample (2026-09-02: 99 of 100 served 1.2s after terminal). While NONE
        # has been served, wait longer: 2026-09-23, "Massive Attack Mezzanine"
        # reported 100 and served nothing within 10s, which cost it a whole
        # claim/search round as a disruption.
        while time.time() < settle_start + (
                SETTLE_SECONDS if search_results else SERVE_WAIT_SECONDS):
            time.sleep(1)
            try:
                refreshed = soularr.slskd.searches.search_responses(search["id"])
            except Exception:
                logger.debug(f"Failed to refresh responses for {query}", exc_info=True)
                harvest_errored = True
                break
            # `refreshed and` is load-bearing. Without it, a payload that has not
            # STARTED materialising (still 0 after the first one-second sleep)
            # reads identically to one that has FINISHED growing, so the loop
            # breaks and throws away nine of its ten seconds.
            #
            # MEASURED on the test stack 2026-09-02, query "Daft Punk Homework":
            # slskd goes terminal at t=7.3s reporting responseCount=100 while
            # search_responses() still returns 0, and serves 99 of them at t=8.5s.
            # The poll lands at 1.0s and the payload arrives at ~1.2s, so it was a
            # coin flip -- the deployed function reported a CONFIRMED MISS on 3 of
            # 5 consecutive runs, for an album a hundred peers had just offered.
            # With remove_wanted_on_failure (the shipped default) each of those
            # permanently deleted the album from Seekr's wanted list.
            if refreshed and len(refreshed) <= len(search_results):
                break
            search_results = refreshed
            if len(search_results) >= expected:
                break
    logger.info(
        f"Search returned {len(search_results)} results "
        f"(final state: '{state}', waited {time.time() - search_start:.1f}s): {query}"
    )
    if soularr.delete_searches:
        try:
            soularr.slskd.searches.delete(search["id"])
            logger.debug(f"Deleted search: {search['id']}")
        except Exception:
            logger.warning(f"Failed to delete search {search['id']} from SLSKD", exc_info=True)
    if not len(search_results) > 0:
        if expected > 0:
            # slskd counted responses it then would not serve, for the whole
            # settle budget. Whatever that is, it is not the network saying
            # nobody has the album -- it is slskd contradicting itself, and
            # reporting it as a miss deletes the album from the wanted list on
            # the strength of an answer we never actually got. Same reasoning as
            # the terminal_seen guard below, for a failure one layer further in.
            raise soularr.SearchDisrupted(
                f"slskd reported {expected} response(s) but served none within "
                f"the settle window, so its empty result is not a miss: {query}"
            )
        if not terminal_seen or harvest_errored:
            # Empty, but slskd never confirmed the search finished (or the fetch
            # broke part-way). That is what an slskd restart mid-search looks
            # like, and reporting it as "no results" would drop the album for a
            # miss that was never established.
            raise soularr.SearchDisrupted(
                f"slskd did not confirm the search finished, so its empty result "
                f"is not a miss: {query}"
            )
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
            for allowed_filetype in soularr.allowed_filetypes:
                if soularr.verify_filetype(file, allowed_filetype):
                    # Keep the file's length, keyed by its full remote path. Peers
                    # send `length` on search results far more reliably than on
                    # folder BROWSE listings (measured 2026-09-23: every search
                    # result, 5 of 16 browse listings), and the duration gate in
                    # album_match reads it. check_for_match fills the browse gaps
                    # from this map.
                    length = soularr._positive_seconds(file.get("length"))
                    if length is not None:
                        results[username].setdefault("lengths", {})[file["filename"]] = length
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
            for allowed_filetype in soularr.allowed_filetypes
            if allowed_filetype in indexed
        }
        if not filetypes:
            continue
        if indexed.get("lengths"):
            filetypes["lengths"] = indexed["lengths"]
        filetypes["uploadSpeed"] = indexed["uploadSpeed"]
        filetypes["hasFreeUploadSlot"] = indexed["hasFreeUploadSlot"]
        indexed_results[username] = filetypes
    return indexed_results


def _build_search_query(raw_query):
    """Apply the configured search_blacklist stripping and double-space cleanup.

    WHOLE WORDS ONLY. The docs call search_blacklist "words", and a bare
    substring match stripped them out of the middle of other words: with
    `EP`, "Depeche Mode Violator" became "Deche Mode Violator" and "Def Leppard"
    "Def Lpard" (config drive 2026-09-28, F-05). A mangled query returns
    nothing, and enough empty searches un-want the album.

    The boundary is required only at an edge that is itself a word character:
    an entry that starts or ends with punctuation ("(Remastered)", "[FLAC]",
    "Vol.") already ends a word there, and demanding a non-word neighbour as
    well would stop "Album(Remastered)" or "Vol.2" matching at all.
    """
    query = raw_query
    original_query = query
    for word in soularr.search_blacklist:
        if word:
            left = r"(?<!\w)" if re.match(r"\w", word[0]) else ""
            right = r"(?!\w)" if re.match(r"\w", word[-1]) else ""
            pattern = re.compile(left + re.escape(word) + right, re.IGNORECASE)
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
    # The blacklist strips words from the TITLE only, never from the artist name
    # prepended to it: an artist is not release-type noise (F-05).
    title_query = soularr._build_search_query(album_title)
    if len(album_title) == 1 or soularr.config.getboolean("Search Settings", "album_prepend_artist", fallback=False):
        query = " ".join(f"{artist_name} {title_query}".split())
    else:
        query = title_query
    try:
        results = soularr._run_search(query, search_timeout=soularr.config.getint("Search Settings", "search_timeout", fallback=5000))
    except soularr.SearchDisrupted as ex:
        # _run_search knows the query, not the album, so the marker is attached
        # here — it is what stops the failure accounting reading this as a miss
        # once slskd is answering again. Still returns False: to every caller this
        # is just "no usable search this time".
        logger.warning(f"Search for {artist_name} - {album_title} was cut short by slskd: {ex}")
        soularr.note_search_disrupted(album_id)
        # Give the lease back. Nothing was learned about this album, so holding it
        # buys nothing -- and holding it is NOT neutral. claim_records only ever
        # returns albums NEWLY claimed, so one this worker already holds can never
        # re-enter its own backlog, while the heartbeat renews the lease every 60s
        # for the life of the daemon. The album is then wanted, leased, unsearchable
        # by its holder and unclaimable by every other stack, until the process
        # restarts.
        #
        # MEASURED 2026-09-02 on the test stack: album 326768 went into exactly that
        # state, and `POST /wanted/claim` for its own holder returned [] -- confirming
        # Seekr will not hand an album back to the worker already holding it. Adding
        # the "counted but never served" disruption made this reachable in the case
        # that used to (wrongly) delete the album instead, so the release has to come
        # with it.
        #
        # Same reasoning as the "abandoned" admit outcome: nothing was established,
        # so the album belongs to whoever can pick it up next.
        soularr.claims.release([album_id])
        return False
    # Any real answer — results, or a confirmed-empty result set — retires an
    # earlier marker, so one disrupted search can't make the album undroppable
    # forever.
    soularr.clear_search_disruption(album_id)
    if results is None:
        return False
    soularr.search_cache[album_id] = soularr._index_responses(results)
    return True


def search_for_artist(artist_name):
    """
    Run a single broad, artist-only search with raised result limits and return
    the indexed result set (the same shape as a search_cache entry). Returns None
    on timeout/failure/empty. Does NOT touch search_cache — the caller shares the
    returned dict across all of the artist's albums.

    search_blacklist is NOT applied: it strips words from album titles only,
    never from an artist name (F-05). Applied here, `Live` blanked the artist
    "Live" to an empty query, so every one of its albums went unsearched.
    """
    query = " ".join(artist_name.split())
    results = soularr._run_search(
        query,
        search_timeout=soularr.artist_search_timeout,
        file_limit=soularr.artist_search_file_limit,
        response_limit=soularr.artist_search_response_limit,
        min_response_file_count=soularr.artist_search_min_response_file_count,
        label="artist",
    )
    if results is None:
        return None
    indexed = soularr._index_responses(results)
    # The raw broad-search payload (the per-artist memory driver: up to
    # artist_search_response_limit responses x artist_search_file_limit file
    # dicts) is no longer needed once indexed down to directory strings. Drop it
    # and hint the allocator to release the pages now, before returning, so only
    # the small indexed dict is retained and RSS doesn't park at the per-search
    # high-water mark across the rest of the run.
    del results
    soularr.trim_memory()
    return indexed


def _folder_leaf(file_dir):
    """
    The local download folder a remote file_dir resolves to, normalised for
    comparison. slskd downloads into <download_dir>/<last segment>, so the leaf
    alone decides whether two albums land on top of each other. Case-folded
    because the download dir is one filesystem path and a case-insensitive mount
    makes 'cd01' and 'CD01' the same directory.

    casefold(), not os.path.normcase(): normcase folds only on Windows, and
    Soularr runs on Linux, where the download dir can still be a
    case-insensitive mount. This is a guard, so the two errors are not equal --
    over-folding on a case-sensitive disk only skips one candidate peer;
    under-folding on a case-insensitive one lets two albums share a folder.

    The folder it names is the one importer.move_files_to_import_folder and
    tasks._claimed_folders derive; only the comparison key is folded.
    """
    return ((file_dir or "").split("\\")[-1]).strip().casefold()


def folder_available(file_dir, album_id):
    """
    True when no OTHER album has claimed this album's local download folder.

    Caller must hold enqueue_lock when acting on the answer; see claim_folder.
    """
    leaf = _folder_leaf(file_dir)
    if not leaf:
        return True
    owner = soularr.folder_claims.get(leaf)
    return owner is None or owner == album_id


def claim_folder(file_dir, album_id):
    """
    Record that album_id owns the local download folder file_dir resolves to.

    CALLER MUST HOLD enqueue_lock. The claim is taken during candidate selection,
    beside the user_load reservation and for the same reason: an album is not in
    grab_list until AFTER admission, so a guard reading only grab_list would let
    two albums admitted concurrently both take the same folder — and this fleet
    admits several at once through admit_pool.
    """
    leaf = _folder_leaf(file_dir)
    if leaf:
        soularr.folder_claims[leaf] = album_id


def release_folder_claims(album_id):
    """
    Drop every folder claim held by album_id.

    Called both when an enqueue fails (the claim must not outlive an admission
    that never happened, or one failure locks that folder out for the life of the
    process) and when the album leaves grab_list.
    """
    with soularr.enqueue_lock:
        for leaf in [leaf for leaf, owner in soularr.folder_claims.items()
                     if owner == album_id]:
            del soularr.folder_claims[leaf]


def rebuild_folder_claims(grab_list):
    """
    Rebuild the whole claim table from a grab_list.

    folder_claims is in-memory; grab_list is persisted. After a restart the albums
    still in flight own their folders, and a newly admitted album must not be
    handed one of them — so this runs on resume, from reconcile_in_flight's
    caller. Replaces the table outright: anything not in the grab_list is, by
    definition, no longer in flight.
    """
    claims = {}
    for album_id, entry in (grab_list or {}).items():
        for file in (entry.get("files") or []):
            leaf = _folder_leaf(file.get("file_dir"))
            if leaf:
                claims[leaf] = album_id
    with soularr.enqueue_lock:
        soularr.folder_claims.clear()
        soularr.folder_claims.update(claims)


def _match_band(ratio):
    """Coarse match quality for candidate ranking: 0 = strong, 1 = anything else.

    Sorted AHEAD of load in every enqueue path, so a folder that matches the
    release (>= STRONG_MATCH_RATIO, i.e. the same titles give or take typography)
    beats a lighter-loaded peer whose folder only cleared the threshold -- v1
    ranked on load alone and took a 0.76 over a 1.0 whenever its peer was less
    busy. Coarse on purpose: within a band, load balancing across albums still
    decides. An unknown ratio (None) is not evidence of a strong match.
    """
    return 0 if ratio is not None and ratio >= soularr.STRONG_MATCH_RATIO else 1


def _flag_single_from_album(directory, downloads):
    """Mark each download of a single taken from an ALBUM folder.

    check_for_match marks the trimmed listing it hands back
    (directory["single_from_album"]); copying that onto the download records puts
    it in the grab entry's files, which is persisted and is what the importer
    reads when it decides to retag the file as the single before beets.
    """
    if directory.get("single_from_album"):
        for download in downloads:
            download["single_from_album"] = True


def _release_reservations(usernames):
    """
    Release user_load slots that were reserved during candidate selection but
    whose enqueue ultimately failed (or whose multi-disk album was rolled back).
    """
    if not usernames:
        return
    with soularr.enqueue_lock:
        for username in usernames:
            soularr.user_load[username] = max(0, soularr.user_load.get(username, 0) - 1)


# _match_album's answer when an album found no candidate but could not have: most
# of its candidate folders never loaded. Not a plan and not None (a miss), so no
# caller can mistake it for either. See _folders_unreadable.
FOLDERS_UNREADABLE = "folders_unreadable"

# Per album id: {"examined": n, "unreadable": m} over every check_for_match of the
# CURRENT match attempt. Filled by _collect_candidates (possibly from several peer
# threads, hence the lock), reset at the top of each attempt, read at its miss.
_read_stats = {}
_read_stats_lock = threading.Lock()


def _reset_read_stats(album_id):
    with _read_stats_lock:
        _read_stats.pop(album_id, None)


def _note_read_stats(album_id, match_out):
    examined = match_out.get("examined", 0)
    unreadable = match_out.get("unreadable", 0)
    if not (examined or unreadable):
        return
    with _read_stats_lock:
        stats = _read_stats.setdefault(album_id, {"examined": 0, "unreadable": 0})
        stats["examined"] += examined
        stats["unreadable"] += unreadable


def _folders_unreadable(album_id):
    """True when this attempt's no-match was never established: more candidate
    folders failed to load than were actually looked at. Pops the attempt's stats.

    A no-match is charged as a search failure, and max_search_failures of those
    un-want the album. MEASURED 2026-09-23 on the test stack: with slskd 500'ing
    most folder browses, "The Fat of the Land" took two of its three strikes
    without any of its folders being read -- the same folders, fetched a minute
    later one at a time, gave 35 matches. "Could not look" must not become "is
    not there" (the substrate defect pattern this codebase keeps meeting).

    The bar is a majority, not "any failure": a few 500s among many folders read
    are routine, and requiring zero would mean a genuinely absent album is never
    given up on while slskd has an off day.
    """
    with _read_stats_lock:
        stats = _read_stats.pop(album_id, None)
    if not stats:
        return False
    return stats["unreadable"] > stats["examined"]


def _collect_candidates(album, tracks, results, allowed_filetype, prefilter_dirs):
    """
    Run check_for_match for every eligible peer in `results` and return the list of
    matching candidates as (username, directory, file_dir, ratio) tuples.

    The per-peer directory fetches are the slow part — one blocking slskd "browse"
    call each — and were previously issued strictly one peer at a time, so a single
    slow peer stalled the whole album. They are now fanned out across a bounded pool
    (folder_fetch_workers); total slskd browse concurrency across all album workers
    stays capped by the directory-fetch semaphore. check_for_match only mutates
    lock-guarded shared state (folder_cache / broken_user / failed_folders via
    get_or_fetch_directory) and otherwise reads `results` read-only, so running it
    concurrently for several peers is safe and yields the same candidates as the
    sequential loop (order is irrelevant — candidates are load-sorted afterwards).
    """
    # Cheap, side-effect-free eligibility filters first, so only peers worth a
    # (possibly networked) match check are handed to the pool.
    eligible = []
    for username in results:
        if username in soularr.ignored_users:
            logger.debug(f"Skipping ignored user: {username}")
            continue
        if soularr.enable_download_blocklist and soularr.is_album_user_blocked(
            soularr.download_blocklist, album["id"], username, soularr.max_peer_download_failures
        ):
            logger.debug(f"Skipping peer temporarily blocked for this album: {username}")
            continue
        if allowed_filetype not in results[username]:
            continue
        eligible.append(username)

    def _check(username):
        file_dirs = results[username][allowed_filetype]
        match_out = {}
        found, directory, file_dir = soularr.check_for_match(
            tracks, allowed_filetype, file_dirs, username, album["title"], prefilter_dirs, match_out=match_out,
            known_lengths=results[username].get("lengths"),
        )
        _note_read_stats(album["id"], match_out)
        if found:
            return (username, directory, file_dir, match_out.get("ratio"))
        return None

    workers = max(1, soularr.folder_fetch_workers or 1)
    candidates = []
    if workers <= 1 or len(eligible) <= 1:
        for username in eligible:
            candidate = _check(username)
            if candidate is not None:
                candidates.append(candidate)
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(eligible))) as executor:
            for candidate in executor.map(_check, eligible):
                if candidate is not None:
                    candidates.append(candidate)
    return candidates


def try_enqueue(album, all_tracks, results, allowed_filetype, prefilter_dirs=False, match_info=None):
    """
    Single album match and enqueue.
    Collects all valid matches then picks the least-loaded user
    to distribute bandwidth across peers.

    match_info (optional dict): when the album is successfully enqueued, the
    selected candidate's average match ratio is written to match_info["ratio"]
    so the caller can record match quality for the statistics page.
    """
    album_title = album["title"]
    artist_name = album["artistName"]
    candidates = soularr._collect_candidates(album, all_tracks, results, allowed_filetype, prefilter_dirs)
    if not candidates:
        logger.debug(f"No candidates found for {artist_name} - {album_title}")
        return False, None
    logger.info(f"Found {len(candidates)} candidate(s) for {artist_name} - {album_title}")
    # Try candidates least-loaded first. The sort (which reads user_load) and the
    # load reservation (incrementing user_load) run together under enqueue_lock so
    # concurrent albums don't all select the same peer. The slow enqueue itself
    # runs outside the lock; a failed enqueue releases the reservation and the
    # next-best candidate is tried.
    # Sort key: match band (strong first, see _match_band), current load (asc),
    # free slot (free first), upload speed (fastest first), username (stable)
    remaining = list(candidates)
    while remaining:
        with soularr.enqueue_lock:
            remaining.sort(key=lambda c: (
                _match_band(c[3]),
                soularr.user_load.get(c[0], 0),
                not results[c[0]].get("hasFreeUploadSlot", False),
                -results[c[0]].get("uploadSpeed", 0),
                c[0],
            ))
            username, directory, file_dir, ratio = remaining.pop(0)
            # H4: slskd downloads into <download_dir>/<leaf>, so a candidate whose
            # leaf another in-flight album already owns would land on top of it and
            # slskd would rename the overlapping tracks rather than overwrite them.
            # Taken under the same lock as the load reservation because the album is
            # not in grab_list until after admission. Skipping costs a re-route, not
            # a stall: the next candidate is a different peer and so a different
            # folder.
            if not folder_available(file_dir, album["id"]):
                logger.info(
                    f"Skipping candidate {username}: another in-flight album already "
                    f"owns the download folder {_folder_leaf(file_dir)!r}")
                continue
            soularr.user_load[username] = soularr.user_load.get(username, 0) + 1
            claim_folder(file_dir, album["id"])
        logger.info(
            f"Selecting least-loaded candidate: {username} (load now {soularr.user_load[username]}, "
            f"speed {results[username].get('uploadSpeed', 0)}, "
            f"free slot {results[username].get('hasFreeUploadSlot', False)})"
        )
        filtered = soularr.download_filter(allowed_filetype, directory)
        # Build the full remote paths on copies — the file dicts are shared
        # with folder_cache and must not be mutated.
        files = [dict(f, filename=file_dir + "\\" + f["filename"]) for f in filtered["files"]]
        cover = soularr.artwork_files(album, directory, file_dir, files) if match_info is not None else []
        extras = []
        try:
            downloads = soularr.slskd_do_enqueue(
                username=username, files=files, file_dir=file_dir,
                album_id=album["id"], **_with_cover(cover, extras))
            if downloads is not None and len(downloads) > 0:
                logger.info(f"Assigned to user: {username} (load now {soularr.user_load[username]})")
                _flag_single_from_album(directory, downloads)
                _keep_artwork(album, extras, match_info)
                if match_info is not None:
                    if ratio is not None:
                        match_info["ratio"] = ratio
                    # Surface the user_load reservation so find_download can store
                    # it on the grab entry and _release_album_load can release it
                    # when the album leaves the grab list — without this a
                    # long-lived daemon on the batch path accumulates load forever.
                    match_info["reserved_users"] = [username]
                return True, downloads
            else:
                soularr._release_reservations([username])
                soularr.release_folder_claims(album["id"])
                logger.info(
                    f"Failed to enqueue download to slskd for "
                    f"{artist_name} - {album_title} from {username}, trying next candidate..."
                )
        except Exception as e:
            soularr._release_reservations([username])
            soularr.release_folder_claims(album["id"])
            logger.warning(f"Exception enqueueing tracks: {e}")
            logger.info(
                f"Exception enqueueing download to slskd for "
                f"{artist_name} - {album_title} from {username}, trying next candidate..."
            )
    logger.info(f"All candidates exhausted for {artist_name} - {album_title}")
    return False, None


def artwork_files(album, directory, file_dir, files):
    """
    The peer folder's front-cover image (matching.pick_cover) as an optional file
    for the audio's own enqueue (slskd_do_enqueue's optional_files), or [].

    `directory` is the RAW listing (download_filter drops images); `files` the
    audio about to be requested, so a cover already among them is not asked twice.
    Never raises: a listing it cannot read means no cover, never no album.
    """
    if not soularr.download_artwork:
        return []
    try:
        cover = soularr.pick_cover(directory.get("files") or [], album.get("title", ""),
                                   album.get("artistName", ""))
        if cover is None:
            return []
        remote = file_dir + "\\" + cover["filename"]
        if remote in {f["filename"] for f in files}:
            return []  # already one of the album's files (extensions_whitelist)
        return [dict(cover, filename=remote)]
    except Exception:
        logger.warning(f"Could not pick the cover image for {album.get('artistName')} - "
                       f"{album.get('title')}; the album downloads without it", exc_info=True)
        return []


def _with_cover(cover, extras):
    """slskd_do_enqueue's cover kwargs; none at all without a cover, so the call
    is exactly what it was for every album that has none (or download_artwork off)."""
    return {"optional_files": cover, "extras_out": extras} if cover else {}


def _keep_artwork(album, extras, match_info):
    """
    Put the cover transfers slskd registered into match_info["extras"], which
    becomes the grab entry's "extras": tracked (the untracked-transfer sweep leaves
    them alone), but never polled for completion, retried, or held against the peer.
    importer.stage_artwork takes the cover at import if it has arrived; every path
    that ends the album cancels or clears it with the rest.
    """
    if not extras or match_info is None:
        return
    for extra in extras:
        extra["artwork"] = True
    match_info.setdefault("extras", []).extend(extras)
    name = extras[0]["filename"].rsplit("\\", 1)[-1]
    logger.info(f"Cover image {name!r} queued too (best-effort) for "
                f"{album.get('artistName')} - {album.get('title')}")


def try_multi_enqueue(album, results, allowed_filetype, prefilter_dirs=False, match_info=None):
    """
    Multi-disk/media path. Collects all valid per-disk candidates
    and assigns each disk to the least-loaded available user.

    match_info (optional dict): when every disk is successfully enqueued, the mean
    of the selected disks' match ratios is written to match_info["ratio"] so the
    caller can record match quality for the statistics page.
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
    # (ratio, track_count) of each selected disk's candidate, combined into a
    # single track-count-weighted album ratio once all disks enqueue. Weighting by
    # tracks keeps this comparable to the single-disk path's per-track mean, so a
    # short bonus disc can't swing the album ratio as much as the main disc.
    disk_ratios = []
    # Users reserved (user_load incremented) during assignment. Released if the
    # album fails to enqueue fully so a rolled-back album doesn't inflate load.
    reserved_users = []
    # (username, file_dir) already assigned to an earlier disk. Each disk is matched
    # independently, so two disks can resolve to the SAME peer folder -- the same
    # physical files would be enqueued twice and staged as "Disk 1 - x.flac" AND
    # "Disk 2 - x.flac", surplus that parks the whole album in needs-review.
    claimed_sources = set()
    # ...and the local download FOLDERS already assigned, which is a different
    # question. claimed_sources keys on (peer, file_dir); slskd downloads into
    # <download_dir>/<leaf>, so disc 1 from peer A at '...\CD1' and disc 2 from
    # peer B at '...\CD1' are two distinct keys but ONE directory. Two discs of a
    # release routinely both start at '01 ...', so the overlapping names are
    # renamed by slskd and park the album. Same bug as the cross-album guard
    # (folder_claims), which cannot see this because it deliberately lets an
    # album reclaim its own folders.
    claimed_leaves = set()
    for disk in split_release:
        disk_candidates = soularr._collect_candidates(album, disk["tracks"], results, allowed_filetype, prefilter_dirs)
        if not disk_candidates:
            soularr._release_reservations(reserved_users)
            return False, None
        # Sort + reserve under the lock so concurrent albums don't all pick the
        # same least-loaded peer for their disks.
        with soularr.enqueue_lock:
            # Ordering, highest priority first:
            #
            #   0. a strong match (_match_band) -- which disc a folder holds is
            #      the whole point; a free slot on a weak match only fetches the
            #      wrong thing sooner;
            #   1. a free upload slot — a peer that can start now beats one that
            #      would only queue, whatever else is true of it;
            #   2. peers already serving a disc of THIS release — one peer's discs
            #      come from one rip, so they agree on encoder, tagging and
            #      quality, and the release has a single peer to fail rather than
            #      one per disc;
            #   3. least loaded, then fastest, then name for determinism.
            #
            # (2) must sit above (3), not merely exist: each disc's reservation
            # increments its peer's user_load during this very loop, so without it
            # the peer that just took disc 1 sorts BEHIND a rival for disc 2 and a
            # release one peer held in full was still split across peers. The
            # least-loaded term is there to balance load across ALBUMS; applied
            # within one album it was working against itself.
            #
            # (2) is a preference, never a requirement: a peer that lacks this
            # disc — or holds it in a folder an earlier disc already claimed —
            # simply has no candidate here, and the sort falls through.
            album_peers = {user for user, _ in claimed_sources}
            disk_candidates.sort(key=lambda c: (
                _match_band(c[3]),
                not results[c[0]].get("hasFreeUploadSlot", False),
                c[0] not in album_peers,
                soularr.user_load.get(c[0], 0),
                -results[c[0]].get("uploadSpeed", 0),
                c[0],
            ))
            # Skip sources an earlier disk already claimed; fall through to this
            # disk's next-best candidate instead.
            # H4: also refuse a disc whose local folder leaf another in-flight
            # album owns. claimed_sources only stops two discs of THIS release
            # sharing a (peer, folder); it says nothing about other albums.
            pick = next((c for c in disk_candidates
                         if (c[0], c[2]) not in claimed_sources
                         and _folder_leaf(c[2]) not in claimed_leaves
                         and folder_available(c[2], album["id"])), None)
            if pick is not None:
                username, directory, file_dir, ratio = pick
                claimed_sources.add((username, file_dir))
                claimed_leaves.add(_folder_leaf(file_dir))
                claim_folder(file_dir, album["id"])
                soularr.user_load[username] = soularr.user_load.get(username, 0) + 1
                reserved_users.append(username)
                if ratio is not None:
                    disk_ratios.append((ratio, len(disk["tracks"])))
        # Released outside the lock: _release_reservations takes enqueue_lock itself
        # and it is not reentrant.
        if pick is None:
            logger.info(
                f"Disk {disk['disk_no']}: every candidate is already assigned to "
                f"another disk of this release; failing the album rather than "
                f"downloading the same folder twice."
            )
            soularr._release_reservations(reserved_users)
            return False, None
        disk["source"] = (username, directory, file_dir)
        logger.info(
            f"Disk {disk['disk_no']}: {len(disk_candidates)} candidate(s), "
            f"assigned to least-loaded user: {username} (load now {soularr.user_load[username]}, "
            f"speed {results[username].get('uploadSpeed', 0)}, "
            f"free slot {results[username].get('hasFreeUploadSlot', False)})"
        )
    # All disks have a source — enqueue them
    all_downloads = []
    # The cover rides disc 1's enqueue (its folder); kept here so a later disc's
    # failure cancels it with the audio.
    extras = []
    enqueued = 0
    for disk in split_release:
        username, directory, file_dir = disk["source"]
        filtered = soularr.download_filter(allowed_filetype, directory)
        # Build the full remote paths on copies — the file dicts are shared
        # with folder_cache and must not be mutated.
        files = [dict(f, filename=file_dir + "\\" + f["filename"]) for f in filtered["files"]]
        cover = (soularr.artwork_files(album, directory, file_dir, files)
                 if enqueued == 0 and match_info is not None else [])
        try:
            downloads = soularr.slskd_do_enqueue(
                username=username, files=files, file_dir=file_dir,
                album_id=album["id"], **_with_cover(cover, extras))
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
                    soularr.cancel_and_delete(all_downloads + extras)
                soularr._release_reservations(reserved_users)
                return False, None
        except Exception:
            logger.exception("Exception enqueueing tracks")
            logger.info(
                f"Exception enqueueing download to slskd for "
                f"{artist_name} - {album_title} from {username}"
            )
            if len(all_downloads) > 0:
                soularr.cancel_and_delete(all_downloads + extras)
            soularr._release_reservations(reserved_users)
            return False, None
    if enqueued == total:
        if match_info is not None:
            if disk_ratios:
                total_weight = sum(w for _, w in disk_ratios)
                if total_weight:
                    match_info["ratio"] = sum(r * w for r, w in disk_ratios) / total_weight
            # One reservation per disk (a peer serving two disks appears twice),
            # mirroring the per-disk user_load increments taken above.
            match_info["reserved_users"] = list(reserved_users)
        _keep_artwork(album, extras, match_info)
        return True, all_downloads
    else:
        if len(all_downloads) > 0:
            soularr.cancel_and_delete(all_downloads + extras)
        soularr._release_reservations(reserved_users)
        return False, None


def find_download(album, grab_list, results=None, record_outcome=True):
    """
    Main loop over search results and user directories. Tries the single-album
    path first; falls back to the multi-disk path if the album has more than
    one medium.

    `results` defaults to the album's own search_cache entry (per-album path);
    the per-artist path passes a shared result set so a broad-matched album never
    creates a search_cache entry.

    record_outcome: when True (the default), a miss records the album as a
    "no_match" statistic. The per-artist broad pass sets it False so a broad miss
    — which only means "not in the shared set, retry per-album" — isn't recorded
    as a failure; the subsequent per-album fallback records the real outcome once.
    """
    album_id = album["id"]
    # results passed in == per-artist broad shared set; None == this album's own
    # per-album search cache. Only the broad set needs the directory-name
    # pre-filter: it holds every artist-mentioning folder, whereas the per-album
    # cache is already narrowed by the album-specific search query.
    prefilter_dirs = results is not None
    results = soularr.search_cache[album_id] if results is None else results
    media = album["media"]
    _reset_read_stats(album_id)
    # Flatten all tracks from all media for the single-album path
    all_tracks = [track for medium in media for track in medium["tracks"]]
    for allowed_filetype in soularr.allowed_filetypes:
        logger.info(f"Checking for Quality: {allowed_filetype}")
        match_info = {}
        found, downloads = soularr.try_enqueue(album, all_tracks, results, allowed_filetype, prefilter_dirs, match_info=match_info)
        if not found and len(media) > 1:
            found, downloads = soularr.try_multi_enqueue(album, results, allowed_filetype, prefilter_dirs, match_info=match_info)
        if found:
            grab_list[album_id] = {
                "files": downloads,
                "filetype": allowed_filetype,
                "title": album["title"],
                "artist": album["artistName"],
                # releaseDate may be absent or null for some Seekr records;
                # fall back to an empty year rather than crashing the whole run.
                "year": (album.get("releaseDate") or "")[0:4],
                "release_type": album.get("release_type", "Album"),
                # Recorded for the statistics page. track_count is the wanted
                # track total; match_ratio is the selected peer's average fuzzy
                # match (None if matching was bypassed/unavailable).
                "track_count": len(all_tracks),
                "match_ratio": match_info.get("ratio"),
                # The user_load reservation taken at enqueue time, released by
                # _release_album_load when the album leaves the grab list. A
                # one-shot batch run never reads it back, but a long-lived daemon
                # on the batch path needs the release or user_load only ever grows.
                "reserved_users": match_info.get("reserved_users", []),
                # The cover image, best-effort (artwork_files): never a "file".
                "extras": match_info.get("extras", []),
            }
            _reset_read_stats(album_id)
            return True
    if _folders_unreadable(album_id) and record_outcome:
        # Not established: most candidate folders never loaded. Recorded as
        # nothing -- the batch tail treats this album like any search-time
        # no-match (it is in failed_grab before monitoring), which it never
        # re-processes.
        logger.warning(
            f"No match for {album['title']} - {album['artistName']}, but most of its "
            f"candidate folders could not be read; not counting it as a search failure.")
        return False
    logger.info(f"No valid match found for {album['title']} - {album['artistName']}")
    # Search returned responses but no candidate file satisfied any allowed
    # quality — distinct from a search that found nothing (search_failed). Skipped
    # on the per-artist broad pass (record_outcome=False) so a broad miss that is
    # about to be retried per-album isn't double-counted.
    if record_outcome:
        soularr.stats_record_wanted(album, "no_match")
        # Account for the miss right here, in the search worker the instant it is
        # known — the same immediate, restart-safe handling handle_search_failure
        # gives an empty search. Increments the search denylist and removes the
        # album from Seekr at max_search_failures. Doing it now rather than at
        # end-of-cycle means a stop/restart during the (potentially hours-long)
        # monitoring phase can't lose it. A no-match enqueued no peer, so the
        # per-peer download blocklist can never account for it; this is the only
        # place it gets denylist/wanted handling.
        soularr.account_failed_album(album)
    return False


# --------------------------------------------------------------------------- #
# Match/enqueue split (Phase 1 demand-driven window)
#
# find_download (above) stays the single-shot match+enqueue used by the original
# batch path and its tests. The windowed path instead splits that work in two:
# _match_album collects candidates (the slow, network-bound half) and enqueue_plan
# performs the slskd enqueue moments later (so a matched peer's free upload slot is
# still fresh). The two functions together reproduce find_download's externally
# observable behaviour (chosen quality, grab entry, no_match/denylist accounting),
# but as separable steps the demand-driven driver can interleave with monitoring.
# --------------------------------------------------------------------------- #
def _match_album(album, results=None, record_outcome=True):
    """
    Candidate-collection half of find_download: run the match for every
    allowed_filetype (single-album and, for multi-medium releases, per-disk)
    WITHOUT enqueueing anything. Returns a plan dict consumed by enqueue_plan, or
    None when no filetype produced any usable candidate.

    `results` resolution mirrors find_download: the album's own search_cache entry
    (per-album path) unless a shared per-artist set is passed (then prefilter_dirs).

    Each collected candidate is enriched from (username, directory, file_dir, ratio)
    to (username, directory, file_dir, ratio, uploadSpeed, hasFreeUploadSlot) by
    reading results[username], so enqueue_plan can rank peers without needing
    `results` (the windowed path drops search_cache once an album is admitted).

    On a total miss (no candidates anywhere) with record_outcome=True this performs
    exactly find_download's miss handling — stats_record_wanted(no_match) +
    account_failed_album — so the search denylist / Seekr removal happen the instant
    the miss is known, restart-safe (§5.4 case (a)). The broad per-artist pass sets
    record_outcome=False so a broad miss (retried per-album) isn't double-counted.
    """
    album_id = album["id"]
    prefilter_dirs = results is not None
    results = soularr.search_cache[album_id] if results is None else results
    media = album["media"]
    _reset_read_stats(album_id)
    all_tracks = [track for medium in media for track in medium["tracks"]]
    is_multi = len(media) > 1

    def _enrich(cands):
        enriched = []
        for username, directory, file_dir, ratio in cands:
            info = results.get(username, {})
            enriched.append((
                username, directory, file_dir, ratio,
                info.get("uploadSpeed", 0), info.get("hasFreeUploadSlot", False),
            ))
        return enriched

    filetype_plans = []
    for allowed_filetype in soularr.allowed_filetypes:
        single = _enrich(
            soularr._collect_candidates(album, all_tracks, results, allowed_filetype, prefilter_dirs)
        )
        disks = None
        if is_multi:
            disks = []
            for medium in media:
                disk_tracks = medium["tracks"]
                disk_cands = _enrich(
                    soularr._collect_candidates(album, disk_tracks, results, allowed_filetype, prefilter_dirs)
                )
                if not disk_cands:
                    # A multi-disk album needs a candidate for EVERY disk; if any
                    # disk has none, this filetype can't satisfy the album via the
                    # multi path (mirrors try_multi_enqueue's early-out).
                    disks = None
                    break
                disks.append({
                    "disk_no": medium["mediumNumber"],
                    "disk_count": len(media),
                    "tracks": disk_tracks,
                    "candidates": disk_cands,
                })
        if single or disks:
            filetype_plans.append({"filetype": allowed_filetype, "single": single, "multi": disks})

    if not filetype_plans:
        if _folders_unreadable(album_id) and record_outcome:
            logger.warning(
                f"No match for {album['title']} - {album['artistName']}, but most of its "
                f"candidate folders could not be read; not counting it as a search failure.")
            return FOLDERS_UNREADABLE
        logger.info(f"No valid match found for {album['title']} - {album['artistName']}")
        if record_outcome:
            soularr.stats_record_wanted(album, "no_match")
            soularr.account_failed_album(album)
        return None

    _reset_read_stats(album_id)
    return {
        "album": album,
        "album_id": album_id,
        "track_count": len(all_tracks),
        "filetypes": filetype_plans,
    }


def _enqueue_single(album, candidates, allowed_filetype, match_info):
    """
    Least-loaded enqueue over pre-matched single-album candidates (6-tuples with
    embedded uploadSpeed/hasFreeUploadSlot). Mirrors try_enqueue's selection loop
    but needs no `results` (ranking data rides on the candidate) and returns the
    list of usernames whose user_load it reserved, so the monitor can release the
    reservation exactly when the album later leaves the grab list.
    Returns (ok, downloads, reserved_users).
    """
    artist_name = album["artistName"]
    album_title = album["title"]
    if not candidates:
        return False, None, []
    remaining = list(candidates)
    while remaining:
        with soularr.enqueue_lock:
            remaining.sort(key=lambda c: (
                _match_band(c[3]),  # strong match first
                soularr.user_load.get(c[0], 0),
                not c[5],          # hasFreeUploadSlot (free first)
                -c[4],             # uploadSpeed (fastest first)
                c[0],
            ))
            username, directory, file_dir, ratio, _speed, _free = remaining.pop(0)
            # H4, as in try_enqueue: never take a local folder another in-flight
            # album owns.
            if not folder_available(file_dir, album["id"]):
                logger.info(
                    f"Skipping candidate {username}: another in-flight album already "
                    f"owns the download folder {_folder_leaf(file_dir)!r}")
                continue
            soularr.user_load[username] = soularr.user_load.get(username, 0) + 1
            claim_folder(file_dir, album["id"])
        filtered = soularr.download_filter(allowed_filetype, directory)
        # Build full remote paths on copies — the file dicts are shared with
        # folder_cache and must not be mutated.
        files = [dict(f, filename=file_dir + "\\" + f["filename"]) for f in filtered["files"]]
        cover = soularr.artwork_files(album, directory, file_dir, files)
        extras = []
        try:
            downloads = soularr.slskd_do_enqueue(
                username=username, files=files, file_dir=file_dir,
                album_id=album["id"], **_with_cover(cover, extras))
            if downloads is not None and len(downloads) > 0:
                logger.info(f"Assigned to user: {username} (load now {soularr.user_load[username]})")
                _flag_single_from_album(directory, downloads)
                _keep_artwork(album, extras, match_info)
                if ratio is not None:
                    match_info["ratio"] = ratio
                return True, downloads, [username]
            soularr._release_reservations([username])
            soularr.release_folder_claims(album["id"])
            logger.info(
                f"Failed to enqueue {artist_name} - {album_title} from {username}, "
                f"trying next candidate..."
            )
        except Exception as e:
            soularr._release_reservations([username])
            soularr.release_folder_claims(album["id"])
            logger.warning(f"Exception enqueueing tracks: {e}")
            logger.info(
                f"Exception enqueueing {artist_name} - {album_title} from {username}, "
                f"trying next candidate..."
            )
    return False, None, []


def _enqueue_multi(album, disks, allowed_filetype, match_info):
    """
    Per-disk enqueue over pre-matched multi-disk candidates. Mirrors
    try_multi_enqueue: reserve a least-loaded peer per disk under enqueue_lock,
    then enqueue each disk, rolling back (cancel + release reservations) on any
    failure. Returns (ok, all_downloads, reserved_users).
    """
    artist_name = album["artistName"]
    album_title = album["title"]
    reserved_users = []
    disk_ratios = []
    sources = []
    # See try_multi_enqueue: two disks resolving to the same (peer, folder) would
    # enqueue the same physical files twice and stage them as surplus tracks.
    claimed_sources = set()
    # ...and the local download FOLDERS already assigned, which is a different
    # question. claimed_sources keys on (peer, file_dir); slskd downloads into
    # <download_dir>/<leaf>, so disc 1 from peer A at '...\CD1' and disc 2 from
    # peer B at '...\CD1' are two distinct keys but ONE directory. Two discs of a
    # release routinely both start at '01 ...', so the overlapping names are
    # renamed by slskd and park the album. Same bug as the cross-album guard
    # (folder_claims), which cannot see this because it deliberately lets an
    # album reclaim its own folders.
    claimed_leaves = set()
    for disk in disks:
        disk_candidates = list(disk["candidates"])
        if not disk_candidates:
            soularr._release_reservations(reserved_users)
            return False, None, []
        with soularr.enqueue_lock:
            # Strong match, free slot, then a peer already serving a disc of this
            # release, then least-loaded — see the matching comment in
            # try_multi_enqueue for why the release-affinity term has to outrank
            # the load term.
            album_peers = {user for user, _ in claimed_sources}
            disk_candidates.sort(key=lambda c: (
                _match_band(c[3]),
                not c[5],
                c[0] not in album_peers,
                soularr.user_load.get(c[0], 0),
                -c[4],
                c[0],
            ))
            # H4: also refuse a disc whose local folder leaf another in-flight
            # album owns. claimed_sources only stops two discs of THIS release
            # sharing a (peer, folder); it says nothing about other albums.
            pick = next((c for c in disk_candidates
                         if (c[0], c[2]) not in claimed_sources
                         and _folder_leaf(c[2]) not in claimed_leaves
                         and folder_available(c[2], album["id"])), None)
            if pick is not None:
                username, directory, file_dir, ratio, _speed, _free = pick
                claimed_sources.add((username, file_dir))
                claimed_leaves.add(_folder_leaf(file_dir))
                claim_folder(file_dir, album["id"])
                soularr.user_load[username] = soularr.user_load.get(username, 0) + 1
                reserved_users.append(username)
                if ratio is not None:
                    disk_ratios.append((ratio, len(disk["tracks"])))
        # Released outside the lock: _release_reservations takes enqueue_lock itself
        # and it is not reentrant.
        if pick is None:
            logger.info(
                f"Disk {disk['disk_no']}: every candidate is already assigned to "
                f"another disk of this release; failing the album rather than "
                f"downloading the same folder twice."
            )
            soularr._release_reservations(reserved_users)
            return False, None, []
        sources.append((disk, username, directory, file_dir))
        logger.info(
            f"Disk {disk['disk_no']}: assigned to least-loaded user {username} "
            f"(load now {soularr.user_load[username]})"
        )
    all_downloads = []
    # The cover rides disc 1's enqueue; see try_multi_enqueue.
    extras = []
    for disk, username, directory, file_dir in sources:
        filtered = soularr.download_filter(allowed_filetype, directory)
        files = [dict(f, filename=file_dir + "\\" + f["filename"]) for f in filtered["files"]]
        cover = (soularr.artwork_files(album, directory, file_dir, files)
                 if disk is sources[0][0] else [])
        try:
            downloads = soularr.slskd_do_enqueue(
                username=username, files=files, file_dir=file_dir,
                album_id=album["id"], **_with_cover(cover, extras))
            if downloads is not None and len(downloads) > 0:
                for file in downloads:
                    file["disk_no"] = disk["disk_no"]
                    file["disk_count"] = disk["disk_count"]
                all_downloads.extend(downloads)
            else:
                logger.info(
                    f"Failed to enqueue {artist_name} - {album_title} from {username}"
                )
                if all_downloads:
                    soularr.cancel_and_delete(all_downloads + extras)
                soularr._release_reservations(reserved_users)
                return False, None, []
        except Exception:
            logger.exception("Exception enqueueing tracks")
            if all_downloads:
                soularr.cancel_and_delete(all_downloads + extras)
            soularr._release_reservations(reserved_users)
            return False, None, []
    if disk_ratios:
        total_weight = sum(w for _, w in disk_ratios)
        if total_weight:
            match_info["ratio"] = sum(r * w for r, w in disk_ratios) / total_weight
    _keep_artwork(album, extras, match_info)
    return True, all_downloads, reserved_users


def enqueue_plan(plan, grab_list, failed_grab, *, record_no_match=True):
    """
    Enqueue half of the match/enqueue split. Takes a plan from _match_album and
    performs the actual slskd enqueue using the pre-matched candidates, writing the
    grab_list entry on success. No searching or matching happens here, so the peer
    selected was matched only moments ago (window freshness).

    Tries each filetype in allowed-order; for each, the single-album path first,
    then (multi-medium releases) the per-disk path — exactly find_download's
    per-filetype order, so the chosen quality matches the batch path.

    On total failure (no candidate/disk across any filetype enqueued) replicates
    §5.4 case (b): append the album to failed_grab and, when record_no_match,
    stats_record_wanted(no_match) + account_failed_album (an album that enqueued no
    peer can't be accounted by the per-peer download path). Returns True on success.

    The grab entry carries find_download's fields plus the windowed extras:
    reserved_users (exact user_load reservation, released when the album leaves the
    grab list), album (the full Seekr record, for re-admit on a not-started reclaim)
    and admit_retries (how many times this album has already been re-admitted).
    """
    # Everything the enqueues register stays tracked (untracked.admission_hold) until
    # the grab_list insert below: an admit worker runs beside the monitor's
    # untracked-transfer sweep, and a multi-disc album's earlier discs are otherwise
    # untracked for as long as its later discs take to register.
    with soularr.admission_hold():
        return _enqueue_plan(plan, grab_list, failed_grab, record_no_match)


def _enqueue_plan(plan, grab_list, failed_grab, record_no_match):
    """enqueue_plan's body; see its docstring."""
    album = plan["album"]
    album_id = plan["album_id"]
    artist_name = album["artistName"]
    album_title = album["title"]
    for ft_plan in plan["filetypes"]:
        allowed_filetype = ft_plan["filetype"]
        match_info = {}
        # Qualified, like every other helper the tests reach (_refill, _admit_one,
        # _collect_candidates): the package re-export only makes a module-local
        # function importable, so a bare call here would ignore a patched
        # soularr._enqueue_* and silently run the real one.
        ok, downloads, reserved = soularr._enqueue_single(
            album, ft_plan["single"], allowed_filetype, match_info)
        if not ok and ft_plan["multi"]:
            ok, downloads, reserved = soularr._enqueue_multi(
                album, ft_plan["multi"], allowed_filetype, match_info)
        if ok:
            entry = {
                "files": downloads,
                "filetype": allowed_filetype,
                "title": album["title"],
                "artist": album["artistName"],
                # releaseDate may be absent or null for some Seekr records.
                "year": (album.get("releaseDate") or "")[0:4],
                "release_type": album.get("release_type", "Album"),
                "track_count": plan["track_count"],
                "match_ratio": match_info.get("ratio"),
                # Windowed extras (additive; ignored by the importer and the batch path).
                "reserved_users": reserved,
                "album": album,
                "admit_retries": plan.get("admit_retries", 0),
                # The cover image, best-effort (artwork_files): never a "file".
                "extras": match_info.get("extras", []),
            }
            # Phase 4.4: this is the admit-worker write. With enqueue_workers > 1 it
            # runs on a background pool thread concurrently with _poll_cycle's
            # grab_list iteration/serialization, so the single insert is guarded by
            # grab_list_lock (uncontended, hence behaviour-identical, when inline).
            with soularr.grab_list_lock:
                grab_list[album_id] = entry
            # Journal it NOW, not when the driver next drains this admit. From
            # here slskd holds live transfers for the album, and a kill before
            # the drain (stop grace expiring, OOM, crash) would leave them
            # downloading with no journal entry for the next start to resume.
            # save_grab_list_locked snapshots under grab_list_lock, so this is
            # safe from a pool thread (import threads already save the same way).
            #
            # The admit has ALREADY happened -- the transfers are live and the
            # entry is in grab_list -- so a failure here must not be reported as
            # one. Raised out of this function it reached _admit_one's crash
            # branch, which accounts a crash as a miss: the album was un-wanted
            # while it downloaded. Unjournaled, the album is still in memory and
            # rides out on the next save; only a kill before then loses it.
            try:
                soularr.save_grab_list_locked(soularr.grab_list_file_path, grab_list)
            except Exception:                        # noqa: BLE001
                logger.warning(
                    f"Admitted {artist_name} - {album_title} (ID: {album_id}) but "
                    f"could not journal it yet; it is in flight and will be "
                    f"journaled by the next save.",
                    exc_info=True,
                )
            return True
    logger.info(f"All candidates exhausted for {artist_name} - {album_title}")
    failed_grab.append(album)
    if record_no_match:
        soularr.stats_record_wanted(album, "no_match")
        soularr.account_failed_album(album)
    return False


def _admit_one(album, grab_list, failed_grab, admit_retries_by_id):
    """
    Admit a SINGLE album: search → match → enqueue, inserting it into grab_list on
    success. Returns (outcome, album) where outcome is one of "queued",
    "failed_search", "no_match", "download_fail", "stopped" (the operator stopped
    the stack mid-admission), "failed_grab" (worker crash). The
    outcome→accounting mapping is deliberately NOT done here — it is applied once,
    single-threaded, by _record_admit_outcome — so this body is identical whether it
    runs inline (_refill) or on the Phase 4.4 background admit pool.

    grab_list mutation happens only inside enqueue_plan, guarded by grab_list_lock,
    so this is safe to run on a background pool thread concurrently with the poll.
    """
    try:
        # The admission half of the claim fence. filter_list screened this album
        # when the backlog was ASSEMBLED; the window admits from that backlog
        # later, so an album abandoned in between would still be searched,
        # matched and enqueued -- spending bandwidth and a peer slot on work this
        # stack has already given up. Asking again here is the same "ask at the
        # moment of the act, not once upstream" rule the import fence follows.
        #
        # Returns its own outcome so _record_admit_outcome can record NOTHING:
        # nothing was learned about the album, only that contact with Seekr was
        # lost.
        if soularr.is_abandoned(album["id"]):
            logger.info(
                f"Not admitting abandoned album (claim could not be renewed): "
                f"{album['artistName']} - {album['title']} (ID: {album['id']})")
            return "abandoned", album
        # The operator's stop, asked at the same two moments: before spending a
        # search, and again before enqueueing the one that just finished (a
        # search runs for tens of seconds, and a stop landing during it would
        # otherwise enqueue downloads the stop pass then has to cancel). A plain
        # pause does not stop an admit already under way; a stop does.
        #
        # Process shutdown is asked at the same two moments, and matters more:
        # the stop grace is finite, so a download enqueued after SIGTERM is
        # likely to be killed before the shutdown path journals it, and the
        # restarted daemon then cannot know it exists. That orphaned four albums
        # on store5 (2026-09-23): enqueued 32-51s after the signal, killed at
        # ~60s, downloaded by slskd with nothing tracking them. Reported as
        # "stopped" -- nothing was learned about the album, so it records
        # nothing and hands the claim back.
        if soularr.stop_event.is_set() or soularr.shutdown_event.is_set():
            return "stopped", album
        if not soularr.search_for_album(album):
            soularr.handle_search_failure(album)
            return "failed_search", album
        plan = soularr._match_album(album)
        if plan is soularr.FOLDERS_UNREADABLE:
            return "unreadable", album
        if plan is None:
            return "no_match", album
        plan["admit_retries"] = admit_retries_by_id.get(album["id"], 0)
        if soularr.stop_event.is_set() or soularr.shutdown_event.is_set():
            if soularr.shutdown_event.is_set():
                logger.info(
                    f"Shutdown requested; not enqueueing {album['artistName']} - "
                    f"{album['title']} (ID: {album['id']}). It stays wanted.")
            return "stopped", album
        ok = soularr.enqueue_plan(plan, grab_list, failed_grab)
        return ("queued" if ok else "download_fail"), album
    except Exception:
        logger.exception(
            f"Worker crashed admitting {album['artistName']} - {album['title']}"
        )
        return "failed_grab", album
    finally:
        # search_cache[album_id] is only needed during match; drop it so a long
        # windowed/daemon stream doesn't accumulate every album's results.
        soularr.search_cache.pop(album["id"], None)


def _record_admit_outcome(outcome, album, failed_grab, failed_search, no_match_ids):
    """
    Apply one admit outcome to the accounting lists and return 1 if the album was
    queued, else 0. Called single-threaded (on the driver thread) for BOTH the
    inline and pooled paths so accounting parity (Invariant C) is preserved
    regardless of admit concurrency.

      - failed_search: like the batch path, recorded in failed_search, AND in
        no_match_ids so the claim loop does not ask for it straight back (see
        below).
      - no_match: _match_album already accounted it (denylist/Seekr); record it like
        the batch path (failed_grab) and as a no_match so it isn't treated as a
        per-peer download failure.
      - download_fail: enqueue_plan already appended to failed_grab and accounted it;
        only mark it a no_match here.
      - abandoned: the claim could not be renewed, so the album was never
        admitted. Recorded as NOTHING -- see below.
      - stopped: the operator stopped the stack mid-admission. Also NOTHING,
        for the same reason; the release below hands the album straight back.
      - unreadable: no candidate matched, but most candidate folders could not
        be fetched (search._folders_unreadable). Not accounted: a miss nobody
        could check is not evidence the album is absent. But it is put in
        no_match_ids, which only keeps THIS stack from re-claiming it until the
        next wanted-list refresh (see below).
      - failed_grab (worker crash): record + account as a miss.
    """
    if outcome == "queued":
        return 1
    # EVERY OTHER OUTCOME MEANS THE ALBUM IS NO LONGER THIS STACK'S. It has left
    # the backlog (the driver releases its checkout right after this call) and
    # it is not in grab_list, so nothing here will look at it again -- and for
    # the outcomes that deliberately leave it WANTED, that made it wanted,
    # leased and unclaimable by the whole fleet.
    #
    # Done HERE rather than at each accounting site because this function is
    # already the one single-threaded place an admit outcome is applied, and it
    # is the branch point a new outcome gets added to. A release per accounting
    # site is four places to forget; this is one, and it cannot be bypassed by
    # an outcome that skips accounting on purpose ("abandoned" below) or by one
    # accounted somewhere else ("no_match", "download_fail").
    #
    # "abandoned" is harmless to include: _abandon has already dropped the local
    # hold, so release_if_held finds nothing and makes no call.
    soularr.claims.release_if_held([album["id"]])
    # no_match_ids is the claim loop's exclusion (claim_on_demand's `accounted`)
    # until the refresher's _resolve_stale_failures clears it, once per
    # wanted_refresh_interval. That clearing is what spaces retries in time.
    # MEASURED 2026-09-28: failed_search and unreadable used to skip it, so the
    # same stack re-claimed the album within a minute (Seekr's queue order is
    # deterministic) -- a 0-result album spent all max_search_failures strikes
    # in ~3 minutes and was un-wanted, and an unreadable one was searched every
    # 1-2 minutes for ever. Both must wait for a refresh like a no_match does.
    if outcome == "unreadable":
        # Excluded here only; still accounted as nothing (see the next branch).
        no_match_ids.add(album["id"])
        return 0
    if outcome in ("abandoned", "stopped"):
        # Deliberately accounted as nothing at all: no failed_grab, no
        # no_match_ids, no account_failed_album. Nothing was learned about
        # whether the album is obtainable, only that this stack lost contact
        # with Seekr, and the album belongs to whoever holds it now.
        #
        # This branch is REQUIRED, not tidy: the else-branch below treats an
        # unrecognised outcome as a worker crash and accounts it as a miss,
        # which would feed the denylist and could un-want the album on no
        # evidence.
        return 0
    if outcome == "failed_search":
        failed_search.append(album)
        no_match_ids.add(album["id"])
    elif outcome == "no_match":
        failed_grab.append(album)
        no_match_ids.add(album["id"])
    elif outcome == "download_fail":
        no_match_ids.add(album["id"])
    else:  # failed_grab (worker crash)
        # NOTE FOR ANYONE ADDING A NEW FAILURE MODE ABOVE: this branch is an
        # AMPLIFIER. account_failed_album removes the album from Seekr's wanted
        # list (immediately when the denylist is off, else at
        # max_search_failures), so ANY unexpected exception in _admit_one --
        # including one that says nothing about whether the album is obtainable
        # -- ends with the album deleted from the queue.
        #
        # That is not theoretical. A Seekr endpoint once returned albums without
        # their `media` track listing; _match_album raised KeyError, landed
        # here, and every claimed album was silently un-wanted while the claim
        # machinery looked perfectly healthy. See
        # docs/superpowers/handoffs/2026-08-31-claim-payload-contract-handoff.md.
        #
        # So: a new outcome that means "this stack is not going to handle the
        # album" needs its OWN branch returning 0 without accounting (as
        # "abandoned" does). Falling through to here converts "we could not try"
        # into "it does not exist".
        failed_grab.append(album)
        no_match_ids.add(album["id"])
        soularr.account_failed_album(album)
    return 0


def _refill(batch, grab_list, failed_grab, failed_search, no_match_ids, admit_retries_by_id=None):
    """
    Just-in-time window refill: search → match → enqueue each album in `batch`,
    admitting successes into grab_list. Mirrors search_and_queue's parallel
    pipeline (one worker per album) so a peer is enqueued seconds after it is
    matched (freshness). Returns the number of albums newly admitted.

    This is the INLINE admit path (enqueue_workers == 1): the search workers run the
    batch to completion, then the outcomes are mapped on this (driver) thread. The
    Phase 4.4 pooled path instead submits _admit_one tasks to a persistent pool and
    drains them across poll cycles, but both reuse _admit_one / _record_admit_outcome
    so accounting parity (§5.4 / §7.4) is identical.
    """
    admit_retries_by_id = admit_retries_by_id or {}

    def process(album):
        return soularr._admit_one(album, grab_list, failed_grab, admit_retries_by_id)

    workers = max(1, soularr.search_workers)
    if workers <= 1 or len(batch) <= 1:
        outcomes = [process(album) for album in batch]
    else:
        outcomes = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(process, album) for album in batch]
            for future in as_completed(futures):
                outcomes.append(future.result())

    queued = 0
    for outcome, album in outcomes:
        queued += soularr._record_admit_outcome(
            outcome, album, failed_grab, failed_search, no_match_ids
        )
    return queued


def search_and_queue(albums):
    grab_list = {}
    failed_grab = []
    failed_search = []

    if soularr.per_artist_search:
        return soularr._search_and_queue_per_artist(albums, grab_list, failed_search, failed_grab)

    if soularr.search_workers <= 1:
        # Original sequential behavior: search and enqueue interleaved per album.
        for album in albums:
            if soularr.search_for_album(album):
                if not soularr.find_download(album, grab_list):
                    failed_grab.append(album)
            else:
                # Account for (and possibly remove) the album right away so a
                # restart mid-cycle won't re-search it.
                soularr.handle_search_failure(album)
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
    logger.info(f"Processing albums with {soularr.search_workers} parallel workers")

    def process_album(album):
        try:
            if not soularr.search_for_album(album):
                # Account for (and possibly remove) the album right away so a
                # restart mid-cycle won't re-search it. Thread-safe.
                soularr.handle_search_failure(album)
                return "failed_search", album
            if soularr.find_download(album, grab_list):
                return "queued", album
            return "failed_grab", album
        except Exception:
            # A crashed worker must not abort the batch; record it and continue.
            logger.exception(
                f"Worker crashed processing {album['artistName']} - {album['title']}"
            )
            return "failed_grab", album

    with ThreadPoolExecutor(max_workers=soularr.search_workers) as executor:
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
        if soularr.search_for_album(album):
            if soularr.find_download(album, grab_list):
                return "queued"
            return "failed_grab"
        # Account for (and possibly remove) the album right away so a restart
        # mid-cycle won't re-search it. Thread-safe.
        soularr.handle_search_failure(album)
        return "failed_search"

    def _process_album(album, shared_results):
        # Matched in the broad pass — no extra per-album search. find_download
        # only reads `shared_results`, so it is safe to share across the artist's
        # albums concurrently. record_outcome=False: a broad miss is not a failure
        # (the per-album fallback below records the real outcome), so it must not
        # emit a spurious "no_match" stat that double-counts the album.
        if shared_results is not None and soularr.find_download(album, grab_list, shared_results, record_outcome=False):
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
        if len(group_albums) >= soularr.artist_search_min_albums:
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

    if soularr.search_workers <= 1:
        # Sequential: iterate groups in order. A broad-eligible group runs one
        # artist search, then matches each album against the shared dict (which is
        # released when the group finishes). Direct groups go straight to the
        # per-album fallback.
        for artist, group_albums in groups.items():
            if artist in broad_groups:
                try:
                    shared = soularr.search_for_artist(artist)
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
    logger.info(f"Processing albums per-artist with {soularr.search_workers} parallel workers")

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

        with ThreadPoolExecutor(max_workers=soularr.search_workers) as executor:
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
    wave_size = max(1, min(soularr.search_workers, soularr.broad_search_concurrency))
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
                executor.submit(soularr.search_for_artist, artist): artist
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
        soularr.trim_memory()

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
