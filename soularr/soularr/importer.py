"""
Import & post-download processing: staging completed albums into the import
folder, tagging audio files, and rolling back on failure.
"""
import os
import re
import json
import time
import shutil
import functools
import logging

import music_tag

import soularr
from soularr import claims
from soularr.beets_import import _is_audio

logger = logging.getLogger("soularr")

# slskd (C#) never overwrites: when the destination path already exists it writes
# "<stem>_<DateTime.Ticks><ext>" instead. Ticks are 100ns intervals since 0001-01-01,
# so a present-day value is 18 digits (e.g. 639193163838853764 ~= 2025.6 years).
# The 17-19 range tolerates the boundaries without matching an ordinary numeric
# suffix a peer might use ("song_2020.flac", "track_01.flac"). Canonical definition
# for the whole package -- staging_guard builds its suffix-strip pattern from it.
# Albums are staged one level BELOW the slskd download dir rather than beside the
# peer folders in it.
#
# slskd downloads into download_dir/<last component of the remote folder>, and
# Soularr names staging folders "Artist - Title (Year)" -- exactly the convention
# Soulseek peers use for their own folders. While staging sat directly in
# download_dir, a second album could legitimately match a peer folder whose basename
# equalled a first album's STAGING folder; its import then moved files straight out
# of that staging folder, and the first album failed its completeness check for
# precisely the stolen track ("1 of N expected file(s) missing").
#
# A source folder is ALWAYS exactly one level under download_dir, so a staging path
# two levels down cannot collide with one -- the fix is structural, not a guard.
# Staying under download_dir keeps every move an intra-filesystem rename.
STAGING_SUBDIR = ".staging"

# A journaled import that raises is re-driven on every start, and nothing counted
# how often. That is an unbounded loop over a deterministic failure: album 9961234
# raised ENAMETOOLONG on a 270-byte folder name and retried identically from
# 2026-08-31 to 2026-09-02, surfacing only because an operator read the log.
#
# After this many failed attempts the album is PARKED: kept, with its downloaded
# files, in the journal under IMPORT_STATE_FAILED, out of the retry rotation and
# named loudly. Parking is NOT un-wanting -- nothing was learned about whether the
# album is obtainable, so it stays wanted and its bytes stay on disk. A force
# import un-parks it, which is the operator's "I fixed the cause, try again".
MAX_IMPORT_RECOVERY_ATTEMPTS = 5
IMPORT_STATE_FAILED = "import_failed"

TICKS_PATTERN = r"\d{17,19}"
_TICKS_RE = re.compile(r"^(?P<stem>.+)_(?P<ticks>" + TICKS_PATTERN + r")(?P<ext>\.[^.]+)$")


def find_renamed_orphans(src_folder, filename):
    """
    Every slskd write-conflict rename of `filename` present in `src_folder`.

    Used by failure cleanup, where the album is being abandoned wholesale, so all
    variants of the tracked stem go regardless of size. Scoped to this one stem: two
    remote folders sharing a basename map to the same local directory, so a broader
    sweep could delete a co-located album's files.
    """
    stem, _, ext = filename.rpartition(".")
    if not stem:
        return []
    ext = "." + ext
    try:
        names = os.listdir(src_folder)
    except OSError:
        return []
    found = []
    for name in names:
        m = _TICKS_RE.match(name)
        if m and m.group("stem") == stem and m.group("ext") == ext:
            path = os.path.join(src_folder, name)
            if os.path.isfile(path):
                found.append(path)
    return found


def find_renamed_source(src_folder, filename, expected_size):
    """
    Locate a slskd write-conflict rename of `filename` inside `src_folder`.

    Soularr addresses downloads by their exact remote basename, so a renamed file is
    invisible to it: the album fails with "Source file missing", returns to the wanted
    list, is re-downloaded into the same folder and collides again - a self-amplifying
    loop that litters the folder with orphans and, once they reach a staging folder,
    parks the album in needs-review (beets weights unmatched_tracks at 99.0).

    Returns the full path of the ONE unambiguous candidate whose size matches
    `expected_size`, else None. Deliberately conservative: zero candidates, more than
    one, or an unknown expected size all yield None so the caller keeps its existing
    rollback behaviour rather than staging a file we cannot positively identify.
    """
    if not expected_size:
        return None
    stem, _, ext = filename.rpartition(".")
    if not stem:
        return None
    ext = "." + ext
    try:
        names = os.listdir(src_folder)
    except OSError:
        return None
    matches = []
    for name in names:
        m = _TICKS_RE.match(name)
        if not m or m.group("stem") != stem or m.group("ext") != ext:
            continue
        path = os.path.join(src_folder, name)
        try:
            if os.path.isfile(path) and os.path.getsize(path) == expected_size:
                matches.append(path)
        except OSError:
            continue
    if len(matches) != 1:
        if matches:
            logger.warning(
                "Multiple slskd-renamed candidates for %s in %s; cannot identify the "
                "real file, leaving the album to fail for re-search.", filename, src_folder,
            )
        return None
    return matches[0]


def _block_rollback_peers(album_data):
    """
    Charge each peer that supplied this album ONE download failure for it, after a
    staging rollback failed the album for re-search.

    A rollback leaves the downloaded files where slskd put them, and the album goes
    straight back to the wanted list. Nothing in the failed entry records which peer
    it came from (_failed_entry_from_album_data carries id/title/artistName only), so
    the re-search was free to pick the same peer and download the whole album a second
    time into a folder that still held the first copy. slskd never overwrites, so
    every file of the second copy landed as "<stem>_<ticks><ext>" -- the all-suffixed
    folders the nl3 residue survey found. See
    docs/handoff-2026-09-19-soularr-double-downloads.md §2 and §7.1 B.

    ONE failure each, not the threshold. Unlike a coverage failure -- a deterministic
    fact about a specific folder, which _coverage_ok charges in full -- a rollback is
    usually OUR fault, not the peer's, so it is recorded as an ordinary per-peer
    download failure: enough to steer the immediate retry elsewhere, not enough to
    exclude a good peer from an album it can actually serve. A peer that really does
    fail every time still accumulates its way to a block.

    Containment, not a cure: the cure is not staging before the bytes land
    (monitor._album_bytes_landed), which removes the cause of all 114 rollbacks
    observed in the test environment. Best-effort; never raises.
    """
    if not soularr.enable_download_blocklist:
        return
    peers = sorted({f["username"] for f in album_data["files"] if f.get("username")})
    if not peers:
        return
    try:
        for username in peers:
            soularr.block_album_user(
                soularr.download_blocklist, album_data.get("album_id"), username,
                soularr.max_peer_download_failures,
            )
        soularr.save_download_blocklist(
            soularr.download_blocklist_path, soularr.download_blocklist)
    except Exception:
        logger.warning(
            "Could not record a download failure against %s after rolling back "
            "%s - %s; the re-search may return to the same peer.",
            ", ".join(peers), album_data.get("artist"), album_data.get("title"),
            exc_info=True,
        )


def _failed_entry_from_album_data(album_data):
    """Build a minimal failed_grab-shaped dict (id/title/artistName) from in-flight album_data."""
    return {
        "id": album_data["album_id"],
        "title": album_data["title"],
        "artistName": album_data["artist"],
    }


def _sized_source(src_folder, src_file, file):
    """
    The file to stage for tracked `file`: the one under its tracked name, unless that
    holds the wrong number of bytes and exactly one slskd rename of it holds the size
    slskd reported -- then that rename.

    slskd never overwrites: when the tracked name is taken it writes the download as
    "<stem>_<ticks><ext>". A leftover under the tracked name (an untracked transfer
    from an earlier grab of the same folder, often another edition) was then staged
    in place of the real download, and beets discarded a good album over the wrong
    track (untracked.py). The leftover is disposed of per residue_action.

    Anything else keeps the old behaviour: a matching size, an unknown size, no
    unambiguous rename, or a missing file (the FileNotFoundError path handles that).

    The size is slskd's own byte count, live record first -- the same one
    slskd_ops.unlanded_files judges the album landed by, which it must agree with.
    """
    expected = soularr.slskd_ops._expected_local_size(file)
    if not expected:
        return src_file
    try:
        actual = os.path.getsize(src_file)
    except OSError:
        return src_file
    if actual == expected:
        return src_file
    name = os.path.basename(src_file)
    renamed = soularr.find_renamed_source(src_folder, name, expected)
    if renamed is None:
        logger.warning(
            f"{name} is {actual} bytes, not the {expected} slskd reported, and no renamed "
            f"copy has that size; staging it as it is.")
        return src_file
    logger.warning(
        f"{name} under the tracked name is {actual} bytes, not {expected}: a leftover "
        f"from an earlier download into this folder. Staging slskd's renamed copy "
        f"{os.path.basename(renamed)} instead.")
    soularr.dispose_residue([src_file], "wrong-sized file under a tracked name")
    return renamed


def move_files_to_import_folder(album_data, import_folder_fullpath, failed_grab, recovering=False):
    """
    Moves all album files into the staging import folder.
    Returns (rm_dirs, success). On failure, rolls back all moved files and cleans up.

    Completeness is enforced: every tracked file must end up in the staging folder.
    A missing source file, a move error, or any expected file not present after the
    moves rolls the whole album back and fails it (so it returns to the wanted list
    and is re-searched) rather than staging the album truncated. The album was only
    handed here after every file reached "Completed, Succeeded", so a file missing
    now is an anomaly, not the normal case.

    Coverage is enforced too (_coverage_ok): the tracked set must account for the
    release's whole track count, so an album that was grabbed short — rather than one
    that lost files on the way here — is failed and re-searched instead of being
    staged and parked for review. This is the last point at which that is still
    fixable by trying another peer. Alone among the failure exits it also DELETES the
    downloaded files (_discard_downloaded_sources): the retry is deliberately going
    to a different peer, so these bytes are never wanted again and leaving them would
    poison the folder the replacement downloads into.

    `recovering` marks a startup re-drive of an interrupted import (Phase 4.8). With
    the beets backend, a prior run may have gotten as far as `beet import` moving
    files out of staging into the library before the album was unjournaled — so on a
    recovery pass a file missing from BOTH the source and the staging folder is
    treated as consumed by that prior import (marked file["beets_consumed"], exempt
    from the completeness check) instead of failing the album, which would re-download
    an album that is already (partly or wholly) in the library.
    """
    rm_dirs = []
    moved_files_history = []
    # Destination paths already claimed this run. Two tracked files landing on the
    # same staging path would silently overwrite each other, and the completeness
    # check below cannot see it -- both import_paths point at the one surviving file
    # -- so the album would reach the tagger a track short and be parked for "missing
    # tracks" with no error logged anywhere.
    claimed_dsts = {}

    def _rollback(block_peers=True):
        # Undo every move performed so far, drop the (now-empty) staging folder,
        # and record the album as failed. Shared by all failure exits below so a
        # partially-staged album never lingers half-moved.
        #
        # block_peers steers the re-search away from the folder the rolled-back
        # files are sitting in (_block_rollback_peers). The coverage exit passes
        # False: _coverage_ok has already charged those peers itself, with the
        # attribution logic that case needs, and it deletes the files anyway.
        for src, dst in reversed(moved_files_history):
            try:
                shutil.move(dst, src)
            except Exception:
                logger.exception(f"Critical failure during rollback: could not move {dst} back to {src}")
        try:
            os.rmdir(import_folder_fullpath)
        except OSError:
            logger.warning(f"Could not remove staging directory {import_folder_fullpath}")
        if block_peers:
            soularr._block_rollback_peers(album_data)
        failed_grab.append(soularr._failed_entry_from_album_data(album_data))

    for file in album_data["files"]:
        file_folder = file["file_dir"].split("\\")[-1]
        filename = file["filename"].split("\\")[-1]
        src_folder = os.path.join(soularr.slskd_download_dir, file_folder)
        if src_folder not in rm_dirs:
            rm_dirs.append(src_folder)
        src_file = os.path.join(src_folder, filename)
        if "disk_no" in file and "disk_count" in file and file["disk_count"] > 1:
            filename = f"Disk {file['disk_no']} - {filename}"
        dst_file = os.path.join(import_folder_fullpath, filename)
        if dst_file in claimed_dsts:
            logger.error(
                f"Two tracked files stage to the same path for "
                f"{album_data['artist']} - {album_data['title']}: "
                f"{claimed_dsts[dst_file]} and {file['filename']} both map to "
                f"{os.path.basename(dst_file)}. Staging would silently drop a track, "
                f"so rolling back and failing the album for re-search."
            )
            _rollback()
            return rm_dirs, False
        claimed_dsts[dst_file] = file["filename"]
        file["import_path"] = dst_file
        try:
            # Its own name: src_file stays the tracked path, which the
            # FileNotFoundError branch below looks renames up by.
            source = _sized_source(src_folder, src_file, file)
            shutil.move(source, dst_file)
            moved_files_history.append((source, dst_file))
        except FileNotFoundError:
            # Phase 4.8 idempotency: re-running an import that was interrupted
            # mid-move (e.g. a shutdown-drain timeout killed the import thread), the
            # source is gone because a prior attempt already moved THIS file into the
            # staging folder. If it is already present at dst at the expected size,
            # treat it as already-moved and continue rather than rolling back. It is
            # deliberately NOT added to moved_files_history: a later rollback must not
            # move a previously-staged file back to a source that no longer exists.
            if os.path.isfile(dst_file) and os.path.getsize(dst_file) == file.get("size"):
                logger.info(f"File already staged (resuming interrupted import): {dst_file}")
                continue
            # Beets recovery: the prior run's `beet import` moved this file out of
            # staging into the library before the album could be unjournaled. Mark it
            # consumed and carry on, so the beets branch can classify the album (all
            # files consumed => beets_import_album's idempotent already-imported path;
            # some staged => beets retries just the remainder). Requires dst to be
            # truly absent — a partial file at dst still fails below.
            #
            # AND requires evidence that a beets import actually ran for this album
            # (journaled by _import_with_beets). "Missing from source and staging"
            # on its own is not that evidence: it is equally the signature of files
            # deleted by hand, or of an album whose staging folder was NEVER created
            # because an earlier step raised. Album 9961234 was exactly the latter --
            # os.makedirs had failed on every attempt, so no beets run could
            # possibly have consumed anything, yet this branch would have marked all
            # of its files consumed, passed the completeness check on an EMPTY
            # folder, and let _import_with_beets drop it from the wanted list ("in
            # BOTH outcomes the album is dropped"). That silently un-wants an album
            # that was never imported and whose bytes are gone.
            #
            # Unflagged albums fall through to the rollback below: re-searched and
            # re-downloaded. Wasteful when a beets import really did consume them
            # and the flag was lost to an unlucky crash, but wasteful in the safe
            # direction -- the album survives.
            if (recovering and soularr.use_beets
                    and album_data.get("beets_import_started")
                    and not os.path.exists(dst_file)):
                logger.info(
                    f"File absent from source and staging during import recovery "
                    f"(consumed by a prior beets import): {os.path.basename(dst_file)}"
                )
                file["beets_consumed"] = True
                continue
            # slskd renames on write-conflict rather than overwriting, so the file may
            # be sitting right here as "<stem>_<ticks><ext>". Adopt it (under the
            # EXPECTED name, so beets sees a clean tracklist) when it can be identified
            # unambiguously; otherwise fall through to the rollback below unchanged.
            # NB: look up by the SOURCE basename, not `filename` - the latter has
            # already had the "Disk N - " staging prefix applied for multi-disc albums.
            renamed = soularr.find_renamed_source(
                src_folder, os.path.basename(src_file), file.get("size"))
            if renamed is not None:
                logger.info(
                    "Adopting slskd-renamed source %s as %s",
                    os.path.basename(renamed), filename,
                )
                shutil.move(renamed, dst_file)
                moved_files_history.append((src_file, dst_file))
                continue
            # Source file is missing even though the album was reported complete and
            # the destination isn't a valid already-staged copy. Staging would produce
            # a truncated album, so roll back and fail it for re-search.
            logger.error(
                f"Source file missing at import, cannot stage complete album: {src_file}. "
                f"Rolling back and failing album for re-search."
            )
            _rollback()
            return rm_dirs, False
        except Exception:
            logger.exception(f"Failed to move: {file['filename']} to staging folder. Rolling back...")
            _rollback()
            return rm_dirs, False
    # Completeness check: every tracked file must now be present in the staging
    # folder. Guards against a file vanishing between its move and this point (e.g.
    # an external tool sweeping the folder) or otherwise not landing where expected,
    # so an album is never staged for import with files missing.
    missing = [file["import_path"] for file in album_data["files"]
               if not file.get("beets_consumed") and not os.path.isfile(file["import_path"])]
    if missing:
        logger.error(
            f"Completeness check failed for {album_data['artist']} - {album_data['title']}: "
            f"{len(missing)} of {len(album_data['files'])} expected file(s) missing from "
            f"staging folder ({', '.join(os.path.basename(m) for m in missing)}). "
            f"Rolling back and failing album for re-search."
        )
        _rollback()
        return rm_dirs, False
    # Coverage check: the tracked set must cover the RELEASE, not merely be
    # internally consistent. The check above only proves every file we tracked
    # arrived -- if the album was tracked short in the first place (a partially
    # registered enqueue, a folder whose count was inflated by resource forks) it
    # passes cleanly and the album stages a few tracks light. The tagger then reports
    # missing tracks and parks it for review, which is the wrong queue: nothing about
    # a short download needs a human to look at metadata. Fail it here instead so it
    # returns to the wanted list and is re-searched against a peer that has the whole
    # release.
    #
    # Deliberately scoped to the TRACKED set, not the files on disk, so files a prior
    # interrupted beets import already consumed (still tracked, exempt above) don't
    # read as a short grab -- those are legitimately absent and handled downstream.
    if not soularr._coverage_ok(album_data):
        _rollback(block_peers=False)
        soularr._discard_downloaded_sources(album_data)
        return rm_dirs, False
    # Validation: every staged audio file must decode (spec 2026-09-26). A
    # rejection is handled exactly like a short grab -- roll back, delete every
    # tracked file (good discs from other peers too: the retry's downloads must
    # not collide with stale bytes), re-search. _validation_ok has already
    # charged the peers that supplied the corrupt files, so no rollback block.
    if not soularr._validation_ok(album_data):
        _rollback(block_peers=False)
        soularr._discard_downloaded_sources(album_data)
        return rm_dirs, False
    # Only now, with the audio staged and checked: the cover never decides
    # whether an album stages, and a rollback above never has to undo it.
    soularr.stage_artwork(album_data, import_folder_fullpath)
    return rm_dirs, True


def stage_artwork(album_data, import_folder_fullpath):
    """
    Put the album's cover image (its "extras", search.artwork_files) into the
    staging folder as cover.<ext>, when it has fully arrived: present in the
    download folder at the size the peer listed. Beets then finds it (fetchart's
    filesystem source) and embeds it (embedart). Best-effort: a cover still
    downloading, missing or unmovable is logged and left for
    clear_artwork_transfers; the album imports without it.
    """
    for extra in album_data.get("extras") or []:
        if extra.get("staged"):
            continue
        label = f"{album_data.get('artist')} - {album_data.get('title')}"
        # Where slskd writes it: the one local-path rule (either separator).
        src = soularr.local_file_for(extra["filename"])
        if not src:
            continue
        size = extra.get("size")
        try:
            arrived = os.path.isfile(src) and (size is None or os.path.getsize(src) == size)
        except OSError:
            arrived = False
        if not arrived and size:
            # slskd never overwrites: with the name taken by a leftover (images
            # are not cleared before a grab), the download is "<stem>_<ticks><ext>".
            renamed = soularr.find_renamed_source(
                os.path.dirname(src), os.path.basename(src), size)
            if renamed is not None:
                src, arrived = renamed, True
        if not arrived:
            logger.info(f"Cover image for {label} has not arrived; importing without it")
            continue
        dst = os.path.join(import_folder_fullpath,
                           "cover" + os.path.splitext(src)[1].lower())
        if os.path.exists(dst):
            logger.info(f"{os.path.basename(dst)} already in the staging folder of {label}; "
                        f"keeping that one")
            continue
        try:
            shutil.move(src, dst)
        except OSError:
            logger.warning(f"Could not stage the cover image for {label}; importing "
                           f"without it", exc_info=True)
            continue
        extra["staged"] = dst
        logger.info(f"Cover image staged for {label}")
        return


def clear_artwork_transfers(album_data):
    """
    End the album's cover-image transfers once the album has been imported: a
    staged one's finished record is removed from slskd; one that had not arrived
    is cancelled and its partial deleted. Best-effort, never raises; what this
    misses, the untracked-transfer sweep cancels once the album has left grab_list.
    """
    extras = album_data.get("extras") or []
    if not extras:
        return
    try:
        soularr._remove_album_downloads([e for e in extras if e.get("staged")])
        unfinished = [e for e in extras if not e.get("staged")]
        if unfinished:
            soularr.cancel_and_delete(unfinished)
    except Exception:
        logger.debug("Could not clear the cover-image transfers", exc_info=True)


def _discard_downloaded_sources(album_data):
    """
    Delete the album's downloaded files from the slskd download dir. Called only
    after a coverage rollback.

    _rollback puts the staged files back where slskd left them, which is right for
    every other failure exit: those albums are being retried and their bytes are
    still good. A coverage failure is the one case where they are not -- the album
    goes back for re-search from a DIFFERENT peer precisely because this folder is
    not the whole release, so nothing will ever claim these files again (the grab
    entry naming them is gone). Two things then go wrong if they stay:

      - the download dir grows without bound, one short grab at a time; and
      - a remote folder maps to download_dir/<its basename>, which the replacement
        peer's folder can equally well share, so the stale files sit on exactly the
        filenames the retry wants. slskd never overwrites -- it write-conflict
        renames -- so the retry's real downloads land as "<stem>_<ticks><ext>" and
        staging adopts the OLD short peer's copies instead, quietly reproducing the
        short album this check exists to prevent.

    Scoped exactly as cancel_and_delete's cleanup is: each tracked file by its own
    basename plus that stem's ticks variants, never a glob, because two remote
    folders sharing a basename map to one local directory and a co-located album's
    files must survive. Best-effort; never raises.
    """
    folders = set()
    for file in album_data["files"]:
        folder = soularr.local_download_path(file)
        folders.add(folder)
        soularr.remove_local_file_and_orphans(
            folder, file["filename"].split("\\")[-1])
    # Drop folders this emptied; a non-empty one still holds a co-located album (or
    # files no tracked name covers) and is left alone.
    for folder in folders:
        if os.path.isdir(folder):
            try:
                os.rmdir(folder)
            except OSError:
                pass


def _coverage_ok(album_data):
    """
    True unless the tracked file set is short of the release's track count.

    A short album is a per-PEER problem -- that peer's folder simply doesn't hold the
    whole release -- so the supplying peers are blocked for this album before the
    caller rolls back, and the album stays wanted for other peers. When ONE peer
    supplied the album the block is recorded at the full threshold, because the
    condition is deterministic: that folder will be short every time, so letting the
    counter creep up would just re-download it.

    That determinism is a claim about a SPECIFIC folder, so it can't be made when
    several peers supplied the album (the multi-disc path): we know the album is
    short, not which disc fell short, and the peers whose disc was complete have done
    nothing wrong. Charging all of them the full threshold would also delete the
    album outright — count_blocked_peers counts distinct peers AT the threshold, and
    the rolled-back album is in failed_grab, so a release sourced from
    max_download_failures peers (5 by default) crosses purge_exhausted_download_albums'
    give-up line on its FIRST coverage failure and is dropped from the wanted list
    instead of re-searched. Where attribution is ambiguous each peer is therefore
    charged one ordinary failure, exactly as any other per-peer download failure is,
    and a genuinely short peer still accumulates its way to a block.

    Only AUDIO files count towards coverage. With use_extension_whitelist on,
    download_filter admits (and the album therefore tracks) whatever the operator
    whitelisted alongside the music -- .cue, .log, cover art -- and counting those
    would let a folder of 3 tracks and 2 sidecars pass for a 5-track release, which
    is precisely the short album this check exists to catch.

    A track_count that is absent or non-positive means we have nothing to compare
    against (grab entries persisted before track_count was recorded, or a release
    with no track metadata); those pass, exactly as they did before this check.
    """
    track_count = album_data.get("track_count")
    if not isinstance(track_count, int) or track_count <= 0:
        return True
    audio = [f for f in album_data["files"] if _is_audio(f.get("filename", ""))]
    tracked = len(audio)
    if tracked >= track_count:
        return True
    peers = sorted({f["username"] for f in audio if f.get("username")})
    logger.error(
        f"Coverage check failed for {album_data['artist']} - {album_data['title']}: "
        f"only {tracked} of the release's {track_count} track(s) were grabbed"
        f"{' from ' + ', '.join(peers) if peers else ''}. Staging this would hand the "
        f"tagger a short album and park it for review, so rolling back and failing it "
        f"for re-search."
    )
    if peers and soularr.enable_download_blocklist:
        # Full threshold only when the short folder is unambiguously identified —
        # i.e. one supplying peer. See the docstring for why several peers are
        # charged one failure each instead.
        charge = soularr.max_peer_download_failures if len(peers) == 1 else 1
        for username in peers:
            soularr.block_album_user(
                soularr.download_blocklist, album_data.get("album_id"), username,
                soularr.max_peer_download_failures, failures=charge,
            )
        soularr.save_download_blocklist(
            soularr.download_blocklist_path, soularr.download_blocklist)
    return False


def validation_log_path():
    """<beets_config_dir>/audio_validation.jsonl -- one line per album checked,
    beside verdicts.jsonl and discarded.log on the /data mount."""
    return os.path.join(soularr.beets_config_dir or "/data/beets", "audio_validation.jsonl")


def _append_validation_log(album_data, mode, pairs, seconds, action):
    """Telemetry, never a gate: a failure to write is logged and ignored."""
    counts = {"ok": 0, "corrupt": 0, "warning": 0, "unknown": 0}
    problems = []
    for file, result in pairs:
        counts[result.verdict] = counts.get(result.verdict, 0) + 1
        if result.verdict != "ok":
            problems.append({
                "file": os.path.basename(result.path), "user": file.get("username"),
                "verdict": result.verdict, "stage": result.stage, "detail": result.detail,
            })
    record = {
        "ts": int(time.time()), "album_id": album_data.get("album_id"),
        "artist": album_data.get("artist"), "title": album_data.get("title"),
        "mode": mode, "files": len(pairs), **counts,
        "action": action, "seconds": round(seconds, 2), "problems": problems,
    }
    path = validation_log_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 -- telemetry must never gate an import
        # Not only OSError: a surrogate-escaped filename (undecodable bytes on
        # disk) raises UnicodeEncodeError writing UTF-8 with ensure_ascii=False.
        logger.warning(f"Could not append to the audio validation log {path}: {exc!r}")


def _validation_ok(album_data):
    """
    True unless audio validation is enforcing and a staged audio file of this
    album failed to decode. Spec 2026-09-26, section 4.3.

    Runs after _coverage_ok, on the files now in staging. `off` checks nothing;
    `log` checks, records, and always passes; `enforce` rejects on any
    `corrupt` verdict. `unknown` (a check that could not run) and `warning`
    never reject: "we could not check" must not become "it is corrupt".

    On rejection the peers that supplied a corrupt file -- and only those; the
    attribution is exact -- are charged the way a rejecting peer is: ONE
    ordinary failure for this album (not the full threshold: a grace, by
    operator decision) and one strike on the global corrupt tally
    (record_corrupt_peers). The caller rolls the album back and deletes every
    tracked file, exactly as for a coverage failure.
    """
    mode = soularr.validate_audio
    if mode == "off":
        return True
    audio = [f for f in album_data["files"]
             if _is_audio(f.get("filename", "")) and not f.get("beets_consumed")
             and f.get("import_path")]
    if not audio:
        return True
    label = soularr.album_label(album_data, album_data.get("album_id"))
    started = time.monotonic()
    try:
        results = soularr.audio_check.check_files(
            [f["import_path"] for f in audio], soularr.validate_audio_timeout)
    except Exception:  # noqa: BLE001 -- "could not check" is never "corrupt" (D5)
        # check_file already turns its own failures into `unknown`; this guards
        # the rest. Escaping here would leave the album staged but un-imported,
        # and every re-drive would raise again until it was parked.
        logger.exception(
            f"Audio validation of {label} failed unexpectedly; letting it through unchecked")
        return True
    pairs = list(zip(audio, results))
    corrupt = [(f, r) for f, r in pairs if r.verdict == "corrupt"]
    for file, result in pairs:
        name = os.path.basename(result.path)
        if result.verdict == "corrupt":
            logger.warning(
                f"Audio validation: {name} of {label} from "
                f"{file.get('username') or 'unknown peer'} is corrupt "
                f"({result.stage}: {result.detail})")
        elif result.verdict == "unknown":
            logger.warning(
                f"Audio validation could not check {name} of {label} "
                f"({result.stage}: {result.detail}); letting it through")
        elif result.verdict == "warning":
            logger.info(f"Audio validation: {name} of {label}: {result.detail}")
    reject = mode == "enforce" and bool(corrupt)
    _append_validation_log(album_data, mode, pairs, time.monotonic() - started,
                           "rejected" if reject else "none")
    if not reject:
        return True
    peers = sorted({f["username"] for f, _ in corrupt if f.get("username")})
    logger.error(
        f"Audio validation failed for {label}: {len(corrupt)} of {len(pairs)} "
        f"audio file(s) are corrupt"
        f"{' (from ' + ', '.join(peers) + ')' if peers else ''}. Rolling it back, "
        f"deleting its files and failing it for re-search.")
    # The album is rejected whatever happens below: charging peers is
    # bookkeeping, and a failure in it must neither escape (leaving the album
    # staged, re-driven and re-charged every cycle) nor un-reject the album.
    album_data["validation_rejected"] = True
    try:
        if peers and soularr.enable_download_blocklist:
            for username in peers:
                soularr.block_album_user(
                    soularr.download_blocklist, album_data.get("album_id"), username,
                    soularr.max_peer_download_failures, failures=1)
            soularr.save_download_blocklist(
                soularr.download_blocklist_path, soularr.download_blocklist)
    except Exception:  # noqa: BLE001
        logger.exception(f"Could not record the per-album failure for {label}'s corrupt peers")
    try:
        soularr.record_corrupt_peers(peers, album_label=label)
    except Exception:  # noqa: BLE001
        logger.exception(f"Could not record corrupt-file strikes for {label}'s peers")
    return False


def cleanup_source_dirs(rm_dirs, import_folder_fullpath):
    """Removes source directories after a successful file move, skipping non-empty ones."""
    for rm_dir in rm_dirs:
        if not rm_dir == import_folder_fullpath:
            try:
                os.rmdir(rm_dir)
            except OSError:
                logger.warning(f"Skipping removal of {rm_dir} because it's not empty.")


def _relocate_album_folder(import_folder_fullpath, dest_dir, purpose, mover=None):
    """
    Relocate a staged album folder flat into dest_dir/<same folder name>.

    Returns the final path on success, and **None if the move failed** — never the
    original path. That distinction is the whole contract. This helper began life
    inside move_album_to_processed, where returning the original path on failure
    was safe *because the album was already complete and tagged in place*, so the
    relocation was cosmetic. When the body was shared with park_album_for_review
    and dispose_duplicate_album that precondition stopped holding (there the move
    IS the operation), and it later stopped holding for the original caller too,
    once staging moved under a hidden .staging/<album_id>/ that no collection scan
    reads. A failure returning the same shape of value as a success let every
    caller run its terminal accounting — stats + delete_from_wanted — on an album
    that had gone nowhere, leaving it in neither the library, the wanted list, nor
    the review queue.

    Callers decide what a failure means for them; only they know whether the album
    is still at risk. The folder is always left untouched, so nothing is destroyed
    either way.

    A falsy dest_dir is a configured no-op, NOT a failure: it returns the original
    path, because staying put is the correct outcome and the caller must carry on.
    `purpose` names the destination in the logs ("processed" / "needs-review").

    `mover` defaults to shutil.move, which crosses filesystems by copying. A caller
    that needs the move to be ATOMIC -- the staged beets publish does, since a copy
    fills the destination gradually and that is the bug it is avoiding -- passes
    os.rename instead and gets a failure rather than a copy.
    """
    if not dest_dir:
        return import_folder_fullpath
    folder_name = os.path.basename(os.path.normpath(import_folder_fullpath))
    dst = os.path.join(dest_dir, folder_name)
    try:
        os.makedirs(dest_dir, exist_ok=True)
        # shutil.move into an existing dir would nest the source inside it, so a
        # collision needs handling. It is NOT safe to replace what is already there:
        # two releases whose titles sanitize to the same folder name collide here, as
        # does the same album parked twice, and destroying the occupant loses an album
        # outright -- parking is followed by delete_from_wanted, so a wiped review
        # folder leaves the album in neither the library, the wanted list, nor review.
        # Park alongside instead and let the operator reconcile the two.
        if os.path.exists(dst):
            n = 2
            while os.path.exists(f"{dst} ({n})"):
                n += 1
            dst = f"{dst} ({n})"
            logger.warning(
                "A %s album folder named %r already exists; parking this one at %s "
                "instead of replacing it. Both need reconciling by hand.",
                purpose, folder_name, dst,
            )
        (mover or shutil.move)(import_folder_fullpath, dst)
        return dst
    except Exception:
        logger.exception(
            f"Could not move staged album to {purpose} dir ({import_folder_fullpath} "
            f"-> {dst}); it is still staged at {import_folder_fullpath}."
        )
        return None


def move_album_to_processed(album_data, import_folder_fullpath):
    """
    Relocate a fully staged+tagged album folder from the download directory into
    soularr.processed_dir (flat: processed_dir/<same folder name>). Returns the
    final folder path, or None if the move failed (see _relocate_album_folder).
    Legacy (music_tag) path only — the beets path lets beets file the album into
    processed_dir itself.

    A failure here is NOT cosmetic, despite the album being tagged already: the
    staging dir is hidden and outside the collection root, so an album left there
    is never scanned and never becomes owned. The caller must not account it
    imported.

    With processed_dir unset the album still has to leave the staging area, which is
    an internal working directory; it goes to download_dir/<folder name>, the
    documented "keep finished albums in download_dir" location.
    """
    return soularr._relocate_album_folder(
        import_folder_fullpath,
        soularr.processed_dir or soularr.slskd_download_dir,
        "processed",
    )


def dispose_duplicate_album(import_folder_fullpath):
    """
    Get rid of an album beets refused because the library ALREADY holds it.

    Returns (action, path):
      ("deleted", None)   the folder was removed and nothing is left on disk;
      ("moved", dest)     the folder was relocated, and `dest` is where it is now;
      ("stranded", None)  neither worked — the folder is still where it was.

    Three outcomes rather than the path-or-None the relocation helpers return,
    because "deleted" and "stranded" both leave the caller with no path and mean
    opposite things. Collapsing them would let a caller record a deletion that
    did not happen, or point album_data["import_folder"] at a folder that is gone.

    With [Import] delete_duplicates on (the default) the copy is deleted. It is
    surplus by definition — beets matched it confidently and found the release
    already in the library, so nothing here is the only copy of anything — and
    keeping it only moves the storage cost from the download dir to duplicates_dir,
    where nobody ever looks. Measured on this library, 76% of what LOOKED like a
    review queue was this.

    With it off the album is moved to duplicates_dir instead, falling back to
    needs_review_dir when that key is unset — the behaviour before either key
    existed. That is still kept separate from park_album_for_review because the
    two are different problems: a parked album needs a human to resolve its
    metadata; this one needs nothing at all.

    A "stranded" folder is NOT a lost album. The library holds it, so the caller
    drops it from the wanted list exactly as it would on success and reports the
    residue as a disk leak. The reaper retries it on its next pass.
    """
    if soularr.delete_duplicates:
        if not soularr._safe_to_delete(import_folder_fullpath):
            return ("stranded", None)
        try:
            soularr.shutil.rmtree(import_folder_fullpath)
        except OSError:
            logger.exception(
                "Could not delete the duplicate copy at %s; leaving it in place.",
                import_folder_fullpath,
            )
            return ("stranded", None)
        return ("deleted", None)
    destination = soularr.duplicates_dir or soularr.needs_review_dir
    purpose = "duplicates" if soularr.duplicates_dir else "needs-review"
    moved = soularr._relocate_album_folder(
        import_folder_fullpath, destination, purpose)
    return ("moved", moved) if moved else ("stranded", None)


def park_album_for_review(album_data, import_folder_fullpath):
    """
    Move a beets-unmatched album out of the download dir into needs_review_dir for a
    later manual `beet import`, so it isn't lost or re-downloaded. Returns the final
    path, or **None if the move failed** (see _relocate_album_folder).

    None means the album never reached the review queue, and the review queue is the
    only place it would have been findable — so the caller must not account it
    needs_review or drop it from the wanted list.
    """
    return soularr._relocate_album_folder(import_folder_fullpath, soularr.needs_review_dir, "needs-review")


def write_audio_tags(album_data):
    """Writes album-level metadata tags to all audio files in the import folder."""
    audio_extension = album_data["filetype"].split(" ")[0]
    for file in album_data["files"]:
        if not file["import_path"].lower().endswith(f".{audio_extension}"):
            logger.debug(f"Skipping tag writing for non-audio file: {file['import_path']}")
            continue
        try:
            song = music_tag.load_file(file["import_path"])
            if "disk_no" in file:
                song["discnumber"] = file["disk_no"]
                song["totaldiscs"] = file["disk_count"]
            song["albumartist"] = album_data["artist"]
            song["album"] = album_data["title"]
            song.save()
        except Exception:
            logger.exception(f"Error writing tags for: {file['import_path']}")


def staging_folder_for(album_data):
    """Where process_completed_album stages `album_data`:
    <download_dir>/.staging/<album_id>/<Artist - Title (Year) [Type]>.

    Derived from the album record alone, so a path that was never journaled (the
    import worker's copy carries import_folder; the journal does not) can still be
    found by anything that only has the journal entry -- the attempt ceiling in
    count_failed_import_attempt is one.
    """
    release_type = album_data.get("release_type", "Album")
    folder_name = album_data["artist"] + " - " + album_data["title"]
    # Year may be blank when the source record had no releaseDate — skip the
    # empty "()" segment in that case.
    if album_data.get("year"):
        folder_name += " (" + album_data["year"] + ")"
    if release_type and release_type != "Album":
        folder_name += f" [{release_type}]"
    import_folder_name = soularr.sanitize_folder_name(folder_name)
    # Scoped by album id, because distinct Seekr albums can produce identical
    # "Artist - Title (Year)" strings (duplicate release rows; titles that sanitize
    # together). Sharing one staging folder mixes their tracks -- each album's own
    # completeness check still passes, so both reach beets holding the union, and
    # whichever parks first relocates the folder out from under the other.
    #
    # It is a PARENT directory rather than a suffix so the folder's basename is
    # unchanged: beets logs that basename, soularr.review resolves against it, and the
    # parked/processed folder inherits it.
    album_scope = str(album_data.get("album_id") or "_")
    return os.path.join(
        soularr.slskd_download_dir, STAGING_SUBDIR, album_scope, import_folder_name)


def _remove_scope_dir(import_folder_fullpath):
    """Drop the per-album .staging/<album_id>/ dir once its album folder has gone.

    Best-effort and non-recursive, so it is a no-op if anything was left behind,
    and only ever a directory that sits directly under .staging.
    """
    scope_dir = os.path.dirname(import_folder_fullpath)
    if os.path.basename(os.path.dirname(scope_dir)) == STAGING_SUBDIR:
        try:
            os.rmdir(scope_dir)
        except OSError:
            pass


def _discard_import_leftovers(import_folder_fullpath):
    """Delete what a successful import left in its staging folder.

    beets moves the tracks and leaves whatever it did not claim -- cover art,
    .nfo, .cue, .log, scans -- and the staging dir is hidden from every pipeline
    and skipped by the reaper's download-dir sweep, so nothing else would ever
    remove it. The album is in the library; these are litter.

    Refuses rather than guesses, like every automated deletion here: audio still
    present, or a tree whose contents could not be read (reaper._holds_audio's
    None -- unknown is never "no audio"), keeps the folder, and _safe_to_delete
    has the last word. Whatever this leaves, the reaper's staging sweep retries.
    """
    if not os.path.isdir(import_folder_fullpath):
        return
    audio = soularr.reaper._holds_audio(import_folder_fullpath)
    if audio is None:
        logger.warning(
            "Could not read %s, so whether it still holds audio is unknown; "
            "leaving its leftovers for the reaper.", import_folder_fullpath)
        return
    if audio:
        logger.warning(
            "Audio is still in %s after beets reported it imported; leaving it "
            "in place rather than deleting it.", import_folder_fullpath)
        return
    if not soularr._safe_to_delete(import_folder_fullpath):
        return
    try:
        shutil.rmtree(import_folder_fullpath)
    except OSError:
        logger.warning(
            "Could not remove the import leftovers in %s; the reaper retries.",
            import_folder_fullpath, exc_info=True)
        return
    logger.debug("Removed the import leftovers in %s", import_folder_fullpath)


def process_completed_album(album_data, failed_grab, recovering=False, on_beets_start=None):
    # THE MID-FLIGHT FENCE. The claim on this album could not be renewed, so
    # Seekr may already have handed it to another stack. Importing is the
    # IRREVERSIBLE act -- it is what puts the album into the collection, and two
    # stacks importing one album is the cross-stack collision the lease exists to
    # prevent. matching.filter_list stops an abandoned album being searched; this
    # stops one that was already downloading when contact was lost.
    #
    # Checked HERE rather than upstream on purpose: a completeness check at a
    # phase boundary does not bind a phase that re-runs, so the question has to
    # be asked at the moment of the irreversible act (the lesson from the
    # pn-pipeline partial-album incident).
    #
    # NOT a failure. Nothing was learned about whether the album is obtainable,
    # only that this stack lost contact with Seekr -- so no failed_grab entry, no
    # stats "download_failed", no denylist, no blocklist, and above all no
    # delete_from_wanted. The album stays wanted for whoever holds it now.
    #
    # The downloaded files are LEFT WHERE THEY ARE, unstaged. They cost disk
    # until the orphan sweep takes them; deleting bytes on the strength of a lost
    # connection is the more dangerous mistake.
    # `may_import`, not `not is_abandoned`. The two differ exactly where it
    # matters: _abandoned is set only by a RENEW reporting an album lost, and a
    # RESTART is not that case -- claims.reset() clears _held and _abandoned
    # alike, so a resumed album is not abandoned, it is simply not held. Asking
    # is_abandoned let a restarting stack import albums whose leases it had
    # released on the way down, while another stack was already downloading
    # them. may_import asks for the lease back and skips the album if Seekr
    # will not give it.
    album_id = album_data.get("album_id")
    if not soularr.claims.may_import(album_id):
        logger.warning(
            f"NOT importing {album_data.get('artist')} - "
            f"{album_data.get('title')} (ID: {album_id}): this worker does not "
            f"hold its claim and Seekr would not grant it back, so another "
            f"stack has it or it has already left the wanted list. The album "
            f"stays wanted and its downloaded files are left in place, "
            f"unimported."
        )
        return
    release_type = album_data.get("release_type", "Album")
    import_folder_fullpath = staging_folder_for(album_data)
    # An import interrupted before this change staged into the old location
    # (download_dir/<name>). Its path is journaled in grab_list.json, so honour it on
    # a recovery pass rather than staging into an empty new folder and concluding a
    # prior beets run had already consumed the album -- which would drop it from the
    # wanted list and lose it.
    if recovering:
        legacy = album_data.get("import_folder")
        if (legacy and legacy != import_folder_fullpath
                and os.path.isdir(legacy) and not os.path.isdir(import_folder_fullpath)):
            logger.info("Resuming interrupted import from legacy staging folder %s", legacy)
            import_folder_fullpath = legacy
    album_data["import_folder"] = import_folder_fullpath
    os.makedirs(import_folder_fullpath, exist_ok=True)
    rm_dirs, move_ok = soularr.move_files_to_import_folder(
        album_data, import_folder_fullpath, failed_grab, recovering=recovering)
    if not move_ok:
        # Downloaded fully but couldn't be staged (missing source file / failed
        # move). It's rolled back into failed_grab and re-searched next run, so
        # record it as a download failure rather than leaving it absent from stats.
        # Two literal calls, not a conditional expression: TestOutcomeCoverage
        # source-scans the outcome literals handed to stats_record_grab.
        if album_data.get("validation_rejected"):
            soularr.stats_record_grab(album_data, "corrupt")
        else:
            soularr.stats_record_grab(album_data, "download_failed")
        return
    soularr.cleanup_source_dirs(rm_dirs, import_folder_fullpath)
    # The staging folder is only guaranteed to CONTAIN every tracked file, never to
    # contain nothing else (slskd write-conflict orphans, a co-located album sharing
    # a folder basename, residue from a rolled-back attempt). One surplus audio file
    # is enough to park the album in needs-review, so sweep the provably-redundant
    # ones before the tagger runs. Best-effort by design: anything it isn't sure
    # about is left alone and the album proceeds exactly as it would have.
    soularr.sweep_staging_folder(
        album_data, import_folder_fullpath, soularr.dupe_quarantine_dir)
    # Tag + file the staged album. beets (when enabled) autotags against MusicBrainz
    # and moves the album into processed_dir itself; the legacy path writes basic
    # tags and moves the folder. A hard beets failure raises out of here so the
    # album stays journaled "importing" for recover_pending_imports — which is why
    # the scope-dir cleanup below only runs once the tail has returned.
    if soularr.use_beets:
        soularr._import_with_beets(album_data, import_folder_fullpath, release_type,
                                   on_beets_start=on_beets_start)
    else:
        soularr._import_with_music_tag(album_data, import_folder_fullpath, release_type)
    # The per-album scope dir is empty once the tail relocated the album folder out.
    _remove_scope_dir(import_folder_fullpath)


def _drop_from_wanted(album_data, disposition):
    """Remove a finished album from Seekr's wanted list, and say so if it fails.

    Every terminal disposition ends here — imported, parked for review, already
    in the library — because in all three cases Soularr is done with the album
    and Seekr should stop asking for it. Unlike the failure-side purge in
    failures.py this deliberately has NO slskd-availability gate: the reason to
    stop wanting the album (we have it, or we have parked it) is true regardless
    of what slskd is doing.

    delete_from_wanted never raises; it reports failure by returning False. The
    four call sites this replaces discarded that value, so a failed DELETE was
    indistinguishable from a removal — the album stayed wanted, was searched and
    downloaded again on the next cycle, and (with the beets backend) was
    duplicate-skipped on arrival: bandwidth spent to reach the state it was
    already in, with nothing in the log connecting the two. Returns True when
    Seekr no longer wants the album.
    """
    # DELETE FIRST, then release. The order is the whole point.
    #
    # Releasing first left the album unclaimed and still wanted for as long as
    # the DELETE took, so another stack could claim it in that window -- and
    # then this stack's DELETE landed and un-wanted it underneath the new
    # holder, which had already spent a claim slot and was about to spend a
    # search on an album that was leaving the queue the whole time. MEASURED
    # 2026-09-01: album 340686, claimed by stack 2 at 05:16:33 and un-wanted by
    # stack 1 at 05:17:51.
    #
    # The release still happens whichever way the DELETE goes: this worker is
    # finished with the album either way, and holding a lease on an album that
    # is STILL wanted (a failed DELETE) would stop any other stack picking it up
    # until the lease expired -- which is the opposite failure and a longer one.
    dropped = soularr.delete_from_wanted(album_data["album_id"], disposition)
    claims.release([album_data["album_id"]])
    if dropped:
        return True
    soularr.record_failed_wanted_delete(album_data["album_id"], disposition)
    logger.warning(
        f"Still wanted in Seekr: {album_data['artist']} - {album_data['title']} "
        f"({disposition}), but removing it from the wanted list FAILED. Seekr will "
        f"offer it again, so it will be searched and downloaded again next cycle "
        f"and then discarded as a duplicate. Check Seekr is reachable and that "
        f"api_key is right; the album itself needs nothing done to it."
    )
    return False


def _block_discarded_peers(album_data):
    """Block, for this album only, the peers whose copy the discard plugin threw
    away, so the album -- which stays wanted -- is re-searched from someone else.

    A discard is deterministic for a single-peer copy: the same folder gets the
    same beets candidates and is discarded again, so that peer is charged the
    full threshold, as _coverage_ok charges a short folder. With several peers
    (multi-disc) the fault cannot be pinned on one of them, so each is charged
    one ordinary failure, for the reason _coverage_ok's docstring gives.

    Bookkeeping only: a failure here is logged, never raised, because the album
    is already disposed of and must not be re-driven.
    """
    if not soularr.enable_download_blocklist:
        return
    peers = sorted({f["username"] for f in album_data.get("files") or ()
                    if f.get("username") and _is_audio(f.get("filename", ""))})
    if not peers:
        return
    charge = soularr.max_peer_download_failures if len(peers) == 1 else 1
    try:
        for username in peers:
            soularr.block_album_user(
                soularr.download_blocklist, album_data.get("album_id"), username,
                soularr.max_peer_download_failures, failures=charge)
        soularr.save_download_blocklist(
            soularr.download_blocklist_path, soularr.download_blocklist)
    except Exception:  # noqa: BLE001
        logger.exception(
            "Could not block the peers of discarded %s; the re-search may pick "
            "the same copy again", soularr.album_label(
                album_data, album_data.get("album_id")))


def _import_with_music_tag(album_data, import_folder_fullpath, release_type):
    """Legacy import tail: write basic tags in place, then move the whole folder to
    processed_dir. Records `imported` and drops the album from the wanted list."""
    soularr.write_audio_tags(album_data)
    # Relocate the complete, tagged folder out of the download dir into the processed
    # dir (no-op when processed_dir is unset). Tagging happened above while the album
    # was still in the download dir; we move the whole folder once.
    final_folder = soularr.move_album_to_processed(album_data, import_folder_fullpath)
    if final_folder is None:
        # The album is tagged but stranded in the hidden staging dir, which no
        # collection scan reads — so it would never become owned. Raising leaves it
        # journaled import_state="importing" for recover_pending_imports and skips
        # the accounting below, so it is neither reported imported nor dropped from
        # the wanted list. Retrying is safe: write_audio_tags is idempotent and the
        # relocation is re-attempted from the same staging folder.
        raise RuntimeError(
            f"{album_data['artist']} - {album_data['title']} could not be moved out "
            f"of staging ({import_folder_fullpath}); it is tagged but not filed, so "
            f"it stays wanted and journaled for retry. Fix the destination "
            f"({soularr.processed_dir or soularr.slskd_download_dir}) — check "
            f"permissions, free space and that the volume is mounted."
        )
    if final_folder != import_folder_fullpath:
        album_data["import_folder"] = final_folder
        for file in album_data["files"]:
            file["import_path"] = os.path.join(final_folder, os.path.basename(file["import_path"]))
    logger.info(
        f"Staged for import: {album_data['artist']} - {album_data['title']} "
        f"({release_type}) at {final_folder}"
    )
    # Successful album: record the final per-file transfer stats (bytes/speed/state
    # are still attached from the last status poll). Runs on an import worker
    # thread; the recorder serialises its own writes.
    soularr.stats_record_grab(album_data, "imported")
    # The download succeeded, so any accumulated search-failure tally is stale;
    # clear it here because the album leaves grab_list before the end-of-cycle
    # denylist reconciliation ever sees it.
    soularr.clear_search_denylist_entry(album_data["album_id"])
    record_import_success()
    _drop_from_wanted(album_data, "imported")


# Album-level facts a track carries from the ALBUM it was taken from. Cleared when
# the track is retagged as a single (retag_single_from_album): every one of them
# describes a release that is not the one beets is being asked to find.
_ALBUM_ONLY_FIELDS = ("mb_albumid", "mb_releasegroupid", "label", "catalognum",
                      "barcode", "asin", "country", "media", "albumdisambig",
                      "albumstatus", "script", "language")


def retag_single_from_album(folder, album_data):
    """Retag the audio in `folder` as the single `album_data` describes. Returns
    how many files were retagged; never raises for one bad file.

    A single taken from an ALBUM folder (slskd_ops.check_for_match) still says
    "The Next Day, track 3 of 17", and beets will not accept it as a one-track
    release. MEASURED 2026-09-23 on copies of seven such files: as downloaded,
    0 of 7 imported; album/albumartist/track+disc 1-of-1 alone, 3 of 7 ("Lazarus"
    scored 0.24 against the 0.18 threshold on the album's leftover label,
    catalogue number and year); that plus clearing _ALBUM_ONLY_FIELDS and the
    single's year, 7 of 7 -- each into exactly the release Seekr wanted.

    Title, artist and the RECORDING id are left alone: they describe the audio,
    which is the same recording on the single, and are evidence for beets. beets
    rewrites the tags anyway on import; if it still parks the file, the review
    queue gets tags that describe what was wanted.
    """
    from mediafile import MediaFile

    year = str(album_data.get("year") or "")
    retagged = 0
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            continue
        try:
            f = MediaFile(path)
        except Exception:
            # Not audio (cover art, a cue sheet) or unreadable: nothing to retag.
            continue
        try:
            f.album = album_data.get("title")
            f.albumartist = album_data.get("artist")
            f.track, f.tracktotal, f.disc, f.disctotal = 1, 1, 1, 1
            f.albumtype = "single"
            for field in _ALBUM_ONLY_FIELDS:
                setattr(f, field, None)
            if year.isdigit():
                f.year = f.original_year = int(year)
            f.save()
            retagged += 1
        except Exception:
            logger.warning(f"Could not retag {path} as the single {album_data.get('title')!r}",
                           exc_info=True)
    return retagged


def _import_with_beets(album_data, import_folder_fullpath, release_type,
                       on_beets_start=None):
    """
    Beets import tail: run `beet import -q` on the staged folder and account the
    outcome. A confident match is moved+tagged into processed_dir by beets itself; a
    weak/no match is parked in needs_review_dir for a later manual `beet import`;
    an already-owned album is diverted as a duplicate; and, when [Import]
    discard_weak_matches is on, an album whose only candidates were unrelated
    releases has already been disposed of by the `discard_weak` beets plugin.

    In EVERY one of those outcomes the album is dropped from the wanted list: the
    download itself succeeded, so re-fetching it can't improve a metadata match —
    the review folder is the to-do queue, not the wanted list. A hard beets
    failure (RuntimeError) is left to propagate so the album stays journaled
    "importing" and is retried.
    """
    # Files a prior interrupted run's beets import already moved into the library are
    # exempt from the completeness check, so this album can legitimately reach beets
    # SHORT. beets weights missing_tracks at 99.0, which alone is enough to park it --
    # and a manual `beet import` on the remainder will hit the same wall. Say so
    # explicitly rather than leaving the operator hunting for absent tracks.
    # Journal that a beets import was ATTEMPTED for this album, before it runs.
    # This is the evidence move_files_to_import_folder requires before reading
    # "file missing from source and staging" as "a prior beets run consumed it";
    # without it that inference is unfalsifiable.
    #
    # album_data is NOT the journal entry: every caller hands the importer a copy,
    # so setting the key here reaches nothing a restart reads. on_beets_start is
    # how the caller writes it into the live journal and onto disk -- until it
    # existed the flag was never persisted, and every restart that killed beets
    # re-downloaded the albums beets had already imported.
    #
    # Set BEFORE the import rather than after: the case being recorded is a crash
    # DURING beets, so a flag written afterwards would never exist when it is
    # needed. The cost of being early is that a crash between here and beets
    # actually moving anything leaves the flag set with nothing consumed -- which
    # only returns the album to the behaviour it had before this guard.
    album_data["beets_import_started"] = True
    if on_beets_start is not None:
        try:
            on_beets_start()
        except Exception:                            # noqa: BLE001
            # Not a reason to hold the import back. Without the flag on disk a
            # restart mid-import re-downloads this album instead of recognising it
            # as consumed -- wasteful, but the album survives, and it is exactly
            # the pre-guard behaviour. Refusing to import would cost more.
            logger.warning(
                f"Could not journal that beets is importing "
                f"{soularr.album_label(album_data, album_data.get('album_id'))}; "
                f"if this import is interrupted, the album will be downloaded again.",
                exc_info=True,
            )
    consumed = [f for f in album_data["files"] if f.get("beets_consumed")]
    if consumed:
        # PARTIAL album: exempt it from discarding before beets runs. It will
        # park on missing tracks, which is correct — a human reconciling it
        # against the library is exactly the right outcome, and deleting it
        # would destroy the only copy of the unimported half.
        soularr.write_no_discard_sentinel(import_folder_fullpath)
    # A single taken from an album folder carries the album's tags, which beets
    # will never accept as the single (retag_single_from_album). A failure here
    # must not cost the import: beets then parks it exactly as it did before.
    if any(f.get("single_from_album") for f in album_data.get("files") or []):
        try:
            n = soularr.retag_single_from_album(import_folder_fullpath, album_data)
            logger.info(f"Retagged {n} file(s) as the single {album_data.get('title')!r} "
                        f"before beets (taken from an album folder)")
        except Exception:
            logger.warning(f"Retagging the single {album_data.get('title')!r} failed; "
                           f"importing with its album tags", exc_info=True)
    try:
        outcome = soularr.beets_import_album(import_folder_fullpath)
    finally:
        # In a finally so the marker never outlives the run that needed it --
        # including the hard-beets-failure path, which raises through here and
        # is re-driven later against the same staging folder.
        if consumed:
            soularr.remove_no_discard_sentinel(import_folder_fullpath)
    if outcome == "duplicate":
        # beets matched it confidently and then found the album already in its
        # library, so it imported nothing. Not a metadata problem, so it never
        # reaches the review queue: it is deleted, or (with delete_duplicates off)
        # filed in duplicates_dir. Dropped from wanted like every other terminal
        # outcome — we have the album, the download just told us so late.
        action, disposed_to = soularr.dispose_duplicate_album(import_folder_fullpath)
        if action == "stranded":
            # Deliberately unlike the park below: beets refused this album because
            # the library ALREADY has it, so the copy we could not shift is surplus
            # and nothing is at risk. Keeping it wanted would re-download it every
            # cycle forever. Drop it as usual and report the residue, which is a
            # disk leak for the reaper (or the operator) to clear, not a lost album.
            logger.warning(
                "Could not clear the duplicate copy of %s - %s out of staging; it is "
                "still at %s. The library already has this album, so it is dropped "
                "from the wanted list as normal — the reaper retries it on its next "
                "pass.",
                album_data["artist"], album_data["title"], import_folder_fullpath,
            )
        elif action == "moved":
            album_data["import_folder"] = disposed_to
        # "deleted" performs no rewrite on purpose: there is no folder to name.
        # import_folder keeps the staging path set at the top of this function,
        # which is correct — the entry is popped immediately after, and the one
        # reader across a restart (the legacy-staging shim) requires os.path.isdir.
        _where = {
            "deleted": "it was deleted",
            "moved": f"it is at {disposed_to}",
            "stranded": f"it is still at {import_folder_fullpath}",
        }[action]
        logger.info(
            f"Already in the beets library: {album_data['artist']} - "
            f"{album_data['title']} ({release_type}) was downloaded but not imported; "
            f"{_where}. Nothing to review. Repeats here mean Seekr is re-wanting "
            f"albums it already owns."
        )
        soularr.stats_record_grab(album_data, "duplicate")
        soularr.clear_search_denylist_entry(album_data["album_id"])
        record_import_success()
        _drop_from_wanted(album_data, "already in the beets library")
        return
    if outcome == "discarded":
        # The discard plugin judged this COPY not worth a human's review and
        # disposed of it during the run. Deliberately NOT parked -- the review
        # queue should hold only albums where reviewing changes something -- and
        # deliberately NOT dropped from the wanted list: the copy was wrong, not
        # the want (user ruling 2026-09-29). The peers that supplied it are
        # blocked for this album instead, so the re-search picks another copy
        # rather than re-downloading this one.
        #
        # No scope-dir cleanup here on purpose: _remove_scope_dir already runs
        # unconditionally in this function's caller once the tail returns, so
        # the emptied .staging/<album_id>/ is cleared for a discarded album
        # exactly as it is for a parked one.
        logger.warning(
            f"Discarded (not worth reviewing): {album_data['artist']} - "
            f"{album_data['title']} ({release_type}) was downloaded, found no "
            f"usable MusicBrainz match, and was "
            + ("deleted" if soularr.delete_discards
               else f"moved to {soularr.discard_dir}")
            + f". It stays out of the review queue and stays wanted, to be "
            f"fetched from another peer. If every copy is discarded, check its "
            f"class in {soularr.discarded_log_path()} -- raise [Import] "
            f"discard_max_distance (distance), turn off discard_track_count "
            f"(track_count, incomplete_match), or lower "
            f"discard_path_min_similarity / turn off discard_path_check "
            f"(path_mismatch)."
        )
        soularr.stats_record_grab(album_data, "discarded")
        soularr.clear_search_denylist_entry(album_data["album_id"])
        record_import_success()
        _block_discarded_peers(album_data)
        claims.release([album_data["album_id"]])
        return
    if outcome == "needs_review":
        parked = soularr.park_album_for_review(album_data, import_folder_fullpath)
        if parked is None:
            # The album reached neither the library nor the review queue, and the
            # review queue is the only place it would have been findable. Running
            # the accounting below would drop it from the wanted list and record it
            # as parked — leaving it nowhere at all, with its audio in a hidden
            # staging dir nothing sweeps.
            #
            # Raising is what saves it: process_completed_album's callers leave a
            # raised album marked import_state="importing" (monitor.py, and
            # recover_pending_imports), so it is re-driven on the next pass and
            # stays wanted meanwhile. Re-driving is safe — the staged audio is
            # untouched, and beets_import_album is idempotent over it.
            raise RuntimeError(
                f"{album_data['artist']} - {album_data['title']} could not be parked "
                f"for review; it is still staged at {import_folder_fullpath} and "
                f"stays wanted and journaled for retry. Fix "
                f"{soularr.needs_review_dir} — check permissions (soularr runs as "
                f"the container's uid), free space and that the volume is mounted."
            )
        album_data["import_folder"] = parked
        if consumed:
            logger.warning(
                f"Parked album is PARTIAL: {len(consumed)} of "
                f"{len(album_data['files'])} track(s) were already imported into the "
                f"beets library by an earlier interrupted run, so only the remainder "
                f"is at {parked}. beets will report missing tracks; reconcile against "
                f"the library rather than re-downloading."
            )
        else:
            # Matching admits a folder only when every wanted track can be paired
            # with its OWN distinct file (album_match's one-to-one coverage gate),
            # so a folder short of the release we asked for is rejected at selection
            # and re-searched rather than grabbed. Say so, because it changes what a
            # "missing tracks" verdict here MEANS: the album holds a distinct file
            # for every track we wanted, and beets disagrees with our tracklist (a
            # different pressing, or no confident release match at all). That is a
            # metadata call for a human; a short download never reaches here.
            # Count AUDIO files, not tracked files: with use_extension_whitelist on
            # the album also tracks the .cue/.log/artwork download_filter admitted,
            # and calling those "track(s)" both overstates what was staged and — when
            # track_count is absent — reports an inflated release size, in the one
            # message whose whole job is to tell the operator what is actually there.
            staged = sum(1 for f in album_data["files"] if _is_audio(f.get("filename", "")))
            logger.info(
                f"Parked album staged COMPLETE: a distinct file is present for every "
                f"one of the {album_data.get('track_count') or staged} track(s) we "
                f"wanted ({staged} audio file(s) staged). If beets reports missing "
                f"tracks it disagrees with our tracklist (different pressing / no "
                f"confident release match) — review the metadata rather than "
                f"re-downloading."
            )
        logger.warning(
            f"Needs review (no confident MusicBrainz match): {album_data['artist']} - "
            f"{album_data['title']} ({release_type}) parked at {parked}. "
            f"Run `beet import` on it manually to finish tagging."
        )
        soularr.stats_record_grab(album_data, "needs_review")
        # The download itself succeeded (only the autotag is pending), so the
        # search-failure tally is stale — same clearing as a full import.
        soularr.clear_search_denylist_entry(album_data["album_id"])
        record_import_success()
        _drop_from_wanted(album_data, "parked for review")
        return
    # outcome == "imported": beets moved+tagged the album into processed_dir. Only
    # non-audio leftovers (nfo/artwork beets didn't claim) may remain in the staging
    # folder, and they are deleted. A leftover that cannot be removed never fails
    # the import -- the reaper's staging sweep retries it.
    album_data["import_folder"] = soularr.processed_dir or import_folder_fullpath
    _discard_import_leftovers(import_folder_fullpath)
    logger.info(
        f"Imported with beets: {album_data['artist']} - {album_data['title']} "
        f"({release_type}) -> {soularr.processed_dir}"
    )
    soularr.stats_record_grab(album_data, "imported")
    soularr.clear_search_denylist_entry(album_data["album_id"])
    record_import_success()
    _drop_from_wanted(album_data, "imported")


def has_pending_imports(loaded):
    """True if any persisted grab_list entry is journaled import_state="importing",
    i.e. recover_pending_imports has work to do. The cycle drivers use this to open
    the stats run BEFORE recovery: recovery records terminal outcomes (imported /
    needs_review / download_failed) via stats_record_grab, which silently drops
    records while no run is open."""
    return any(isinstance(entry, dict) and entry.get("import_state") == "importing"
               for entry in (loaded or {}).values())


def record_import_success():
    """Note that an album got all the way through the import machinery.

    Called by every import tail that reaches a terminal outcome by importing --
    into the library, into beets' review queue, or found already in the library.
    NOT by the attempt ceiling's own move to review, which is a failure.
    """
    with soularr.grab_list_lock:
        soularr._import_success_count += 1


def import_health_mark():
    """[process token, successful imports so far] -- see _import_success_count.

    A list, not a tuple, so it round-trips through the JSON journal unchanged.
    """
    with soularr.grab_list_lock:
        return [soularr._import_process_token, soularr._import_success_count]


def count_failed_import_attempt(entry, album_id, where, exc):
    """Count one failed re-drive; park the album once retrying is pointless.

    Returns True once retrying is over, in which case the caller must drop the
    entry from the live journal: the album is either in review or in the parked
    store, and left journaled it would be re-driven on every pass.

    At the ceiling, an album whose audio is STAGED goes to needs_review_dir and
    off the wanted list (_send_staged_album_for_review) -- a human finishes it,
    like any album beets could not match. Otherwise it is parked in place, as it
    always was.

    Neither touches the failure list, the denylist or the download blocklist, and
    neither deletes a single byte. An import that keeps raising says nothing about
    whether the album is obtainable -- the same reasoning that makes claim
    abandonment not a failure. A park in place leaves the bytes for the operator
    (or the orphan sweep) and the album wanted.

    The local claim is dropped WITHOUT a network call: a parked album is not being
    imported, so renewing its lease for the rest of the daemon's life would hold
    work away from the rest of the fleet. Seekr's reaper expires it, leaving the
    album wanted, which is exactly the intended end state.
    """
    # Only a failure the stack could have avoided counts. If no album has got
    # through the import machinery since this one last failed IN THIS PROCESS,
    # everything is failing -- a full disk, beets or the MusicBrainz mirror down --
    # and the fault is not the album's. Counting it would, once the outage had
    # lasted MAX_IMPORT_RECOVERY_ATTEMPTS retry intervals, send every staged album
    # to review and off the wanted list: a permanent verdict on a transient
    # cause. The first failure after a (re)start always counts, which is exactly
    # the once-per-start counting this ceiling had before the driver retried.
    mark = soularr.import_health_mark()
    previous = entry.get("import_failure_mark")
    entry["import_failure_mark"] = mark
    if previous == mark:
        logger.warning(
            f"Import of album {soularr.album_label(entry, album_id)} failed again "
            f"({exc!r}), but no album has imported since its last failure, so "
            f"this looks like a stack-wide problem rather than this album's; not "
            f"counted toward the {MAX_IMPORT_RECOVERY_ATTEMPTS}-attempt limit "
            f"(still {entry.get('import_attempts', 0)}). Retrying next {where}."
        )
        return False
    attempts = entry.get("import_attempts", 0) + 1
    entry["import_attempts"] = attempts
    if attempts < MAX_IMPORT_RECOVERY_ATTEMPTS:
        logger.exception(
            f"Failed to recover interrupted import for album "
            f"{soularr.album_label(entry, album_id)} "
            f"(attempt {attempts}/{MAX_IMPORT_RECOVERY_ATTEMPTS}); leaving it "
            f"marked importing to retry next {where}."
        )
        return False
    if _send_staged_album_for_review(entry, album_id, attempts, exc):
        return True
    # Built as a copy and committed to the store BEFORE the journal entry is
    # disowned. The caller removes a parked album from the live journal, so if the
    # store could not be written and this still reported success, the album would
    # be in neither place -- losing exactly what parking exists to preserve.
    parked_entry = dict(entry)
    parked_entry["import_state"] = IMPORT_STATE_FAILED
    parked_entry["import_error"] = repr(exc)
    parked_entry["parked_at"] = soularr.time.time()
    parked = soularr.load_parked_imports(soularr.parked_imports_file_path)
    parked[album_id] = parked_entry
    if not soularr.save_parked_imports(soularr.parked_imports_file_path, parked):
        logger.exception(
            f"Album {soularr.album_label(entry, album_id)} has now failed "
            f"{attempts} import attempts and should be parked, but the "
            f"parked-import store could not be written. Leaving it journaled and "
            f"retrying: a noisy retry loop is recoverable, an album in neither "
            f"store is not."
        )
        return False
    logger.exception(
        f"PARKING album {soularr.album_label(entry, album_id)} after {attempts} "
        f"failed import attempts: the failure is deterministic, not transient, and "
        f"retrying it every start has been costing a full import attempt for "
        f"nothing. Its downloaded files are LEFT IN PLACE and the album is STILL "
        f"WANTED -- nothing here says it is unobtainable. Fix the cause and run a "
        f"force import to un-park it."
    )
    soularr.claims.untrack([album_id])
    return True


def _send_staged_album_for_review(entry, album_id, attempts, exc):
    """At the attempt ceiling, hand a STAGED album to a human in needs_review_dir.

    Parking in place left the audio in .staging/<album_id>/, which no pipeline and
    no person looks at, holding disk the gate's resume threshold counts. Retrying
    is exhausted, so the album goes where a human finishes albums Soularr could
    not: the review queue, beside beets' unmatched ones. And it leaves the wanted
    list, exactly as a beets needs-review park does -- kept wanted, it would be
    downloaded again while the first copy waits in review.

    Returns True when the album is in review and out of Soularr's hands (the
    caller drops it from the journal, and it is NOT written to the parked store:
    there is nothing left to un-park). False means "park it in place as before":
    no review dir configured, nothing staged (the failure came before staging, so
    the files are still in the download dir), no audio in the staged folder, or
    the move failed. An album must never end up in neither place.
    """
    if not soularr.needs_review_dir:
        return False
    album = dict(entry, album_id=album_id)
    try:
        folder = staging_folder_for(album)
    except (KeyError, TypeError):
        return False
    if not os.path.isdir(folder) or soularr.reaper._holds_audio(folder) is not True:
        return False
    parked = soularr.park_album_for_review(album, folder)
    if parked is None:
        # _relocate_album_folder has logged why; the folder is untouched.
        return False
    _remove_scope_dir(folder)
    logger.error(
        f"MOVED album {soularr.album_label(entry, album_id)} to review at "
        f"{parked} after {attempts} failed import attempts (last error: "
        f"{exc!r}). It is out of Soularr's hands and off the wanted list: import "
        f"it by hand with `beet import`, or delete it."
    )
    soularr.stats_record_grab(album, "needs_review")
    _drop_from_wanted(album, "parked for review")
    return True


def report_parked_imports():
    """Name the parked albums on every start. Returns how many there are.

    A park nobody is told about is the same silence the ceiling exists to break;
    it would just fail quietly instead of loudly.
    """
    parked = soularr.load_parked_imports(soularr.parked_imports_file_path)
    if not parked:
        return 0
    logger.error(
        f"{len(parked)} album(s) are PARKED after repeated import failures and "
        f"will NOT be retried: "
        f"{', '.join(str(a) for a in sorted(parked))}. They are still wanted and "
        f"their files are still on disk. Each entry in "
        f"{soularr.parked_imports_file_path} records the import_error that "
        f"stopped it; fix the cause and run a force import to un-park them."
    )
    soularr.update_status(parked_imports=len(parked))
    return len(parked)


def recover_pending_imports(loaded):
    """
    Re-drive imports interrupted before they finished (Phase 4.8).

    The monitor marks an album import_state="importing" and persists it BEFORE
    launching the import thread, and removes it from grab_list only once the import
    finishes. So if the process was stopped while an import was mid-move (e.g. a
    shutdown-drain deadline abandoned the daemon import thread), the album is still
    in the persisted grab_list marked "importing" — not in slskd (its transfers
    completed and were cleaned up) and not cleanly imported. Without recovery it
    would be a half-moved album silently lost.

    For each loaded entry marked "importing", re-run process_completed_album, which
    is now idempotent (move_files_to_import_folder treats an already-staged file as
    moved, and — via recovering=True with the beets backend — a file missing from
    both source and staging as consumed by the prior run's `beet import`), so a
    partially-moved or partially/fully-imported album completes instead of erroring. On normal
    return — success OR a clean failure (rolled back + accounted) — the entry is
    removed from `loaded` so it isn't also resumed as an in-flight download. Only an
    unexpected crash leaves it marked "importing" for the next start to retry.

    Called right beside reconcile_in_flight on every run-once start and every
    discrete daemon cycle. NOT by the continuous stream, which hands these albums
    to the windowed driver's orphan pass instead (daemon._run_continuous).
    Mutates and returns `loaded`.
    """
    # BEFORE the empty-journal early return, not after. A stack with one parked
    # album and nothing in flight is the single most likely steady state, and
    # reporting inside the `if not loaded` guard made the park silent in exactly
    # the case it exists to make loud.
    soularr.report_parked_imports()
    if not loaded:
        return loaded
    pending = [aid for aid, entry in loaded.items()
               if isinstance(entry, dict) and entry.get("import_state") == "importing"]
    if not pending:
        return loaded
    logger.info(f"Recovering {len(pending)} interrupted import(s) from a previous run.")
    for album_id in pending:
        entry = loaded[album_id]
        # album_id is needed by process_completed_album (delete_from_wanted / stats).
        entry["album_id"] = album_id
        thread_failed = []
        try:
            # `entry` is the loaded journal's own dict, but nothing writes the
            # journal before beets runs -- so a second crash mid-import would
            # still lose the flag. journal_beets_started saves it first.
            soularr.process_completed_album(
                entry, thread_failed, recovering=True,
                on_beets_start=functools.partial(
                    soularr.journal_beets_started, loaded, album_id))
        except claims.ClaimUnavailable as ex:
            # NOT an import failure: Seekr could not be reached, so nothing was
            # learned about this album and no attempt is counted against it.
            # Every remaining album would pay the same connect timeout to be told
            # the same nothing (claims rate-limits that), so stop the pass here
            # and leave the rest journaled exactly as they are.
            logger.warning(
                f"Stopping import recovery after album "
                f"{soularr.album_label(entry, album_id)}: {ex} "
                f"{len(pending) - pending.index(album_id) - 1} further "
                f"interrupted import(s) stay journaled for the next start."
            )
            return loaded
        except Exception as ex:                      # noqa: BLE001
            if soularr.count_failed_import_attempt(entry, album_id, "start", ex):
                # Parked: it now lives in the parked store, and must leave the
                # journal. Left here it would be re-polled and re-imported by the
                # monitor on EVERY poll (monitor._poll_cycle only skips entries
                # marked "importing"), which is the retry loop the ceiling exists
                # to stop -- at poll speed instead of restart speed.
                del loaded[album_id]
            continue
        # Terminal (staged or cleanly failed): drop it so the resume path doesn't
        # also treat it as an in-flight download.
        del loaded[album_id]
    return loaded
