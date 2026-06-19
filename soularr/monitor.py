"""
Download monitoring: classifying per-album download state (stalled/started) and
the main polling loop that retries, requeues, imports and removes albums.
"""
import time
import threading
import logging
from datetime import datetime

import soularr

logger = logging.getLogger("soularr")


def classify_album_state(album_entry):
    """
    Classifies the current download state of an album into one of three states:
    - "not_started": no file has any bytes transferred and none is InProgress.
      The album is queued locally or remotely. Defer to the next run.
    - "downloading": at least one InProgress file is transferring bytes faster
      than stalled_speed_threshold, or the stall poll counter hasn't been
      exceeded yet. Keep monitoring.
    - "stalled": all InProgress files have transferred bytes slower than
      stalled_speed_threshold for stalled_speed_polls consecutive poll cycles.
      Cancel and remove the album.
    Progress is measured as the delta of bytesTransferred between poll cycles
    (tracked via "last_bytes"/"last_bytes_time" on each file) rather than
    slskd's averageSpeed, which is a lifetime average: a download that started
    fast and then froze keeps a high averageSpeed forever and would never be
    flagged as stalled.
    The stall counter ("stall_polls") is stored directly on album_entry and
    incremented each poll cycle where no file is making sufficient progress.
    It is reset to zero as soon as any file is making progress. The first
    sighting of an InProgress file only records a baseline — no judgement is
    made until a second sample exists.
    """
    files = album_entry["files"]
    # Determine whether any file has progressed beyond being purely queued.
    # A file counts as "started" if it has transferred bytes, is InProgress, or
    # has reached a terminal "Completed, ..." state. The terminal case matters
    # for failures that never transfer a byte — most importantly "Completed,
    # Rejected", where a peer denies the queue request before any transfer. Such
    # files have bytesTransferred == 0 and are not InProgress, so without the
    # terminal check the album would be misclassified as "not_started" and the
    # monitor loop would defer it forever, never running the rejection / error
    # handlers (and never blocking a repeatedly-rejecting user).
    any_started = any(
        f.get("status") and (
            f["status"].get("bytesTransferred", 0) > 0
            or "InProgress" in f["status"].get("state", "")
            or "Completed" in f["status"].get("state", "")
        )
        for f in files
    )
    if not any_started:
        return "not_started"
    # Check whether any InProgress file is making sufficient progress
    in_progress_files = [
        f for f in files
        if f.get("status") and "InProgress" in f["status"].get("state", "")
    ]
    if not in_progress_files:
        # All files are either done or in a terminal state — not stalled, let
        # the normal completion/error handlers deal with it
        return "downloading"
    now = time.time()
    any_measurable = False
    making_progress = False
    for f in in_progress_files:
        bytes_now = f["status"].get("bytesTransferred", 0)
        last_bytes = f.get("last_bytes")
        last_time = f.get("last_bytes_time")
        f["last_bytes"] = bytes_now
        f["last_bytes_time"] = now
        if last_bytes is None or last_time is None:
            # First sighting of this file in progress — baseline recorded,
            # nothing to compare against yet.
            continue
        any_measurable = True
        elapsed = max(now - last_time, 1e-9)
        if (bytes_now - last_bytes) / elapsed >= soularr.stalled_speed_threshold:
            making_progress = True
    if not any_measurable:
        # Can't judge progress until a second sample exists; leave the stall
        # counter untouched either way.
        return "downloading"
    if making_progress:
        album_entry["stall_polls"] = 0
        return "downloading"
    album_entry["stall_polls"] = album_entry.get("stall_polls", 0) + 1
    if album_entry["stall_polls"] >= soularr.stalled_speed_polls:
        return "stalled"
    logger.debug(
        f"Slow/stalled poll {album_entry['stall_polls']}/{soularr.stalled_speed_polls} "
        f"for: {album_entry['title']} - {album_entry['artist']}"
    )
    return "downloading"


def monitor_downloads(grab_list, failed_grab):
    soularr.save_grab_list(soularr.grab_list_file_path, grab_list)
    import_threads = []
    failed_grab_lock = threading.Lock()

    def threaded_import(album_data):
        # Only touches album_data (already removed from grab_list) and failed_grab.
        # It must never read or serialize grab_list — that stays exclusively on the
        # main thread so its nested dicts are never mutated mid-serialization.
        thread_failed = []
        soularr.process_completed_album(album_data, thread_failed)
        if thread_failed:
            with failed_grab_lock:
                failed_grab.extend(thread_failed)

    def block_failing_peers(usernames):
        """
        Temporarily block the given peer(s) for the current album so they aren't
        retried for it until the block decays. Recorded immediately on the first
        failed transfer — a failed download is a per-peer problem, so the album
        itself stays wanted and is re-searched against other peers next run rather
        than being counted toward the album-level search denylist.
        """
        if not soularr.enable_download_blocklist:
            return
        recorded = False
        for username in {u for u in usernames if u}:
            soularr.block_album_user(
                soularr.download_blocklist, album_id, username,
                soularr.max_peer_download_failures,
            )
            recorded = True
        if recorded:
            soularr.save_download_blocklist(soularr.download_blocklist_path, soularr.download_blocklist)

    def delete_album(reason, block_users=None):
        if block_users:
            block_failing_peers(block_users)
        soularr.cancel_and_delete(grab_list[album_id]["files"])
        logger.info(f"{reason} Album: {grab_list[album_id]['title']} Artist: {grab_list[album_id]['artist']}")
        failed_grab.append({
            "id": album_id,
            "title": grab_list[album_id]["title"],
            "artistName": grab_list[album_id]["artist"],
        })
        soularr.stats_record_grab(grab_list[album_id], "download_failed", album_id=album_id)
        del grab_list[album_id]
        soularr.save_grab_list(soularr.grab_list_file_path, grab_list)

    def handle_failed_file(file, problems):
        """
        Recovery path for a single file that ended in a non-terminal-success
        state — TimedOut, Errored, Cancelled or Aborted. Retries the file up to
        5 times before giving up; if it can't be recovered the *whole* album is
        failed (delete_album) so it returns to the wanted list and is re-searched
        next run. Crucially, the file is never dropped from tracking on its own:
        a partially-successful album must never be imported truncated.

        Cancelled/Aborted are treated identically to TimedOut/Errored. A peer (or
        slskd) killing one transfer mid-album is transient — often the peer went
        offline — so it deserves the same retry, and on permanent failure the
        album fails as a unit rather than importing short.

        Uses a non-blocking 30s back-off: on first detection the file is given a
        "retry_after" timestamp and we return immediately so the monitor loop
        keeps polling every other album. The actual requeue happens on a later
        poll cycle once the back-off has elapsed.
        Returns True if the album was deleted and the outer loop should break.
        """
        if len(problems) == len(grab_list[album_id]["files"]):
            delete_album("Failed grab of", block_users=[p["username"] for p in problems])
            return True
        for download_file in grab_list[album_id]["files"]:
            if file["filename"] == download_file["filename"]:
                now = time.time()
                # First time we see this error: schedule a delayed requeue
                # instead of blocking the whole loop with a sleep.
                if "retry_after" not in download_file:
                    download_file["retry_after"] = now + 30
                    logger.info(f"Download error, scheduling requeue in 30s: {file['filename']}")
                    return False
                # Back-off not elapsed yet — leave it for a future poll cycle.
                if now < download_file["retry_after"]:
                    return False
                # Back-off elapsed: perform the requeue now.
                del download_file["retry_after"]
                if "retry" not in download_file:
                    download_file["retry"] = 0
                download_file["retry"] += 1
                if download_file["retry"] < 5:
                    size = file["size"]
                    data_dict = [{"filename": file["filename"], "size": size}]
                    logger.info(
                        f"Download error (attempt {download_file['retry']}/5). Requeue file: {file['filename']}")
                    requeue = soularr.slskd_do_enqueue(
                        file["username"],
                        data_dict,
                        file["file_dir"],
                    )
                    if requeue is not None:
                        download_file["id"] = requeue[0]["id"]
                        _ = soularr.slskd_download_status(grab_list[album_id]["files"])
                    else:
                        delete_album("Failed grab of", block_users=[file["username"]])
                        return True
                else:
                    delete_album("Failed grab of", block_users=[file["username"]])
                    return True
        return False

    def handle_status_read_failure(album_id):
        """
        Called when slskd_download_status couldn't read every file's status for
        the album. Two cases:
          - At least one file is flagged status_missing (slskd 404'd it): the
            transfer vanished from slskd and the album can never complete. Count
            it; once it persists for vanished_transfer_polls consecutive cycles,
            fail the album (cancel any survivors, drop it, record the failure) so
            it returns to the wanted list and is re-searched next run. Without
            this an album whose transfers disappeared would be skipped every cycle
            and carried in grab_list.json forever, never re-downloaded.
          - No file is missing (purely transient read failure, e.g. slskd briefly
            unreachable): reset the counter and defer the album to the next run, so
            a momentary blip never fails it.
        Returns True while the album is still pending in its vanished-transfer
        grace window — the monitor loop must keep cycling so the grace can elapse
        and the album be failed within this run (a missing transfer otherwise
        leaves nothing "downloading", and the loop would exit before the grace
        counter ever reached the threshold). Returns False once the album is
        failed/deleted, or for a transient failure (deferred like any other
        unreadable album).
        """
        files = grab_list[album_id]["files"]
        if not any(f.get("status_missing") for f in files):
            grab_list[album_id].pop("vanished_polls", None)
            return False
        grab_list[album_id]["vanished_polls"] = grab_list[album_id].get("vanished_polls", 0) + 1
        if grab_list[album_id]["vanished_polls"] >= soularr.vanished_transfer_polls:
            delete_album(
                "Transfers vanished from slskd for",
                block_users=[f.get("username") for f in files if f.get("status_missing")],
            )
            return False
        logger.warning(
            f"Transfer(s) missing from slskd "
            f"{grab_list[album_id]['vanished_polls']}/{soularr.vanished_transfer_polls} "
            f"for: {grab_list[album_id]['title']} - {grab_list[album_id]['artist']} — "
            f"will fail the album if they don't reappear."
        )
        return True

    def handle_rejected(file, problems):
        """
        On any rejection, immediately increments the rejecting user's rejection count
        and blocks them if the threshold is reached. Then deletes the album so it will
        be re-searched on the next run and a different user can be tried.
        Returns True always — a rejection always ends monitoring of this album.
        """
        rejecting_user = file["username"]
        # Drop rejections that have aged out of the decay window, then record this
        # one. The effective tally is the number of recent timestamps.
        recent = soularr.prune_old_rejections(soularr.user_rejections.get(rejecting_user, []), soularr.rejection_decay_hours)
        recent.append(datetime.now().strftime(soularr.REJECTION_TS_FORMAT))
        soularr.user_rejections[rejecting_user] = recent
        rejection_count = len(recent)
        # Persist immediately so the tally survives across runs (and a mid-run
        # crash) rather than only living in memory for this invocation.
        soularr.save_rejections(soularr.rejections_path, soularr.user_rejections)
        logger.info(
            f"User {rejecting_user} rejected a download "
            f"({rejection_count}/{soularr.max_user_rejections}): {file['filename']}"
        )
        if rejection_count >= soularr.max_user_rejections:
            if rejecting_user not in soularr.ignored_users:
                soularr.ignored_users.append(rejecting_user)
                soularr.save_rejected_users(
                    soularr.rejected_users_path,
                    soularr.load_rejected_users(soularr.rejected_users_path) + [rejecting_user]
                )
                logger.warning(
                    f"User {rejecting_user} has been auto-added to ignored_users "
                    f"after {rejection_count} rejected download(s)"
                )
        delete_album("Rejected download, re-queuing for next search run:", block_users=[rejecting_user])
        return True

    poll_count = 0
    try:
        while True:
            # Heap freed by completed imports and status polling otherwise stays
            # resident for the rest of this (potentially hours-long) loop; trim it
            # back to the OS every ~5 minutes of polling.
            poll_count += 1
            if poll_count % 60 == 0:
                soularr.trim_memory()
            # Whether any album classified as "downloading" this cycle and is still
            # being tracked after its handlers ran. classify_album_state mutates the
            # stall counter as a side effect, so it must be called exactly once per
            # album per cycle — re-classifying for the exit check would double-count
            # stall polls (halving the effective stall window) and could detect a
            # stall without running the cancellation path.
            any_downloading = False
            # Albums whose status couldn't be read this cycle (transient slskd error).
            # They survive in grab_list but their real state is unknown this cycle, so
            # they must not be recorded as "deferred" (which means not-yet-started) if
            # the loop happens to exit now.
            read_failed_ids = set()
            for album_id in list(grab_list.keys()):
                if not soularr.slskd_download_status(grab_list[album_id]["files"]):
                    # Couldn't read every file's status. Either the transfers vanished
                    # from slskd (404 — fail the album after a grace period) or it's a
                    # transient read failure (defer this cycle). Don't fall through to
                    # classification. While an album sits in its vanished-transfer
                    # grace window, keep the loop alive so the grace can elapse and the
                    # album be failed this run rather than carried to the next.
                    read_failed_ids.add(album_id)
                    if handle_status_read_failure(album_id):
                        any_downloading = True
                    continue
                # All statuses read cleanly — clear any pending vanished-transfer grace.
                grab_list[album_id].pop("vanished_polls", None)
                album_done, problems = soularr.downloads_all_done(grab_list[album_id]["files"])
                state = soularr.classify_album_state(grab_list[album_id])
                if state == "not_started":
                    logger.debug(
                        f"Album not yet started, deferring: "
                        f"{grab_list[album_id]['title']} - {grab_list[album_id]['artist']}"
                    )
                    continue
                if state == "stalled":
                    # Block the peer(s) we were still waiting on — the ones whose
                    # transfers never finished — not any disk that already succeeded.
                    delete_album(
                        "Stalled (no transfer progress) for",
                        block_users=[
                            f.get("username") for f in grab_list[album_id]["files"]
                            if not (f.get("status") and "Completed, Succeeded" in f["status"].get("state", ""))
                        ],
                    )
                    continue
                # state == "downloading": handle problems or completion normally
                if problems is not None:
                    logger.debug(f"Download problems detected for album_id: {album_id}")
                    for file in problems:
                        logger.debug(f"Checking {file['filename']}")
                        match file["status"]["state"]:
                            case ("Completed, Cancelled" | "Completed, Aborted"
                                  | "Completed, TimedOut" | "Completed, Errored"):
                                if handle_failed_file(file, problems):
                                    break
                            case "Completed, Rejected":
                                if handle_rejected(file, problems):
                                    break
                else:
                    if album_done:
                        album_data = grab_list[album_id]
                        album_data["album_id"] = album_id
                        logger.info(f"Completed download of Album: {album_data['title']} Artist: {album_data['artist']}")
                        del grab_list[album_id]
                        soularr.save_grab_list(soularr.grab_list_file_path, grab_list)
                        t = threading.Thread(
                            target=threaded_import,
                            args=(album_data,),
                            daemon=True
                        )
                        t.start()
                        import_threads.append(t)
                # Deleted/imported albums are gone from grab_list by now; anything
                # still tracked here was "downloading" and needs another cycle.
                if album_id in grab_list:
                    any_downloading = True
            # Exit once no album is actively downloading.
            # not_started albums that survived are persisted to grab_list.json
            # below and will be resumed on the next run.
            if not any_downloading:
                if grab_list:
                    logger.info(
                        f"{len(grab_list)} album(s) deferred (queued but not yet started) — "
                        "persisting for next run."
                    )
                    for album_id in grab_list:
                        # Skip albums we couldn't read this cycle: "deferred" means
                        # not-yet-started, and we genuinely don't know their state.
                        if album_id in read_failed_ids:
                            continue
                        soularr.stats_record_grab(grab_list[album_id], "deferred", album_id=album_id)
                    soularr.save_grab_list(soularr.grab_list_file_path, grab_list)
                break
            time.sleep(5)
    finally:
        # Join import workers before returning OR propagating an exception.
        # threaded_import runs record_album on daemon threads; a fatal error
        # mid-monitor must not let the caller's except-handler run
        # stats_finish_run while a worker is still writing (which would drop or
        # under-count that album, or race the run-row finalize).
        if import_threads:
            logger.info(f"Waiting for {len(import_threads)} import(s) to finish...")
            for t in import_threads:
                t.join()
            logger.info("All imports complete.")
    logger.info("All downloads complete.")
    if import_threads:
        try:
            soularr.slskd.transfers.remove_completed_downloads()
            logger.info("Removed completed downloads from SLSKD.")
        except Exception:
            logger.warning("Failed to remove completed downloads from SLSKD.", exc_info=True)
