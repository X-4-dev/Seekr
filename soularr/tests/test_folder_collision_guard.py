"""Two different albums must not claim the same local download folder.

slskd downloads into <download_dir>/<remote folder leaf>, so two albums whose
remote folders share a basename land on top of each other. Where their track
filenames overlap slskd renames rather than overwrites, leaving
"<stem>_<ticks><ext>" -- the PARTLY-suffixed folders the nl3 residue survey
found (Sound of Shambala 3/6, Bugged Out 1/2). See handoff H4.

The hole is provable from the source rather than inferred from logs: the only
same-folder guard is `claimed_sources` in try_multi_enqueue (search.py) and
_enqueue_multi, and it is a LOCAL variable scoped to one album's discs. It stops
disc 1 and disc 2 of one release sharing a (peer, folder); nothing anywhere
compares one album against another.

Measured precondition, from the 2026-09-20 fleet captures: of 26 distinct remote
folder leaves seen, ~8% carry no artist or album identity at all -- 'CD01',
'CD03', 'disc 7' -- and the stacks run 27 and 36 albums in flight. Two of those
sharing a leaf is a birthday problem, not a remote possibility.

The claim is taken under enqueue_lock at candidate selection, exactly like the
user_load reservation beside it, because an album is not in grab_list until
AFTER admission -- so a guard that consulted only grab_list would let two albums
admitted concurrently both pass. That is the case this fleet actually hits: the
admit pool runs several admissions at once.
"""
import pytest

import soularr


class TestFolderClaims:
    def test_a_free_folder_is_claimable(self, s):
        with soularr.enqueue_lock:
            assert s.folder_available("peer\\dir\\CD01", 1) is True
            s.claim_folder("peer\\dir\\CD01", 1)
        assert s.folder_available("other\\path\\CD01", 1) is True

    def test_another_album_cannot_take_a_claimed_leaf(self, s):
        with soularr.enqueue_lock:
            s.claim_folder("peer\\dir\\CD01", 1)
        # A DIFFERENT remote path whose leaf collides — this is the whole bug.
        assert s.folder_available("somewhere\\else\\CD01", 2) is False

    def test_the_same_album_may_reclaim_its_own_leaf(self, s):
        # A retry of the same album, or a second disc resolving to the same
        # folder, must not be blocked by its own claim.
        with soularr.enqueue_lock:
            s.claim_folder("peer\\dir\\CD01", 1)
        assert s.folder_available("peer\\dir\\CD01", 1) is True

    def test_only_the_leaf_matters(self, s):
        # slskd uses the last path segment, so two different full paths with the
        # same leaf collide and two identical leaves under different parents do
        # not save you.
        with soularr.enqueue_lock:
            s.claim_folder("@@abc\\Jazz\\Mosaic\\CD01", 1)
        assert s.folder_available("music\\Someone Else\\CD01", 2) is False

    def test_leaf_matching_ignores_case(self, s):
        # The download dir is one filesystem path; on a case-insensitive mount
        # 'cd01' and 'CD01' are the same directory.
        with soularr.enqueue_lock:
            s.claim_folder("a\\CD01", 1)
        assert s.folder_available("b\\cd01", 2) is False

    def test_an_empty_leaf_is_never_claimed(self, s):
        with soularr.enqueue_lock:
            s.claim_folder("", 1)
        assert s.folder_claims == {}
        assert s.folder_available("", 2) is True

    def test_releasing_frees_the_leaf_for_another_album(self, s):
        with soularr.enqueue_lock:
            s.claim_folder("a\\CD01", 1)
        s.release_folder_claims(1)
        assert s.folder_available("b\\CD01", 2) is True

    def test_releasing_one_album_leaves_another_albums_claims(self, s):
        with soularr.enqueue_lock:
            s.claim_folder("a\\CD01", 1)
            s.claim_folder("b\\CD02", 2)
        s.release_folder_claims(1)
        assert s.folder_available("x\\CD01", 3) is True
        assert s.folder_available("x\\CD02", 3) is False

    def test_releasing_an_album_with_no_claims_is_a_no_op(self, s):
        s.release_folder_claims(99)
        assert s.folder_claims == {}


class TestAdmissionHonoursTheGuard:
    def _album(self, album_id=1):
        return {"id": album_id, "title": "Album", "artistName": "Artist"}

    def test_a_candidate_whose_folder_is_taken_is_skipped_for_the_next_one(
            self, s, monkeypatch):
        # The cost of the guard is meant to be a re-route, not a stall: a
        # different peer means a different folder, and the candidate loop already
        # falls through. Here 'taken' holds the contested leaf, 'free' does not.
        with soularr.enqueue_lock:
            s.claim_folder("someone\\else\\CD01", 42)

        dirs = {"taken": "remote\\CD01", "free": "remote\\Unique Album Name"}
        monkeypatch.setattr(
            s, "check_for_match",
            lambda tracks, allowed_filetype, file_dirs, username, *a, **k:
                (True, {"files": [{"filename": "song.flac"}]}, dirs[username]))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        used = []
        monkeypatch.setattr(
            s, "slskd_do_enqueue",
            lambda username, files, file_dir, keep_filenames=None, album_id=None:
                used.append((username, file_dir)) or [{"filename": "x", "id": "1"}])
        # 'taken' is the least loaded, so without the guard it would be chosen.
        s.user_load = {"taken": 0, "free": 5}

        ok, _ = s.try_enqueue(self._album(), [{"title": "t"}],
                              {"taken": {"flac": ["d"]}, "free": {"flac": ["d"]}}, "flac")

        assert ok is True
        assert used == [("free", "remote\\Unique Album Name")]

    def test_a_successful_admission_claims_its_folder(self, s, monkeypatch):
        monkeypatch.setattr(
            s, "check_for_match",
            lambda *a, **k: (True, {"files": [{"filename": "song.flac"}]}, "remote\\CD01"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(
            s, "slskd_do_enqueue",
            lambda username, files, file_dir, keep_filenames=None, album_id=None:
                [{"filename": "x", "id": "1"}])

        ok, _ = s.try_enqueue(self._album(7), [{"title": "t"}],
                              {"u": {"flac": ["d"]}}, "flac")

        assert ok is True
        assert s.folder_available("anything\\CD01", 8) is False

    def test_a_failed_enqueue_releases_the_folder(self, s, monkeypatch):
        # Mirrors _release_reservations for user_load: a claim taken during
        # selection must not outlive an enqueue that never happened, or one
        # failure would lock that folder out for the rest of the process.
        monkeypatch.setattr(
            s, "check_for_match",
            lambda *a, **k: (True, {"files": [{"filename": "song.flac"}]}, "remote\\CD01"))
        monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
        monkeypatch.setattr(
            s, "slskd_do_enqueue",
            lambda username, files, file_dir, keep_filenames=None, album_id=None: None)

        ok, _ = s.try_enqueue(self._album(7), [{"title": "t"}],
                              {"u": {"flac": ["d"]}}, "flac")

        assert ok is False
        assert s.folder_available("anything\\CD01", 8) is True
        assert s.user_load.get("u", 0) == 0


class TestTheClaimIsGivenBack:
    def test_an_album_leaving_the_grab_list_frees_its_folder(self, s):
        # _release_album_load is called from every path an album leaves grab_list
        # by (completion, failure, stop, not-started reclaim). The folder claim is
        # released there, beside the user_load reservation, so that a new exit path
        # cannot give one back and leak the other. Without this a long-running
        # daemon slowly locks itself out of every folder it ever used.
        with soularr.enqueue_lock:
            s.claim_folder("remote\\CD01", 5)
        entry = {"reserved_users": ["u"],
                 "files": [{"username": "u", "file_dir": "remote\\CD01"}]}
        s.user_load = {"u": 1}

        s._release_album_load(entry, 5)

        assert s.folder_available("elsewhere\\CD01", 6) is True
        assert s.user_load["u"] == 0

    def test_a_caller_that_passes_no_album_id_still_releases_the_load(self, s):
        # Back-compat for any caller that predates the folder claim: the user_load
        # half must keep working, and the folders simply stay claimed until a
        # resume rebuilds the table.
        with soularr.enqueue_lock:
            s.claim_folder("remote\\CD01", 5)
        s.user_load = {"u": 1}

        s._release_album_load({"reserved_users": ["u"]})

        assert s.user_load["u"] == 0
        assert s.folder_available("elsewhere\\CD01", 6) is False


class TestClaimsSurviveAResume:
    def test_rebuilding_from_a_grab_list_reclaims_every_folder(self, s):
        # folder_claims is in-memory; grab_list is persisted. After a restart the
        # albums still in flight own their folders, and a newly admitted album
        # must not be handed one of them.
        grab_list = {
            11: {"title": "T", "artist": "A",
                 "files": [{"username": "u", "file_dir": "remote\\CD01",
                            "filename": "remote\\CD01\\a.flac"}]},
            12: {"title": "T2", "artist": "A2",
                 "files": [{"username": "u", "file_dir": "remote\\Other",
                            "filename": "remote\\Other\\b.flac"}]},
        }
        s.rebuild_folder_claims(grab_list)

        assert s.folder_available("elsewhere\\CD01", 99) is False
        assert s.folder_available("elsewhere\\Other", 99) is False
        # ...and the owning albums still hold their own.
        assert s.folder_available("remote\\CD01", 11) is True

    def test_a_rebuild_replaces_whatever_was_there(self, s):
        with soularr.enqueue_lock:
            s.claim_folder("stale\\Gone", 1)
        s.rebuild_folder_claims({})
        assert s.folder_available("stale\\Gone", 2) is True
