#!/usr/bin/env python3
"""Drive the import-recovery guards in the REAL container, on the REAL filesystem.

Four fixes, none of which a unit test can fully settle because three of them are
about the filesystem and the network rather than about logic:

  1. the folder-name cap is on BYTES, and only a real ext4 says where 255 is;
  2. the failure ceiling parks an album instead of retrying it for ever;
  3. "a prior beets run consumed these files" needs evidence, not an inference;
  4. one Seekr outage costs ONE connect timeout for a whole pass, not one per album.

Everything is isolated to temp paths. The daemon in this container is running:
its /data/grab_list.json and /data/parked_imports.json are NEVER touched.

Run INSIDE the soularr container:
    docker compose cp e2e-harness/probe_import_recovery_guard.py soularr:/tmp/
    docker compose exec -T -e PYTHONPATH=/app:/tmp soularr \
        python /tmp/probe_import_recovery_guard.py
"""
import os
import shutil
import sys
import tempfile
import time

import soularr
from soularr import claims

FAILS = []


def check(what, got, want):
    if got == want:
        print(f"  ok    {what} -> {got!r}")
    else:
        print(f"  FAIL  {what} -> {got!r}, expected {want!r}")
        FAILS.append(what)


def note(what, value):
    print(f"  ..    {what}: {value}")


# The production album, rebuilt exactly. 270 UTF-8 bytes, 132 characters.
ARTIST = "⣎⡇ꉺლ༽இ•̛)ྀ◞ ༎ຶ ༽ৣৢ؞ৢ؞ؖ ꉺლ"
TITLE = ("̸ ̡ ҉ ҉.·๑ඕั ҉ " * 7).strip()
REAL_NAME = f"{ARTIST} - {TITLE} (2018) [Single]"


def probe_1_byte_cap():
    """The cap must clear the filesystem's ACTUAL limit, not my belief about it."""
    print("\n1. folder-name cap against the real filesystem")
    root = tempfile.mkdtemp(prefix="probe-cap-")
    try:
        note("raw name bytes", len(REAL_NAME.encode("utf-8")))
        note("raw name characters", len(REAL_NAME))

        # First prove the limit is real HERE, so a pass below means something.
        # If this ever stops raising, the probe is measuring nothing.
        try:
            os.makedirs(os.path.join(root, REAL_NAME))
            check("the UNCAPPED name is rejected by this filesystem", False, True)
        except OSError as ex:
            check("the UNCAPPED name is rejected by this filesystem",
                  ex.errno == 36, True)
            note("errno", f"{ex.errno} ({ex.strerror})")

        capped = soularr.sanitize_folder_name(REAL_NAME)
        note("capped name bytes", len(capped.encode("utf-8")))
        check("capped name is within 255 bytes",
              len(capped.encode("utf-8")) <= 255, True)
        check("capped name is still valid UTF-8",
              capped.encode("utf-8").decode("utf-8") == capped, True)
        check("capped name keeps the artist", capped.startswith(ARTIST), True)

        path = os.path.join(root, capped)
        os.makedirs(path)
        check("the CAPPED name creates a real directory", os.path.isdir(path), True)
        # And it survives a round trip through the filesystem's own listing --
        # a name written as broken bytes could still "exist" but read back wrong.
        check("it reads back byte-identical", capped in os.listdir(root), True)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _isolate(tmp):
    """Point the guard at throwaway state. The live daemon's /data is untouched."""
    soularr.parked_imports_file_path = os.path.join(tmp, "parked_imports.json")
    return soularr.parked_imports_file_path


def probe_2_failure_ceiling():
    print("\n2. the failure ceiling parks instead of retrying for ever")
    tmp = tempfile.mkdtemp(prefix="probe-park-")
    original = soularr.process_completed_album
    try:
        store = _isolate(tmp)

        def always_enametoolong(entry, failed, recovering=False):
            raise OSError(36, "File name too long")
        soularr.process_completed_album = always_enametoolong

        journal = {9961234: {"import_state": "importing", "artist": ARTIST,
                             "title": TITLE, "files": [{"filename": "a.flac"}]}}
        attempts_seen = []
        for _ in range(soularr.MAX_IMPORT_RECOVERY_ATTEMPTS):
            journal = soularr.recover_pending_imports(journal)
            if 9961234 in journal:
                attempts_seen.append(journal[9961234].get("import_attempts"))

        note("attempt counts observed", attempts_seen)
        check("attempts climbed",
              attempts_seen == list(range(1, soularr.MAX_IMPORT_RECOVERY_ATTEMPTS)),
              True)
        check("the parked album left the live journal", journal, {})

        parked = soularr.load_parked_imports(store)
        check("it is in the parked store", 9961234 in parked, True)
        check("with its terminal state",
              parked[9961234]["import_state"], soularr.IMPORT_STATE_FAILED)
        check("and the cause recorded",
              "File name too long" in parked[9961234]["import_error"], True)
        check("its downloaded files are still listed",
              parked[9961234]["files"], [{"filename": "a.flac"}])
        check("the store is real JSON on disk", os.path.isfile(store), True)

        # It must now be inert: another pass must not re-drive it.
        def must_not_run(*a, **k):
            raise AssertionError("a parked album was re-driven")
        soularr.process_completed_album = must_not_run
        journal = soularr.recover_pending_imports(journal)
        check("a further pass re-drives nothing", journal, {})
    finally:
        soularr.process_completed_album = original
        soularr.parked_imports_file_path = None
        shutil.rmtree(tmp, ignore_errors=True)


def probe_3_beets_evidence():
    """The path that would have destroyed album 9961234."""
    print("\n3. 'consumed by a prior beets import' requires evidence")
    tmp = tempfile.mkdtemp(prefix="probe-beets-")
    was_beets, was_dir = soularr.use_beets, soularr.slskd_download_dir
    try:
        soularr.use_beets = True
        soularr.slskd_download_dir = tmp
        os.makedirs(os.path.join(tmp, "SrcFolder"))

        def album(started):
            data = {"album_id": 1, "title": "Album", "artist": "Artist",
                    "year": "2020", "filetype": "flac", "track_count": 1,
                    "files": [{"file_dir": "remote\\SrcFolder",
                               "filename": "remote\\SrcFolder\\gone.flac",
                               "username": "peer"}]}
            if started:
                data["beets_import_started"] = True
            return data

        # No staging folder was ever created and the sources are gone -- exactly
        # album 9961234's state. Nothing may infer a beets run happened.
        staging = os.path.join(tmp, "staging-a")
        os.makedirs(staging)
        data = album(started=False)
        failed = []
        _rm, ok = soularr.move_files_to_import_folder(
            data, staging, failed, recovering=True)
        check("without evidence the album is NOT staged as complete", ok, False)
        check("no file is written off as consumed",
              data["files"][0].get("beets_consumed"), None)
        check("it is failed for re-search instead", bool(failed), True)

        # With the evidence journaled, the legitimate case still works.
        staging = os.path.join(tmp, "staging-b")
        os.makedirs(staging)
        data = album(started=True)
        _rm, ok = soularr.move_files_to_import_folder(
            data, staging, [], recovering=True)
        check("with evidence the interrupted import still resumes", ok, True)
        check("and the file is accounted consumed",
              data["files"][0].get("beets_consumed"), True)
    finally:
        soularr.use_beets, soularr.slskd_download_dir = was_beets, was_dir
        shutil.rmtree(tmp, ignore_errors=True)


def probe_4_outage_costs_one_timeout():
    """Real sockets, real connect timeouts, against a black hole."""
    print("\n4. a Seekr outage costs ONE connect timeout, not one per album")
    was_host = soularr.seekr_host_url
    try:
        # TEST-NET-1 (RFC 5737): routable-looking, guaranteed to answer nothing,
        # so connect() hangs to the full timeout exactly as a dead Seekr does.
        soularr.seekr_host_url = "http://192.0.2.1:8000"
        claims.reset()

        started = time.monotonic()
        raised = 0
        for album_id in (901, 902, 903):
            try:
                claims.may_import(album_id)
            except claims.ClaimUnavailable:
                raised += 1
        elapsed = time.monotonic() - started

        note("elapsed for 3 albums", f"{elapsed:.1f}s")
        check("every album refused as UNANSWERED (not as 'no')", raised, 3)
        # One timeout is ~30s; three would be ~90s. Anything under 60 proves
        # only one socket was paid for, without pinning the exact timeout.
        check("only one connect timeout was paid", elapsed < 60, True)
        check("the breaker is open", claims._resume_blocked_until > 0, True)

        claims._unblock_resume()
        check("and an answer reopens it immediately",
              claims._resume_blocked_until, 0.0)
    finally:
        soularr.seekr_host_url = was_host
        claims.reset()


def main():
    print(f"soularr package: {os.path.dirname(soularr.__file__)}")
    print(f"MAX_IMPORT_RECOVERY_ATTEMPTS={soularr.MAX_IMPORT_RECOVERY_ATTEMPTS} "
          f"RESUME_BREAKER_SECONDS={claims.RESUME_BREAKER_SECONDS}")
    probe_1_byte_cap()
    probe_2_failure_ceiling()
    probe_3_beets_evidence()
    probe_4_outage_costs_one_timeout()
    print()
    if FAILS:
        print(f"{len(FAILS)} CHECK(S) FAILED")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
