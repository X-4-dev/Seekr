"""
Failure accounting: the failure list file, search-failure handling, removing
failed albums from discogsr, and the run summary/denylist reconciliation.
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
        open(soularr.failure_file_path, "w").close()
    except IOError as ex:
        logger.warning(f"Could not reset failure list at {soularr.failure_file_path}: {ex}")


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
                    f"Search failed for album {album['id']}; left in discogsr wanted list "
                    f"(remove_wanted_on_failure is off)"
                )
        if should_delete and soularr.delete_from_wanted(album["id"]):
            with open(soularr.failure_file_path, "a") as f:
                f.write(f"{album['artistName']} - {album['title']}\n")


def purge_failed_from_wanted(all_failed):
    """
    Deletes failed albums from discogsr's wanted list. If the denylist is
    enabled, only deletes albums that have now hit max_search_failures —
    a single transient failure won't permanently drop an album.
    Writes a record of every DELETE'd album to failure_list.txt.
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
                f"threshold — leaving in discogsr wanted list for retry"
            )
    else:
        to_delete = all_failed
    if not to_delete:
        return
    deleted = []
    for album in to_delete:
        if soularr.delete_from_wanted(album["id"]):
            deleted.append(album)
    if deleted:
        # Append: the failure list is reset once per run (reset_failure_list) and
        # search failures may already have written entries earlier in the cycle.
        with open(soularr.failure_file_path, "a") as f:
            for album in deleted:
                f.write(f"{album['artistName']} - {album['title']}\n")
        logger.info(f"Removed {len(deleted)} failed album(s) from discogsr wanted list; record written to {soularr.failure_file_path}")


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
    denylist = soularr.load_search_denylist(soularr.denylist_file_path, soularr.denylist_decay_hours)
    for album in all_failed:
        soularr.update_search_denylist(denylist, album["id"], False)
    for album_id in grab_list:
        soularr.update_search_denylist(denylist, album_id, True)
    soularr.save_search_denylist(soularr.denylist_file_path, denylist)
