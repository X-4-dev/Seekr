
# Soularr — Full Changelog

This document covers every difference between the [original Soularr script](https://github.com/mrusse/soularr) and the current version. Changes are split into two groups: those that were already present in the base version before further work began, and those introduced during the subsequent improvement session. A complete [Config Reference](#config-reference) is at the bottom.

---

## Part 1 — Pre-existing changes (original → base version)

These changes were already in place before the improvement session began.

---

### Threaded imports

**Original:** `process_completed_album` was called synchronously inside the monitoring loop. While an album was being imported, all other downloads were frozen — nothing could complete, retry, or time out.

**Changed:** Imports run in daemon threads via `threading.Thread`. The monitoring loop continues polling all other in-progress downloads while an import is happening. `threading.Lock` guards shared state (`failed_grab`, `grab_list.json`) against concurrent writes.

---

### Download candidate load balancing

**Original:** `try_enqueue` iterated users in arbitrary order and picked the first one whose directory matched. All downloads from a single run could stack onto the same peer.

**Changed:** All matching candidates are collected before any enqueue is attempted. They are sorted by current load (number of albums already being downloaded from that user), with `hasFreeUploadSlot` and `uploadSpeed` (from search results, no extra API calls) as tiebreakers. The least-loaded, fastest user with a free slot is tried first. The same sorting is applied to per-disk candidates in `try_multi_enqueue`.

Sort priority:
1. Lowest current `user_load`
2. `hasFreeUploadSlot = true` first
3. Highest `uploadSpeed`
4. Alphabetical username (stable tiebreaker)

---

### Persist and resume in-progress downloads across restarts

**Original:** If Soularr was stopped while downloads were in progress, all state was lost. On the next run, albums were re-searched from scratch.

**Changed:** The grab list is written to `grab_list.json` after every state change. On startup, if `grab_list.json` exists, those downloads are resumed via `monitor_downloads` before the new search cycle begins. Completed or failed albums from the resume are handled normally. The file is removed once the resume is complete.

---

### Persist folder cache across runs

**Original:** The in-memory `folder_cache` (peer directory listings fetched from SLSKD) was discarded on every exit. On the next run, every directory had to be re-fetched from peers over the network.

**Changed:** The folder cache is saved to `folder_cache.json` on exit and loaded on startup. Entries older than `folder_cache_ttl_hours` are expired on load to prevent stale data accumulating. This significantly reduces Soulseek network traffic across consecutive runs.

---

### Persist and auto-reload rejected users

**Original:** `ignored_users` was populated only from `config.ini`. Users auto-added to the block list during a run were forgotten on the next run.

**Changed:** Auto-blocked users are written to `rejected_users.txt` immediately when blocked. On startup, the file is loaded and merged with `ignored_users` from config. Previously rejected users are therefore blocked permanently across runs without requiring manual config edits.

---

### Albums unmonitored in Lidarr on search and download failure

**Original:** `search_and_queue` did not unmonitor albums in Lidarr when a search returned no results or when no matching download could be found. Failed albums would be re-queued on every subsequent Soularr run indefinitely.

**Changed:** Albums are unmonitored in Lidarr immediately when either condition occurs:
- The SLSKD search returned no results
- A search returned results but no acceptable match was found across all releases

---

### Denylist fully wired into end-of-run handling

**Original:** The search denylist update at the end of `grab_most_wanted` was present but commented out. Failure counts were never incremented and successful albums were never cleared from the denylist.

**Changed:** After each run, failure counts are incremented for all failed albums and cleared for successful ones. `failure_list.txt` is written and all failed albums are unmonitored in Lidarr when `remove_wanted_on_failure = true`.

---

### Denylisted albums are unmonitored in Lidarr

**Original:** `filter_list` logged denylisted albums as skipped but took no other action. Denylisted albums would reappear in wanted records on every run.

**Changed:** When `enable_search_denylist = true`, albums that have reached `max_search_failures` are unmonitored in Lidarr when filtered out, so they stop appearing in wanted records entirely.

---

### User rejection tracking

**Original:** The rejection handler retried rejected files against the same user indefinitely (up to `file_count * 1.2` retries per album). There was no per-user rejection counter and no mechanism to block users that consistently rejected downloads.

**Changed:** A per-user `user_rejection_count` is tracked across albums within a run. When a user's rejection count reaches `max_user_rejections`, they are added to `ignored_users` and persisted to `rejected_users.txt`.

---

### `move_failed_import` uses absolute paths

**Original:** Used `failed_imports_dir = "failed_imports"` (relative to current working directory). This was fragile and could write to an arbitrary directory depending on where the script was invoked from.

**Changed:** Uses `os.path.join(slskd_download_dir, "failed_imports")` for an absolute, predictable path.

---

### `cancel_and_delete` and `process_completed_album` use absolute paths

**Original:** Both called `os.chdir(slskd_download_dir)` then operated on relative paths. Relying on `os.chdir` in a long-running process is fragile.

**Changed:** All paths use `os.path.join` with `slskd_download_dir` as the base. `os.chdir` removed from both functions.

---

### Bug: Search timeout compared ms against seconds

**Original:**
```python
if (time.time() - start_time) > config.getint("Search Settings", "search_timeout", fallback=5000):
```
`time.time()` returns seconds elapsed. `search_timeout` is in milliseconds (default 5000). This comparison means the timeout only fired after 5000 seconds (~83 minutes), not 5 seconds.

**Fixed:**
```python
if (time.time() - start_time) > config.getint("Search Settings", "search_timeout", fallback=5000) / 1000:
```

---

### Bug: `setup_logging` crashed on unrecognised config keys

**Original:** Passed the entire `config["Logging"]` `SectionProxy` object directly to `logging.basicConfig(**log_config)`. Any unrecognised key in the `[Logging]` section raised a `TypeError`.

**Fixed:** Only the valid keys (`level`, `format`, `datefmt`, `filename`, `filemode`) are extracted before passing to `basicConfig`.

---

### `choose_release` fallback not logged

**Original:** When no preferred release matched the configured criteria, the fallback selection was silent with no indication in the logs of what was chosen or why.

**Changed:** The fallback release is logged with its ID and track count.

---

### Verbose noise reduced: cache hits logged at DEBUG

**Original:** Cache hits in `check_for_match` and the per-user caching loop in `search_for_album` were logged at `INFO`, producing a line per user per folder per album in normal operation.

**Changed:** Both are logged at `DEBUG`, hidden at the default `INFO` level.

---

### Unused code removed

- `import operator` — imported but never used
- `from slskd_api.apis import users` — imported but never used; the users API is accessed via `slskd.users`
- `lidarr_disable_sync` / `[Lidarr] disable_sync` config key — read and stored but never acted on anywhere in the script
- `lidarr_artist_name` in `album_match` — assigned but never referenced

---

## Part 2 — Improvement session changes

---

### Bug: PyarrResourceNotFound crash on album lookup

**Problem:** Multiple places called `lidarr.get_album(album_id)` with no error handling. If an album had been deleted from Lidarr since it was queued, `pyarr` raised `PyarrResourceNotFound` and crashed the entire script. The most common trigger was the startup resume path with a stale `grab_list.json` referencing albums since removed from Lidarr.

**Fix:** All `lidarr.get_album()` calls wrapped in try/except. On failure a warning is logged and execution continues. Affected locations: `delete_album`, `handle_rejected`, `move_files_to_import_folder`, `trigger_lidarr_import`.

---

### Bug: IndexError in release format check

**Problem:** `choose_release` accessed `release["format"][1]` to detect multi-disc releases. If Lidarr returned a single-character format string, this raised an `IndexError`.

**Fix:** `len(release["format"]) > 1` checked before accessing index 1.

---

### Bug: ZeroDivisionError on empty album

**Problem:** `album_match` calculated an average match ratio by dividing by `len(counted)`. If Lidarr returned an album with zero tracks, `0 == 0 → True` passed the guard condition and then divided by zero.

**Fix:** `len(counted) > 0` guard added before the division.

---

### Bug: Infinite loop in Lidarr import command polling

**Problem:** `trigger_lidarr_import` polled the Lidarr command in a `while True` loop with no timeout. A stuck command would hang the script indefinitely.

**Fix:** 300-second ceiling applied. Network errors during polling are caught and retried. Early return on timeout with an error log.

---

### Bug: Unhandled exception in directory cleanup

**Problem:** `cancel_and_delete` called `shutil.rmtree` with no error handling. A permissions error would raise an unhandled exception, aborting cleanup for all remaining files.

**Fix:** Wrapped in try/except with a warning log.

---

### Bug: `handle_cancelled_or_aborted` caused an infinite loop

**Problem:** When a non-audio file (e.g. `album.nfo`) was cancelled by a peer, the handler logged "skipping" but did not remove the file from the tracking list. On every subsequent 5-second poll the cancelled file reappeared as a problem, looping indefinitely.

**Fix:** The cancelled file is removed from `grab_list[album_id]["files"]`. The album is only deleted if every tracked file was cancelled.

---

### Bug: `handle_cancelled_or_aborted` implicit variable capture

**Problem:** Unlike the other two problem handlers, this function read `file` implicitly from the enclosing loop scope rather than taking it as a parameter. A future refactor could silently use a stale value.

**Fix:** `file` added as an explicit parameter, consistent with the other handlers.

---

### Bug: User rejection blocking never triggered

**Problem:** Three compounding bugs:
1. Rejected files were re-enqueued to the **same user that just rejected them**.
2. `user_rejection_count` was only incremented after exhausting the per-album retry limit, not on each rejection.
3. The block threshold required `max_user_rejections` worth of exhausted retry loops.

**Fix:** `handle_rejected` rewritten. On any single rejection: count incremented immediately, user blocked and persisted if threshold reached, album deleted for re-search next run. Retry-to-same-user loop removed entirely.

---

### Bug: Completed downloads not removed from SLSKD

**Problem:** The script called `slskd.transfers.remove_download(username, id)` per file. This method does not exist, raising `AttributeError`. The failure was logged at `DEBUG` level, making it invisible.

**Fix:** Replaced with a single `slskd.transfers.remove_completed_downloads()` call (the correct API method) after all import threads finish. Failures logged at `WARNING`.

---

### Bug: Completed downloads never cleared in continuous daemon mode

**Problem:** The `remove_completed_downloads()` call sits *after* the windowed driver's poll loop. Once daemon mode became the default and the production config enabled continuous mode (Phase 4.2), that loop only breaks on shutdown — so completed transfers were only cleared from slskd when the daemon stopped, never during normal operation. The discrete/run-once paths (which drain and exit each cycle) were unaffected.

**Fix:** Added `_drain_completed_downloads`, a continuous-mode sweep that runs each poll and clears finished transfers from slskd as imports complete. It only calls slskd when more imports have finished than were cleared last sweep (idle polls don't hit the API), and keeps its count on failure so the next poll retries. Safe to clear succeeded transfers under still-in-flight albums: a vanished `Completed, Succeeded` transfer is preserved by the status read and the resume reconcile.

---

### Bug: Continuous-mode cleanup removed in-progress albums' finished tracks

**Problem:** The previous fix (`_drain_completed_downloads`) and the end-of-loop cleanup both called slskd's **global** `remove_completed_downloads()`, which deletes *every* `Completed, Succeeded` transfer. An album still downloading some of its tracks often already has others finished, and a sweep triggered by an *unrelated* album's import (or by a daemon shutdown that left in-flight albums to resume) would wipe those finished tracks. If a track was cleared before soularr polled its success, the next poll saw an HTTP 404, marked it `status_missing`, and eventually failed the still-in-progress album — re-searching and re-downloading an album whose files were already on disk.

**Fix:** Replaced the global sweep with `_remove_album_downloads`, which removes only the just-imported album's own transfers (by id, via `cancel_download(..., remove=True)`), called from the import thread as each album finishes. This clears completed transfers continuously in daemon mode without ever touching another album's downloads. `_drain_completed_downloads` was removed; the end-of-loop `remove_completed_downloads()` now runs only at a fully-drained exit (no albums still in flight), so a shutdown that leaves in-flight albums in slskd can't wipe their succeeded partial files.

---

### Bug: Search deletion crash on missing search

**Problem:** `slskd.searches.delete(search["id"])` had no error handling. If SLSKD had already cleared the search, an unhandled exception crashed the run.

**Fix:** Wrapped in try/except with a warning log.

---

### Bug: Download filter silently doing nothing due to whitespace

**Problem:** Config values like `flac, mp3` were split on commas without stripping whitespace, producing entries like `" mp3"`. Extension comparisons never matched, so the entire filter silently passed everything through.

**Fix:** All comma-separated config values stripped of whitespace on load.

---

### Bug: Download filter bypassed by SLSKD directory-level queueing

**Problem:** `download_filter` removed unwanted files before calling `slskd.transfers.enqueue()`. However, SLSKD queues at directory level — it enqueues the entire directory regardless of which specific files were listed. Non-audio files still appeared in the queue.

**Fix:** After enqueue, the actual queue is fetched and any file not in the originally requested list is immediately cancelled. The pre-filter is retained to minimise what is requested.

---

### Bug: Empty download list treated as success

**Problem:** If filtering removed all files, `slskd_do_enqueue` returned `[]`. The caller checked `if downloads is not None`, which `[]` passes. An album with no files was added to the grab list, immediately marked complete, and an empty folder was imported into Lidarr.

**Fix:** Check changed to `if downloads is not None and len(downloads) > 0`.

---

### Bug: `extensions_whitelist` default included `nfo`

**Problem:** Default was `"txt,nfo,jpg"`. Anyone using `use_extension_whitelist = true` without an explicit whitelist would be whitelisting the most commonly unwanted file type.

**Fix:** Default changed to `"txt,jpg"`.

---

### Behaviour: Unmonitoring happens before Lidarr import

**Original:** Albums were unmonitored in Lidarr after the import scan completed. A failed or partial scan could cause Lidarr to re-queue the album.

**Changed:** Albums are unmonitored immediately before the `DownloadedAlbumsScan` command is issued. Failed imports are moved to `failed_imports/` for manual recovery. The album remains unmonitored regardless of scan outcome.

---

### Behaviour: Queued-but-not-started albums deferred rather than timed out

**Original:** The monitoring loop waited until every album either completed or hit the `stalled_timeout` clock. SLSKD commonly queues downloads for hours, so Soularr would sit idle for the full timeout period per queued album.

**Changed:** Albums are classified each poll cycle into `not_started`, `downloading`, or `stalled`. `not_started` albums are skipped for the current session, left in `grab_list.json`, and resumed on the next run. The loop exits as soon as no `downloading` albums remain, immediately returning to searching.

---

### Behaviour: Stall detection replaced with speed-based monitoring

**Original:** A `stalled_timeout` clock cancelled any album that had not completed within the timeout period, regardless of whether it was progressing.

**Changed:** Stall detection uses `averageSpeed` reported per file by SLSKD. An album is only cancelled when all `InProgress` files have consistently reported speed below `stalled_speed_threshold` for `stalled_speed_polls` consecutive poll cycles (~60 seconds by default). A slow but progressing download is left alone. The stall counter persists in `grab_list.json` across restarts.

**Removed config keys:** `stalled_timeout`, `remote_queue_timeout`

**New config keys:** `stalled_speed_threshold`, `stalled_speed_polls`

---

### Behaviour: Resource fork files always filtered

Synology NAS and macOS peers expose hidden resource fork files alongside every real file (`music.flac@SynoResource`, `@eaDir/`, `._filename`). These appeared in queues, were rejected, and caused monitoring loops.

The following patterns are stripped unconditionally before any other filtering, regardless of the `download_filtering` setting:

- `@SynoResource` — Synology NAS resource forks
- `@eaDir` — Synology extended attribute directories
- `._` prefix — macOS resource forks

---

### Performance: Parallel album processing

**Original:** `search_and_queue` processed wanted albums strictly one at a time — for each album it ran the search, waited for SLSKD to finish it, matched results, and enqueued downloads before moving to the next. Each album's search is almost entirely I/O *waiting* (a search round-trip, a settle delay, a poll loop up to `search_timeout`, then an enqueue-verification wait), so large wanted lists spent most of their wall-clock time idle even though the CPU work is trivial.

**Changed:** Album processing can now run across a pool of worker threads, controlled by a new `search_workers` config key (default `1` = original sequential behaviour, byte-for-byte). With `search_workers > 1`, a `ThreadPoolExecutor` runs the full search → match → enqueue pipeline per album concurrently (`process_album`), so downloads start as soon as an album matches rather than after every search finishes. A crashed worker is recorded and the batch continues.

Supporting thread-safety work:

- **Per-thread SLSKD client.** `slskd` is now a `_SlskdClientProxy` backed by `threading.local()`, so each worker thread gets its own `SlskdClient` / `requests.Session` instead of sharing one non-thread-safe session. Clients are constructed lazily per thread and reused within it.
- **Locks around shared state.** `folder_cache_lock` guards `folder_cache` and `broken_user`; `enqueue_lock` guards the `user_load` candidate-selection and load *reservation* so concurrent albums don't all pile onto the same peer; `search_failure_lock` guards the immediate search-failure handling. Locks are held only around in-memory ops, never around SLSKD network calls.
- **Load-balancing reservation pattern.** Under concurrency, a candidate user's `user_load` is incremented while still holding `enqueue_lock` (reserved) before the enqueue is attempted, and released on failure, so parallel albums see each other's in-flight choices and spread across peers.

**New config key:** `search_workers`

---

### Bug: Parallel searches not waiting for SLSKD completion

**Original (under the new parallel path):** SLSKD only runs a couple of network searches at once and parks the rest in a `Queued` state until a slot frees up. The completion check treated any state other than `InProgress` (and later, anything that wasn't `Requested`/`InProgress`) as finished, so queued searches were read immediately as "0 results." With `delete_searches` on, the still-queued search was then deleted before it ever ran — cascading into whole batches of albums being skipped.

**Changed:** A search is now considered complete only when its state contains `Completed` (Soulseek.NET always reports terminal states as `Completed, <reason>`). `Queued`, `Requested`, and `InProgress` all mean "keep polling." The per-search timeout (`search_timeout` + grace) is only counted down once the search is actually `InProgress`; while it sits `Queued` behind the concurrency limit the deadline is deferred, with a separate long hard-deadline as a last-resort guard against a permanently stuck search. This lets `search_workers` be raised above SLSKD's concurrent-search limit safely.

---

### Bug: Enqueued downloads not surfacing under concurrency

**Original:** After enqueueing, `slskd_do_enqueue` waited a single fixed `time.sleep(5)` then read `get_downloads`. Under parallel load SLSKD is slower to surface newly enqueued transfers, so the read often happened before the files appeared — matches were found and enqueued but treated as failed, and not tracked for monitoring.

**Changed:** The fixed sleep is replaced with a polling loop that re-checks `get_downloads` every couple of seconds (up to a deadline) until the enqueued files appear in the target directory, tolerating transient read failures. Only then are the files tracked; if they never appear it's treated as a failed enqueue.

---

### Behaviour: Failed searches removed from Seekr immediately

**Original:** Albums that failed to find a search match were collected into `failed_search` and only acted on at the very end of `grab_most_wanted` — after the entire search phase *and* the full download-monitoring phase had finished. If Soularr was stopped or restarted before that point (a long monitoring phase, a crash, a container restart), the unfindable albums were still in Seekr's wanted list and got fetched and re-searched from scratch on the next run.

**Changed:** Search failures are now accounted for the instant they occur, inside `search_and_queue` (both the sequential and parallel paths), via the new `handle_search_failure`. It increments the album's denylist failure count and removes it from Seekr's wanted list right away — but only once it has reached `max_search_failures` (or whenever `enable_search_denylist` is off), so the retry semantics are unchanged; a single transient failure still won't permanently drop an album. With the denylist on but `remove_wanted_on_failure` off, the failure is still counted and the album is left in the wanted list. The work is guarded by a new `search_failure_lock` so concurrent search workers can't corrupt the denylist JSON or interleave failure-list writes.

The end-of-run handling in `grab_most_wanted` now processes only download failures (`failed_grab`) through `update_denylist_from_results` / `purge_failed_from_wanted`, since search failures have already been handled — avoiding a double increment. `grab_list` successes are still cleared from the denylist as before.

**`failure_list.txt`:** writes are now **append** rather than overwrite. The file is reset once per process run by the new `reset_failure_list()` (called in `main()` before the in-flight grab list is loaded), so it reflects all failures from the whole invocation — in-flight downloads resumed from the previous run plus the new cycle. A run that produces no failures now leaves the file empty rather than retaining the previous run's contents.

---

### Bug: Albums imported truncated when a single track was cancelled/aborted

**Problem:** `handle_cancelled_or_aborted` removed a single `Completed, Cancelled` / `Completed, Aborted` file from tracking and let the album's remaining files finish. The album then satisfied `downloads_all_done`, was imported as a *shorter* album, and removed from the wanted list — permanently truncated. One transfer the peer/slskd killed mid-album silently dropped a track.

**Fix:** Cancelled/aborted files now go through the same recovery path as timeouts/errors (the renamed `handle_failed_file`): the file is retried with back-off, and if it can't be recovered the **whole** album is failed (`delete_album`) so it returns to the wanted list and is re-searched next run. A file is never dropped on its own — an album is only imported when *every* tracked track succeeded. The standalone `handle_cancelled_or_aborted` is removed.

---

### Bug: Albums with vanished slskd transfers carried forever

**Problem:** If an album's transfers disappeared from slskd mid-download — removed manually in the slskd UI, or lost when slskd restarted and dropped its queue — `get_download` raised and `slskd_download_status` returned `False`, so `monitor_downloads` skipped the whole album every poll cycle. The album never classified as downloading, never completed, and was persisted to `grab_list.json` and carried across runs indefinitely (and, with the in-flight fix above, was excluded from re-search too), so it was never re-downloaded.

**Fix:** `slskd_download_status` now distinguishes an HTTP 404 (the transfer genuinely no longer exists) from a transient read failure, flagging missing files with `status_missing` — but a file that already reached `Completed, Succeeded` is preserved (slskd cleaning up a finished transfer is normal, the file is on disk). The monitor's new `handle_status_read_failure` fails an album whose transfers stay missing for `vanished_transfer_polls` consecutive cycles (default 6, ~30s), cancelling any survivors and returning it to the wanted list for re-search. The loop keeps cycling through the grace window so the album fails within the same run. Transient failures (slskd briefly unreachable, a 5xx) only defer the album, so a momentary blip — or a full slskd outage hitting every album at once — never nukes the grab list.

**New config key:** `vanished_transfer_polls`

---

### Bug: In-flight albums re-downloaded, producing duplicates

**Problem:** Deferred (`not_started`) albums were persisted to `grab_list.json`, but `resume_in_progress_downloads` ran `monitor_downloads` (which re-persists deferrals) and then *unconditionally* deleted `grab_list.json` — erasing the just-saved deferrals. The album was still queued inside slskd and still on the Seekr wanted list, and the new search cycle's `filter_list` did not exclude in-flight albums, so it re-searched and re-enqueued them. A second copy of the same album downloaded (often from a different peer/folder), piling duplicate tracks into the album folder.

**Fix:** The separate resume pass is removed. `main()` loads the persisted grab list once as the *in-flight* set and threads it through `run_grab_cycle`. In-flight album IDs are excluded from `filter_list` (so they're never re-searched/re-enqueued), and the in-flight entries are merged back into the grab list (`grab_list.update`) for `monitor_downloads` to drive to completion in the **same** pass as the new downloads. The unconditional `os.remove(grab_list.json)` is gone; the file is the single source of truth for in-flight work and is rewritten as albums complete. When every wanted record is already in flight, the run still monitors them instead of exiting.

---

### Behaviour: Search denylist entries decay over time

**Problem:** Once an album reached `max_search_failures` it was denylisted permanently. `filter_list` excludes denylisted albums from every search, and the only thing that clears a denylist entry is a *successful* grab — which can never happen for an album that is never searched. So a one-time bad patch (no seeders online that week, a transient slskd hiccup counted as a search miss) could blackhole an album forever. The entry recorded a `last_attempt` timestamp but nothing ever read it.

**Changed:** Denylist entries now age out. A new `denylist_decay_hours` setting (default 720 = 30 days, `0` disables) defines how long an album stays denylisted after its most recent failed attempt. `load_search_denylist` prunes expired entries on load via the new `prune_expired_denylist` (mirroring `prune_old_rejections`), so a once-denylisted album becomes eligible for searching again after a quiet period; if it succeeds it's cleared, and if it fails again it simply starts climbing back toward the threshold. Entries with a missing or unparseable `last_attempt` are kept (never guessed stale). The pruned view is written back on the next save, so expired entries leave `search_denylist.json` permanently. With `denylist_decay_hours = 0` the original never-expire behaviour is preserved.

**New config key:** `denylist_decay_hours`

---

### Bug: Download blocklist locked out good peers after a single failure

**Problem:** The per-peer download blocklist blocked an album+peer pair on the **first** failed transfer, for the full `download_block_decay_hours` window (default 30 days), and never cleared the block on a later success. A download failure, though, is frequently transient — the slskd startup race, a peer briefly offline, a momentary network blip. One such failure permanently sidelined an otherwise-good peer, and on a catalog where an album has few seeders the album could become undownloadable until the block aged out weeks later. Over many cron cycles `download_blocklist.json` accumulated blocks until every peer for an album was excluded, so downloads silently stopped — turning `enable_download_blocklist = false` "fixed" it because that routes the same failures through the more forgiving search denylist (which tolerates `max_search_failures` attempts).

**Fix:** Each `(album, peer)` pair now keeps a `failures` counter. A peer is only skipped during candidate selection — and only counts toward the album-level give-up backstop — once it reaches `max_peer_download_failures` failed transfers (new key, default 3), mirroring how `max_search_failures` gates the search denylist. A single transient failure no longer locks a peer out. Legacy `download_blocklist.json` entries that predate the counter are treated as a single failure, so on upgrade they stop blocking under the default threshold (the album gets a fresh chance) while `max_peer_download_failures = 1` reproduces the old block-on-first-failure behaviour. Block recording (during monitoring) is unchanged in *when* it fires; only the threshold at which a recorded failure actually blocks a peer is new. Folder-fetch failures (HTTP 500 / transient browse errors) were already kept out of the persisted blocklist — they only affect per-run candidate selection — and remain so.

**New config key:** `max_peer_download_failures`

---

### Behaviour: Download failures blocked per-peer instead of per-album

**Problem:** A failed *download* (a transfer that timed out, errored, was cancelled/aborted, stalled, vanished from slskd, or was rejected) was handled the same way as a failed *search*: it incremented the album-level search denylist and, with `remove_wanted_on_failure`, dropped the album from the wanted list. But a download failure is almost always a problem with the *peer*, not the album — the album matched fine, one peer just couldn't deliver. Penalising the album meant a single bad peer could denylist or unmonitor an album that other peers had readily available.

**Changed:** Download failures are now tracked per (album, peer) pair in a new `download_blocklist.json`, decoupled from the search denylist:
- On the first failed transfer, that specific peer is blocked for that specific album (block-on-first-failure) and the block is persisted immediately. Only the failing peer is blocked — a peer that delivered its part of a multi-disc album is not.
- During enqueue candidate selection (`try_enqueue` / `try_multi_enqueue`), peers blocked for the album are skipped, so the next run retries the album from a *different* peer.
- The album itself stays wanted: download failures no longer increment the search denylist and no longer remove the album from Seekr. Successful grabs still clear any prior search-failure denylist entry.
- Blocks age out after `download_block_decay_hours` (same decay mechanism as the search denylist), so a peer that had a transient problem becomes eligible for that album again later.
- Gated by `enable_download_blocklist` (default on). With it off, the legacy behaviour is preserved exactly (download failures feed the denylist / wanted removal).

**Album-level give-up backstop:** so a truly undownloadable album isn't retried forever, `max_download_failures` (default 5) removes an album from the wanted list once it has failed downloads from that many *distinct* peers within the decay window (the count comes from the persisted blocklist). Counting distinct peers — not total attempts — means an album with a single repeatedly-failing peer never crosses the threshold and is left to block decay instead. `0` disables the backstop (pure decay). It only applies when `enable_download_blocklist` and `remove_wanted_on_failure` are both on.

The blocklist is loaded once at startup (pruned to the decay window), consulted in-memory during the search/enqueue phase, and rewritten when a new block is recorded during monitoring. Rejections keep their existing global per-user counter (`max_user_rejections`) *and* now also record an album+peer block.

**New config keys:** `enable_download_blocklist`, `download_block_decay_hours`, `max_download_failures`

---

### Bug: One transient directory fetch failure discarded a whole peer's results

**Problem:** `_fetch_directory` made a single peer-directory ("browse") call with no retry. Any non-HTTP error — a read/connection timeout, a reset, slskd briefly overloaded while serving many searches at once — added the *entire peer* to `broken_user`, after which `check_for_match` returned immediately for it and `get_or_fetch_directory` returned `"broken"` for every *other* folder of that peer for the rest of the run. So a single transient blip silently dropped all of a peer's folders, including the one holding the valid match. Under search volume this compounded: more load → more fetch timeouts → more peers sidelined → albums reported "no valid match" even though a manual search found the files.

**Changed:** Transient (non-HTTP) fetch errors are now retried up to `folder_fetch_retries` times (default 2 → up to 3 attempts) with a short capped back-off. When retries are exhausted the failing folder is negative-cached (like the existing HTTP-500 path) and only that folder is skipped; the peer as a whole is sidelined (`broken_user`) only after it has failed `broken_user_threshold` *distinct* folders in the run (default 3, `0` disables sidelining). A successful fetch clears the peer's accumulated failure tally. HTTP 500s keep their existing immediate per-folder skip (peer-side path errors reliably recur and aren't retried).

**New config keys:** `folder_fetch_retries`, `broken_user_threshold`

---

### Performance: Parallel directory gathering within an album

**Problem:** Even with `search_workers > 1`, concurrency was only ever per-*album*. Within a single album, `try_enqueue` / `try_multi_enqueue` checked candidate peers strictly one at a time, and each check made a blocking slskd directory ("browse") call. A single slow peer therefore stalled matching for the entire album, and on a large result set the serial fetches dominated wall-clock time.

**Changed:** The per-peer candidate gathering in both enqueue paths now runs through a shared `_collect_candidates` helper that fans the per-peer `check_for_match` calls out across a bounded pool (`folder_fetch_workers`, default 4). The cheap eligibility filters (ignored / download-blocked / wrong filetype) still run first so only worth-checking peers reach the pool, and the candidates are load-sorted afterwards exactly as before, so selection is unchanged. The existing folder-cache coalescing and locks already made concurrent `get_or_fetch_directory` calls safe.

To stop nested concurrency (`search_workers` × `folder_fetch_workers`) from bursting browse calls and overloading slskd — the very condition that was causing fetch timeouts — a process-wide semaphore (`max_concurrent_fetches`, default 8) caps the total number of simultaneous directory fetches. It is held only around the network call, never during the retry back-off.

**New config keys:** `folder_fetch_workers`, `max_concurrent_fetches`

---

### Refactor: `main()` split into focused functions

The original `main()` was a single monolithic 150+ line function. It is now an ~40 line orchestrator that delegates to: `parse_args`, `setup_file_paths`, `load_and_validate_config`, `load_settings`, `setup_logging`, `initialize_runtime_state`, `initialize_api_clients`, `collect_wanted_records`, `run_grab_cycle`, `report_final_results` (and loads the in-flight grab list directly).

---

### Refactor: `process_completed_album` split into stages

Split into `move_files_to_import_folder` (with rollback on failure), `cleanup_source_dirs`, `write_audio_tags`, and `trigger_lidarr_import` (with timeout and network error handling).

---

### Refactor: `grab_most_wanted` bookkeeping extracted

`log_grab_summary`, `deduplicate_failed_grab`, `log_failures`, `update_denylist_from_results`, `write_failure_list`, `unmonitor_all_failed_in_lidarr`.

---

### Refactor: `monitor_downloads` problem handlers extracted

The inline `match` cases extracted as named inner functions with docstrings: `handle_cancelled_or_aborted(file, problems)`, `handle_timed_out_or_errored(file, problems)`, `handle_rejected(file, problems)`.

---

### Refactor: Section headers added throughout

The file is divided into labelled sections: Matching & Filtering, Release Selection, SLSKD Interactions, Search & Enqueue, Import & Post-Download Processing, Download Monitoring, Lidarr Queue & Records, Persistence, Utilities, Startup, Entry Point.

---

### Performance: Folder cache memory footprint bounded

**Problem:** `folder_cache` stored complete SLSKD directory listings — every field of every file a peer shares — held in memory for the whole run and persisted to `folder_cache.json`. On instances processing many albums per run the file grew to hundreds of MB, which expanded to well over 1 GB of resident memory when loaded, and `json.load`/`json.dump` of the whole structure spiked the peak even higher.

**Changed:**
- Directory listings are slimmed before caching (`slim_directory`): only the fields the matching/enqueue pipeline reads are kept (`filename`, `size`, `bitRate`, `sampleRate`, `bitDepth`).
- The cache is capped at `folder_cache_max_folders` total folder entries (default 5000, 0 = unlimited), evicting oldest-first by `cached_at`, enforced on both load and save.
- `trim_memory()` (glibc `malloc_trim`, no-op elsewhere) returns freed heap to the OS after the cache load, after the search phase, and periodically during the download-monitoring loop, so RSS no longer sits at the search-phase high-water mark for hours.
- The Docker image sets `MALLOC_ARENA_MAX=2` to limit per-thread glibc arena growth.

---

### Refactor: `soularr.py` split into a package

**Problem:** the program had grown to a single ~2,900-line `soularr.py`, which was hard to navigate, review, and extend.

**Changed:** `soularr.py` is now the `soularr/` package, with each former section in its own module — `slskd_client`, `utils`, `matching`, `slskd_ops`, `search`, `importer`, `monitor`, `failures`, `seekr`, `persistence`, `config_loader`, and `cli` — plus `__init__.py` (the shared namespace holding all configuration/runtime-state globals and the `slskd` proxy, re-exporting every submodule) and `__main__.py` (the `python -m soularr` entry point).

The split is purely organisational — no behaviour, config key, or CLI flag changed. All shared state and cross-module calls resolve through the single `soularr` namespace (`soularr.<name>`), so the existing test suite (324 tests) passes unchanged.

- **Docker:** `Dockerfile` now copies the `soularr/` package and `run.sh` launches the program with `python -u -m soularr` instead of `python -u /app/soularr.py`. No base-image or dependency changes. Rebuild the image to pick up the package layout.

---

### Behaviour: Completed albums moved to a processed directory

**Problem:** After an album was downloaded, validated, and tagged, its folder was left in `slskd_download_dir` alongside raw/in-flight downloads. There was no clear signal of which albums had been fully processed and passed every check, and a downstream importer watching the download dir could see partial/raw folders.

**Changed:** New optional `processed_dir` config key (`[Slskd]`). When set, the final import step relocates the complete, tagged album folder out of `slskd_download_dir` into `processed_dir` (flat: `processed_dir/Artist - Title (Year) [Type]`). The album is still built, validated (rollback + completeness), and tagged in the download dir exactly as before, then moved as a whole — so a watcher of `processed_dir` only ever sees complete albums (a same-volume move is atomic; a different volume falls back to copy+delete). The move is best-effort: a relocation failure logs and leaves the album in the download dir rather than failing an already-complete album, and a stale prior copy at the destination is replaced (no nesting). When `processed_dir` is unset, behaviour is identical to before.

Implemented as `move_album_to_processed` in `importer.py`, called at the end of `process_completed_album`.

- **Docker:** add a volume for the processed dir (e.g. `- /path/to/processed:/processed`) whose container path matches `processed_dir`; it may be a different volume than `/downloads`. See `docker-compose.yml`.

---

## Config Reference

Complete `config.ini` with all changes annotated.

```ini
[Lidarr]
api_key = your_lidarr_api_key
host_url = http://localhost:8686
download_dir = /path/to/lidarr/downloads
# REMOVED: disable_sync — was read from config but never acted on

[Slskd]
api_key = your_slskd_api_key
host_url = http://localhost:5030
download_dir = /path/to/slskd/downloads
url_base = /
delete_searches = true

# NEW: Optional. After an album is fully downloaded, validated, and tagged, move
# its finished folder out of download_dir into this directory, so it's clear
# which albums have been completely processed and a downstream importer only ever
# sees complete albums. Unset/empty = keep finished albums in download_dir
# (original behaviour). Created automatically; may be a different volume (the move
# falls back to copy+delete). Under Docker, add a matching volume mount.
# processed_dir = /processed

# REMOVED: stalled_timeout — replaced by speed-based stall detection
# REMOVED: remote_queue_timeout — queued-but-not-started albums are now
#          deferred to the next run instead of being timed out and cancelled

# NEW: Minimum averageSpeed (bytes/sec) a file must maintain while InProgress
# to not be considered stalled. Default is 100 bytes/sec.
stalled_speed_threshold = 100

# NEW: Consecutive 5-second poll cycles where all InProgress files must be
# below stalled_speed_threshold before the album is declared stalled and
# cancelled. Default of 12 = approximately 60 seconds with no progress.
stalled_speed_polls = 12

# NEW: How long (hours) to keep peer directory listings in the folder cache
# before expiring them on the next startup. Default is 24 hours.
folder_cache_ttl_hours = 24

# NEW: Total folder entries kept in the folder cache across all users,
# evicting oldest first. Bounds the cache's memory and on-disk size.
# 0 = unlimited. Default 5000.
folder_cache_max_folders = 5000

# NEW: Extra attempts on a transient (non-HTTP, e.g. timeout/connection) peer
# directory fetch error before giving up on a folder. 0 = single attempt.
# Default 2 (up to 3 attempts).
folder_fetch_retries = 2

# NEW: Distinct folders a peer must fail (after retries) in one run before the
# whole peer is sidelined for the rest of that run. Below this, only the failing
# folder is skipped, so one transient timeout no longer discards a peer that may
# hold the valid match. 0 = never sideline (always skip just the folder).
# Default 3.
broken_user_threshold = 3

# NEW: Peers checked concurrently when gathering directory listings for one
# album (each is a blocking slskd browse call), so a slow peer no longer stalls
# the whole album. 1 = sequential (original behaviour). Default 4.
folder_fetch_workers = 4

# NEW: Global ceiling on simultaneous slskd directory fetches across all album
# workers, so search_workers x folder_fetch_workers can't burst browse calls and
# overload slskd. Default 8.
max_concurrent_fetches = 8

[Search Settings]
search_type = first_page
# Options: first_page | incrementing_page | all
search_source = missing
# Options: missing | cutoff_unmet | all
number_of_albums_to_grab = 10
minimum_filename_match_ratio = 0.50
album_prepend_artist = false
search_timeout = 5000
maximum_peer_queue = 50
minimum_peer_upload_speed = 0
ignored_users =
search_blacklist =
title_blacklist =
remove_wanted_on_failure = true
enable_search_denylist = false
max_search_failures = 3

# NEW: Hours a denylisted album stays denylisted before it ages out and is
# retried, measured from its last failed attempt. 0 = never expire (original
# behaviour). Default 720 (30 days). Only applies when enable_search_denylist
# = true.
denylist_decay_hours = 720

# NEW: Handle download (transfer) failures per-peer rather than per-album. A
# failed transfer temporarily blocks just that album+peer pair (written to
# download_blocklist.json) instead of counting toward the search denylist or
# dropping the album from the wanted list, so the album is retried from another
# peer next run. Default true; false restores the legacy album-level behaviour.
enable_download_blocklist = true

# NEW: Hours an album+peer download block lasts before it ages out and that peer
# becomes eligible for that album again. 0 = never expire. Default 720 (30 days).
download_block_decay_hours = 720

# NEW: Failed transfers of an album from a single peer tolerated before that
# album+peer pair is blocked (and the peer skipped for that album until the block
# ages out). Mirrors max_search_failures, so a single transient failure no longer
# locks out a good peer. 1 = block on first failure. Per-peer — distinct from
# max_download_failures below, which counts distinct blocked peers per album.
# Default 3.
max_peer_download_failures = 3

# NEW: Album-level give-up backstop for the download blocklist. Once an album has
# failed downloads from at least this many distinct blocked peers (within the decay
# window), it is removed from the wanted list instead of being retried forever.
# 0 = no give-up (rely on decay only). Only applies when enable_download_blocklist
# and remove_wanted_on_failure are both on.
max_download_failures = 5

# NEW: Maximum rejected downloads from one user before they are permanently
# added to ignored_users and written to rejected_users.txt. Every rejection
# counts immediately — there is no per-album retry buffer.
max_user_rejections = 3

# NEW: Number of albums to process in parallel (search + match + enqueue).
# 1 = original sequential behaviour. Modest values (3-5) speed up large wanted
# lists; very high values may hurt Soulseek search quality or hit rate limits.
search_workers = 1

allowed_filetypes = flac,mp3
# Supports quality attributes: e.g. flac, mp3, mp3 320, flac 24/96
# FIXED: whitespace is now stripped on load, so "flac, mp3" works correctly.

[Download Settings]
# When true, files not matching the allowed audio type (or extension whitelist)
# are stripped before enqueueing. SLSKD queues at directory level, so Soularr
# also cancels any extra files SLSKD queues that were not requested.
download_filtering = false
use_extension_whitelist = false

# CHANGED: default no longer includes 'nfo'. The original default whitelisted
# nfo, which is typically an unwanted file type.
# Only applies when use_extension_whitelist = true.
extensions_whitelist = txt,jpg

[Release Settings]
use_most_common_tracknum = true
allow_multi_disc = true
accepted_countries = Europe,Japan,United Kingdom,United States,[Worldwide],Australia,Canada
accepted_formats = CD,Digital Media,Vinyl
skip_region_check = false

[Logging]
# Optional. If omitted, INFO level with default timestamp format is used.
# FIXED: unrecognised keys in this section no longer crash the script.
level = INFO
format = [%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s
datefmt = %Y-%m-%dT%H:%M:%S%z
# filename = /path/to/soularr.log
# filemode = a
```

---

## Runtime Files

All written to `--var-dir` (default: working directory, or `/data` in Docker).

| File | Purpose | Since |
|---|---|---|
| `grab_list.json` | In-progress downloads. Persisted each poll cycle and resumed on restart. | Base version |
| `folder_cache.json` | Cached peer directory listings. Entries expire after `folder_cache_ttl_hours`. | Base version |
| `rejected_users.txt` | Users auto-blocked after exceeding `max_user_rejections`. Loaded on startup and merged with config `ignored_users`. | Base version |
| `search_denylist.json` | Albums exceeding `max_search_failures`. Consulted when `enable_search_denylist = true`. Entries age out after `denylist_decay_hours`. | Original |
| `download_blocklist.json` | Per-(album, peer) failed-transfer counters. Written when `enable_download_blocklist = true`; a peer is skipped for that album once it reaches `max_peer_download_failures` failures, until the block ages out after `download_block_decay_hours`. | New |
| `failure_list.txt` | Albums that failed in the most recent run. Written when `remove_wanted_on_failure = true`. Now actually written (was only counted in the original). | Original (fixed) |
| `.current_page.txt` | Page counter for `search_type = incrementing_page`. | Original |
| `.soularr.lock` | Prevents concurrent runs. Not used in Docker. | Original |
