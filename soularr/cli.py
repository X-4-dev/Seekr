"""
Top-level orchestration: the per-cycle grab pipeline, resuming in-progress
downloads, and the program entry point (main).
"""
import os
import sys
import logging

import soularr

logger = logging.getLogger("soularr")


def grab_most_wanted(albums, in_flight=None):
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
    failures are treated as a per-peer problem: with enable_download_blocklist on
    (the default) each failed transfer temporarily blocks just that album+peer
    pair (recorded during monitoring) and the album stays wanted to be retried
    from another peer next run — it is not counted toward the search denylist, and
    is removed from discogsr only once it has failed downloads from
    max_download_failures distinct peers (the album-level give-up backstop). With
    the blocklist off, the legacy behaviour
    applies: download failures are deleted from discogsr here when
    remove_wanted_on_failure is set AND (denylist disabled OR the album has hit
    max_search_failures).

    in_flight holds albums still queued/downloading in slskd from a previous run
    (the persisted grab list). They were excluded from this cycle's search (so
    they're never re-enqueued) and are merged into the grab list here so they are
    monitored to completion in the same pass as the newly-queued albums. This is
    the single source of truth for what's in flight — there is no separate resume
    pass that could clobber the persisted state.
    """
    grab_list, failed_search, failed_grab = soularr.search_and_queue(albums)
    # The search phase churns through large search-response payloads that are
    # garbage by now; release them before the (potentially hours-long)
    # monitoring phase pins the high-water mark as resident memory.
    soularr.trim_memory()
    if in_flight:
        # Merge previously-in-flight albums in for monitoring. New search results
        # never key these album IDs (filter_list excluded them), so update() can't
        # overwrite a fresh grab with a stale entry.
        logger.info(f"Resuming {len(in_flight)} in-progress download(s) from previous run")
        grab_list.update(in_flight)
    soularr.log_grab_summary(grab_list, failed_grab)
    logger.info(f"Waiting for downloads... monitor at: {''.join([soularr.slskd_host_url, soularr.slskd_url_base, 'downloads'])}")
    soularr.monitor_downloads(grab_list, failed_grab)
    failed_grab = soularr.deduplicate_failed_grab(failed_grab)
    soularr.log_failures(failed_search, failed_grab)
    # Search failures were already handled (denylist + wanted removal) the instant
    # they happened in search_and_queue, so only download failures remain to
    # process here.
    if soularr.enable_search_denylist:
        # Successful grabs always clear any prior search-failure denylist entry.
        # Download failures only count toward the album-level search denylist when
        # the per-peer download blocklist is off; with it on they were recorded as
        # album+peer blocks during monitoring and must not also penalise the album.
        denylist_failures = [] if soularr.enable_download_blocklist else failed_grab
        soularr.update_denylist_from_results(denylist_failures, grab_list)
    # When the download blocklist is on, a download failure blocks only the bad
    # peer — the album stays wanted and is retried from other peers next run. It
    # is removed from discogsr only once it crosses the album-level give-up
    # threshold (failed downloads from max_download_failures distinct peers).
    # With the blocklist off, the legacy purge applies to every download failure.
    if soularr.remove_wanted_on_failure and len(failed_grab) > 0:
        if soularr.enable_download_blocklist:
            soularr.purge_exhausted_download_albums(failed_grab)
        else:
            soularr.purge_failed_from_wanted(failed_grab)
    return len(failed_search) + len(failed_grab)


def collect_wanted_records():
    """Fetch the wanted records from discogsr."""
    return soularr.get_records()


def run_grab_cycle(wanted_records, in_flight=None):
    """
    Filter the wanted list then run the full search-download-import cycle.

    in_flight holds albums still downloading from a previous run. Their IDs are
    excluded from the search (so they're not re-enqueued) and the entries are
    merged back in for monitoring. When every wanted record is already in flight,
    filter_list returns None but there is still in-flight work to monitor.
    """
    in_flight = in_flight or {}
    in_flight_ids = set(in_flight.keys())
    filtered = soularr.filter_list(wanted_records, in_flight_ids)
    if filtered is None:
        if in_flight:
            # Nothing new to search, but previous-run downloads still need
            # monitoring to completion.
            return soularr.grab_most_wanted([], in_flight)
        logger.info("No releases wanted that aren't on the deny list and/or blacklisted")
        return 0
    return soularr.grab_most_wanted(filtered, in_flight)


def report_final_results(failed_count):
    """Log the final outcome message after a grab cycle completes."""
    if failed_count == 0:
        logger.info("Soularr finished. Exiting...")
    elif soularr.remove_wanted_on_failure:
        logger.info(
            f'{failed_count}: releases failed to find a match in the search results. '
            f'View "{soularr.failure_file_path}" for the list of failed albums.'
        )
    else:
        logger.info(f"{failed_count}: releases failed to find a match in the search results and are still wanted.")


def main():
    folder_cache_loaded = False
    lock_acquired = False

    args = soularr.parse_args()
    soularr.setup_file_paths(args)

    if not soularr.is_docker() and args.lock_file:
        if not soularr.acquire_lock_file():
            logger.info("Soularr instance is already running.")
            sys.exit(1)
        lock_acquired = True

    try:
        cfg = soularr.load_and_validate_config()
        soularr.setup_logging(cfg)
        soularr.load_settings(cfg)
        soularr.initialize_runtime_state(cfg)
        folder_cache_loaded = True
        soularr.initialize_api_clients()

        try:
            # Clear last run's failure record up front: failures are now appended
            # as they happen (search failures immediately, download failures at the
            # end), covering both the in-flight resume and the new cycle in one
            # invocation.
            soularr.reset_failure_list()
            # Albums still queued/downloading in slskd from a previous run. Loaded
            # once here and threaded through the grab cycle so they are monitored
            # alongside new downloads and excluded from the new search (preventing
            # duplicate re-enqueues). There is no separate resume pass.
            in_flight = soularr.load_grab_list(soularr.grab_list_file_path)
            wanted_records = soularr.collect_wanted_records()
            if len(wanted_records) > 0 or in_flight:
                failed_count = soularr.run_grab_cycle(wanted_records, in_flight)
                soularr.report_final_results(failed_count)
            else:
                logger.info("No releases wanted. Exiting...")
        except Exception:
            # Lock file and folder cache are handled by the outer finally.
            # Non-zero so schedulers (cron/systemd/healthchecks) see the failure.
            logger.exception("Fatal error! Exiting...")
            sys.exit(1)

    finally:
        if folder_cache_loaded:
            soularr.save_folder_cache(soularr.folder_cache_path, soularr.folder_cache, max_folders=soularr.folder_cache_max_folders)
        # Only remove a lock this process actually acquired — a --no-lock-file
        # run must not delete the lock of a concurrently running instance.
        if lock_acquired and os.path.exists(soularr.lock_file_path):
            os.remove(soularr.lock_file_path)
