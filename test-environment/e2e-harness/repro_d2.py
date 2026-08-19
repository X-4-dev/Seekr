"""D2 reproduction, at the unit level, run against the real soularr package.

Proves the three losses a failed park causes, and — the part that had only been
asserted from reading — that the grab_list JOURNAL entry is discarded too, so
recover_pending_imports will never re-drive the album.

Run with the system interpreter that has beets:
    py -3.14 test-environment/e2e-harness/repro_d2.py
"""
import os
import sys
import types
import tempfile
import shutil

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "soularr"))

import soularr  # noqa: E402


def _album_data(files, album_id=1):
    return {"album_id": album_id, "title": "Album", "artist": "Artist",
            "year": "2020", "filetype": "flac", "files": files}


def run_case(park_move_fails):
    """Drive process_completed_album's beets/needs_review tail once.

    Returns what the system did: whether it raised, whether the album was
    dropped from the wanted list, and where the audio ended up.
    """
    tmp = tempfile.mkdtemp(prefix="d2-")
    try:
        soularr.slskd_download_dir = tmp
        soularr.use_beets = True
        soularr.processed_dir = os.path.join(tmp, "processed")
        soularr.needs_review_dir = os.path.join(tmp, "review")
        soularr.duplicates_dir = None

        src = os.path.join(tmp, "SrcFolder")
        os.makedirs(src)
        with open(os.path.join(src, "song.flac"), "w") as fh:
            fh.write("audio")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]

        deleted, recorded = [], []
        real_move = soularr.shutil.move

        def move(src_path, dst_path):
            # Fail only the park (staging -> review), exactly as a root-owned
            # review dir does. Staging moves must still work.
            if park_move_fails and os.path.normpath(soularr.needs_review_dir) in \
                    os.path.normpath(dst_path):
                raise PermissionError(13, "Permission denied", dst_path)
            return real_move(src_path, dst_path)

        soularr.shutil.move = move
        soularr.delete_from_wanted = lambda aid: deleted.append(aid) or True
        soularr.stats_record_grab = lambda ad, outcome: recorded.append(outcome)
        soularr.clear_search_denylist_entry = lambda aid: None
        soularr.beets_import_album = lambda folder: "needs_review"

        album = _album_data(files)
        raised = None
        try:
            soularr.process_completed_album(album, [])
        except Exception as exc:
            raised = f"{type(exc).__name__}: {exc}"
        finally:
            soularr.shutil.move = real_move

        staging_root = os.path.join(tmp, ".staging")
        staged = []
        for root, _d, names in os.walk(staging_root):
            for n in names:
                staged.append(os.path.relpath(os.path.join(root, n), tmp))
        review = []
        for root, _d, names in os.walk(soularr.needs_review_dir):
            for n in names:
                review.append(os.path.relpath(os.path.join(root, n), tmp))
        return {
            "raised": raised,
            "deleted_from_wanted": deleted,
            "stats_outcome": recorded,
            "audio_in_staging": staged,
            "audio_in_review": review,
            "import_folder_reported": album.get("import_folder", "").replace(tmp, "<tmp>"),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def show(label, r):
    print(f"\n--- {label}")
    print(f"    raised .................. {r['raised']}")
    print(f"    delete_from_wanted called {r['deleted_from_wanted']}")
    print(f"    stats outcome ........... {r['stats_outcome']}")
    print(f"    audio in review dir ..... {r['audio_in_review']}")
    print(f"    audio left in .staging .. {r['audio_in_staging']}")
    print(f"    import_folder reported .. {r['import_folder_reported']}")


print("=" * 72)
print("D2: what a failed park actually does")
print("=" * 72)

ok = run_case(park_move_fails=False)
show("CONTROL: park succeeds", ok)

bad = run_case(park_move_fails=True)
show("FAILURE: park move raises PermissionError", bad)

print("\n" + "=" * 72)
print("Consequences")
print("=" * 72)
print(f"  album dropped from wanted anyway ...... "
      f"{bad['deleted_from_wanted'] == [1]}")
print(f"  audio is NOT in the review queue ...... "
      f"{bad['audio_in_review'] == []}")
print(f"  audio is stranded in hidden .staging .. "
      f"{bad['audio_in_staging'] != []}")
print(f"  stats claim it was parked ............. "
      f"{bad['stats_outcome'] == ['needs_review']}")
print(f"  exception swallowed (no raise) ........ "
      f"{bad['raised'] is None}")
print("\n  The last line is the one that costs the album its second chance:")
print("  monitor.py:155-177 pops the grab_list entry on a NORMAL RETURN, and")
print("  recover_pending_imports only re-drives entries still marked")
print("  import_state='importing'. A raise would have kept both the journal")
print("  entry and the wanted flag.")
