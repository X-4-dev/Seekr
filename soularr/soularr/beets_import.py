"""
Optional beets import backend.

When soularr.use_beets is on, process_completed_album drives `beet import -q` on a
completed album's staging folder instead of the built-in music_tag tagger. beets
autotags the album against MusicBrainz, writes the full MusicBrainz ID set (the
Album / Release Group / Artist Ids that Seekr's scan matches on), and — with
`move: yes` and `directory: <processed_dir>` in its config — moves and renames a
confident match into the processed dir itself. An album MusicBrainz can't
confidently match is left in place (quiet_fallback: skip); the caller parks it in
needs_review_dir for a later manual `beet import`.

This module is a thin, testable wrapper around the beets CLI: it invokes beets,
then classifies the outcome by whether audio files remain in the staging folder
(beets empties them on a successful, moved import). It never moves files itself.
"""
import os
import shutil
import logging
import threading
from datetime import datetime

import soularr

logger = logging.getLogger("soularr")

# Serialises `beet import` invocations across import threads. The monitor launches
# one import thread per completed album, but every beets run shares one SQLite
# library (config.yaml `library:`) and one import log; concurrent `beet` processes
# race on the database ("database is locked" -> non-zero exit -> the album is left
# journaled "importing" until the next restart). MusicBrainz throttles to ~1 req/s
# process-wide anyway, so serialising costs no real throughput.
_beets_lock = threading.Lock()

# Image-baked beets config (copied in by the Dockerfile). The wrapper seeds it into
# beets_config_dir on demand so `beet` always runs against a configured dir even
# when beets_config_dir was pointed away from the container's BEETSDIR env (which
# run.sh seeds on first boot). Without this a mismatch would leave `beet` on its own
# default config — no `directory`/`move` — silently sending every album to review.
_IMAGE_BEETS_CONFIG = "/app/beets/config.yaml"

# Audio extensions used to detect whether beets imported (i.e. moved) the album's
# tracks out of the staging folder. Lower-case, no leading dot.
_AUDIO_EXTENSIONS = frozenset({
    "flac", "mp3", "m4a", "aac", "alac", "ogg", "oga", "opus", "wav",
    "wma", "ape", "wv", "aiff", "aif", "mpc", "dsf",
})

# Default ceiling (seconds) for a single `beet import`. MusicBrainz throttles to
# ~1 req/s and beets fetches several candidate releases per album, so a large album
# legitimately takes a while; this only guards against a genuinely hung import
# blocking the import thread forever (a timeout is raised and recovery retries it).
BEET_IMPORT_TIMEOUT = 900


def needs_review_log_path():
    """
    Path to the beets `--log` file recording albums parked for manual review.

    Lives in the beets config dir (default /data/beets) so it sits on the persistent
    /data mount beside the beets library and config. beets' import log records ONLY
    skipped / duplicate / error albums (never a successful import), so this file is
    exactly the needs-review queue: one line per parked album. Soularr never prunes
    it — the operator owns it and the `soularr.review` tool reads it (see that module).
    """
    return os.path.join(soularr.beets_config_dir or "/data/beets", "needs_review.log")


def _audio_files_present(folder):
    """True if any audio file (by extension) remains anywhere under `folder`."""
    for _root, _dirs, names in os.walk(folder):
        for name in names:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in _AUDIO_EXTENSIONS:
                return True
    return False


def _ensure_beets_config(config_dir):
    """
    Seed the image-baked beets config into config_dir if it has none, so `beet`
    never runs against an unconfigured dir. Idempotent (never overwrites an existing
    config, so operator edits are preserved) and best-effort: a missing image seed
    (e.g. a non-Docker dev run) or a copy error is logged and left for beets to
    resolve via its own config lookup.
    """
    target = os.path.join(config_dir, "config.yaml")
    if os.path.exists(target):
        return
    if not os.path.exists(_IMAGE_BEETS_CONFIG):
        logger.debug(
            "beets: no config at %s and no image seed at %s; letting beets resolve "
            "its own config.", target, _IMAGE_BEETS_CONFIG,
        )
        return
    try:
        os.makedirs(config_dir, exist_ok=True)
        shutil.copyfile(_IMAGE_BEETS_CONFIG, target)
        logger.info("beets: seeded config into %s", target)
    except OSError:
        logger.exception("beets: could not seed config into %s", config_dir)


def review_queue_snapshot(review_dir):
    """
    List the album folders currently sitting in `review_dir` (needs_review_dir):
    the LIVE manual-import queue. Unlike the stats-history "review" list, an album
    an operator has since imported (and thus removed from the folder) drops off.

    Returns {"configured": bool, "albums": [...]}, albums newest-parked first,
    each carrying the folder name, file/audio counts, total bytes, and the
    parked-at folder mtime (stats TS format, so UIs can render it like
    recorded_at). A falsy review_dir reports configured=False; a configured but
    missing/unreadable dir is an empty queue. Best-effort and read-only — this
    feeds an API endpoint, so OS errors yield an empty/partial listing, never an
    exception.
    """
    if not review_dir:
        return {"configured": False, "albums": []}
    result = {"configured": True, "albums": []}
    try:
        entries = os.listdir(review_dir)
    except OSError:
        return result
    albums = []
    for name in entries:
        folder = os.path.join(review_dir, name)
        if not os.path.isdir(folder):
            continue
        files = audio = 0
        total_bytes = 0
        parked_at = None
        try:
            parked_at = datetime.fromtimestamp(
                os.path.getmtime(folder)).strftime("%Y-%m-%dT%H:%M:%S")
        except (OSError, OverflowError, ValueError):
            pass
        for root, _dirs, names in os.walk(folder):
            for fname in names:
                files += 1
                ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                if ext in _AUDIO_EXTENSIONS:
                    audio += 1
                try:
                    total_bytes += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
        albums.append({
            "folder": name,
            "files": files,
            "audio_files": audio,
            "bytes": total_bytes,
            "parked_at": parked_at,
        })
    albums.sort(key=lambda a: a["parked_at"] or "", reverse=True)
    result["albums"] = albums
    return result


def beets_import_album(staging_folder):
    """
    Run `beet import -q` on `staging_folder` and classify the outcome.

    Returns one of:
      "imported"     - beets confidently matched the album and moved its tracks into
                       the beets library (processed_dir); no audio remains in staging.
      "needs_review" - beets could not confidently match it (quiet_fallback: skip),
                       so the audio is still in staging for the caller to park in
                       needs_review_dir.

    Raises RuntimeError on a hard beets failure (non-zero exit, timeout, or `beet`
    not found) so the caller leaves the album journaled "importing" for recovery
    rather than deleting it from the wanted list on a transient failure.

    Idempotent for import recovery: a missing staging folder, or one with no audio
    left, is treated as already-imported ("imported") — a prior interrupted run
    already moved the tracks — instead of re-invoking beets on nothing.
    """
    if not os.path.isdir(staging_folder) or not _audio_files_present(staging_folder):
        logger.info(
            "beets: no audio in %s (already imported by a prior run?); treating as imported.",
            staging_folder,
        )
        return "imported"

    config_dir = soularr.beets_config_dir or "/data/beets"
    soularr._ensure_beets_config(config_dir)
    # `-l` records WHY each album is left unimported (skip / duplicate / error) into
    # the needs-review log, which the on-demand `soularr.review` tool later walks to
    # drive a manual `beet import`. The CLI flag overrides config.yaml's `log:` so the
    # location is guaranteed even against an already-seeded, unedited config.
    cmd = ["beet", "import", "-q", "-l", needs_review_log_path(), staging_folder]
    env = {**os.environ, "BEETSDIR": config_dir}
    logger.info("beets: importing %s", staging_folder)
    try:
        with _beets_lock:
            result = soularr.subprocess.run(
                cmd, env=env, capture_output=True, text=True, timeout=BEET_IMPORT_TIMEOUT,
            )
    except FileNotFoundError as exc:
        # `beet` binary missing (beets not installed in the image). A hard error:
        # every album would fail identically, so surface it loudly via the caller.
        raise RuntimeError("beets is not installed (`beet` not found on PATH)") from exc
    except soularr.subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"beets import timed out after {BEET_IMPORT_TIMEOUT}s: {staging_folder}"
        ) from exc

    if result.stdout:
        logger.debug("beets stdout: %s", result.stdout.strip())
    if result.stderr:
        logger.debug("beets stderr: %s", result.stderr.strip())
    if result.returncode != 0:
        raise RuntimeError(
            f"beets import failed (exit {result.returncode}) for {staging_folder}: "
            f"{(result.stderr or result.stdout or '').strip()[:500]}"
        )

    # beets (move: yes) relocates a matched album's tracks out of staging. Audio
    # still present => it was skipped (quiet_fallback: skip) and needs review.
    if _audio_files_present(staging_folder):
        logger.warning(
            "beets: no confident MusicBrainz match for %s; needs manual review.",
            staging_folder,
        )
        return "needs_review"
    logger.info("beets: imported %s", staging_folder)
    return "imported"
