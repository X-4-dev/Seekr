"""
Top-level orchestration: the per-cycle grab pipeline, resuming in-progress
downloads, and the program entry point (main).
"""
import os
import sys
import logging

import soularr
from soularr import claims, monitor, registration

logger = logging.getLogger("soularr")

# The admission ceiling to assume when windowed admission is switched off
# entirely (_resolve_window returns (0, 0), so there is no configured ceiling).
# Both obvious answers are wrong: 0 claims nothing and idles the stack for
# ever, and "unbounded" (the pre-fleet behaviour, which fetched the entire
# wanted list) lets the first stack claim the whole queue and leaves the second
# with nothing. So: a bounded default, topped up every cycle, which behaves the
# same as before for one stack and shares properly between several.
DEFAULT_CLAIM_LIMIT = 100


def _free_from_driver(ceiling: int, target: int):
    """Free admission capacity as the DRIVER sees it, or None if it is not
    publishing.

    This exists because "how many albums can this stack start right now" was
    being answered twice, from different inputs, and the two disagreed:

      - the driver admits up to `ceiling - admitted`, where `admitted`
        EXCLUDES the beets tail, because an importing album has finished every
        transfer and holds no slskd slot;
      - _claim_limit used `ceiling - len(held)`, and a lease is held until
        AFTER the import.

    So a stack with a deep import tail refused to claim while the driver had a
    window of free slots -- measured at 15 free slots against a claim limit of
    0. Both numbers were defensible about their own question; nothing ever
    asked them the same one. Now the driver hands over what it decided and this
    subtracts, so they cannot drift.

    The two gates that close admission close claiming with it, for the D4
    reason: an album leased to a stack that cannot begin it is an album taken
    from a stack that could.
    """
    snapshot = monitor.window_snapshot()
    if snapshot is None:
        return None
    if not snapshot["admission_open"]:
        return 0
    if snapshot["import_backlogged"]:
        return 0
    if target > 0 and snapshot["transferring"] >= target:
        return 0
    # Minus what is already queued here as well: the pending backlog is
    # capacity this stack has already been given and not yet spent, and
    # claiming over it is how a backlog grows past the window it feeds.
    return max(0, ceiling - snapshot["admitted"] - snapshot["pending"])


def _claim_limit() -> int:
    """How many albums this stack should ask Seekr for RIGHT NOW.

    The FREE ADMISSION CAPACITY. Design D4 -- a worker asks for exactly what it
    can START now, which is what makes refill work-conserving across stacks
    without anyone declaring which stack is faster.

    Asking for the whole ceiling regardless of what is already taken on is
    over-claiming, and it is worse than it looks in a fleet: the surplus albums
    are leased to a stack that cannot begin them, so the OTHER stack -- which
    could have started them immediately -- is left with nothing to do until the
    leases lapse. That defeats the one property this dispatch model exists to
    provide.

    WHAT "ALREADY TAKEN ON" MEANS comes from _free_from_driver: the window the
    driver itself just decided on. It used to be `ceiling - len(held)`, which
    is a different question and gave a different answer in both directions --
    the ceiling excludes the beets tail while a lease does not, so a stack with
    a full import tail asked for nothing while the driver had free slots.

    The held-count arithmetic remains the FALLBACK for when no windowed driver
    is publishing (the discrete path), where it is exactly right.

    max_albums_per_run only ever LOWERS the result -- it is a cap, not a
    target, so it must never raise a smaller free capacity.

    ZERO WHILE PAUSED, for either kind of pause. Free capacity while admission
    is suspended IS zero -- nothing can be started -- and the D4 argument above
    then applies at full force: the albums would be leased to a stack that
    cannot begin them, starving one that could. A full window at least clears
    itself as downloads complete; a pause does not, and while paused nothing
    completes, so nothing is released either. Held claims are renewed every
    RENEW_INTERVAL_SECONDS against Seekr's 600s TTL for as long as the daemon
    lives, so they never lapse: without this a stack paused on a full disk
    accumulates a whole window of the queue and holds it for days, while still
    reading as healthy to the fleet (fleet.py counts a renewal as activity).

    This is the chokepoint EVERY claim path consults -- collect_wanted_records
    below, backlog._refresh_backlog_once, and backlog.claim_on_demand, the
    continuous stream's demand-driven claimer. None of them knows the driver's
    gates; this is where those are applied once.

    Note this only stops NEW leases. Albums claimed BEFORE the pause stay held
    for its duration; releasing those is a separate change, because a lease may
    not be dropped while its album is in flight or mid-admit without inviting a
    double download.
    """
    # ZERO WHILE THIS STACK HAS NOT JOINED THE FLEET (design D8). It is not a
    # member, so it must not behave like one: an unregistered stack that
    # claimed would be invisible to the fan-out, the panel and worker-down
    # alerting while holding leases on albums another stack could be working.
    # That is exactly the trap self-registration exists to close, reintroduced
    # by the feature meant to remove it.
    #
    # THIS IS ONLY HALF THE GATE -- see backlog._refresh_backlog_once, which
    # reads the wanted list on a path this limit does not govern.
    #
    # Always True for a stack with no advertise_url, so a single-stack
    # deployment is not gated on a feature it does not use.
    if not registration.has_joined():
        return 0
    if soularr.pause_event.is_set() or soularr.disk_pause_event.is_set():
        return 0
    ceiling, target = monitor._resolve_window()
    if ceiling <= 0:
        ceiling = DEFAULT_CLAIM_LIMIT
    free = _free_from_driver(ceiling, target)
    if free is None:
        # No live windowed driver (the discrete path, or a stream that has
        # stopped publishing): fall back to the original held-count arithmetic,
        # which is right whenever there is no window to read.
        free = ceiling - len(claims.held())
    if free <= 0:
        # claim_records' own <=0 guard would also make this a no-op, but
        # relying on that is luck; a negative limit should never leave here.
        return 0
    if soularr.max_albums_per_run and soularr.max_albums_per_run > 0:
        free = min(free, soularr.max_albums_per_run)
    return free


def _resumable_album_ids():
    """The albums the next start will resume: the persisted grab_list's keys.

    Their claims must survive a clean stop (F-12). If the journal cannot be read
    we cannot tell which albums those are, so every claim is kept: a lease that
    expires after the TTL costs the fleet minutes, a released in-flight album
    costs a second download.
    """
    try:
        return set(soularr.load_grab_list(soularr.grab_list_file_path))
    except Exception:                                     # noqa: BLE001
        logger.warning("Could not read the grab list at shutdown; keeping every "
                       "claim for the next start (they expire at the lease TTL).",
                       exc_info=True)
        return claims.held()


def grab_most_wanted(albums, in_flight=None, continuous=False):
    """
    This is the "main loop" that calls all the functions to do all the work.
    Basic flow per item is as follows:
    Perform coarse search -> check search results for a match -> enqueue download.
    After that has happened for all downloads it shifts to monitoring:
    Monitor download, perform retries and/or requeues.
    When all completed, files are staged in slskd_download_dir (then moved into
    processed_dir if configured) for an external importer (e.g. beets) to pick up.
    Successful albums are deleted from Seekr's wanted list at staging time.
    Search failures are accounted for and removed immediately (see
    handle_search_failure) so a mid-cycle restart won't re-search them. A search
    that returns results but yields no usable match (so nothing is enqueued) is
    treated the same way — it feeds the search denylist and is removed at
    max_search_failures — since the per-peer download path below can't account for
    an album that was never downloaded. Download
    failures are treated as a per-peer problem: with enable_download_blocklist on
    (the default) each failed transfer temporarily blocks just that album+peer
    pair (recorded during monitoring) and the album stays wanted to be retried
    from another peer next run — it is not counted toward the search denylist, and
    is removed from Seekr only once it has failed downloads from
    max_download_failures distinct peers (the album-level give-up backstop). With
    the blocklist off, the legacy behaviour
    applies: download failures are deleted from Seekr here when
    remove_wanted_on_failure is set AND (denylist disabled OR the album has hit
    max_search_failures).

    in_flight holds albums still queued/downloading in slskd from a previous run
    (the persisted grab list). They were excluded from this cycle's search (so
    they're never re-enqueued) and are merged into the grab list here so they are
    monitored to completion in the same pass as the newly-queued albums. This is
    the single source of truth for what's in flight — there is no separate resume
    pass that could clobber the persisted state.
    """
    # Phase 1 demand-driven window: when max_active_albums is set (and not the
    # per-artist path, which is deferred to Phase 4.7), stream the wanted list
    # keeping at most max_active_albums albums admitted, refilled just-in-time —
    # instead of enqueueing every album up front and draining. Phase 4.1 also
    # enables the windowed path when max_admitted_albums is set (the admit ceiling
    # / transferring-target form). Opt-in; with both at the default of 0 this branch
    # is skipped and the original batch path runs.
    if (soularr.max_active_albums > 0 or soularr.max_admitted_albums > 0) and not soularr.per_artist_search:
        return soularr.grab_most_wanted_windowed(albums, in_flight, continuous=continuous)
    search_start = soularr.time.time()
    grab_list, failed_search, failed_grab = soularr.search_and_queue(albums)
    # At this point failed_grab holds only search-time "no match" albums: the
    # search returned results but no usable candidate matched, so nothing was
    # enqueued. These were already accounted for on the search denylist and removed
    # from Seekr the instant the miss was found (find_download -> account_failed_album),
    # so they need no further handling here. Snapshot their IDs before monitoring
    # appends genuine download failures (a peer was enqueued and its transfer
    # failed), so the download-failure handling below operates only on real transfer
    # failures and never re-processes a no-match — which, having no failed peer to
    # block, the per-peer download path could not account for anyway.
    no_match_ids = {album["id"] for album in failed_grab}
    # Record search-phase outcome counts before the in-flight merge so queued_count
    # reflects only what this cycle newly enqueued.
    soularr.stats_set_run_fields(
        searched_count=len(albums),
        queued_count=len(grab_list),
        search_seconds=soularr.time.time() - search_start,
    )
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
    monitor_start = soularr.time.time()
    soularr.monitor_downloads(grab_list, failed_grab)
    soularr.stats_set_run_fields(monitor_seconds=soularr.time.time() - monitor_start)
    failed_grab = soularr.deduplicate_failed_grab(failed_grab)
    soularr.log_failures(failed_search, failed_grab)
    # Everything appended to failed_grab during monitoring is a genuine download
    # failure; what was already there before monitoring is a search-time no-match
    # (already accounted for in find_download). Process only real download failures.
    download_failed = [album for album in failed_grab if album["id"] not in no_match_ids]
    # Search failures and no-matches are accounted for the instant they happen in
    # the search phase, so only genuine download failures remain to process here.
    if soularr.enable_search_denylist:
        # Clear denylist entries for albums still in grab_list (deferred/queued).
        # Fully-imported albums already cleared theirs at import time
        # (clear_search_denylist_entry) — their import thread removed them from
        # grab_list before this tail runs, so they are no longer visible here.
        # Download failures only count toward the album-level search denylist when
        # the per-peer download blocklist is off; with it on they were recorded as
        # album+peer blocks during monitoring and must not also penalise the album.
        denylist_failures = [] if soularr.enable_download_blocklist else download_failed
        soularr.update_denylist_from_results(denylist_failures, grab_list)
    # When the download blocklist is on, a download failure blocks only the bad
    # peer — the album stays wanted and is retried from other peers next run. It
    # is removed from Seekr only once it crosses the album-level give-up
    # threshold (failed downloads from max_download_failures distinct peers).
    # With the blocklist off, the legacy purge applies to every download failure.
    if soularr.remove_wanted_on_failure and len(download_failed) > 0:
        if soularr.enable_download_blocklist:
            soularr.purge_exhausted_download_albums(download_failed)
        else:
            soularr.purge_failed_from_wanted(download_failed)
    return len(failed_search) + len(failed_grab)


def grab_most_wanted_windowed(albums, in_flight=None, continuous=False):
    """
    Demand-driven windowed variant of grab_most_wanted (Phase 1). Streams `albums`
    through monitor_downloads_windowed, which keeps at most the resolved admit
    ceiling of albums admitted to slskd at once and searches+enqueues the next album
    just-in-time as a slot frees, so a matched peer's free upload slot is still fresh
    at enqueue time.

    in_flight (previous-run downloads, already excluded from `albums` by
    run_grab_cycle's filter_list) seeds the grab list and occupies window slots
    first; refill tops up the remainder. The post-monitoring accounting mirrors
    grab_most_wanted's tail exactly: search failures and no-matches were accounted
    the instant they happened (handle_search_failure / _match_album / enqueue_plan),
    so only genuine monitor-time transfer failures (failed_grab − no_match_ids) feed
    the denylist/blocklist purge here.

    continuous (Phase 4.2, daemon only): run as one long-lived stream and start a
    background refresher thread that keeps the shared backlog current against Seekr
    until shutdown — instead of draining `albums` once and returning. The refresher
    only starts when wanted_refresh_interval > 0. Because this tail then only runs
    at shutdown, the refresher itself resolves still-wanted failures mid-stream
    (_resolve_stale_failures): give-up-threshold albums are purged from Seekr at
    the next refresh and the rest are re-queued for retry, so a failed album is
    never excluded-but-wanted for the daemon's whole life.
    """
    grab_list = dict(in_flight or {})
    albums_by_id = {album["id"]: album for album in albums}
    # The thread-safe backlog is shared with the refresher in continuous mode.
    backlog_pending = soularr.Backlog(albums)
    failed_search = []
    failed_grab = []
    no_match_ids = set()
    if in_flight:
        logger.info(f"Resuming {len(in_flight)} in-progress download(s) from previous run")
    # Report the resolved admit ceiling (Phase 4.1) so the log reflects the active
    # control number whether configured via max_active_albums or max_admitted_albums.
    _ceiling, _target = soularr._resolve_window()
    logger.info(
        f"Demand-driven window: keeping up to {_ceiling} album(s) "
        f"admitted; {len(albums)} wanted to stream."
        + (" (continuous; refreshing the wanted list mid-stream)" if continuous else "")
    )
    logger.info(f"Waiting for downloads... monitor at: {''.join([soularr.slskd_host_url, soularr.slskd_url_base, 'downloads'])}")
    monitor_start = soularr.time.time()
    # Start the background wanted-list refresher (continuous daemon mode only). It
    # shares backlog_pending / grab_list / no_match_ids / failed_grab with the
    # driver and exits when shutdown_event is set; we join it (bounded) afterwards.
    refresher = None
    if continuous and soularr.wanted_refresh_interval > 0:
        refresher = soularr.threading.Thread(
            target=soularr._backlog_refresher,
            args=(backlog_pending, grab_list, no_match_ids, failed_grab,
                  soularr.shutdown_event, soularr.wanted_refresh_interval),
            daemon=True,
        )
        refresher.start()
        logger.info(
            f"Started wanted-list refresher (every {soularr.wanted_refresh_interval}s)."
        )
    # The demand-driven claim loop. Started for EVERY continuous stream, not
    # gated on wanted_refresh_interval: it is now the path that puts new work in
    # the backlog, and the refresher's interval governs only the eviction read.
    # Setting that interval to 0 used to mean "no mid-stream top-up at all",
    # which with a claim-based backlog means a stack that works one window and
    # then idles for ever.
    claimer = None
    if continuous:
        soularr.claim_wake_event.clear()
        soularr.reset_claim_backoff()
        claimer = soularr.threading.Thread(
            target=soularr._claim_loop,
            args=(backlog_pending, grab_list, no_match_ids, failed_grab,
                  soularr.shutdown_event, soularr.claim_poll_interval),
            daemon=True,
        )
        claimer.start()
        logger.info(
            f"Started demand-driven claiming (on window demand, retried every "
            f"{soularr.claim_poll_interval}s)."
        )
    try:
        admitted = soularr.monitor_downloads_windowed(
            grab_list, backlog_pending, failed_grab, failed_search, no_match_ids,
            albums_by_id, continuous=continuous,
        )
    finally:
        # The refresher wakes on shutdown_event; bound the join so a refresh stuck in
        # a slow get_records can't pin the process (it's a daemon thread regardless).
        if refresher is not None:
            refresher.join(timeout=soularr.shutdown_drain_seconds or 30)
        # The claim loop blocks on claim_wake_event, which the shutdown handler
        # does not set -- so wake it explicitly or the join waits out a whole
        # claim_poll_interval on every stop.
        if claimer is not None:
            soularr.claim_wake_event.set()
            claimer.join(timeout=soularr.shutdown_drain_seconds or 30)
    # Search and monitoring interleave in windowed mode, so a single monitor_seconds
    # (approximate) is recorded rather than the batch path's split search/monitor times.
    soularr.stats_set_run_fields(
        searched_count=len(albums),
        queued_count=admitted,
        monitor_seconds=soularr.time.time() - monitor_start,
    )
    failed_grab = soularr.deduplicate_failed_grab(failed_grab)
    soularr.log_failures(failed_search, failed_grab)
    # Everything in failed_grab that isn't a search-time no-match is a genuine
    # monitor-time download failure (a peer was enqueued and its transfer failed).
    download_failed = [album for album in failed_grab if album["id"] not in no_match_ids]
    if soularr.enable_search_denylist:
        denylist_failures = [] if soularr.enable_download_blocklist else download_failed
        soularr.update_denylist_from_results(denylist_failures, grab_list)
    if soularr.remove_wanted_on_failure and len(download_failed) > 0:
        if soularr.enable_download_blocklist:
            soularr.purge_exhausted_download_albums(download_failed)
        else:
            soularr.purge_failed_from_wanted(download_failed)
    return len(failed_search) + len(failed_grab)


def collect_wanted_records(limit=None):
    """Claim wanted records from Seekr for this worker.

    Retries earlier failed wanted-list removals FIRST, so an album that is
    finally removed here is absent from what this cycle claims and is never
    re-searched. After the claim it would already be in hand.

    `limit` is the free admission-window capacity; None resolves it here rather
    than making every caller work it out.
    """
    soularr.retry_pending_wanted_deletes()
    if limit is None:
        limit = _claim_limit()
    records = soularr.claim_records(limit)
    # Hold them: the heartbeat renews everything tracked here, and anything it
    # cannot renew is abandoned rather than quietly worked on.
    claims.track([r["id"] for r in records if r.get("id") is not None])
    return records


def run_grab_cycle(wanted_records, in_flight=None, continuous=False):
    """
    Filter the wanted list then run the full search-download-import cycle.

    in_flight holds albums still downloading from a previous run. Their IDs are
    excluded from the search (so they're not re-enqueued) and the entries are
    merged back in for monitoring. When every wanted record is already in flight,
    filter_list returns None but there is still in-flight work to monitor.

    continuous (Phase 4.2, daemon only): run as one long-lived windowed stream with
    a background wanted-list refresher. The stream is started even when nothing is
    initially eligible (filtered is None and nothing in flight), so the refresher
    can discover newly-wanted albums without restarting the daemon.
    """
    in_flight = in_flight or {}
    in_flight_ids = set(in_flight.keys())
    soularr.stats_set_run_fields(wanted_count=len(wanted_records), in_flight_count=len(in_flight))
    filtered = soularr.filter_list(wanted_records, in_flight_ids)
    # HAND BACK WHAT THIS CYCLE WILL NOT WORK. collect_wanted_records tracked
    # the whole claim; only `filtered` reaches the stream, so a denylisted or
    # blacklisted album is leased to a stack that has already decided to skip
    # it -- wanted, leased, and unclaimable by every other stack.
    #
    # Startup is the worst moment for it: the denylist carried over from the
    # previous run is at its fullest, so this is exactly when filter_list drops
    # the most. Another stack keeps its own denylist, which is what makes
    # releasing the difference between "this stack skips it" and "nobody tries
    # it again".
    kept = {album["id"] for album in (filtered or [])} | in_flight_ids
    claims.release_if_held(
        {album["id"] for album in wanted_records
         if album.get("id") is not None} - kept)
    if filtered is None:
        soularr.stats_set_run_fields(filtered_count=0)
        if in_flight or continuous:
            # Nothing new to search, but either previous-run downloads still need
            # monitoring, or (continuous) the refresher will discover new albums —
            # so start the stream with an empty initial backlog rather than exiting.
            return soularr.grab_most_wanted([], in_flight, continuous=continuous)
        logger.info("No releases wanted that aren't on the deny list and/or blacklisted")
        return 0
    soularr.stats_set_run_fields(filtered_count=len(filtered))
    return soularr.grab_most_wanted(filtered, in_flight, continuous=continuous)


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


def _env_truthy(value):
    """True for the common truthy string forms of an environment variable."""
    return str(value).strip().lower() in ("1", "true", "yes", "on") if value is not None else False


def main():
    folder_cache_loaded = False
    lock_acquired = False

    args = soularr.parse_args()
    soularr.setup_file_paths(args)
    # Daemon mode via --daemon or the DAEMON_MODE env (the Docker-friendly form).
    daemon_mode = bool(getattr(args, "daemon", False)) or _env_truthy(os.environ.get("DAEMON_MODE"))

    # Single-instance lock. The short-lived run-once path skips the lock under
    # Docker because run.sh's foreground loop already guarantees one instance; the
    # long-lived daemon, however, needs the guard even in a container, so acquire
    # it for the daemon's whole lifetime regardless of is_docker.
    if args.lock_file and (daemon_mode or not soularr.is_docker()):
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

        # Optional statistics capture. None when disabled or the DB can't be
        # opened; every stats_* call below is then a no-op.
        if soularr.enable_stats:
            soularr.stats_recorder = soularr.create_stats_recorder(soularr.stats_db_path)

        # Start renewing claims once config is loaded (it needs seekr_host_url
        # and worker_name) and before any album is claimed. Started for BOTH
        # modes: a run-once cycle can last hours, which is many lease lengths.
        claims.reset()
        claims.start()

        # Join the fleet (design D7). Started here for the same reason claims
        # is: config is loaded, so seekr_host_url / worker_name /
        # instance_id_path exist, and nothing has claimed yet.
        #
        # NON-BLOCKING. Until the first successful check-in this stack reads
        # nothing and claims nothing (the D8 gate), so there is nothing to be
        # gained by waiting here -- and plenty to lose: in-flight downloads
        # still need monitoring and the API sidecar still needs to answer, so
        # an operator can tell "this stack cannot join" from "this stack is
        # gone". A stack with no advertise_url starts no thread and is not
        # gated at all.
        registration.start()

        try:
            if daemon_mode:
                # Long-lived process: it owns the per-cycle reset/reconcile/stats
                # loop (run_daemon), so cli.main only does one-time setup here.
                # False means it stopped because it could not run rather than
                # because it was asked to; exit non-zero so a supervisor or
                # healthcheck reading the code sees that, as the run-once path
                # below already does. SystemExit is a BaseException, so it passes
                # through the `except Exception` below and still runs the finally.
                daemon_ok = soularr.run_daemon()
                # A REFUSED REGISTRATION IS FATAL (design D8), whether it
                # arrived at boot or hours in. The registration thread sets
                # shutdown_event, so run_daemon winds down through the paths it
                # already has and reports a CLEAN stop -- which is true of the
                # daemon and false of the stack. Checking the recorded refusal
                # here is what turns it into a non-zero exit, and the non-zero
                # exit is what takes the CONTAINER down (spec 10.2). Without
                # it the stack would exit 0 and the container would go on
                # looking green while the stack was refused.
                if not daemon_ok or registration.fatal_error() is not None:
                    sys.exit(1)
            else:
                # WAIT FOR THE FIRST CHECK-IN, which the daemon deliberately does
                # not. registration.start() is non-blocking because a daemon has
                # in-flight downloads to monitor and a sidecar to answer while it
                # retries -- a run-once invocation has neither, and the D8 gate
                # means it would otherwise run its whole cycle claiming nothing
                # (_claim_limit is 0, _refresh_backlog_once returns early) and
                # then report success. A silent no-op run on a scheduler is
                # indistinguishable from a fleet with no work.
                #
                # BOUNDED BY THE SAME KNOB AS THE slskd WAIT, and the exit code
                # matches it too -- non-zero "so the scheduler sees the run did
                # not happen", which is the convention the block below already
                # set for a dependency that is not there. The knob is named for
                # slskd but its meaning is "how long to wait for a dependency
                # at startup", and both waits are that.
                #
                # WORST CASE IS THEREFORE 2x IT: 90s on the shipped 45. Only on
                # a double outage -- a healthy Seekr answers the first check-in
                # in well under a second (MEASURED at 0.0s warm), so the normal
                # cost here is nothing.
                #
                # A STACK WITH NO advertise_url RETURNS TRUE IMMEDIATELY, so no
                # single-stack deployment can be delayed or failed by a feature
                # it does not use. That is the property that makes exiting
                # non-zero safe to add here at all.
                if not registration.wait_until_joined(
                        soularr.slskd_startup_timeout):
                    logger.error(
                        "this stack has not joined the fleet; it will claim "
                        "nothing this run. Exiting without processing the "
                        "wanted list."
                    )
                    sys.exit(1)
                # Confirm slskd is answering before touching the queue. Run-once is
                # the scheduled/cron shape, so it can easily fire while slskd is
                # restarting; a cycle run against a dead slskd searches every wanted
                # album and fails every search. Waits up to slskd_startup_timeout
                # (the same knob the daemon's startup wait uses) so a restart in
                # progress is ridden out, then exits non-zero so the scheduler sees
                # the run did not happen. Nothing is fetched, so the wanted list is
                # untouched.
                if not soularr.wait_for_slskd_healthy(soularr.slskd_startup_timeout):
                    logger.error(
                        "slskd is not available; exiting without processing the "
                        "wanted list."
                    )
                    sys.exit(1)
                # Clear last run's failure record up front: failures are appended as
                # they happen (search failures immediately, download failures at the
                # end), covering both the in-flight resume and the new cycle in one
                # invocation.
                soularr.reset_failure_list()
                # Albums still queued/downloading in slskd from a previous run,
                # reconciled against slskd (Phase 2) before being threaded through
                # the grab cycle so they are monitored alongside new downloads and
                # excluded from the new search (preventing duplicate re-enqueues).
                in_flight = soularr.reconcile_in_flight(
                    soularr.load_grab_list(soularr.grab_list_file_path)
                )
                # Take the resumed albums' leases back so the heartbeat renews them
                # (F-12); see claims.adopt_resumed.
                claims.adopt_resumed(in_flight.keys())
                # Re-drive any import interrupted by a prior crash/shutdown (Phase
                # 4.8). Idempotent; on success the album leaves in_flight so it isn't
                # also resumed as an in-flight download. Recovery records terminal
                # outcomes via stats_record_grab, which drops records while no run is
                # open — so open the run first (start_run is idempotent; the start
                # below joins this run rather than opening a second one).
                if soularr.has_pending_imports(in_flight):
                    soularr.stats_start_run()
                in_flight = soularr.recover_pending_imports(in_flight)
                wanted_records = soularr.collect_wanted_records()
                if len(wanted_records) > 0 or in_flight:
                    soularr.stats_start_run()
                    failed_count = soularr.run_grab_cycle(wanted_records, in_flight)
                    soularr.report_final_results(failed_count)
                    soularr.stats_finish_run(exit_status="ok")
                else:
                    # Close a recovery-only run (no-op when none was opened).
                    soularr.stats_finish_run(exit_status="ok")
                    logger.info("No releases wanted. Exiting...")
        except Exception:
            # finish_run is a no-op if start_run never ran (e.g. a failure before
            # the cycle began). Records the run as fatally aborted otherwise.
            soularr.stats_finish_run(exit_status="fatal")
            # Lock file and folder cache are handled by the outer finally.
            # Non-zero so schedulers (cron/systemd/healthchecks) see the failure.
            logger.exception("Fatal error! Exiting...")
            sys.exit(1)

    finally:
        # Stop the offloader FIRST: a copy in flight is killed and its unit
        # renamed back into processed_dir before anything below can declare this
        # stack done writing to /completed.
        try:
            soularr.offload.shutdown()
        except Exception:                                 # noqa: BLE001
            logger.exception("offload shutdown failed")
        # Stop the heartbeat BEFORE releasing, so it cannot re-renew a claim
        # between the release and the exit. Releasing on a clean stop means the
        # fleet does not have to wait out the full lease before this stack's
        # albums can move -- at two stacks that is ten minutes of halved
        # capacity for a shutdown that was orderly.
        claims.stop()
        # The journal is read only when there is a claim to keep: most exits
        # (every run-once cycle, a stack that never joined) hold none, and an
        # unreadable journal would otherwise warn about keeping claims that do
        # not exist.
        claims.release_all(keep=_resumable_album_ids() if claims.held() else ())
        # Stop RE-ASSERTING before the check-out, or the thread could re-register
        # this stack a moment after it announced it was leaving -- departed_at
        # cleared, and PN told the host is present again while it shuts down.
        registration.stop()
        soularr.stats_close()
        if folder_cache_loaded:
            # Snapshot under the lock (mirroring _maintain_folder_cache): the
            # backlog refresher is joined with a bounded timeout, so it can still be
            # pruning/reassigning folder_cache while this save iterates it — a live
            # iteration would raise mid-dump and lose the shutdown save entirely.
            with soularr.folder_cache_lock:
                cache_snapshot = {
                    user: dict(folders) for user, folders in soularr.folder_cache.items()
                }
            soularr.save_folder_cache(soularr.folder_cache_path, cache_snapshot, max_folders=soularr.folder_cache_max_folders)
        # Release only a lock this process actually acquired (release_lock_file
        # is itself a no-op when we don't hold it), so a --no-lock-file run never
        # disturbs a concurrently running instance's lock.
        if lock_acquired:
            soularr.release_lock_file()

        # DEPART LAST (design D13). This is the final statement of the whole
        # process for a reason: "departed" is load-bearing for PN, which drains
        # a departed stack and then RETIRES it on proof its /completed is
        # empty. Sent any earlier it would be a lie PN acts on -- PN could
        # enumerate the directory in that window, find it empty, and retire a
        # stack that was still writing to it.
        #
        # By here claims are released, in-flight imports have finished landing
        # files, the folder cache is saved and the lock is gone, so this stack
        # is genuinely done writing. One attempt, bounded, never raises: it
        # must not be able to delay or fail a shutdown.
        #
        # A SIGKILL sends nothing, and that is the SAFE failure: no check-out
        # means the row stays PRESENT and PN keeps draining it. The dangerous
        # direction -- departed while still writing -- is the one this ordering
        # closes.
        registration.check_out()
