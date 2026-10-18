"""
Startup: argument parsing, config file loading/validation, and populating the
shared settings + runtime-state globals from config.ini.
"""
import os
import sys
import argparse
import configparser
import logging
import socket
import threading

import soularr
from soularr import control_key

logger = logging.getLogger("soularr")


def _resolve_worker_name(cfg) -> str:
    """This stack's name in the fleet.

    Defaults to the hostname rather than to a constant: Seekr rejects a blank
    name, and a name SHARED between two stacks is worse than a wrong one --
    they would renew and release each other's claims, so each would keep
    losing albums it was still downloading. The hostname is distinct by
    construction on separate servers, which is where the fleet lives.
    """
    return (cfg.get("Seekr", "worker_name", fallback="").strip()
            or socket.gethostname())

# Default seconds for any single slskd HTTP call. See resolve_slskd_timeout for
# why this must never be None.
DEFAULT_SLSKD_TIMEOUT = 300


def resolve_slskd_timeout(cfg):
    """Seconds any single slskd HTTP call may take, or None to leave it unbounded.

    Must be set explicitly. slskd_api defaults to ``timeout=None``, and its
    ``HTTPAdapterTimeout.send`` OVERWRITES whatever timeout a call site passes
    with the client's own — so without this, every request blocks forever when
    slskd accepts the connection and then stops answering, and no call site can
    protect itself.

    That is worse here than it sounds. Every mechanism soularr uses to bound bad
    behaviour — ENQUEUE_STALL_POLLS, stalled_speed_polls, folder_fetch_retries,
    DIRECTORY_FETCH_WAIT — sits *above* the call, so a hang underneath defeats
    all of them at once: the monitor's poll loop stops, a wedged fetcher keeps
    ``directory_fetch_semaphore`` against every other worker, and the daemon's
    ``admit_pool.shutdown(wait=True)`` never returns.

    Generous rather than tight. A peer browse is proxied through slskd and can
    legitimately be slow, and a timeout is treated as a transient fetch error —
    retried, then the folder is negative-cached — so too short a value silently
    costs matches. The default bounds the hang without being reachable in normal
    operation. ``0`` restores the old unbounded behaviour, but only as a
    deliberate choice rather than by omission.
    """
    timeout = cfg.getint("Slskd", "timeout", fallback=DEFAULT_SLSKD_TIMEOUT)
    return timeout if timeout > 0 else None


class EnvInterpolation(configparser.ExtendedInterpolation):
    """
    Interpolation which expands environment variables in values.
    Borrowed from https://stackoverflow.com/a/68068943
    """
    def before_read(self, parser, section, option, value):
        value = super().before_read(parser, section, option, value)
        return os.path.expandvars(value)


def parse_args():
    """Parse and return command-line arguments."""
    parser = argparse.ArgumentParser(
        description="""Soularr reads all of your "wanted" albums from Seekr and downloads them using Slskd"""
    )
    default_data_directory = os.getcwd()
    if soularr.is_docker():
        default_data_directory = "/data"
    parser.add_argument(
        "-c", "--config-dir",
        default=default_data_directory,
        const=default_data_directory,
        nargs="?",
        type=str,
        help="Config directory (default: %(default)s)",
    )
    parser.add_argument(
        "-v", "--var-dir",
        default=default_data_directory,
        const=default_data_directory,
        nargs="?",
        type=str,
        help="Var directory (default: %(default)s)",
    )
    parser.add_argument(
        "--no-lock-file",
        action="store_false",
        dest="lock_file",
        default=True,
        help="Disable lock file creation",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        default=False,
        help=(
            "Run as a long-lived daemon: load caches once and continuously stream "
            "the wanted list (instead of running once and exiting). Can also be "
            "enabled via the DAEMON_MODE environment variable."
        ),
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        default=False,
        help=(
            "Review tool only (`python -m soularr.review --summary` / "
            "`import-missing --summary`): print the beets import verdict summary "
            "— auto-import rate and the cause breakdown of the needs-review "
            "queue — instead of running the interactive importer. Ignored by the "
            "main run."
        ),
    )
    parser.add_argument(
        "--divert-duplicates",
        action="store_true",
        default=False,
        help=(
            "Review tool only: move albums the beets library ALREADY has out of "
            "needs_review_dir into [Import] duplicates_dir. They are not metadata "
            "problems and only bury the ones that are. Lists what it would move and "
            "changes nothing without --apply. Ignored by the main run."
        ),
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        default=False,
        help=(
            "Review tool only: skip the albums an earlier session already offered, "
            "instead of walking the whole needs-review queue from the top again. "
            "Progress is recorded by folder name in "
            "<beets_config_dir>/needs_review.progress.json on EVERY run, so this "
            "flag works even if the earlier session did not pass it; delete that "
            "file to start the queue over. Ignored by the main run."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help=(
            "Review tool only: make --divert-duplicates actually move the folders "
            "instead of listing them. Ignored by the main run."
        ),
    )
    return parser.parse_args()


def read_daemon_argv(path=None):
    """The arguments the CONTAINER was launched with, as recorded by run.sh.

    [] when nothing was recorded, which is also the answer for a container launched
    with no arguments -- the same thing, since in both cases the daemon took the
    defaults the exec'd tools take.
    """
    try:
        with open(path or soularr.DAEMON_ARGV_PATH, "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def daemon_dirs(path=None):
    """(config_dir, var_dir) the daemon resolved, or (None, None) when unrecorded.

    Resolved by running the recorded argv through parse_args ITSELF, rather than
    scanning it by hand. The entire defect this closes is two code paths disagreeing
    about the same arguments, and a second parser would be a third opinion -- it
    would have to keep pace with every flag, its short form and its `=` spelling.

    Swaps sys.argv for the duration because parse_args reads it. That is safe here:
    this runs once at CLI startup, before any thread exists.
    """
    argv = read_daemon_argv(path)
    if not argv:
        return None, None
    saved = sys.argv
    sys.argv = [saved[0] if saved else "soularr"] + argv
    try:
        args = parse_args()
    except SystemExit:
        # argparse exits the process on an argument it does not know. A tool must
        # not die because of what it read out of a file, so an unusable recording
        # means "no opinion" and the caller keeps its own defaults.
        return None, None
    finally:
        sys.argv = saved
    return args.config_dir, args.var_dir


def _flag_given(argv, flags):
    return any(a in flags or any(a.startswith(f + "=") for f in flags) for a in argv)


def adopt_daemon_dirs(args, argv=None, path=None):
    """Point `args` at the daemon's dirs unless the operator named their own.

    run.sh forwards the container's arguments to the daemon; `import-missing` and
    `force-import` forward only what the operator typed and otherwise fall back to
    /data. They therefore agreed with the daemon only while the container was
    launched with no arguments at all -- a property of the launch, not of this code.
    Launch it with `--config-dir /config` and the reviewer silently reads
    /data/config.ini (a config.ini at either path loads without complaint) and then
    parks and hunts for albums under whatever THAT file names, while force-import
    writes control.json where the daemon is not looking and still reports success.

    An explicitly typed flag always wins, so a deliberate one-off keeps working.
    Returns the list of (attribute, old, new) it changed, for the caller to report:
    adopting a directory the operator did not ask for should not be invisible.
    """
    argv = sys.argv[1:] if argv is None else argv
    config_dir, var_dir = daemon_dirs(path)
    changed = []
    for name, flags, value in (
            ("config_dir", ("-c", "--config-dir"), config_dir),
            ("var_dir", ("-v", "--var-dir"), var_dir),
    ):
        if value is None or not hasattr(args, name) or _flag_given(argv, flags):
            continue
        current = getattr(args, name)
        if current != value:
            changed.append((name, current, value))
            setattr(args, name, value)
    return changed


def setup_file_paths(args):
    """Set all global file path variables derived from the parsed args."""
    soularr.lock_file_path = os.path.join(args.var_dir, ".soularr.lock")
    soularr.config_file_path = os.path.join(args.config_dir, "config.ini")
    # Default location of the persistent log file. An explicit [Logging] filename
    # overrides it (resolve_log_path handles relative paths against var_dir).
    soularr.log_file_path = os.path.join(args.var_dir, "soularr.log")
    soularr.rclone_log_path = os.path.join(args.var_dir, "rclone-offload.log")
    soularr.failure_file_path = os.path.join(args.var_dir, "failure_list.txt")
    soularr.denylist_file_path = os.path.join(args.var_dir, "search_denylist.json")
    soularr.parked_imports_file_path = os.path.join(
        args.var_dir, "parked_imports.json")
    soularr.download_blocklist_path = os.path.join(args.var_dir, "download_blocklist.json")
    soularr.rejected_users_path = os.path.join(args.var_dir, "rejected_users.txt")
    soularr.rejections_path = os.path.join(args.var_dir, "rejections.json")
    soularr.corrupt_users_path = os.path.join(args.var_dir, "corrupt_users.txt")
    soularr.corruptions_path = os.path.join(args.var_dir, "corruptions.json")
    soularr.chat_captcha_path = os.path.join(args.var_dir, "chat_captcha.json")
    soularr.folder_cache_path = os.path.join(args.var_dir, "folder_cache.json")
    soularr.grab_list_file_path = os.path.join(args.var_dir, "grab_list.json")
    # This installation's fleet identity (design D9). Lives beside grab_list.json
    # so it shares the var_dir's lifetime -- which is also why COPYING a stack's
    # /data wholesale to seed a new one is dangerous: the clone presents the same
    # instance id, so Seekr reads two stacks as ONE that keeps moving and D9's
    # collision rule never fires. check_fleet_config.py is the control for that.
    soularr.instance_id_path = os.path.join(args.var_dir, "instance_id")
    soularr.stats_db_path = os.path.join(args.var_dir, "stats.db")
    # Phase 4.3: observable daemon status (written only in daemon mode; read by the
    # API server /api/status endpoint and an optional Docker HEALTHCHECK).
    soularr.status_file_path = os.path.join(args.var_dir, "status.json")
    # Seekr integration Phase 2: the daemon control command file (pause/resume/run),
    # written by the API server and read by the daemon loop + windowed monitor.
    soularr.control_file_path = os.path.join(args.var_dir, "control.json")
    # The disk-headroom gate's pause, persisted for the same reason control.json
    # is: a pause must survive a restart. See diskguard._persist_latch.
    soularr.disk_pause_file_path = os.path.join(args.var_dir, "disk_pause.json")
    # Durable record of the last COMPLETED force import, so a persisted "import"
    # command is not re-applied on every daemon restart (run_daemon deliberately
    # resets _last_control_nonce so a level-held pause survives).
    soularr.force_import_file_path = os.path.join(args.var_dir, "force_import.json")


def load_and_validate_config():
    """
    Reads config.ini from disk. Logs a helpful error and exits if the file is missing.
    Returns the populated ConfigParser object on success.
    """
    cfg = configparser.ConfigParser(interpolation=EnvInterpolation())
    if os.path.exists(soularr.config_file_path):
        cfg.read(soularr.config_file_path)
        # Seed the mtime watched by the daemon's hot reload so a later
        # maybe_reload_config only fires on an actual on-disk change.
        try:
            soularr._config_mtime = os.path.getmtime(soularr.config_file_path)
        except OSError:
            pass
        return cfg
    if soularr.is_docker():
        logger.error(
            'Config file does not exist! Please mount "/data" and place your "config.ini" file there. '
            'Alternatively, pass `--config-dir /directory/of/your/liking` as post arguments to store the config somewhere else.'
        )
    else:
        logger.error(
            "Config file does not exist! Please place it in the working directory. "
            "Alternatively, pass `--config-dir /directory/of/your/liking` as post arguments to store the config somewhere else."
        )
    logger.error("See: https://github.com/mrusse/soularr/blob/main/config.ini for an example config file.")
    if os.path.exists(soularr.lock_file_path) and not soularr.is_docker():
        os.remove(soularr.lock_file_path)
    # Non-zero so schedulers (cron/systemd/healthchecks) see the failure.
    sys.exit(1)


def load_settings(cfg):
    """Read all user-facing settings from the config into global variables."""
    soularr.config = cfg

    # The three api_key values are read RAW (control_key.read_key): a `$` in a
    # key is an ordinary character, not ExtendedInterpolation syntax. F-04.
    if not cfg.has_option("Slskd", "api_key"):
        raise KeyError("api_key")  # still required, as before
    soularr.slskd_api_key = control_key.read_key(cfg, "Slskd")
    soularr.slskd_download_dir = cfg["Slskd"]["download_dir"]
    # Optional. slskd's incomplete dir AS SEEN FROM THIS CONTAINER, which is not
    # the path slskd itself is configured with: it is a separate volume, and the
    # shipped compose does not mount it into Soularr at all. Empty/whitespace ->
    # None, and None makes the reaper's empty-directory sweep a silent no-op, so
    # a stack that has not been given the mount behaves exactly as before.
    # Deliberately has no default path: a guessed one either does not exist or,
    # worse, exists and belongs to something else.
    _incomplete = cfg.get("Slskd", "incomplete_dir", fallback="").strip()
    soularr.slskd_incomplete_dir = _incomplete or None
    # Optional destination for fully processed albums. Empty/whitespace -> None so
    # an unset key preserves the original behaviour (album stays in download_dir).
    _processed = cfg.get("Slskd", "processed_dir", fallback="").strip()
    soularr.processed_dir = _processed or None
    # Surface the resolved value so the move-to-processed step is never invisible:
    # a falsy processed_dir makes move_album_to_processed a silent no-op, so without
    # this an unset/unread key looks identical to a failed move in the logs.
    if soularr.processed_dir:
        logger.info(f"Processed dir set: completed albums will be moved to {soularr.processed_dir}")
    else:
        logger.info("Processed dir not set; completed albums remain in the download dir")

    # === [Import] optional beets backend ===
    # When use_beets is on, completed albums are autotagged/renamed by `beet import`
    # (writing MusicBrainz IDs) instead of the basic music_tag path. beets files a
    # confident match into processed_dir itself and leaves a weak match unimported,
    # which Soularr parks in needs_review_dir for a later manual `beet import`.
    soularr.beets_config_dir = cfg.get("Import", "beets_config_dir", fallback="/data/beets").strip()
    _needs_review = cfg.get("Import", "needs_review_dir", fallback="").strip()
    soularr.needs_review_dir = _needs_review or None
    # Albums beets refuses because the library already has them are NOT metadata
    # problems, and left in needs_review_dir they swamp the queue that is. Optional
    # on purpose: unset falls back to needs_review_dir (the behaviour before this
    # key), so an existing config.ini keeps working instead of failing validation.
    _duplicates = cfg.get("Import", "duplicates_dir", fallback="").strip()
    soularr.duplicates_dir = _duplicates or None
    # ...and once they are separated, there is nothing to review: the release is
    # already in the library, so the copy is surplus by definition. Delete it by
    # default rather than fill duplicates_dir with a second library nobody reads.
    # Off restores the divert, for an operator who wants to confirm the calls.
    soularr.delete_duplicates = cfg.getboolean(
        "Import", "delete_duplicates", fallback=True)
    # === Discarding albums not worth reviewing ===
    # Albums whose only beets candidates are unrelated releases can only ever be
    # deleted by the operator, so doing it by hand is the cost this removes.
    # Opt-in: it deletes downloaded audio.
    soularr.discard_weak_matches = cfg.getboolean(
        "Import", "discard_weak_matches", fallback=False)
    _discard = cfg.get("Import", "discard_dir", fallback="").strip()
    soularr.discard_dir = _discard or None
    soularr.delete_discards = cfg.getboolean(
        "Import", "delete_discards", fallback=False)
    soularr.discard_max_distance = cfg.getfloat(
        "Import", "discard_max_distance", fallback=0.85)
    soularr.discard_track_count = cfg.getboolean(
        "Import", "discard_track_count", fallback=True)
    soularr.discard_no_candidates = cfg.getboolean(
        "Import", "discard_no_candidates", fallback=False)
    soularr.discard_dry_run = cfg.getboolean(
        "Import", "discard_dry_run", fallback=False)
    soularr.discard_retention_days = max(0, cfg.getint(
        "Import", "discard_retention_days", fallback=14))
    soularr.discard_path_check = cfg.getboolean(
        "Import", "discard_path_check", fallback=False)
    # Falls back to ON, unlike discard_dry_run: an existing config.ini that
    # only adds discard_path_check = True must preview before it deletes.
    soularr.discard_path_check_dry_run = cfg.getboolean(
        "Import", "discard_path_check_dry_run", fallback=True)
    # Clamped: above 1.0 no title could agree, so every parked album with a
    # candidate would be discarded as a mismatch; below 0.0 every title agrees.
    soularr.discard_path_min_similarity = min(1.0, max(0.0, cfg.getfloat(
        "Import", "discard_path_min_similarity", fallback=0.8)))
    # === Audio validation before import (spec 2026-09-26) ===
    # Default log: it cannot change an album's outcome, only spend ~2.4 s of CPU
    # per FLAC album. An unknown value becomes log, loudly -- a typo of
    # "enforce" must not silently switch checking off.
    _mode = cfg.get("Import", "validate_audio", fallback="log").strip().lower()
    if _mode not in ("off", "log", "enforce"):
        logger.error(
            f"[Import] validate_audio = {_mode!r} is not one of off / log / "
            f"enforce; using log (verdicts recorded, nothing rejected).")
        _mode = "log"
    soularr.validate_audio = _mode
    soularr.validate_audio_workers = min(8, max(1, cfg.getint(
        "Import", "validate_audio_workers", fallback=1)))
    soularr.validate_audio_timeout = max(10, cfg.getint(
        "Import", "validate_audio_timeout", fallback=120))
    soularr.audio_check.configure(soularr.validate_audio_workers)
    if soularr.validate_audio != "off":
        _formats = {"flac": "FLAC", "mp3val": "MP3"}
        for _tool, _present in soularr.audio_check.preflight().items():
            if not _present:
                logger.error(
                    f"[Import] validate_audio is {soularr.validate_audio}, but "
                    f"`{_tool}` is not installed: {_formats[_tool]} files get "
                    f"header-only checks and their decode stage reads 'unknown'. "
                    f"The Soularr image installs it; a local run needs it on PATH.")
    # A move with no destination is a deletion by another name: the plugin reads
    # an empty `dest` as "delete outright". Refusing here rather than there means
    # an operator who wanted a recoverable discard dir and mistyped the key gets
    # the feature switched off, not silent permanent deletion.
    if soularr.discard_weak_matches and not soularr.delete_discards \
            and not soularr.discard_dir:
        logger.error(
            "[Import] discard_weak_matches is on with delete_discards off, but "
            "no discard_dir is set — that would delete albums outright instead "
            "of filing them. Discarding is DISABLED; set discard_dir (and mount "
            "it) or set delete_discards = True if you really want deletion."
        )
        soularr.discard_weak_matches = False
    if soularr.discard_weak_matches and soularr.discard_no_candidates:
        logger.warning(
            "[Import] discard_no_candidates is ON. A MusicBrainz outage makes "
            "beets find no candidate for EVERY album in a cycle, and all of "
            "them will be discarded. Leave this off unless you accept that."
        )
    # Where beets is told to file albums, before Soularr renames each finished one
    # into processed_dir. beets publishes an album a track at a time, so anything
    # reading processed_dir directly can collect a half-written album; importing
    # somewhere else and renaming makes it appear in one syscall instead.
    #
    # MUST be on the same filesystem as processed_dir or the rename is a copy and
    # the window re-opens -- publish_staged_albums checks and refuses rather than
    # shipping a partial album. Unset = off: beets writes straight into whatever
    # its own config.yaml says, which is the behaviour before this key existed.
    _beets_staging = cfg.get("Import", "beets_staging_dir", fallback="").strip()
    soularr.beets_staging_dir = _beets_staging or None
    soularr.use_beets = cfg.getboolean("Import", "use_beets", fallback=False)
    # Point beets at the local mirror's forwarder instead of musicbrainz.org.
    # Applied through the run-time overlay (see beets_import._write_beets_overlay),
    # never the seeded config.yaml. Empty = unchanged behaviour.
    soularr.musicbrainz_host = cfg.get(
        "Import", "musicbrainz_host", fallback="").strip()
    # Capped at beets' own ceiling: a RateLimitAdapter with a 0.25s floor means
    # anything above 4 req/s is inert, so accepting a larger number here would
    # only mislead whoever set it.
    soularr.musicbrainz_ratelimit = max(
        1, min(4, cfg.getint("Import", "musicbrainz_ratelimit", fallback=4)))
    # Where the staging guard puts surplus audio it removes before the import runs.
    # Quarantine rather than delete, so a wrong call is always recoverable. Empty =
    # log-only (surplus is detected and reported, but nothing is moved).
    soularr.dupe_quarantine_dir = cfg.get(
        "Import", "dupe_quarantine_dir", fallback="/data/dupes").strip()
    # Seconds a force import waits for in-flight transfers to reach a terminal
    # state before importing anyway. Floored at 0 (0 = do not wait). Default 900.
    soularr.force_import_drain_timeout = max(
        0, cfg.getint("Import", "force_import_drain_timeout", fallback=900))
    if soularr.use_beets:
        # beets needs somewhere to file matches (processed_dir) and somewhere to park
        # unmatched albums (needs_review_dir). Missing either would make the import
        # path lose albums, so fall back to the legacy music_tag path instead of
        # running beets half-configured.
        missing = []
        if not soularr.processed_dir:
            missing.append("[Slskd] processed_dir")
        if not soularr.needs_review_dir:
            missing.append("[Import] needs_review_dir")
        if missing:
            logger.error(
                "use_beets is on but %s not set; falling back to the legacy "
                "music_tag import path.", " and ".join(missing)
            )
            soularr.use_beets = False
        else:
            logger.info(
                "Beets import enabled: matches -> %s, unmatched -> %s (config dir %s)",
                soularr.processed_dir, soularr.needs_review_dir, soularr.beets_config_dir,
            )
            if soularr.beets_staging_dir:
                logger.info(
                    "Atomic publish on: beets files into %s, finished albums are renamed "
                    "into %s. Both must be under ONE mount or the rename is a copy; the "
                    "publish probes that and refuses rather than shipping a partial album.",
                    soularr.beets_staging_dir, soularr.processed_dir,
                )
            else:
                logger.info(
                    "Atomic publish off ([Import] beets_staging_dir unset): beets writes "
                    "straight into %s, so anything reading it can see an album that is "
                    "still being written.", soularr.processed_dir,
                )
            if soularr.duplicates_dir:
                logger.info(
                    "Albums already in the beets library -> %s", soularr.duplicates_dir)
            else:
                logger.warning(
                    "[Import] duplicates_dir is not set: albums beets refuses because "
                    "the library ALREADY has them will be parked in %s alongside real "
                    "metadata problems. Set it to keep the review queue meaningful.",
                    soularr.needs_review_dir,
                )

    soularr.slskd_host_url = cfg["Slskd"]["host_url"]
    soularr.seekr_host_url = cfg["Seekr"]["host_url"]
    # Optional. Sent as X-API-Key on every outbound Seekr call. Empty/whitespace ->
    # None so an unset key preserves the original no-auth behaviour. Required once
    # Seekr enforces SEEKR_API_KEY, or every wanted-list call 403s.
    soularr.seekr_api_key = control_key.read_key(cfg, "Seekr") or None
    soularr.worker_name = _resolve_worker_name(cfg)
    # SELF-REGISTRATION (design D7). Setting advertise_url turns it on; leaving
    # it unset keeps this stack behaving exactly as it did before the feature,
    # which is a hard back-compat requirement rather than a convenience.
    #
    # STATED, NEVER INFERRED: Docker rewrites every request's source IP to the
    # bridge gateway, so a Seekr that derived this would register every stack
    # at one unreachable address and collapse the whole fan-out onto a host
    # that is none of them.
    soularr.advertise_url = cfg.get(
        "Seekr", "advertise_url", fallback="").strip()
    # Declared for PN's benefit and NEVER used by Soularr: PN pins this host's
    # identity before gathering from /completed, and the stacks must never be
    # able to push anything at the PN box. Passed through verbatim -- nothing
    # in this system reformats it, because ed25519 is 255 bits to WinSCP and
    # 256 to ssh-keygen and a conversion is where that mismatch would enter.
    soularr.ssh_host_key_fingerprint = cfg.get(
        "Seekr", "ssh_host_key_fingerprint", fallback="").strip()
    # THIS STACK'S OWN key, handed to Seekr at check-in so Seekr can call back
    # on the fan-out's queue and command paths. NOT soularr.seekr_api_key,
    # which is Seekr's and travels as a header -- swapping the two registers
    # cleanly and then 403s every control command, which reads as a network
    # fault. There is no existing global for this: api.resolve_control_config
    # reads the file itself, and the FILE wins over the env var.
    #
    # THE SAME RESOLVER api.resolve_control_config USES (control_key), so the
    # key this stack declares is the key its API server enforces. Two copies of
    # the precedence rule drifted twice: once over the [WebUI] fallback (the
    # stack registered one key while the API server enforced another), once
    # over `$` in the value (F-04: `abc$$def` was declared as `abc$def`, and
    # every fan-out call 401ed; `${SOULARR_API_KEY}` with the env var unset
    # stopped the daemon from starting).
    soularr.fanout_api_key = control_key.control_key(cfg)
    # Minimum transfer speed (bytes/sec) a file must maintain between poll
    # cycles — measured from bytesTransferred deltas — to not count as stalled.
    # Default: 100 bytes/sec — anything slower counts as no progress.
    soularr.stalled_speed_threshold = cfg.getint("Slskd", "stalled_speed_threshold", fallback=100)
    # Number of consecutive poll cycles all InProgress files must be below
    # stalled_speed_threshold before the album is declared stalled and cancelled.
    # At the 5-second poll interval, the default of 12 means ~60 seconds of no progress.
    soularr.stalled_speed_polls = cfg.getint("Slskd", "stalled_speed_polls", fallback=12)
    # Number of consecutive poll cycles an album's transfers must be missing from
    # slskd (HTTP 404 — removed manually or lost in an slskd restart) before the
    # album is failed and re-searched on the next run. At the 5-second poll
    # interval, the default of 6 means ~30 seconds. A small grace keeps a momentary
    # read blip from failing an album whose transfers are actually still present.
    soularr.vanished_transfer_polls = cfg.getint("Slskd", "vanished_transfer_polls", fallback=6)
    soularr.delete_searches = cfg.getboolean("Slskd", "delete_searches", fallback=True)
    soularr.slskd_url_base = cfg.get("Slskd", "url_base", fallback="/")
    # Seconds any single slskd HTTP call may take before it is abandoned.
    #
    # This has to be set explicitly: slskd_api defaults to timeout=None, and its
    # HTTPAdapterTimeout OVERWRITES whatever timeout a call site passes, so
    # without this every request blocks forever if slskd accepts the connection
    # and then stops answering. Everything soularr does to bound bad behaviour —
    # ENQUEUE_STALL_POLLS, stalled_speed_polls, folder_fetch_retries,
    # DIRECTORY_FETCH_WAIT — sits above the call, so a hang below defeats all of
    # it: the poll loop stops, the wedged fetcher keeps directory_fetch_semaphore
    # against every other worker, and the daemon's admit_pool.shutdown(wait=True)
    # never returns.
    #
    # Generous by default rather than tight. A peer browse is proxied through
    # slskd and can legitimately take a while, and a timeout here is treated as a
    # transient fetch error — retried, then the folder is negative-cached — so
    # too short a value silently costs matches. 300s bounds the hang without
    # being reachable in normal operation. 0 restores the old unbounded
    # behaviour for anyone who needs it, but only as a deliberate choice.
    soularr.slskd_timeout = resolve_slskd_timeout(cfg)
    # Seconds an "is slskd answering?" result stays cached before it is re-probed.
    # Every driver gates admission on it and the failure accounting refuses to drop
    # an album while it is False, so this is how long an outage (or a recovery) can
    # go unnoticed. Floored at 0 (0 = probe on every check). Default 15.
    soularr.slskd_health_interval = max(0, cfg.getint("Slskd", "health_check_interval", fallback=15))
    # Extra attempts on a transient (non-HTTP, e.g. timeout/connection) directory
    # fetch error before giving up on a folder. Floored at 0 (0 = a single attempt,
    # no retry). Default 2 (up to 3 attempts).
    soularr.folder_fetch_retries = max(0, cfg.getint("Slskd", "folder_fetch_retries", fallback=2))
    # Distinct folders a peer must fail (after retries) in a run before the whole
    # peer is sidelined for the rest of the run. Below this, only the failing
    # folder is skipped so the peer's other folders still get a chance — a single
    # transient timeout no longer discards a peer that holds the valid match.
    # 0 disables sidelining entirely (always skip just the folder). Default 3.
    soularr.broken_user_threshold = max(0, cfg.getint("Slskd", "broken_user_threshold", fallback=3))
    # Peers checked concurrently when gathering directory listings for one album
    # (each is a blocking slskd browse call). 1 = sequential (original behaviour).
    # Clamped to >= 1. Default 4.
    soularr.folder_fetch_workers = max(1, cfg.getint("Slskd", "folder_fetch_workers", fallback=4))
    # Global ceiling on simultaneous slskd directory fetches across all album
    # workers, so search_workers x folder_fetch_workers can't burst browse calls
    # and overload slskd. Clamped to >= 1. Default 8.
    soularr.max_concurrent_fetches = max(1, cfg.getint("Slskd", "max_concurrent_fetches", fallback=8))

    # How long (in hours) an automatic ban lasts before the peer is eligible again.
    # Read before the ignored_users merge below, which applies it. The ban is
    # global (that peer is skipped for every album), so without decay one bad spell
    # wrote a peer off permanently. 0 disables decay (the original behaviour).
    # Default 720 (30 days), matching the denylist/blocklist decay defaults.
    #
    # Interaction with rejection_decay_hours: that one bounds how long a single
    # rejection counts toward the threshold, this one how long the resulting ban
    # lasts. With the defaults (7-day tally window, 30-day ban) a peer's rejections
    # have long since aged out by the time its ban lifts, so it resumes with a clean
    # tally. Setting the ban shorter than the tally window instead means a released
    # peer is still near the threshold and one more rejection re-bans it.
    soularr.rejection_ban_decay_hours = cfg.getint(
        "Search Settings", "rejection_ban_decay_hours", fallback=720)
    # The corrupt-file ban's cool-off, read before the ignored_users merge below
    # for the same reason. Mirrors rejection_ban_decay_hours; 0 = permanent.
    soularr.corruption_ban_decay_hours = cfg.getint(
        "Search Settings", "corruption_ban_decay_hours", fallback=720)
    # Strip each entry (like every other comma-separated setting): "alice, bob"
    # must yield "bob", not " bob", which would never match a peer's username.
    raw_ignored = [u.strip() for u in cfg.get("Search Settings", "ignored_users", fallback="").split(",")]
    persisted_rejected = soularr.load_rejected_users(
        soularr.rejected_users_path, soularr.rejection_ban_decay_hours)
    persisted_corrupt = soularr.load_corrupt_users(
        soularr.corrupt_users_path, soularr.corruption_ban_decay_hours)
    # dict.fromkeys dedupes while preserving order, so config-listed users come
    # first and the merged list is stable run to run (a set() was not).
    soularr.ignored_users = [
        u for u in dict.fromkeys(
            raw_ignored + list(persisted_rejected) + list(persisted_corrupt)) if u
    ]
    if persisted_rejected:
        logger.info(
            f"Loaded {len(persisted_rejected)} previously rejected user(s): "
            f"{sorted(persisted_rejected)}")
    if persisted_corrupt:
        logger.info(
            f"Loaded {len(persisted_corrupt)} user(s) banned for corrupt files: "
            f"{sorted(persisted_corrupt)}")

    soularr.max_user_rejections = cfg.getint("Search Settings", "max_user_rejections", fallback=3)
    # How long (in hours) a rejection counts toward max_user_rejections before it
    # ages out. 0 disables decay (rejections accumulate forever). Default: 7 days.
    soularr.rejection_decay_hours = cfg.getint("Search Settings", "rejection_decay_hours", fallback=168)
    # Corrupt-file tally threshold and window; mirrors max_user_rejections /
    # rejection_decay_hours. Floor 1: a 0 threshold would ban on no evidence.
    soularr.max_user_corruptions = max(1, cfg.getint(
        "Search Settings", "max_user_corruptions", fallback=3))
    soularr.corruption_decay_hours = cfg.getint(
        "Search Settings", "corruption_decay_hours", fallback=168)
    soularr.search_blacklist = [w.strip() for w in cfg.get("Search Settings", "search_blacklist", fallback="").split(",") if w.strip()]
    soularr.title_blacklist = [w.strip().lower() for w in cfg.get("Search Settings", "title_blacklist", fallback="").split(",") if w.strip()]
    soularr.download_filtering = cfg.getboolean("Download Settings", "download_filtering", fallback=False)
    soularr.use_extension_whitelist = cfg.getboolean("Download Settings", "use_extension_whitelist", fallback=False)
    soularr.extensions_whitelist = [e.strip() for e in cfg.get("Download Settings", "extensions_whitelist", fallback="txt,jpg").split(",") if e.strip()]
    # The peer's front cover, fetched beside the audio but never part of the
    # album's completion: beets embeds it at import when it arrived in time.
    soularr.download_artwork = cfg.getboolean("Download Settings", "download_artwork", fallback=True)
    soularr.minimum_match_ratio = cfg.getfloat("Search Settings", "minimum_filename_match_ratio", fallback=0.5)
    # Duration gate (matching._durations_disagree): refuse a track/file pairing whose
    # known durations differ by more than this many seconds. 0 disables it.
    soularr.track_duration_tolerance = max(0, cfg.getint("Search Settings", "track_duration_tolerance", fallback=10))
    # Cap on how many wanted records we'll process per run (0 = unlimited).
    # Seekr returns the full list in one response, so this just caps locally.
    soularr.max_albums_per_run = cfg.getint("Search Settings", "max_albums_per_run", fallback=0)
    # Phase 1 demand-driven download window. max_active_albums caps how many albums
    # are admitted to slskd at once (downloading or slskd-queued); when > 0 the
    # windowed driver searches+enqueues exactly enough albums to keep the window
    # full, refilling just-in-time as slots free. 0 (default) keeps the original
    # enqueue-all-then-drain batch behaviour exactly. Floored at 0.
    soularr.max_active_albums = max(0, cfg.getint("Download Settings", "max_active_albums", fallback=0))
    # Consecutive not_started poll cycles (at the 5s interval) before an
    # admitted-but-never-transferring album is reclaimed — cancelled and either
    # re-searched or accounted — so a peer that queued the album but never sends a
    # byte can't permanently hold a window slot. Floored at 1. Default 60 (~5min).
    soularr.not_started_grace_polls = max(1, cfg.getint("Download Settings", "not_started_grace_polls", fallback=60))
    # How many times a reclaimed not-started album is re-searched and re-admitted
    # within a run before it is accounted as a failure (treated like a no-match,
    # since nothing ever transferred to block a peer over). Floored at 0. Default 2.
    soularr.max_admit_retries = max(0, cfg.getint("Download Settings", "max_admit_retries", fallback=2))
    # Consecutive poll cycles (at the 5s interval) a single track may sit in a
    # peer's upload queue without starting before it is treated as a failed
    # transfer and handed to the max_file_retries ladder. This is the bound for a
    # PARTLY-complete album whose remainder never starts: its completed tracks
    # disqualify it from not_started_grace_polls, and a queued file has no byte
    # rate for stalled_speed_polls to measure, so without this it holds a window
    # slot forever. Floored at 1. Default 60 (~5min), matching
    # not_started_grace_polls -- the same question asked of one track.
    soularr.queued_grace_polls = max(1, cfg.getint("Download Settings", "queued_grace_polls", fallback=60))
    # Seconds to wait for slskd to actually put a finished album's bytes in the
    # download dir after it reports every transfer "Completed, Succeeded". Its
    # incomplete and downloads dirs are separate mounts, so the final step is a
    # cross-device copy; the state flips when that copy starts. Measured lag on a
    # real slskd was 0.6-1.8s, so 120 is deliberately generous -- the wait costs
    # nothing (the poll loop just re-checks next cycle) while importing early
    # costs the whole album, which rolls back and is downloaded a second time.
    # 0 disables the wait and restores the pre-fix behaviour.
    soularr.files_settle_grace = max(0, cfg.getint("Download Settings", "files_settle_grace", fallback=120))
    soularr.cancel_settle_grace = max(0, cfg.getint("Download Settings", "cancel_settle_grace", fallback=15))
    # The untracked-transfer sweep (untracked.py). A transfer slskd holds that no
    # album tracks -- a cancel that never took, an enqueue call that raised after slskd
    # had registered the files, a queued transfer slskd re-requested under a new id
    # when it restarted -- downloads into a folder no album owns, and its files then
    # collide with the next grab of that folder. Every interval seconds (0 = off) the
    # sweep cancels any live transfer that has stayed untracked for grace seconds, and
    # disposes of the files untracked transfers leave in the download dir.
    soularr.untracked_sweep_interval = max(0, cfg.getint("Download Settings", "untracked_sweep_interval", fallback=60))
    soularr.untracked_transfer_grace = max(0, cfg.getint("Download Settings", "untracked_transfer_grace", fallback=120))
    # What happens to those files, and to a wrong-sized file staging finds under a
    # tracked name: "quarantine" moves them under dupe_quarantine_dir (the reaper ages
    # them out), "delete" removes them. Partial files in slskd's incomplete dir are
    # always deleted: nothing can use them.
    residue_action = cfg.get("Download Settings", "residue_action", fallback="quarantine").strip().lower()
    if residue_action not in ("quarantine", "delete"):
        logger.warning(f"Unknown residue_action {residue_action!r}; using 'quarantine'.")
        residue_action = "quarantine"
    soularr.residue_action = residue_action
    # Phase 4.1: split the single Phase 1 window into a transferring target + an
    # admit ceiling. max_transferring_albums is the number of albums we want
    # actively moving bytes (refill pauses once reached); max_admitted_albums is the
    # hard cap on albums admitted to slskd at once (downloading OR queued), the
    # anti-overwhelm backstop. Both floored at 0 and default 0 (= use the Phase 1
    # max_active_albums mapping; see monitor._resolve_window). NOTE: a ceiling set
    # too high re-introduces the "overwhelm" the window exists to prevent — roughly
    # max_admitted_albums x avg album size is slskd's peak concurrent load.
    soularr.max_transferring_albums = max(0, cfg.getint("Download Settings", "max_transferring_albums", fallback=0))
    soularr.max_admitted_albums = max(0, cfg.getint("Download Settings", "max_admitted_albums", fallback=0))
    # Phase 4.4: background admit-pool size for the windowed driver. 1 (default) =
    # the inline Phase 1 behaviour (no pool; _refill runs synchronously). >1 runs
    # the slow search→match→enqueue admit on a persistent ThreadPoolExecutor of this
    # size so admission overlaps the poll instead of stalling it. Clamped to >= 1 so
    # a bad value can't disable admission entirely.
    soularr.enqueue_workers = max(1, cfg.getint("Download Settings", "enqueue_workers", fallback=1))
    # Disk-headroom admission gate. disk_headroom_gb is the free space (GB) on the
    # slskd download volume at or below which admission of new albums stops;
    # disk_resume_gb is where it starts again. Both floored at 0 and default 0 (=
    # off), so an existing config.ini is unaffected. Read as floats so fractional
    # sizes work. A disk_resume_gb below disk_headroom_gb is clamped up at use (see
    # diskguard.check_disk_gate) rather than here, so the clamp still holds for a
    # value set any other way.
    soularr.disk_headroom_gb = max(0.0, cfg.getfloat("Download Settings", "disk_headroom_gb", fallback=0.0))
    soularr.disk_resume_gb = max(0.0, cfg.getfloat("Download Settings", "disk_resume_gb", fallback=0.0))
    soularr.remove_wanted_on_failure = cfg.getboolean("Search Settings", "remove_wanted_on_failure", fallback=True)
    soularr.enable_search_denylist = cfg.getboolean("Search Settings", "enable_search_denylist", fallback=False)
    soularr.max_search_failures = cfg.getint("Search Settings", "max_search_failures", fallback=3)
    # How long (in hours) a denylisted album stays denylisted before it ages out
    # and becomes eligible for searching again. Measured from the album's most
    # recent failed attempt. A denylisted album is never searched, so without
    # decay it can only be cleared by a success it can never get. 0 disables decay
    # (entries persist until a successful grab clears them). Default: 30 days.
    soularr.denylist_decay_hours = cfg.getint("Search Settings", "denylist_decay_hours", fallback=720)
    # Download (transfer) failures are handled per-peer, not per-album: instead of
    # counting toward the search denylist or dropping the album from the wanted
    # list, a failed transfer temporarily blocks just that album+peer pair so the
    # album is retried next run from a different peer. Default on.
    soularr.enable_download_blocklist = cfg.getboolean("Search Settings", "enable_download_blocklist", fallback=True)
    # How long (in hours) an album+peer download block lasts before it ages out
    # and that peer becomes eligible for that album again. 0 disables decay
    # (blocks persist forever). Default: 30 days.
    soularr.download_block_decay_hours = cfg.getint("Search Settings", "download_block_decay_hours", fallback=720)
    # Album-level give-up backstop for the download blocklist: once an album has
    # failed downloads from at least this many distinct peers (within the decay
    # window), it is removed from the wanted list instead of being retried forever.
    # 0 disables the backstop (rely on decay only). Only applies when
    # enable_download_blocklist and remove_wanted_on_failure are both on.
    soularr.max_download_failures = cfg.getint("Search Settings", "max_download_failures", fallback=5)
    # Per-peer failure threshold for the download blocklist: how many failed
    # transfers of an album from a single peer are tolerated before that album+peer
    # pair is blocked (and the peer skipped for that album until the block decays).
    # Mirrors max_search_failures for the search denylist; 1 = block on the first
    # failure (the old behaviour). Distinct from max_download_failures, which counts
    # how many *distinct blocked peers* an album may accumulate before it is dropped
    # from the wanted list. Clamp to >= 1 so a bad value can't disable blocking
    # entirely. Default 3.
    soularr.max_peer_download_failures = max(1, cfg.getint("Search Settings", "max_peer_download_failures", fallback=3))
    # Per-file retry cap within a single download session. A failed file
    # (Cancelled, Aborted, TimedOut, Errored) is requeued to the same peer up to
    # this many times before the whole album is failed. 0 disables file-level
    # retries entirely. Floored at 0. Default 5 (the original hardcoded value).
    soularr.max_file_retries = max(0, cfg.getint("Search Settings", "max_file_retries", fallback=5))
    # Initial back-off delay (seconds) before the first file retry. Each
    # subsequent retry doubles this value: delay * 2^(attempt-1). Floored at 1
    # so a zero/negative config can't produce instant retries. Default 30s (the
    # original flat delay), giving 30 / 60 / 120 / 240 / 480s for five retries.
    soularr.file_retry_base_delay = max(1, cfg.getint("Search Settings", "file_retry_base_delay", fallback=30))
    # Number of album searches to run concurrently. 1 = original sequential behavior.
    # Clamp to >= 1 so a bad/zero/negative config value can't disable searching.
    soularr.search_workers = max(1, cfg.getint("Search Settings", "search_workers", fallback=1))
    # Minimum seconds enforced between consecutive slskd search-creation calls,
    # across all workers, to proactively avoid slskd's search-endpoint rate limit
    # (429). 0 (the default) disables the throttle. Floored at 0 so a negative
    # value can't be read as "wait forever". Useful with search_workers > 1 /
    # per-artist waves when slskd or a fronting proxy rate-limits searches.
    soularr.search_min_interval = max(0.0, cfg.getfloat("Search Settings", "search_min_interval", fallback=0.0))
    # Opt-in hybrid per-artist search. When False, behaviour is identical to the
    # per-album search path. When True, artists with at least
    # artist_search_min_albums wanted albums get one broad artist search (with the
    # raised limits below) shared across all of their albums, falling back to the
    # per-album search for any album the broad pass misses.
    soularr.per_artist_search = cfg.getboolean("Search Settings", "per_artist_search", fallback=False)
    # Cap on simultaneous broad artist searches. Each in-flight broad search holds
    # a full raw response payload in RAM (the per-artist memory driver), so this
    # bounds peak memory to ~this many payloads independently of search_workers,
    # letting artist_search_file_limit stay high. Clamped to >= 1; the effective
    # value is min(search_workers, broad_search_concurrency).
    soularr.broad_search_concurrency = max(1, cfg.getint("Search Settings", "broad_search_concurrency", fallback=2))
    # Clamp to >= 2: a value below 2 makes every single-album artist "broad
    # eligible", so each such album pays a broad artist search AND a per-album
    # fallback on a miss — a guaranteed double search that defeats the feature.
    soularr.artist_search_min_albums = max(2, cfg.getint("Search Settings", "artist_search_min_albums", fallback=3))
    soularr.artist_search_response_limit = cfg.getint("Search Settings", "artist_search_response_limit", fallback=250)
    # artist_search_file_limit is the memory driver for broad searches: more files
    # held per response = more RAM, especially in the parallel two-phase path.
    soularr.artist_search_file_limit = cfg.getint("Search Settings", "artist_search_file_limit", fallback=50000)
    soularr.artist_search_timeout = cfg.getint("Search Settings", "artist_search_timeout", fallback=60000)
    soularr.artist_search_min_response_file_count = cfg.getint("Search Settings", "artist_search_min_response_file_count", fallback=1)

    raw_filetypes = cfg.get("Search Settings", "allowed_filetypes", fallback="flac,mp3")
    soularr.allowed_filetypes = [f.strip() for f in raw_filetypes.split(",") if f.strip()]

    # Optional statistics capture served via /api/stats. Off by default so
    # existing deployments gain no new file unless they opt in. The DB lives at
    # stats_db_path (var_dir/stats.db, set in setup_file_paths).
    soularr.enable_stats = cfg.getboolean("Statistics", "enable_stats", fallback=False)
    # Retention bounds the DB's growth. Time-based retention is primary: prune
    # albums/transfers older than N days (by recorded_at) so the stats UI's
    # longest wall-clock window is always backed by real data. 0 (default) keeps
    # everything. stats_retention_runs is an optional secondary cap on the number
    # of run rows kept; whichever prune removes more data wins.
    soularr.stats_retention_days = cfg.getint("Statistics", "stats_retention_days", fallback=0)
    soularr.stats_retention_runs = cfg.getint("Statistics", "stats_retention_runs", fallback=0)

    # === Daemon (Phase 3) ===
    # Idle sleep between daemon cycles once fully caught up. Floored at 1 (not 0):
    # a 0 interval would turn an idle daemon (nothing wanted, nothing in flight)
    # into a tight loop hammering Seekr's get_records every iteration and pegging a
    # CPU, since the interruptible sleep does not wait for a non-positive duration.
    # Default 300.
    soularr.daemon_poll_interval = max(1, cfg.getint("Daemon", "daemon_poll_interval", fallback=300))
    # Seconds to wait for slskd to become healthy at startup (and on reconnect)
    # before the first cycle. 0 = wait forever. Floored at 0. Default 300.
    soularr.slskd_startup_timeout = max(0, cfg.getint("Daemon", "slskd_startup_timeout", fallback=300))
    # Seconds between periodic folder-cache flushes in the long-lived process.
    # Floored at 0 (0 disables the periodic flush; the cache is still saved at
    # startup and shutdown by cli.main). Default 900.
    soularr.cache_flush_interval = max(0, cfg.getint("Daemon", "cache_flush_interval", fallback=900))
    # Max seconds to wait for in-flight imports to finish on graceful shutdown
    # before leaving them to complete in the background. Floored at 0. Default 60.
    soularr.shutdown_drain_seconds = max(0, cfg.getint("Daemon", "shutdown_drain_seconds", fallback=60))
    # Phase 4.2: seconds between background re-fetches of the wanted list in daemon
    # continuous mode. A refresher thread merges newly-wanted albums into the live
    # backlog and drops un-wanted ones, turning the daemon into one continuous
    # stream. 0 disables it (the daemon keeps Phase 3 discrete cycles). Floored at
    # 0. Default 1800 (30 min). Only takes effect in daemon mode with windowing on.
    soularr.wanted_refresh_interval = max(0, cfg.getint("Daemon", "wanted_refresh_interval", fallback=1800))
    # Seconds the demand-driven claim loop waits before re-checking on its own.
    # It normally claims because the DRIVER signalled that the window has room
    # the backlog cannot fill, so this is only a floor -- a periodic retry so a
    # missed or swallowed wake cannot idle the stack indefinitely. Floored at 1;
    # 0 would spin. Default 30.
    soularr.claim_poll_interval = max(1, cfg.getint("Daemon", "claim_poll_interval", fallback=30))

    # === Maintenance (the storage reaper) ===
    # Seconds between reaper passes. Floored at 0, and 0 disables the reaper
    # entirely — duplicates_dir, dupe_quarantine_dir and the untracked residue in
    # the download dir then accumulate for the operator to empty by hand, which is
    # the behaviour before this section existed. Default 21600 (6 hours): the work
    # is disk-bound and the download half runs beets, so there is nothing to gain
    # from sweeping more often than the crud accumulates.
    soularr.reap_interval = max(0, cfg.getint("Maintenance", "reap_interval",
                                              fallback=21600))
    # How old an entry must be before the reaper deletes it. Floored at 0 — a
    # NEGATIVE window would put the cutoff in the future, i.e. delete everything
    # the instant it is filed, which is the one value that makes the retention
    # window do the opposite of its job. Default 86400 (24 hours).
    soularr.reap_min_age = max(0, cfg.getint("Maintenance", "reap_min_age",
                                             fallback=86400))

    # === Offload (overflow to a storage box; soularr/offload.py) ===
    # With no sftp_host the feature is entirely off. `enabled` is separate from
    # the connection keys ON PURPOSE: to retire a box, set enabled = false and
    # keep the keys, so this stack keeps declaring the box to Seekr and PN keeps
    # draining it. Deleting the keys strands whatever the box still holds.
    def _opt(key):
        return cfg.get("Offload", key, fallback="").strip() or None
    soularr.offload_enabled = cfg.getboolean("Offload", "enabled", fallback=False)
    # pn (a PN overflow box, offload.py) or rclone (rclone_offload.py). An
    # unknown value is kept as given: rclone_offload refuses it by name.
    soularr.offload_mode = cfg.get("Offload", "mode", fallback="pn").strip().lower() or "pn"
    soularr.offload_sftp_host = _opt("sftp_host")
    soularr.offload_sftp_port = cfg.getint("Offload", "sftp_port", fallback=22)
    soularr.offload_sftp_user = _opt("sftp_user")
    soularr.offload_sftp_key_file = _opt("sftp_key_file")
    soularr.offload_known_hosts_file = _opt("known_hosts_file")
    soularr.offload_host_key_fingerprint = _opt("host_key_fingerprint")
    soularr.offload_path = _opt("path")
    soularr.offload_margin_gb = max(0.0, cfg.getfloat("Offload", "margin_gb", fallback=10.0))
    # Floored at 1: a zero cap is a pass that can never move anything.
    soularr.offload_max_gb_per_pass = max(1.0, cfg.getfloat("Offload", "max_gb_per_pass", fallback=25.0))
    soularr.offload_remote_min_free_gb = max(0.0, cfg.getfloat("Offload", "remote_min_free_gb", fallback=50.0))
    # Floored at 60 s: each pass and each refresh is an ssh round trip to the box.
    soularr.offload_retry_interval = max(60, cfg.getint("Offload", "retry_interval", fallback=600))

    # === Chat (captcha auto-responder) ===
    load_chat_settings(cfg)


def load_chat_settings(cfg):
    """
    Read the optional [Chat] section - the captcha auto-responder.

    Separate from load_settings so it can be exercised on its own, and so a
    config with no [Chat] section keeps every default. Off unless explicitly
    enabled: this feature sends messages from the operator's account.
    """
    soularr.enable_chat_captcha = cfg.getboolean(
        "Chat", "enable_chat_captcha", fallback=False)
    # Floored at 5s like the other intervals in this loader: the worker's wait is
    # shutdown_event.wait(timeout=interval), so 0 (or a negative) would turn it
    # into a tight loop hammering conversations.get_all with no sleep at all.
    soularr.chat_poll_interval = max(
        5, cfg.getint("Chat", "chat_poll_interval", fallback=60))
    soularr.chat_reply_cooldown_hours = cfg.getint(
        "Chat", "chat_reply_cooldown_hours", fallback=24)
    soularr.chat_clear_bans_on_verify = cfg.getboolean(
        "Chat", "chat_clear_bans_on_verify", fallback=True)
    raw_cues = cfg.get("Chat", "chat_extra_cues", fallback="")
    soularr.chat_extra_cues = tuple(
        c.strip() for c in raw_cues.split(",") if c.strip()
    )


def refresh_ignored_users():
    """
    Recompute soularr.ignored_users so auto-bans that have decayed are released
    mid-run, without waiting for a restart.

    ignored_users is a plain in-memory list built once at startup (load_settings),
    and it is read on the hot candidate-selection path — so ban expiry can't be
    evaluated per lookup. The long-lived daemon instead calls this on its periodic
    maintenance tick: bans decay on a scale of days, so re-reading the small
    rejected-users file every few minutes is free, and without it a daemon that
    runs for weeks would never release an expired ban.

    Rebuilt from the same two sources as startup — the config's ignored_users plus
    the non-expired persisted bans — so a peer listed in config.ini stays ignored
    forever (that is a manual, deliberate block) while only auto-bans decay.
    Best-effort: never raises, so callers need no guard.
    """
    try:
        if soularr.config is None:
            return
        raw_ignored = [
            u.strip() for u in
            soularr.config.get("Search Settings", "ignored_users", fallback="").split(",")
        ]
        bans = soularr.load_rejected_users(
            soularr.rejected_users_path, soularr.rejection_ban_decay_hours)
        corrupt = soularr.load_corrupt_users(
            soularr.corrupt_users_path, soularr.corruption_ban_decay_hours)
        soularr.ignored_users = [
            u for u in dict.fromkeys(raw_ignored + list(bans) + list(corrupt)) if u
        ]
    except Exception:
        logger.debug("Could not refresh ignored users", exc_info=True)


def initialize_runtime_state(cfg):
    """Reset in-memory caches and load the persisted folder cache."""
    soularr.search_cache = {}
    soularr.failed_folders = set()
    soularr.inflight_fetches = {}
    soularr.broken_user = []
    soularr.user_fetch_failures = {}
    # Global cap on simultaneous slskd directory fetches (see max_concurrent_fetches).
    soularr.directory_fetch_semaphore = threading.BoundedSemaphore(soularr.max_concurrent_fetches)
    soularr.user_load = {}
    # Persisted across runs so a user's rejection tally accumulates over time
    # rather than resetting every invocation; entries outside the decay window
    # are pruned on load so old rejections age out.
    soularr.user_rejections = soularr.load_rejections(soularr.rejections_path, soularr.rejection_decay_hours)
    # The corrupt-file tally, same shape and pruning (audio validation).
    soularr.user_corruptions = soularr.load_corruptions(
        soularr.corruptions_path, soularr.corruption_decay_hours)
    # Temporary album+peer download blocks, pruned to the decay window on load so
    # peers that failed long ago become eligible again.
    soularr.download_blocklist = soularr.load_download_blocklist(
        soularr.download_blocklist_path, soularr.download_block_decay_hours
    )
    # Total folder entries kept across all users (0 = unlimited). Full peer
    # directory listings are heavy, so this bounds memory regardless of TTL.
    soularr.folder_cache_max_folders = cfg.getint("Slskd", "folder_cache_max_folders", fallback=5000)
    # Phase 4.5: promote the folder-cache TTL to a global so it is also enforced on
    # every cache read and by the long-lived daemon's periodic prune, not only at
    # load. Read once here, store it, and pass the same value to load_folder_cache.
    soularr.folder_cache_ttl_hours = cfg.getint("Slskd", "folder_cache_ttl_hours", fallback=24)
    soularr.folder_cache = soularr.load_folder_cache(
        soularr.folder_cache_path,
        ttl_hours=soularr.folder_cache_ttl_hours,
        max_folders=soularr.folder_cache_max_folders,
    )
    # Parsing a large cache spikes the heap well past its steady-state size;
    # hand the freed pages back so RSS reflects what's actually live.
    soularr.trim_memory()


def initialize_api_clients():
    """Configure the thread-local SLSKD client proxy with the connection settings."""
    # timeout is forwarded to every per-thread SlskdClient the proxy builds; it is
    # the only place a timeout can be set, because HTTPAdapterTimeout discards any
    # supplied per call. getattr keeps a caller that builds clients without having
    # run load_settings (tests, tools) on the safe default rather than unbounded.
    soularr.slskd.configure(
        host=soularr.slskd_host_url, api_key=soularr.slskd_api_key,
        url_base=soularr.slskd_url_base,
        timeout=getattr(soularr, "slskd_timeout", DEFAULT_SLSKD_TIMEOUT),
    )


# The stack's fleet identity: every claim, renew and release carries worker_name,
# and check-in carries advertise_url to seekr_host_url. Changed mid-stream, the
# next heartbeat renewed every held claim under the new name, Seekr said this
# worker held none of them, and the stack abandoned them all: finished downloads
# were refused at import, the old name's leases blocked every stack until the
# TTL, and a ghost worker row stayed registered (config drive 2026-09-28, F-15).
# So a hot reload keeps the running values; a restart applies the new ones.
#
# fanout_api_key ([API] api_key) belongs here for the same reason F-04 was a
# bug: the API sidecar resolves the key it ENFORCES once, at its own start
# (api/__main__ -> resolve_control_config), while registration re-declares
# soularr.fanout_api_key to Seekr every REASSERT_INTERVAL_SECONDS. Reloaded hot,
# the next check-in handed Seekr a key the sidecar did not accept, and every
# fan-out command, queue and stats call 401ed until a restart.
_RESTART_ONLY_IDENTITY = ("worker_name", "advertise_url", "seekr_host_url",
                          "fanout_api_key")

# Secrets among them: the warning names the key and never prints its value.
_REDACTED_IDENTITY = {"fanout_api_key": "[API] api_key"}


def _keep_fleet_identity(before):
    """Undo a hot change to the fleet identity, with a warning per key."""
    for name, old in before.items():
        new = getattr(soularr, name, None)
        if old is not None and new != old:
            if name in _REDACTED_IDENTITY:
                logger.warning(
                    "config.ini changes %s, which needs a restart (the API "
                    "server enforces the key it started with); keeping the "
                    "running key until then.", _REDACTED_IDENTITY[name])
            else:
                logger.warning(
                    "config.ini changes %s from %r to %r, which needs a restart; "
                    "keeping %r until then.", name, old, new, old)
            setattr(soularr, name, old)


def maybe_reload_config():
    """
    Daemon-only: if config.ini's mtime advanced since the last read, re-read it and
    re-apply load_settings so edits take effect without a restart. Restores the
    old run-once behaviour (where each cycle was a fresh process that re-read the
    file) for the long-lived daemon.

    Safe against a half-written file: any read/parse error is logged and the stored
    mtime is left unchanged so the next tick retries once the edit settles. Returns
    True only when a reload was applied.

    Note: settings baked into runtime objects at startup are NOT picked up here and
    still need a restart — the slskd client (host/api_key/url_base, from
    initialize_api_clients), the directory_fetch_semaphore (max_concurrent_fetches),
    and logging (setup_logging). The window sizes ARE live because the monitor
    re-resolves them each poll. The fleet identity ([Seekr] worker_name,
    advertise_url, host_url) and the declared control key ([API] api_key) are
    deliberately kept: see _RESTART_ONLY_IDENTITY.
    """
    try:
        mtime = os.path.getmtime(soularr.config_file_path)
    except OSError:
        # File momentarily absent (e.g. editor doing truncate+rename); retry next tick.
        return False
    if mtime == soularr._config_mtime:
        return False
    try:
        cfg = configparser.ConfigParser(interpolation=EnvInterpolation())
        if not cfg.read(soularr.config_file_path):
            return False
        # Pre-flight the keys load_settings hard-indexes so we never apply a
        # PARTIAL config. load_settings reassigns ~50 globals one by one and is not
        # atomic: a file truncated after [Slskd] api_key but before host_url would
        # mutate the early globals, then raise KeyError on host_url, leaving the
        # daemon running a mix of new + old values. Validating the required keys up
        # front means a half-written file is rejected before any global is touched,
        # so the current settings really are kept intact (and we retry next tick).
        _required = (("Slskd", "api_key"), ("Slskd", "download_dir"),
                     ("Slskd", "host_url"), ("Seekr", "host_url"))
        for _section, _key in _required:
            if not cfg.has_option(_section, _key):
                logger.warning(
                    "config.ini changed but is missing required key [%s] %s "
                    "(likely a partial write); keeping current settings, will retry.",
                    _section, _key,
                )
                return False
        identity = {name: getattr(soularr, name, None) for name in _RESTART_ONLY_IDENTITY}
        load_settings(cfg)  # refreshes soularr.* scalars/lists + soularr.config
        _keep_fleet_identity(identity)
        # folder-cache sizing lives in initialize_runtime_state, not load_settings;
        # refresh the two cheap ints here so _maintain_folder_cache and cache reads
        # honour live edits too (the cache dict itself is left intact).
        soularr.folder_cache_max_folders = cfg.getint("Slskd", "folder_cache_max_folders", fallback=5000)
        soularr.folder_cache_ttl_hours = cfg.getint("Slskd", "folder_cache_ttl_hours", fallback=24)
    except Exception:
        # Backstop for the errors the required-key pre-flight above can't catch:
        # a parse/interpolation failure in cfg.read, or a malformed value that makes
        # getint/getfloat raise (e.g. a half-written numeric line). Leave the applied
        # globals as-is (load_settings may have partially run) and, critically, leave
        # _config_mtime unchanged so the next tick retries once the edit settles.
        logger.warning("config.ini changed but could not be reloaded (will retry).", exc_info=True)
        return False
    soularr._config_mtime = mtime
    logger.info("Reloaded config.ini after on-disk change.")
    return True
