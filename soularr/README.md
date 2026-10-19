# Soularr

Soularr downloads music automatically: it reads the wanted-album list from [Seekr](https://github.com/mrusse/seekr), searches [Soulseek](https://www.slskd.net) for each album via SLSKD, enqueues the best match, monitors the download, and removes completed albums from Seekr's wanted list. It runs either as a one-shot process on a schedule or as a long-lived daemon.

This is a fork of [mrusse/soularr](https://github.com/mrusse/soularr) with substantial bug fixes and new features. See [Changelog.md](Changelog.md) for the full history.

---

## How it works

```
Seekr  ──(claimed albums)─►  Soularr  ──(search)──►  SLSKD / Soulseek
                               │                          │
                               │◄──(download progress)───┘
                               │
                               ├── stages + tags completed albums
                               ├── moves to processed_dir (optional)
                               └── removes album from Seekr wanted list
```

Each cycle:

1. **Claim** — lease a batch of wanted albums from Seekr, up to this stack's free
   admission capacity. A claim is a *lease*, not a state change: the album stays wanted
   until step 6 removes it, so a stack that dies returns its albums to the pool rather
   than losing them. Soularr no longer pulls the whole wanted list to work from — with
   more than one stack that made each of them work albums leased to another (see
   [Running more than one stack](#running-more-than-one-stack)). The full list is still
   fetched, but only to notice albums that have since been un-wanted.
2. **Search** — for each album, run a Soulseek search via SLSKD and find matching peer directories. Select the best peer (lowest load, free upload slot, highest speed).
3. **Enqueue** — send the download to SLSKD.
4. **Monitor** — poll every 5 seconds. Classify each album as `not_started`, `downloading`, or `stalled`. Cancel and re-queue stalled albums; defer queued-but-not-started albums to the next run.
5. **Import** — move completed files to a staging folder, then tag and file the album. By default a built-in tagger writes basic tags (album/album-artist/disc) and relocates the folder to `processed_dir`. With `[Import] use_beets` on, [beets](https://beets.io) autotags the album against MusicBrainz (writing the MusicBrainz IDs Seekr's scan matches on) and files it into `processed_dir` itself — see [Import backend (beets)](#import-backend-beets).
6. **Clean up** — remove the album from Seekr's wanted list; record failures.

---

## Quick start (Docker)

**1. Create `config.ini`** in the directory you'll mount at `/data`:

```ini
[Seekr]
# Seekr serves on port 8000 inside its container; use whatever host:port your
# deployment publishes (the reference topology is a tailnet IP on :8001).
host_url = http://seekr:8000
# Required whenever your Seekr instance enforces SEEKR_API_KEY.
api_key = your_seekr_api_key

[Slskd]
api_key = your_slskd_api_key
host_url = http://slskd:5030
download_dir = /downloads
```

**2. Edit `docker-compose.yml`** — replace the volume host paths:

```yaml
services:
  soularr:
    restart: unless-stopped
    container_name: soularr
    hostname: soularr
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - DAEMON_MODE=true
      - SCRIPT_INTERVAL=300    # only used when DAEMON_MODE is false
      - API_ENABLED=true
    user: "1000:1000"
    ports:
      - "8265:8265"
    stop_grace_period: 60s
    volumes:
      - /path/to/slskd/downloads:/downloads
      - /path/to/config/dir:/data
      # Optional: only needed when processed_dir is set in config.ini (and where
      # beets files matched albums when [Import] use_beets is on)
      # - /path/to/processed:/processed
      # Optional: only needed when [Import] use_beets is on — where beets parks
      # albums it can't confidently match, for a later manual `beet import`
      # - /path/to/needs_review:/needs_review
      # Optional: where albums beets refused because the library ALREADY has
      # them are filed, so they don't bury the real review queue
      # - /path/to/duplicates:/duplicates
      # Optional: where the pre-import staging guard moves surplus audio it
      # removes from a staged album (moved, never deleted)
      # - /path/to/dupes:/data/dupes
    image: registry.example/soularr:latest
```

**3. Start:**

```sh
docker compose up -d
```

**4.** The API server is available at `http://host:8265` for Seekr (metrics, log stream, and daemon controls).

---

## Running without Docker

Requires Python 3.11+. Python 3.14 is the tested version: the Docker image and
CI both run it.

```sh
pip install -r requirements.txt
python -m soularr --config-dir /path/to/config --var-dir /path/to/data
```

Run as a daemon:

```sh
python -m soularr --daemon --config-dir /path/to/config --var-dir /path/to/data
```

Run the API server alongside the daemon (separate terminal or process):

```sh
python -m soularr.api --config-dir /path/to/config --var-dir /path/to/data
```

---

## CLI flags

| Flag | Default | Description |
|---|---|---|
| `-c`, `--config-dir` | cwd (`/data` in Docker) | Directory containing `config.ini`. |
| `-v`, `--var-dir` | cwd (`/data` in Docker) | Directory for runtime files (`grab_list.json`, `soularr.log`, etc.). |
| `--daemon` | off | Run as a long-lived daemon instead of once-and-exit. |
| `--no-lock-file` | off | Disable the single-instance lock (not needed in Docker daemon mode). |

The parser also accepts `--summary`, `--divert-duplicates`, `--resume` and `--apply`. These belong to the **review tool** (`import-missing` / `python -m soularr.review`), not to a normal run, which ignores them — see [Import backend (beets)](#import-backend-beets).

**The `docker exec` tools follow the daemon's directories.** `run.sh` records the
container's own arguments in `/tmp/soularr.argv` at start, and `import-missing` and
`force-import` adopt the `--config-dir` / `--var-dir` from it, announcing when they do.
Without that they forward only the arguments *you* type and otherwise fall back to
`/data`, so a container started with `--config-dir /config` left the reviewer reading
the wrong `config.ini` — silently, since a `config.ini` at either path loads without
complaint — and left `force-import` writing a control command the daemon never reads
while still reporting success. A flag you type explicitly still wins, so a deliberate
one-off (`import-missing -c /somewhere`) works as before.

---

## Environment variables

These are read by `run.sh` (Docker entrypoint) and are fixed at container start — they cannot be changed without a restart.

| Variable | Default | Description |
|---|---|---|
| `DAEMON_MODE` | `false` | Set to `true` (or `1`/`yes`/`on`) to run as a long-lived daemon. Recommended for Docker. Overrides the `--daemon` flag. |
| `API_ENABLED` | `true` | Set to `false` to disable the API server process. |
| `SCRIPT_INTERVAL` | `300` | Seconds between cycles in run-once mode (ignored when `DAEMON_MODE=true`). |
| `SOULARR_API_KEY` | — | API server control key. Alternative to `[API] api_key` in `config.ini`. |
| `PUID` / `PGID` | — | User/group IDs for file ownership inside the container (set via `user:` in compose). |

---

## Config Reference

Complete `config.ini`. Optional keys are commented out with their defaults shown.

```ini
[Seekr]
host_url = http://localhost:5000
# Optional. Sent as X-API-Key on every outbound Seekr call. Required when
# your Seekr instance enforces SEEKR_API_KEY; leave unset when it does not.
# api_key = your_seekr_api_key
# THIS STACK'S NAME IN THE FLEET. Identifies the worker that holds each claim,
# so Seekr can tell one stack's leases from another's. Defaults to the container
# hostname, which is usually right -- but state it explicitly if you run more
# than one stack, because two stacks sharing a name renew and release each
# other's claims and each keeps losing albums it is still downloading.
# worker_name = soularr
# THIS STACK'S ADDRESS, as Seekr should dial it. Setting it turns on
# SELF-REGISTRATION: the stack registers itself at startup and de-registers on a
# clean shutdown. Stated, never inferred -- Docker rewrites every request's
# source IP to the bridge gateway, so Seekr cannot derive it. Bounded to the
# tailnet unless Seekr's SEEKR_CHECKIN_HOST_ALLOWLIST widens it. Leave unset for
# a single-stack deployment; when set, a stack that has not joined the fleet
# reads nothing and claims nothing until it does.
# advertise_url = http://100.64.10.12:8265
# THIS HOST'S SSH HOST KEY. SOULARR NEVER USES THIS -- it is declared here and
# passed to Seekr so the PN pipeline can pin this machine before gathering from
# processed_dir. Get it with `pn-pipeline.ps1 scan-hostkey -SshHost <ip>` and
# paste it unchanged; `ssh-keygen -lf` renders ed25519 as 256 bits where WinSCP
# says 255, and the mismatch fails every gather. No `SHA256:` before the
# digest: WinSCP rejects that form.
# ssh_host_key_fingerprint = ssh-ed25519 255 <digest>

[Import]
# Optional beets import backend. When true, completed albums are autotagged and
# renamed by beets (writing MusicBrainz IDs) instead of the basic built-in tagger.
# A confident match is filed straight into [Slskd] processed_dir; an album beets
# can't confidently match is parked in needs_review_dir for a later manual import.
# Requires both processed_dir and needs_review_dir — otherwise Soularr logs an
# error and falls back to the built-in tagger. See "Import backend (beets)".
use_beets = false
# Where beets parks unmatched albums. Required when use_beets is true. Docker: add
# a volume mount at this path.
needs_review_dir = /needs_review
# Where albums beets refused because the library ALREADY has them are filed. Those
# are not metadata problems and have nothing to review, so keeping them out of
# needs_review_dir is what stops the review queue filling with work that does not
# exist. Optional: unset falls back to needs_review_dir. Docker: add a volume mount.
duplicates_dir = /duplicates
# Delete an already-in-the-library album instead of filing it in duplicates_dir.
# The copy is surplus by definition, so keeping it only moves the storage cost
# somewhere nobody reads. False restores the divert. Default true.
delete_duplicates = true
# Dispose of albums whose only beets candidates are unrelated releases, instead of
# parking them for a review that can only end in deletion. Off by default; it
# deletes downloaded audio. See "Discarding albums that are not worth reviewing"
# for the rollout order — turn discard_dry_run on FIRST.
discard_weak_matches = false
# Where discards are filed, so a badly-chosen threshold is recoverable rather than
# permanent. Required unless delete_discards is true. Docker: add a volume mount.
discard_dir = /discarded
# Delete outright instead of filing in discard_dir. Default false.
delete_discards = false
# Discard when the best candidate is WORSE than this beets distance (0.0 is a
# perfect match), i.e. similarity below 15%. Do NOT set it near
# match.strong_rec_thresh (0.18) — that discards the entire review queue.
discard_max_distance = 0.85
# Discard albums beets rejected on track count. Default true.
discard_track_count = true
# Discard albums beets found NO candidate for. Default false, and leave it there:
# a MusicBrainz outage produces this verdict for every album in a cycle.
discard_no_candidates = false
# Decide and log to discarded.log, but dispose of nothing. Use this first.
discard_dry_run = false
# Compare candidates with the staged folder's name, not the files' tags: discard
# a parked album no candidate matches, spare a distance discard one does.
discard_path_check = false
# Log the path check's changes only; every other class keeps acting. Default
# true, so the check previews first; set false to let it act.
discard_path_check_dry_run = true
# Album-title score a candidate needs to match the folder name (0.0-1.0).
discard_path_min_similarity = 0.8
# Check every staged audio file before import: off / log / enforce. Default log
# (record to audio_validation.jsonl, change nothing). See config.ini.
validate_audio = log
validate_audio_workers = 1
validate_audio_timeout = 120
# How long a discard survives in discard_dir before the reaper clears it (days).
# Deliberately separate from [Maintenance] reap_min_age.
discard_retention_days = 14
# Beets config dir (passed as BEETSDIR). Holds config.yaml and the beets library
# db; seeded from the image on first boot and persisted on /data.
beets_config_dir = /data/beets
# Where the pre-import staging guard puts surplus audio it removes from a staged
# album — moved, not deleted, so a wrong call is always recoverable; the folder is
# yours to inspect and empty. Set empty to disable removal entirely (surplus is
# still detected and logged). Docker: add a volume mount to keep it across
# restarts. See "Import backend (beets)".
dupe_quarantine_dir = /data/dupes

[Slskd]
api_key = your_slskd_api_key
host_url = http://localhost:5030
download_dir = /path/to/slskd/downloads
# Optional. slskd's incomplete dir AS THE SOULARR CONTAINER SEES IT (it needs
# its own bind mount; see "Storage reaper"). Set it and the reaper deletes the
# empty <peer>/<folder> directories slskd leaves there and never cleans up.
# Unset = that sweep does nothing.
incomplete_dir =
url_base = /
delete_searches = true

# Seconds before an slskd HTTP call is abandoned. Do not remove this: slskd_api
# defaults to NO timeout, and the adapter it installs discards any timeout a
# call site passes — so with this unset, an slskd that accepts the connection
# and then stops answering blocks the caller forever. Every stall and retry
# budget in Soularr sits ABOVE the HTTP call, so a hang underneath stops the
# monitor's poll loop, holds the directory-fetch semaphore against every other
# worker, and prevents a clean shutdown. Generous on purpose — a peer browse is
# proxied through slskd and can be slow, and a timeout counts as a transient
# fetch error (retried, then negative-cached), so too low a value quietly costs
# matches. 0 disables it entirely; only do that if you know you need an
# unbounded call. Not hot-reloaded (see "Reloading Configuration").
timeout = 300

# Optional. After an album is fully downloaded, validated, and tagged, move
# its folder out of download_dir into this directory. A downstream importer
# watching processed_dir will only ever see complete albums. Unset/empty =
# leave finished albums in download_dir. Created automatically; may be on a
# different volume (falls back to copy + delete). Docker: add a volume mount.
# processed_dir = /processed

# Stall detection: an album is cancelled when all InProgress files have
# transferred below stalled_speed_threshold bytes/sec — measured as the
# delta in bytesTransferred between poll cycles — for stalled_speed_polls
# consecutive 5-second poll cycles (~60 s by default).
stalled_speed_threshold = 100
stalled_speed_polls = 12

# Consecutive poll cycles an album's transfers must be missing from slskd
# (HTTP 404 — removed manually or lost in a slskd restart) before the album
# is failed and re-queued for re-search. Default 6 (~30 s).
vanished_transfer_polls = 6

# Soularr confirms slskd is answering before it processes the queue, and never
# removes an album from Seekr's wanted list while it isn't — an outage would
# otherwise look like a run of empty searches and drop every album it touched.
# health_check_interval is how many seconds that answer is cached before slskd
# is re-probed, i.e. how long an outage (or a recovery) can go unnoticed.
# 0 = probe on every check (one HTTP call per failed album). Default 15.
health_check_interval = 15

# Peer directory listings are cached to folder_cache.json. Entries older
# than folder_cache_ttl_hours are discarded on load; entries beyond
# folder_cache_max_folders (oldest first) are evicted to cap memory and
# disk. 0 = unlimited.
folder_cache_ttl_hours = 24
folder_cache_max_folders = 5000

# Retry transient (non-HTTP) directory fetch errors before giving up on a
# folder. folder_fetch_retries = 2 means up to 3 total attempts. A peer is
# only sidelined entirely (all its folders skipped for the run) after
# failing broken_user_threshold distinct folders; 0 disables sidelining.
folder_fetch_retries = 2
broken_user_threshold = 3

# Concurrency for gathering directory listings within a single album.
# folder_fetch_workers fans per-peer browse calls across a thread pool so
# a slow peer doesn't stall the album. max_concurrent_fetches is a global
# ceiling across all album workers to avoid overwhelming slskd.
folder_fetch_workers = 4
max_concurrent_fetches = 8

[Search Settings]
# When album_prepend_artist is true, the SLSKD search query is
# "Artist Title" instead of just "Title".
minimum_filename_match_ratio = 0.50
# track_duration_tolerance: seconds a peer file's length may differ from the
# wanted track's duration (0 = off); skipped when either side is unknown.
track_duration_tolerance = 10
album_prepend_artist = false

# search_timeout: how long (ms) slskd waits for Soulseek search responses.
# maximum_peer_queue: skip peers whose upload queue is longer than this.
# minimum_peer_upload_speed: skip peers slower than this (bytes/sec).
search_timeout = 5000
maximum_peer_queue = 50
minimum_peer_upload_speed = 0

# Maximum albums one claim from Seekr may take (0 = unlimited). Per run in
# the discrete cycle; in the continuous daemon stream it is the batch size of
# each claim, not a total.
max_albums_per_run = 0

# Comma-separated words stripped from SLSKD search queries.
# title_blacklist skips albums whose title contains any listed word.
search_blacklist =
title_blacklist =

# Comma-separated SLSKD usernames to never download from.
ignored_users =

# Block a user after max_user_rejections rejected downloads (counted once per
# album+peer, so one album's rejected tracks cost one rejection). A rejection
# ages out after rejection_decay_hours hours. Blocked users are written to
# rejected_users.txt and persist across runs, and the block itself lifts after
# rejection_ban_decay_hours (0 = permanent).
max_user_rejections = 3
rejection_decay_hours = 168
rejection_ban_decay_hours = 720

# The same tally for peers that serve corrupt files (validate_audio = enforce):
# one strike per album, banned to corrupt_users.txt at the threshold.
max_user_corruptions = 3
corruption_decay_hours = 168
corruption_ban_decay_hours = 720

# remove_wanted_on_failure: remove an album from Seekr's wanted list after
# repeated failures (see max_search_failures / max_download_failures). No
# removal ever happens while slskd is unavailable, whatever these are set to —
# see health_check_interval above.
# enable_search_denylist: track per-album search-failure counts; skip an
# album once it hits max_search_failures until it ages out after
# denylist_decay_hours (0 = never expire). With the denylist off, failed
# albums are handled only by remove_wanted_on_failure.
# In the continuous daemon stream a failed search is retried only after the
# next wanted-list refresh (wanted_refresh_interval), so the strikes are
# spread over at least one full interval rather than landing back to back.
remove_wanted_on_failure = true
enable_search_denylist = false
max_search_failures = 3
denylist_decay_hours = 720

# Track per-(album, peer) transfer failures separately from search failures.
# A peer is blocked for an album after max_peer_download_failures failed
# transfers and stays blocked until download_block_decay_hours expires; the
# album stays wanted and is retried from a different peer next run.
# max_download_failures is an album-level backstop: remove the album from
# wanted once it has failed from that many distinct blocked peers
# (0 = rely on decay only). Disabled: download failures feed the search
# denylist instead (legacy behaviour).
enable_download_blocklist = true
download_block_decay_hours = 720
max_peer_download_failures = 3
max_download_failures = 5

# search_workers: albums searched concurrently. 1 = sequential (default).
# 2–3 is the practical sweet spot — SLSKD runs ~2 searches at once, so
# higher values queue behind that limit. search_min_interval sets a
# minimum gap between consecutive search-creation calls across all workers
# to avoid 429 rate-limit errors (0 = off; try 0.5 if you see 429s).
search_workers = 1
search_min_interval = 0

# per_artist_search: one broad search per artist (shared across that
# artist's albums) instead of one search per album, with per-album fallback
# for any miss. Only fires for artists with at least artist_search_min_albums
# wanted albums; smaller groups use the per-album path directly.
# broad_search_concurrency caps simultaneous broad searches (default 2
# matches SLSKD's typical concurrent-search limit).
# artist_search_file_limit is the main memory driver: size it against RAM.
per_artist_search = false
artist_search_min_albums = 3
broad_search_concurrency = 2
artist_search_response_limit = 250
artist_search_file_limit = 50000
artist_search_timeout = 60000
artist_search_min_response_file_count = 1

# Comma-separated file types. Supports quality attributes.
# Example: flac, mp3, mp3 320, flac 24/96
allowed_filetypes = flac,mp3

[Download Settings]
# When download_filtering = true, files not matching the allowed audio type
# (or extension whitelist) are stripped before enqueueing. Because SLSKD
# queues at directory level, Soularr also cancels any extra files SLSKD
# adds after enqueue that were not in the requested list.
download_filtering = false
use_extension_whitelist = false
# Only used when use_extension_whitelist = true. 'nfo' is intentionally not
# in the default — it is the file type most commonly unwanted.
extensions_whitelist = txt,jpg
# Also download the matched folder's front-cover image, best-effort, for beets
# to embed. Never holds up, retries, parks or blames a peer for an album. See
# "The peer's cover (fetchart + embedart)". Default True.
download_artwork = True

# Download window: limits albums admitted to slskd at once (downloading +
# queued). 0 (default) = enqueue everything and drain (batch behaviour).
# max_active_albums > 0: keep exactly that many albums in slskd at once.
# Phase 4.1 split: max_transferring_albums targets active transfers;
# max_admitted_albums is the hard admit ceiling. Set one pair, not both.
max_active_albums = 0
max_transferring_albums = 0
max_admitted_albums = 0

# not_started_grace_polls: consecutive 5-second poll cycles an admitted
# album may stay queued (no bytes) before being reclaimed and re-searched.
# Default 60 (~5 min).
# max_admit_retries: how many times a not-started album is re-searched in
# a run before being counted as a failure. Default 2.
# enqueue_workers: background threads for search→match→enqueue in
# daemon/windowed mode. 1 = synchronous inline (default).
not_started_grace_polls = 60
max_admit_retries = 2
enqueue_workers = 1

# files_settle_grace: seconds to wait for slskd to actually put a finished
# album's files in the download dir after it reports every transfer
# "Completed, Succeeded". slskd's incomplete and downloads dirs are separate
# volumes, so its last step is a cross-device copy and the state flips when
# that copy STARTS — importing in that window stages a missing or half-written
# file, rolls the whole album back and downloads it a second time. Waiting
# costs nothing (the next poll re-checks); the bound only covers a file slskd
# never delivers. 0 = no wait. Default 120.
files_settle_grace = 120

# cancel_settle_grace: seconds to wait for slskd to finish ENQUEUEING a
# transfer before cancelling it. Cancelling mid-enqueue strands the transfer —
# slskd's Soulseek client keeps it, slskd's own store never records it, and
# every later enqueue of that file is refused ("tracked by the Soulseek client
# but not slskd") until slskd restarts, so the album can never be grabbed from
# that peer. Mid-enqueue means state "Queued, Locally" or "Requested"; normal
# transfers leave that window in under 2s. Past the bound the cancel proceeds
# anyway and names the files it may have stranded. 0 = no wait. Default 15.
cancel_settle_grace = 15

# untracked_sweep_interval / untracked_transfer_grace: every interval seconds
# (0 = off) cancel any live slskd transfer no album tracks that has stayed so for
# grace seconds -- a cancel that did not take, an enqueue call that raised after
# slskd had registered the files, or one slskd re-requested after restarting --
# and dispose of the files ended untracked transfers left in the download dir.
# Before every grab the target folder is also cleared of leftover audio. BROAD ON
# PURPOSE: a transfer queued by hand in slskd's UI is cancelled too; download by
# hand while Soularr is stopped. Defaults 60 and 120.
untracked_sweep_interval = 60
untracked_transfer_grace = 120

# residue_action: what happens to those leftovers, and to a wrong-sized file
# staging finds under a tracked name (it stages slskd's right-sized rename
# instead): quarantine (under [Import] dupe_quarantine_dir, aged out by the
# reaper) or delete. Partials in slskd's incomplete dir are always deleted.
residue_action = quarantine

# Disk-headroom gate: pause admission when free space on the download volume
# falls to disk_headroom_gb, resume when it is back up to disk_resume_gb.
# Both in GB, both 0 (off) by default. See "Disk headroom" below.
disk_headroom_gb = 0
disk_resume_gb = 0

[Logging]
# Optional. Defaults to INFO with the format shown. Soularr always writes
# to both console and a rotating log file (soularr.log in var_dir, ~5 MB,
# 3 backups). filename overrides the log file path; relative paths resolve
# against var_dir.
level = INFO
format = [%(levelname)s|%(module)s|L%(lineno)d] %(asctime)s: %(message)s
datefmt = %Y-%m-%dT%H:%M:%S%z
# filename = /path/to/soularr.log
# filemode = a

[Statistics]
# SQLite capture of per-run/per-album/per-transfer stats served to Seekr
# via /api/stats. Off by default. stats.db is written to var_dir.
enable_stats = false
# Primary retention: delete albums/transfers older than N days so the stats
# page's wall-clock windows stay backed by data (0 = keep everything).
stats_retention_days = 0
# Optional secondary cap: keep only the most recent N run rows (0 = no cap).
stats_retention_runs = 0

[Daemon]
# Idle seconds between cycles in daemon mode once the wanted list is
# exhausted. Floored at 1. Default 300.
daemon_poll_interval = 300
# Seconds to wait for slskd to become healthy at startup before the first
# cycle. 0 = wait forever. Default 300.
slskd_startup_timeout = 300
# Seconds between periodic folder-cache flushes to disk in the long-lived
# process. 0 disables periodic flushing (cache is still flushed at
# shutdown). Default 900.
cache_flush_interval = 900
# Seconds to wait for in-flight imports to finish on graceful shutdown
# before leaving them in the background. Default 60.
shutdown_drain_seconds = 60
# Seconds between background re-fetches of the Seekr wanted list in
# continuous daemon mode. 0 disables. Only active with windowing on
# (max_active_albums or max_admitted_albums > 0). Default 1800.
wanted_refresh_interval = 1800

[Maintenance]
# The storage reaper (daemon mode only). Seconds between passes; 0 disables
# it entirely. Default 21600 (6 hours). See "Storage reaper".
reap_interval = 21600
# How old an entry must be before the reaper deletes it, in seconds. The
# grace window that lets a transient failure be retried. Default 86400.
reap_min_age = 86400

[API]
# X-API-Key required to call the mutating control endpoints (pause,
# resume, run-now). Can also be set via the SOULARR_API_KEY env var.
# api_key = your_api_key
# Set true to allow control requests without authentication. Only use on
# a fully trusted network.
# allow_unauthenticated_control = false
```

---

### Chat captcha (`[Chat]`)

Some hosts run the [ProveIt](https://github.com/CompositeRegister/Anti-Leecher-for-Nicotine-ProveIt)
anti-leecher plugin (or a work-alike). When you queue a download they deny the
upload and send you a private message asking you to type a codeword back into
the chat; only then are you whitelisted and your downloads retried.

With `enable_chat_captcha = True`, Soularr reads incoming private messages,
recognises those challenges, replies with the codeword, and clears that peer
from its own auto-ban state so it will be searched again.

**Off by default** — it sends messages from your Soulseek account. Hosts reword
the plugin freely, so recognition is fuzzy rather than a list of known
templates. A message is answered when it both *reads* like a challenge (its
wording hits at least two groups: proof, human/bot, automated, whitelist/verify,
case-sensitive/exact, this chat; AI/slop counts as two) *and* sets a phrase
apart — in quotes, brackets, `> <`, or after a colon — a few words after
"type", "say", "reply",
"word", "phrase" and the like. Expect the odd reply to a person whose thank-you
happens to read like a captcha; the trade is deliberate. What it sends is only
ever that extracted phrase: at most 6 plain words, 40 characters, no links.
Anything it half-recognises but refuses is logged at WARNING with the full
message text, once per message.

| Setting | Default | Meaning |
|---------|---------|---------|
| `enable_chat_captcha` | `False` | Master switch. |
| `chat_poll_interval` | `60` | Seconds between conversation polls. |
| `chat_reply_cooldown_hours` | `24` | Don't repeat the same codeword to the same peer more often than this. A *changed* codeword is always answered. |
| `chat_clear_bans_on_verify` | `True` | Release the peer from `rejected_users.txt`, the rejection tally and the download blocklist after a successful reply. |
| `chat_extra_cues` | *(empty)* | Comma-separated extra phrases for host wording that reaches only one of the groups above. Any of them appearing counts as one more group. |

Replies to any one peer are additionally floored at one per 15 minutes,
whatever the codeword, so a peer that rotates its word cannot farm messages out
of your account. That floor is not configurable.

A peer you listed by hand in `ignored_users` is never released this way — that is
treated as a deliberate, permanent block.

**Answering the captcha does not guarantee the host will upload.** ProveIt can
also require a minimum share count, and will refuse you after a correct codeword
if your shares are too small. That is a matter of what your slskd is sharing, not
something Soularr can solve.

---

## Import backend (beets)

By default Soularr tags completed albums with a minimal built-in tagger (album,
album-artist, disc numbers) and moves them to `processed_dir`. This is fast but
writes **no MusicBrainz IDs**, so Seekr's library scan has to fall back to
name-based matching for downloaded albums.

Enabling the optional [beets](https://beets.io) backend (`[Import] use_beets = true`)
makes Soularr run `beet import -q` on each completed album instead. beets autotags
the album against MusicBrainz and writes the full MusicBrainz ID set (Album /
Release Group / Artist Ids) — the same tags Seekr's scan matches on — then moves and
renames the album into `processed_dir` itself.

**Outcomes.** For each album beets either:

- **Confidently matches it** → beets tags and files it into `processed_dir`; Soularr
  records it `imported` and removes it from Seekr's wanted list (same as the
  built-in path).
- **Can't confidently match it** (`quiet_fallback: skip`) → beets leaves it untagged
  and records the reason in the needs-review log (`<beets_config_dir>/needs_review.log`,
  written via `beet`'s `-l` flag — beets logs only unimported albums, never successful
  ones). Soularr moves it to `needs_review_dir`, records it `needs_review`, and
  **still removes it from the wanted list** — the download itself succeeded, so
  re-downloading can't improve the match. The review folder is the to-do queue, not
  the wanted list.
- **Finds the album already in its library** → beets imports **nothing**. In quiet
  mode it answers its own duplicate prompt with "Skip new", so no second copy is
  written; the audio is simply left in staging, looking exactly like a weak match.
  Soularr tells the two apart by the tag beets wrote for that run (`duplicate-*`
  vs `skip`) and, by default, **deletes** this copy, recording it `duplicate`.
  There is nothing to review — you already have the album, and the download only
  told you so late. Set `[Import] delete_duplicates = false` to file it in
  `duplicates_dir` for you to confirm instead; the [storage reaper](#storage-reaper)
  then clears that directory on its own schedule.

  Note the log tag reads `duplicate-keep` even though nothing was kept — beets logs
  on the *match* choice before it consults the duplicate decision. Trust the
  behaviour, not the word.

  **Duplicates arriving steadily means something upstream is wrong**: Seekr is
  marking albums wanted that it already owns, usually because its scan never bound
  the collection folder to the artist. The download is pure waste. Check with
  `seekr-diag albums` / `diagnose_resolution.py` on the artists that keep appearing.

- **Judges it not worth reviewing** (only when you turn this on — see
  [Discarding albums that are not worth reviewing](#discarding-albums-that-are-not-worth-reviewing))
  → the `discard_weak` beets plugin disposes of the album during the run and
  Soularr records it `discarded` instead of parking it. Unlike every other
  outcome it **stays on the wanted list**: a discard rejects that copy, not the
  album. The peers that supplied the copy are blocked for that album (the
  download blocklist, `enable_download_blocklist`), so the next search picks a
  different copy. **Off by default.**

A hard beets error (non-zero exit, timeout, or `beet` missing) is **not** treated as
either outcome: the album stays journaled and is retried on the next start, exactly
like an interrupted import.

#### Discarding albums that are not worth reviewing

Some albums are on no source Soularr can reach. They still download — from a peer
holding something else — and beets then offers only candidates from entirely
unrelated artists at very low match percentages. The only thing you can do with one
of those is delete it, so `[Import] discard_weak_matches` does it for you and keeps
the review queue to albums where reviewing can change the outcome.

**This deletes downloaded audio. It is off by default, and the rollout order
matters:**

1. Land it off. Nothing changes.
2. Set `discard_weak_matches = True` **and `discard_dry_run = True`**. The plugin
   decides and logs to `<beets_config_dir>/discarded.log` with a `would-` prefix
   but disposes of nothing. Run `python -m soularr.review --summary` and read those
   lines against your actual review queue. **This is the step that validates
   `discard_max_distance`** — 0.85 was chosen conservatively, not measured.
3. Turn the dry run off. `discard_dir` plus `discard_retention_days` is the safety
   net: a badly-chosen threshold is recoverable for that window, not permanent.

| Key | Default | What it does |
|---|---|---|
| `discard_weak_matches` | `False` | Master switch. |
| `discard_dir` | `/discarded` | Where discards are filed. **Required** unless `delete_discards` is on — with neither set, discarding is refused at startup rather than silently deleting. Needs a volume mount, on the same mount as the others. |
| `delete_discards` | `False` | Delete outright instead of filing. Off by default, unlike `delete_duplicates`: a duplicate is surplus by definition, a discard is a judgement call. |
| `discard_max_distance` | `0.85` | Discard when the best candidate is *worse* than this beets distance (0.0 is perfect), i.e. similarity below 15%. |
| `discard_track_count` | `True` | Discard albums beets rejected on track count. |
| `discard_no_candidates` | `False` | Discard albums beets found **no** candidate for. |
| `discard_dry_run` | `False` | Decide and log; dispose of nothing. |
| `discard_retention_days` | `14` | How long a discard survives in `discard_dir` before the reaper clears it. Counted from the moment it was filed, not from when it was downloaded — each discard carries a `.discarded-at` stamp so the window holds for albums the reaper salvaged months later. `0` disables the sweep. |
| `discard_path_check` | `False` | The path check (below). |
| `discard_path_check_dry_run` | `True` | Log the path check's changes as `would-` lines and act on neither; every other class keeps discarding. **On by default**, unlike `discard_dry_run`, so turning the check on previews it first; set `False` to let it act. |
| `discard_path_min_similarity` | `0.8` | Album-title score (0.0–1.0) a candidate needs to match the folder name. Clamped to that range. |

**The path check** compares beets' candidates with the album's *folder name*
rather than the files' tags. Soularr builds that name from the wanted record
(`<Artist - Title (Year) [Type]>`), so it says what was asked for, while the tags
say whatever the uploader wrote. A candidate matches when one of its artist names
(credit, sort name, each joint artist) is a case-insensitive substring of the
folder path below the download dir — or, failing that, a stretch of it scores at
least `discard_path_min_similarity` against the name, so `P!nk` still matches a
folder saying `Pink` — and its album title scores at least
`discard_path_min_similarity` against it — scored without the part of the path
that is the artist alone (a folder, or the side of an ` - ` that is just the
artist), so `Webb Pierce - Webb! (1959)` does not match the self-titled *Webb
Pierce*, while `Weezer - Weezer (1994)` matches Weezer's *Weezer*. Names under five characters get less
give, so `Blur` does not match `Blue`. Punctuation and accents are folded
first (`AC/DC`, `AC-DC` and the sanitized `ACDC` all match), and bracketed parts
of a title are optional. "Various Artists" never counts against a candidate.
It changes the answer in three ways only:

- **`path_mismatch`** — beets parked the album (on distance, or on track count
  under `discard_track_count = False`) and **no** candidate is the album that was
  asked for. Discarded, whatever the distance.
- **`incomplete_match`** — beets parked the album, and the only candidates that
  **are** the album asked for are missing tracks: the right release, a download
  that does not hold all of it (unreadable or absent files). Discarded, only
  under `discard_track_count = True`. One complete matching candidate, or one
  the check cannot read, keeps it for review instead.
- **`spare`** — the `distance` class would discard it, but a complete candidate
  **is** the album asked for, so it parks for review instead. `track_count`
  discards are never spared: those are incomplete downloads of the right album.

A discard never removes the album from Seekr's wanted list: the peers whose
copy was discarded are blocked for that album and it is searched for again. A
peer that supplied the whole album is blocked at once; when several peers
supplied it (multi-disc) each is charged one ordinary download failure.

Where it cannot tell (no candidates, a name that folds to nothing) it changes
nothing. Turning on `discard_path_check` previews it, because
`discard_path_check_dry_run` defaults to on: read the `would-path_mismatch`,
`would-incomplete_match` and `would-spare` counts in `python -m soularr.review --summary`, then set
`discard_path_check_dry_run = False` to let it act. Its known blind
spot is a folder title that is only *part* of the MusicBrainz title ("2001" vs
"The Chronic 2001"), which scores low and would be discarded; a title that is a
*prefix* of another ("Kid A" vs "Kid A Mnesia") matches, which only ever keeps an
album.

**Do not set `discard_max_distance` anywhere near `match.strong_rec_thresh`**
(0.18 in `beets/config.yaml`). `import.quiet` applies a match only on a strong
recommendation, so *every* album that parks already scores about 0.18 or worse — a
threshold near it discards the entire review queue.

**Leave `discard_no_candidates` off.** A MusicBrainz outage, or a mirror shedding
load, makes beets find no candidate for **every** album in a cycle. Turning this on
lets an upstream outage delete a whole cycle's downloads. That is why it is a
separate key with its own default rather than riding along with the others, and why
the loader logs a warning when you enable it.

**Safety, and what it refuses to do.** The plugin never touches a path inside beets'
own `directory` (which is what stops a library re-import deleting the library) and
only ever touches paths inside the download dir. Every failure mode parks: an
unreadable log, an unknown offset, a failed move, a killed `beet`, a plugin that
isn't loaded. An album an interrupted earlier run had already partly imported
reaches beets short and would otherwise be discarded on track count — Soularr marks
those with a `.no-discard` sentinel and the plugin refuses them.

**Discarded albums can come back.** Nothing re-wants them each cycle, but `owned`
stays 0, so adding the artist again or a fresh-releases import re-asserts them; they
are then re-downloaded and re-discarded. This is what parked albums already do, so
it is not a regression — it is an accepted trade-off.

**Where to see them.** A discard leaves no folder behind, so the count is the only
record: `python -m soularr.review --summary` reports them, and they appear as
`discarded` in the run statistics.

**A failed relocation is a failure, not a quiet success.** Each outcome above ends in
the album folder leaving staging — into `processed_dir`, into `needs_review_dir`, or
(for a duplicate) into `duplicates_dir` or the bin — and if that fails (the classic cause is a bind-mounted host
directory left `root`-owned against Soularr's uid 1000), the album is **not** recorded,
**not** removed from Seekr's wanted list, and is re-driven on the next start. The import
tail has exactly one failure channel: a raised error is recoverable, a normal return is
terminal. This mattered because the move is under a hidden `.staging/<album_id>/`
directory that no collection scan reads, so an album reported `imported` after a failed
move could never become owned — it ended up in neither the library, the wanted list, nor
the review queue. If you see audio accumulating in `.staging`, check the ownership of
your `/media` subdirectories first (`prepare-env.sh` in the test environment fixes exactly
this).

**What never reaches review.** beets weights both `unmatched_tracks` and
`missing_tracks` at 99.0 against a 0.18 threshold, so a single surplus file — or a
single absent track — is enough to park an otherwise-fine album. Neither is a
metadata question, so two guards keep them out of the queue:

- **Surplus** is swept before beets runs. A staged file is removed only when it is
  *provably* redundant — its name normalises onto a tracked track (slskd's
  write-conflict rename) or its bytes are identical to one. Anything else is logged
  and left in place, so the album behaves exactly as it would have. Removed files are
  **moved** to `dupe_quarantine_dir` (default `/data/dupes`) rather than deleted, so a
  wrong call stays recoverable — for `[Maintenance] reap_min_age`, after which the
  [storage reaper](#storage-reaper) clears them. Set it empty for
  log-only mode: surplus is still detected and reported, but nothing is moved.
- **Short albums** are rejected at staging. The tracked audio files must account for
  the release's track count; if they don't, the album is rolled back, the peer that
  supplied the short folder is blocked for it, and it returns to the wanted list to be
  re-searched from someone else. Its downloaded files are deleted — the retry is going
  to a different peer, and leaving them would sit on the filenames the replacement
  wants, so slskd would rename the real downloads and staging would pick up the old
  short copies again.

**Albums whose import keeps failing** also end up in `needs_review_dir`. An import
that raises (beets crashing, a move failing, a full disk) is retried automatically
every 10 minutes; after 5 failed attempts the staged album is moved to
`needs_review_dir` and taken off the wanted list, with an error in the log naming
it and the last error. A failure only counts toward those 5 if some other album
has imported since this one last failed: when *everything* is failing (a full
disk, beets or the MusicBrainz mirror down) the problem is the stack's, not the
album's, so the retries carry on without using up its attempts. Import it by hand or delete it. If there is no staged audio
to move, or the move itself fails, the album is parked in place instead and stays
wanted; a force import retries parked albums.

So an album parked for review staged **complete**, and the log line says so. A
"missing tracks" verdict there means beets disagrees with our tracklist — a different
pressing, or no confident release match — which is a judgement call for you.

**Manual review workflow.** When Soularr is **idle** (this is a separate `beet`
process — running it during an active import can hit "database is locked" on the
shared library), resolve the parked albums with the bundled reviewer:

```sh
docker exec -it soularr import-missing
# (import-missing is a PATH alias for: python -m soularr.review)
```

It walks `needs_review.log`, translates each entry to its folder in `needs_review_dir`
(skipping any already imported or removed), and runs an **interactive** `beet import`
on each against the container's beets library
(`/data/musiclibrary.db`). Pick the right release per album; beets moves matches into
`processed_dir`. Skipped leftovers stay in `needs_review_dir` for you to delete, and
**you** delete `needs_review.log` when the session is done — the tool never deletes
anything. (You can still run a bare `BEETSDIR=/data/beets beet import <folder>` by hand
for a one-off.)

**Resuming a session: `--resume`.** Albums that *import* leave the queue on their own —
beets empties their audio, so the next run classes them as already handled. Albums you
**skip** do not: they stay parked, and every later session offers them again from the
top before reaching anything new. On a 173-album queue that is most of a session spent
re-declining the same albums.

```sh
docker exec -it soularr import-missing --resume
```

Every run records the albums it offered in `<beets_config_dir>/needs_review.progress.json`
as it goes, whether or not you passed the flag — so `--resume` works the session after
any session, not only after one that remembered it. Recording happens per album, so a
session killed mid-queue resumes on the album it died on. Delete that file to walk the
queue from the top again; the closing message names it next to the log.

Progress is keyed on **folder name, not a position in the queue** — deliberately. The
queue is rebuilt from the log ∩ the filesystem on every run and shrinks as albums
import, which slides every later album down the list; a saved index would resume past
the albums in between and hide them for good.

One consequence worth knowing: an album you skipped that is later re-downloaded and
re-parked under the same folder name stays suppressed under `--resume` until you delete
the progress file. A bare `import-missing` always shows the whole queue.

**Clearing duplicates out of an existing queue.** New duplicates are diverted at
import time, but a queue that predates `duplicates_dir` still holds them — and they
can easily outnumber the real work. Move them out with:

```sh
docker exec -it soularr import-missing --divert-duplicates          # list only
docker exec -it soularr import-missing --divert-duplicates --apply  # move them
```

It lists every folder still in `needs_review_dir` that beets tagged `duplicate-*`
and moves nothing without `--apply`. A folder with no log entry is left alone —
unknown is not duplicate. Nothing is ever deleted.

**Cleaning up existing litter.** The guards above stop new surplus accumulating, but
do nothing about what is already on disk — orphans beside tracked files in the
download dir, and albums already parked in `needs_review_dir` carrying the surplus
that got them parked. Sweep those with:

```sh
docker exec -it soularr python -m soularr.orphans            # scan only (default)
docker exec -it soularr python -m soularr.orphans --clean    # quarantine what it finds
docker exec -it soularr python -m soularr.orphans --clean --needs-review-only
```

With no tracked file set to compare against, it judges redundancy strictly within a
folder: names that normalise to the same thing, or identical bytes. A lone
ticks-renamed file is **not** redundant — it is the only copy of that track, and the
import path adopts it anyway. The keeper is the cleanest name, then the oldest copy.
`--clean` quarantines rather than deletes; `--needs-review-only` restricts it to the
manual backlog so those albums can be cleaned and re-driven through `import-missing`.

### Forcing an import

`import-missing` handles the **needs-review** queue — albums beets could not
confidently match. A *force import* handles the other backlog: albums that
finished downloading but were never imported, either because an import thread
crashed (they stay journaled `importing` until the daemon restarts) or because
their folder is not tracked at all — a crash before the journal write, or one of
slskd's `_<Ticks>` write-conflict renames.

```sh
docker exec -it soularr force-import          # queue it
docker exec -it soularr force-import --wait   # ...and watch it finish
```

or press **Force import** on Seekr's downloader panel, or `POST /api/import`.

The daemon stops admitting new albums, waits for in-flight transfers to reach a
terminal state (up to `[Import] force_import_drain_timeout`, default 900s, after
which it proceeds anyway), imports, and then resumes — unless you had already
paused it, in which case it stays paused.

Unlike `import-missing`, this does **not** run `beet` in your shell: beets
invocations serialise on an in-process lock, so only the daemon may run them
while it is up. Progress appears in `status.json` under `force_import` and on
Seekr's panel.

Albums swept from untracked folders have no Seekr album id, so they are imported
without being accounted back to the wanted list.

---

### Storage reaper

A force import is something you ask for. The **reaper** is the same idea on a
timer, and it deletes rather than files: it exists because six places fill up
on their own and are otherwise only ever emptied by hand.

| What | Where | What the reaper does |
|---|---|---|
| Albums the library already holds | `duplicates_dir` | Deletes them. With `delete_duplicates` on (the default) nothing new arrives here at all — this clears what the old behaviour left. |
| Albums discarded as not worth reviewing | `discard_dir` | Deletes them, on **its own** window (`[Import] discard_retention_days`, default 14 days) rather than `reap_min_age`: that window is the only thing standing between a wrong `discard_max_distance` and lost albums, and a day is not a safety net. `0` disables this sweep entirely. |
| Surplus audio pulled out of staged albums | `dupe_quarantine_dir` | Deletes it. Quarantine is what makes a wrong call recoverable; `reap_min_age` is how long that lasts. |
| Entries holding no audio at all | the slskd download dir | Deletes them, after offering every *real* album folder to beets first. |
| Import leftovers holding no audio | `.staging/<album_id>/` in the download dir | Deletes them. A successful import already deletes its own leftovers (cover art, `.nfo`, `.cue`, `.log` beets did not claim); this clears anything that clean-up missed. Never a folder with audio in it, and never one an in-flight import owns. |
| Empty directories slskd left behind | the slskd **incomplete** dir | Deletes them, with `rmdir` so a directory that is not actually empty cannot go. Off unless `[Slskd] incomplete_dir` is set — see [The incomplete dir](#the-incomplete-dir). |

The download dir is handled in two phases, and the split is the point.

**Salvage.** Every untracked album folder is offered to beets through exactly the
path a force import uses, so anything that can still reach your library does. An
album beets cannot confidently match is moved to `needs_review_dir` as always:
the review queue is yours and the reaper never touches it.

**Nothing is deleted on the strength of that attempt.** An album beets *refused*
is already out of the download dir by then. The only thing an attempt can leave
behind is a folder where the machinery **broke** — beets crashed, or a move
failed — and that is the "we could not try" case, not a verdict on the album.
Deleting on it would turn a missing `beet` binary into a judgement on every album
in the download dir. Those are left to be retried, exactly as a force import
leaves them.

**Residue.** What is actually reclaimed is entries with no audio in them: the
cue/log/jpg an import leaves once beets has moved the tracks out, and folders an
abandoned download left with nothing worth having. Nothing else in Soularr ever
looks at these again — `discover_untracked_folders` requires audio, on purpose,
so it never hands beets an empty folder — which is why they accumulate. They go
once older than `reap_min_age`.

#### The incomplete dir

slskd writes a partial transfer to `<incomplete>/<peer>/<remote folder>/` and
moves the finished file out to the download dir — but never removes the two
directories it made. They stay for ever, one pair per album the stack has ever
downloaded.

The reaper removes a directory there only when it holds **no files anywhere
beneath it** and is older than `reap_min_age`. Files are never touched at any
depth: an abandoned part-file is somebody's bytes whatever its age, and
reclaiming those is a different decision. The removal is **`rmdir`, not a
recursive delete**, so the OS itself refuses a directory that turns out to hold
something after all — slskd is writing into this tree the whole time a pass runs,
so "held no files when we looked" is a fact with a shelf life. The sweep is
depth-first and reads each directory's age *before* emptying it, so a peer
directory freed by its own children goes in the same pass rather than waiting
another retention window per level.

**It needs a bind mount and does nothing without one.** The incomplete dir is a
separate volume that the shipped compose gives only to slskd, so mount it into
Soularr as well and set `[Slskd] incomplete_dir` to the path *the Soularr
container* sees — not slskd's own `/app/incomplete`:

```yaml
  soularr:
    volumes:
      - ./slskd/incomplete:/incomplete   # the same host dir slskd is given
```

```ini
[Slskd]
incomplete_dir = /incomplete
```

Unset (the default) makes this sweep a silent no-op, so a stack without the mount
behaves exactly as before.

Both settings live in `[Maintenance]`; `reap_interval = 0` turns the whole thing
off. It runs in daemon mode only — a run-once process exits long before a pass is
due — on a worker thread, so a pass that takes hours never stalls the download
poll. Results land in `status.json` under `reaper`.

**What it refuses to do.** Every deletion goes through one guard that will not
remove a filesystem root, a mount point, any configured directory, or anything
*containing* one — `download_dir`, `processed_dir` and `needs_review_dir` share a
parent mount by design, so a target one level up would take all three. Beyond
that guard:

- An entry whose age cannot be read is **kept** and logged. An unreadable stat is
  not evidence that something is old.
- A directory that exists but cannot be listed is an **error**, never a clean
  "nothing to reap" — otherwise a permission problem looks identical to a tidy
  directory while it fills for ever.
- If the grab list cannot be read, the download sweep is **skipped entirely**. An
  unreadable journal is not an empty one, and reading it as empty would mean
  nothing is claimed — which is the premise that authorises deleting albums
  currently in flight.
- Deletions happen together at the end of the pass, behind **one re-confirmation**
  that slskd still holds no transfer for those folders and the journal still
  claims none of them. Discovery runs once at the top of a pass that can then last
  hours while the stack keeps claiming albums, so "nothing claimed this folder" is
  a fact with a shelf life — and slskd downloads into
  `<download_dir>/<remote folder basename>`, so a new album genuinely can land in
  the folder a stale one left behind. If that re-check cannot be made, nothing is
  deleted this pass.
- "This folder holds no audio" has to be something it **established**, not
  something it failed to disprove: a directory it could not list is an error and
  is kept, where reading the failure as "no audio" would make it a delete
  candidate.
- `.staging` — which holds no audio at its own top level, so it looks exactly
  like residue — and any configured directory nested inside the download dir are
  skipped *silently*, not refused, or a perfectly valid layout would carry a
  permanent error count.
- Both phases are skipped while a force import is running, since both sweeps work
  the same directory. The salvage phase is also skipped when `use_beets` is off:
  with no salvage available, no album folder may be touched. Residue still goes —
  it has no audio, so there was never anything in it to salvage.

The queue is visible remotely: `GET /api/stats` includes a `review_dir` section
listing the **live** contents of `needs_review_dir` (folder name, file/audio
counts, size, parked time) — re-scanned per request, so albums you resolve by
hand drop off on the next poll. The stats DB's `needs_review` outcomes remain as
history alongside it.

`review_dir.albums` is capped at `?limit=` (default 25); **`review_dir.total` is
the whole parked queue** and is the field to render a backlog count from — the
listing is only as deep as the caller asked for. Ordering is settled from folder
mtimes before any folder is walked, so a folder past the cap costs one
`getmtime` rather than a recursive walk of a whole album.

**Requirements & setup.**

- Set `processed_dir` **and** `needs_review_dir`; if either is missing Soularr logs
  an error and falls back to the built-in tagger.
- Mount a volume for `needs_review_dir` (e.g. `- /path/to/needs_review:/needs_review`).
- The beets config is baked into the image at `/app/beets/config.yaml` and seeded to
  `$BEETSDIR/config.yaml` (default `/data/beets`) on first boot — edit it there to
  change the `paths:` naming scheme, add plugins, etc. It is never overwritten once
  present, so your edits survive restarts and image upgrades.
- **Keep `[Import] beets_config_dir` and the container's `BEETSDIR` env in sync.**
  First-boot seeding writes to `BEETSDIR`, but Soularr runs `beet` against
  `beets_config_dir` (both default to `/data/beets`). If they differ, Soularr
  auto-seeds a *default* config into `beets_config_dir` so imports still work — but
  any edits you made at `BEETSDIR` (custom `paths:`, plugins) won't be the ones
  beets uses. Point both at the same dir so your edited config is the active one.
- beets writes its library db to `/data/musiclibrary.db` and an import log to
  `/data/beets-import.log`.

**Expectations.** MusicBrainz rate-limits to ~1 request/second and beets self-throttles,
so beets imports are noticeably slower than the instant built-in tagger — fine for a
background daemon, but a large backlog takes time to work through.

#### Import verdict telemetry

beets' import log tags every album it declines `skip`, which covers three very
different problems: it found no candidate at all, it found the right release and
rejected it over a track-count difference, or it found the right release and the
per-track distance was still too high. The `soularr_verdict` beets plugin
(`../tools/beets-plugs/soularr_verdict.py`) records what beets actually decided —
what it read from the files' tags, what candidates it found, each candidate's
distance and applied penalties — as one JSON line per album in
`<beets_config_dir>/verdicts.jsonl`. Every album is recorded, including the ones
that imported cleanly, because those are the denominator.

Read it back with:

    docker exec -it soularr import-missing --summary

which prints the auto-import rate and partitions the parked albums into
`no_candidates` / `track_count` / `distance` / `duplicate`, with each album's
best-candidate distance, data source and top penalties. It is read-only and never
invokes `beet`, so — unlike the interactive `import-missing` — it is safe to run
while Soularr is busy.

**Imported vs parked is decided by the log tag, not the verdict.** The plugin
listens on `import_task_choice`, which beets fires *before* it resolves
duplicates — so an album beets then refused as a duplicate is recorded
`action=apply, rec=strong` and looks like a clean import. Any album named in
`needs_review.log` was left unimported, whatever its verdict claims, and that is
what the rate counts. The `duplicate` class is reachable only through the tag.

Duplicates are excluded from the best-candidate data-source tally: they were
matched perfectly and refused for an unrelated reason, so counting them there
says nothing about metadata quality.

The file is rotated to `verdicts.jsonl.1` past 5 MB and one generation is kept.
The plugin changes no matching behaviour and never raises into an import.

**Existing installs need a one-time config edit.** `run.sh` seeds
`beets/config.yaml` into `BEETSDIR` on first boot and never overwrites it
afterwards, so a config seeded before this feature will not load the plugin. Add
both lines to `<beets_config_dir>/config.yaml`:

    pluginpath: [/app/beets/pluginpath]
    plugins: scrub deezer musicbrainz discogs duplicates soularr_verdict lyrics discard_weak indexedpaths filenametracks fromfilename fetchart embedart

Soularr checks this at the first beets import of each run and logs a WARNING
naming these exact lines when the plugin is not loaded.

#### Path lookups by index (`indexedpaths`)

Before adding an album, beets looks up every imported track's path in its library,
and its SQL for that can never use an index: each track is a full scan of the
library, while beets holds its only database lock. When the library is a copy of
the music server's (720k tracks), that is ~1.8s per track, measured on the music
server's own imports. The `indexedpaths` plugin
(`../tools/beets-plugs/indexedpaths.py`) rewrites beets' path query to the same meaning
in a form SQLite answers from an index, and creates `idx_items_path` whenever the
library opens. A copied-in library that already has an index on `path` keeps it.
It changes no matching behaviour, and if the index cannot be built it logs a
warning and beets carries on without it.

**Existing installs need a one-time config edit:** append `indexedpaths` to the
`plugins:` line of `<beets_config_dir>/config.yaml`. The config drift check names it
under "plugins the image loads but this config does not" until you do.

#### Track numbers from filenames (`filenametracks`)

When a download's tags carry no track number and no title, beets tells the tracks
apart by length alone, and any difference within `match.track_length_grace` (10s)
costs nothing. Tracks within 10s of each other are exact ties, so an album beets
identified correctly is imported with those tracks swapped (Maria McKee - High
Dive: 8 of 14 tracks, swapped in pairs). beets' own `fromfilename` reads
`01 - Title.flac` but not `Artist - Album - 01 - Title.flac`: it assigns those
tracks correctly but scores the album 51.5% instead of 82.4%, enough to park it.

The `filenametracks` plugin (`../tools/beets-plugs/filenametracks.py`) finds the track
number column shared by every filename in the album — after identical leading text,
such as nothing or `Artist - Album - ` — and fills only a track number of 0 and an
empty title (or one that is the whole filename). If any filename does not fit, or
two files in one folder share a number, it changes nothing. Real tags always win.

**Existing installs need a one-time config edit:** append
`filenametracks fromfilename`, in that order, to the `plugins:` line of
`<beets_config_dir>/config.yaml`. If `fromfilename` is already there, put
`filenametracks` before it: both run as each album starts, in list order, and
`fromfilename` leaves alone a title `filenametracks` has filled.

#### The peer's cover (`fetchart` + `embedart`)

`download_filter` keeps only the audio, so a peer's `cover.jpg` used to stay behind.
With `[Download Settings] download_artwork = True` (the default) Soularr also asks for
the matched folder's front cover:

- **Which image.** The one named `cover`, `front` or `folder` (the biggest of them),
  else the folder's only image. Never a back, inlay, tray, booklet, label or CD/disc
  scan, a resource fork, an empty file or one over 20 MB. A folder of several unnamed
  scans gets none: a guess embedded as the album's art is worse than no art. Names are
  read word by word, and the album's own title and artist words count for nothing
  ("Back to Black.jpg" is a candidate).
- **How it is fetched.** As an optional file in the audio's own slskd enqueue. The
  album is admitted on its audio alone: a cover slskd refuses, or lists late, never
  holds it up, and none is ever charged to the peer. The cover is kept as the album's
  `extras` in `grab_list.json`: tracked, so the untracked-transfer sweep leaves it
  alone (a parked album's too), but never polled for completion or retried. A cover
  slskd has not listed when the album is admitted is tracked by name, and its id is
  looked up when it is cancelled. A cover another album already tracks is not asked
  for.
- **At import.** Once the audio has staged and passed coverage and validation, a cover
  that has fully arrived (at the size the peer listed, or under slskd's
  `<name>_<ticks>` rename beside a leftover) is moved in as `cover.<ext>`. beets'
  `fetchart` (`sources: [filesystem]`, `cautious`, minwidth 300, `enforce_ratio: 5%`,
  maxwidth 1200) takes it and `embedart` (`ifempty`: files that carry art keep their
  own) embeds it. A cover still downloading is left out and its transfer cancelled
  after the import.
- **Docker:** rebuild the image (it needs Pillow for fetchart's size checks).

**Existing installs need a one-time config edit:** append `fetchart embedart` to the
`plugins:` line of `<beets_config_dir>/config.yaml` and copy the `fetchart:` and
`embedart:` blocks from the image's `/app/beets/config.yaml`. The config drift check
names the plugins until you do. To turn the download off, set
`download_artwork = False`.

---

## Running more than one stack

Soulseek permits one live session per account, and peer diversity is bounded by your
exit IP -- so the way to download faster is more stacks, not more threads. A **stack**
is one slskd + one Soularr + one media tree, with its own Soulseek account and its own
`worker_name`, all pointed at the same Seekr.

Seekr hands work out by **claim**: each stack leases only what it can start now, and
Seekr never leases the same album to two stacks. A lease is renewed while the stack is
working and expires if it goes quiet, so an album whose stack dies returns to the pool
still wanted.

**[DEPLOY.md](DEPLOY.md) is the runbook** for standing a stack up and taking one down.

### Joining the fleet

A stack **registers itself**. Set `[Seekr] advertise_url` to the address Seekr should dial
this stack at, and it checks in on startup, re-asserts every 300 seconds, and checks out on
a clean shutdown. There is no operator registration step.

The address is **stated, never inferred**: Docker rewrites every request's source IP to the
bridge gateway, so Seekr cannot work it out from the connection — every stack would
register at one unreachable address and the fan-out would collapse onto a host that is none
of them. It is bounded to the tailnet (`100.64.0.0/10`) unless Seekr's
`SEEKR_CHECKIN_HOST_ALLOWLIST` widens it.

Leave `advertise_url` **unset** for a single-stack deployment: the stack then behaves
exactly as it did before this feature. When it *is* set, a stack that has not joined reads
nothing and claims nothing until it does — and says so, with a countdown, in its own log.

A registration Seekr **refuses** (any 4xx — a name another installation holds, an
out-of-bounds `advertise_url`, a malformed host key) is fatal: the stack logs the reason and
the fix, stops, and exits non-zero. A Seekr it merely cannot *reach* is transient and
retried with backoff, because exiting on that would crash-loop the whole fleet on one
routine Seekr restart.

`[Seekr] ssh_host_key_fingerprint` is declared here and passed to Seekr at check-in purely
so the PN pipeline can pin this machine's identity before it gathers from `processed_dir`.
**Soularr never uses it** — PN never talks to a stack directly, and a stack must never be
able to push anything at the PN box.

### Five things must never be shared between stacks

Each fails silently.

| Shared by mistake | What happens |
|---|---|
| The Soulseek account | One live session per username: each stack's login disconnects the other and both flap. |
| The media tree | Each stack imports the other's half-finished albums. |
| Soularr's `/data` | The verification beets library and its lock are per-stack by design; sharing re-introduces the cross-host lock. |
| `worker_name` | Two stacks renew and release each other's claims, so each keeps losing albums it is still downloading. Caught: the second stack is refused with a 409 naming both installations, and exits. |
| The `instance_id` file — i.e. a **copied `/data`** used to seed a new stack | Seekr reads two stacks presenting one instance id as *one stack that keeps moving*: the row's `base_url` flaps between them on every re-assert, no error is raised, and the fan-out reaches whichever checked in last. **Not** caught at runtime — it is indistinguishable from the legitimate address change the collision rule exists to permit. Delete the duplicate `instance_id` and restart; it generates its own. |

A paused stack -- whether an operator paused it or the disk-headroom gate did -- stops
claiming and hands back everything it has not started, so the queue stays available to
the stacks that can work it. See **Disk headroom** under [Daemon Mode](#daemon-mode).
A paused, disabled or disk-gated stack is still **gathered from** by the PN pipeline: none
of those stop it downloading, so it still holds completed albums only PN can move.

### Overflow offload (`[Offload]`)

While the disk-headroom pause is set, Soularr moves **just enough** of `processed_dir`
(the stack's `completed/`) to an SFTP storage box to reach `disk_resume_gb + margin_gb`:
newest albums first, at most `max_gb_per_pass` per pass, whole top-level folders only (PN
never splits an artist, and neither does this). PN gathers from the box too, but only once
the stacks themselves cannot fill a batch. Off unless `sftp_host` is set and `enabled = true`.

**How it stays out of PN's way.** A folder is *claimed by rename* into
`completed/.pn-offload/<id>/` before anything is copied — the same trick PN's own claims
use, so exactly one of the two gets it (PN records the loser as `lost` and refills). rclone
**copies** it to the box's hidden `.pn-incoming/`, and a small script piped over ssh then
makes each album visible with one rename. The local copy is deleted only after that. A
failure before the box has it returns the folder to `completed/` at once; a folder that is
half-published on the box is finished on the next pass, never returned.

**Requirements** — offloading stays OFF, with an `offload is OFF: <reason>` line, until all hold:

- `[Download Settings] disk_headroom_gb` > 0 (nothing else starts a pass);
- the stack has joined the fleet (`[Seekr] advertise_url`) and Seekr **acknowledged the box**
  at check-in (an older Seekr cannot, so upgrade Seekr first);
- `processed_dir` and `download_dir` are on **one device** (else freeing one does not move
  the free space the gate measures);
- the key in `known_hosts_file` matches `host_key_fingerprint`.

**Setting up a storage box:**

1. A login user with **bash 4+, GNU coreutils and findutils** (`find -printf`, `stat -c`,
   `mv -T`) and **python3**, and the overflow `path` created under it, on one filesystem.
   **Nothing is installed there** — no Docker, no daemon: Soularr pipes its helper over
   `ssh … bash -s`. A restricted "jailshell" hosting login is fine if it has those tools.
   Check a box before configuring anything:
   `ssh -p <port> <user>@<box> bash -s -- probe <path> < soularr/soularr/offload_helper.sh`
   must end `OFFLOAD_OK`, and its `INFO effective free` line must match the account's plan, not
   the host's disk. Soularr runs the same probe before its first pass and stays off
   (`offload is OFF: box probe: …`) until it passes.
2. Its `authorized_keys` holds **this stack's** public key (for rclone and ssh) and **each PN
   pipeline's** public key (PN gathers with its own key). Each PN pipeline must also **list
   the box** in its `OverflowBoxes`, with host, user and path exactly as they appear here.
   PN gathers from no box it has not been told about (`tools/pn-pipeline/README.md` →
   *Overflow storage boxes*).
3. Mount the private key and a `known_hosts` file into the container, e.g. `/data/offload/`,
   and point `sftp_key_file` / `known_hosts_file` at them. Build `known_hosts` with
   `ssh-keyscan -p <port> <box>` **without `-t`**, so it holds every key type the box
   offers: rclone's Go ssh negotiates its own preferred type and fails with
   `knownhosts: key mismatch` if that type is missing. Check the keys against the box.
   The key file must be mode 600 (OpenSSH refuses a readable one).
4. `host_key_fingerprint` is the same key in WinSCP form, for PN: run
   `pn-pipeline.ps1 scan-hostkey -SshHost <box>` and paste the value, with no quotes
   (`ssh-ed25519 255 <digest>`, no `SHA256:` before the digest).
   PN's WinSCP also needs its private key as a `.ppk`: convert it with
   `WinSCP.com /keygen <key> /output=<key>.ppk`.
5. Run PN's `verify-claims.ps1` against the box before anything depends on it.

**A full box.** Below `remote_min_free_gb` free, the stack stops offloading and waits to be
drained normally; a box may stay full. When several stacks **share** a box, raise it to at
least (stacks sharing it) × `max_gb_per_pass`, because each checks free space on its own.

**Capacity is the account's quota.** On a hosting account, `df` and SFTP report the host's
whole shared filesystem (tens of TB) while the account may hold a few hundred GB. The helper
reads the account's user and group disk quota (python3, `quotactl_fd`) and uses the smaller
of that and the filesystem's free space. `remote_min_free_gb` is measured against that figure. When the quota cannot be read, the helper
refuses to answer rather than guess:
- at startup, Soularr stays off (`offload is OFF: box probe: …`);
- later, the pass reports `unreachable`, with the reason in the detail.

A box that is itself a Docker container refuses the quota call (`EPERM`, seccomp). Run such
a box with `seccomp:unconfined`, or use a box that is not a container. **Check any
containerised box by hand.** Some sandboxes answer the quota call with `ENOSYS` rather than
`EPERM`, and on a 5.14+ kernel the helper cannot tell that from a filesystem with no quota
support. It then reports `quota … none (ENOSYS …)` and uses the host's free space. So on such
a box, confirm that the probe's `INFO effective free` matches the account's plan.

**Retiring a box.** Set `enabled = false` and **keep the connection keys**: the stack keeps
declaring the box to Seekr, so PN keeps draining it. Deleting the keys (or forgetting the
worker row in Seekr) strands whatever the box still holds.

**Changing `path` or `worker_name` strands work too.** Neither setting is moved for you:
- **`path`.** The next check-in declares only the new path, so PN stops draining the old
  one, and whatever is still there stays on the box. First set `enabled = false` and wait
  until the panel shows the box holding nothing. Then change `path`, and update
  `OverflowBoxes` in every PN pipeline to match.
- **`worker_name`.** Incoming copies on the box are named `<worker_name>+…`, and the
  stale-copy sweep only removes those carrying the current name. Copies under the old name
  stay under `<path>/.pn-incoming/` until someone removes them. Before renaming, let any
  `offload stuck` claim finish. Afterwards, delete `.pn-incoming/<old name>+*` on the box by
  hand. The old worker row stays in Seekr as departed, still declaring the box, so PN keeps
  draining what that stack moved there.

**On the panel.** Each stack's row adds `offloading x/yGB`, `overflow full`,
`overflow unreachable`, `offload stuck: …` or `offload off: …`, and the page shows the
**overflow backlog** — albums on storage boxes, summed over distinct boxes. Those albums are
neither wanted nor owned yet: **a wanted-list batch is done only when the stacks are idle and
the overflow backlog is 0**. Load the next batch before that and the in-transit albums are
downloaded again.

### Simple offload (`[Offload] mode = rclone`)

The alternative to everything above, for a box that allows **SFTP only** (a chroot with no
shell) and that **no PN pipeline gathers from**: you process what lands there by hand.

**PN leaves the stack itself alone too.** At check-in the stack tells Seekr its mode, and
PN gathers only from stacks in `mode = pn` (a stack whose Soularr predates this counts as
`pn`). A mistyped mode is sent as `pn`, so the stack keeps running and PN keeps gathering
from it. A batch PN already had in flight from the stack when it switched still finishes
there; no new batch takes from it. What PN leaves behind on the stack is never moved by the
offload, so the stack checks hourly and logs it, again only when the count changes:
- albums in `processed_dir/.pn-claim/` whose batch folder PN has not touched for a day. A
  batch can still be in flight after that -- a stopped, drained or disabled watcher, or a PN
  that cannot reach the stack, resumes it later -- so first check that no PN batch is in
  flight. Then each `a<N>` folder there is one album; move it back to the path in its
  `a<N>.rel` file, under `processed_dir`, and the next move takes it;
- albums PN could not pull, in `processed_dir/.pn-failed/`. PN expires these only on a stack
  it gathers from: delete them, or move one back the same way.

While the disk-headroom pause is set, Soularr runs **one `rclone move`** that empties
`processed_dir` into `path` on the box. Downloads stay paused until that move has finished,
even once enough space is free to resume (rclone frees space file by file, so the resume
threshold is reached long before it is done). `Artist/Album` on the stack
lands as `Artist/Album` under `path`, merging into artist folders already there. rclone
deletes each local file only after that file has arrived. Nothing is installed on the box,
nothing is declared to Seekr, and there is no overflow backlog.

```ini
[Offload]
mode = rclone
enabled = true
sftp_host = box.example.net
sftp_port = 22
sftp_user = uploader
sftp_key_file = /data/offload/id_rsa
known_hosts_file = /data/offload/known_hosts
path = /upload/downloader2
```

- **Each stack gets its own `path`**, an absolute path as the chroot sees it.
- `known_hosts_file` must hold every host key the box offers:
  `ssh-keyscan -p <port> <box>` with no `-t`. The key file must be mode 600 and owned by the
  container's user. `host_key_fingerprint`, `margin_gb` and `max_gb_per_pass` are not used.
- **A full box.** Before it claims anything, and again before each batch, Soularr reads the
  box's free space with `rclone about`. That uses the SFTP server's `statvfs@openssh.com`
  extension, which OpenSSH answers on Linux and on Windows (Win32-OpenSSH) alike and which
  needs no shell on the box. Only as many top-level entries as fit above
  `remote_min_free_gb` are claimed; the rest stay in `processed_dir`, and a claimed batch that
  no longer fits waits. The panel then shows `overflow full (<n>GB free on the box)`, and the
  next try is `retry_interval` later. Downloads stay paused while a claimed batch waits. If
  the free space cannot be read, nothing moves and the panel shows `overflow unreachable`,
  with rclone's reason in Soularr's log. `remote_min_free_gb = 0` turns the check off, for a
  box that cannot answer it. Two stacks sharing one box each see the same free space, so
  keep `remote_min_free_gb` above what one move can take.
- It refuses to run, showing `offload off: <reason>`, when a setting above is missing,
  `disk_headroom_gb` is 0, or `processed_dir` and `download_dir` are on different devices.
- **How it moves.** While the pause is set, every top-level entry of `processed_dir` is first
  renamed into `processed_dir/.pn-rclone/<batch>/`. This happens under the import lock, so an
  album being published never ends up half in, half out. rclone then moves that batch. Hidden
  entries and symlinks are never moved.
- **Failure or restart.** If rclone fails or the stack stops mid-move, what arrived is gone
  locally and the rest stays in `.pn-rclone/`. Leftovers are moved first on the next run,
  and a batch that keeps failing does not hold back the ones after it. After a failure the
  next try is `retry_interval` after the failed move ENDED. Downloads stay paused while
  anything is left in `.pn-rclone/`, so a move that keeps failing (`offload stuck`) keeps the
  stack paused until it is fixed. A config that turns offload off (`offload off: …`) does not
  hold the pause. Leftovers go even if the disk is
  no longer short or `enabled = false`; such a run takes no new albums. With `sftp_host`
  removed they cannot go anywhere, and the panel says `offload off: … batch(es) of albums
  wait in …`. A file half-uploaded by an interrupted move is replaced on the next run.
- **Names the box refuses.** A Windows box (Win32-OpenSSH) answers `SSH_FX_BAD_MESSAGE` for a
  name Windows cannot hold (`< > : " \ | ? *`, a trailing dot or space, `CON`, `NUL`, …) or a
  path too long. "Too long" is measured in UTF-8 **bytes** of the SFTP path, about 260, not in
  characters: a Japanese character is 3 bytes, so a 135-character path was refused at 263
  bytes. A slightly shorter path, presumably because the box's own chroot folder counts
  too, comes back as the catch-all `SSH_FX_FAILURE` instead: a 249-character and a
  119-character path were refused, both 251 bytes. Because that code can mean anything, it
  only counts on a path of at least 200 bytes. Either code counts only when rclone failed
  to *create* the file or a folder above it, never for a failed write. Soularr then renames on the stack and tries the batch
  again at once, one step per round:
  1. every name Windows cannot hold is made Windows-safe (each bad character becomes `_`,
     trailing dots and spaces go);
  2. a long file name is cut to 40 bytes plus its extension (40 Latin characters, 13
     Japanese ones);
  3. the longest folder over 40 bytes that the box does not have yet is cut to 40.
     Only one the box does not have: if it is there, some of the album already is, and
     renaming it would split the album across two folders. A folder rclone could not create
     is never on the box, so a too-long album folder is always fixed;
  4. the file becomes its track number plus a short hash.

  A rename never overwrites, here or on the box: a name already taken gets ` (2)`. Each
  rename is logged. Tags are not touched, so the title is still in the file. A path refused
  after every step is left as it is, and the stack shows `offload stuck`.
- **rclone's log.** rclone writes each file it copies and deletes, a progress line every
  minute, and every error to `<var_dir>/rclone-offload.log` (`/data/rclone-offload.log` in
  the image) as it runs. Past 20 MB it is renamed to `rclone-offload.log.1` before the next
  run. A failed run's ERROR lines are copied into Soularr's own log as `rclone: …`, and the
  panel shows the first one.
- **Overwrites.** If the box already has a file at the same path with a different size or
  date, the stack's copy replaces it. Identical files are just removed locally. rclone
  checks by size and date, not checksum: the box has no shell to run one.
- **Switching modes.** Each mode ignores the other's hidden folder. Before switching from
  `pn`, let any `offload stuck` claim in `.pn-offload/` finish. Before switching back to `pn`,
  make sure `.pn-rclone/` is empty.
- **Don't take files off the box while a move is running.** On the panel the stack's row
  reads `offloading x/yGB` while it runs, and `offload stuck: <rclone's error>` after a
  failure.

---

## Daemon Mode

Run with `--daemon` (or set `DAEMON_MODE=true`) for a long-lived process:

```sh
python -m soularr --daemon
```

In Docker this is the recommended mode. Set `DAEMON_MODE=true` in the container environment; `run.sh` will exec the daemon instead of the sleep loop. `tini -g` forwards `SIGTERM` for a graceful shutdown — in-flight imports are joined and remaining downloads stay in SLSKD to resume at the next start.

**Discrete cycles (default):** Soularr fetches all wanted albums, searches and enqueues them, monitors downloads to completion, then sleeps for `daemon_poll_interval` seconds before repeating.

**Continuous/windowed mode (optional):** Set `max_active_albums` (or the split `max_transferring_albums` + `max_admitted_albums`) to a positive value. Soularr then admits albums incrementally — keeping the window full as slots free — and runs one continuous monitor loop. With `wanted_refresh_interval > 0`, a background thread re-fetches the Seekr wanted list and merges new albums into the live backlog as they become wanted. Each refresh also resolves failures from earlier in the stream that are still wanted: albums past the give-up thresholds are removed from the wanted list right then, and the rest are re-queued for retry — the continuous equivalent of the discrete mode's "retried next run".

**Disk headroom (optional):** Set `[Download Settings] disk_headroom_gb` to stop Soularr filling the volume its downloads land in. Once free space on the `[Slskd] download_dir` volume falls to that many GB, admission of new albums is suspended exactly as an operator pause does it: transfers already in flight finish and import normally, the wanted list is untouched, and nothing is failed or removed. Admission resumes by itself once free space is back up to `disk_resume_gb`.

**Size the headroom against the download window, not the disk.** The gate stops *admission*; albums already admitted keep writing into the headroom until they finish, and there can be up to `max_admitted_albums` of them. With a ceiling of 50 and ~500MB albums, roughly 25GB can still land after the gate trips — so a 10GB headroom slows a disk filling without preventing it. A headroom of at least `max_admitted_albums × your average album size` is what actually holds the line, and `disk_resume_gb` should sit comfortably above *that*, or the first album admitted on resume trips the gate straight back.

Set `disk_resume_gb` **higher** than `disk_headroom_gb` — the gap is a hysteresis band, and it is why there are two settings rather than one. With a single threshold a disk sitting at the floor flaps admission on and off every poll, each newly admitted album pushing it back under and each completed import lifting it back over. A `disk_resume_gb` below `disk_headroom_gb` is clamped up to it.

A disk pause survives a restart: it is recorded in `disk_pause.json`, so a daemon restarted while free space is still between the two thresholds comes back paused and waits for `disk_resume_gb`, as it would have without the restart.

**In a fleet, a paused stack stops claiming and gives back what it has not started.** While either pause is in effect this stack asks Seekr for no new albums, and it returns the ones it is sitting on: everything still queued in its backlog, plus any album admitted to slskd that has not transferred a byte (whose slskd transfers are cancelled as it goes). What stays is what is actually moving — an album being searched or enqueued, one downloading or stalled, and one importing. Nothing returned is failed, un-wanted, denylisted or counted against a retry: only that this stack stopped working, which says nothing about the album. When admission resumes, the wanted-list refresher is woken to re-claim immediately rather than idling until its next interval.

The gate is independent of the operator's pause: freeing space never resumes a downloader you paused deliberately, and pressing **Resume** never admits into a disk still below its floor. While it is engaged, `status.json` reports `pause_reason` (`disk`, or `operator+disk` if you also paused it) and `disk_free_gb`, plus `offload_hold: true` while the pause is kept only for an unfinished `mode = rclone` offload, and Seekr's downloader panel says so in place of the plain "Paused". A volume that cannot be measured at all — a path that does not exist in the container, an unmounted volume — fails **open**: the gate logs and keeps admitting rather than silently wedging the pipeline.

**Hot reload:** The daemon re-reads `config.ini` whenever it detects a change on disk. Settings that are **not** hot-reloaded and require a container restart: SLSKD connection parameters (`host_url`, `api_key`, `url_base`, `timeout`), `max_concurrent_fetches`, and logging.

**Docker health check:** When running with `DAEMON_MODE=true`, the Dockerfile includes a commented-out `HEALTHCHECK` that marks the container unhealthy if the daemon heartbeat in `status.json` goes stale. Uncomment it and set the staleness threshold to ~2× your `daemon_poll_interval`:

```dockerfile
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD python -c "import json,time,sys; d=json.load(open('/data/status.json')); sys.exit(0 if time.time()-d.get('heartbeat',0) < 600 else 1)"
```

---

## API Server

A lightweight HTTP API for Seekr to consume metrics and drive daemon control. Served on **port 8265**, enabled by default in Docker (`API_ENABLED=true`). To disable: set `API_ENABLED=false`.

Launch directly (outside Docker):

```sh
python -m soularr.api --config-dir /data --var-dir /data
```

**Endpoints:**

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/status` | open | Daemon heartbeat, state, and window counts |
| `GET` | `/api/queue` | key¹ | Live per-album download state (**new in this version**) |
| `GET` | `/api/stats` | key¹ | Stats DB overview — windowed totals plus `quality`, `peers`, `runs` (the per-run history, including the in-progress run), `imports`, `review` and `failures`. Takes `?window=` and `?limit=` (see below). Requires `enable_stats = true`; reports `exists: false` with empty sections when the DB isn't there, rather than erroring. |
| `GET` | `/stream` | key¹ | Live SSE tail of `soularr.log` |
| `POST` | `/api/run` | key | Trigger an immediate cycle |
| `POST` | `/api/pause` | key | Suspend admission of new albums |
| `POST` | `/api/stop` | key | Pause, and first cancel everything in progress: in-flight downloads are cancelled in slskd with their partial files deleted, and their claims released. Imports beets has already started finish. Nothing is failed or un-wanted. `/api/resume` resumes |
| `POST` | `/api/resume` | key | Resume admission |

¹ **key when one is configured, open when one is not.** These read endpoints
require a matching `X-API-Key` whenever `[API] api_key` is set, and are open
when it is not — no key configured means no secret to enforce. `/api/status` is
the exception and is always open: it carries only counts and a heartbeat, which
is what makes it usable as a health probe. The mutating endpoints marked `key`
are refused outright when no key is configured, unless
`allow_unauthenticated_control` opts in. (Earlier revisions of this table described `/api/stats` and `/stream` as
open; that has not been true since they were gated, and `/api/queue` is gated
for the same reason — it carries artist and album titles.)

**`GET /api/stats` query params.** `?window=` (`24h`/`7d`/`30d`/`all`, default
`7d`) scopes the *aggregate* panels — totals, `quality`, `peers`. `?limit=`
(1–250, default 25) sets how many rows the *recent* lists carry: `imports`,
`review`, `failures` and `review_dir.albums`, which are deliberately one knob
because they are four views of one recent-history depth. `runs` has its own
fixed depth and neither param touches it. Both params are clamped and defaulted
rather than validated — a junk value never fails the fetch — so a consumer need
not sanitise what it forwards, and an older Soularr that ignores `?limit=`
simply serves the default 25.

**`GET /api/queue`** — the live per-album queue snapshot, for a consumer that wants to
show *which* album is doing what rather than only how many are admitted. The daemon
writes it once per poll cycle; the API server only reads the file, so it is cheap and
never touches daemon internals.

```json
{
  "exists": true,
  "updated_at": "2026-07-30T12:00:00+00:00",
  "albums": [
    {"album_id": 4211, "artist": "Radiohead", "title": "Kid A",
     "state": "downloading", "files": 10,
     "bytes_done": 51200, "bytes_total": 402653184}
  ]
}
```

- `album_id` is the **Seekr album id** — the same id Soularr is handed in the wanted
  list and posts back when it clears an album — so a consumer joins on an id and needs
  no name matching.
- `state` is `not_started`, `downloading`, `stalled`, or `null` when the album's state
  is genuinely unknown this cycle (its slskd status could not be read, or its import is
  in flight). Treat any unrecognised value as "waiting" rather than an error; more
  states may be added.
- `{"exists": false}` means no daemon has written a snapshot yet (run-once mode, or no
  poll cycle has completed). It is a normal state, not an error.
- **Consumers must treat a `404` as "older Soularr" and degrade** — show their own
  records without live state rather than reporting a failure. This endpoint was
  introduced in this version and earlier releases do not have it.
- **`updated_at` is the snapshot's age, and consumers must check it.** The daemon
  writes this file and the API server only serves it, so a daemon that has died or
  wedged leaves the last snapshot being served indefinitely — the endpoint keeps
  answering `200` with `exists: true` and stale contents. Treat a snapshot older than
  roughly three poll intervals as unusable and show no live state, rather than
  reporting a transfer that stopped hours ago as current.

**Authentication:** `/api/status` is always open. The other read endpoints
(`/api/queue`, `/api/stats`, `/stream`) require an `X-API-Key` header matching
`[API] api_key` (or the `SOULARR_API_KEY` env var) whenever one is configured, and are
open when one is not. Mutating endpoints require the key and are refused when none is
set, unless `allow_unauthenticated_control = true`. Expose the API server only on a
trusted network or tailnet.

---

## Reloading Configuration

**Run-once mode:** Each `SCRIPT_INTERVAL` cycle spawns a fresh `python -m soularr` process that reads `config.ini` from disk on startup. Config changes take effect on the next cycle automatically.

**Daemon mode:** `config.ini` is hot-reloaded whenever its mtime changes. A write that happens mid-cycle is picked up at the start of the next cycle. Settings that are **not** hot-reloaded (require a restart): SLSKD connection parameters (`host_url`, `api_key`, `url_base`, `timeout`), `max_concurrent_fetches`, and logging.

In either mode, `SCRIPT_INTERVAL` and any `${VAR}` interpolations inside `config.ini` are fixed at container start — they come from the container's environment, which is frozen until restart. If you need a value to be tunable without a restart, set it as a literal in `config.ini` rather than via an environment variable.

---

## Runtime Files

All written to `--var-dir` (`/data` in Docker, otherwise the working directory).

| File | Purpose |
|---|---|
| `grab_list.json` | In-progress downloads. Persisted every poll cycle and resumed on restart. |
| `folder_cache.json` | Cached peer directory listings. Entries expire per `folder_cache_ttl_hours` and are capped at `folder_cache_max_folders`. |
| `rejected_users.txt` | Users auto-blocked after exceeding `max_user_rejections`, one `username<TAB>banned_at` line each. Loaded on startup and merged with `ignored_users` from config; bans older than `rejection_ban_decay_hours` are ignored. Delete a line to release a peer early. |
| `rejections.json` | Per-user rejection timestamps backing `max_user_rejections` / `rejection_decay_hours`. Entries age out automatically. |
| `corrupt_users.txt` | Peers auto-blocked after `max_user_corruptions` corrupt downloads, one `username<TAB>banned_at` line each; merged into `ignored_users` until `corruption_ban_decay_hours` pass. Delete a line to release a peer early. |
| `corruptions.json` | Per-user corrupt-download timestamps backing `max_user_corruptions` / `corruption_decay_hours`. Entries age out automatically. |
| `search_denylist.json` | Albums with too many search failures. Only consulted when `enable_search_denylist = true`. Entries age out after `denylist_decay_hours`. |
| `download_blocklist.json` | Per-(album, peer) failed-transfer counts. Written when `enable_download_blocklist = true`. A peer is blocked for an album once it reaches `max_peer_download_failures` failures; blocks age out after `download_block_decay_hours`. |
| `failure_list.txt` | Albums that failed in the most recent run. Written when `remove_wanted_on_failure = true`. Reset at the start of each process invocation. |
| `instance_id` | This installation's stable fleet id, created on first start. Written only when `[Seekr] advertise_url` is set. It is how Seekr tells "the same stack coming back" (accept the new address) from "a different stack taking the name" (refuse). **Never copy it to another stack** — see [Running more than one stack](#running-more-than-one-stack). A discriminator, not a secret: Seekr withholds it from `GET /downloader/workers`. |
| `.soularr.lock` | Prevents concurrent runs. Stores the owning PID; a lock left by a crashed process is detected as stale and replaced automatically. Not used in Docker daemon mode. |
| `soularr.log` | Persistent rotating log file (~5 MB, 3 backups). Written alongside console output on every run. Location overridable via `[Logging] filename`. Tailed by the API server via `/stream`. |
| `stats.db` | SQLite statistics database. Only written when `enable_stats = true`. Served by the API server via `/api/stats`. |
| `status.json` | Daemon heartbeat and live window counts. Written only in daemon mode; read by the API server via `/api/status` and the optional Docker health check. |
| `queue.json` | Live per-album download state, rewritten every poll cycle. Written only in daemon mode; read by the API server via `/api/queue`. Kept separate from `status.json` so the frequent health poll stays cheap while this list grows with the admitted window. |
| `control.json` | Daemon control commands (pause/resume/run-now). Written by the API server; read by the daemon at the top of each cycle and each poll. |
| `disk_pause.json` | Whether the disk-headroom gate has admission paused, so the pause survives a restart inside the resume band. Written by the gate on each pause/resume. |
| `beets/config.yaml` | Beets configuration (only with `[Import] use_beets = true`). Seeded from the image on first boot; edit in place. Path set by `[Import] beets_config_dir` / `BEETSDIR` (default `/data/beets`). |
| `musiclibrary.db` | Beets library database. Only written when `use_beets = true`. Part of the backup surface. |
| `beets-import.log` | Beets import log. Only written when `use_beets = true`. |
| `dupes/` | Surplus audio the pre-import staging guard removed from staged albums, one subfolder per album, and the files untracked slskd transfers left behind (`[Download Settings] residue_action = quarantine`). Moved rather than deleted, then cleared by the [storage reaper](#storage-reaper) once older than `reap_min_age`. Path set by `[Import] dupe_quarantine_dir` (default `/data/dupes`); set that empty to disable removal. |
| `beets/needs_review.log` | The needs-review queue index: one line per album beets left unimported (`skip` / `duplicate` / error), written via `beet -l`. Read by `import-missing`. Soularr never prunes it — **you** delete it when a review session is done. |
| `beets/needs_review.progress.json` | Which albums a review session has already offered, by folder name. Written by `import-missing` on every run; read only under `import-missing --resume`. Delete it to walk the queue from the top again. |
| `beets/verdicts.jsonl` | Import verdict telemetry: one JSON line per album beets decided on, written by the `soularr_verdict` plugin. Only written when `use_beets = true`. Rotated to `verdicts.jsonl.1` past 5 MB, one generation kept. Read by `import-missing --summary`. |

---

## Troubleshooting

### An album keeps being re-searched and re-downloaded every run

The download blocklist blocks a peer for an album only after `max_peer_download_failures` failed transfers (default 3), and the album-level give-up backstop (`max_download_failures`) only triggers once downloads have failed from that many *distinct blocked peers*. If an album has only one seeder and that peer keeps failing, the distinct-peer threshold is never reached, so the album is re-searched and re-attempted every cycle until the block ages out after `download_block_decay_hours` (default 30 days). This is intentional — wasted work rather than data loss. To stop the retries sooner, lower `download_block_decay_hours`, or set `enable_download_blocklist = false` to fall back to the legacy search-denylist behaviour.

If you set `download_block_decay_hours = 0` (never expire), `download_blocklist.json` grows with every distinct album+peer failure and is never pruned by success. Keep decay enabled unless you have a specific reason not to.

A second cause looks similar but logs differently. If you see `Coverage check failed for … only N of the release's M track(s) were grabbed`, the album downloaded fine but the peer's folder didn't hold the whole release, so it was rolled back and sent for re-search rather than handed to the tagger short (see [Import backend (beets)](#import-backend-beets)). The supplying peer is blocked for that album — at the full threshold when one peer supplied it, since that folder will be short every time; one ordinary failure each when several did, because which disc fell short isn't knowable. An album whose only seeders all have partial copies will cycle until the blocks age out, the same trade as above.

### The first cycle always fails when starting fresh

SLSKD needs time to start up and become reachable (~20–30 s in Docker). In daemon mode, `slskd_startup_timeout` (default 300 s) tells Soularr to wait for SLSKD to become healthy before starting the first cycle. In run-once mode, if the container scheduling brings Soularr up before SLSKD is ready, the first cycle will fail; the next cycle will succeed once SLSKD is healthy.

### Downloads are being enqueued but nothing transfers

Check that `download_dir` in `config.ini` matches the path SLSKD writes to inside the container, and that the same host path is mounted into the Soularr container at the same location. Soularr reads completed files from `download_dir` directly to stage them for import — a path mismatch means it can never find them.

### Config changes aren't being picked up

In daemon mode, a hot reload fires when `config.ini`'s mtime changes. If you're editing the file via an external editor, make sure the editor saves in-place rather than truncate+recreate (which may leave a briefly-empty file that the reload rejects). Check the log for a `Reloaded config.ini after on-disk change.` line to confirm the reload landed.

### `use_beets = true` but albums are still tagged with the built-in tagger

beets requires **both** `[Slskd] processed_dir` and `[Import] needs_review_dir` to be set — otherwise it would have nowhere to file matched or unmatched albums. When either is missing, Soularr logs `use_beets is on but … not set; falling back to the legacy music_tag import path.` and uses the built-in tagger. Set both paths (and mount a volume for `needs_review_dir`) and the beets path will engage. Also confirm `beet` is installed in the image — a missing binary surfaces as repeated import failures in the log, and those albums stay journaled for retry rather than being mis-tagged.
