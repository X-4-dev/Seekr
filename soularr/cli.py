"""
Top-level orchestration: the per-cycle grab pipeline, resuming in-progress
downloads, and the program entry point (main).
"""
import os
import sys
import logging

import soularr

logger = logging.getLogger("soularr")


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
    grab_list, failed_search, failed_grab = soularr.search_and_queue(albums)
    # The search phase churns through large search-response payloads that are
    # garbage by now; release them before the (potentially hours-long)
    # monitoring phase pins the high-water mark as resident memory.
    soularr.trim_memory()
    soularr.log_grab_summary(grab_list, failed_grab)
    logger.info(f"Waiting for downloads... monitor at: {''.join([soularr.slskd_host_url, soularr.slskd_url_base, 'downloads'])}")
    soularr.monitor_downloads(grab_list, failed_grab)
    failed_grab = soularr.deduplicate_failed_grab(failed_grab)
    soularr.log_failures(failed_search, failed_grab)
    # Search failures were already handled (denylist + wanted removal) the instant
    # they happened in search_and_queue, so only download failures remain to
    # process here. grab_list successes are still cleared from the denylist.
    if soularr.enable_search_denylist:
        soularr.update_denylist_from_results(failed_grab, grab_list)
    if soularr.remove_wanted_on_failure and len(failed_grab) > 0:
        soularr.purge_failed_from_wanted(failed_grab)
    return len(failed_search) + len(failed_grab)


def resume_in_progress_downloads():
    """
    If a grab_list was persisted from a previous run, resume monitoring those
    downloads before starting a new search cycle.
    """
    persisted_grab_list = soularr.load_grab_list(soularr.grab_list_file_path)
    if not persisted_grab_list:
        return
    logger.info(f"Resuming {len(persisted_grab_list)} in-progress download(s) from previous run")
    resume_failed = []
    soularr.monitor_downloads(persisted_grab_list, resume_failed)
    if os.path.exists(soularr.grab_list_file_path):
        os.remove(soularr.grab_list_file_path)
    # Record failures from the resumed run the same way a normal cycle does, so
    # they aren't silently dropped (denylist accounting + optional wanted purge).
    resume_failed = soularr.deduplicate_failed_grab(resume_failed)
    if resume_failed:
        soularr.log_failures([], resume_failed)
        if soularr.enable_search_denylist:
            denylist = soularr.load_search_denylist(soularr.denylist_file_path)
            for album in resume_failed:
                soularr.update_search_denylist(denylist, album["id"], False)
            soularr.save_search_denylist(soularr.denylist_file_path, denylist)
        if soularr.remove_wanted_on_failure:
            soularr.purge_failed_from_wanted(resume_failed)


def collect_wanted_records():
    """Fetch the wanted records from discogsr."""
    return soularr.get_records()


def run_grab_cycle(wanted_records):
    """Filter the wanted list then run the full search-download-import cycle."""
    filtered = soularr.filter_list(wanted_records)
    if filtered is None:
        logger.info("No releases wanted that aren't on the deny list and/or blacklisted")
        return 0
    return soularr.grab_most_wanted(filtered)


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
            # end), covering both the resume and the new cycle in one invocation.
            soularr.reset_failure_list()
            soularr.resume_in_progress_downloads()
            wanted_records = soularr.collect_wanted_records()
            if len(wanted_records) > 0:
                failed_count = soularr.run_grab_cycle(wanted_records)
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
