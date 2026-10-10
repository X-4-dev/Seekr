
# Soularr — Full Changelog

This document covers every difference between the [original Soularr script](https://github.com/mrusse/soularr) and the current version. Changes are split into two groups: those that were already present in the base version before further work began, and those introduced during the subsequent improvement session. See [README.md](README.md) for the current config reference and runtime file list.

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

**Problem:** The `remove_completed_downloads()` call sits after the windowed driver's poll loop. Once daemon mode became the default and continuous mode was enabled, that loop only breaks on shutdown — so completed transfers were only cleared from slskd when the daemon stopped, never during normal operation.

**Fix:** Added `_drain_completed_downloads`, a continuous-mode sweep that runs each poll and clears finished transfers from slskd as imports complete. It only calls slskd when more imports have finished than were cleared last sweep (idle polls don't hit the API), and keeps its count on failure so the next poll retries.

---

### Bug: Continuous-mode cleanup removed in-progress albums' finished tracks

**Problem:** The previous fix (`_drain_completed_downloads`) and the end-of-loop cleanup both called slskd's global `remove_completed_downloads()`, which deletes every `Completed, Succeeded` transfer. An album still downloading some of its tracks often already has others finished; a sweep triggered by an unrelated album's import would wipe those finished tracks. If a track was cleared before soularr polled its success, the next poll saw an HTTP 404, marked it `status_missing`, and eventually failed the still-in-progress album.

**Fix:** Replaced the global sweep with `_remove_album_downloads`, which removes only the just-imported album's own transfers (by id, via `cancel_download(..., remove=True)`), called from the import thread as each album finishes. `_drain_completed_downloads` was removed; the end-of-loop `remove_completed_downloads()` now runs only at a fully-drained exit so a shutdown that leaves in-flight albums in slskd can't wipe their succeeded partial files.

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

**Problem:** If filtering removed all files, `slskd_do_enqueue` returned `[]`. The caller checked `if downloads is not None`, which `[]` passes. An album with no files was added to the grab list, immediately marked complete, and an empty folder was imported.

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

**Changed:** Stall detection measures per-file transfer speed as the delta in `bytesTransferred` between poll cycles — not SLSKD's `averageSpeed`, which is a lifetime average and stays high after a download freezes. An album is only cancelled when all `InProgress` files have transferred below `stalled_speed_threshold` bytes/sec for `stalled_speed_polls` consecutive poll cycles (~60 seconds by default). A slow but progressing download is left alone. The stall counter persists in `grab_list.json` across restarts.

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

**Original:** `search_and_queue` processed wanted albums strictly one at a time — search, wait, match, enqueue, then move to the next. Each album's search is almost entirely I/O waiting, so large wanted lists spent most of their wall-clock time idle.

**Changed:** Album processing can run across a pool of worker threads controlled by `search_workers` (default `1` = original sequential behaviour). With `search_workers > 1`, a `ThreadPoolExecutor` runs the full search → match → enqueue pipeline per album concurrently, so downloads start as soon as an album matches rather than after every search finishes.

Supporting thread-safety work: per-thread SLSKD client (`_SlskdClientProxy` backed by `threading.local()`); locks around shared state (`folder_cache_lock`, `enqueue_lock`, `search_failure_lock`); load-balancing reservation pattern (a candidate user's `user_load` is incremented while holding `enqueue_lock` before enqueue is attempted).

**New config key:** `search_workers`

---

### Bug: Parallel searches not waiting for SLSKD completion

**Original (under the new parallel path):** A search is now considered complete only when its state contains `Completed`. `Queued`, `Requested`, and `InProgress` all mean "keep polling." The per-search timeout is only counted down once the search is actually `InProgress`; while it sits `Queued` the deadline is deferred, with a separate hard-deadline as a last-resort guard against a permanently stuck search.

---

### Bug: Enqueued downloads not surfacing under concurrency

**Original:** After enqueueing, `slskd_do_enqueue` waited a single fixed `time.sleep(5)` then read `get_downloads`. Under parallel load SLSKD is slower to surface newly enqueued transfers, so the read often happened before the files appeared.

**Changed:** The fixed sleep is replaced with a polling loop that re-checks `get_downloads` every couple of seconds (up to a deadline) until the enqueued files appear, tolerating transient read failures.

---

### Behaviour: Failed searches removed from Seekr immediately

**Original:** Albums that failed to find a search match were collected and only acted on at the very end of `grab_most_wanted` — after the full download-monitoring phase had finished. If Soularr was stopped before that point, the unfindable albums remained in Seekr's wanted list and were re-searched from scratch on the next run.

**Changed:** Search failures are accounted for the instant they occur inside `search_and_queue`, via `handle_search_failure`. It increments the album's denylist failure count and removes it from Seekr's wanted list right away — but only once it has reached `max_search_failures` (or whenever `enable_search_denylist` is off), so retry semantics are unchanged. Guarded by `search_failure_lock` so concurrent workers can't corrupt the denylist JSON or interleave failure-list writes.

`failure_list.txt` writes are now **append** rather than overwrite. The file is reset once per process run by `reset_failure_list()` (called in `main()` before the in-flight grab list is loaded), so it reflects all failures from the whole invocation. A run that produces no failures leaves the file empty rather than retaining the previous run's contents.

---

### Bug: Albums imported truncated when a single track was cancelled/aborted

**Problem:** `handle_cancelled_or_aborted` removed a single `Completed, Cancelled` / `Completed, Aborted` file from tracking and let the album's remaining files finish. The album then satisfied `downloads_all_done`, was imported as a shorter album, and removed from the wanted list — permanently truncated.

**Fix:** Cancelled/aborted files now go through the same recovery path as timeouts/errors (`handle_failed_file`): the file is retried with back-off, and if it can't be recovered the whole album is failed so it returns to the wanted list and is re-searched next run. A file is never dropped on its own — an album is only imported when every tracked track succeeded.

---

### Bug: Albums with vanished slskd transfers carried forever

**Problem:** If an album's transfers disappeared from slskd mid-download — removed manually in the slskd UI, or lost when slskd restarted — `monitor_downloads` skipped the album every poll cycle. It never classified as downloading, never completed, and was persisted to `grab_list.json` indefinitely, excluded from re-search.

**Fix:** `slskd_download_status` now distinguishes an HTTP 404 (transfer genuinely gone) from a transient read failure, flagging missing files with `status_missing` — but a file that already reached `Completed, Succeeded` is preserved. The monitor's `handle_status_read_failure` fails an album whose transfers stay missing for `vanished_transfer_polls` consecutive cycles (default 6, ~30s), returning it to the wanted list for re-search. Transient failures (slskd briefly unreachable) only defer the album.

**New config key:** `vanished_transfer_polls`

---

### Bug: In-flight albums re-downloaded, producing duplicates

**Problem:** Deferred (`not_started`) albums were persisted to `grab_list.json`, but `resume_in_progress_downloads` ran `monitor_downloads` then unconditionally deleted `grab_list.json` — erasing the just-saved deferrals. The album was still queued inside slskd and still on the Seekr wanted list; the new search cycle's `filter_list` did not exclude in-flight albums, so it re-searched and re-enqueued them, downloading a second copy.

**Fix:** The separate resume pass is removed. `main()` loads the persisted grab list once as the in-flight set and threads it through `run_grab_cycle`. In-flight album IDs are excluded from `filter_list` (never re-searched/re-enqueued), and the in-flight entries are merged back into the grab list for `monitor_downloads` to drive to completion in the same pass as the new downloads.

---

### Behaviour: Search denylist entries decay over time

**Problem:** Once an album reached `max_search_failures` it was denylisted permanently. The only thing that clears a denylist entry is a successful grab — which can never happen for an album that is never searched. A one-time bad patch could blackhole an album forever. The entry recorded a `last_attempt` timestamp but nothing ever read it.

**Changed:** Denylist entries now age out. `denylist_decay_hours` (default 720 = 30 days, `0` disables) defines how long an album stays denylisted after its most recent failed attempt. A once-denylisted album becomes eligible for searching again after a quiet period; if it succeeds it's cleared, and if it fails again it starts climbing back toward the threshold.

**New config key:** `denylist_decay_hours`

---

### Bug: Download blocklist locked out good peers after a single failure

**Problem:** The per-peer download blocklist blocked an album+peer pair on the first failed transfer, for the full `download_block_decay_hours` window, and never cleared the block on a later success. A download failure is frequently transient (the slskd startup race, a peer briefly offline), so one such failure permanently sidelined an otherwise-good peer. Over many cron cycles `download_blocklist.json` accumulated blocks until every peer for an album was excluded, so downloads silently stopped.

**Fix:** Each `(album, peer)` pair now keeps a `failures` counter. A peer is only skipped during candidate selection once it reaches `max_peer_download_failures` failed transfers (new key, default 3), mirroring how `max_search_failures` gates the search denylist. A single transient failure no longer locks a peer out.

**New config key:** `max_peer_download_failures`

---

### Behaviour: Download failures blocked per-peer instead of per-album

**Problem:** A failed download (timed out, errored, cancelled/aborted, stalled, vanished, or rejected) was handled the same way as a failed search: it incremented the album-level search denylist and, with `remove_wanted_on_failure`, dropped the album from the wanted list. A download failure is almost always a problem with the peer, not the album — penalising the album meant a single bad peer could denylist or unmonitor an album that other peers had readily available.

**Changed:** Download failures are now tracked per (album, peer) pair in `download_blocklist.json`, decoupled from the search denylist. On failure, the specific peer is blocked for that album; the album stays wanted and is retried from a different peer next run. Blocks age out after `download_block_decay_hours`. Gated by `enable_download_blocklist` (default on); with it off, the legacy behaviour is preserved exactly.

**Album-level give-up backstop:** `max_download_failures` (default 5) removes an album from the wanted list once it has failed downloads from that many distinct peers within the decay window. Counting distinct peers means an album with a single repeatedly-failing peer never crosses the threshold and is left to block decay instead. `0` disables the backstop.

**New config keys:** `enable_download_blocklist`, `download_block_decay_hours`, `max_download_failures`

---

### Bug: One transient directory fetch failure discarded a whole peer's results

**Problem:** `_fetch_directory` made a single peer-directory call with no retry. Any non-HTTP error added the entire peer to `broken_user`, after which `check_for_match` returned immediately for it and `get_or_fetch_directory` returned `"broken"` for every other folder of that peer for the rest of the run. Under search volume this compounded: more load → more fetch timeouts → more peers sidelined → albums reported "no valid match" even though a manual search found the files.

**Changed:** Transient (non-HTTP) fetch errors are retried up to `folder_fetch_retries` times (default 2, up to 3 attempts) with a short capped back-off. When retries are exhausted only that folder is skipped; the peer is sidelined only after failing `broken_user_threshold` distinct folders in the run (default 3, `0` disables sidelining). A successful fetch clears the peer's accumulated failure tally.

**New config keys:** `folder_fetch_retries`, `broken_user_threshold`

---

### Performance: Parallel directory gathering within an album

**Problem:** Even with `search_workers > 1`, concurrency was only ever per-album. Within a single album, `try_enqueue` / `try_multi_enqueue` checked candidate peers strictly one at a time, and each check made a blocking slskd directory browse call. A single slow peer stalled matching for the entire album.

**Changed:** Per-peer candidate gathering in both enqueue paths now fans out via a shared `_collect_candidates` helper across a bounded pool (`folder_fetch_workers`, default 4). A process-wide semaphore (`max_concurrent_fetches`, default 8) caps the total number of simultaneous directory fetches across all album workers. The semaphore is held only around the network call, never during the retry back-off.

**New config keys:** `folder_fetch_workers`, `max_concurrent_fetches`

---

### Performance: Download monitoring polls slskd once per cycle, not once per file

**Problem:** Every 5s monitor poll called `GET /transfers/downloads/{username}/{id}` for every tracked file. With a populated window this is enormous sustained traffic — the production ceiling (50 admitted albums × ~10 files) is ~100 HTTP requests/second around the clock, even when nothing is transferring (albums sitting "Queued, Remotely" at slow peers are still polled per-file every cycle). Measured at ~1.7 ms client CPU per call, that alone is ~17% of a core on fast hardware — several times that on a small server — plus roughly double inside slskd serving the requests. This was the dominant, stable "idle" CPU consumer in both containers.

**Changed:** `_poll_cycle` now makes ONE `get_all_downloads` bulk read per cycle (skipped entirely when nothing needs polling), indexes it by `(username, file id)` (`fetch_downloads_index` / `index_all_downloads`, shared with the resume reconcile), and `slskd_download_status` resolves each file from that snapshot. A file absent from the snapshot — rare: a vanished transfer, or one admitted concurrently with the read — falls back to the legacy per-file GET, so the 404-vs-transient classification and the finished-file exception are byte-for-byte unchanged. If the bulk read itself fails, every album is deferred as a transient unknown for that cycle (`mark_statuses_unreadable`) without falling back to hammering per-file requests against an slskd that is already struggling. Net: a full 50-album window costs 1 request per 5s instead of ~500.

---

### Performance: Idle daemon no longer rewrites the folder cache every wake

**Problem:** The periodic folder-cache maintenance (continuous-mode refresher wake / discrete-loop `cache_flush_interval`, default every 15 minutes) always serialized the entire cache to `folder_cache.json` — a per-entry dict copy plus an `indent=2` `json.dump` with fsync. At a large `folder_cache_max_folders` (e.g. 125k folders ≈ 287 MB of JSON) that measured ~32 CPU-seconds per wake, burned even when the daemon was completely idle and the file identical — ~3.6% of a core sustained, as repeating 100%-core bursts.

**Changed:**
- The flush is skipped when the cache is unchanged: a new `folder_cache_dirty` mark is set when `_fetch_directory` caches a listing (and re-set when a save fails, so it retries), and the prune/cap pass reports whether it removed anything. An idle wake now costs ~0.06s. The end-of-process save in `cli.main` remains unconditional.
- When a save does happen it is cheaper: entries already carrying `cached_at` (all of them, since Phase 4.5) are referenced instead of copied, and the JSON is written compact — the 287 MB example drops to 176 MB, cutting dump CPU, disk I/O, and the startup load/parse time. `save_folder_cache` now returns success for the dirty-retry logic.

---

### Bug: Failed albums black-holed for the daemon's life in continuous mode

**Problem:** The per-run failure semantics — "the album stays wanted and is retried from another peer next run", with the give-up purges running at each cycle's tail — never got translated to the continuous daemon stream. The stream's tail only runs at shutdown, and the backlog refresher excluded every id recorded in `no_match_ids`/`failed_grab` from re-admission for the life of the stream. So once an album failed a download (or a no-match's instant Seekr DELETE blipped), it sat in Seekr's wanted list indefinitely: never re-searched, never counted toward `max_download_failures`, and never removed — until the daemon restarted. Visible as wanted albums Soularr neither searched, downloaded, nor removed.

**Fix:** Each backlog refresh now starts with `_resolve_stale_failures`, the continuous-mode stand-in for the discrete tail. For every album recorded as failed this stream that is still in the wanted list: transfer failures that have crossed the album-level give-up backstop are removed from Seekr right then (`purge_exhausted_download_albums`; legacy `purge_failed_from_wanted` with the blocklist off, including the blocklist-off denylist accounting), and everything else has its failure record cleared so the refresher's merge re-queues it — the stream's equivalent of "retried next run", at most one `wanted_refresh_interval` later. An album whose DELETE fails stays excluded (never pointlessly re-downloaded) and the DELETE is retried on the next refresh. The purge helpers now return the albums they actually deleted to support this.

**Also:** `delete_from_wanted` retries transient failures (connection/timeout/5xx) up to 3 attempts with a short backoff — a missed DELETE leaves the album wanted, and on the import-success path that meant a possible duplicate re-download. A 4xx (bad key, unknown album) is definitive and is not retried.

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

**Problem:** `folder_cache` stored complete SLSKD directory listings — every field of every file a peer shares — held in memory for the whole run and persisted to `folder_cache.json`. On instances processing many albums per run the file grew to hundreds of MB, which expanded to well over 1 GB of resident memory when loaded.

**Changed:**
- Directory listings are slimmed before caching (`slim_directory`): only the fields the matching/enqueue pipeline reads are kept (`filename`, `size`, `bitRate`, `sampleRate`, `bitDepth`).
- The cache is capped at `folder_cache_max_folders` total folder entries (default 5000, 0 = unlimited), evicting oldest-first by `cached_at`, enforced on both load and save.
- `trim_memory()` (glibc `malloc_trim`, no-op elsewhere) returns freed heap to the OS after the cache load, after the search phase, and periodically during the download-monitoring loop.
- The Docker image sets `MALLOC_ARENA_MAX=2` to limit per-thread glibc arena growth.

---

### Refactor: `soularr.py` split into a package

**Problem:** The program had grown to a single ~2,900-line `soularr.py`.

**Changed:** `soularr.py` is now the `soularr/` package, with each former section in its own module — `slskd_client`, `utils`, `matching`, `slskd_ops`, `search`, `importer`, `monitor`, `failures`, `seekr`, `persistence`, `config_loader`, and `cli` — plus `__init__.py` (the shared namespace) and `__main__.py` (the `python -m soularr` entry point). The split is purely organisational — no behaviour, config key, or CLI flag changed.

- **Docker:** `Dockerfile` copies the `soularr/` package and `run.sh` launches the program with `python -u -m soularr`. Rebuild the image to pick up the package layout.

---

### Behaviour: Completed albums moved to a processed directory

**Problem:** After download, validation, and tagging, the album folder was left in `slskd_download_dir` alongside raw/in-flight downloads. There was no clear signal of which albums had been fully processed.

**Changed:** New optional `processed_dir` config key (`[Slskd]`). When set, the final import step relocates the complete, tagged album folder out of `slskd_download_dir` into `processed_dir`. A same-volume move is atomic; a different volume falls back to copy+delete. The move is best-effort: failure logs and leaves the album in the download dir rather than failing an already-complete album. When `processed_dir` is unset, behaviour is identical to before.

- **Docker:** add a volume for the processed dir (e.g. `- /path/to/processed:/processed`) whose container path matches `processed_dir`.

---

### Fix: Manual review pass (2026-07-19) — pause on the batch path, user_load release, denylist success-clearing

**Problem:** Three defects found in a manual code review of the daemon-era code paths:

1. **Pause ignored by the batch path.** The `pause` control suspends admission per poll in the *windowed* driver, but a daemon running the batch path (windowing off) fetched the wanted list and enqueued every album regardless — pause only changed the reported status.
2. **`user_load` leak in a long-lived batch daemon.** Only `enqueue_plan` (windowed) recorded `reserved_users` on the grab entry; `find_download` (batch) did not, so the load reservations `try_enqueue`/`try_multi_enqueue` took were never released. In a long-lived discrete-batch daemon, `user_load` grew monotonically and permanently skewed least-loaded peer selection.
3. **Successful imports stopped clearing the search denylist.** Since import threads remove their album from `grab_list` the moment the import finishes (Phase 4.8), the end-of-cycle `update_denylist_from_results(…, grab_list)` no longer sees successes — an album with an accumulated failure tally kept it after a successful download, penalising it if ever re-wanted.

**Changed:**

1. A paused discrete daemon cycle no longer fetches the wanted list (`wanted = []`); in-flight downloads are still reconciled and monitored to completion, mirroring the windowed pause semantics.
2. `try_enqueue`/`try_multi_enqueue` report their reservations via `match_info["reserved_users"]` (one entry per disk on the multi path) and `find_download` stores them on the grab entry, so `_release_album_load` now releases batch-path reservations exactly like windowed ones.
3. New `clear_search_denylist_entry(album_id)` (thread-safe, no-op when the denylist is off) is called from all three import success tails — music_tag import, beets import, and beets needs-review — so the failure tally is cleared the moment the download provably succeeded.

- **Docker:** rebuild the soularr image to pick these up.

---

### Fix: Peer rejections counted per file instead of per album (2026-07-19)

**Problem:** `handle_rejected` counted one rejection per rejected *file*. A peer with a full upload queue typically rejects several of an album's tracks at once, so a single album could contribute several rejections — often within one 5-second poll cycle. Because that tally feeds a **permanent** auto-block (`ignored_users`, persisted to `rejected_users.txt`, which has no decay), one album's refusal could ban an otherwise-good peer forever.

Observed in the test-environment log: peer `amofra` refused a single album (Miles Davis — *The New Sounds*) and was charged five rejections across a few retry attempts — two of them **in the same second** (tracks 02 and 03, counted as rejections 4/5 and 5/5) — tripping `max_user_rejections` and permanently blacklisting it.

The deferral marker (`rejection_noted`) was set on the individual file and only on the deferral path, so it deduplicated repeat polls of *the same file* but never the album's *other* rejected files.

**Changed:** The marker moved to the album entry as `noted_rejections` (list of usernames), so a given peer's refusal of a given album is counted at most once no matter how many of its files that peer rejects, or across how many poll cycles. Distinct peers on a multi-disk album are still counted separately, and repeat offences on *different* albums still accumulate as before. The album-level list is persisted in `grab_list.json`, so the dedup survives a restart; a grab list written by an older version is migrated by seeding the list from any per-file `rejection_noted` flags, so an album in flight across the upgrade is not re-counted.

**Operator note:** peers already wrongly banned by the old counting are still listed in `rejected_users.txt`. The ban-decay change below releases them automatically (their bans are stamped at the upgrade and expire after `rejection_ban_decay_hours`); delete a line by hand to release one sooner.

- **Docker:** rebuild the soularr image to pick this up.

---

### Behaviour: Automatic peer bans now decay (2026-07-19)

**Problem:** Crossing `max_user_rejections` added a peer to `ignored_users` and wrote it to `rejected_users.txt`, which was reloaded at every startup with **no decay** — the ban was permanent. The rejection *tally* decayed (`rejection_decay_hours`), but the ban it produced never did, so the mechanism was a one-way ratchet: every bad spell a peer had (a full upload queue, a period offline) permanently shrank the pool of peers Soularr could ever download from. Unlike the per-album+peer download blocklist, this ban is global — the peer is skipped for *every* album.

**Changed:** Bans carry their start time and expire after a new `[Search Settings] rejection_ban_decay_hours` (default 720 = 30 days; 0 keeps the old permanent behaviour).

- `rejected_users.txt` gains a timestamp column: one `username<TAB>banned_at` line per ban. It stays plain text and hand-editable — deleting a line still releases a peer immediately.
- Legacy bare-username lines (bans written before this change, whose start time is unknowable) are stamped with the current time and the file is rewritten once, so **existing permanent bans begin decaying from the upgrade** instead of lasting forever. The migration is logged with the affected usernames.
- `refresh_ignored_users()` runs on the daemon's periodic maintenance tick (both the discrete loop and the continuous-mode refresher), so a long-lived daemon releases expired bans without a restart — `ignored_users` is otherwise only built at startup. Peers listed in config.ini's `ignored_users` are deliberate manual blocks and never decay.

`rejection_decay_hours` and `rejection_ban_decay_hours` are complementary: the first bounds how long a single rejection counts toward the threshold, the second how long the resulting ban lasts. With the defaults (7-day tally window, 30-day ban) a released peer restarts with a clean tally.

- **Docker:** rebuild the soularr image to pick this up.

---

### Fix: slskd write-conflict renames poisoned the download folder (2026-07-20)

**Problem:** slskd (C#) never overwrites — when the destination path already exists it writes `<stem>_<DateTime.Ticks><ext>` instead. Soularr addresses downloads by their exact remote basename, so a renamed file was invisible to it: the album failed with "Source file missing", returned to the wanted list, was re-downloaded into the same folder and collided again. Each pass left another orphan behind, and once orphans reach a staging folder beets parks the whole album in needs-review (`unmatched_tracks` is weighted 99.0 against a 0.18 threshold, so **one** surplus file is enough). 401 stray files accumulated in the test environment alone.

Several paths fed the loop, each fixed here:

1. **The rename was never adopted.** `find_renamed_source()` now locates the single unambiguous ticks-renamed candidate at the expected size and stages it under the *expected* name, so beets sees a clean tracklist. Deliberately conservative: zero candidates, more than one, or a size mismatch all fall through to the existing rollback rather than staging a file that cannot be positively identified.
2. **Failure cleanup left the orphans behind.** `cancel_and_delete` deleted only the exact tracked filename. `find_renamed_orphans()` now collects every variant of a tracked stem so an abandoned grab leaves the folder clean. Scoped to the tracked stem — never a glob — because two remote folders sharing a basename map to one local directory.
3. **Per-file retries collided with their own previous attempt.** The retry re-enqueued without removing the failed slskd transfer (orphaning the row) or clearing the destination, so slskd renamed the retry — 146 times in one short test run. The retry now clears both first.
4. **Two discs could claim the same peer folder.** Each disc of a multi-disc release selected its source independently with no cross-disc dedup, so the same physical files were enqueued twice and staged as both `Disk 1 - x.flac` and `Disk 2 - x.flac`. Both enqueue paths now track claimed `(username, file_dir)` pairs and fall through to a disc's next-best candidate.
5. **Surplus audio reached beets at all.** A new pre-beets staging guard (`staging_guard.py`) removes provably-redundant surplus from a staged folder: a file whose name normalises onto a tracked track (the ticks rename) or whose bytes are identical to one. Anything else is logged and left in place, so the album behaves exactly as it did before. Surplus is **quarantined**, not deleted (`[Import] dupe_quarantine_dir`, default `/data/dupes`; set it empty for log-only mode).

**New tool:** `python -m soularr.orphans` sweeps what is already on disk — orphans beside tracked files in the download dir, and albums already parked in `needs_review_dir` carrying the surplus that got them parked. `--needs-review-only` restricts it to the manual backlog so those albums can be cleaned and re-driven through `soularr.review`. Scanning is the default; `--clean` is required to move anything, and it quarantines rather than deletes.

- **Docker:** rebuild the soularr image to pick these up.

---

### Fix: Staging moved below the download dir (2026-07-20)

**Problem:** Root cause of 65 "Completeness check failed: 1 of N expected file(s) missing from staging folder" errors. slskd downloads into `download_dir/<remote folder basename>`, and Soularr staged albums into `download_dir/"Artist - Title (Year)"` — exactly the convention Soulseek peers use for their own folders. So a second album could legitimately match a peer folder whose basename equalled a *first* album's staging folder, and its import then moved files straight out of that staging folder. The first album failed completeness for precisely the stolen track, with no exception raised: the move genuinely succeeded, the file was simply gone from where the first album expected it.

Confirmed on disk: one folder was simultaneously a real peer folder of 20 cleanly-named tracks *and* name-identical to that album's staging folder.

**Changed:** Staging now sits at `<download_dir>/.staging/<album id>/<album>`. A source folder is always exactly one level under `download_dir`, so a deeper staging path cannot collide with one — structural, not another guard. Staying under `download_dir` keeps every move an intra-filesystem rename. The album-id level also stops two albums with the same sanitized name sharing one staging folder and mixing their tracks; it is a *parent* directory, so the basename beets logs, `soularr.review` resolves, and the parked folder inherits is unchanged.

Recovery honours a journaled legacy staging path, so an import interrupted across this upgrade resumes from the old location instead of staging into an empty folder, concluding a prior beets run had consumed the album, and dropping it from the wanted list.

- **Docker:** rebuild the soularr image to pick this up.

---

### Fix: Paths that handed beets an incomplete album (2026-07-20)

**Problem:** beets weights `missing_tracks` at 99.0, the same as `unmatched_tracks`, so an album arriving **short** parks just as readily as one arriving with surplus. Three further ways that happened, none of which logged anything:

1. **`_relocate_album_folder` rmtree'd an existing destination folder.** Two releases can sanitize to one folder name (titles differing only in stripped characters, duplicate Seekr release rows), as can the same album parked twice. For the review queue that is silent data loss: parking is followed by `delete_from_wanted`, so a wiped folder leaves the album in neither the library, the wanted list, nor review — and if the survivor is the shorter release it reads as "missing tracks".
2. **Two tracked files landing on the same staging path silently overwrote each other.** The completeness check cannot see it (both `import_path`s point at the one survivor), so the album reached beets a track short with no error.
3. **Files consumed by a prior interrupted beets run are exempt from the completeness check**, so an album legitimately reaches beets short and parks. That is intended, but the operator was left hunting for tracks already in the library.

**Changed:** Incoming albums now park alongside as `<name> (2)` and both are flagged for manual reconciliation; a staging-path collision fails the album for re-search instead of dropping a track; and parking a partial album says so explicitly. `soularr.review` surfaces `(N)` siblings, which resolving strictly by logged basename would have stranded in the queue forever. Albums also leave the internal staging area even with `processed_dir` unset, landing in `download_dir/<name>` as config.ini documents.

- **Docker:** rebuild the soularr image to pick these up.

---

### Performance: Beets import tail no longer throttles downloads (2026-07-22)

**Problem:** An album that finished downloading stayed in `grab_list` marked `import_state="importing"` until its beets import completed — and the admit ceiling counted it. Every `beet import` is serialised process-wide, so a burst of completions queued behind that lock shrank the live download window by exactly the number of albums waiting to be tagged. Measured against a real run: median 16s per import, p90 102s, max 189s, against bursts of 9 completions in five minutes.

**Changed:** Two independent improvements.

**Admission decoupled from the import tail.** The ceiling meters what is admitted to slskd at once; an importing album has finished every one of its transfers and loads slskd not at all, so it no longer consumes a slot. That removed the only thing applying backpressure when the import tail stops draining, so the backlog is now bounded instead: admission pauses once a full window's worth of imports are in flight, logged on transition. The valve counts only imports *this run* launched, so albums left journaled "importing" by a failed startup recovery — owned by no thread, cleared only on restart — cannot stop admission for good.

**Beets invocations batched.** `beet import` accepts many paths, so threads waiting on the import lock are coalesced: whichever thread acquires it takes every album queued behind it (up to 8) and imports them in one process, paying the interpreter and plugin startup once for the group. Batching engages only under load — an album arriving at an empty queue is a batch of one and is not delayed waiting for company. Each album is still classified on its own staging folder and still raises its own errors. `beet` exits non-zero if *any* album in a run errored, so a failed batch is retried album-by-album rather than failing albums that were fine. A batched run's timeout is capped (`BEET_BATCH_TIMEOUT_MAX`), because a hung `beet` holds the lock for the whole timeout and linear scaling would give a full batch two hours of it.

`status.json` now reports `importing` separately, and `admitted` matches what the ceiling meters — surfaced in Seekr's downloader panel, which would otherwise have shown albums vanishing while they were being tagged.

**Operator note:** batching is covered against a faked `beet` only. That `beet import a b c` behaves per-album identically to three invocations under `quiet_fallback: skip` is not verified against the real binary, and wants one run in test-environment before production. The needs-review log is unaffected: it is parsed per line, one line per unimported album, and batching only produces fewer per-invocation session banners, which the parser already ignores.

- **Docker:** rebuild the soularr image to pick this up.

---

### Fix: Short albums no longer reach beets as "missing tracks" (2026-07-23)

**Problem:** Albums kept arriving at beets short of the release and parking in needs-review. That is the wrong queue: a short download needs no human metadata judgement, unlike a genuine tracklist disagreement. Three causes, none of which logged anything:

1. **The enqueue silently truncated albums.** After `transfers.enqueue`, `slskd_do_enqueue` polled until *any* requested file appeared in slskd's download list, then tracked only the files present in that one snapshot. slskd registers a batch gradually and is slowest exactly when several albums are admitted at once, so a 12-file grab could be tracked as 3 files. Nothing downstream could tell: the truncated set became "the album", every tracked file arrived, the completeness check passed, and it reached beets nine tracks short — while the untracked remainder kept downloading into the same folder as surplus for the staging guard to sweep. Both callers accepted it on `len(downloads) > 0`.
2. **Resource forks inflated a folder's track count.** `album_track_num` counted `._01 Song.flac` and `@eaDir` entries, which carry the audio extension of the file they shadow, but `download_filter` always strips them. A folder holding N-1 real tracks plus a fork therefore cleared `check_for_match`'s `count == len(tracks)` gate for an N-track release and enqueued N-1.
3. **Nothing verified the tracked set covered the release.** The completeness check only proves every file *we tracked* arrived, so an album tracked short in the first place passed it cleanly.

**Changed:**

1. The poll now waits for the **whole** requested set. A grab whose registration stalls is abandoned and its transfers cancelled, so the caller falls through to the next candidate. The stall budget (`ENQUEUE_STALL_POLLS`, 15 polls ≈ 30s) is counted in polls rather than wall time and is reset only by a new high-water mark of registered files — so it bounds a *stalled* registration, not a large or slow one, and cannot be reset forever by a set that merely flaps as concurrent grabs cancel rows from the same folder.
2. Resource forks are excluded from the count gate, so it counts what will actually be downloaded.
3. A new coverage check in `move_files_to_import_folder` compares the tracked **audio** files against the release's `track_count`. A short album is rolled back and failed for re-search instead of staged, and its supplying peer is blocked for that album. Only audio counts, because with `use_extension_whitelist` on the album also tracks the `.cue`/`.log`/artwork `download_filter` admitted. Files a prior interrupted beets import consumed stay tracked, so recovery is unaffected.

**Peer blocking is attribution-aware.** When a single peer supplied the album the block is recorded at the full threshold, because the condition is deterministic — that folder will be short every time, so letting the counter creep up would just re-download it. With several peers (the multi-disc path) we know only that the *album* is short, not which disc fell short, so each is charged one ordinary failure instead. Charging them all the full threshold would also have deleted the album outright: `count_blocked_peers` counts distinct peers *at* the threshold and the rolled-back album is in `failed_grab`, so a release sourced from `max_download_failures` peers would have crossed `purge_exhausted_download_albums`' give-up line on its first coverage failure.

**A coverage-failed album's files are deleted.** `_rollback` puts staged files back where slskd left them, which is right for every other failure exit — those albums are retrying the *same* grab. A coverage failure is the one case where it is not: the album goes back for re-search from a *different* peer, so nothing ever claims those files again. Left in place they grow the download dir without bound and, because a remote folder maps to `download_dir/<its basename>` which the replacement peer's folder can share, sit on exactly the filenames the retry wants — so slskd write-conflict renames the real downloads and staging adopts the old short copies instead, reproducing the very short album the check prevents.

**What "needs review" now means.** With a short download unable to reach the queue, an album parked there staged complete, and its log line says so: beets disagrees with our tracklist (a different pressing, or no confident release match). That is a metadata call for a human; a short download never was.

- **Docker:** rebuild the soularr image to pick these up.

---

### Feature: Chat captcha auto-responder (2026-08-26)

Some hosts run the [ProveIt](https://github.com/CompositeRegister/Anti-Leecher-for-Nicotine-ProveIt) anti-leecher plugin or a work-alike. When an unverified user queues a download it denies the upload with `denied_message="Verification required"` and sends a private message asking for a codeword to be typed back into the chat; only then is the user whitelisted and their downloads retried.

Soularr never read private messages, so those prompts were discarded and the downloads stayed denied. Worse, the denial is indistinguishable from an ordinary rejecting peer — so `monitor.py`'s tally counted it, and at `max_user_rejections` the peer was written to `rejected_users.txt` and merged into `ignored_users`. The hosts asking us to prove we were human were the hosts we were progressively excluding from search results.

**New `[Chat]` section, off by default.** With `enable_chat_captcha = True` a background thread polls slskd's conversations, recognises a challenge, replies with the codeword, and clears that peer from all three ban stores (`rejected_users.txt`, the rejection tally, the download blocklist) before rebuilding `ignored_users` so the release takes effect without a restart. A username listed by hand in `config.ini`'s `ignored_users` is never released — that is a deliberate operator block.

**Detection requires two independent signals**: a pattern that yields a word, and a corroborating cue phrase. This was measured, not assumed. Against eight real unread messages captured from a live slskd, three match a cue (all say "…would like to download from me again") and are refused only because no pattern yields a word — a cue-only gate would have sent three wrong replies to real people. The cue earns its place refusing a bare `type "download"` fragment with none of the surrounding challenge language.

**The word is guarded before it is sent.** Only a single alphanumeric token of at most 32 characters is ever transmitted, so a hostile host cannot make the account send a phrase or a link. Anything recognised but refused is logged at WARNING with the full message text, which is how new host wording gets collected.

**Three guards prevent a reply loop**: messages are filtered to `direction == "In"` (our own replies come back in the same listing as `"Out"`), our own conversation is skipped entirely (a self-addressed private message round-trips back from the server as an incoming one — verified against a live slskd), and a persisted state file suppresses repeats. That file is load-bearing rather than a convenience: slskd replays unacknowledged messages from its own database after a restart, so without it every historical prompt would be re-answered on each start.

It runs as a thread rather than a per-cycle hook because continuous mode enters one long-lived windowed cycle and blocks there until shutdown — a cycle hook would never run in the configuration actually deployed.

Note that answering the captcha does not guarantee an upload: ProveIt can also require a minimum share count and will still refuse a correct codeword if your shares are too small.

- **Docker:** rebuild the soularr image to pick this up.

---

### Feature: Disk-headroom admission gate (2026-09-01)

Soularr decided what to admit from the wanted list and the download window alone. Neither knows how much room is left on the volume the transfers land in, so a long enough wanted list simply filled the disk — and a full disk fails every in-flight transfer *and* the beets import tail at once, which are the two things that would otherwise have drained the backlog. Recovery meant noticing, pausing by hand, and cleaning up after whatever failed mid-write.

**Two new `[Download Settings]` keys, both 0 (off) by default.** `disk_headroom_gb` is the free space on the `[Slskd] download_dir` volume at or below which admission of new albums stops; `disk_resume_gb` is where it starts again. Both are in GB (1024^3) and accept fractions. While the gate is engaged, in-flight transfers finish and import normally, the wanted list is untouched, and nothing is failed, removed or denylisted — the same semantics as an operator pause, which is what the operator asked for.

**Why two thresholds and not one.** The gap between them is a hysteresis band. With a single threshold a disk sitting at the floor flaps admission on and off every 5s poll: each newly admitted album pushes free space back under the line, each completed import lifts it back over. `disk_resume_gb` below `disk_headroom_gb` is a misconfiguration that would resume into a disk still below its floor and re-pause on the next poll forever, so it is clamped up to the headroom at use rather than at load — the clamp then holds however the value was set.

**The gate has its own event, not `pause_event`.** `soularr.disk_pause_event` is ORed with the operator's pause at the two admission sites (the windowed poll loop, the discrete cycle top) so either alone suspends admission, but neither can clear the other. Sharing one event would have meant a disk auto-resume silently clearing a pause an operator imposed deliberately, an operator's **Resume** admitting into a disk still below its floor, and a collision with `tasks.py`'s force-import bookkeeping, which reads `pause_event` before imposing its own pause and restores exactly what it found.

**The headroom is sized against the window, not the disk.** The gate stops *admission*, but albums already admitted keep writing into the headroom until they finish — up to `max_admitted_albums` of them. With the shipped ceiling of 50 and ~500MB albums that is roughly 25GB still landing after it trips, so a 10GB headroom slows a disk filling rather than preventing it. `config.ini` and the README now say so where the number is actually chosen: the headroom wants to be at least a full window's worth of album, and `disk_resume_gb` above that again. Metering in-flight bytes instead would be tighter, but slskd reports per-file progress rather than a per-album remaining size, so that would be an estimate too.

**It fails OPEN, unlike the slskd availability gate beside it.** That one fails closed because dropping albums from the wanted list is unrecoverable. Here the likely failure is a path that does not exist in the container, and a gate that failed closed on it would suspend admission for good with nothing in the log an operator would think to look for. An unmeasurable volume logs and keeps admitting instead — loudly: an enabled gate that cannot measure warns that it is INERT and names the path, once per outage and re-armed by a successful measurement. Failing open quietly would have been the worst of both, since a headroom set against a path that does not exist inside the container is exactly the case this branch catches, and the operator would have found out when the disk filled anyway. Turning the feature off (a live config reload) also releases a standing pause, so it cannot strand one.

**Both drivers, and the panel.** The windowed driver re-evaluates every poll, so a continuous stream — the production shape — stops and starts again mid-run with no restart. The batch path admits everything it fetches up front, so a disk-paused cycle does not fetch the wanted list at all and the next cycle re-evaluates. `status.json` keeps `state="paused"` for both kinds of pause (every existing reader is unaffected) and adds `pause_reason` (`operator` / `disk` / `operator+disk`) and `disk_free_gb`. Seekr's downloader panel reads the reason: a disk pause is labelled as one, carries a notice saying it clears itself, and offers **Pause** rather than a **Resume** that could not have helped. A Soularr predating the gate sends no reason, and the panel still reads its pause as the operator's.

- **Docker:** rebuild both images — Soularr for the gate, Seekr for the panel.

---

### Fix: A paused stack kept leasing albums it could not work (2026-09-01)

Found while reviewing the disk-headroom gate above, and it predates it — the operator pause has always done this.

In continuous mode the background backlog refresher claims on its own schedule (`wanted_refresh_interval`, default 30 min) and knows nothing of the driver's admission gates. Paused, the driver admits nothing, so nothing completes, so nothing is released — while the refresher kept calling `claim_records(_claim_limit())` every wake. `_claim_limit` is `ceiling − held`, so held claims ratcheted up to a full window and stayed there.

**Those leases do not lapse.** The claim heartbeat renews every 60s against Seekr's 600s TTL for as long as the daemon lives, and a claim is released only by an import, a failure resolution, or `release_all` at shutdown. So a stack paused on a full disk sat on a whole window of the queue — 50 albums with the shipped ceiling — that no other stack could take, for as long as the pause lasted. It also looked perfectly healthy while doing it: `fleet.py`'s stale-worker detector counts a renewal as worker activity, so the only visible trace was the per-worker claim count on the panel.

**`_claim_limit` now returns 0 while either pause is set.** It is the one place both claim paths consult — `collect_wanted_records` and the refresher — so a single guard covers both, and only the *claim* half of a refresh is suspended: the eviction half still reads the wanted list, so a paused stack's backlog does not drift out of sync with Seekr.

**The startup door needed the same guard.** `_run_continuous` takes its first claim before entering the windowed loop, and the loop is where the disk gate is evaluated — so a stream *started* on a full disk (the likeliest way to meet one) leased a window before it had ever measured the volume. The gate is now evaluated beside the `apply_control()` call that already exists to honour a persisted operator pause, which also means the startup status reports the pause instead of "running".

This stops NEW leases only; giving back the ones already held is the change below.

- **Docker:** rebuild the soularr image to pick this up.

---

### Fix: The documented "run now" signal killed the API sidecar (2026-09-01)

Found while driving the disk-headroom gate live in the test environment, and unrelated to it.

`docker kill -s USR1 <container>` is the documented low-latency "run now" wake, and `soularr.api._signal_daemon` sends the same signal. It works — the daemon wakes and refreshes — but `tini -g` delivers signals to the whole **process group**, which includes `run.sh`'s API-supervisor subshell and the `soularr.api` server it watches. Neither handles SIGUSR1, so the default disposition terminated **both**. The supervisor dying with its child is what made it permanent: nothing logged `soularr.api exited`, nothing restarted anything, and the API Seekr polls on :8265 stayed dead for the life of the container while the daemon carried on working normally. The panel then reports that stack "unreachable" — indistinguishable from Soularr itself being down, and precisely the failure the supervision was added to prevent.

MEASURED on the test environment before the fix: `:8266` answered `200`, `docker kill -s USR1 soularr2`, then `000`, with `grep -c "soularr.api exited"` returning **0**.

**The supervisor subshell now ignores USR1 and USR2.** Ignoring rather than trapping is the whole point: a signal set to ignore is inherited across `exec`, so the `python -u -m soularr.api` child is immune too. A *handler* would be reset to the default in the child, which would keep dying — just noisily, and with a 5s outage each time. USR2 is included because nothing uses it, so the first person to send one would have hit exactly the same silent death. The daemon is unaffected: the trap is scoped to that subshell, and the daemon installs a real USR1 handler of its own.

Verified after the fix on the same stack: `200` before the signal, `200` after, zero restarts needed, and the daemon still logged `Received signal 10; waking daemon to run a cycle now`. `tests/test_startup.py::TestDaemonArgv::test_the_api_supervisor_survives_the_run_now_signal` runs the actual supervisor block out of `run.sh` against a group-delivered USR1, and fails if the guard is removed.

- **Docker:** rebuild the soularr image to pick this up.

---

### Feature: A paused stack gives back the work it has not started (2026-09-01)

The other half of the fix above. Not claiming stops the leak growing; it does not free the window's worth of queue a stack is already holding when it pauses — and nothing else will, because a lease is renewed by the worker itself every 60s for as long as it lives.

**The line is slskd.** A pause suspends admission, so anything not already moving is work the stack is *sitting on* rather than doing. Two things go back: the pending backlog (claimed, never handed to slskd at all) and albums admitted but still classified `not_started` (no file has transferred a byte, is InProgress, or reached a terminal state). Three things stay: an album mid-admission — checked out of the backlog, being searched, matched and enqueued — one downloading or stalled, and one importing. That last exclusion is load-bearing: releasing an importing album would make `claims.may_import` refuse to publish what this stack actually finished, stranding the files it downloaded.

**Returning an admitted album cancels its slskd transfers first.** It has transfers registered at a peer, and leaving them queued while Seekr hands the same album to another stack is exactly the double-download the lease exists to prevent. That is the existing not-started reclaim's first step — but deliberately *not* its accounting: no retry burned, no failure recorded, nothing un-wanted, no peer blocked. Nothing has been learned about the album, only that this stack stopped working, and recording that as a failure is the failure-converted-into-a-plausible-value shape `claims.py` already warns about.

**An album absent from the poll's classification is kept.** A poll that could not read a status says nothing, and reading "unknown" as "not started" would cancel a live download over a transient slskd blip.

Two ordering rules make it safe. The backlog drain happens under the `Backlog` lock *before* any lease is released, so the driver cannot pop an album out from under a release in flight; and `grab_list.json` is rewritten as soon as anything leaves `grab_list`, so a crash cannot resurrect an album whose lease is already gone. The give-back runs every poll rather than on the pause edge, because the not-started grace re-queues reclaimed albums into the backlog mid-pause; once the backlog is empty it costs one lock acquisition.

**Resuming wakes the refresher.** Having given its backlog away, a resumed stack has nothing to admit until the refresher next re-claims — up to `wanted_refresh_interval` (30 minutes) of an idle stack on a healthy disk. The resume edge sets `wake_event`, the run-now primitive `_interruptible_sleep` already waits on, so the refresher's idle sleep collapses and it re-claims at once.

- **Docker:** rebuild the soularr image to pick this up.

---

### Change: Album log lines carry the name, not just the id (2026-09-04)

Nearly every piece of this program's state is keyed by album id — the grab list, the search denylist, the download blocklist, the claim leases, the pending wanted-list deletes — so the code that acts on an album usually holds an id and nothing else, and its log lines said nothing else either:

```
Search failed for album 36950 (2/3); left in Seekr's wanted list to be retried
Removed album 59247 from Seekr wanted list (already in the beets library)
Adding album to denylist: 62415
```

An id is not an answer to the question those lines are read to answer. "Is this album even on the Soulseek network?" is checked by hand, by name — and if it is not there, the point of checking is to stop **every stack in the fleet** re-searching it. The id also cannot be grepped: the same album's other lines name it, so no single search finds them all.

**`soularr/albumnames.py` is a small id → "Artist - Title" registry.** Albums enter this process through four doors — the wanted-list fetch, a claim, a resumed claim, and the persisted in-flight journal on start-up — and each records the name there. Every log site downstream asks `album_label()` for it, passing the album mapping it already holds when it has one and the bare id when it does not. Lines now read `Nirvana - Nevermind (ID: 36950)`: **both**, because the id is what the rest of the state is keyed by and stays the thing to grep the journal, the denylist and Seekr's own API with.

The journal door is the one that is easy to miss. On a restart, recovery imports and their wanted-list removals run *before* anything is fetched from Seekr, so without `load_grab_list` seeding the registry, exactly the albums an operator is most likely to be following would log as bare ids.

A miss is normal and never fatal — an unknown id renders as `ID: n`, the line that was written before — and `album_label` accepts a partial mapping without raising, because a log line must never be the thing that fails inside failure accounting.

Converted: the six search-failure and denylist-accounting lines in `failures.py`; the removal, 404, both removal-failure and give-up lines in `seekr.py`; denylist add/increment/remove and the per-peer block lines in `persistence.py`; the claim-not-granted line in `claims.py`; recovery-stop, recovery-failure, park-store-failure and PARKING in `importer.py`; download-problems and the three "admitted album never started" lines in `monitor.py`; the resume cancel/drop lines in `slskd_ops.py`; and the three force-import lines in `tasks.py`. The `album %s` lines in `beets_import.py` are left alone: that id is a **beets library** album id, not a Seekr one.

Also fixed in passing: naming the album being dropped from the search denylist read the entry's `album_id` field, which a hand-edited or older denylist file need not have — a `KeyError` in a log line, inside the success path that was in the middle of clearing that album's failure tally. The denylist is keyed *by* the album id, so the key is used instead.

- **Docker:** rebuild the soularr image to pick this up.

---

### Change: Duplicates are deleted, and a reaper clears the rest (2026-09-07)

Three directories filled up on their own and were only ever emptied by an operator doing it by hand.

**`duplicates_dir` was the clearest case.** An album lands there when beets matched it confidently and then refused it *because the library already holds that release* — so the copy is surplus by definition, and nothing about it is the only copy of anything. Filing it did not protect it; it moved the storage cost from the download dir to a directory nobody reads. Measured on this library, 76% of what looked like a review queue was this, so the volume is not incidental.

`[Import] delete_duplicates` (default **True**) deletes the copy instead. `divert_duplicate_album` is replaced by **`dispose_duplicate_album`**, which returns `(action, path)` — `("deleted", None)`, `("moved", dest)` or `("stranded", None)` — rather than the path-or-`None` the relocation helpers return. That is not decoration: "deleted" and "stranded" both leave the caller holding no path and mean opposite things, and collapsing them would let a caller record a deletion that did not happen, or point `album_data["import_folder"]` at a folder that is gone. Both call sites now share it, so the normal import path and the force-import disk sweep cannot drift on what a duplicate costs. Setting `delete_duplicates = False` restores the divert exactly.

A duplicate that could not be cleared is still dropped from the wanted list, for the reason it always was: the library has the album, and keeping it wanted re-downloads it every cycle forever.

**`soularr/reaper.py` is the periodic half.** It runs on the daemon's maintenance tick, gated by `[Maintenance] reap_interval` (default 6h; `0` disables it), and deletes nothing younger than `reap_min_age` (default 24h). Three steps, each in its own `try` so a permission problem on one cannot silently stop the other two:

1. `duplicates_dir` — clears whatever the old behaviour left, and covers an install running with `delete_duplicates` off.
2. `dupe_quarantine_dir` — the surplus files the staging guard pulls out of albums. Quarantine is what makes a wrong call recoverable; `reap_min_age` is now how long that lasts, instead of forever.
3. The slskd download dir, in two phases. **Salvage:** each untracked album folder is handed to `tasks.import_untracked_folder`, exactly the path a force import uses, so anything that can still reach the library does; an album beets cannot confidently match is moved to `needs_review_dir` as always, and the review queue is the operator's — the reaper never touches it. **Nothing is deleted on the strength of that attempt**, because `import_untracked_folder` returns `"failed"` *only* when the machinery broke — beets crashed, or a relocation failed. An album beets genuinely refused comes back `"parked"` and is already out of the download dir. So `"failed"` is the we-could-not-try case, and deleting on it would turn a missing `beet` binary into a verdict on every album in the download dir. **Residue:** what is actually reclaimed is entries holding no audio at all — the cue/log/jpg an import leaves once beets has moved the tracks out, and folders an abandoned download left with nothing worth having. `discover_untracked_folders` requires audio, deliberately, so it never hands beets an empty folder — which is exactly why nothing else ever looks at these again.

Salvage discovery is `tasks.discover_untracked_folders` unchanged, deliberately not reimplemented: it is what already excludes `.staging`, folders a grab-list entry claims, folders with a live transfer, folders with no audio, and folders written inside the quiet window — and what sweeps *nothing* when slskd's download index cannot be read. Residue discovery is the reaper's own, and its `_holds_audio` returns `None` rather than `False` when a directory cannot be listed, for the same reason `_newest_mtime` returns `None` rather than `0`: "no audio in it" must be something established, not something we failed to disprove. `.staging` and any configured directory nested inside the download dir are skipped *silently* rather than refused, or a valid layout would carry a permanent error count.

**This is the only code in Soularr that deletes audio without being asked, so most of it is refusals.** Every deletion goes through `utils._safe_to_delete`, which will not remove a filesystem root, a mount point, any configured directory, or anything *containing* one — `download_dir`, `processed_dir` and `needs_review_dir` share a parent mount by design, so a target one level up takes all three. On top of that guard:

- **An entry whose age cannot be read is kept**, and counted as an error. `_newest_mtime` returns `None`, never `0`, for exactly this reason: zero is "the epoch", i.e. older than every cutoff, so a stat we could not perform would authorise deleting the entry we know least about. It is the whole-tree newest mtime, so a multi-disc album still downloading into `CD2` is not mistaken for an old one — and it is read *before* the beets attempt, because beets rewrites tags in place and a folder stat'ed afterwards looks brand new and could never age out.
- **A directory that exists but cannot be listed is an error, never a clean zero.** `FileNotFoundError` is the only real empty answer; anything else is a failure wearing its clothes, and reported as "nothing to reap" it would look identical to a tidy directory while the real one fills for ever.
- **An unreadable grab list skips the download sweep entirely.** `load_grab_list` raises rather than returning `{}` precisely so a read failure is not mistaken for "nothing is claimed" — which here is the premise that authorises deleting every album in flight. The pass reads the journal *itself*, when it starts, rather than taking the caller's snapshot: it runs on a worker thread minutes after being scheduled, and a snapshot from the top of a daemon cycle would not name the albums admitted since.
- **Deletions happen together at the end of the pass, behind one re-confirmation** that slskd holds no transfer for those folders and the journal claims none of them. Discovery runs once at the top of a pass that can then last hours while the stack goes on claiming albums, so "nothing claimed this folder" is a fact with a shelf life; slskd downloads into `<download_dir>/<remote folder basename>` and peers name folders the way Soularr does, so a newly claimed album genuinely can land in the folder a stale one left behind. One query for the whole pass, not one per folder. If the re-check cannot be made, nothing is deleted.
- **A folder whose import attempt raised is not deleted.** The attempt did not conclude, so "beets would not take it" was never established, and an exception that says nothing about the music must not be read as a verdict on it.
- Both phases are skipped while a force import is in flight (both sweeps work the same directory, so one would delete what the other is midway through). The salvage phase alone is skipped when `use_beets` is off — with no salvage available no album folder may be touched, though residue still goes, since it has no audio and there was never anything in it to salvage.

`service()` is non-blocking like `tasks.service()` — the pass runs on a thread the reaper owns, because it can run beets over the whole download dir and blocking the daemon's poll would stall the very thing that observes transfers finishing. The interval clock is stamped **before** the pass, so a pass that raises immediately cannot become a hot loop over the download directory, and one that legitimately outruns its interval does not restart the instant it finishes. Results are published to `status.json` under `reaper`.

- **Docker:** rebuild the soularr image to pick this up.

---

### Feature: The reaper clears slskd's abandoned incomplete directories (2026-09-08)

slskd writes a partial transfer to `<incomplete>/<peer>/<remote folder>/` and moves the finished file out to the download dir — but never removes the two directories it made. They stay for ever, one pair per album the stack has ever downloaded, and nothing in slskd or Soularr has ever looked at them again.

**A fourth step in `reaper.run_pass`, `reap_empty_dirs(root, cutoff)`.** It deletes a directory only when the directory holds **no files anywhere beneath it** and its newest mtime predates the existing `reap_min_age`. No new knob, no salvage phase — a directory with no files in it has nothing to salvage. Files are never deleted at any depth: an abandoned part-file is somebody's bytes whatever its age, and reclaiming those is a different decision from removing an empty shell.

**The removal is `os.rmdir`, never `shutil.rmtree`.** `rmdir` fails on a directory that is not empty, so the OS re-checks the emptiness claim at the instant of deletion rather than trusting a walk that finished some time earlier. slskd writes into this tree the whole time a pass runs, so that claim genuinely does expire — and with `rmdir` the sweep is structurally incapable of destroying a byte, however wrong the walk turns out to be. A directory that gained a file mid-pass survives and is counted as an error rather than being taken.

**The sweep is depth-first, and each directory's age is read before anything below it is removed.** Both matter, and both are things a straightforward implementation gets wrong. A top-down walk sees `<peer>` while it still contains `<remote folder>`, so it could only ever free the deepest level per pass — and the peer directories are what actually accumulate. Reading a parent's age *after* its child was removed is worse: deleting an entry updates the containing directory's own mtime to now, so a directory this pass just emptied reads as brand new, fails its own cutoff, and waits another full retention window — one window per level, for ever.

The rest is the module's existing refusals, applied here: a directory that cannot be listed is kept and counted as an error rather than read as empty (the `_holds_audio` rule — "nothing inside" must be established, not merely not disproved); a directory whose age cannot be read is kept; symlinked directories are neither followed nor removed, so a link inside the tree cannot aim the sweep at somebody else's storage; a configured directory nested in the tree is skipped *silently*, and keeps its parent ineligible too; and every removal still passes `utils._safe_to_delete`, which now protects `slskd_incomplete_dir` as one of the configured directories. The root itself is never removed, however empty the pass leaves it — slskd goes on writing into it, so removing it is an outage, not a clean-up.

**Needs a mount, and does nothing without one.** The incomplete dir is a separate volume from the download dir and the shipped compose gives it only to slskd, so Soularr cannot see it. New `[Slskd] incomplete_dir` names the path **as the Soularr container sees it** — not slskd's own `/app/incomplete` — and is **unset by default**: a stack that has not been given the mount behaves exactly as it did before, silently, rather than reporting a fault every six hours. There is deliberately no default path, because a guessed one either does not exist or belongs to something else. `docker-compose.yml` and `DEPLOY.md` carry the bind mount (`./slskd/incomplete:/incomplete`).

The pass report gains `incomplete_removed`. It has no `_bytes` twin: this reclaims empty directories, and a byte column that is always zero reads as a sweep that never works.

- **Docker:** rebuild the soularr image, and add the incomplete mount plus `incomplete_dir` to each stack that should sweep.

---

### Fix: Albums were staged before slskd had finished writing them, and downloaded twice (2026-09-20)

A residue survey of Downloader3 found download folders in which **every** file carried slskd's `_<ticks>` write-conflict suffix. slskd only renames like that when the destination already exists, so each of those folders had received a complete second copy of an album it already held. In the test environment the same stack had logged **114 staging rollbacks** — 15 "Source file missing at import" and 99 "Completeness check failed" — which the notes had been carrying as a separate, unexplained bug.

They are one bug. **`Completed, Succeeded` does not mean the file is on disk.**

slskd downloads into its `incomplete` directory and moves the finished file across to `downloads`. Those are separate volumes, so the move is a cross-device copy — and the transfer state flips when that copy *starts*. Polled at 50ms against a real slskd, the downloads-dir file was still **absent** 1.2s and 1.8s after the state flipped in two runs of three, and **present at 1.18 MB of 27 MB** in the third. Soularr's very next act was `shutil.move(download → staging)`, so it either raised `FileNotFoundError` or moved a half-written file — and both exits roll the album back, return it to the wanted list, and leave the (by then complete) copy in the download folder. The re-search then picks a peer, often the same one, and the second download collides with the first: copy B is written entirely under suffixed names, the import takes the clean-named copy A, and copy B is left behind owned by nothing.

Cross-referencing every "Completeness check failed" line against slskd's `transfers.db` closed it: 101 of the missing files had a transfer record, **all** `Completed, Succeeded` with every byte transferred, **99 of 101 were the last file of their album to finish**, and the check ran a median **4.6s** after that file's `EndedAt`. On a native Linux filesystem the partial-file branch is worse rather than better — the rename succeeds, the checks pass, and beets is handed a file that is still being written.

**The fix: wait for the bytes, not the state.** `monitor._album_bytes_landed` gates the import on every tracked file being present *at its full size* in the download dir (`slskd_ops.unlanded_files`), using slskd's own size for the completed transfer — not the search result's size, which is the peer's claim and can differ. The lookup mirrors `move_files_to_import_folder` exactly, including its order: the clean remote basename first, and only when that is absent the `_<ticks>` variant. A partial file under the clean name is what `shutil.move` would actually take, so it counts as not-landed however whole a variant beside it looks.

Nothing sleeps. An album that is not yet whole is simply left tracked and re-checked on the next poll, and it keeps the driver awake while it waits.

**Bounded, because "slskd says done but the bytes never appear" is also the shape of a genuinely lost file.** New `[Download Settings] files_settle_grace` (default **120s**, generous against the ~2s measured; 0 disables the wait). Past it the album goes to the importer exactly as it did before, so it ends in the existing visible failure instead of holding a download slot for ever. The wait clock lives on the grab-list entry and is cleared in three places: when the bytes land; the moment the album is no longer all-succeeded (an adopted re-enqueued copy can put a file back to `InProgress`, and an album legitimately transferring again must not burn its grace); and on resume in `reconcile_in_flight` — the stamp is wall-clock and is persisted with the entry, so a resumed album would otherwise carry a clock from before the restart, already expired for any downtime longer than the grace, and skip the wait on exactly the albums a restart makes riskiest.

**Containment for the rollbacks that remain.** The four rollback exits in `move_files_to_import_folder` still put the files back and fail the album, and the failed entry records only id/title/artist — nothing steered the re-search away from the folder those files are sitting in. `_block_rollback_peers` now charges each supplying peer **one** download failure for that album. One, not the threshold: unlike a coverage failure — a deterministic fact about a specific folder, which `_coverage_ok` charges in full — a rollback is usually our fault, so it is enough to steer the immediate retry elsewhere without excluding a peer that can serve the album. The coverage exit is exempt; it already charges its peers with the attribution logic that case needs, and deletes the files anyway. Best-effort: a blocklist write that fails logs and still rolls the album back.

**When the wait gives up, it says where the bytes went.** Production logs (nl3, 2026-09-19) showed the same "Source file missing at import" line covering **two different faults**: the settle race, and slskd reporting a transfer `Completed, Succeeded` and then never moving the file out of its incomplete dir at all. In the second case the album is permanently a track short, and the right response is the opposite one — avoid that peer rather than retry it. `slskd_ops.find_in_incomplete` now looks there when the grace expires and names the stranded file and its size in the warning. It matches on the remote **folder leaf, never the peer** (as `reap_incomplete_files` does — "the peer dir on disk need not spell the username the API reports"), and requires the leaf rather than the basename alone so a co-located album's identically-named track isn't claimed. Needs `[Slskd] incomplete_dir`, which is unset by default; without the mount the clause is silently omitted, and the check can never raise into the import path.

- **Docker:** rebuild the soularr image. `files_settle_grace` defaults to 120 with no config change; set it to 0 to restore the old behaviour. Mounting `[Slskd] incomplete_dir` is optional but makes the give-up warning far more diagnostic.
- **Verify:** re-run `completeness_audit.py` over the logs after a week — the rollback count should stop rising. `_album_bytes_landed` logs how long each album waited at debug, which is the signal that the race is real in production too.

---

### Feature: Albums that are not worth reviewing are discarded, not parked (2026-09-20)

Some albums are on none of the sources Soularr can reach. They still download — a peer has *something* under that name — and beets then offers only candidates from entirely unrelated artists at very low match percentages. Every one of those lands in `needs_review_dir`, where the only action an operator can take is deletion. Measured on this library that queue was already 76% albums the library owned ([Duplicates are deleted](#change-duplicates-are-deleted-and-a-reaper-clears-the-rest)); this is the other half of the same problem — work that cannot change an outcome.

**A portable beets plugin, not Soularr logic.** `beets/pluginpath/discard_weak.py` is a sibling of `soularr_verdict.py` and imports nothing from the `soularr` package, so the same filter can be deployed to the music server's separate beets install. It decides on `import_task_choice` and acts on `cli_exit`.

Both halves of that are load-bearing. beets resolves duplicates **after** `import_task_choice`, so an album it is about to skip as a duplicate still carries `APPLY` at that moment — considering only tasks already flagged `SKIP` excludes duplicates structurally rather than by a check that can rot. And acting at `cli_exit` keeps disposal out of the import pipeline entirely: beets has finished with every file by then, and a killed `beet` never reaches it, so every album parks exactly as it would have.

**Three classes, and only one of them consults a number.** `track_count` (beets found the release and rejected it on the pressing) discards unconditionally. `distance` discards when the best candidate is worse than `discard_max_distance`, default **0.85** — similarity below 15%. `no_candidates` **parks**, and the key that would change that defaults to off and logs a warning when enabled: a MusicBrainz outage or a shedding mirror produces that verdict for *every* album in a cycle, and discarding it would cascade an upstream outage into data loss.

Do not set `discard_max_distance` near `match.strong_rec_thresh` (0.18). `import.quiet` applies a match only on a strong recommendation, so every album that parks already scores about 0.18 or worse — a threshold near it discards the whole queue.

**The trap that made Soularr plumbing mandatory.** `beets_import_album` infers *imported* from "no audio left in staging". A plugin that moves the folder away trips that inference exactly: the album would be recorded as a successful import that never happened, dropped from the wanted list, and parked nowhere. So the plugin appends one `<tag> <path>` line per disposal to `<beets_config_dir>/discarded.log`, and Soularr reads it back **byte-offset-scoped** — the same pattern `needs_review.log` already uses, because the file is append-only and never pruned and a stale line would record a still-staged album as deleted. `beets_import_album` gains a fourth outcome, `discarded`, checked **before** the audio inference; a test fails if that order is reversed. The log line is written only *after* a successful disposal, never before.

**Two safety rails, both failing closed.** A path inside beets' own `directory` is never disposed of — that is what stops a library re-import deleting the library, and it matters most on the music server, where `directory` *is* the library. And only paths inside a configured `sources` allowlist are eligible; an empty list makes nothing eligible, so the plugin is inert until deliberately pointed at something. Containment is `os.path.commonpath` over expanded realpaths, not a string prefix, so neither `/x/staging-old` against `/x/staging` nor a symlink out of an allowed source passes. The expansion is not tidiness: `beets.config["directory"].as_str()` returns the literal `~/Music` and `os.path.realpath` does not expand `~`, so a rail written the obvious way would have compared every candidate against a path that exists nowhere, matched nothing, and passed every path in the library — while passing every unit test written against the same assumption.

`sources` is the download dir alone. Two different directories are called "staging" here: the album being imported sits under `<download_dir>/.staging/`, while `beets_staging_dir` is the opposite — where beets files albums it imported **successfully**, awaiting publication into `processed_dir`. Listing the latter would have made finished albums deletable; a test holds it out of the overlay.

**Partially-imported albums are exempt.** When an interrupted earlier run already imported some of an album's tracks, the remainder reaches beets *short* and parks on missing tracks — which `discard_track_count` would delete, destroying the only copy of the half that is not in the library. The plugin cannot see that history; Soularr can, so it writes a `.no-discard` sentinel into the staging folder and removes it in a `finally`. The two constants are separate (the plugin may not import the package) and a test holds them equal.

**Policy travels in the run-time `beet -c` overlay, never `/data/beets/config.yaml`.** That file is seeded once and never reconciled, so anything correctness-critical written there is stale on every existing deploy — the documented mechanism behind both the silent-no-telemetry and the 100%-park incidents.

**Nothing is invisible.** A discard leaves no folder behind, so the count is the only record it happened: `stats` gains a `discarded` outcome and a `discarded_count` column (schema v3 → v4, with the usual COALESCE so existing history reads correctly), and `python -m soularr.review --summary` reports the disposals and the dry-run decisions separately. A preflight warns once if `discard_weak_matches` is on but the plugin is not actually loaded — an install predating it has no `discard_weak` on its seeded plugins line, so the overlay would carry a policy nothing reads and every album would keep parking, silently.

**Accepted trade-off, written down so nobody "fixes" it by surprise:** discarded albums will be re-downloaded. Nothing re-wants them each cycle, but `owned` stays 0, so adding the artist again or a fresh-releases import re-asserts them — and they are re-downloaded and re-discarded. Parked albums already behave this way, so it is not a regression. The follow-up, if it proves noisy, is an album-id denylist on the existing search-denylist pattern.

- **Docker:** rebuild the soularr image (no Dockerfile change — `COPY beets/ ./beets/` is a whole-directory copy). **The feature is off by default and the rebuild changes nothing on its own.** To enable it, add a volume mount for `discard_dir` and set the `[Import]` keys; an existing `/data/beets/config.yaml` needs `discard_weak` added to its `plugins:` line by hand, which the preflight tells you about.
- **Roll out in this order:** `discard_weak_matches = True` **with `discard_dry_run = True`** first. Read `discarded.log` against your real review queue via `--summary`. **That is the step that validates 0.85** — it was chosen conservatively, not measured. Only then turn the dry run off; `discard_dir` plus the 14-day retention window is the safety net.
- **Verify:** with everything off, the run-time overlay must contain no `discard_weak:` block and behaviour is byte-for-byte unchanged.

---

### Feature: The discard filter checks candidates against the folder name (2026-09-25)

**Why:** beets searches with the tags it reads from the files, and on Soulseek those are whatever the uploader wrote. The folder Soularr stages an album in is built from the wanted record (`<Artist - Title (Year) [Type]>`), so it says what was asked for. A parked album whose candidates are all some other artist's release is not reviewable, however close beets scored it; and a `distance` discard whose candidate *is* the requested album is one a human can still finish.

**Changed:** `discard_weak` gains a path check. A candidate matches the folder when one of its artist names (credit, sort name, each joint artist) is a case-insensitive substring of the path below the source root — or, failing that, a stretch of it scores at least `path_min_similarity` against the name (so `P!nk` matches `Pink`) — and its album title scores at least `path_min_similarity` against the same text (difflib, scoring only the stretch of the folder the title lines up with; bracketed parts of the title optional; accents, punctuation, `&`/`and`, `Vol.`/`Pt.` folded first). It changes the policy's answer in two ways only: **`path_mismatch`** discards a parked album no candidate matches, and **`spare`** keeps for review a `distance` discard one candidate does match. `track_count` discards are never spared, and where the check cannot tell (no candidates, a name that folds to nothing) it changes nothing. "Various Artists" never counts against a candidate.

It has its own dry run, separate from `discard_dry_run`: `would-path_mismatch` / `would-spare` lines are logged while every existing class goes on acting, so the check can be validated without pausing the discarding that is already live.

**The trap this closes:** `_DISCARD_TAGS` is the set Soularr reads `discarded.log` with, and a disposal whose tag is missing from it is accounted as a **successful import** (staging is empty either way). `path_mismatch` is added there, and a test now reads the plugin's own class constants against the set so a rename on one side fails the suite. `spare` is deliberately absent: a spared album parks. `review.count_discards` now counts `would-` lines per class and counts spares separately, so a `would-spare` is no longer read as a would-discard.

- **Config:** `[Import] discard_path_check` (default `False`), `discard_path_check_dry_run` (default **`True`**, unlike `discard_dry_run`, so an existing config that adds only `discard_path_check = True` previews before it deletes; the plugin's `path_check_dry_run` defaults on for the same reason), `discard_path_min_similarity` (default `0.8`, clamped to 0.0–1.0). All ride the existing overlay; no `config.yaml` edit.
- **Roll out:** `discard_path_check = True` (its dry run is already on), then read the `would-path_mismatch` and `would-spare` counts via `--summary`. 0.8 is unmeasured. Known blind spot: a folder title that is only part of the MusicBrainz title ("2001" vs "The Chronic 2001") scores low and would be discarded. A folder name of 240 bytes or more is treated as "cannot tell": `sanitize_folder_name` may have cut its title short, and a cut title would read as a mismatch.
- **Also hardened:** the plugin clamps `path_min_similarity` itself (the music server has no Soularr loader to do it), and every difflib comparison runs with `autojunk=False` (from 200 characters on, the heuristic can score a near-identical pair 0.0).
- **Docker:** rebuild the soularr image; no Dockerfile change. Off by default, so the rebuild changes nothing on its own.

---

### Fix: Transfers nothing tracked downloaded into the next grab's folder, and cost it the album (2026-09-27)

Traced live on the test stack (twice: stock slskd and the perf fork). Three ways left slskd holding a transfer no album tracked:

1. **A cancel that did not take was forgotten.** When an album is rolled back while slskd is restarting or erroring, `cancel_and_delete` rightly keeps the local bytes (H3), but the album was dropped anyway and nothing ever retried the cancel.
2. **An enqueue call that raised was taken to have queued nothing.** Under slskd database locks a POST took minutes and then errored *after* slskd had registered the files; `slskd_do_enqueue`'s `except` branch returned without the `_abandon()` clean-up every other failure exit runs.
3. **slskd re-requests still-queued transfers on start, under new ids.** So an slskd restart brings both kinds back to life, and they download with nothing tracking them: 568 MB of *In Rainbows* in one case, 8 unclaimed folders in a 90-minute drive with three restarts.

The damage is to the **next** grab of that folder: it downloads into the same local folder name, slskd writes each file whose name is taken as `<name>_<ticks>`, and staging took the leftover under the tracked name (another edition, or a partial). beets was handed the wrong tracks and a good album was discarded.

**The fix, `untracked.py`:**

- **A broad untracked-transfer sweep** in both monitor loops (and once more just before the drained exit clears slskd's finished records). Every `untracked_sweep_interval` seconds (default 60; 0 = off) it cancels any **live** transfer whose `(username, filename)` no album in grab_list holds and that has stayed so for `untracked_transfer_grace` seconds (default 120), concurrently (slskd's cancel can block 3-10s a file). Keyed by filename, not id, so a tracked file's re-requested copy is never touched. It never cancels mid-enqueue (that strands a ghost), and never touches what an enqueue is registering right now (`enqueue_in_flight`). For **ended** untracked transfers it disposes of the files they left in the download dir, `_<ticks>` renames included, and deletes their partials in slskd's incomplete dir; a transfer slskd ended by shutting down is held for `REENQUEUE_GRACE_SECONDS` first. **Broad on purpose (operator's call): any transfer queued by hand in slskd's UI is cancelled too; do that with Soularr stopped.**
- **Before every enqueue** (`prepare_download_folder`), the target folder is cleared of leftover audio no tracked album owns, and a live untracked transfer into it is cancelled; if that cannot be confirmed, the candidate is skipped.
- **A raised enqueue cleans up** what slskd did register (`_abandon_after_failed_enqueue`).
- **Staging checks sizes** (`importer._sized_source`): a file under the tracked name with the wrong size, beside exactly one rename that has slskd's size, stages the rename and disposes of the leftover. Anything else stages as before.

Leftovers go per new `[Download Settings] residue_action`: **`quarantine`** (default: under `[Import] dupe_quarantine_dir`, aged out by the reaper) or `delete`. Partials are always deleted.

- **Review fixes (same branch):** an admission stays tracked until its album is in grab_list (`admission_hold` around `enqueue_plan`), so a multi-disc album's first disc is no longer cancelled, or its finished tracks disposed of, while later discs register; `unlanded_files` reads the right-sized rename beside a wrong-sized clean file as landed, as staging does (it used to wait out the settle grace, and could mark the file stranded and delete the good copy); staging judges size by slskd's live record; partials are deleted when no download folder exists and after a confirmed cancel, with one incomplete-dir walk per ended transfer; albums parked in place count as tracked; nothing is disposed of while a force import is queued or running; a failed quarantine skips the candidate like a failed delete.

- **Second review pass (same branch):** an unreadable `parked_imports.json` now means "cannot tell" and nothing is disposed of or cancelled; before, it read as "nothing parked", and every parked album's audio looked untracked. `prepare_download_folder` reads slskd's list and the folder before it reads what is tracked, the order the sweep already uses. **Legacy import with `processed_dir` unset** files finished albums into `download_dir/<Artist - Title>`, where no grab_list entry owns them. In that mode only, `prepare_download_folder` clears just the files the grab will write (and their `_<ticks>` renames), and the sweep disposes of nothing in the download dir; cancels and partials are unchanged (operator's call). Beets mode always has a `processed_dir`, so it keeps the full clear. A raised enqueue also cancels the unrequested siblings slskd queued with it, unless an album tracks them. One local-path rule for remote paths (`slskd_ops.remote_segments`/`local_file_for`) splits on both `/` and `\`, as slskd does. The sweep keeps reading slskd itself rather than reusing the poll's read. Tried and reverted after a test-stack drive: a poll cycle ran for minutes (serial requeues after an slskd restart block in enqueue), and the stale list made the sweep cancel an already-finished transfer with `remove=True`, which left its file with no record to dispose of it by. The saving was one read per sweep interval against the poll's one every 5 s.

- **Verified live:** three untracked transfers that completed were deleted within 30-150s; three queued ones were cancelled 201s after they queued; after an slskd restart its two re-requested copies were cancelled while a tracked album's re-requested copies were adopted and left alone; 0 unclaimed folders after the drive. 37 new tests, every rule mutation-checked.
- **Docker:** rebuild the soularr image. On by default; `untracked_sweep_interval = 0` turns the sweep off.

---

### Fix: Findings from the test-environment config drive (2026-09-28)

Every Soularr config key was driven live on the test environment; the findings are in `docs/superpowers/reports/2026-09-28-test-env-config-drive.md` (F-numbers below). Fixed on `fix/test-env-config-drive`, one commit each.

- **F-10: a 0-result search spent the whole retry budget in minutes.** In the continuous stream a `failed_search` outcome released the claim but did not enter the claim loop's exclusion, so the same stack was handed the album straight back (Seekr orders its queue deterministically): three strikes in ~3 minutes, and `remove_wanted_on_failure` un-wanted it. `_record_admit_outcome` now puts `failed_search` ids, and `unreadable` ones (still not a strike), in `no_match_ids`, so they wait for the next wanted-list refresh exactly as a no-match does. `max_search_failures` strikes now span at least one `wanted_refresh_interval`, and an album whose peers cannot be browsed is no longer searched every 1-2 minutes. Such an exclusion is dropped at the refresh that finds its album no longer wanted, so un-wanted failures do not pile up in every claim's `exclude`.
- **F-11: `title_blacklist` (or the search denylist) could starve a stack.** Albums `filter_list` dropped were released but never excluded, and a claim that returned albums but added none reset the empty-claim backoff; when the filtered albums sorted first in Seekr's queue and filled the claim limit, every claim (~5 s) returned the same ones and the stack never reached real work. Now: the dropped ids are remembered and sent as `exclude` on later on-demand claims, forgotten once per refresh after the config reload (so a blacklist edit or an aged-out denylist entry applies within one `wanted_refresh_interval`); the refresher's own claim excludes them too; a claim that added nothing and filtered nothing new backs off like an empty claim; "Skipping blacklisted/denylisted album" is logged at INFO once per album per process, repeats at DEBUG (and `is_blacklisted`'s own line is DEBUG).
- **F-04: the daemon and its API sidecar parsed `[API] api_key` differently.** The daemon used ExtendedInterpolation, the sidecar read it raw, so any `$` made the declared key (sent to Seekr at check-in) differ from the enforced one: `abc$$def` registered and then every fleet command 401ed; `abc$def` or `${SOULARR_API_KEY}` with the variable unset (the form the shipped config documents) stopped the daemon from loading its config. New Flask-free `control_key.py` is the one resolver for both: env vars are expanded once at read time, the value is read raw (`$` is literal), and an unresolved `${VAR}` counts as no key with a warning. `[Seekr] api_key` and `[Slskd] api_key` are read the same way. `[API] api_key` is also restart-only now: the sidecar reads it once at its start, and a hot reload that re-declared a new key at the next check-in 401ed every fan-out call until a restart, so a hot change is kept back with a warning that does not print the key.
- **F-05: `search_blacklist` stripped substrings inside words.** It matched with no word boundaries, so `EP` turned "Depeche Mode Violator" into "Deche Mode Violator" and "Def Leppard" into "Def Lpard"; the mangled queries returned nothing and the albums were un-wanted after `max_search_failures`. Entries now match whole words only (a boundary is required only at an entry's letter or digit edge, so `(Remastered)` and `Vol.` still match against a letter), and only in the album title: neither the prepended artist name nor the per-artist search's artist query is stripped. `title_blacklist` stays a substring match as documented; its docs now warn that "Live" also matches "Oliver".
- **F-12: an orderly restart handed in-flight albums to the other stack.** `cli.main`'s shutdown called `claims.release_all()`, releasing the claims of the very albums the windowed monitor had left in slskd to resume. Another stack claimed them within seconds and downloaded them again, and the restarted stack refused to import its own copy. `release_all(keep=...)` now keeps the claims of the albums in the persisted `grab_list.json` (transfers and journaled imports the next start resumes) and releases the rest; if the journal cannot be read, every claim is kept. A stack that does not come back loses its kept leases at the TTL (600 s), as before. Keeping the leases was only half of it: the restarted stack never tracked them, so nothing renewed them and they lapsed at the TTL, which was the same double download ten minutes later. Right after `reconcile_in_flight`, the start now calls `claims.adopt_resumed`. It sends `POST /wanted/claim/adopt` (new Seekr route), which re-leases the resumed albums and tracks them so the heartbeat renews them. It also releases every other lease this worker still held: albums reconcile dropped, a deleted journal, a crash's leftovers. Seekr's ordinary claim skips albums held by anyone, the holder included, so those were unclaimable fleet-wide until the TTL. If Seekr is unreachable, the heartbeat retries the resume, but never the release, which is safe only before the process has claimed anything. Against an older Seekr (404), adopt falls back to a plain resume.
- **F-15: a hot change to `[Seekr] worker_name` abandoned everything in flight.** The next heartbeat renewed every held claim under the new name, Seekr answered that the worker held none of them, and the stack abandoned them: finished downloads were refused at import, the old name's leases blocked every stack until the TTL, and a ghost worker row stayed registered. The fleet identity (`worker_name`, `advertise_url`, `[Seekr] host_url`) is now restart-only: `maybe_reload_config` keeps the running values and logs a warning per changed key. Documented in the hot-reload restart list. (A restart is now also safe, after F-12.)
- **F-03: every containerised Soularr reported version "unknown".** The image has no `.git` and nothing set `SOULARR_VERSION`. The Dockerfile now takes a `SOULARR_VERSION` build arg (last layer); `build_soularr.sh` and the test environment's `start-test-env.sh` pass `git describe --always --dirty`. **Docker:** rebuild with `build_soularr.sh` to get the stamp.
- **F-06: two `[Download Settings]` docs said "only used when max_active_albums > 0".** `not_started_grace_polls` and `max_admit_retries` apply whenever the window is on, which `max_admitted_albums > 0` also enables (the test stacks run that way, and the reclaim fired there). The docs now say so.
- **F-07: `/api/status` could report `transferring > admitted` for a poll.** `transferring` came from the poll's classifications and `admitted` from a later read of grab_list, so an album that moved to "importing" in between counted as transferring but not admitted. Both now come from one locked read (`monitor._window_counts`), and an importing album is never counted as transferring.
- **F-08: `[Logging] filemode = w` was silently ignored.** `RotatingFileHandler` forces append mode whenever `maxBytes > 0`. `setup_logging` now truncates the file itself before opening the handler; an unknown filemode warns and appends.
- **F-09: `[Logging] level = debug` crashed the daemon at start.** `logging.basicConfig` accepts only upper-case names, and `setup_logging` runs before anything else, so the container restart-looped. The level is now upper-cased and stripped, and an unknown name logs a warning and uses INFO.
- **F-13: turning `enable_chat_captcha` on by hot reload never started the responder.** The thread was created once at startup and only if the flag was True then. It is now always started; its poll already does nothing while the flag is off, so the key hot-reloads both ways, and the thread logs each switch.
- **F-14: `max_albums_per_run` in the continuous stream.** It caps each claim, not the run (the stream is one endless run); kept as is and documented that way (operator's call). Separately, `seekr.get_records` truncated the wanted list to the first `max_albums_per_run` records, and the refresher evicts every pending album missing from that list, so with the key set a stack evicted its own pending work at each refresh. `get_records` no longer truncates; the cap applies only in `cli._claim_limit`.
- **F-17: the reaper deleted dotfiles and counted them as albums.** Once they aged past `reap_min_age` it removed the repo's `.gitkeep` placeholders from the duplicates and download dirs (any `.nomedia` or Syncthing `.stfolder` would go the same way) and reported a 0-byte file as "1 duplicate album". Every top-level listing in the reaper now skips dot-named entries (`reaper._visible`).
- **F-18: recovery from a startup slskd outage waited a full `daemon_poll_interval`.** Between startup health waits the daemon slept `daemon_poll_interval`, so a slskd back 8 s into a 300 s sleep was noticed 284 s late. The retry now sleeps `[Slskd] health_check_interval` (15 s; `daemon_poll_interval` when health checks are off), the cadence the mid-run gate already uses, and the ERROR line repeats at most once per `daemon_poll_interval`.
- **F-16: the driver froze for minutes around beets imports.** Root cause found live with py-spy (the test containers now carry `SYS_PTRACE`, and `test-environment/pyspy-soularr.sh` dumps the daemon whenever its heartbeat goes stale): every freeze dump had the driver in `handle_failed_file` → `slskd_do_enqueue`. File requeues run on the driver thread at 3-7 s each (download-folder scan, enqueue, and a registration wait that sleeps 2 s before its first look). When a peer stalls a whole album, `queued_grace_polls` fails every track in one poll, so their retries all fall due together, and they ran back to back: 17 requeues in 52 s with no heartbeat, no pause/stop applied and the graces not counting. Beets saturating the CPUs stretched each step, which is why the freezes clustered around imports. `_poll_cycle` now gives requeues a 10 s budget per poll (`monitor.REQUEUE_BUDGET_SECONDS`); due retries past it wait for the next poll, and at least one runs per poll. **Verified live:** heartbeat older than 15 s in 17 of 308 samples (max 48 s) before, 0 of 442 (max 15 s) after, under heavier import load, with the same bursts spread over three polls ("Requeued 3 file(s) this poll; 9 more due wait for the next poll").

---

### Feature: The peer's cover is downloaded and embedded (2026-10-10)

`download_filter` keeps only the audio, so a peer's `cover.jpg` never reached beets. With the new `[Download Settings] download_artwork = True` (the default) Soularr also fetches the matched folder's front cover, best-effort.

- **Which image** (`matching.pick_cover`): the one named `cover`/`front`/`folder` (the biggest), else the folder's only image; never back/inlay/tray/booklet/label/CD/disc scans, resource forks, empty files or files over 20 MB. Names are read word by word, and the album's own title and artist words are no evidence either way. A folder of several unnamed scans gets none.
- **Fetched in the audio's own enqueue** (`slskd_do_enqueue(optional_files=..., extras_out=...)`): admitted on the audio alone, so a cover slskd refuses or lists late never holds up the album, and none is ever charged to the peer. Multi-disc albums take disc 1's cover, cancelled with the audio if a later disc fails. Albums without a cover make exactly the call they made before.
- **Tracked as the grab entry's `extras`**: owned by name, so the untracked-transfer sweep leaves it alone (parked albums' too); never polled for completion or retried; kept by the single-file requeue; cancelled with the album on every path that ends it. A cover slskd has not listed at admission is tracked by name with `id: None`; `resolve_transfer_ids` looks the id up when it is cancelled or removed, and one that cannot be looked up keeps its bytes like a failed cancel. A cover another album already tracks is not asked for.
- **Staged after the checks** (`importer.stage_artwork`): once the audio has staged and passed coverage and validation, a fully arrived cover (listed size, or slskd's `<name>_<ticks>` rename beside a leftover) is moved in as `cover.<ext>`. beets' `fetchart` (`sources: [filesystem]`, `cautious`, minwidth 300, `enforce_ratio: 5%`, maxwidth 1200) takes it and `embedart` (`ifempty`) embeds it. One still downloading is left out and cancelled after the import (`clear_artwork_transfers`).
- **Same branch, found by review:** two albums could share one transfer. The enqueue's unrequested-sibling sweep and `_abandon` cancelled every transfer in the folder the grab had not asked for, including another tracked album's (a parked album's, from the same peer folder). Both now spare what another tracked or in-flight grab owns (`_tracked_elsewhere`).
- **Verified live** (test stack 2, real Soulseek peers, 2026-10-10): 43 albums admitted, 21 covers sent in the same enqueue as their audio, all registered by slskd (none refused, none needed the by-name path); 19 staged with their album; 1 had not arrived at import (still queued by the peer) and its album imported without it. Published albums carry the peer's `cover.jpg` (500-1010 px) and embedded art in every track; their cover records were removed from slskd. 0 errors.
- **Docker:** rebuild the image (Pillow, for fetchart's size checks). Existing installs: add `fetchart embedart` to `<beets_config_dir>/config.yaml`'s `plugins:` and copy the `fetchart:`/`embedart:` blocks from `/app/beets/config.yaml`; the config drift check names the plugins until then. `download_artwork = False` turns it off.
