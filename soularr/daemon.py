"""
Long-running daemon mode (Phase 3).

Instead of the external `run.sh` loop launching a fresh `python -m soularr` every
SCRIPT_INTERVAL, the daemon is one long-lived process that loads caches once and
continuously streams the wanted list using the Phase 1 demand-driven window, with
Phase 2 reconcile making restarts safe. It waits for slskd to be healthy before
the first cycle (fixing the container startup race), and shuts down gracefully on
SIGTERM/SIGINT — stopping admission, letting in-flight imports finish, and leaving
downloads in slskd (they resume via reconcile on the next start).
"""
import signal
import logging

import soularr

logger = logging.getLogger("soularr")


def _interruptible_sleep(seconds, event):
    """Sleep up to `seconds`, waking immediately if `event` is set."""
    if seconds and seconds > 0:
        event.wait(timeout=seconds)


def _maintain_folder_cache():
    """
    Phase 4.5: prune TTL-expired folder-cache entries, cap, and flush to disk.

    Used by the daemon's discrete-loop periodic flush AND the continuous-mode
    refresher, so a long-lived process expires stale peer-directory listings
    mid-run instead of only at the next load. The prune + cap + snapshot run under
    folder_cache_lock (so a concurrent _fetch_directory insert can't race the
    iteration), then the disk write runs on the snapshot OUTSIDE the lock (per
    Invariant D — never hold a lock across the disk write).
    """
    with soularr.folder_cache_lock:
        pruned = soularr.cap_folder_cache(
            soularr.prune_folder_cache(soularr.folder_cache, soularr.folder_cache_ttl_hours),
            soularr.folder_cache_max_folders,
        )
        soularr.folder_cache = pruned
        # Shallow-copy the outer + per-user dicts under the lock so the save's
        # iteration can't trip over a concurrent insert into the live cache (the
        # per-entry dicts are immutable once cached, so they need no deep copy).
        snapshot = {user: dict(folders) for user, folders in pruned.items()}
    soularr.save_folder_cache(
        soularr.folder_cache_path, snapshot,
        max_folders=soularr.folder_cache_max_folders,
    )
    soularr.trim_memory()


def _install_signal_handlers():
    """
    Install SIGTERM/SIGINT handlers that request a graceful shutdown by setting
    soularr.shutdown_event. signal.signal only works on the main thread, so a
    failure to register (e.g. running off-thread under a test harness) is logged
    and ignored rather than fatal.
    """
    def _handler(signum, _frame):
        logger.info(f"Received signal {signum}; requesting graceful shutdown.")
        soularr.shutdown_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            logger.debug(f"Could not install handler for signal {sig}", exc_info=True)


def wait_for_slskd_healthy(timeout):
    """
    Poll slskd until it answers, with capped exponential backoff, before the first
    daemon cycle (and on reconnect). slskd needs ~20-30s to become healthy after a
    container starts; without this the first cycle fails on the startup race.

    timeout <= 0 waits forever. Returns True once slskd answers; False if it gives
    up after `timeout`, or if shutdown is requested while waiting. The wait uses
    shutdown_event.wait so a stop signal during startup is honoured promptly.
    """
    start = soularr.time.time()
    delay = 1
    attempt = 0
    while True:
        if soularr.shutdown_event.is_set():
            return False
        attempt += 1
        try:
            # A cheap call that proves the API is up. application.state() is the
            # canonical health probe; fall back to a searches listing on older libs.
            try:
                soularr.slskd.application.state()
            except AttributeError:
                soularr.slskd.searches.get_all()
            if attempt > 1:
                logger.info("slskd is healthy; starting daemon cycles.")
            return True
        except Exception as ex:
            elapsed = soularr.time.time() - start
            if timeout and timeout > 0 and elapsed >= timeout:
                logger.error(f"slskd did not become healthy within {timeout}s: {ex}")
                return False
            logger.info(f"Waiting for slskd to become healthy (attempt {attempt}): {ex}")
            if soularr.shutdown_event.wait(timeout=delay):
                return False
            delay = min(delay * 2, 15)


def _continuous_mode_enabled():
    """
    True when the daemon should run as one continuous refreshing stream (Phase 4.2)
    rather than discrete cycles: a refresh interval is configured AND the windowed
    download path is active. Continuous refresh has no meaning for the batch path or
    the deferred per-artist path, so it falls back to discrete cycles there.
    """
    return (
        soularr.wanted_refresh_interval > 0
        and (soularr.max_active_albums > 0 or soularr.max_admitted_albums > 0)
        and not soularr.per_artist_search
    )


def _run_continuous():
    """
    Phase 4.2 continuous daemon stream: reconcile the persisted in-flight list and
    fetch the wanted list once, then run a single long-lived windowed cycle whose
    background refresher (started in grab_most_wanted_windowed) keeps the wanted list
    current until shutdown. The stream is started even when nothing is initially
    eligible, so the refresher can discover newly-wanted albums without a restart.

    The folder cache is flushed by cli.main's shutdown finally; the discrete loop's
    periodic cache_flush_interval flush does not apply to a single stream, so the
    Phase 4.2 backlog refresher also prunes + flushes the folder cache each wake
    (Phase 4.5) to keep a long stream's cached listings fresh and persisted.
    """
    soularr.update_status(state="running", cycle=1)
    try:
        soularr.reset_failure_list()
        in_flight = soularr.reconcile_in_flight(
            soularr.load_grab_list(soularr.grab_list_file_path)
        )
        # Phase 4.8: re-drive any import interrupted by a prior crash/shutdown.
        in_flight = soularr.recover_pending_imports(in_flight)
        wanted = soularr.collect_wanted_records()
        soularr.stats_start_run()
        try:
            failed = soularr.run_grab_cycle(wanted, in_flight, continuous=True)
            soularr.report_final_results(failed)
            outcome = "shutdown" if soularr.shutdown_event.is_set() else "ok"
            soularr.stats_finish_run(exit_status=outcome)
            soularr.update_status(last_cycle_outcome=outcome)
        except Exception:
            soularr.stats_finish_run(exit_status="fatal")
            soularr.update_status(last_cycle_outcome="fatal")
            logger.exception("Error during continuous stream; daemon will exit.")
    except Exception:
        logger.exception("Unexpected error setting up continuous stream.")


def run_daemon():
    """
    Long-running daemon loop. Loads caches once (done by cli.main before this is
    called), waits for slskd to be healthy, then repeatedly:
      reconcile the persisted in-flight list against slskd (Phase 2)
      -> fetch wanted records
      -> run one windowed stream-drain over the eligible set (Phase 1)
      -> flush the folder cache periodically
      -> sleep daemon_poll_interval (interruptibly)
    until shutdown_event is set (SIGTERM/SIGINT). Each cycle is wrapped as its own
    stats run row. Downloads are never cancelled on shutdown — they persist in
    slskd + the journal and resume via reconcile on the next start. The folder
    cache, lock release and stats close are handled by cli.main's outer finally.
    """
    soularr.shutdown_event.clear()
    soularr._install_signal_handlers()
    logger.info("Starting Soularr in daemon mode.")
    # Phase 4.3: turn on status reporting for this process so the windowed driver
    # and this loop emit status.json (a no-op outside daemon mode). Seed the
    # payload with the resolved version and a "starting" state before the health
    # wait, which can take ~20-30s.
    soularr._status_enabled = True
    soularr.update_status(
        state="starting", slskd_healthy=False, version=soularr._resolve_version(),
        cycle=0, last_cycle_outcome=None, admitted=0, transferring=0, pending=0,
    )
    if not soularr.wait_for_slskd_healthy(soularr.slskd_startup_timeout):
        if soularr.shutdown_event.is_set():
            logger.info("Shutdown requested during startup; exiting daemon.")
            soularr.update_status(state="draining")
        else:
            logger.error("slskd never became healthy; exiting daemon.")
            soularr.update_status(state="idle", slskd_healthy=False)
        # Status reporting is this process's daemon state; clear it on every exit
        # path so a later in-process caller (e.g. the windowed monitor) doesn't
        # keep emitting against a daemon that has already stopped.
        soularr._status_enabled = False
        return
    soularr.update_status(state="running", slskd_healthy=True)

    # Phase 4.2: continuous mode — one long-lived windowed stream with a background
    # wanted-list refresher, instead of discrete cycles. Only when a refresh
    # interval is set AND the windowed path is active (continuous refresh has no
    # meaning for the batch path or the deferred per-artist path).
    if soularr._continuous_mode_enabled():
        soularr._run_continuous()
        soularr.update_status(state="draining")
        soularr._status_enabled = False
        logger.info("Daemon loop exited.")
        return

    last_flush = soularr.time.time()
    cycle = 0
    while not soularr.shutdown_event.is_set():
        cycle += 1
        soularr.update_status(state="running", cycle=cycle)
        # Pick up any config.ini edits made since the last cycle (mtime watch), so a
        # long-lived daemon honours edits without a restart — as the old run-once
        # path did by relaunching each cycle.
        soularr.maybe_reload_config()
        try:
            # Clear the per-cycle failure record up front, then reconcile the
            # persisted in-flight list against slskd before resuming it.
            soularr.reset_failure_list()
            in_flight = soularr.reconcile_in_flight(
                soularr.load_grab_list(soularr.grab_list_file_path)
            )
            # Phase 4.8: re-drive any import interrupted by a prior crash/shutdown.
            in_flight = soularr.recover_pending_imports(in_flight)
            wanted = soularr.collect_wanted_records()
            if len(wanted) > 0 or in_flight:
                soularr.stats_start_run()
                try:
                    failed = soularr.run_grab_cycle(wanted, in_flight)
                    soularr.report_final_results(failed)
                    outcome = "shutdown" if soularr.shutdown_event.is_set() else "ok"
                    soularr.stats_finish_run(exit_status=outcome)
                    soularr.update_status(last_cycle_outcome=outcome)
                except Exception:
                    # One bad cycle must not kill the daemon — record it and keep
                    # looping so a transient Seekr/slskd failure self-heals.
                    soularr.stats_finish_run(exit_status="fatal")
                    soularr.update_status(last_cycle_outcome="fatal")
                    logger.exception("Error during daemon cycle; continuing.")
            else:
                logger.info("No wanted releases and nothing in flight; idling.")
                soularr.update_status(state="idle", admitted=0, transferring=0, pending=0)
        except Exception:
            logger.exception("Unexpected error in daemon loop; continuing.")

        # Periodic folder-cache maintenance so a long-lived process persists the
        # directory-listing work it accumulates between the start-up and shutdown
        # flushes that cli.main performs — and (Phase 4.5) expires TTL-stale entries
        # mid-run rather than only at the next load.
        now = soularr.time.time()
        if soularr.cache_flush_interval and (now - last_flush) > soularr.cache_flush_interval:
            soularr._maintain_folder_cache()
            last_flush = now

        if soularr.shutdown_event.is_set():
            break
        soularr._interruptible_sleep(soularr.daemon_poll_interval, soularr.shutdown_event)

    soularr.update_status(state="draining")
    soularr._status_enabled = False
    logger.info("Daemon loop exited.")
