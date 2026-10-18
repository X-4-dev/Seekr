#!/usr/bin/env python
"""
Soularr package.

soularr.py was split into focused submodules (matching, search, monitor, ...) for
readability, but the program still uses a single shared namespace: this package.
All configuration and mutable runtime state lives here as module-level globals,
and every submodule references shared state and cross-module functions as
`soularr.<name>` (resolved at call time). That keeps the existing test suite —
which reads/patches `soularr.<name>` — working unchanged after the split.

`__init__` therefore: (1) imports the shared third-party modules so `soularr.time`,
`soularr.requests`, etc. exist for patching; (2) declares every global; then
(3) re-exports each submodule's public API (plus the private `_`-prefixed names
that other modules call as `soularr._name`).
"""
import logging
import os
import threading

# Shared third-party/stdlib modules are exposed as attributes of this package so
# the rest of the code (and the tests) can reference/patch soularr.time.sleep,
# soularr.requests.get, soularr.music_tag.load_file, soularr.slskd_api.SlskdClient.
import time  # noqa: F401
import subprocess  # noqa: F401
import requests  # noqa: F401
import music_tag  # noqa: F401
import slskd_api  # noqa: F401

from soularr.slskd_client import _SlskdClientProxy

# === API Clients & Logging ===
# Thread-local proxy: each thread gets its own SlskdClient/Session so parallel
# search and match workers don't share a non-thread-safe requests.Session.
slskd = _SlskdClientProxy()
config = None
logger = logging.getLogger("soularr")

# === Configuration Constants ===
slskd_api_key = None
slskd_download_dir = None
# Optional. slskd's own incomplete dir, as seen FROM THIS CONTAINER — it is a
# separate volume from the download dir and is not mounted into Soularr unless
# the operator adds it. slskd leaves the <peer>/<remote folder> directories it
# made behind once a transfer completes and never removes them, so the reaper
# sweeps the empty ones. None = not mounted, and the sweep is a no-op.
slskd_incomplete_dir = None
# Optional. When set, a fully downloaded, validated, and tagged album folder is
# moved out of slskd_download_dir into this directory as the final import step,
# so it's clear which albums have been completely processed. None = leave the
# finished album in slskd_download_dir (original behaviour).
processed_dir = None
# === [Import] audio validation (soularr/audio_check.py) ===
# off / log / enforce. log: check every staged audio file and record verdicts in
# <beets_config_dir>/audio_validation.jsonl, changing no outcome. enforce: also
# reject an album with a corrupt file (rollback, delete, re-search). Default log.
validate_audio = "log"
# Max concurrent decoder subprocesses across all import threads (1..8).
validate_audio_workers = 1
# Seconds per file before a check is abandoned as "unknown" (>= 10).
validate_audio_timeout = 120
# === [Import] optional beets backend ===
# When use_beets is True, process_completed_album drives `beet import -q` to
# autotag/rename each completed album (writing the MusicBrainz IDs Seekr's scan
# matches on) instead of the basic music_tag path. beets files a confident match
# into processed_dir; a weak/no match is left unimported and Soularr parks it in
# needs_review_dir for a later manual `beet import`. Both default off/None; the
# config loader forces use_beets back to False if processed_dir or needs_review_dir
# is missing (it would otherwise lose unmatched albums).
use_beets = None
# Directory where beets parks albums it can't confidently match (quiet_fallback:
# skip). Required when use_beets is True.
needs_review_dir = None
# Directory for albums beets refused because the library ALREADY has them. Those
# are not metadata problems and would otherwise swamp the needs-review queue with
# work that doesn't exist. Optional: unset falls back to needs_review_dir, the
# behaviour before this key existed.
duplicates_dir = None
# Delete an already-in-the-library album outright instead of filing it in
# duplicates_dir. On by default: the copy is surplus by definition (beets matched
# it confidently and refused it BECAUSE the library holds the release), so keeping
# it only moves the storage cost somewhere nobody looks. Off restores the divert,
# for an operator who wants to confirm the call before the bytes go.
delete_duplicates = True
# === Discarding albums not worth reviewing (optional, default off) ===
# beets parks every album it cannot confidently match. Some of those are worth a
# human's time; the ones whose only candidates are unrelated releases are not.
# With this on, the `discard_weak` beets plugin disposes of them during the
# import run and Soularr accounts them as "discarded" instead of parking them.
# Off by default: it deletes downloaded audio, so it is opt-in.
discard_weak_matches = False
# Where discarded albums are filed. Required unless delete_discards is on — the
# config loader refuses to enable the feature without one of the two, because a
# move with no destination is a deletion by another name.
discard_dir = None
# Delete a discarded album outright instead of filing it in discard_dir. Off by
# default, unlike delete_duplicates: a duplicate is surplus by definition, but a
# discard is a judgement call, and the retention window in discard_dir is what
# makes a badly-chosen threshold recoverable.
delete_discards = False
# `distance` class threshold: discard when the best candidate is WORSE than this.
# A beets distance, where 0.0 is perfect. Default 0.85 = similarity below 15%.
# Note match.strong_rec_thresh is 0.18, so every album that parks already scores
# ~0.18 or worse -- a threshold near that value would discard the entire queue.
discard_max_distance = 0.85
# Discard albums beets rejected on track count (a pressing disagreement).
discard_track_count = True
# Discard albums beets found NO candidate for. Off, and it should stay off: a
# MusicBrainz outage produces this verdict for every album in a cycle, so
# turning it on lets an upstream outage delete a cycle's downloads.
discard_no_candidates = False
# Decide and log, dispose nothing. The rollout step between "off" and "on".
discard_dry_run = False
# How long a discarded album survives in discard_dir before the reaper clears
# it. Days, not seconds, and deliberately separate from Maintenance.reap_min_age
# (24h): this window is the entire safety net for a wrong threshold.
discard_retention_days = 14
# The path check: compare every candidate's artist and album with the staged
# folder's NAME ("Artist - Title (Year)", built from the wanted record) rather
# than with the uploader's tags. Discards a parked album when no candidate is
# the album that was asked for (`path_mismatch`), and keeps for review a
# `distance` discard when one is (`spare`). Off by default.
discard_path_check = False
# Log the path check's two changes as `would-` lines and act on neither, while
# every other discard class goes on acting. Separate from discard_dry_run,
# which covers everything. ON by default, so turning the check on previews it
# first; set it False explicitly to let the check act.
discard_path_check_dry_run = True
# Album-title score (0.0-1.0) a candidate needs to agree with the folder name.
discard_path_min_similarity = 0.8
# Beets config dir passed as BEETSDIR when invoking `beet` (holds config.yaml; the
# library db path is set inside it, default /data/musiclibrary.db). Default
# /data/beets, seeded from the image by run.sh.
beets_config_dir = None
# Where beets files albums before Soularr renames each finished one into
# processed_dir. beets publishes an album a track at a time, so a reader of
# processed_dir can collect a half-written album; importing elsewhere and renaming
# makes it appear in one syscall. MUST share a filesystem with processed_dir --
# publish_staged_albums checks and refuses rather than shipping a partial album.
# Unset = off, i.e. beets writes wherever its own config.yaml says.
beets_staging_dir = None
# Host:port of the MusicBrainz forwarder that fronts the private mirror. Written
# into the RUN-TIME beets overlay, never into /data/beets/config.yaml -- that file
# is seeded once and never updated by a rebuild, so a `host:` committed there does
# nothing on every existing deploy.
#
# beets hard-pins rate_limit=1.0 and IGNORES `ratelimit`/`https` whenever host is
# literally "musicbrainz.org" (beetsplug/_utils/musicbrainz.py:597); those keys
# only become live once host is something else. Unset = talk to musicbrainz.org
# directly, i.e. the behaviour before this key existed.
# Where run.sh records the container's OWN arguments, so the `docker exec` tools
# (import-missing, force-import) resolve the same --config-dir/--var-dir the daemon
# was given instead of falling back to a hardcoded /data. /tmp rather than /run
# because the shipped compose runs the container as a non-root user, and /run is
# root-owned. See config_loader.adopt_daemon_dirs.
DAEMON_ARGV_PATH = "/tmp/soularr.argv"

musicbrainz_host = ""
# Requests per ratelimit_interval beets may issue to that host. 4 is beets' own
# hard ceiling regardless of this value: every session mounts a RateLimitAdapter
# with a 0.25s floor, so raising this above 4 does nothing.
musicbrainz_ratelimit = 4
# Where the staging guard quarantines surplus audio removed from a staged album
# before the import runs (quarantine, not delete, so a wrong call is recoverable).
# Empty = log-only: surplus is detected and reported but nothing is moved.
dupe_quarantine_dir = ""
# Seconds a force import waits for in-flight transfers to reach a terminal state
# before it proceeds anyway. The wait must be bounded: a stalled peer would
# otherwise hold the queued pass forever. See tasks.drained.
force_import_drain_timeout = 900
# Path of the durable force-import record (set in setup_file_paths as
# <var_dir>/force_import.json). Holds the nonce of the last COMPLETED pass, so a
# command left in control.json is not re-run on every restart.
force_import_file_path = None
slskd_host_url = None
seekr_host_url = None
# Optional API key sent as X-API-Key on every outbound Seekr call (get_records /
# delete_from_wanted). None/empty = send no auth header (original behaviour). The
# moment Seekr enforces an API key, an unset value here makes every wanted-list
# call 403, so this protects the data path. See seekr._seekr_headers.
seekr_api_key = None
# This stack's identity in the fleet, sent with every claim/renew/release.
# ASSERTED, not authenticated -- every worker presents the same seekr_api_key
# and the tailnet is the security boundary. It must be DISTINCT per stack: two
# stacks sharing a name renew and release each other's claims, which is worse
# than either of them having the wrong name. Defaults to the hostname.
worker_name = None
# SELF-REGISTRATION (design D7). Where Seekr should reach this stack's API.
# Setting it turns self-registration on; unset means this stack does not
# register and is NOT gated on having registered -- back-compat for a
# single-stack SOULARR_URL deployment is a hard requirement.
#
# Stated, never inferred: Docker rewrites every request's source IP to the
# bridge gateway, so a derived value would register every stack at one
# unreachable address.
advertise_url = None
# This HOST's SSH host key, in WinSCP's format. SOULARR NEVER USES IT -- it is
# declared in config.ini and relayed to Seekr so the PN pipeline can pin this
# machine before gathering from /completed. The stacks never talk to PN, so
# the registry is the only route this fact can travel.
ssh_host_key_fingerprint = None
# THIS STACK'S OWN api key, sent in the check-in BODY so Seekr can call back on
# the fan-out. NOT seekr_api_key, which is Seekr's and travels as a header;
# swapping them registers cleanly and then 403s every control command.
fanout_api_key = None
delete_searches = None
stalled_speed_threshold = None
stalled_speed_polls = None
vanished_transfer_polls = None
slskd_url_base = None
# Seconds per slskd HTTP call. None means unbounded, which is what
# slskd_api defaults to and why this must be set explicitly — see
# config_loader's `timeout` setting.
slskd_timeout = None
# Seconds an availability answer from slskd_available() stays cached. See
# slskd_client.slskd_available: the gate that stops an slskd outage being read as
# a run of empty searches (and emptying the Seekr wanted list).
slskd_health_interval = 15
ignored_users = []
download_filtering = None
use_extension_whitelist = None
# Also fetch the peer folder's front-cover image, best-effort (see search.artwork_files).
download_artwork = None
extensions_whitelist = []
minimum_match_ratio = None
# Seconds a peer file's length may differ from the wanted track's duration before
# the pairing is refused (matching._durations_disagree). 0 = off.
track_duration_tolerance = 10
max_albums_per_run = None
# === Phase 1: demand-driven download window ===
# Max albums admitted to slskd at once (downloading OR slskd-queued). 0 =
# unlimited (the original enqueue-all-then-drain batch behaviour). When > 0 the
# windowed driver keeps at most this many albums in flight, refilling just-in-time
# as slots free so a peer is searched moments before it is enqueued (freshness).
max_active_albums = None
# Consecutive not_started poll cycles before an admitted-but-never-transferring
# album is reclaimed (cancelled, re-searched) so it can't stall window refill.
not_started_grace_polls = None
# Times a reclaimed not-started album is re-searched/re-admitted within a run
# before being accounted as a failure.
max_admit_retries = None
# Consecutive poll cycles a single track may sit in a peer's upload queue without
# starting before it is treated as failed and handed to the file-retry ladder.
# Covers the partially-complete album that neither not_started_grace_polls nor the
# byte-rate stall detector can see.
queued_grace_polls = None
# Seconds an album whose transfers ALL report "Completed, Succeeded" may keep
# waiting for slskd to finish writing those files into the download dir before it
# is imported anyway. slskd's incomplete and downloads dirs are separate mounts,
# so its last step is a cross-device copy and the success state arrives before the
# bytes do; importing in that window rolls the album back and leaves a complete
# copy behind for the re-download to collide with (monitor._album_bytes_landed).
files_settle_grace = None
cancel_settle_grace = None
# The untracked-transfer sweep (untracked.py): seconds between sweeps (0 = off), how
# long a live transfer must stay untracked before it is cancelled, and what happens
# to the files untracked transfers leave behind ("quarantine" or "delete").
untracked_sweep_interval = None
untracked_transfer_grace = None
residue_action = None

# Local download folders currently spoken for: {normalised leaf: album_id}.
# Guards H4 -- two different albums whose remote folders share a basename land in
# the same <download_dir>/<leaf> and overwrite-rename each other's tracks.
folder_claims = {}
# === Phase 4.1: transferring-target + admit ceiling ===
# Target number of albums actively transferring bytes; the windowed driver pauses
# refill once this many are "downloading". 0 = unset.
max_transferring_albums = None
# Hard ceiling on admitted albums (downloading OR slskd-queued) — the anti-overwhelm
# cap. 0 = unset. When > 0 it (with max_transferring_albums) supersedes
# max_active_albums for the windowed driver; see monitor._resolve_window.
max_admitted_albums = None
# === Disk-headroom admission gate ===
# Free space (GB) on the slskd download volume at or below which admission of NEW
# albums is suspended; 0 = the gate is off (the default, so an install that does
# not set it behaves exactly as before). disk_resume_gb is the higher threshold
# admission resumes at, giving the gate a hysteresis band so a disk hovering at
# the floor can't flap admission on and off every poll; 0 = resume at the headroom.
# See diskguard.check_disk_gate.
disk_headroom_gb = None
disk_resume_gb = None
# === Phase 4.4: pooled enqueue ===
# Number of background admit workers for the windowed driver. 1 (default) = the
# Phase 1 inline behaviour (no pool; _refill runs synchronously inside the
# driver). >1 spins up a ThreadPoolExecutor of this size so the slow
# search→match→enqueue admit runs ACROSS poll cycles instead of blocking the 5s
# poll cadence. Background admit workers mutate grab_list concurrently with the
# poll, so every grab_list iterate/serialize and the enqueue insert are guarded
# by grab_list_lock.
enqueue_workers = None
remove_wanted_on_failure = None
enable_search_denylist = None
max_search_failures = None
denylist_decay_hours = None
enable_download_blocklist = None
download_block_decay_hours = None
max_download_failures = None
max_peer_download_failures = None
# Per-file retry cap within a single download session. A failed file (Cancelled,
# Aborted, TimedOut, Errored) is requeued to the same peer up to this many times
# before the whole album is failed. 0 disables file-level retries entirely.
# Default 5 (the original hardcoded value).
max_file_retries = None
# Initial back-off delay (seconds) before the first file retry. Each subsequent
# retry doubles this: delay * 2^(attempt-1). Default 30s (the original flat
# value), giving 30 / 60 / 120 / 240 / 480s for five retries.
file_retry_base_delay = None
search_workers = None
search_min_interval = None
per_artist_search = None
broad_search_concurrency = None
artist_search_min_albums = None
artist_search_response_limit = None
artist_search_file_limit = None
artist_search_timeout = None
artist_search_min_response_file_count = None
folder_cache_max_folders = 5000
# Phase 4.5: max age (hours) a cached peer-directory listing is served before it is
# treated as stale. Enforced at load, on every cache READ (get_or_fetch_directory),
# and by a periodic prune in the long-lived daemon — so a peer that reorganises or
# removes a folder mid-run isn't matched against an out-of-date listing forever.
# <= 0 disables expiry (keep cached listings forever). Default 24.
folder_cache_ttl_hours = 24
# Resilience knobs for peer directory fetches (see slskd_ops._fetch_directory).
# folder_fetch_retries: extra attempts on a transient (non-HTTP) fetch error
# before giving up on a folder. broken_user_threshold: how many distinct folders
# a peer must fail this run before the whole peer is sidelined (broken_user);
# below it only the failing folder is skipped so the peer's other folders — which
# may hold the valid match — still get a chance.
folder_fetch_retries = None
broken_user_threshold = None
# Concurrency for gathering peer directory listings within a single album. Each
# candidate peer's directory fetch is a blocking slskd "browse" call;
# folder_fetch_workers fans them out so a slow peer doesn't stall the album.
# max_concurrent_fetches is a global ceiling on simultaneous browse calls across
# ALL album workers (search_workers x folder_fetch_workers), so parallelism can't
# overwhelm slskd. Enforced by directory_fetch_semaphore (built in
# initialize_runtime_state from max_concurrent_fetches).
folder_fetch_workers = None
max_concurrent_fetches = None
directory_fetch_semaphore = None
# [Chat] - auto-answer host captcha challenges received as private messages.
# Off by default so an install that has not opted in never sends a message.
enable_chat_captcha = False
chat_poll_interval = 60
chat_reply_cooldown_hours = 24
chat_clear_bans_on_verify = True
chat_extra_cues = ()
max_user_rejections = None
rejection_decay_hours = None
# How long (hours) an automatic peer ban lasts before the peer becomes eligible
# again. The ban is global (that peer is skipped for every album), so without
# decay a single bad spell wrote a peer off permanently. 0 = never decay.
rejection_ban_decay_hours = None
# Corrupt-file tally (audio validation, enforce mode): the mirror of the
# rejection tally above. max_user_corruptions strikes inside
# corruption_decay_hours ban a peer from every album for
# corruption_ban_decay_hours. Strikes are recorded on import threads.
max_user_corruptions = None
corruption_decay_hours = None
corruption_ban_decay_hours = None
user_corruptions = {}
user_corruptions_lock = threading.Lock()
allowed_filetypes = []
lock_file_path = None
config_file_path = None
# Path of the always-on persistent log file (default <var_dir>/soularr.log).
# Set in setup_file_paths; an explicit [Logging] filename can override it.
log_file_path = None
# rclone's own output for [Offload] mode = rclone (<var_dir>/rclone-offload.log).
rclone_log_path = None
failure_file_path = None
denylist_file_path = None
parked_imports_file_path = None
download_blocklist_path = None
search_blacklist = []
title_blacklist = []
# Optional SQLite statistics capture (served via /api/stats). enable_stats gates it
# entirely; when off, stats_recorder stays None and every capture call is a no-op.
enable_stats = None
stats_db_path = None
stats_retention_runs = None
stats_retention_days = None
# Set in cli.main once config is loaded: a stats.StatsRecorder, or None when
# statistics are disabled or the stats DB couldn't be opened.
stats_recorder = None

# === Phase 3: daemon ===
# Idle sleep (seconds) between daemon cycles when fully caught up.
daemon_poll_interval = None
# Seconds to wait for slskd to become healthy before the first cycle (and on
# reconnect). 0 = wait forever. Eliminates the container startup race where the
# first run fails because slskd needs ~20-30s to come up.
slskd_startup_timeout = None
# Seconds between periodic folder-cache flushes in the long-lived daemon process.
cache_flush_interval = None
# === [Maintenance] the storage reaper ===
# Seconds between reaper passes (see soularr/reaper.py). 0 disables it entirely,
# leaving duplicates_dir, dupe_quarantine_dir and the untracked residue in the
# download dir for the operator to empty by hand, as before this key existed.
reap_interval = None
# How old an entry must be before the reaper will delete it. The grace window
# that lets a transient failure be retried, and lets an operator who is watching
# see what is about to go.
reap_min_age = None
# === Overflow offload (soularr/offload.py; spec 2026-09-26) ===
# Set by config_loader from [Offload]. No sftp_host = the feature is off.
offload_enabled = False
# "pn" (offload.py: a PN overflow box) or "rclone" (rclone_offload.py: empty
# processed_dir onto an SFTP-only box on a disk pause).
offload_mode = "pn"
offload_sftp_host = None
offload_sftp_port = 22
offload_sftp_user = None
offload_sftp_key_file = None
offload_known_hosts_file = None
offload_host_key_fingerprint = None
offload_path = None
offload_margin_gb = 10.0
offload_max_gb_per_pass = 25.0
offload_remote_min_free_gb = 50.0
offload_retry_interval = 600
# === Phase 4.2: continuous mid-cycle Seekr refresh ===
# Seconds between background re-fetches of the wanted list in daemon continuous
# mode: a refresher thread merges newly-wanted albums into the live backlog and
# drops un-wanted ones, so the daemon streams continuously instead of in discrete
# cycles. 0 disables the refresher (daemon keeps Phase 3 discrete cycles). Only
# active in daemon mode with windowing on; inert otherwise.
wanted_refresh_interval = None
# Floor for the demand-driven claim loop's own retry; it normally wakes on
# claim_wake_event the instant the driver reports a window it cannot fill.
claim_poll_interval = 30
# Max seconds to wait for in-flight imports to finish on graceful shutdown before
# leaving them to complete in the background.
shutdown_drain_seconds = None
# Set by the daemon's SIGTERM/SIGINT handlers. A single module-level Event shared
# across the process (the shared-namespace pattern): the windowed driver stops
# admitting and the daemon loop exits once it is set. Never set in run-once mode,
# so the run-once path is unaffected.
shutdown_event = threading.Event()

# === Seekr integration Phase 2: daemon control primitives ===
# Operator control over the long-lived daemon, driven by a small control.json
# command file (and SIGUSR1) so an external process — the API server, which
# Seekr drives — can pause/resume/run-now without sharing the daemon's memory.
# pause_event set = admission of NEW albums is suspended; in-flight downloads run
# to completion (mirrors how shutdown_event stops admission but lets transfers
# finish). wake_event set = collapse the idle poll sleep and start a cycle now
# (the "run now" trigger); set by SIGUSR1 or a "run" control command, consumed at
# the top of each daemon cycle. Both are process-wide module-level Events, like
# shutdown_event.
pause_event = threading.Event()
wake_event = threading.Event()
# The disk-headroom gate's pause, deliberately SEPARATE from pause_event above.
# Both suspend admission (the drivers OR them together), but keeping them apart is
# what stops freeing disk space from clearing an operator's deliberate pause, stops
# an operator's Resume from admitting into a disk still below its floor, and keeps
# tasks.py's force-import _pause_was_set bookkeeping restoring exactly the pause it
# found. Set/cleared only by diskguard.check_disk_gate. See soularr/diskguard.py.
disk_pause_event = threading.Event()
# The operator's STOP: set alongside pause_event by the "stop" control command, and
# means "a cancel pass is still owed". While set, the windowed driver cancels every
# album that is not already importing (backlog.stop_all) each poll -- repeated, so an
# admit in flight when the stop landed is caught once it lands in grab_list -- and
# clears it once only imports remain, leaving an ordinary pause. Cleared by resume.
stop_event = threading.Event()
# Where disk_pause_event is persisted (<var_dir>/disk_pause.json), so a restart
# inside the hysteresis band comes back on the same side of it. None = don't
# persist. See diskguard._restore_latch.
disk_pause_file_path = None
# The driver telling the claim loop its window has room the backlog cannot fill.
#
# Deliberately NOT wake_event: that one means "start a cycle now" and is consumed
# by the daemon loop and the refresher, so reusing it would drag the whole
# wanted-list fetch and the folder-cache flush along with every 5s starvation
# signal. This one carries exactly one meaning, and the claim loop is its only
# consumer.
claim_wake_event = threading.Event()
# Path of the control command file (set in setup_file_paths as <var_dir>/control.json).
control_file_path = None
# Nonce of the most recently applied control command. Commands are edge-triggered
# on this nonce so a command lingering in control.json is applied once, not on
# every poll (critical for "run", which would otherwise re-collapse every sleep).
# Touched only on the daemon main thread (loop top + the monitor poll loop), so no
# lock is needed. Reset to None at daemon start so a persisted command re-applies.
_last_control_nonce = None

# mtime of config.ini at the last (re)read, used by the daemon's mtime-watch hot
# reload (config_loader.maybe_reload_config). Seeded by load_and_validate_config on
# the initial read; 0 means "not read yet". Never advanced in run-once mode.
_config_mtime = 0

# === Phase 4.3: daemon status reporting ===
# Path of the observable status.json (set in setup_file_paths). The daemon writes
# a heartbeat + live window counts here for the API server /api/status endpoint and an
# optional Docker HEALTHCHECK.
status_file_path = None
# Gate: status writes are a no-op unless the daemon turns this on, so run-once
# batch runs and the test suite never emit a status file (see status.update_status).
_status_enabled = False
# The live status payload, merged + rewritten by status.update_status each update.
_status = {}

# === Runtime State & Caches ===
search_cache = {}
folder_cache = {}
# True when folder_cache has changed since it was last persisted (a fetched
# listing was inserted, or a save failed and must be retried). The periodic
# maintenance flush (_maintain_folder_cache) skips its full-cache serialization
# — tens of CPU-seconds and hundreds of MB at large folder_cache_max_folders —
# while this is False and its prune/cap pass removed nothing, so an idle daemon
# stops rewriting an identical file every wake. Guarded by folder_cache_lock.
folder_cache_dirty = False
# Negative cache of (username, file_dir) pairs whose directory fetch returned an
# HTTP 500 from slskd. A 500 is a peer-side path-parsing failure (e.g. malformed
# paths like @@ysjlc\...), not a connectivity issue, and reliably recurs for the
# same folder. Without remembering it, every album that lists the same peer dir
# re-fetches and re-500s, spinning the same folder endlessly. Kept in memory for
# the run only (not persisted) and guarded by folder_cache_lock.
failed_folders = set()
# Single-flight registry: (username, file_dir) -> threading.Event for a fetch
# currently in progress. When search_workers > 1, many album workers list the
# same popular peer and would each fire an identical (and heavy) directory fetch
# before any of them populates folder_cache. The first thread to want a folder
# registers an Event here and does the network fetch; the others wait on it and
# then read the cached result instead of issuing a duplicate request. Guarded by
# folder_cache_lock.
inflight_fetches = {}
broken_user = []
# Maps username -> count of distinct folders whose directory fetch failed (after
# retries) this run. A peer is only added to broken_user once this reaches
# broken_user_threshold, so a single transient timeout no longer discards all of
# a peer's folders. Reset each run and on the peer's first successful fetch.
# Guarded by folder_cache_lock.
user_fetch_failures = {}
user_load = {}
# Maps username -> list of ISO timestamps, one per rejected download. Persisted
# across runs and pruned to a sliding decay window so old rejections age out and
# only the recent count is compared against max_user_rejections.
user_rejections = {}
# Maps "album_id|username" -> {album_id, username, blocked_at}. A temporary block
# on downloading a specific album from a specific peer, recorded on the first
# failed transfer and aged out after download_block_decay_hours. Loaded once at
# startup (pruned), consulted during enqueue candidate selection to skip a peer
# that already failed for that album, and rewritten when a new block is recorded
# during monitoring. Unlike the search denylist this never gives up on the album
# itself — only on the bad peer, until the block decays.
download_blocklist = {}
# Locks guarding shared mutable state when the search/match phases run in
# parallel (search_workers > 1). folder_cache_lock guards folder_cache,
# failed_folders, inflight_fetches and broken_user; enqueue_lock guards the
# user_load candidate selection + load
# reservation so concurrent albums don't all pile onto the same peer. Both are
# held only around in-memory dict ops, never around slskd network calls.
folder_cache_lock = threading.Lock()
enqueue_lock = threading.Lock()
# Phase 4.4: guards every read/iterate/serialize of the windowed grab_list and the
# admit-worker insert (enqueue_plan) so a background admit pool (enqueue_workers > 1)
# can mutate grab_list concurrently with _poll_cycle without corrupting the dict or
# the grab_list.json serialization. Held ONLY around in-memory dict ops and the
# deep-copy snapshot taken for serialization — NEVER around a slskd network call or
# the on-disk write itself (see save_grab_list_locked). user_load stays under
# enqueue_lock; this lock is independent of it.
grab_list_lock = threading.Lock()
# Album ids currently owned by a live import thread. Guarded by grab_list_lock.
# A force import consults it so it can never re-drive an album another thread is
# already importing — the drain normally empties this set first, so it matters
# only on the drain-timeout path where stragglers may still be running.
_import_owned = set()
# Import health, for the attempt ceiling (importer.count_failed_import_attempt):
# how many albums this process has got through the import machinery, and a token
# naming the process. A retry failure counts toward the ceiling only if the count
# has moved since that album's previous failure -- when EVERY import is failing
# (full disk, beets or the MB mirror down) the fault is the stack's, not the
# album's, and counting it would send every staged album to review. Guarded by
# grab_list_lock.
_import_success_count = 0
_import_process_token = os.urandom(8).hex()
# Guards the immediate search-failure handling (denylist read/increment/save,
# failure_list.txt append, and the Seekr wanted DELETE) so concurrent search
# workers don't corrupt the denylist file or interleave failure-list writes.
search_failure_lock = threading.Lock()
# Paces slskd search-creation calls. slskd (or a proxy in front of it)
# rate-limits the search endpoint, and parallel waves can burst several
# search_text calls at once. search_throttle_lock + _last_search_time enforce a
# configurable minimum gap (search_min_interval seconds) between consecutive
# search creations across all worker threads, proactively avoiding 429s rather
# than only reacting to them with backoff. _last_search_time is a monotonic
# timestamp, so it is never compared against wall-clock time.
search_throttle_lock = threading.Lock()
# Guards download_blocklist against concurrent mutation and serialisation. The
# monitor thread (block_failing_peers) and the import threads it launches
# (_coverage_ok, via process_completed_album) both increment album+peer counters
# and then save the whole dict, and the search side counts entries while they do.
# Unguarded that lost increments outright, and json.dump(..., indent=2) — the
# pure-Python encoder, which yields the GIL mid-iteration unlike the C one —
# raised "dictionary changed size during iteration" into save_download_blocklist's
# except, silently dropping the save. Held inside the persistence helpers rather
# than at the call sites, so every reader and writer is covered without each one
# remembering to. RLock so a future caller that wraps a mutate+save sequence in it
# cannot deadlock against the helpers' own acquisition.
download_blocklist_lock = threading.RLock()
_last_search_time = 0.0
rejected_users_path = None
rejections_path = None
corrupt_users_path = None
corruptions_path = None
chat_captcha_path = None
folder_cache_path = None
grab_list_file_path = None
# <var_dir>/instance_id -- this installation's fleet identity (design D9).
# Created on first start and stable thereafter. A CLONED var_dir clones it, and
# Seekr then reads two stacks as ONE that keeps moving, so D9's collision rule
# never fires; check_fleet_config.py is the control for that, not anything here.
instance_id_path = None
# Memoized result of the slskd version check. The slskd version cannot change
# during a single run, so we only query it once instead of on every folder fetch.
slskd_version_supported = None


# === Submodule re-exports ===
# Public API onto the package namespace so soularr.<func> resolves everywhere.
from soularr.albumnames import *  # noqa: E402,F401,F403
from soularr.utils import *  # noqa: E402,F401,F403
from soularr.slskd_client import *  # noqa: E402,F401,F403
from soularr.persistence import *  # noqa: E402,F401,F403
from soularr.status import *  # noqa: E402,F401,F403
from soularr.control import *  # noqa: E402,F401,F403
from soularr.diskguard import *  # noqa: E402,F401,F403
from soularr.backlog import *  # noqa: E402,F401,F403
from soularr.stats import *  # noqa: E402,F401,F403
from soularr.seekr import *  # noqa: E402,F401,F403
# Only is_abandoned, not a star-import: claims' other names (track, untrack,
# held, release, start, stop) are generic enough that flattening them into this
# namespace would collide or mislead. Callers use soularr.claims.<name>; the
# download path checks soularr.is_abandoned(album_id) because that is the one
# question it asks on the hot path.
from soularr.claims import is_abandoned  # noqa: E402,F401
from soularr.matching import *  # noqa: E402,F401,F403
from soularr.slskd_ops import *  # noqa: E402,F401,F403
from soularr.importer import *  # noqa: E402,F401,F403
from soularr.beets_import import *  # noqa: E402,F401,F403
from soularr.staging_guard import *  # noqa: E402,F401,F403
from soularr.untracked import *  # noqa: E402,F401,F403
from soularr.search import *  # noqa: E402,F401,F403
from soularr.failures import *  # noqa: E402,F401,F403
from soularr.chat_captcha import *  # noqa: E402,F401,F403
from soularr.monitor import *  # noqa: E402,F401,F403
from soularr.config_loader import *  # noqa: E402,F401,F403
from soularr.cli import *  # noqa: E402,F401,F403
from soularr.daemon import *  # noqa: E402,F401,F403
# Not a star-import: tasks is reached as soularr.tasks.x (the whole module is the
# interface), and the daemon/monitor call sites name it that way.
from soularr import tasks  # noqa: E402,F401
# Same reasoning as tasks: reached as soularr.reaper.x. Imported AFTER tasks
# because the reaper drives the download sweep through it.
from soularr import reaper  # noqa: E402,F401
# Overflow offload. Reached as soularr.offload.x like tasks and reaper. Imported
# after them because it takes beets_import._beets_lock for its claim rename.
from soularr import offload  # noqa: E402,F401
# [Offload] mode = rclone. After offload, whose status and checks it shares.
from soularr import rclone_offload  # noqa: E402,F401
# Audio validation. A pure module (no soularr imports), exposed as an attribute
# so config_loader and importer call soularr.audio_check.* and tests can patch it.
from soularr import audio_check  # noqa: E402,F401

# `from x import *` skips underscore names, but several modules call these as
# soularr._name (and the tests reference some directly), so re-export explicitly.
from soularr.slskd_client import _probe_slskd  # noqa: E402,F401
from soularr.utils import _pid_running, _safe_to_delete, _path_key  # noqa: E402,F401
from soularr.status import _resolve_version  # noqa: E402,F401
from soularr.backlog import _backlog_refresher, _refresh_backlog_once, _resolve_stale_failures  # noqa: E402,F401
from soularr.backlog import _claim_loop, _claim_tracked, _merge_claimed  # noqa: E402,F401
from soularr.backlog import _release_orphaned_claims  # noqa: E402,F401
from soularr.cli import _claim_limit  # noqa: E402,F401
from soularr.matching import _match_ratio, _wanted_keys, _file_keys, _file_matchers, _recording_markers, _is_other_recording, _durations_disagree, _durations_agree, _positive_seconds, STRONG_MATCH_RATIO  # noqa: E402,F401
from soularr.slskd_ops import _fetch_directory, _dir_name_matches_album, _cache_entry_expired  # noqa: E402,F401
from soularr.slskd_ops import _expected_local_size  # noqa: E402,F401
from soularr.importer import (  # noqa: E402,F401
    _failed_entry_from_album_data,
    _block_rollback_peers,
    _relocate_album_folder,
    _coverage_ok,
    _validation_ok,
    _discard_downloaded_sources,
    _import_with_music_tag,
    _import_with_beets,
)
from soularr.beets_import import _audio_files_present, _ensure_beets_config  # noqa: E402,F401
from soularr.search import (  # noqa: E402,F401
    _throttle_search,
    _search_text_with_retry,
    _run_search,
    _index_responses,
    _build_search_query,
    _release_reservations,
    _collect_candidates,
    _search_and_queue_per_artist,
    _match_album,
    # The plan path's two enqueue halves. enqueue_plan calls them through this
    # namespace, so these re-exports are the dispatch point and patching them in
    # a test actually intercepts the call.
    _enqueue_single,
    _enqueue_multi,
    _refill,
    _admit_one,
    _record_admit_outcome,
)
from soularr.monitor import (  # noqa: E402,F401
    _STUCK_WINDOW_POLLS,
    POLL_INTERVAL_SECONDS,
    ORPHAN_IMPORT_RETRY_SECONDS,
    _poll_cycle,
    _run_threaded_import,
    _launch_import,
    _redrive_orphaned_imports,
    _count_redrive_failure,
    _release_album_load,
    _apply_not_started_grace,
    _mark_queue_wedged,
    _album_bytes_landed,
    _resolve_window,
    _remove_album_downloads,
    _importing_counts,
    _window_counts,
    _import_backlogged,
)
from soularr.daemon import (  # noqa: E402,F401
    _interruptible_sleep,
    _install_signal_handlers,
    _continuous_mode_enabled,
    _run_continuous,
    _maintain_folder_cache,
)
