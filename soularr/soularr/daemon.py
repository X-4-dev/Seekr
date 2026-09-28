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

# Safety-net cap on a single idle wait slice (seconds). The idle wait blocks on
# wake_event, which both run-now and the shutdown handler set, so the common wake
# paths are instant regardless of this value; the cap only bounds how long a
# hypothetical direct shutdown_event.set() (not via the handler) could go
# unobserved. Large enough that the idle wait wakes rarely, small enough that such
# a stray stop is still honoured well within Docker's stop grace period.
_SLEEP_SLICE = 30.0


def _interruptible_sleep(seconds, event):
    """
    Sleep up to `seconds`, waking immediately if `event` (the shutdown signal) is
    set, OR if a run-now wake is requested (soularr.wake_event, set by SIGUSR1 or a
    "run" control command).

    The wait BLOCKS on wake_event rather than re-checking every second: a run-now
    releases the wait instantly (it sets wake_event), and the shutdown handler also
    sets wake_event (see _install_signal_handlers) so a stop releases it instantly
    too. This avoids the ~1/second futex churn the old <=1s polling incurred for the
    whole idle interval (the refresher's only job between cycles is to sleep, so that
    poll was pure waste). The remaining `_SLEEP_SLICE` cap is just a safety net so
    any future path that sets shutdown_event WITHOUT going through the handler is
    still observed within the cap instead of only at the interval's end.
    """
    if not seconds or seconds <= 0:
        return
    deadline = soularr.time.monotonic() + seconds
    while True:
        if event.is_set() or soularr.wake_event.is_set():
            return
        remaining = deadline - soularr.time.monotonic()
        if remaining <= 0:
            return
        soularr.wake_event.wait(timeout=min(remaining, _SLEEP_SLICE))


def _maintain_folder_cache():
    """
    Phase 4.5: prune TTL-expired folder-cache entries, cap, and flush to disk.

    Used by the daemon's discrete-loop periodic flush AND the continuous-mode
    refresher, so a long-lived process expires stale peer-directory listings
    mid-run instead of only at the next load. The prune + cap + snapshot run under
    folder_cache_lock (so a concurrent _fetch_directory insert can't race the
    iteration), then the disk write runs on the snapshot OUTSIDE the lock (per
    Invariant D — never hold a lock across the disk write).

    The flush is skipped entirely when the cache is unchanged — no listing
    fetched since the last flush (folder_cache_dirty) and nothing pruned/capped
    this pass. Serializing a full cache costs tens of CPU-seconds and hundreds
    of MB of I/O at large folder_cache_max_folders, which an idle daemon used to
    burn every wake rewriting an identical file.
    """
    with soularr.folder_cache_lock:
        before = sum(len(folders) for folders in soularr.folder_cache.values())
        pruned = soularr.cap_folder_cache(
            soularr.prune_folder_cache(soularr.folder_cache, soularr.folder_cache_ttl_hours),
            soularr.folder_cache_max_folders,
        )
        soularr.folder_cache = pruned
        after = sum(len(folders) for folders in pruned.values())
        # prune/cap only ever remove entries, so a changed count means the disk
        # copy is stale even if nothing new was fetched.
        changed = soularr.folder_cache_dirty or after != before
        if changed:
            # Consume the dirty mark while still under the lock: an insert racing
            # the save below re-marks it rather than being silently absorbed.
            soularr.folder_cache_dirty = False
            # Shallow-copy the outer + per-user dicts under the lock so the save's
            # iteration can't trip over a concurrent insert into the live cache (the
            # per-entry dicts are immutable once cached, so they need no deep copy).
            snapshot = {user: dict(folders) for user, folders in pruned.items()}
    if changed:
        ok = soularr.save_folder_cache(
            soularr.folder_cache_path, snapshot,
            max_folders=soularr.folder_cache_max_folders,
        )
        if not ok:
            # Failed write: re-mark so the next maintenance pass retries instead
            # of treating the cache as persisted.
            with soularr.folder_cache_lock:
                soularr.folder_cache_dirty = True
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
        # _interruptible_sleep blocks on wake_event, so also set it to release any
        # daemon thread parked in the idle wait immediately on stop (shutdown_event
        # is still what the loops check, so this never triggers a spurious cycle).
        soularr.wake_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            logger.debug(f"Could not install handler for signal {sig}", exc_info=True)

    # Seekr integration Phase 2: SIGUSR1 = "run now" — collapse the idle poll sleep
    # and start a cycle promptly. POSIX-only (the daemon runs in a Linux container);
    # guarded with hasattr so importing on a non-POSIX platform doesn't crash, and
    # the control-file poll remains the portable fallback when signals are absent.
    if hasattr(signal, "SIGUSR1"):
        def _wake_handler(signum, _frame):
            logger.info(f"Received signal {signum}; waking daemon to run a cycle now.")
            soularr.wake_event.set()

        try:
            signal.signal(signal.SIGUSR1, _wake_handler)
        except (ValueError, OSError):
            logger.debug("Could not install handler for SIGUSR1", exc_info=True)


def wait_for_slskd_healthy(timeout):
    """
    Poll slskd until it answers, with capped exponential backoff, before the first
    daemon cycle (and on reconnect). slskd needs ~20-30s to become healthy after a
    container starts; without this the first cycle fails on the startup race.

    timeout <= 0 waits forever. Returns True once slskd answers; False if it gives
    up after `timeout`, or if shutdown is requested while waiting. The wait uses
    shutdown_event.wait so a stop signal during startup is honoured promptly.

    Each attempt is a real probe, so its result is published to the shared
    availability cache (record_slskd_health): without that, a caller that waited
    here and got True could be told "unavailable" a millisecond later by a cached
    answer from before the wait — and vice versa.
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
            soularr._probe_slskd()
            soularr.record_slskd_health(True)
            if attempt > 1:
                logger.info("slskd is healthy; starting daemon cycles.")
            return True
        except Exception as ex:
            soularr.record_slskd_health(False)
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

    Returns True when the stream ran and ended normally (including on shutdown),
    False when it aborted. run_daemon turns that into the process exit code.
    """
    # Seekr integration Phase 2: apply a control command persisted in control.json
    # before the stream starts (e.g. start paused if the operator left a pause in
    # effect). Live pause/resume/run commands arriving mid-stream are picked up by
    # the windowed monitor's per-poll apply_control, since this single long cycle
    # blocks here until shutdown.
    soularr.apply_control()
    # ...and evaluate the disk-headroom gate for the same reason, BEFORE the
    # first claim below. The gate is otherwise first evaluated inside the
    # windowed poll loop, which this stream does not reach until after
    # collect_wanted_records has leased a full window — so a stack started on an
    # already-full disk (the likeliest way to meet one) claimed albums it then
    # immediately paused on and held for the duration. _claim_limit returns 0
    # while either pause is set, so evaluating here is the whole fix.
    disk_paused = soularr.check_disk_gate()
    soularr.update_status(
        state=("paused" if (soularr.pause_event.is_set() or disk_paused)
               else "running"),
        cycle=1, **soularr.disk_pause_fields(), **soularr.offload.status_fields()
    )
    try:
        soularr.reset_failure_list()
        in_flight = soularr.reconcile_in_flight(
            soularr.load_grab_list(soularr.grab_list_file_path)
        )
        # Take the resumed albums' leases back so the heartbeat renews them
        # (F-12); see claims.adopt_resumed.
        soularr.claims.adopt_resumed(in_flight.keys())
        # The continuous stream is one long stats run; open it before recovery so
        # the recovered outcomes recorded via stats_record_grab aren't dropped.
        soularr.stats_start_run()
        # Phase 4.8: imports a prior run left journaled "importing" are NOT
        # re-driven here. They stay in in_flight, and the windowed driver's first
        # orphan pass (monitor._redrive_orphaned_imports) re-drives them on its
        # first poll -- on import threads, so beets batches them, and with the
        # driver already polling downloads and renewing claims. recover_pending_
        # imports did them one at a time before the stream started: a restart
        # with 20 staged albums spent ~10 minutes importing serially with nothing
        # else running. Parked albums are still named on every start.
        soularr.report_parked_imports()
        wanted = soularr.collect_wanted_records()
        try:
            failed = soularr.run_grab_cycle(wanted, in_flight, continuous=True)
            soularr.report_final_results(failed)
            outcome = "shutdown" if soularr.shutdown_event.is_set() else "ok"
            soularr.stats_finish_run(exit_status=outcome)
            soularr.update_status(last_cycle_outcome=outcome)
            return True
        except Exception:
            soularr.stats_finish_run(exit_status="fatal")
            soularr.update_status(last_cycle_outcome="fatal")
            logger.exception("Error during continuous stream; daemon will exit.")
            return False
    except Exception:
        # Close the run if setup (recover/collect) failed after it was opened;
        # no-op when it never started or the inner handler already finished it.
        soularr.stats_finish_run(exit_status="fatal")
        # Same reason as the inner handler and the discrete loop's: a setup failure
        # can be permanent (an unreadable grab_list.json fails every start
        # identically, and the daemon then restart-loops), and status.json is what
        # the Seekr UI reads. Without this it kept last_cycle_outcome null, which
        # reads as a daemon quietly finishing rather than one that cannot start.
        # Only the outcome is set, not state: run_daemon stamps state="draining" on
        # the way out regardless, so anything written here would be overwritten a
        # moment later and is decorative.
        soularr.update_status(last_cycle_outcome="fatal")
        logger.exception("Unexpected error setting up continuous stream.")
        return False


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

    Returns True when the daemon stopped because it was asked to, False when it
    stopped because it could not run — the continuous stream aborted.
    cli.main turns False into a non-zero exit. Previously those paths returned
    None and the process exited 0, so a supervisor or healthcheck reading the
    exit code saw a clean shutdown from a daemon that had in fact never got
    going. A per-cycle failure in the discrete loop is NOT this: that loop keeps
    running and self-heals, so it still reports a clean exit when it is later
    asked to stop.

    An unreachable slskd is NOT a failure to run either — see the startup wait
    below. It used to be, and that is why this once returned False for it.
    """
    soularr.shutdown_event.clear()
    # Seekr integration Phase 2: start from a clean control slate. Clear the run-now
    # wake, and reset the applied-nonce so a command persisted in control.json from a
    # previous run (e.g. a "pause" the operator left in effect) is re-applied on the
    # first apply_control. pause_event itself is reasserted from the file rather than
    # forced clear/set here.
    soularr.wake_event.clear()
    soularr._last_control_nonce = None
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
        importing=0,
    )
    # Wait for slskd, retrying for as long as it takes. An unreachable slskd is a
    # state to sit in, not a reason to exit: run.sh execs this as the container's
    # PID 1, so exiting takes the whole container down, and under a restart policy
    # that becomes a loop — which kills the `soularr.api` sidecar Seekr polls (so
    # the UI can only report "unreachable", unable to distinguish a downed slskd
    # from a downed Soularr) and leaves no stable container to
    # `docker exec import-missing` into. The mid-run gate further down has always
    # ridden an outage out this way; this makes startup agree with it.
    #
    # The wait stays a PRECONDITION rather than becoming a mere report: nothing
    # below runs until slskd answers. _run_continuous has no health gate of its
    # own, and a discrete cycle against a dead slskd fails every search.
    #
    # slskd_startup_timeout is unchanged in meaning for anyone who set 0 ("wait
    # forever"): the wait then only returns False on shutdown, so this loop body
    # never executes.
    # Between probes, sleep the mid-run health-check cadence, not
    # daemon_poll_interval: that sleep ran out before this loop looked again, so
    # a slskd that came back 8s into a 300s sleep was noticed 284s late (config
    # drive 2026-09-28, F-18), where the mid-run gate recovers in seconds. The
    # ERROR is repeated at most once per daemon_poll_interval, as before.
    last_logged = None
    while not soularr.wait_for_slskd_healthy(soularr.slskd_startup_timeout):
        if soularr.shutdown_event.is_set():
            logger.info("Shutdown requested during startup; exiting daemon.")
            soularr.update_status(state="draining")
            # Status reporting is this process's daemon state; clear it on every
            # exit path so a later in-process caller (e.g. the windowed monitor)
            # doesn't keep emitting against a daemon that has already stopped.
            soularr._status_enabled = False
            # Being told to stop while waiting is a clean stop, not a failure.
            return True
        retry = soularr.daemon_poll_interval
        if soularr.slskd_health_interval and soularr.slskd_health_interval > 0:
            retry = min(retry, soularr.slskd_health_interval)
        now = soularr.time.monotonic()
        if last_logged is None or now - last_logged >= soularr.daemon_poll_interval:
            last_logged = now
            logger.error(
                "slskd is not available; not starting cycles yet. Checking again "
                "every %ss. Nothing was fetched or searched, and the wanted list "
                "is untouched.", retry,
            )
        # The same payload the mid-run gate publishes, so Seekr renders one state
        # for one condition however the daemon arrived at it.
        soularr.update_status(
            state="idle", slskd_healthy=False,
            last_cycle_outcome="slskd_unavailable",
            admitted=0, transferring=0, pending=0, importing=0,
        )
        # Pick up config.ini edits made while we wait. An unreachable slskd is very
        # often a CONFIG problem -- a wrong host_url, an unresolvable hostname --
        # and the fix for it is an edit to this file. While this path exited and
        # the container restart-looped, every restart re-read the config AND
        # rebuilt the slskd client, so the edit took effect within a minute;
        # staying alive must not cost that. maybe_reload_config deliberately does
        # NOT rebuild the client (host/api_key/url_base are baked in at startup),
        # so reloading alone would re-read the very key that is wrong and keep
        # using the old client -- hence the explicit re-configure, only when a
        # reload actually happened.
        if soularr.maybe_reload_config():
            soularr.initialize_api_clients()
        # Consume any run-now wake before idling, exactly as the cycle loop does.
        # _interruptible_sleep returns INSTANTLY while wake_event is set, so a
        # SIGUSR1 landing during the wait would otherwise make every retry sleep a
        # no-op and probe slskd continuously for as long as it stays down. Nothing
        # is lost by clearing it: a run-now cannot be honoured while slskd is
        # unreachable, and the moment it answers this loop exits straight into
        # cycle 1 anyway.
        soularr.wake_event.clear()
        soularr._interruptible_sleep(retry, soularr.shutdown_event)
    soularr.update_status(state="running", slskd_healthy=True)

    # Captcha responder: started only after slskd is proven healthy, so it never
    # polls an API that is not answering. Daemon thread - it holds no state that
    # must be flushed, and shutdown_event stops it within one wait.
    soularr.start_chat_captcha_thread()

    # Phase 4.2: continuous mode — one long-lived windowed stream with a background
    # wanted-list refresher, instead of discrete cycles. Only when a refresh
    # interval is set AND the windowed path is active (continuous refresh has no
    # meaning for the batch path or the deferred per-artist path).
    if soularr._continuous_mode_enabled():
        ok = soularr._run_continuous()
        soularr.update_status(state="draining")
        soularr._status_enabled = False
        logger.info("Daemon loop exited.")
        return ok

    last_flush = soularr.time.time()
    cycle = 0
    while not soularr.shutdown_event.is_set():
        cycle += 1
        # Seekr integration Phase 2: apply any pause/resume/run command queued in
        # control.json since the last cycle, then consume a pending run-now wake —
        # we are about to run a cycle, so the wake is satisfied and the next idle
        # sleep starts fresh.
        soularr.apply_control()
        soularr.wake_event.clear()
        # Disk-headroom gate, evaluated once per cycle here as the windowed driver
        # evaluates it once per poll. The batch path admits everything it fetches up
        # front, so — exactly as for an operator pause — a disk-paused cycle must not
        # fetch the wanted list at all (see `wanted` below).
        paused = soularr.pause_event.is_set() or soularr.check_disk_gate()
        soularr.update_status(state="paused" if paused else "running", cycle=cycle,
                              **soularr.disk_pause_fields(),
                              **soularr.offload.status_fields())
        # Pick up any config.ini edits made since the last cycle (mtime watch), so a
        # long-lived daemon honours edits without a restart — as the old run-once
        # path did by relaunching each cycle.
        soularr.maybe_reload_config()
        # Release peer auto-bans that have decayed since the last cycle (the
        # in-memory ignored_users list is otherwise only built at startup).
        soularr.refresh_ignored_users()
        # Confirm slskd is answering before touching the queue at all. The startup
        # wait above only covers the FIRST cycle; slskd can stop (a restart, an
        # image pull, a crash) at any point in a daemon's life, and a cycle run
        # against a dead slskd searches every wanted album, fails every search and
        # — before the accounting gate in failures.py — dropped every one of them
        # from Seekr. Skipping the cycle outright means no wanted list is even
        # fetched, so there is nothing to get it wrong about. Waits up to
        # slskd_startup_timeout so a brief restart is ridden out rather than
        # costing a whole poll interval.
        if not soularr.wait_for_slskd_healthy(soularr.slskd_startup_timeout):
            if soularr.shutdown_event.is_set():
                break
            logger.error(
                "slskd is not available; skipping this cycle. Nothing was fetched "
                "or searched, and the wanted list is untouched."
            )
            soularr.update_status(
                state="idle", slskd_healthy=False,
                last_cycle_outcome="slskd_unavailable",
                admitted=0, transferring=0, pending=0, importing=0,
            )
            soularr._interruptible_sleep(soularr.daemon_poll_interval, soularr.shutdown_event)
            continue
        soularr.update_status(slskd_healthy=True)
        try:
            # Clear the per-cycle failure record up front, then reconcile the
            # persisted in-flight list against slskd before resuming it.
            soularr.reset_failure_list()
            in_flight = soularr.reconcile_in_flight(
                soularr.load_grab_list(soularr.grab_list_file_path)
            )
            # Take the resumed albums' leases back so the heartbeat renews them
            # (F-12); see claims.adopt_resumed.
            soularr.claims.adopt_resumed(in_flight.keys())
            # Phase 4.8: re-drive any import interrupted by a prior crash/shutdown.
            # Recovery records terminal outcomes via stats_record_grab, which drops
            # records while no run is open — open the run first (start_run is
            # idempotent; the start below joins this run).
            if soularr.has_pending_imports(in_flight):
                soularr.stats_start_run()
            in_flight = soularr.recover_pending_imports(in_flight)
            # Pause suspends admission of NEW albums. The windowed driver enforces
            # that per poll, but the batch path (windowing off) admits everything
            # up front with no pause check — so while paused don't fetch/search
            # new wanted albums at all; in-flight downloads are still monitored to
            # completion below, mirroring the windowed pause semantics.
            wanted = [] if paused else soularr.collect_wanted_records()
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
                # Close a recovery-only run (no-op when none was opened).
                soularr.stats_finish_run(exit_status="ok")
                logger.info("No wanted releases and nothing in flight; idling.")
                soularr.update_status(
                    state="paused" if paused else "idle",
                    admitted=0, transferring=0, pending=0, importing=0,
                )
                # Nothing is downloading and no monitor run is active, so the
                # windowed poll's service() call never fires. Service any queued
                # force import here instead — an empty grab_list is drained by
                # definition, so a request made while idle starts at once.
                soularr.tasks.service({})
        except Exception:
            logger.exception("Unexpected error in daemon loop; continuing.")
            # Setup failed before the inner handler could record anything, so
            # without this the daemon keeps looping while status.json still shows
            # the last good cycle. A setup failure can be permanent — an
            # unreadable grab_list.json aborts every cycle identically — and a
            # daemon that does nothing forever must not read as healthy on the
            # page an operator actually watches.
            soularr.stats_finish_run(exit_status="fatal")
            soularr.update_status(last_cycle_outcome="fatal")

        # Periodic folder-cache maintenance so a long-lived process persists the
        # directory-listing work it accumulates between the start-up and shutdown
        # flushes that cli.main performs — and (Phase 4.5) expires TTL-stale entries
        # mid-run rather than only at the next load.
        now = soularr.time.time()
        if soularr.cache_flush_interval and (now - last_flush) > soularr.cache_flush_interval:
            soularr._maintain_folder_cache()
            last_flush = now

        # Periodic storage reclamation (soularr/reaper.py). service() owns its own
        # interval gate and returns immediately — the pass itself runs on a thread
        # the reaper owns, because it can run beets over the whole download dir and
        # blocking here would stall the poll that observes transfers finishing.
        #
        # No grab_list is handed over on purpose: `in_flight` is this cycle's
        # opening snapshot, and by the time the worker runs it would not name the
        # albums admitted since. The pass reads the journal itself instead.
        #
        # Wrapped even though service() is written not to raise: this is the loop
        # that downloads music, and no maintenance task may be able to stop it.
        try:
            soularr.reaper.service(now=now)
        except Exception:
            logger.exception("Reaper service failed; the daemon is unaffected.")

        # Overflow offload (soularr/offload.py). Non-blocking; the pass runs on
        # the offloader's own thread. Wrapped for the same reason as the reaper.
        try:
            soularr.offload.service()
        except Exception:
            logger.exception("Offload service failed; the daemon is unaffected.")

        if soularr.shutdown_event.is_set():
            break
        soularr._interruptible_sleep(soularr.daemon_poll_interval, soularr.shutdown_event)

    soularr.update_status(state="draining")
    soularr._status_enabled = False
    logger.info("Daemon loop exited.")
    # The discrete loop only leaves the while when shutdown_event is set, so
    # reaching here always means it was asked to stop.
    return True
