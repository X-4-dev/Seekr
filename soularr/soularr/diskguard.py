"""
Disk-headroom admission gate.

Soularr decides what to admit from the wanted list and the download window alone;
neither knows how much room is left on the volume the transfers land in. A large
enough wanted list therefore fills the disk, and a full disk fails every in-flight
transfer AND the beets import tail at once — the two things that would otherwise
drain the backlog.

This gate stops that the way an operator would: below a configured headroom it
suspends admission of NEW albums, leaving the in-flight ones to download and
import to completion, and it starts admitting again once enough space has been
freed. Same shape as the slskd availability gate it sits beside in the poll loop.

Two thresholds, not one. ``disk_headroom_gb`` is where admission stops;
``disk_resume_gb`` is where it starts again, and it is deliberately allowed to be
higher so there is a band between them. Without that band a disk hovering at the
floor flaps admission on and off every 5s poll — each newly admitted album pushing
it back under, each completed import lifting it back over.

The gate has its OWN event (``soularr.disk_pause_event``) rather than sharing
``pause_event`` with the operator's pause. They are ORed together at the two
admission sites, so either alone suspends admission, but neither can clear the
other: freeing disk space must not restart a downloader an operator paused
deliberately, pressing Resume must not talk the daemon into filling a disk still
below its floor, and the force-import pass's ``_pause_was_set`` bookkeeping (see
tasks.py) must keep restoring exactly the pause it found.

The headroom is sized against the WINDOW, not the disk. This gate stops
*admission*; albums already admitted keep writing into the headroom until they
finish, and there can be up to ``max_admitted_albums`` of them. So the headroom
has to be at least a full window's worth of album (ceiling x average album size)
before it actually prevents a full disk rather than merely slowing one down — with
the shipped ceiling of 50 that is tens of GB, not 10. Metering the in-flight bytes
instead would be the tighter design, but slskd reports per-file progress rather
than a per-album remaining size, so it would be an estimate too; the headroom is
the honest version of the same guess.

Unlike ``slskd_available()``, which fails CLOSED because dropping albums from the
wanted list is unrecoverable, this one fails OPEN: a measurement that raises (a
mistyped path, an unmounted volume) does not gate. The feature is opt-in, and a
bad path silently wedging the whole pipeline for good is the worse failure. It
fails open LOUDLY though — see the ``_unmeasurable_warned`` latch — because a
gate that quietly protects nothing is indistinguishable from one that works.
"""
import json
import os
import shutil
import logging

import soularr

logger = logging.getLogger("soularr")

_GB = 1024 ** 3

# Most recent successful free-space measurement, in bytes, or None when the gate
# is off or the last measurement failed. Published in status.json (see
# disk_pause_fields) so the panel can say how much room is actually left rather
# than only that something is paused. Written on the daemon's main thread (the
# poll loop / cycle top), read by the same, like _last_control_nonce.
_last_free_bytes = None

# Transition latch for the "enabled but unmeasurable" warning below. Failing open
# is right, but failing open SILENTLY is the worst of both: a headroom set against
# a path that does not exist inside the container yields a gate that never fires
# and never says why, and the operator finds out when the disk fills anyway. So it
# is announced -- once per outage rather than once per 5s poll, like the pause and
# resume lines, and re-armed by a successful measurement so a flapping volume warns
# each time it goes.
_unmeasurable_warned = False

# Whether this process has read the persisted pause back yet (see _restore_latch).
# Once per process, on the first evaluation, which is before the first claim.
_latch_restored = False

# Whether the "held for the offload" line has been logged for the current hold:
# once per hold, not once per 5s poll for the length of a move.
_offload_hold_logged = False

# Whether the last evaluation kept the pause ONLY for the offload (free space
# was past the resume threshold). Published as offload_hold in status.json, so
# the panel does not tell an operator with 40GB free that the disk is short.
_offload_holding = False


def reset():
    """Drop the cached measurement + latches, as a new process has (test hook)."""
    global _last_free_bytes, _unmeasurable_warned, _latch_restored, _offload_hold_logged
    global _offload_holding
    _last_free_bytes = None
    _unmeasurable_warned = False
    _latch_restored = False
    _offload_hold_logged = False
    _offload_holding = False


def _persist_latch(paused):
    """
    Record which side of the hysteresis band the gate is on, for the next process.

    The gate is a latch: between ``disk_headroom_gb`` and ``disk_resume_gb`` the
    measurement alone cannot say whether admission is paused — only the history
    can. Holding that history in ``disk_pause_event`` alone meant a restart in the
    band (where a paused disk spends most of its pause) came back UNPAUSED and
    claimed a full window into a disk still out of room. The operator's pause
    never had that problem: control.json is re-read on start.

    Best effort: a write that fails costs only that behaviour across a restart,
    never the gate itself.
    """
    path = soularr.disk_pause_file_path
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"paused": bool(paused)}, f)
        os.replace(tmp, path)
    except OSError:
        logger.warning("Could not record the disk pause in %s; a restart inside "
                       "the resume band will not remember it.", path, exc_info=True)


def _forget_latch():
    """
    A disabled gate has no history to carry: drop a pause persisted before it was
    turned off, so turning it back on later does not resurrect it. Once per
    process — this branch runs every poll on installs that never enabled the gate.
    """
    global _latch_restored
    if _latch_restored:
        return
    _latch_restored = True
    path = soularr.disk_pause_file_path
    if path and os.path.exists(path):
        _persist_latch(False)


def _restore_latch():
    """Re-assert a disk pause the previous process left standing (once per process)."""
    global _latch_restored
    if _latch_restored:
        return
    _latch_restored = True
    path = soularr.disk_pause_file_path
    if not path:
        return
    try:
        with open(path) as f:
            paused = json.load(f).get("paused") is True
    except FileNotFoundError:
        return
    except (OSError, ValueError, AttributeError):
        logger.warning("Ignoring unreadable disk pause state in %s.", path,
                       exc_info=True)
        return
    if paused and not soularr.disk_pause_event.is_set():
        # Set before the thresholds are compared, so the band keeps it and the
        # resume threshold is what clears it — exactly as if never restarted.
        soularr.disk_pause_event.set()
        logger.info("Admission was disk-paused before the restart; restoring the "
                    "pause until free space on %s reaches the resume threshold.",
                    soularr.slskd_download_dir)


def disk_free_bytes(path):
    """
    Free bytes on the volume holding `path`, or None when that cannot be measured.

    Never raises: every failure mode of the measurement (missing path, unmounted
    volume, permissions) reads the same to the caller, which fails open.
    """
    if not path:
        return None
    try:
        return shutil.disk_usage(path).free
    except Exception:
        logger.debug("Could not measure free space on %s", path, exc_info=True)
        return None


def _release(reason):
    """Clear a standing disk pause, logging only if one was actually set."""
    global _last_free_bytes, _offload_hold_logged
    # Any release ends the hold, so the next one is announced again.
    _offload_hold_logged = False
    if soularr.disk_pause_event.is_set():
        soularr.disk_pause_event.clear()
        _persist_latch(False)
        logger.info("Disk headroom gate released (%s); resuming admission.", reason)
    _last_free_bytes = None


def check_disk_gate():
    """
    Evaluate the headroom gate against the slskd download volume, set or clear
    ``soularr.disk_pause_event`` accordingly, and return True when admission is
    currently disk-paused.

    Called once per windowed poll and once per discrete cycle, so it logs on
    TRANSITIONS only — a gate that logged every poll would bury the rest of the
    log for the length of the outage.
    """
    global _last_free_bytes, _unmeasurable_warned, _offload_hold_logged, _offload_holding
    _offload_holding = False
    headroom_gb = soularr.disk_headroom_gb or 0
    if headroom_gb <= 0:
        # Off. Release rather than leave a standing pause: the daemon re-reads
        # config.ini mid-life (maybe_reload_config), so an operator turning the
        # feature off must not be left with a pause nothing can clear.
        _release("disabled")
        _forget_latch()
        return False

    free = disk_free_bytes(soularr.slskd_download_dir)
    if free is None:
        # Fail open — see the module docstring — but never quietly. This is the
        # branch a misconfigured path lands in, and an operator who has set a
        # headroom is entitled to know the gate protecting the disk is doing
        # nothing at all.
        if not _unmeasurable_warned:
            logger.warning(
                "disk_headroom_gb is set to %.1fGB but the free space on %s cannot "
                "be measured — the disk headroom gate is INERT and admission is "
                "unrestricted. Check the path exists inside the container and its "
                "volume is mounted.", headroom_gb, soularr.slskd_download_dir,
            )
            _unmeasurable_warned = True
        _release("unmeasurable")
        return False
    _unmeasurable_warned = False
    _last_free_bytes = free
    # Only once a measurement exists: a volume not yet mounted at boot must not
    # spend the persisted pause on the fail-open release above.
    _restore_latch()

    # A resume threshold below the pause threshold would resume into a disk still
    # under its floor and re-pause on the very next poll, forever. Clamped, so the
    # worst a misconfiguration costs is no hysteresis band.
    resume_gb = max(soularr.disk_resume_gb or 0, headroom_gb)
    if not soularr.disk_pause_event.is_set():
        if free <= headroom_gb * _GB:
            soularr.disk_pause_event.set()
            _persist_latch(True)
            logger.warning(
                "Only %.1fGB free on %s (headroom is %.1fGB) — pausing admission of "
                "new albums. In-flight downloads continue; admission resumes at "
                "%.1fGB free.",
                free / _GB, soularr.slskd_download_dir, headroom_gb, resume_gb,
            )
    elif free >= resume_gb * _GB:
        if soularr.rclone_offload.holds_admission():
            # [Offload] mode = rclone: admission waits for the move to finish,
            # not for the space it has freed so far. See
            # rclone_offload.holds_admission.
            _offload_holding = True
            if not _offload_hold_logged:
                logger.info(
                    "%.1fGB free on %s (resume threshold is %.1fGB), but admission "
                    "stays paused until the offload to %s has finished.",
                    free / _GB, soularr.slskd_download_dir, resume_gb,
                    soularr.offload_sftp_host,
                )
                _offload_hold_logged = True
        else:
            _offload_hold_logged = False
            soularr.disk_pause_event.clear()
            _persist_latch(False)
            logger.info(
                "%.1fGB free on %s (resume threshold is %.1fGB) — resuming "
                "admission of new albums.", free / _GB, soularr.slskd_download_dir,
                resume_gb,
            )
    return soularr.disk_pause_event.is_set()


def disk_pause_fields():
    """
    The pause-related fields for status.json, merged into the drivers' existing
    update_status calls (rather than written separately) so a poll still costs one
    status write.

    ``state`` stays "paused" for either kind of pause, so every existing reader —
    Seekr's downloader panel, the Docker healthcheck — behaves exactly as before;
    ``pause_reason`` is what lets a panel distinguish them. ``disk_free_gb`` is the
    last successful measurement, and is None rather than stale or invented when the
    gate is off or the measurement failed. ``offload_hold`` is True while the disk
    pause stands only because an rclone offload has not finished.
    """
    operator = soularr.pause_event.is_set()
    disk = soularr.disk_pause_event.is_set()
    if operator and disk:
        reason = "operator+disk"
    elif operator:
        reason = "operator"
    elif disk:
        reason = "disk"
    else:
        reason = None
    return {
        "pause_reason": reason,
        "disk_free_gb": (None if _last_free_bytes is None
                         else round(_last_free_bytes / _GB, 1)),
        "offload_hold": disk and _offload_holding,
    }
