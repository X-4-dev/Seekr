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
import logging

import soularr

logger = logging.getLogger("soularr")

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


def _audio_files_present(folder):
    """True if any audio file (by extension) remains anywhere under `folder`."""
    for _root, _dirs, names in os.walk(folder):
        for name in names:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in _AUDIO_EXTENSIONS:
                return True
    return False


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

    cmd = ["beet", "import", "-q", staging_folder]
    env = {**os.environ, "BEETSDIR": soularr.beets_config_dir or "/data/beets"}
    logger.info("beets: importing %s", staging_folder)
    try:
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
