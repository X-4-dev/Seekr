"""
Failure accounting: the failure list file, search-failure handling, removing
failed albums from Seekr, and the run summary/denylist reconciliation.
"""
import logging

import soularr
from soularr import claims

logger = logging.getLogger("soularr")


def reset_failure_list():
    """
    Truncates failure_list.txt at the start of a process run so it reflects only
    the current invocation. Both handle_search_failure (during the search phase)
    and purge_failed_from_wanted (for download failures) append to it as failures
    occur, so it must be cleared up front rather than overwritten at the end.

    Also drops the disrupted-search markers, which are per-run for the same
    reason. They normally retire themselves the moment an album is searched again
    (see search_for_album), so this only sweeps up albums that were never
    re-attempted before the run ended.
    """
    soularr.clear_all_search_disruptions()
    try:
        open(soularr.failure_file_path, "w", encoding="utf-8").close()
    except IOError as ex:
        logger.warning(f"Could not reset failure list at {soularr.failure_file_path}: {ex}")


def handle_search_failure(album):
    """
    Accounts for a failed search the instant it happens instead of deferring to
    the end-of-run purge. This makes a mid-cycle stop/start safe: an album we've
    already given up on this run won't be fetched and re-searched again.

    Records the "search_failed" outcome and then runs the shared search-side
    failure accounting (see account_failed_album). Thread-safe; safe to call from
    parallel search workers.

    A search that failed because slskd is unavailable is not a failure of the
    album, so it is not recorded as one either: the outcome would land on the
    stats page as thousands of bogus search_failed rows for one outage.
    """
    if not soularr.slskd_available():
        logger.warning(
            f"Search could not run for album {soularr.album_label(album)} because "
            f"slskd is unavailable; not counting it as a search failure."
        )
        return
    if soularr.search_was_disrupted(album["id"]):
        logger.warning(
            f"The search for album {soularr.album_label(album)} was cut short by slskd "
            f"(it has since recovered); not counting it as a search failure."
        )
        return
    soularr.stats_record_wanted(album, "search_failed")
    soularr.account_failed_album(album)


def account_failed_album(album):
    """Wrapper that guarantees the lease goes back, whichever way _account ends.

    Reaching here means this stack could not obtain the album this run, and by
    then it is out of the backlog and out of grab_list on every path -- so
    nothing will work it again, whether or not the album stays wanted. Three of
    the four exits below deliberately LEAVE it wanted (an slskd outage, a
    disrupted search, and a failure count under the retry budget), and each of
    those was keeping the lease: wanted, leased, and unclaimable by any stack
    including this one, for the life of the daemon.

    A try/finally rather than a release before each return, because the thing
    that made this a bug is that the exits are easy to add and easy to miss --
    the budget branch alone is unreachable on the production config
    (max_search_failures = 1) and so was invisible on the live fleet while
    being the whole failure for anyone who raised it.
    """
    try:
        _account_failed_album(album)
    finally:
        claims.release_if_held([album["id"]])


def _account_failed_album(album):
    """
    Search-side failure accounting for an album that could not be obtained from
    this run's search results. Covers two cases that are equivalent for the
    album's fate: the search returned nothing at all (handle_search_failure), or
    it returned results but no usable candidate matched and nothing was enqueued
    (a "no match"; see find_download/grab_most_wanted). Both mean the album can't
    be satisfied from search this run, so both feed the same search denylist.

    Neither conclusion can be drawn while slskd is unavailable: an outage makes
    every album look like it has no results, so accounting one would be reasoning
    from a false premise. The album is left completely untouched — no denylist
    strike either, because burning strikes through an outage would drop the album
    the moment slskd came back, which is the same bug one cycle later.

    Increments the album's denylist failure count and removes it from Seekr's
    wanted list — but only once it has reached max_search_failures (or whenever the
    denylist is disabled), so a single transient failure won't permanently drop an
    album when the denylist is on. Thread-safe; safe to call from parallel search
    workers. Does not record statistics — the caller records the specific outcome
    (search_failed vs no_match) so the two stay distinct on the stats page.
    """
    if not soularr.slskd_available():
        logger.warning(
            f"Not accounting a failure for album {soularr.album_label(album)}: slskd is "
            f"unavailable, so the album has not actually been searched."
        )
        return
    if soularr.search_was_disrupted(album["id"]):
        logger.warning(
            f"Not accounting a failure for album {soularr.album_label(album)}: its search "
            f"was cut short by slskd, so nothing was established about the album."
        )
        return
    # The failure TALLY is kept unconditionally, and it is what gives
    # remove_wanted_on_failure a retry budget. It used to be kept only when
    # enable_search_denylist was on -- which ships OFF -- so on default settings
    # max_search_failures was inert and ONE failed search deleted the album from
    # Seekr for good. Neither setting's documentation said so, and the two read
    # as if they compose.
    #
    # MEASURED on the test stack 2026-09-02: 18 of 23 searched albums were
    # un-wanted inside four minutes, each on its first attempt, including
    # Nirvana's Nevermind after a 6.0s search.
    #
    # enable_search_denylist still gates the only thing it ever named: whether a
    # tallied album is SKIPPED on future runs (matching.filter_list, which reads
    # the tally behind that flag and is unchanged). Off means "keep retrying it",
    # which is exactly what a budget is for -- not "give up immediately".
    with soularr.search_failure_lock:
        denylist = soularr.load_search_denylist(
            soularr.denylist_file_path, soularr.denylist_decay_hours)
        soularr.update_search_denylist(denylist, album["id"], False)
        soularr.save_search_denylist(soularr.denylist_file_path, denylist)
        if not soularr.remove_wanted_on_failure:
            logger.info(
                f"Search failed for album {soularr.album_label(album)}; left in Seekr "
                f"wanted list (remove_wanted_on_failure is off)"
            )
            return
        failures = denylist.get(str(album["id"]), {}).get("failures", 0)
        if not soularr.is_search_denylisted(
                denylist, album["id"], soularr.max_search_failures):
            logger.info(
                f"Search failed for album {soularr.album_label(album)} "
                f"({failures}/{soularr.max_search_failures}); left in Seekr's "
                f"wanted list to be retried."
            )
            return
        _delete_and_record([album])


def clear_search_denylist_entry(album_id):
    """
    Success-side denylist clearing: drop an album's accumulated search-failure
    tally the moment it is successfully downloaded (imported or parked for
    review). Historically update_denylist_from_results cleared successes at the
    end of a cycle from grab_list — but import threads now remove their album
    from grab_list as soon as the import finishes (Phase 4.8), so a success no
    longer reaches that call and its stale failure count would linger until
    decay, penalising the album if it is ever re-wanted. Thread-safe (called
    from concurrent import threads); a no-op when the denylist is disabled or
    the album has no entry.
    """
    # No longer gated on enable_search_denylist: since the tally is kept
    # unconditionally (it is remove_wanted_on_failure's retry budget), a success
    # must clear it unconditionally too. Leaving the old gate here would let an
    # album that fails twice, succeeds, then fails once more be deleted on that
    # third failure with a budget of three -- the tally would carry across a
    # success it should have retired.
    with soularr.search_failure_lock:
        denylist = soularr.load_search_denylist(soularr.denylist_file_path, soularr.denylist_decay_hours)
        if str(album_id) in denylist:
            soularr.update_search_denylist(denylist, album_id, True)
            soularr.save_search_denylist(soularr.denylist_file_path, denylist)


def _delete_and_record(albums):
    """
    Shared purge tail: DELETE each album from Seekr's wanted list and append the
    successfully deleted ones to failure_list.txt (append: the failure list is
    reset once per run and earlier failures may already have written entries).
    Returns the albums actually deleted — a failed DELETE leaves its album
    wanted, and callers use the returned list to decide what to retry.

    Every failure-side removal (search misses, no-match, the per-peer download
    give-up) passes through here, which makes this the one place that can promise
    an slskd outage never empties the queue. Each caller has its own reason to
    give up on an album, but all of those reasons are conclusions drawn from what
    slskd reported; while slskd is unavailable none of them hold, so nothing is
    deleted and nothing is written to the failure list. The albums simply stay
    wanted and are retried once slskd is back.

    (Successful imports remove their album by calling delete_from_wanted directly
    — the library genuinely has it, which is true regardless of slskd — so this
    gate deliberately does not sit in that path.)
    """
    if not soularr.slskd_available():
        logger.warning(
            f"slskd is unavailable — leaving {len(albums)} failed album(s) in the "
            f"Seekr wanted list instead of dropping them; they will be retried "
            f"once slskd is back."
        )
        return []
    # An album whose search slskd cut short still reaches the end-of-run purge —
    # the driver put it in failed_search before the accounting refused it — so the
    # filter has to be here too, not only in account_failed_album. Unlike the
    # outage check above this is per-album: genuine misses in the same batch are
    # still dropped.
    keep = [a for a in albums if soularr.search_was_disrupted(a["id"])]
    if keep:
        logger.warning(
            f"Leaving {len(keep)} album(s) in the Seekr wanted list: their searches "
            f"were cut short by slskd rather than genuinely failing."
        )
        kept_ids = {a["id"] for a in keep}
        albums = [a for a in albums if a["id"] not in kept_ids]
    deleted = []
    for album in albums:
        if soularr.delete_from_wanted(
                album["id"],
                f"gave up after {soularr.max_search_failures} failed search(es)"):
            deleted.append(album)
    # This worker is done with every album that reached here -- both the ones it
    # dropped and the `keep` ones it deliberately left wanted -- so release their
    # claims. Holding a lease on an album that is still wanted would keep every
    # other stack away from it until the lease expired, which for the `keep` set
    # is precisely the retry this function is trying to preserve.
    claims.release([a["id"] for a in albums] + [a["id"] for a in keep])
    if deleted:
        with open(soularr.failure_file_path, "a", encoding="utf-8") as f:
            for album in deleted:
                f.write(f"{album['artistName']} - {album['title']}\n")
    return deleted


def purge_failed_from_wanted(all_failed):
    """
    Deletes failed albums from Seekr's wanted list. If the denylist is
    enabled, only deletes albums that have now hit max_search_failures —
    a single transient failure won't permanently drop an album.
    Writes a record of every DELETE'd album to failure_list.txt and returns
    the albums actually deleted.
    """
    if soularr.enable_search_denylist:
        denylist = soularr.load_search_denylist(soularr.denylist_file_path, soularr.denylist_decay_hours)
        to_delete = [
            album for album in all_failed
            if soularr.is_search_denylisted(denylist, album["id"], soularr.max_search_failures)
        ]
        if len(to_delete) < len(all_failed):
            logger.info(
                f"{len(all_failed) - len(to_delete)} failure(s) below max_search_failures "
                f"threshold — leaving in Seekr wanted list for retry"
            )
    else:
        to_delete = all_failed
    if not to_delete:
        return []
    deleted = _delete_and_record(to_delete)
    if deleted:
        logger.info(f"Removed {len(deleted)} failed album(s) from Seekr wanted list; record written to {soularr.failure_file_path}")
    return deleted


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


def purge_exhausted_download_albums(failed_grab):
    """
    Album-level give-up backstop for the per-peer download blocklist. Removes from
    Seekr's wanted list any album that has now failed downloads from at least
    max_download_failures distinct peers (within the decay window — the count
    comes from the persisted blocklist, whose expired entries are pruned on load).
    Albums below the threshold stay wanted and are retried from other peers next
    run. Writes a record of every removed album to failure_list.txt.

    Counting distinct peers (not total attempts) means an album with a single
    repeatedly-failing peer never crosses the threshold — that case is left to
    block decay rather than a permanent give-up. max_download_failures <= 0
    disables the backstop entirely (pure decay). Returns the albums actually
    deleted.
    """
    threshold = soularr.max_download_failures
    if threshold <= 0:
        return []
    exhausted = [
        album for album in failed_grab
        if soularr.count_blocked_peers(
            soularr.download_blocklist, album["id"], soularr.max_peer_download_failures
        ) >= threshold
    ]
    if not exhausted:
        return []
    deleted = _delete_and_record(exhausted)
    if deleted:
        logger.info(
            f"Gave up on {len(deleted)} album(s) after failed downloads from "
            f">= {threshold} distinct peer(s); removed from Seekr wanted list. "
            f"Record written to {soularr.failure_file_path}"
        )
    return deleted


def update_denylist_from_results(all_failed, grab_list):
    """Updates and saves the search denylist based on this run's successes and failures."""
    denylist = soularr.load_search_denylist(soularr.denylist_file_path, soularr.denylist_decay_hours)
    for album in all_failed:
        soularr.update_search_denylist(denylist, album["id"], False)
    for album_id in grab_list:
        soularr.update_search_denylist(denylist, album_id, True)
    soularr.save_search_denylist(soularr.denylist_file_path, denylist)
