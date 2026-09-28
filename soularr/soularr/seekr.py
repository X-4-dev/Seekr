"""
Seekr wanted-records API: fetching the wanted list and removing albums from it.
"""
import logging
import threading

import requests

import soularr

logger = logging.getLogger("soularr")

# Albums whose DELETE failed, retried at the start of the next cycle.
#
# IN MEMORY, deliberately. The failure this closes is a transient Seekr blip in a
# long-running daemon; a restart drops the set and costs one re-download, which
# is exactly what happens without any retry at all, so the worst case is no worse
# than the status quo. A persisted queue would buy the restart case and bring a
# new state file with its own lifecycle -- and Soularr's persistent state has a
# history of surviving into situations it was never meant to (control.json
# re-triggering a run on restart).
#
# album_id -> retries already spent. Written from import worker threads
# (monitor.threaded_import) and read from the cycle driver, so it takes a lock.
_MAX_WANTED_DELETE_RETRIES = 3
_MAX_PENDING_WANTED_DELETES = 1000
_pending_wanted_deletes = {}
# album_id -> why it was leaving the wanted list, so a retry a cycle later can
# still say. Parallel to _pending_wanted_deletes and cleared with it.
_pending_wanted_reasons = {}
_pending_wanted_lock = threading.Lock()


def record_failed_wanted_delete(album_id, reason="reason not recorded"):
    """Remember an album whose removal from the wanted list failed.

    The reason rides along in a PARALLEL map rather than in the value, so a
    retry a cycle later still says why the album is leaving ("imported" reads
    very differently from "gave up"). Kept separate deliberately: the attempts
    counter is the retry state every caller and test already reasons about, and
    folding a second field into it would change that shape for a log string.
    """
    if album_id is None:
        return
    with _pending_wanted_lock:
        if album_id in _pending_wanted_deletes:
            return
        if len(_pending_wanted_deletes) >= _MAX_PENDING_WANTED_DELETES:
            # A total Seekr outage fails every album in the run. Retrying the
            # first thousand is plenty to establish whether Seekr is back; the
            # rest self-heal through the duplicate path.
            return
        _pending_wanted_deletes[album_id] = 0
        _pending_wanted_reasons[album_id] = reason


def pending_wanted_delete_count():
    with _pending_wanted_lock:
        return len(_pending_wanted_deletes)


def clear_pending_wanted_deletes():
    with _pending_wanted_lock:
        _pending_wanted_deletes.clear()
        _pending_wanted_reasons.clear()


def retry_pending_wanted_deletes():
    """Re-attempt the DELETEs that failed earlier. Returns the number still pending.

    Called from collect_wanted_records BEFORE the wanted list is fetched, which
    is the whole point: an album removed here is absent from the list this cycle
    works from, so it is never re-searched. Run it after the fetch and the album
    is already in hand and gets downloaded again regardless.

    Gives up on an album after _MAX_WANTED_DELETE_RETRIES so a permanent
    condition (a wrong API key, say) cannot leave a retry running every cycle for
    the life of the process. Giving up is not data loss: the album stays wanted,
    is downloaded once more, and the duplicate path removes it then.
    """
    with _pending_wanted_lock:
        pending = list(_pending_wanted_deletes.items())
    if not pending:
        return 0
    logger.info(f"Retrying {len(pending)} failed wanted-list removal(s) from an earlier cycle.")
    for album_id, attempts in pending:
        with _pending_wanted_lock:
            reason = _pending_wanted_reasons.get(album_id, "reason not recorded")
        # Not under the lock: this is network I/O, and an import thread must stay
        # free to record its own failure while it runs.
        if soularr.delete_from_wanted(album_id, reason):
            with _pending_wanted_lock:
                _pending_wanted_deletes.pop(album_id, None)
                _pending_wanted_reasons.pop(album_id, None)
            continue
        with _pending_wanted_lock:
            if album_id not in _pending_wanted_deletes:
                continue
            attempts += 1
            if attempts >= _MAX_WANTED_DELETE_RETRIES:
                del _pending_wanted_deletes[album_id]
                _pending_wanted_reasons.pop(album_id, None)
                give_up = True
            else:
                _pending_wanted_deletes[album_id] = attempts
                give_up = False
        if give_up:
            logger.warning(
                f"Giving up on removing album {soularr.album_label(album_id)} from "
                f"Seekr's wanted list after {attempts} attempt(s). It stays wanted, "
                f"so it will be downloaded again and dropped as a duplicate on "
                f"arrival."
            )
    return pending_wanted_delete_count()


def _seekr_headers() -> dict:
    """
    Auth headers for outbound Seekr calls: {"X-API-Key": <key>} when
    soularr.seekr_api_key is set, else an empty dict (no header) so an
    unconfigured deploy keeps the original no-auth behaviour.
    """
    if soularr.seekr_api_key:
        return {"X-API-Key": soularr.seekr_api_key}
    return {}


def delete_from_wanted(album_id, reason="reason not recorded"):
    """
    Removes an album from Seekr's wanted list. Never raises — a Seekr
    blip should not crash the run. A missed DELETE leaves the album wanted (so
    it can be re-searched, or — after a successful import — even re-downloaded),
    so transient failures (connection/timeout/5xx) are retried a couple of times
    with a short backoff before giving up. A 4xx is a definitive answer and is
    not retried; 404 specifically is a definitive SUCCESS (no such album, so it
    is not wanted). Returns True when Seekr no longer wants the album, False
    otherwise.

    CALLERS MUST NOT DISCARD THE RESULT. This never raises, so False is the only
    signal that the album is still wanted; drop it and a failed DELETE reads
    exactly like a removal, and the album is downloaded again on every
    subsequent cycle. tests/test_seekr.py::TestDeleteFromWantedCallSites fails
    the build on a bare-expression call.
    """
    url = soularr.seekr_host_url.rstrip("/") + f"/albums/{album_id}/wanted"
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            response = requests.delete(url, headers=_seekr_headers(), timeout=10)
            response.raise_for_status()
            # SAY WHY. An album leaves the wanted list for opposite reasons --
            # "we have it now" and "we gave up on it" -- and this line used to
            # read identically for both, so a log full of removals was
            # unreadable: in a four-minute run on the test stack 2026-09-02 it
            # took cross-referencing download folder mtimes to tell which of 18
            # removals were successes (three of them) and which were give-ups.
            logger.info(
                f"Removed album {soularr.album_label(album_id)} from Seekr "
                f"wanted list ({reason})")
            return True
        except requests.exceptions.RequestException as ex:
            status = getattr(getattr(ex, "response", None), "status_code", None)
            if status == 404:
                # Seekr 404s when the album ROW does not exist (its
                # unmark_album_wanted raises "Album not found"), and an album
                # that does not exist cannot be wanted — the caller's
                # postcondition already holds, so this is a success, not a
                # failure. It is the normal outcome after a dedupe merge deletes
                # the victim row: album_aliases maps (artist, title) to an id
                # rather than old id to survivor, so no DELETE for the old id can
                # ever succeed. Calling that a failure leaves the caller
                # re-downloading the album on every cycle, forever.
                logger.warning(
                    f"Album {soularr.album_label(album_id)} does not exist in Seekr "
                    f"(404); treating it as already removed from the wanted list. "
                    f"Many of these at once means seekr_host_url is wrong, not that "
                    f"the albums went away."
                )
                return True
            if status is not None and status < 500:
                logger.warning(
                    f"Failed to remove album {soularr.album_label(album_id)} from "
                    f"Seekr wanted list: {ex}")
                return False
            if attempt < attempts:
                soularr.time.sleep(2 * attempt)
                continue
            logger.warning(
                f"Failed to remove album {soularr.album_label(album_id)} from Seekr "
                f"wanted list after {attempts} attempt(s): {ex}"
            )
            return False


def get_records(raise_on_error=False) -> list:
    """
    Fetches the full wanted list from Seekr. The endpoint returns the
    entire list in a single JSON response with no pagination.

    NEVER truncated by max_albums_per_run. The one caller is the refresher's
    EVICTION read, which drops every pending album missing from this list: cut
    to Seekr's global first N (usually other stacks' leases), it evicted this
    stack's own pending work at every refresh (config drive 2026-09-28, F-14).
    max_albums_per_run caps what is CLAIMED, in cli._claim_limit.

    raise_on_error: by default a fetch failure returns [] so a Seekr blip never
    crashes a run — but that makes an outage indistinguishable from a genuinely
    empty wanted list. The continuous-mode backlog refresher needs the distinction
    (an "empty" list evicts its entire pending backlog), so it passes True to have
    failures propagate instead.
    """
    url = soularr.seekr_host_url.rstrip("/") + "/wanted"
    try:
        response = requests.get(url, headers=_seekr_headers(), timeout=30)
        response.raise_for_status()
        records = response.json()
    except requests.exceptions.RequestException as ex:
        logger.error(f"Failed to fetch wanted records from Seekr at {url}: {ex}")
        if raise_on_error:
            raise
        return []
    except ValueError as ex:
        logger.error(f"Seekr returned invalid JSON from {url}: {ex}")
        if raise_on_error:
            raise
        return []
    if not isinstance(records, list):
        logger.error(f"Seekr returned unexpected payload type {type(records).__name__}; expected list")
        if raise_on_error:
            raise ValueError(f"Seekr returned unexpected payload type {type(records).__name__}")
        return []
    logger.info(f"Fetched {len(records)} wanted record(s) from Seekr")
    # The wanted list is the main door albums come through, and the name is the
    # only thing that makes the id-keyed log lines downstream (removals, denylist
    # entries, per-peer blocks) greppable. See albumnames.
    soularr.remember_albums(records)
    return records


# Seekr's bound on ClaimRequest.exclude (main.py).
CLAIM_EXCLUDE_MAX = 5000


def claim_records(limit, raise_on_error=False, exclude=None) -> list:
    """Lease up to `limit` wanted albums from Seekr for this worker.

    Replaces get_records' fetch-everything model: with more than one stack
    running, an unclaimed list means every stack downloads every album.

    `limit` is the caller's free admission-window capacity, so a worker asks
    for exactly what it can start now. That is what keeps dispatch
    work-conserving across process boundaries without anyone having to declare
    which stack is faster.

    On failure this returns [] by default, matching get_records. Pass
    raise_on_error=True where an outage must stay distinguishable from an empty
    result -- under claiming, empty is ALSO the normal answer when other
    workers hold everything, so a caller that evicts state on empty needs the
    distinction MORE than it did before, not less.

    `exclude`: album ids this stack will not work right now (refused this
    cycle), so Seekr neither offers nor leases them. Sent only when non-empty,
    keeping the payload byte-identical for everything else; a Seekr too old to
    know the field ignores it, and backlog.claim_on_demand copes with that.
    """
    if limit <= 0:
        return []
    url = soularr.seekr_host_url.rstrip("/") + "/wanted/claim"
    payload = {"worker": soularr.worker_name, "limit": limit}
    if exclude:
        payload["exclude"] = sorted(exclude)[:CLAIM_EXCLUDE_MAX]
    try:
        response = requests.post(
            url, headers=_seekr_headers(), json=payload, timeout=30)
        response.raise_for_status()
        body = response.json()
    except requests.exceptions.RequestException as ex:
        logger.error(f"Failed to claim records from Seekr at {url}: {ex}")
        if raise_on_error:
            raise
        return []
    except ValueError as ex:
        logger.error(f"Seekr returned invalid JSON from {url}: {ex}")
        if raise_on_error:
            raise
        return []
    albums = body.get("albums") if isinstance(body, dict) else None
    if not isinstance(albums, list):
        # NOT an empty queue. Reading a malformed body as "no work available"
        # would idle the stack silently, which is the failure-as-plausible-value
        # shape this codebase keeps getting bitten by.
        logger.error(
            f"Seekr returned an unexpected claim payload from {url}: "
            f"{type(body).__name__}")
        if raise_on_error:
            raise ValueError("Seekr returned an unexpected claim payload")
        return []
    soularr.remember_albums(albums)
    logger.info(
        f"Claimed {len(albums)} album(s) from Seekr as {soularr.worker_name}")
    return albums


def resume_claims_remote(album_ids):
    """Ask Seekr for these PARTICULAR albums back. Returns the granted ones.

    For a stack resuming a download it already made: a clean stop released the
    lease, so by the time this worker imports, another stack may hold it. Seekr
    applies the ordinary eligibility rules -- still wanted, not held by anyone
    else, not the twin of an album another stack holds -- so an album that is no
    longer wanted is refused, which is the point: some other stack delivered it,
    and importing this copy would file a duplicate.

    RAISES on transport failure, deliberately, exactly like renew_claims_remote.
    The caller must be able to tell "Seekr says another stack holds it" from
    "Seekr could not be reached". Returning [] for both would make an outage
    look like a refusal, and every resumed album would be silently stranded.
    """
    album_ids = [int(a) for a in album_ids]
    if not album_ids:
        return []
    url = soularr.seekr_host_url.rstrip("/") + "/wanted/claim/resume"
    response = requests.post(
        url, headers=_seekr_headers(),
        json={"worker": soularr.worker_name, "album_ids": album_ids},
        timeout=30)
    response.raise_for_status()
    body = response.json()
    albums = body.get("albums") if isinstance(body, dict) else None
    if not isinstance(albums, list):
        # NOT "nothing granted". A malformed body read as a refusal would
        # strand an album this worker had every right to import.
        raise ValueError(
            f"Seekr returned an unexpected resume-claim payload from {url}: "
            f"{type(body).__name__}")
    soularr.remember_albums(albums)
    return albums


def adopt_claims_remote(album_ids):
    """A restarted stack's first claim call: resume these, release the rest.

    Like resume_claims_remote, but Seekr also drops every OTHER claim this worker
    holds -- the leases of albums a prior life kept and this one will not resume
    (see Seekr's POST /wanted/claim/adopt). An empty list is a real request
    ("I resume nothing"), not a no-op.

    A Seekr older than the route answers 404; that falls back to a plain resume,
    so the resumed albums are still renewed and only the release is lost (those
    leases lapse at the TTL, as they always did). RAISES on transport failure,
    like resume_claims_remote.
    """
    album_ids = [int(a) for a in album_ids]
    url = soularr.seekr_host_url.rstrip("/") + "/wanted/claim/adopt"
    response = requests.post(
        url, headers=_seekr_headers(),
        json={"worker": soularr.worker_name, "album_ids": album_ids},
        timeout=30)
    if response.status_code == 404:
        logger.info("Seekr has no /wanted/claim/adopt; resuming without "
                    "releasing leases left over from before the restart.")
        return soularr.resume_claims_remote(album_ids)
    response.raise_for_status()
    body = response.json()
    albums = body.get("albums") if isinstance(body, dict) else None
    if not isinstance(albums, list):
        raise ValueError(
            f"Seekr returned an unexpected adopt-claim payload from {url}: "
            f"{type(body).__name__}")
    soularr.remember_albums(albums)
    return albums


def renew_claims_remote(album_ids):
    """Renew this worker's claims. Returns the ids Seekr says it does NOT hold.

    RAISES on transport failure, deliberately. The caller must be able to tell
    "Seekr says you lost album 7" from "Seekr could not be reached": the safe
    response to the second is to abandon everything, and returning [] for both
    would silently disable fencing across the whole fleet while looking
    perfectly healthy.
    """
    url = soularr.seekr_host_url.rstrip("/") + "/wanted/claim/renew"
    response = requests.post(
        url, headers=_seekr_headers(),
        json={"worker": soularr.worker_name, "album_ids": sorted(album_ids)},
        timeout=15)
    response.raise_for_status()
    body = response.json()
    lost = body.get("lost") if isinstance(body, dict) else None
    if not isinstance(lost, list):
        raise ValueError("Seekr returned an unexpected renew payload")
    return lost


def release_claims_remote(album_ids):
    """Release claims. Never raises -- a failed release costs one lease
    interval of delay before the reaper does it anyway."""
    if not album_ids:
        return True
    url = soularr.seekr_host_url.rstrip("/") + "/wanted/claim/release"
    try:
        response = requests.post(
            url, headers=_seekr_headers(),
            json={"worker": soularr.worker_name,
                  "album_ids": sorted(album_ids)},
            timeout=15)
        response.raise_for_status()
        return True
    except (requests.exceptions.RequestException, ValueError) as ex:
        logger.warning(f"Failed to release {len(album_ids)} claim(s): {ex}")
        return False
