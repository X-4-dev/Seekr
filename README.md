# Soularr — Changes & Improvements

This document covers every change made to the original Soularr script: bug fixes, behavioural improvements, and new configuration options. Changes are grouped by area. If you are updating from the original script, the [Config Reference](#config-reference) section at the bottom shows the complete updated `config.ini` with all new and removed keys clearly marked.

---

## Bug Fixes

### PyarrResourceNotFound crash on album lookup

**Problem:** Several places in the code called `lidarr.get_album(album_id)` with no error handling. If an album had been deleted from Lidarr since it was queued (manually removed, database reset, or a resume from a previous run), `pyarr` raised `PyarrResourceNotFound` and crashed the entire script.

**Fix:** All `lidarr.get_album()` calls are now wrapped in try/except. When an album can no longer be found in Lidarr, a warning is logged and the script continues rather than crashing. Affected locations: `delete_album`, `handle_rejected`, `move_files_to_import_folder`, `trigger_lidarr_import`.

---

### IndexError in release format check

**Problem:** `choose_release` checked `release["format"][1]` to detect multi-disc releases (e.g. `"2xCD"`). If Lidarr returned a single-character format string (e.g. `"C"`), this raised an `IndexError`.

**Fix:** The length of the format string is checked before accessing index 1.

---

### ZeroDivisionError on empty albums

**Problem:** `album_match` calculated an average match ratio by dividing by `len(counted)`. If Lidarr returned an album with zero tracks, `len(counted) == len(lidarr_tracks)` evaluated as `0 == 0 → True`, causing a division by zero.

**Fix:** A `len(counted) > 0` guard is added to the condition before the division.

---

### Infinite loop in Lidarr import command polling

**Problem:** `trigger_lidarr_import` polled the Lidarr command status in a `while True` loop with no timeout. If Lidarr's command got stuck in a non-terminal state due to a network issue or internal Lidarr bug, the script would hang indefinitely.

**Fix:** A 300-second timeout is applied to the polling loop. If the command does not reach `completed` or `failed` within 300 seconds, an error is logged and the function returns early. Network errors during polling are also now caught and retried rather than crashing out of the loop.

---

### Unhandled exception in directory cleanup

**Problem:** `cancel_and_delete` called `shutil.rmtree` with no error handling. A permissions error or locked file would raise an unhandled exception, aborting cleanup for all remaining files in the list.

**Fix:** The `rmtree` call is wrapped in try/except with a warning log.

---

### `handle_cancelled_or_aborted` infinite loop

**Problem:** When a file was cancelled or aborted and it was not the only file in the album (e.g. an `.nfo` file being rejected while audio files downloaded fine), the handler logged "skipping" but did not actually remove the file from the tracking list. On every subsequent 5-second poll cycle the cancelled file reappeared as a problem, causing the loop to spin indefinitely.

**Fix:** The cancelled file is now removed from `grab_list[album_id]["files"]` so it does not appear in future poll cycles. The album is only deleted entirely if every file was cancelled.

---

### `handle_cancelled_or_aborted` implicit variable capture

**Problem:** Unlike the other two problem handlers, `handle_cancelled_or_aborted` captured the `file` variable implicitly from the enclosing `for file in problems` loop rather than taking it as a parameter. This was a latent bug: any future refactor that moved the call site would silently use a stale `file` from the last loop iteration.

**Fix:** The function signature is made consistent with `handle_timed_out_or_errored` and `handle_rejected` by taking `file` as an explicit parameter.

---

### User rejection blocking never triggered

**Problem:** The rejection handler had three compounding bugs that meant users were almost never actually blocked:

1. On rejection, the file was re-enqueued to the **same user that just rejected it**, guaranteed to fail again immediately.
2. `user_rejection_count` was only incremented **after 5 retries per album**, so the first 4 rejections per album were invisible to the block system.
3. The threshold check required `max_user_rejections` *albums' worth* of 5 retries each before a block — far more rejections than intended.

**Fix:** `handle_rejected` is rewritten. On any single rejection: the user's rejection count is incremented immediately, the user is blocked and persisted to `rejected_users.txt` if the count reaches `max_user_rejections`, and the album is deleted so it is re-searched on the next run against a different user. The retry-to-same-user loop is removed entirely.

---

### Completed downloads not removed from SLSKD

**Problem:** After import, the script called `slskd.transfers.remove_download(username, id)` per file. This method does not exist on the `TransfersApi` object, raising `AttributeError: 'TransfersApi' object has no attribute 'remove_download'`. The error was logged at `DEBUG` level, making it invisible in normal operation.

**Fix:** The per-file removal loop is replaced with a single `slskd.transfers.remove_completed_downloads()` call after all import threads have finished. This is the correct API method. The error level for removal failures is raised to `WARNING` so failures are visible in normal logs.

---

### Search deletion crash

**Problem:** `slskd.searches.delete(search["id"])` had no error handling. If SLSKD had already auto-cleared the search (e.g. after a restart), the call raised an unhandled exception that could crash the run before any albums were processed.

**Fix:** The call is wrapped in try/except with a warning log on failure.

---

### Download filter silently doing nothing due to whitespace

**Problem:** Config values like `allowed_filetypes = flac, mp3` and `extensions_whitelist = txt, nfo, jpg` were split on commas without stripping whitespace, producing entries like `" mp3"` and `" nfo"`. Extension comparisons against these never matched, causing the entire filter to silently pass everything through.

**Fix:** All comma-separated config values are stripped of whitespace on load.

---

### Download filter bypassed by SLSKD directory-level queueing

**Problem:** The download filter removed unwanted files from the list sent to `slskd.transfers.enqueue()`. However, SLSKD operates at the directory level — when any file from a directory is requested, SLSKD queues *all* files in that directory, regardless of which specific files were listed. The pre-filter was therefore never effective.

**Fix:** After enqueue, the script fetches the actual queue from SLSKD and cancels any file that was not in the originally requested list. The pre-filter is retained as it reduces what gets requested in the first place.

---

### Empty download list treated as success

**Problem:** After filtering, if all files in a directory were unwanted and the filtered list was empty, `slskd_do_enqueue` returned `[]`. The caller checked `if downloads is not None`, which `[]` passes, causing the album to be added to `grab_list` with no files. The monitoring loop would immediately see it as complete and trigger a Lidarr import against an empty folder.

**Fix:** The success check is changed to `if downloads is not None and len(downloads) > 0`.

---

### `extensions_whitelist` default included `nfo`

**Problem:** The default value for `extensions_whitelist` was `"txt,nfo,jpg"`. This meant anyone with `use_extension_whitelist = true` but no explicit whitelist configured would be whitelisting the exact file type most commonly unwanted.

**Fix:** The default is changed to `"txt,jpg"`. `nfo` must be explicitly added if wanted.

---

### Folder cache TTL never expired

**Problem:** `save_folder_cache` stamped every entry with the current time on every save. Since the cache is saved at the end of each run, a regularly-scheduled instance refreshed every timestamp on every run and the `folder_cache_ttl_hours` expiry never discarded anything. Stale peer directory listings accumulated indefinitely, so matches could be attempted against folders a peer no longer shares.

**Fix:** Entries keep their original `cached_at` timestamp when re-saved; only entries that don't have one yet (fetched this run) are stamped. The TTL now works as documented.

---

### Stall counter counted twice per poll cycle

**Problem:** The monitor loop classified each album once in its body and a second time in the exit check at the bottom of the loop. Classification increments the stall counter as a side effect, so every 5-second cycle counted twice — `stalled_speed_polls = 12` triggered after roughly 30 seconds instead of the documented ~60. Worse, when the threshold was crossed during the exit check the loop simply ended: the album was persisted to `grab_list.json` as "deferred" instead of being cancelled and recorded as failed.

**Fix:** Each album is classified exactly once per cycle and the result is reused for the exit check. Stalls always go through the cancellation path, and the stall window matches the configuration.

---

### Stall detection blind to downloads that start fast then freeze

**Problem:** Stall detection compared SLSKD's `averageSpeed`, which is a lifetime average. A file that transferred quickly and then froze keeps a high average forever and was never flagged as stalled.

**Fix:** Progress is measured as the change in `bytesTransferred` between poll cycles; the previous sample is stored on each tracked file and survives restarts via `grab_list.json`. `stalled_speed_threshold` keeps its meaning of bytes/sec, now applied to the measured delta. The first sighting of an in-progress file only records a baseline — judgement starts from the second sample.

---

### Fatal errors exited with code 0

**Problem:** Both a missing config file and any fatal error during a run called `sys.exit(0)`, so schedulers (cron, systemd, healthchecks) saw every crashed run as a success.

**Fix:** Both paths exit with code 1.

---

## Behavioural Improvements

### Deferred downloads: queued albums no longer block importing

**Previous behaviour:** The monitoring loop waited until every album in the grab list was either completed or timed out before returning to search. SLSKD commonly queues downloads for hours before they begin, meaning Soularr would sit doing nothing for the full `stalled_timeout` period.

**New behaviour:** Albums are classified into three states each poll cycle:

- **`not_started`** — no bytes transferred and no file is `InProgress`. The album is queued locally or remotely. It is skipped for this session and left in `grab_list.json`. On the next run it is loaded as *in-flight*, merged into that run's grab cycle, and monitored alongside the new downloads — and excluded from the new search so it is never re-searched or re-enqueued (which previously produced duplicate downloads).
- **`downloading`** — at least one `InProgress` file is transferring bytes at or above `stalled_speed_threshold` (measured between poll cycles). Monitoring continues normally.
- **`stalled`** — all `InProgress` files have transferred bytes below `stalled_speed_threshold` for `stalled_speed_polls` consecutive poll cycles. The album is cancelled and removed.

Separately, if an album's transfers **vanish from slskd** (a status read returns HTTP 404 because the transfer was removed manually or lost in an slskd restart), the album can never complete. It is failed and removed for re-search next run once the condition persists for `vanished_transfer_polls` consecutive poll cycles. A finished file whose transfer slskd has merely cleaned up is *not* treated as vanished — its success is preserved — and a transient read failure (slskd briefly unreachable) only defers the album, so a momentary blip or full outage never fails it.

The monitoring loop exits as soon as no `downloading` albums remain, immediately returning to the search cycle for new albums.

---

### Stall detection replaced with speed-based monitoring

**Previous behaviour:** A `stalled_timeout` clock was started when a download began. If the album had not completed within `stalled_timeout` seconds, it was cancelled. This was a blunt instrument: a slow but progressing download would be cancelled just as readily as one that had genuinely stalled.

**New behaviour:** Stall detection measures per-file transfer speed as the change in `bytesTransferred` between poll cycles. (SLSKD's `averageSpeed` is deliberately not used: it is a lifetime average, so a download that starts fast and then freezes would never be flagged.) An album is only considered stalled when all actively `InProgress` files have measured below `stalled_speed_threshold` for `stalled_speed_polls` consecutive poll cycles. A slow download that is making any measurable progress is left alone.

The stall poll counter and the per-file byte baselines are stored on the album entry in `grab_list.json`, so they persist across restarts — an album that was slow in a previous run does not reset its counter on resume.

**Removed config key:** `stalled_timeout`

**New config keys:** `stalled_speed_threshold`, `stalled_speed_polls`

---

### Download candidate selection uses upload speed and free slot

**Previous behaviour:** When multiple users matched an album, Soularr selected the user with the lowest current load (number of albums already being downloaded from them), with alphabetical username as a tiebreaker.

**New behaviour:** The sort priority is:

1. Lowest current load (fewest active downloads assigned to this user)
2. Free upload slot first (`hasFreeUploadSlot = true` means no queue wait)
3. Highest `uploadSpeed` (peer-reported, from search results — no additional API calls)
4. Alphabetical username (stable tiebreaker)

Both `hasFreeUploadSlot` and `uploadSpeed` are already present in every SLSKD search result, so this adds no extra API calls.

---

### Synology and macOS resource fork files are always filtered

**Previous behaviour:** Resource fork files (`music.flac@SynoResource`, `@eaDir`, `._filename`) were not explicitly handled. They appeared in download queues from peers sharing from Synology NAS devices or macOS machines and were treated as normal files — getting queued, rejected, and causing monitoring loops.

**New behaviour:** Three resource fork patterns are stripped unconditionally from every directory listing before any other filtering runs, regardless of the `download_filtering` setting:

- `@SynoResource` — Synology NAS resource forks
- `@eaDir` — Synology extended attribute directories
- `._` prefix — macOS resource forks

---

### Rejected downloads no longer retry to the same user

**Previous behaviour:** On a `Completed, Rejected` state, the script would re-enqueue the same file to the same user that had just rejected it. This always failed immediately and the retry loop ran up to 5 times before giving up.

**New behaviour:** Any rejection immediately increments the rejecting user's count, optionally blocks them, deletes the album from the current grab list, and leaves it to be re-searched on the next run against a different user.

---

### In-progress downloads resume across restarts

**Previous behaviour:** If Soularr was restarted mid-download, all in-progress downloads were abandoned and the albums were re-searched from scratch on the next run, potentially downloading duplicates or losing partially-completed files.

**New behaviour:** On startup, `grab_list.json` is loaded from disk. Any downloads that were in progress when the script last exited are resumed via `monitor_downloads` before the new search cycle begins. Only after those are resolved does Soularr proceed to search for new albums.

---

### Unmonitoring in Lidarr happens before import, not after

**Previous behaviour:** Albums were unmonitored in Lidarr after the import scan completed. If the scan failed or partially imported, Lidarr could re-queue the album.

**New behaviour:** Albums are unmonitored in Lidarr immediately before the `DownloadedAlbumsScan` command is issued. If the scan fails, the folder is moved to `failed_imports/` for manual recovery with beets or other tools, and the album remains unmonitored so Lidarr does not re-queue it.

---

### Stale lock files self-heal

**Previous behaviour:** `.soularr.lock` contained no information about its owner. If the process was killed hard (no chance to clean up), the leftover file blocked every subsequent run until it was deleted manually.

**New behaviour:** The lock stores the owning process's PID. On startup, if that process is no longer running — or the file is in the old informationless format — the lock is treated as stale and replaced automatically. Additionally, a run started with `--no-lock-file` no longer deletes a concurrent instance's lock on exit; only the process that acquired the lock removes it.

---

### Always-on persistent log file

**Previous behaviour:** Soularr logged to the console only unless a `[Logging] filename` was explicitly configured. With nothing set, a finished run left no record on disk to inspect later.

**New behaviour:** Logging now goes to **both** the console (so `docker logs` is unchanged) **and** a persistent, rotating log file, regardless of any other setting. The file defaults to `<var_dir>/soularr.log` (`/data/soularr.log` under Docker), is **appended** to across the per-cycle process restarts `run.sh` performs, and rotates at ~5 MB keeping 3 backups so it can't fill the data volume. `[Logging] filename` still overrides the location (relative paths resolve against the var dir); `filemode` still controls append vs truncate. If the file can't be opened, Soularr falls back to console-only logging rather than crashing the run.

This file is what the new [WebUI](#webui) log viewer tails.

---

## WebUI

A lightweight web interface (Flask + Waitress) for watching the live log and editing `config.ini` from a browser — no shelling into the container required. It is served on **port 8265** and is **enabled by default**; set `WEBUI_ENABLED=false` to turn it off.

It runs as its own long-lived process started by `run.sh`, separate from the scheduled run loop, and is deliberately minimal:

- **Logs** — streams the persistent log file live over Server-Sent Events, with severity colour-coding, an auto-scroll toggle, and a clear button. (It tails the same file described in [Always-on persistent log file](#always-on-persistent-log-file).)
- **Settings** — loads `config.ini` into an editor and saves it back to disk. Saves are written atomically, so a run that happens to start mid-save always reads a complete file. Config changes are picked up on the next run (see [Reloading Configuration](#reloading-configuration)).

It does **not** trigger runs and has **no authentication**, so expose it only on a trusted network (or behind your own authenticating reverse proxy). Docker users need to publish the port — the bundled `docker-compose.yml` maps `8265:8265`. Launched standalone, it honours the same `--config-dir`/`--var-dir` flags as Soularr plus `--host`/`--port`:

```sh
python -m soularr.webui --config-dir /data --var-dir /data
```

---

## Performance

### Album matching ~48x faster

`album_match` is the CPU core of a run — every candidate user × quality combination passes through it. Three changes, verified outcome-equivalent against the previous implementation (400 randomized trials across thresholds and filename junk styles, zero mismatches):

- Every fuzzy-ratio variant is gated behind difflib's `real_quick_ratio()`/`quick_ratio()` upper bounds; the expensive exact computation only runs when the bound could actually reach `minimum_filename_match_ratio`.
- One `SequenceMatcher` is built per candidate file with the filename bound as the cached second sequence, so matching several wanted tracks against the same file pays the preprocessing cost once.
- An album fails on the first wanted track with no qualifying match instead of scoring every track first (all tracks must match for the album to count, so the outcome is identical).

Benchmark (12-track album against 40 candidate directories of 14 files each): 108.75 ms → 2.25 ms per candidate directory.

### Defensive deepcopies removed

`download_filter` returns a new directory dict instead of mutating its input, and the enqueue paths build full remote paths on copies of the file entries. With no shared-state mutation left, the deep copies taken on every folder-cache hit and store — and of every album record in `filter_list` — were removed. Regression tests pin the no-mutation contracts.

### Parallel results processed as they complete

With `search_workers > 1`, worker results are consumed via `as_completed` rather than in submission order, so one slow album no longer delays failure accounting for the albums queued behind it.

**Sizing `search_workers`:** each worker drives two phases per album — the Soulseek search, then the match/enqueue work (directory listings, enqueue calls). Only the second phase scales freely. SLSKD runs a limited number of searches concurrently (commonly **2**) and queues the rest, so the *search* phase doesn't speed up past that limit no matter how many workers you add — extra workers just sit holding a queued search (Soularr waits these out; see [the queued-search handling below](#queued-searches-are-waited-out-not-timed-out)). Since search time usually dominates, **`2–3` is the practical sweet spot**: enough to keep SLSKD's search slots full and overlap enqueue work, without bursting more search-creation calls at SLSKD's rate limiter (see *Search rate-limit handling* below). Higher values mainly deepen SLSKD's internal queue and raise the chance of a `429`; they don't make searching faster.

### Queued searches are waited out, not timed out

SLSKD only runs a couple of network searches at once; anything beyond that sits in a `Queued`/`Requested` state until a slot frees up. Soularr polls each search to a terminal `Completed` state and, while a search is merely queued (not yet `InProgress`), keeps deferring its per-search timeout — so waiting for a slot never counts against `search_timeout`. A separate absolute cap (~30 min) guards against a permanently stuck search. Because the number of simultaneously-live searches is bounded by `search_workers` (per-album path) or the per-artist wave size, the queue is never deep enough for that cap to bite in normal operation. This concurrency limit is distinct from the create-endpoint **rate** limit (`429`) handled by retry/backoff and `search_min_interval`.

### Hybrid per-artist search (opt-in)

By default Soularr runs one Soulseek search per wanted album. For libraries where some artists have many missing albums, that is one network search per album — the slowest, most rate-limited part of a run. Setting `per_artist_search = true` enables a hybrid mode that groups wanted albums by artist:

- An artist with at least `artist_search_min_albums` (default 3) wanted albums gets **one broad artist search** (raised limits via `artist_search_response_limit` / `artist_search_file_limit` / `artist_search_timeout` / `artist_search_min_response_file_count`), whose results are shared across all of that artist's albums. This collapses N per-album searches into ~1 when comprehensive sharers exist.
- Any album the broad search does **not** match falls back to the existing per-album search, so recall is never worse than per-album mode.
- Artists with fewer than `artist_search_min_albums` wanted albums skip the broad search entirely and go straight to the per-album path, avoiding a wasted double-search on a miss.

`minimum_peer_upload_speed` is enforced by SLSKD server-side (via the `minimumPeerUploadSpeed` search parameter) in every mode, so the per-artist path does not re-filter on speed client-side.

With `per_artist_search = false` (the default), behavior is identical to the per-album search path. With `search_workers > 1`, per-artist mode runs in memory-bounded **waves**: each wave runs up to `min(search_workers, broad_search_concurrency)` broad searches concurrently, then drains every album of that wave's artists through a flat worker pool before the next wave starts — so one huge artist can't pin the pool's wall-clock, and only one wave's shared result sets are held in memory at a time (each wave's sets are released before the next begins). `artist_search_file_limit` and the wave size are the main memory drivers in this mode — size them against the box's RAM.

**Sizing `broad_search_concurrency`:** the default of `2` already matches SLSKD's typical concurrent-search limit, so a wave's broad searches both run immediately with no queueing. Raising it above SLSKD's limit is counterproductive — the extra broad searches just queue inside SLSKD while more worker threads sit blocked holding large broad-result payloads in RAM (the per-artist memory driver). Leave it at `2` unless you've raised SLSKD's own concurrent-search limit.

### Search rate-limit handling (429)

SLSKD (or a reverse proxy in front of it) can rate-limit the search-creation endpoint, returning HTTP `429 Too Many Requests` — most likely with `search_workers > 1` or `per_artist_search`, where a wave can burst several searches at once. Soularr handles this in two layers:

- **Reactive:** every search-creation call retries on `429` (up to 5 attempts), honouring the response's `Retry-After` header when present, otherwise an exponential backoff (capped at 30s) with jitter so concurrent workers don't retry in lockstep. A `429` is no longer treated as a search miss — which previously dumped every album of the artist onto the per-album fallback path, bursting *more* searches at the already-throttled endpoint. Non-`429` HTTP errors fail fast (no retry).
- **Proactive:** `search_min_interval` (seconds, default `0` = off) enforces a minimum gap between consecutive search-creation calls across all workers, pacing requests so the limit isn't hit in the first place. Set it to e.g. `0.5` if you see `429`s; it floors at `0`.

### Smaller, faster Docker builds

The image is now based on `python:3.11-slim` (several hundred MB smaller than full `python:3.11`), and dependencies are installed in their own layer before the source copy — editing the source no longer re-runs `apt-get` and `pip` on rebuild. `run.sh` drops its `ps`-based instance check (`ps` is unavailable in slim, and the check was redundant: each cycle runs in the foreground, so runs can never overlap).

---

## Code Quality

### `main()` refactored into focused functions

The original `main()` was a single 150+ line function containing argument parsing, config loading, all 30+ config reads, runtime state initialisation, API client setup, resume logic, and the main search loop. It is now an ~40 line orchestrator that delegates to:

- `parse_args()` — argument parsing
- `setup_file_paths(args)` — all path globals
- `load_and_validate_config()` — config reading and missing-file error handling
- `load_settings(cfg)` — all config key reads
- `setup_logging(cfg)` — logging initialisation
- `initialize_runtime_state(cfg)` — cache reset and folder cache load
- `initialize_api_clients()` — SLSKD and Lidarr client construction
- `collect_wanted_records()` — Lidarr wanted record fetching
- `run_grab_cycle(wanted_records, in_flight)` — exclude in-flight albums from the filter, then search/grab and merge in-flight back in for monitoring
- `report_final_results(failed_count)` — final log messages

### `process_completed_album()` split into stages

The single large function is split into:

- `move_files_to_import_folder()` — moves files with rollback on failure
- `cleanup_source_dirs()` — removes empty source directories
- `write_audio_tags()` — writes album/disc metadata tags
- `trigger_lidarr_import()` — posts the scan command and polls for completion

### `grab_most_wanted()` bookkeeping extracted

- `log_grab_summary()` — logs queued and initially failed albums
- `deduplicate_failed_grab()` — deduplicates failed albums by ID
- `log_failures()` — logs search and download failures
- `update_denylist_from_results()` — updates and saves the search denylist
- `write_failure_list()` — writes `failure_list.txt`
- `unmonitor_all_failed_in_lidarr()` — safety-net unmonitor loop

### `monitor_downloads()` problem handlers extracted

The inline `match` cases are extracted into named inner functions with docstrings:

- `handle_failed_file(file, problems)` — recovery path for a file that ended `TimedOut`, `Errored`, `Cancelled` or `Aborted`: retries the file and, if it can't be recovered, fails the **whole** album rather than dropping the file and importing a truncated album.
- `handle_rejected(file, problems)`

### Section headers added throughout

The file is divided into clearly labelled sections: Matching & Filtering, Release Selection, SLSKD Interactions, Search & Enqueue, Import & Post-Download Processing, Download Monitoring, Lidarr Queue & Records, Persistence, Utilities, Startup, Entry Point.

### Split into a package

The single ~2,900-line `soularr.py` is now the `soularr/` package, with each former section in its own module for readability and navigation:

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Shared namespace: all configuration + runtime-state globals, the `slskd` client proxy, and re-exports of every submodule's API |
| `__main__.py` | `python -m soularr` entry point |
| `slskd_client.py` | Thread-local SLSKD client proxy and version detection |
| `utils.py` | Memory trimming, Docker detection, lock file, logging setup |
| `matching.py` | Filename matching, download filtering, file-type verification |
| `slskd_ops.py` | Peer directory fetch/cache, match checking, enqueue/status |
| `search.py` | Per-album and broad per-artist search, indexing, peer selection |
| `importer.py` | Staging completed albums and writing audio tags |
| `monitor.py` | Download-state classification and the monitoring loop |
| `failures.py` | Failure list, search-failure handling, denylist reconciliation |
| `seekr.py` | Fetching and removing Seekr wanted records |
| `persistence.py` | Search denylist, download blocklist, rejected users, rejections, folder cache, grab list |
| `config_loader.py` | Argument parsing and `config.ini` loading into the globals |
| `cli.py` | Per-cycle orchestration, resume logic, and `main()` |

The split is purely organisational: behaviour, config keys, and CLI flags are unchanged. All shared state and cross-module calls resolve through the single `soularr` namespace, so the full test suite (324 tests) passes unchanged. The container now launches the program with `python -m soularr` instead of `python soularr.py`.

---

## Reloading Configuration

**You do not need to restart the container to apply `config.ini` changes.**

Soularr is not a long-running daemon. In Docker, `run.sh` runs the script on a loop: each `SCRIPT_INTERVAL` tick spawns a fresh `python -m soularr` process that reads `config.ini` from disk on startup. Every setting is re-read into memory on every run.

To reload the config:

1. Edit `config.ini` in your mounted data directory and save it.
2. If a run is currently in progress, it keeps using the values it already loaded — your edit will not interrupt or affect it. `run.sh` runs each cycle in the foreground and only sleeps between cycles, so a new run can never start on top of an in-flight one and operations are never interrupted mid-cycle.
3. The next run (at the next `SCRIPT_INTERVAL`) automatically picks up the new values.

**Caveat — environment variables are fixed at container start.** Two things are *not* hot-reloaded because they come from the container's environment, which is frozen until the container restarts:

- `SCRIPT_INTERVAL` — read once by `run.sh` before its loop.
- Any `${VAR}` interpolation inside `config.ini` — the file is re-read each run, but the referenced environment variable is resolved from the container's frozen environment.

If you want a value to be tunable without a restart, set it as a literal in `config.ini` rather than via an environment variable.

---

## Config Reference

Complete updated `config.ini`. Changes from the original are annotated.

```ini
[Lidarr]
api_key = your_lidarr_api_key
host_url = http://localhost:8686
download_dir = /path/to/lidarr/downloads

# NEW: Optional outbound auth for the Seekr source ([Seekr] api_key in config.ini).
# When your Seekr instance enforces SEEKR_API_KEY, set this so Soularr sends it as
# the X-API-Key header on the wanted-list pull and the wanted DELETE; an unset
# value makes every call 403. Leave unset when Seekr has no key.
# api_key = your_seekr_api_key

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

# CHANGED: stalled_timeout is removed.
# Stall detection now uses transfer speed rather than a clock.

# NEW: Minimum transfer speed (bytes/sec) a file must maintain between poll
# cycles — measured from bytesTransferred deltas, not SLSKD's lifetime
# averageSpeed — to not be considered stalled. Default is 100 bytes/sec.
stalled_speed_threshold = 100

# NEW: Number of consecutive 5-second poll cycles where all InProgress files
# are below stalled_speed_threshold before the album is declared stalled
# and cancelled. Default of 12 = approximately 60 seconds of no progress.
stalled_speed_polls = 12

# NEW: Number of consecutive 5-second poll cycles an album's transfers must be
# missing from slskd (HTTP 404 — removed manually or lost in an slskd restart)
# before the album is failed and re-searched on the next run. Default of 6 =
# approximately 30 seconds. A finished transfer that slskd has merely cleaned up
# is not counted, and a transient read failure only defers the album.
vanished_transfer_polls = 6

# Folder cache TTL in hours. Cached peer directory listings older than this
# are discarded on startup.
folder_cache_ttl_hours = 24

# NEW: Total folder entries kept in the folder cache across all users; the
# oldest entries are evicted first when the cap is exceeded. The cache is held
# in memory for the whole run and persisted to folder_cache.json, so an
# unbounded cache directly inflates the container's memory footprint.
# 0 = unlimited. Default 5000.
folder_cache_max_folders = 5000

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
# Hours a denylisted album stays denylisted before it ages out and is retried,
# measured from its last failed attempt. 0 = never expire. Default 720 (30 days).
denylist_decay_hours = 720
# Handle download (transfer) failures per-peer: a failed transfer temporarily
# blocks just that album+peer pair (so the album is retried from another peer
# next run) instead of counting toward the search denylist or dropping the album
# from the wanted list. Default true.
enable_download_blocklist = true
# Hours an album+peer download block lasts before it ages out. 0 = never expire.
# Default 720 (30 days).
download_block_decay_hours = 720
# Failed transfers of an album from a single peer tolerated before that album+peer
# pair is blocked. Mirrors max_search_failures, so a transient blip doesn't lock out
# a good peer. 1 = block on first failure. (Per-peer; max_download_failures below is
# the per-album count of distinct blocked peers.) Default 3.
max_peer_download_failures = 3
# Album-level give-up backstop: once an album has failed downloads from at least
# this many distinct peers (within the decay window), it is removed from the
# wanted list instead of being retried forever. 0 = no give-up (decay only).
# Applies only when enable_download_blocklist and remove_wanted_on_failure are on.
max_download_failures = 5

# Opt-in hybrid per-artist search. false (default) = one search per wanted album.
# true = group albums by artist and run one broad search per artist (shared across
# that artist's albums), falling back to a per-album search on any broad miss.
per_artist_search = false
# Minimum wanted albums an artist needs before a broad search runs (smaller groups
# use the per-album path). Default 3.
artist_search_min_albums = 3
# Broad-search limits. artist_search_file_limit is the main memory driver — size it
# against available RAM. artist_search_timeout should exceed search_timeout.
artist_search_response_limit = 250
artist_search_file_limit = 50000
artist_search_timeout = 60000
artist_search_min_response_file_count = 1

# Max number of rejected downloads from a single user before they are
# permanently added to ignored_users and persisted to rejected_users.txt.
# CHANGED: in the original, a user needed max_user_rejections * 5 rejections
# to be blocked due to a retry loop. Now every rejection counts immediately.
max_user_rejections = 3

allowed_filetypes = flac,mp3
# Supports quality attributes: flac, mp3, mp3 320, flac 24/96
# FIXED: values are now whitespace-stripped on load, so "flac, mp3" works
# correctly. Previously the space produced " mp3" which never matched.

[Download Settings]
# When true, files not matching the allowed audio type (or extension whitelist)
# are stripped from the download queue before enqueuing.
# NOTE: SLSKD queues at directory level, so Soularr also cancels any extra
# files SLSKD adds after enqueue that were not in the requested list.
download_filtering = false
use_extension_whitelist = false

# CHANGED: default no longer includes 'nfo'. Previously the default whitelist
# included the very file type most users want to block.
# Only used when use_extension_whitelist = true.
extensions_whitelist = txt,jpg

[Release Settings]
use_most_common_tracknum = true
allow_multi_disc = true
accepted_countries = Europe,Japan,United Kingdom,United States,[Worldwide],Australia,Canada
accepted_formats = CD,Digital Media,Vinyl
skip_region_check = false

[Logging]
# Optional section. If omitted, defaults to INFO level with timestamp format.
level = INFO
format = [%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s
datefmt = %Y-%m-%dT%H:%M:%S%z
# filename = /path/to/soularr.log
# filemode = a
```

---

## Runtime Files

These files are written to the `--var-dir` directory (default: working directory, or `/data` in Docker).

| File | Purpose |
|---|---|
| `grab_list.json` | In-progress downloads. Persisted each poll cycle and resumed on restart. |
| `folder_cache.json` | Cached peer directory listings, slimmed to the fields the matcher uses. Entries expire after `folder_cache_ttl_hours` and are capped at `folder_cache_max_folders`. |
| `rejected_users.txt` | Users auto-blocked after exceeding `max_user_rejections`. Loaded on startup and merged with `ignored_users` from config. |
| `rejections.json` | Per-user rejection timestamps backing `max_user_rejections` and `rejection_decay_hours`. Accumulates across runs; entries age out of the decay window. |
| `search_denylist.json` | Albums that have failed to match repeatedly. Skipped when `enable_search_denylist = true`. Entries age out after `denylist_decay_hours` so a once-denylisted album is retried again. |
| `download_blocklist.json` | Per-(album, peer) failed-transfer counters, written when `enable_download_blocklist = true`. A peer is skipped for an album once it reaches `max_peer_download_failures` failed transfers, until the block ages out after `download_block_decay_hours`; the album itself stays wanted and is retried from other peers. |
| `failure_list.txt` | Plain-text list of albums that failed in the most recent run. Written when `remove_wanted_on_failure = true`. |
| `.current_page.txt` | Current page counter. Only used when `search_type = incrementing_page`. |
| `.soularr.lock` | Lock file preventing concurrent runs. Stores the owning PID; a lock left behind by a crashed or killed process is detected as stale and replaced automatically. Not used in Docker. |
| `soularr.log` | Persistent, rotating log file written on every run (in addition to console output). Appended across runs, rotates at ~5 MB keeping 3 backups. Location overridable via `[Logging] filename`. Tailed by the WebUI log viewer. |

## Troubleshooting

### An album keeps being re-searched and re-downloaded every run

The download blocklist blocks a peer for an album only after `max_peer_download_failures` failed transfers (default 3), and the album-level give-up backstop (`max_download_failures`) only triggers once downloads have failed from that many *distinct blocked* peers. If an album has only one seeder and that peer keeps failing, the distinct-peer threshold is never reached, so the album is re-searched and re-attempted every cron cycle until the block ages out after `download_block_decay_hours` (default 30 days). This is intentional — it is wasted work rather than data loss. To stop the retries sooner, lower `download_block_decay_hours`, or set `enable_download_blocklist = false` to fall back to the legacy search-denylist behaviour.

If you set `download_block_decay_hours = 0` (never expire), `download_blocklist.json` will grow with every distinct album+peer failure and is never pruned by success, so keep decay enabled unless you have a reason not to.