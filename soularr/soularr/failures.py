"""
Failure accounting: the failure list file, search-failure handling, removing
failed albums from Seekr, and the run summary/denylist reconciliation.
"""
import logging

import soularr

logger = logging.getLogger("soularr")


def reset_failure_list():
    """
    Truncates failure_list.txt at the start of a process run so it reflects only
    the current invocation. Both handle_search_failure (during the search phase)
    and purge_failed_from_wanted (for download failures) append to it as failures
    occur, so it must be cleared up front rather than overwritten at the end.
    """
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
    """
    soularr.stats_record_wanted(album, "search_failed")
    soularr.account_failed_album(album)


def account_failed_album(album):
    """
    Search-side failure accounting for an album that could not be obtained from
    this run's search results. Covers two cases that are equivalent for the
    album's fate: the search returned nothing at all (handle_search_failure), or
    it returned results but no usable candidate matched and nothing was enqueued
    (a "no match"; see find_download/grab_most_wanted). Both mean the album can't
    be satisfied from search this run, so both feed the same search denylist.

    Increments the album's denylist failure count and removes it from Seekr's
    wanted list — but only once it has reached max_search_failures (or whenever the
    denylist is disabled), so a single transient failure won't permanently drop an
    album when the denylist is on. Thread-safe; safe to call from parallel search
    workers. Does not record statistics — the caller records the specific outcome
    (search_failed vs no_match) so the two stay distinct on the stats page.
    """
    with soularr.search_failure_lock:
        should_delete = soularr.remove_wanted_on_failure
        if soularr.enable_search_denylist:
            denylist = soularr.load_search_denylist(soularr.denylist_file_path, soularr.denylist_decay_hours)
            soularr.update_search_denylist(denylist, album["id"], False)
            soularr.save_search_denylist(soularr.denylist_file_path, denylist)
            if should_delete:
                should_delete = soularr.is_search_denylisted(denylist, album["id"], soularr.max_search_failures)
            else:
                logger.info(
                    f"Search failed for album {album['id']}; left in Seekr wanted list "
                    f"(remove_wanted_on_failure is off)"
                )
        if should_delete:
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
    if not soularr.enable_search_denylist:
        return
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
    """
    deleted = []
    for album in albums:
        if soularr.delete_from_wanted(album["id"]):
            deleted.append(album)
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
