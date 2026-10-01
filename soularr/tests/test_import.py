"""Tests for the post-download file move, tagging and staging logic."""
import os
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def _this_worker_holds_the_album(s, monkeypatch):
    """Production state: an album reaching process_completed_album was claimed
    by THIS worker and is still held -- claims.track happens at claim time and
    the release only after the import.

    These tests build album_data by hand, and conftest resets claims before
    every test, so without this the import seam's may_import() would correctly
    refuse to import an album this worker does not hold and try to re-claim it
    over a network that is not there. That is the seam working, not these tests
    failing; the seam has its own coverage in test_claims.py and
    test_resume_claim.py. Here it is held out of the way so these tests stay
    about importing.
    """
    monkeypatch.setattr(s.claims, "may_import", lambda album_id: True)


def _staging(tmp_path, name="Artist - Album (2020)", album_id=1):
    """
    Where process_completed_album stages an album: below the download dir (so a peer
    folder, always a direct child, can never resolve onto it) and scoped by album id
    (so two albums with the same sanitized name never share a folder).
    """
    return tmp_path / ".staging" / str(album_id) / name


def _album_data(files, **extra):
    return {
        "album_id": 1,
        "title": "Album",
        "artist": "Artist",
        "year": "2020",
        "filetype": "flac",
        "files": files,
        **extra,
    }


# --------------------------------------------------------------------------- #
# _failed_entry_from_album_data
# --------------------------------------------------------------------------- #
class TestFailedEntry:
    def test_shape(self, s):
        entry = s._failed_entry_from_album_data(_album_data([]))
        assert entry == {"id": 1, "title": "Album", "artistName": "Artist"}


# --------------------------------------------------------------------------- #
# move_files_to_import_folder
# --------------------------------------------------------------------------- #
class TestMoveFiles:
    def test_moves_files(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "remote\\SrcFolder",
            "filename": "remote\\SrcFolder\\song.flac",
        }]
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), [])
        assert ok is True
        assert (import_folder / "song.flac").exists()
        assert files[0]["import_path"] == str(import_folder / "song.flac")

    def test_multi_disk_prefixes_filename(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "remote\\SrcFolder",
            "filename": "remote\\SrcFolder\\song.flac",
            "disk_no": 2, "disk_count": 2,
        }]
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), [])
        assert ok is True
        assert (import_folder / "Disk 2 - song.flac").exists()

    def test_missing_source_fails_album(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "remote\\SrcFolder",
            "filename": "remote\\SrcFolder\\gone.flac",
        }]
        # Source file never created -> completeness enforced: album fails and is
        # recorded for re-search rather than staged truncated.
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1
        # Staging folder is cleaned up on failure.
        assert not import_folder.exists()

    def test_missing_one_of_several_fails_and_rolls_back(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "a.flac").write_text("a")
        # b.flac never created -> album is incomplete.
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [
            {"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\a.flac"},
            {"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\b.flac"},
        ]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1
        # The file that did move is rolled back to its source.
        assert (src_dir / "a.flac").exists()
        assert not import_folder.exists()

    def test_completeness_check_after_vanished_move(self, s, tmp_path, monkeypatch):
        # All moves "succeed" but a file disappears from the staging folder before
        # the completeness check (e.g. an external sweep) -> album fails.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "remote\\SrcFolder",
            "filename": "remote\\SrcFolder\\song.flac",
        }]
        real_move = s.shutil.move

        def move_then_vanish(src, dst):
            real_move(src, dst)
            os.remove(dst)  # simulate the staged file vanishing

        monkeypatch.setattr(s.shutil, "move", move_then_vanish)
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1

    def test_move_failure_rolls_back(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "a.flac").write_text("a")
        (src_dir / "b.flac").write_text("b")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [
            {"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\a.flac"},
            {"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\b.flac"},
        ]

        # First move succeeds, second raises a generic error -> rollback.
        real_move = s.shutil.move
        calls = {"n": 0}

        def flaky_move(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return real_move(src, dst)

        monkeypatch.setattr(s.shutil, "move", flaky_move)
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1
        # First file rolled back to source.
        assert (src_dir / "a.flac").exists()

    def test_colliding_destination_names_fail_the_album(self, s, tmp_path):
        # Two tracked files landing on the SAME staging path silently overwrite each
        # other. The completeness check cannot see it -- both import_paths point at
        # the one surviving file -- so the album reaches beets a track short and is
        # parked for "missing tracks" with no error anywhere. Fail it instead, so it
        # is re-searched rather than permanently incomplete.
        s.slskd_download_dir = str(tmp_path)
        for d in ("D1", "D2"):
            p = tmp_path / d
            p.mkdir()
            (p / "01 track.flac").write_text(d)
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [
            {"file_dir": "r\\D1", "filename": "r\\D1\\01 track.flac", "size": 2},
            {"file_dir": "r\\D2", "filename": "r\\D2\\01 track.flac", "size": 2},
        ]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(
            _album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1

    def test_idempotent_resume_skips_already_staged(self, s, tmp_path):
        # Phase 4.8: re-running an import interrupted mid-move — one file already
        # staged at dst (source gone), one still at source — completes without error
        # or duplicating the staged file.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "b.flac").write_text("bbbb")   # still at source
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        # a.flac already staged from a prior interrupted attempt; its source is gone.
        (import_folder / "a.flac").write_text("aaa")
        files = [
            {"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\a.flac", "size": 3},
            {"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\b.flac", "size": 4},
        ]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), failed_grab)
        assert ok is True
        assert failed_grab == []
        # Already-staged file untouched (not re-moved or duplicated); the other moved.
        assert (import_folder / "a.flac").read_text() == "aaa"
        assert (import_folder / "b.flac").exists()
        assert not (src_dir / "b.flac").exists()

    def test_resume_dst_present_but_wrong_size_still_fails(self, s, tmp_path):
        # A destination file at the WRONG size is not a valid already-staged copy, so
        # a missing source still fails the album (no truncated/corrupt import).
        s.slskd_download_dir = str(tmp_path)
        (tmp_path / "SrcFolder").mkdir()
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        (import_folder / "a.flac").write_text("XX")   # size 2, expected 3
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\a.flac", "size": 3}]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(_album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1


# --------------------------------------------------------------------------- #
# Coverage check — the tracked set must account for the whole release
#
# The completeness check only proves every file we TRACKED arrived. An album that
# was grabbed short in the first place (a partially registered enqueue, a folder
# whose count was inflated by resource forks) passes it cleanly and stages a few
# tracks light, so the tagger reports missing tracks and parks it for review — the
# wrong queue, since nothing about a short download needs a human to read metadata.
# --------------------------------------------------------------------------- #
class TestCoverageCheck:
    def _staged(self, s, tmp_path, n_files, **extra):
        """Stage `n_files` tracked files and return (album_data, import_folder)."""
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = []
        for i in range(n_files):
            (src_dir / f"t{i}.flac").write_text("d")
            files.append({
                "file_dir": "remote\\SrcFolder",
                "filename": f"remote\\SrcFolder\\t{i}.flac",
                "username": "peer",
            })
        return _album_data(files, **extra), import_folder

    def test_short_album_fails_and_is_not_staged(self, s, tmp_path):
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=5)
        failed_grab = []
        _rm_dirs, ok = s.move_files_to_import_folder(
            album_data, str(import_folder), failed_grab)
        assert ok is False
        assert failed_grab == [{"id": 1, "title": "Album", "artistName": "Artist"}]
        # Rolled back: nothing left behind for the tagger to park.
        assert not import_folder.exists()

    def test_short_album_discards_its_downloaded_files(self, s, tmp_path):
        # The retry is deliberately going to a DIFFERENT peer, so these bytes are
        # never wanted again. Leaving them behind grows the download dir without
        # bound and — because a remote folder maps to download_dir/<its basename>,
        # which the replacement peer's folder can share — parks the stale files on
        # exactly the filenames the retry wants, so slskd renames the real downloads
        # to "<stem>_<ticks><ext>" and staging adopts the old short copies instead.
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=5)
        _rm_dirs, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False
        assert not (tmp_path / "SrcFolder" / "t0.flac").exists()
        assert not (tmp_path / "SrcFolder" / "t1.flac").exists()
        # Emptied, so the folder goes too.
        assert not (tmp_path / "SrcFolder").exists()

    def test_discard_also_removes_slskd_renamed_orphans(self, s, tmp_path):
        # slskd write-conflict renames of a tracked file are that file, under
        # another name; leaving them is exactly the poisoning this discard prevents.
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=5)
        orphan = tmp_path / "SrcFolder" / f"t0_{TICKS}.flac"
        orphan.write_text("d")
        s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert not orphan.exists()

    def test_discard_spares_a_co_located_album(self, s, tmp_path):
        # Two remote folders sharing a basename map to ONE local directory, so the
        # sweep must be per tracked name — never a glob over the folder.
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=5)
        neighbour = tmp_path / "SrcFolder" / "someone-elses.flac"
        neighbour.write_text("d")
        s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert neighbour.exists()
        # Folder still occupied, so it survives too.
        assert (tmp_path / "SrcFolder").is_dir()

    def test_move_failure_keeps_its_files(self, s, tmp_path, monkeypatch):
        # Only the coverage exit discards. Every other failure is retrying the SAME
        # grab, so its bytes are still good and must not be thrown away.
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=2)
        real_move = s.shutil.move
        calls = {"n": 0}

        def flaky_move(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk error")
            real_move(src, dst)

        monkeypatch.setattr(s.shutil, "move", flaky_move)
        _rm_dirs, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False
        assert (tmp_path / "SrcFolder" / "t0.flac").exists()
        assert (tmp_path / "SrcFolder" / "t1.flac").exists()

    def test_short_album_blocks_the_supplying_peer_at_threshold(self, s, tmp_path):
        # The condition is deterministic — that folder is short every time — so one
        # occurrence must exclude the peer outright rather than creeping the counter
        # up while the same short folder is re-downloaded.
        s.enable_download_blocklist = True
        s.max_peer_download_failures = 3
        s.download_blocklist = {}
        s.download_blocklist_path = str(tmp_path / "blocklist.json")
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=5)
        s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert s.is_album_user_blocked(s.download_blocklist, 1, "peer", 3) is True

    def test_multi_peer_short_album_does_not_max_out_every_peer(self, s, tmp_path):
        # Regression: a multi-disc album is sourced from several peers and we only
        # know the ALBUM is short, not which disc fell short. Charging every peer the
        # full threshold blamed peers whose disc was complete and — because
        # count_blocked_peers counts distinct peers AT the threshold, and the
        # rolled-back album lands in failed_grab — pushed the album past
        # purge_exhausted_download_albums' give-up line on its FIRST coverage
        # failure, deleting it from the wanted list instead of re-searching it.
        s.enable_download_blocklist = True
        s.max_peer_download_failures = 3
        s.max_download_failures = 3
        s.download_blocklist = {}
        s.download_blocklist_path = str(tmp_path / "blocklist.json")
        album_data, import_folder = self._staged(s, tmp_path, 3, track_count=9)
        for file, peer in zip(album_data["files"], ("p1", "p2", "p3")):
            file["username"] = peer
        _rm_dirs, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False
        for peer in ("p1", "p2", "p3"):
            assert s.is_album_user_blocked(s.download_blocklist, 1, peer, 3) is False
        assert s.count_blocked_peers(s.download_blocklist, 1, 3) < s.max_download_failures

    def test_complete_album_stages(self, s, tmp_path):
        album_data, import_folder = self._staged(s, tmp_path, 5, track_count=5)
        _rm_dirs, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is True

    def test_extra_tracks_stage(self, s, tmp_path):
        # Bonus tracks / a longer pressing are not a short grab.
        album_data, import_folder = self._staged(s, tmp_path, 7, track_count=5)
        _rm_dirs, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is True

    @pytest.mark.parametrize("track_count", [None, 0, "12"])
    def test_unusable_track_count_is_exempt(self, s, tmp_path, track_count):
        # Grab entries persisted before track_count was recorded, and releases with
        # no track metadata, must behave exactly as they did before this check.
        album_data, import_folder = self._staged(s, tmp_path, 2, track_count=track_count)
        _rm_dirs, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is True

    def test_beets_consumed_album_is_not_a_short_grab(self, s, tmp_path):
        # An interrupted beets run already moved some tracks into the library. They
        # stay TRACKED (just absent from disk), so the release is still covered and
        # the album must reach beets to be reconciled — not be re-searched, which
        # would re-download what is already imported.
        # beets_import_started is the evidence that a beets run actually happened.
        # Without it "missing from source and staging" is equally the signature of
        # files deleted by hand, or of an album whose staging folder was never
        # created — see TestBeetsConsumedPrecondition in
        # test_import_recovery_guard.py.
        s.use_beets = True
        album_data, import_folder = self._staged(
            s, tmp_path, 5, track_count=5, beets_import_started=True)
        os.remove(tmp_path / "SrcFolder" / "t0.flac")
        _rm_dirs, ok = s.move_files_to_import_folder(
            album_data, str(import_folder), [], recovering=True)
        assert ok is True
        assert album_data["files"][0]["beets_consumed"] is True

    def test_sidecars_do_not_count_towards_coverage(self, s):
        # With use_extension_whitelist on, download_filter admits .cue/.log/art
        # alongside the music and the album tracks them too. Counting those would
        # let 3 tracks plus 2 sidecars pass for a 5-track release — the exact short
        # album this check exists to catch.
        album_data = _album_data(
            [{"filename": f"d\\t{i}.flac", "file_dir": "d", "username": "peer"}
             for i in range(3)]
            + [{"filename": "d\\album.cue", "file_dir": "d", "username": "peer"},
               {"filename": "d\\rip.log", "file_dir": "d", "username": "peer"}],
            track_count=5,
        )
        assert s._coverage_ok(album_data) is False

    def test_coverage_ok_without_usernames_still_fails_the_album(self, s):
        # No peer to blame (older entries carry no username) — the album is still
        # short, so it must still fail; only the blocklisting is skipped.
        album_data = _album_data(
            [{"filename": "d\\a.flac", "file_dir": "d"}], track_count=4)
        assert s._coverage_ok(album_data) is False


# --------------------------------------------------------------------------- #
# find_renamed_source — slskd's write-conflict rename
#
# When the destination path already exists, slskd (C#) writes
# <stem>_<DateTime.Ticks><ext> instead of overwriting. Soularr looks for the exact
# remote basename, so those files were invisible: the album failed with "Source
# file missing", was re-searched, re-downloaded into the same folder, and collided
# again — a self-amplifying loop that litters the folder with orphans.
# --------------------------------------------------------------------------- #
TICKS = "639193163838853764"   # real value observed on disk: .NET DateTime.Ticks


class TestFindRenamedSource:
    def test_finds_single_ticks_variant_at_expected_size(self, s, tmp_path):
        (tmp_path / f"song_{TICKS}.flac").write_text("data")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) == \
            str(tmp_path / f"song_{TICKS}.flac")

    def test_returns_none_when_no_variant(self, s, tmp_path):
        (tmp_path / "other.flac").write_text("data")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) is None

    def test_returns_none_when_size_mismatch(self, s, tmp_path):
        # A wrong-size candidate is a partial/different encode, not our file.
        (tmp_path / f"song_{TICKS}.flac").write_text("XX")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) is None

    def test_returns_none_when_ambiguous(self, s, tmp_path):
        # Two same-size candidates: we cannot tell which is the real one, so refuse.
        (tmp_path / f"song_{TICKS}.flac").write_text("data")
        (tmp_path / "song_639193163838853999.flac").write_text("data")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) is None

    def test_ignores_different_stem(self, s, tmp_path):
        (tmp_path / f"another_{TICKS}.flac").write_text("data")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) is None

    def test_ignores_different_extension(self, s, tmp_path):
        (tmp_path / f"song_{TICKS}.mp3").write_text("data")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) is None

    def test_ignores_short_numeric_suffix(self, s, tmp_path):
        # A track legitimately named "song_2020.flac" is not a ticks rename.
        (tmp_path / "song_2020.flac").write_text("data")
        assert s.find_renamed_source(str(tmp_path), "song.flac", 4) is None

    def test_missing_folder_is_none(self, s, tmp_path):
        assert s.find_renamed_source(str(tmp_path / "nope"), "song.flac", 4) is None


class TestMoveFilesAdoptsRenamed:
    def test_adopts_ticks_renamed_source(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        # slskd renamed it on write-conflict; the plain name does not exist.
        (src_dir / f"song_{TICKS}.flac").write_text("data")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
            "size": 4,
        }]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(
            _album_data(files), str(import_folder), failed_grab)
        assert ok is True
        assert failed_grab == []
        # Staged under the EXPECTED name, so beets sees a clean tracklist.
        assert (import_folder / "song.flac").read_text() == "data"
        assert not (src_dir / f"song_{TICKS}.flac").exists()

    def test_adopts_renamed_source_for_multi_disc(self, s, tmp_path):
        # The staging name carries a "Disk N - " prefix, but the SOURCE file does not.
        # Looking up the variant by the prefixed name would never match.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / f"song_{TICKS}.flac").write_text("data")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
            "size": 4,
            "disk_no": 2, "disk_count": 2,
        }]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(
            _album_data(files), str(import_folder), failed_grab)
        assert ok is True
        assert failed_grab == []
        assert (import_folder / "Disk 2 - song.flac").read_text() == "data"

    def test_ambiguous_variant_still_fails_album(self, s, tmp_path):
        # Conservative: when we cannot identify the file, behave exactly as before.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / f"song_{TICKS}.flac").write_text("data")
        (src_dir / "song_639193163838853999.flac").write_text("data")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
            "size": 4,
        }]
        failed_grab = []
        rm_dirs, ok = s.move_files_to_import_folder(
            _album_data(files), str(import_folder), failed_grab)
        assert ok is False
        assert len(failed_grab) == 1

    def test_already_staged_check_wins_over_adoption(self, s, tmp_path):
        # A valid already-staged copy at dst short-circuits before adoption, so an
        # interrupted-import resume never re-moves a stray variant over the good file.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / f"song_{TICKS}.flac").write_text("junk")
        import_folder = tmp_path / "import"
        import_folder.mkdir()
        (import_folder / "song.flac").write_text("data")
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
            "size": 4,
        }]
        rm_dirs, ok = s.move_files_to_import_folder(
            _album_data(files), str(import_folder), [])
        assert ok is True
        assert (import_folder / "song.flac").read_text() == "data"


# --------------------------------------------------------------------------- #
# recover_pending_imports (Phase 4.8)
# --------------------------------------------------------------------------- #
class TestRecoverPendingImports:
    def test_redrives_importing_and_drops_on_success(self, s, monkeypatch):
        called = []
        monkeypatch.setattr(s, "process_completed_album",
                            lambda entry, failed, recovering=False, **_: called.append(entry["album_id"]))
        loaded = {
            1: {"import_state": "importing", "title": "T", "artist": "A", "files": []},
            2: {"title": "other", "files": []},   # a normal in-flight download
        }
        result = s.recover_pending_imports(loaded)
        assert called == [1]
        assert 1 not in result          # recovered -> dropped from the resume set
        assert 2 in result              # untouched in-flight download stays

    def test_keeps_entry_when_recovery_crashes(self, s, monkeypatch):
        def boom(entry, failed, recovering=False, **_):
            raise RuntimeError("disk full")
        monkeypatch.setattr(s, "process_completed_album", boom)
        loaded = {1: {"import_state": "importing", "files": []}}
        result = s.recover_pending_imports(loaded)
        assert 1 in result              # left marked importing to retry next start

    def test_noop_without_importing_entries(self, s, monkeypatch):
        monkeypatch.setattr(s, "process_completed_album",
                            lambda e, f, **_: pytest.fail("must not re-import a normal entry"))
        loaded = {1: {"title": "T", "files": []}}
        result = s.recover_pending_imports(loaded)
        assert result == {1: {"title": "T", "files": []}}

    def test_empty_is_noop(self, s):
        assert s.recover_pending_imports({}) == {}


# --------------------------------------------------------------------------- #
# cleanup_source_dirs
# --------------------------------------------------------------------------- #
class TestCleanupSourceDirs:
    def test_removes_empty_dir(self, s, tmp_path):
        d = tmp_path / "empty"
        d.mkdir()
        s.cleanup_source_dirs([str(d)], str(tmp_path / "import"))
        assert not d.exists()

    def test_keeps_nonempty_dir(self, s, tmp_path):
        d = tmp_path / "full"
        d.mkdir()
        (d / "leftover.flac").write_text("x")
        s.cleanup_source_dirs([str(d)], str(tmp_path / "import"))
        assert d.exists()

    def test_skips_import_folder_itself(self, s, tmp_path):
        imp = tmp_path / "import"
        imp.mkdir()
        s.cleanup_source_dirs([str(imp)], str(imp))
        assert imp.exists()


# --------------------------------------------------------------------------- #
# move_album_to_processed
# --------------------------------------------------------------------------- #
class TestMoveAlbumToProcessed:
    def _staged(self, s, tmp_path):
        # Always point the download dir at tmp_path: with processed_dir unset the
        # album is relocated there, and a test must never write outside tmp_path.
        s.slskd_download_dir = str(tmp_path)
        staged = tmp_path / ".staging" / "1" / "Artist - Album (2020)"
        staged.mkdir(parents=True)
        (staged / "song.flac").write_text("data")
        return staged

    def test_unset_processed_dir_relocates_into_download_dir(self, s, tmp_path):
        # The staging area is an internal working directory, so the album leaves it
        # even with processed_dir unset -- landing in download_dir/<folder name>, the
        # documented "keep finished albums in download_dir" location.
        s.processed_dir = None
        staged = self._staged(s, tmp_path)
        result = s.move_album_to_processed(_album_data([]), str(staged))
        assert result == str(tmp_path / "Artist - Album (2020)")
        assert (tmp_path / "Artist - Album (2020)" / "song.flac").exists()
        assert not staged.exists()

    def test_moves_folder(self, s, tmp_path):
        processed = tmp_path / "processed"
        s.processed_dir = str(processed)
        staged = self._staged(s, tmp_path)
        result = s.move_album_to_processed(_album_data([]), str(staged))
        final = processed / "Artist - Album (2020)"
        assert result == str(final)
        assert (final / "song.flac").exists()
        assert not staged.exists()

    def test_creates_processed_dir(self, s, tmp_path):
        processed = tmp_path / "nested" / "processed"
        s.processed_dir = str(processed)
        staged = self._staged(s, tmp_path)
        result = s.move_album_to_processed(_album_data([]), str(staged))
        assert result == str(processed / "Artist - Album (2020)")
        assert processed.is_dir()

    def test_existing_destination_is_parked_alongside_not_replaced(self, s, tmp_path):
        # A folder of the same name already exists in processed_dir. It cannot be
        # assumed to be a stale copy of the SAME album -- two releases can sanitize to
        # one folder name -- so it is kept and the incoming album parked beside it.
        processed = tmp_path / "processed"
        s.processed_dir = str(processed)
        occupied = processed / "Artist - Album (2020)"
        occupied.mkdir(parents=True)
        (occupied / "old.flac").write_text("old")
        staged = self._staged(s, tmp_path)
        result = s.move_album_to_processed(_album_data([]), str(staged))
        # The occupant survives untouched.
        assert (occupied / "old.flac").read_text() == "old"
        # The incoming album lands beside it, not nested inside it.
        assert result == str(processed / "Artist - Album (2020) (2)")
        assert (processed / "Artist - Album (2020) (2)" / "song.flac").exists()
        assert not (occupied / "Artist - Album (2020)").exists()

    def test_existing_destination_album_is_never_destroyed(self, s, tmp_path, monkeypatch):
        # Two albums whose titles sanitize to the same folder name (or the same album
        # parked twice) collided here: the second rmtree'd the first. For the review
        # queue that is silent data loss -- park_album_for_review is followed by
        # delete_from_wanted, so the destroyed album is in neither the library, the
        # wanted list, nor review. It also looks exactly like "missing tracks" when
        # the survivor is the shorter release.
        s.needs_review_dir = str(tmp_path / "review")
        existing = tmp_path / "review" / "Artist - Album (2020)"
        existing.mkdir(parents=True)
        (existing / "01 first album track.flac").write_text("original")
        staging = _staging(tmp_path)
        staging.mkdir(parents=True)
        (staging / "01 second album track.flac").write_text("incoming")
        final = s.park_album_for_review(_album_data([]), str(staging))
        # Nothing from the album already parked may be lost.
        assert (existing / "01 first album track.flac").read_text() == "original"
        # The incoming album is still parked somewhere, not dropped.
        assert os.path.isfile(os.path.join(final, "01 second album track.flac"))

    def test_failure_reports_none_and_leaves_folder_in_place(
            self, s, tmp_path, monkeypatch):
        # A failed relocation must NOT return a path. Returning the original path
        # is the same shape of value a success returns, so every caller read it as
        # "the move happened" and went on to delete_from_wanted -- leaving the
        # album in neither the library, the wanted list, nor review, with its audio
        # in the hidden staging dir. None is the only answer the caller cannot
        # mistake for success.
        processed = tmp_path / "processed"
        s.processed_dir = str(processed)
        staged = self._staged(s, tmp_path)
        monkeypatch.setattr(s.shutil, "move",
                            MagicMock(side_effect=OSError("cross-device fail")))
        result = s.move_album_to_processed(_album_data([]), str(staged))
        assert result is None
        # The audio is still where it was -- nothing is destroyed by the failure.
        assert (staged / "song.flac").exists()

    def test_park_failure_reports_none(self, s, tmp_path, monkeypatch):
        s.needs_review_dir = str(tmp_path / "review")
        staging = _staging(tmp_path)
        staging.mkdir(parents=True)
        (staging / "song.flac").write_text("data")
        monkeypatch.setattr(s.shutil, "move",
                            MagicMock(side_effect=PermissionError("denied")))
        assert s.park_album_for_review(_album_data([]), str(staging)) is None
        assert (staging / "song.flac").exists()

    def test_unset_dest_dir_is_success_not_failure(self, s, tmp_path):
        # A falsy dest_dir is a configured no-op, not a failure: the album stays
        # put deliberately and the caller must carry on. It must keep returning a
        # path so it stays distinguishable from the failure above.
        s.needs_review_dir = None
        staging = _staging(tmp_path)
        staging.mkdir(parents=True)
        (staging / "song.flac").write_text("data")
        assert s.park_album_for_review(
            _album_data([]), str(staging)) == str(staging)


# --------------------------------------------------------------------------- #
# write_audio_tags
# --------------------------------------------------------------------------- #
class TestWriteAudioTags:
    def test_tags_audio_files(self, s, monkeypatch, tmp_path):
        song = MagicMock()
        song.__setitem__ = MagicMock()
        load = MagicMock(return_value=song)
        monkeypatch.setattr(s.music_tag, "load_file", load)
        files = [{"import_path": str(tmp_path / "x.flac")}]
        s.write_audio_tags(_album_data(files))
        load.assert_called_once()
        song.save.assert_called_once()

    def test_skips_non_audio(self, s, monkeypatch, tmp_path):
        load = MagicMock()
        monkeypatch.setattr(s.music_tag, "load_file", load)
        files = [{"import_path": str(tmp_path / "cover.jpg")}]
        s.write_audio_tags(_album_data(files))
        load.assert_not_called()

    def test_disk_tags_written(self, s, monkeypatch, tmp_path):
        song = MagicMock()
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock(return_value=song))
        files = [{"import_path": str(tmp_path / "x.flac"), "disk_no": 1, "disk_count": 2}]
        s.write_audio_tags(_album_data(files))
        song.__setitem__.assert_any_call("discnumber", 1)
        song.__setitem__.assert_any_call("totaldiscs", 2)

    def test_tag_error_swallowed(self, s, monkeypatch, tmp_path):
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock(side_effect=Exception("bad")))
        files = [{"import_path": str(tmp_path / "x.flac")}]
        # Should not raise.
        s.write_audio_tags(_album_data(files))


# --------------------------------------------------------------------------- #
# process_completed_album
# --------------------------------------------------------------------------- #
class TestProcessCompletedAlbum:
    def test_failed_move_to_processed_is_not_recorded_as_imported(
            self, s, tmp_path, monkeypatch):
        # The legacy tail's relocation used to be genuinely cosmetic -- the album
        # was tagged in place and "leaving it in the download directory" left it
        # somewhere visible. Since staging moved under a hidden .staging/<id>/,
        # a failed move strands the album where no scan will ever find it, so
        # recording "imported" and dropping it from wanted loses it while
        # reporting success.
        s.slskd_download_dir = str(tmp_path)
        s.processed_dir = str(tmp_path / "processed")
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        deleted, recorded = [], []
        monkeypatch.setattr(s, "delete_from_wanted",
                            lambda aid, reason=None: deleted.append(aid) or True)
        monkeypatch.setattr(s, "stats_record_grab",
                            lambda ad, outcome: recorded.append(outcome))
        real_move = s.shutil.move

        def move(src, dst):
            if os.path.normpath(s.processed_dir) in os.path.normpath(dst):
                raise OSError(28, "No space left on device", dst)
            return real_move(src, dst)

        monkeypatch.setattr(s.shutil, "move", move)
        with pytest.raises(RuntimeError, match="could not be moved"):
            s.process_completed_album(_album_data(files), [])
        assert recorded == []     # never claim an import that did not happen
        assert deleted == []      # still wanted, so it can be retried

    def test_full_flow(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
        }]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        s.process_completed_album(_album_data(files), [])
        expected = tmp_path / "Artist - Album (2020)"
        assert expected.exists()
        assert (expected / "song.flac").exists()
        assert deleted == [1]

    def test_a_failed_wanted_delete_says_what_it_costs(self, s, tmp_path, monkeypatch, caplog):
        # delete_from_wanted reports failure by returning False and never raises,
        # so a caller that drops the value cannot tell a removed album from one
        # still sitting in Seekr's wanted list. The album is then searched and
        # downloaded again every cycle -- the import itself succeeded, so nothing
        # else ever complains. The warning has to name the album AND the
        # consequence, or the line is noise in a log nobody greps.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: False)
        with caplog.at_level("WARNING"):
            s.process_completed_album(_album_data(files), [])
        assert "Artist" in caplog.text and "Album" in caplog.text
        assert "wanted" in caplog.text.lower()
        assert "again" in caplog.text.lower() or "re-download" in caplog.text.lower()

    def test_a_failed_wanted_delete_is_queued_for_the_next_cycle(self, s, tmp_path, monkeypatch):
        # Reporting the failure is not enough on its own: the next cycle has to
        # try again, before it fetches the wanted list, or the album is
        # downloaded a second time for nothing.
        s.clear_pending_wanted_deletes()
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: False)
        try:
            s.process_completed_album(_album_data(files), [])
            assert s.pending_wanted_delete_count() == 1
        finally:
            s.clear_pending_wanted_deletes()

    def test_staging_folder_is_not_reachable_as_a_source_folder(self, s, tmp_path, monkeypatch):
        # src_folder is always download_dir/<one remote basename>. Staging must never
        # sit at that same depth, or a peer folder named "Artist - Album (Year)" --
        # the exact convention peers use -- resolves onto another album's staging dir.
        s.slskd_download_dir = str(tmp_path)
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac",
                  "size": 4}]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        # Capture the STAGING path: import_folder is rewritten to the album's final
        # home by the time process_completed_album returns.
        seen = {}
        monkeypatch.setattr(s, "sweep_staging_folder",
                            lambda ad, folder, q: seen.setdefault("staging", folder)
                            and None or ([], []))
        s.process_completed_album(_album_data(files), [])
        assert os.path.dirname(seen["staging"]) != str(tmp_path), (
            "staging folder is a direct child of the download dir, so a peer folder "
            "of the same name resolves onto it")

    def test_another_albums_import_cannot_steal_from_staging(self, s, tmp_path, monkeypatch):
        # Regression for "Completeness check failed: 1 of N". Album Q matched a peer
        # folder whose basename equals album P's staging folder name; Q's import then
        # moved files straight out of P's staging folder mid-import, and P failed
        # completeness for exactly the stolen track.
        s.slskd_download_dir = str(tmp_path)
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)

        p_src = tmp_path / "PeerFolder"
        p_src.mkdir()
        for n in ("01 one.flac", "02 two.flac", "03 three.flac"):
            (p_src / n).write_text("data")
        p_files = [{"file_dir": "r\\PeerFolder",
                    "filename": f"r\\PeerFolder\\{n}", "size": 4}
                   for n in ("01 one.flac", "02 two.flac", "03 three.flac")]
        album_p = _album_data(p_files)

        # Q's remote folder basename is exactly P's staging folder name.
        p_staging_name = s.sanitize_folder_name("Artist - Album (2020)")
        q_files = [{"file_dir": f"r\\{p_staging_name}",
                    "filename": f"r\\{p_staging_name}\\02 two.flac", "size": 4}]
        album_q = {"album_id": 2, "title": "Two", "artist": "Artist", "year": "2020",
                   "files": q_files}

        # Force the interleaving the threaded importer produces: Q imports after P has
        # staged its files but before P's completeness check.
        real_move = s.importer.shutil.move
        state = {"fired": False}

        def hooked_move(src, dst):
            result = real_move(src, dst)
            if not state["fired"] and os.path.basename(dst).startswith("03"):
                state["fired"] = True
                q_staging = tmp_path / "qstage"
                q_staging.mkdir(exist_ok=True)
                s.move_files_to_import_folder(album_q, str(q_staging), [])
            return result

        monkeypatch.setattr(s.importer.shutil, "move", hooked_move)
        failed = []
        s.process_completed_album(album_p, failed)
        assert state["fired"], "the interleaved import never ran"
        # P must still have all three tracks staged.
        assert failed == []
        for n in ("01 one.flac", "02 two.flac", "03 three.flac"):
            assert os.path.isfile(os.path.join(album_p["import_folder"], n)), \
                f"{n} was stolen out of P's staging folder"

    def test_two_albums_with_the_same_name_do_not_share_a_staging_folder(
            self, s, tmp_path, monkeypatch):
        # Distinct Seekr albums can produce identical "Artist - Title (Year)" strings
        # (duplicate release rows; titles that sanitize together). Sharing one staging
        # folder mixes their tracks: each album's own completeness check still passes,
        # so both are handed to beets a folder holding the union -- and whichever
        # parks first relocates the folder out from under the other.
        s.slskd_download_dir = str(tmp_path)
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        staged = []
        monkeypatch.setattr(s, "sweep_staging_folder",
                            lambda ad, folder, q: staged.append((ad["album_id"], folder))
                            or ([], []))
        for album_id, track in ((1, "a.flac"), (2, "b.flac")):
            src = tmp_path / f"Src{album_id}"
            src.mkdir()
            (src / track).write_text("data")
            files = [{"file_dir": f"r\\Src{album_id}",
                      "filename": f"r\\Src{album_id}\\{track}", "size": 4}]
            s.process_completed_album(_album_data(files, album_id=album_id), [])
        assert len(staged) == 2
        assert staged[0][1] != staged[1][1], "both albums staged into one folder"

    def test_sweeps_orphan_from_staging_before_import(self, s, tmp_path, monkeypatch):
        # Residue left in the staging folder by a rolled-back earlier attempt (whose
        # rmdir found the folder non-empty) must not reach the tagger/beets -- one
        # surplus file is enough to park the whole album.
        s.slskd_download_dir = str(tmp_path)
        s.dupe_quarantine_dir = str(tmp_path / "dupes")
        staging = _staging(tmp_path)
        staging.mkdir(parents=True)
        (staging / f"song_{TICKS}.flac").write_text("orphan")
        src = tmp_path / "SrcFolder"
        src.mkdir()
        (src / "song.flac").write_text("data")
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
            "size": 4,
        }]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        s.process_completed_album(_album_data(files), [])
        # The real track survives into the album's final home; the orphan never got
        # there, and is recoverable in quarantine.
        final = tmp_path / "Artist - Album (2020)"
        assert (final / "song.flac").exists()
        assert not (final / f"song_{TICKS}.flac").exists()
        assert (tmp_path / "dupes" / "Artist - Album (2020)" /
                f"song_{TICKS}.flac").read_text() == "orphan"

    def test_relocates_to_processed_dir(self, s, tmp_path, monkeypatch):
        download = tmp_path / "download"
        download.mkdir()
        processed = tmp_path / "processed"
        s.slskd_download_dir = str(download)
        s.processed_dir = str(processed)
        src_dir = download / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{
            "file_dir": "r\\SrcFolder",
            "filename": "r\\SrcFolder\\song.flac",
        }]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        album = _album_data(files)
        s.process_completed_album(album, [])
        final = processed / "Artist - Album (2020)"
        assert (final / "song.flac").exists()
        # Nothing left behind in the download dir, and album_data/import paths
        # point at the final location.
        assert not (download / "Artist - Album (2020)").exists()
        assert album["import_folder"] == str(final)
        assert files[0]["import_path"] == str(final / "song.flac")

    def test_release_type_appended(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        s.process_completed_album(_album_data([], release_type="EP"), [])
        assert (tmp_path / "Artist - Album (2020) [EP]").exists()

    def test_blank_year_omits_parens(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        data = _album_data([])
        data["year"] = ""
        s.process_completed_album(data, [])
        assert (tmp_path / "Artist - Album").exists()

    def test_move_failure_aborts_before_delete(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        deleted = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid))
        monkeypatch.setattr(s, "move_files_to_import_folder",
                            lambda *a, **k: ([], False))
        s.process_completed_album(_album_data([]), [])
        # On move failure it returns early and never deletes from wanted.
        assert deleted == []

    def test_import_clears_search_denylist_entry(self, s, tmp_path, monkeypatch):
        # A successful import must clear the album's accumulated search-failure
        # tally: the import thread removes the album from grab_list before the
        # end-of-cycle denylist reconciliation runs, so without import-time
        # clearing a previously-denylisted album keeps a stale failure count.
        s.slskd_download_dir = str(tmp_path)
        s.enable_search_denylist = True
        s.save_search_denylist(s.denylist_file_path,
                               {"1": {"failures": 2, "last_attempt": "t", "album_id": 1}})
        src_dir = tmp_path / "SrcFolder"
        src_dir.mkdir()
        (src_dir / "song.flac").write_text("data")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        s.process_completed_album(_album_data(files), [])
        assert s.load_search_denylist(s.denylist_file_path) == {}


# --------------------------------------------------------------------------- #
# dispose_duplicate_album
# --------------------------------------------------------------------------- #
class TestDisposeDuplicateAlbum:
    """
    An album beets refused because the library ALREADY holds it. The copy is
    surplus by definition, so the default is to delete it rather than let
    duplicates_dir accumulate a second library nobody ever reads.
    """

    def _album(self, tmp_path):
        folder = tmp_path / "Artist - Album (2020)"
        folder.mkdir()
        (folder / "song.flac").write_text("data")
        return folder

    def test_deletes_the_folder_when_enabled(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        s.delete_duplicates = True
        s.duplicates_dir = str(tmp_path / "dupes")
        folder = self._album(tmp_path)
        assert s.dispose_duplicate_album(str(folder)) == ("deleted", None)
        assert not folder.exists()
        # ...and it was not filed in duplicates_dir on the way out.
        assert not (tmp_path / "dupes").exists()

    def test_moves_to_duplicates_dir_when_disabled(self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        s.delete_duplicates = False
        s.duplicates_dir = str(tmp_path / "dupes")
        folder = self._album(tmp_path)
        assert s.dispose_duplicate_album(str(folder)) == (
            "moved", str(tmp_path / "dupes" / "Artist - Album (2020)"))
        assert (tmp_path / "dupes" / "Artist - Album (2020)" / "song.flac").exists()

    def test_falls_back_to_the_review_dir_when_moving_with_no_duplicates_dir(
            self, s, tmp_path):
        s.slskd_download_dir = str(tmp_path)
        s.delete_duplicates = False
        s.duplicates_dir = None
        s.needs_review_dir = str(tmp_path / "review")
        folder = self._album(tmp_path)
        action, dest = s.dispose_duplicate_album(str(folder))
        assert action == "moved"
        assert dest == str(tmp_path / "review" / "Artist - Album (2020)")

    def test_a_failed_delete_reports_stranded_and_leaves_the_folder(
            self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        s.delete_duplicates = True
        folder = self._album(tmp_path)

        def boom(path, **_kw):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.shutil, "rmtree", boom)
        assert s.dispose_duplicate_album(str(folder)) == ("stranded", None)
        assert (folder / "song.flac").exists()

    def test_a_failed_move_reports_stranded(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        s.delete_duplicates = False
        s.duplicates_dir = str(tmp_path / "dupes")
        folder = self._album(tmp_path)
        # _relocate_album_folder returns None on failure, never the original
        # path, so "moved" must not be reported for a folder that went nowhere.
        monkeypatch.setattr(s, "_relocate_album_folder", lambda *a, **k: None)
        assert s.dispose_duplicate_album(str(folder)) == ("stranded", None)

    def test_a_protected_path_is_never_deleted(self, s, tmp_path):
        # Defence in depth: a caller that hands this the download root itself
        # must not empty the download directory.
        s.delete_duplicates = True
        s.slskd_download_dir = str(tmp_path / "downloads")
        os.makedirs(s.slskd_download_dir)
        (tmp_path / "downloads" / "song.flac").write_text("data")
        assert s.dispose_duplicate_album(s.slskd_download_dir) == ("stranded", None)
        assert (tmp_path / "downloads" / "song.flac").exists()


# --------------------------------------------------------------------------- #
# process_completed_album — beets backend
# --------------------------------------------------------------------------- #
class TestProcessCompletedAlbumBeets:
    def _setup(self, s, tmp_path, monkeypatch):
        """Stage a real album in the download dir with beets enabled; stub the
        wanted-delete and stats recorder. Returns (files, staging, deleted, recorded)."""
        s.slskd_download_dir = str(tmp_path)
        s.use_beets = True
        s.processed_dir = str(tmp_path / "processed")
        s.needs_review_dir = str(tmp_path / "review")
        src = tmp_path / "SrcFolder"
        src.mkdir()
        (src / "song.flac").write_text("data")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        deleted, recorded = [], []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        monkeypatch.setattr(s, "stats_record_grab", lambda ad, outcome: recorded.append(outcome))
        staging = _staging(tmp_path)
        return files, staging, deleted, recorded

    def test_imported_moves_via_beets_and_deletes_wanted(self, s, tmp_path, monkeypatch):
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)

        def fake_beets(folder, **_kw):  # confident match: beets moved the audio out
            for n in list(os.listdir(folder)):
                os.remove(os.path.join(folder, n))
            return "imported"

        monkeypatch.setattr(s, "beets_import_album", fake_beets)
        album = _album_data(files)
        s.process_completed_album(album, [])
        assert recorded == ["imported"]
        assert deleted == [1]
        assert not staging.exists()  # emptied staging folder cleaned up
        assert album["import_folder"] == s.processed_dir

    def test_needs_review_parks_and_deletes_wanted(self, s, tmp_path, monkeypatch):
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        album = _album_data(files)
        s.process_completed_album(album, [])
        assert recorded == ["needs_review"]
        assert deleted == [1]  # dropped from wanted; review folder is the to-do queue
        parked = tmp_path / "review" / "Artist - Album (2020)"
        assert (parked / "song.flac").exists()
        assert not staging.exists()
        assert album["import_folder"] == str(parked)

    def test_failed_park_keeps_album_wanted_and_journaled(
            self, s, tmp_path, monkeypatch):
        # The album could not be parked, so it is in neither the library nor the
        # review queue. Dropping it from the wanted list here loses it outright.
        # Raising is what keeps it: process_completed_album's caller leaves a
        # raised album marked import_state="importing" (monitor.py) for
        # recover_pending_imports, and never reaches delete_from_wanted.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        real_move = s.shutil.move

        def move(src, dst):
            if os.path.normpath(s.needs_review_dir) in os.path.normpath(dst):
                raise PermissionError(13, "Permission denied", dst)
            return real_move(src, dst)

        monkeypatch.setattr(s.shutil, "move", move)
        album = _album_data(files)
        with pytest.raises(RuntimeError, match="could not be parked"):
            s.process_completed_album(album, [])
        assert deleted == []      # still wanted, so it can be retried
        assert recorded == []     # not accounted as a completed park
        # The audio is still staged, which is what makes recovery possible.
        assert (staging / "song.flac").exists()

    def test_album_stranded_by_a_failed_park_is_recovered_on_the_next_pass(
            self, s, tmp_path, monkeypatch):
        # End-to-end on the premise the raise depends on: an album whose park
        # failed must still be journaled "importing", so recover_pending_imports
        # re-drives it -- and once the destination is writable again it parks
        # properly and completes its accounting. Without this the raise would
        # merely trade silent loss for a stuck album.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        # The already-staged branch of move_files_to_import_folder (importer.py:211)
        # identifies a file a prior attempt already moved by size, so a recovery
        # pass needs it — real slskd file records always carry one.
        files[0]["size"] = len("data")
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        real_move = s.shutil.move
        broken = {"yes": True}

        def move(src, dst):
            if broken["yes"] and os.path.normpath(s.needs_review_dir) in \
                    os.path.normpath(dst):
                raise PermissionError(13, "Permission denied", dst)
            return real_move(src, dst)

        monkeypatch.setattr(s.shutil, "move", move)

        # Pass 1: the review dir is unwritable. The monitor journals the album
        # before launching the import and only unjournals it on a normal return.
        album = _album_data(files)
        loaded = {1: dict(album, import_state="importing")}
        with pytest.raises(RuntimeError):
            s.process_completed_album(album, [])
        assert loaded[1]["import_state"] == "importing"  # still journaled

        # Pass 2: the operator fixed the permissions; recovery re-drives it.
        broken["yes"] = False
        s.recover_pending_imports(loaded)
        assert loaded == {}                              # terminal, unjournaled
        assert deleted == [1]
        assert recorded == ["needs_review"]
        assert (tmp_path / "review" / "Artist - Album (2020)" / "song.flac").exists()

    def test_failed_divert_of_duplicate_still_drops_it_from_wanted(
            self, s, tmp_path, monkeypatch):
        # Deliberately unlike the park above. beets refused this album because the
        # library ALREADY has it, so the copy that failed to move is surplus: the
        # album is not at risk and keeping it wanted would re-download it forever.
        # Drop it as usual; the stranded staging folder is a disk leak to report,
        # not a lost album.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        s.delete_duplicates = False  # this test is about the divert path
        s.duplicates_dir = str(tmp_path / "dupes")
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "duplicate")
        real_move = s.shutil.move

        def move(src, dst):
            if os.path.normpath(s.duplicates_dir) in os.path.normpath(dst):
                raise OSError(28, "No space left on device", dst)
            return real_move(src, dst)

        monkeypatch.setattr(s.shutil, "move", move)
        s.process_completed_album(_album_data(files), [])
        assert deleted == [1]
        assert recorded == ["duplicate"]

    def test_duplicate_is_deleted_and_dropped_from_wanted(
            self, s, tmp_path, monkeypatch):
        # The default. The library already has the release, so this copy is
        # surplus: delete it rather than accumulate it somewhere nobody reads.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        s.delete_duplicates = True
        s.duplicates_dir = str(tmp_path / "dupes")
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "duplicate")
        album = _album_data(files)
        s.process_completed_album(album, [])
        assert recorded == ["duplicate"]
        assert deleted == [1]
        assert not staging.exists()
        assert not (tmp_path / "dupes").exists()
        assert not (tmp_path / "review" / "Artist - Album (2020)").exists()
        # import_folder keeps the staging path move_files_to_import_folder set —
        # the late rewrite only happens for a folder that still exists — so it is
        # never pointed at a duplicates/review destination nothing was filed in.
        assert album["import_folder"] == str(staging)

    def test_a_duplicate_that_could_not_be_deleted_is_still_dropped_from_wanted(
            self, s, tmp_path, monkeypatch):
        # Same reasoning as the failed divert below: the album is not at risk,
        # and keeping it wanted re-downloads it every cycle forever.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        s.delete_duplicates = True

        def boom(path, **_kw):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.shutil, "rmtree", boom)
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "duplicate")
        s.process_completed_album(_album_data(files), [])
        assert deleted == [1]
        assert recorded == ["duplicate"]
        assert (staging / "song.flac").exists()

    def test_duplicate_diverts_to_duplicates_dir_and_deletes_wanted(
            self, s, tmp_path, monkeypatch):
        # The library already has this album: nothing to review and nothing to fix,
        # so it must not land in the needs-review queue alongside real metadata
        # problems. Still dropped from wanted — re-downloading cannot help.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        s.delete_duplicates = False  # this test is about the divert path
        s.duplicates_dir = str(tmp_path / "dupes")
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "duplicate")
        album = _album_data(files)
        s.process_completed_album(album, [])
        assert recorded == ["duplicate"]
        assert deleted == [1]
        diverted = tmp_path / "dupes" / "Artist - Album (2020)"
        assert (diverted / "song.flac").exists()
        assert not (tmp_path / "review" / "Artist - Album (2020)").exists()
        assert not staging.exists()
        assert album["import_folder"] == str(diverted)

    def test_duplicate_falls_back_to_the_review_dir_when_unconfigured(
            self, s, tmp_path, monkeypatch):
        # An existing install has no duplicates_dir in its config.ini. Losing the
        # album would be far worse than filing it in the old place, so the divert
        # degrades to the pre-change behaviour.
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        s.delete_duplicates = False  # this test is about the divert path
        s.duplicates_dir = None
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "duplicate")
        album = _album_data(files)
        s.process_completed_album(album, [])
        assert recorded == ["duplicate"]
        parked = tmp_path / "review" / "Artist - Album (2020)"
        assert (parked / "song.flac").exists()
        assert album["import_folder"] == str(parked)

    def test_hard_failure_propagates_and_keeps_wanted(self, s, tmp_path, monkeypatch):
        files, staging, deleted, recorded = self._setup(s, tmp_path, monkeypatch)

        def boom(folder, **_kw):
            raise RuntimeError("beets boom")

        monkeypatch.setattr(s, "beets_import_album", boom)
        with pytest.raises(RuntimeError, match="boom"):
            s.process_completed_album(_album_data(files), [])
        # Not accounted, not removed from wanted — stays journaled for recovery,
        # with staging intact so recovery can re-run beets on it.
        assert recorded == []
        assert deleted == []
        assert (staging / "song.flac").exists()

    def test_music_tag_path_when_beets_off(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        s.use_beets = False
        called = []
        monkeypatch.setattr(s, "beets_import_album",
                            lambda folder, **_kw: called.append(folder) or "imported")
        monkeypatch.setattr(s.music_tag, "load_file", MagicMock())
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        src = tmp_path / "SrcFolder"
        src.mkdir()
        (src / "song.flac").write_text("d")
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        s.process_completed_album(_album_data(files), [])
        assert called == []  # beets never invoked when use_beets is off
        assert (tmp_path / "Artist - Album (2020)" / "song.flac").exists()


# --------------------------------------------------------------------------- #
# process_completed_album — beets recovery (recovering=True)
# --------------------------------------------------------------------------- #
class TestBeetsRecovery:
    # Every scenario in this class is "a prior beets run consumed these files",
    # which in production can only happen if _import_with_beets ran — and that
    # journals beets_import_started. The fixtures said so only in their comments;
    # since 2026-09-02 move_files_to_import_folder requires the evidence, because
    # "missing from source and staging" is equally the signature of files deleted
    # by hand or of staging that was never created (album 9961234). The no-flag
    # direction is pinned by TestBeetsConsumedPrecondition.
    @staticmethod
    def _interrupted(files, **extra):
        return _album_data(files, beets_import_started=True, **extra)

    def _setup(self, s, tmp_path, monkeypatch):
        """Enable beets with processed/review dirs under tmp_path; stub the
        wanted-delete and stats recorder. Returns (deleted, recorded)."""
        s.slskd_download_dir = str(tmp_path)
        s.use_beets = True
        s.processed_dir = str(tmp_path / "processed")
        s.needs_review_dir = str(tmp_path / "review")
        deleted, recorded = [], []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: deleted.append(aid) or True)
        monkeypatch.setattr(s, "stats_record_grab", lambda ad, outcome: recorded.append(outcome))
        return deleted, recorded

    def test_fully_consumed_album_accounts_imported(self, s, tmp_path, monkeypatch):
        # Crash window: the prior run's beets import moved every track into the
        # library, but the album was still journaled "importing". On recovery both
        # source and staging are gone — the album must be accounted imported (via
        # beets_import_album's no-audio idempotent path), NOT rolled back as
        # download_failed and re-downloaded from the wanted list.
        deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        failed = []
        s.process_completed_album(self._interrupted(files), failed, recovering=True)
        assert recorded == ["imported"]
        assert deleted == [1]
        assert failed == []
        # the recreated (empty) staging folder is cleaned up again
        assert not _staging(tmp_path).exists()

    def test_partially_consumed_album_retries_remainder(self, s, tmp_path, monkeypatch):
        # beet was killed mid-move: track 1 reached the library, track 2 is still
        # staged. Recovery must not roll back — the consumed file is skipped, beets
        # re-runs on the remainder, and a weak match parks it for review.
        deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        staging = _staging(tmp_path)
        staging.mkdir(parents=True)
        (staging / "02 track.flac").write_text("data")
        files = [
            {"file_dir": "r\\Src", "filename": "r\\Src\\01 track.flac"},
            {"file_dir": "r\\Src", "filename": "r\\Src\\02 track.flac", "size": 4},
        ]
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        s.process_completed_album(self._interrupted(files), [], recovering=True)
        assert files[0].get("beets_consumed") is True
        assert recorded == ["needs_review"]
        assert deleted == [1]
        parked = tmp_path / "review" / "Artist - Album (2020)"
        assert (parked / "02 track.flac").exists()

    def test_partial_album_is_announced_when_parked(self, s, tmp_path, monkeypatch, caplog):
        # Files a prior interrupted beets run already moved into the library are exempt
        # from the completeness check, so the album can legitimately reach beets SHORT.
        # missing_tracks is weighted 99.0, so it parks -- and a manual `beet import` on
        # the remainder hits the same wall. Say so, rather than leaving the operator
        # hunting for tracks that are already in the library.
        deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        staging = _staging(tmp_path)
        staging.mkdir(parents=True)
        (staging / "02 track.flac").write_text("data")
        files = [
            {"file_dir": "r\\Src", "filename": "r\\Src\\01 track.flac"},
            {"file_dir": "r\\Src", "filename": "r\\Src\\02 track.flac", "size": 4},
        ]
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        with caplog.at_level("WARNING", logger="soularr"):
            s.process_completed_album(self._interrupted(files), [], recovering=True)
        assert files[0].get("beets_consumed") is True
        assert any("PARTIAL" in r.getMessage() and "1 of 2" in r.getMessage()
                   for r in caplog.records), \
            "parking a partial album gave the operator no warning"

    def test_complete_parked_album_counts_only_audio(self, s, tmp_path, monkeypatch, caplog):
        # The COMPLETE announcement exists to tell the operator exactly what is in
        # the parked folder. With use_extension_whitelist on, the album also tracks
        # the .cue/.log/artwork download_filter admitted, so counting tracked files
        # would report a 3-track album as 5 tracks -- and, with no track_count on the
        # entry, invent a 5-track release to match.
        self._setup(s, tmp_path, monkeypatch)
        src = tmp_path / "Src"
        src.mkdir()
        files = []
        for name in ("01 a.flac", "02 b.flac", "03 c.flac", "album.cue", "rip.log"):
            (src / name).write_text("d")
            files.append({"file_dir": "r\\Src", "filename": "r\\Src\\" + name})
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        with caplog.at_level("INFO", logger="soularr"):
            s.process_completed_album(self._interrupted(files), [])
        complete = [r.getMessage() for r in caplog.records if "staged COMPLETE" in r.getMessage()]
        assert complete, "a parked album with nothing consumed must be announced COMPLETE"
        # Only the 3 audio files count -- not the 5 tracked files (incl .cue/.log),
        # and with no track_count on the entry the release size must not be inflated.
        assert "3 track(s) we wanted (3 audio file(s) staged)" in complete[0]
        assert "5" not in complete[0]

    def test_recovery_resumes_from_legacy_staging_folder(self, s, tmp_path, monkeypatch):
        # An import interrupted BEFORE staging moved below the download dir left its
        # files in the old location, with that path journaled in grab_list.json.
        # Recovery must honour the journaled path; staging into an empty new folder
        # would look like "a prior beets run consumed it" and drop the album from the
        # wanted list, losing it.
        deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        legacy = tmp_path / "Artist - Album (2020)"
        legacy.mkdir()
        (legacy / "02 track.flac").write_text("data")
        files = [
            {"file_dir": "r\\Src", "filename": "r\\Src\\01 track.flac"},
            {"file_dir": "r\\Src", "filename": "r\\Src\\02 track.flac", "size": 4},
        ]
        monkeypatch.setattr(s, "beets_import_album", lambda folder, **_kw: "needs_review")
        album = self._interrupted(files)
        album["import_folder"] = str(legacy)
        s.process_completed_album(album, [], recovering=True)
        # The staged track was found and carried through to review, not written off
        # as consumed by a prior beets run.
        assert files[1].get("beets_consumed") is not True
        assert (tmp_path / "review" / "Artist - Album (2020)" / "02 track.flac").exists()
        assert recorded == ["needs_review"]

    def test_fresh_import_missing_file_still_rolls_back(self, s, tmp_path, monkeypatch):
        # NOT recovering: a vanished source file on a normal run stays an anomaly —
        # rolled back and failed for re-search, even with beets enabled.
        deleted, recorded = self._setup(s, tmp_path, monkeypatch)
        files = [{"file_dir": "r\\SrcFolder", "filename": "r\\SrcFolder\\song.flac"}]
        failed = []
        s.process_completed_album(self._interrupted(files), failed)
        assert recorded == ["download_failed"]
        assert deleted == []
        assert len(failed) == 1

    def test_has_pending_imports(self, s):
        assert s.has_pending_imports({"1": {"import_state": "importing"}}) is True
        assert s.has_pending_imports({"1": {"title": "in-flight download"}}) is False
        assert s.has_pending_imports({"1": "not-a-dict"}) is False
        assert s.has_pending_imports({}) is False
        assert s.has_pending_imports(None) is False

    def test_recover_pending_imports_passes_recovering_flag(self, s, monkeypatch):
        seen = []

        def fake_process(album_data, failed_grab, recovering=False, **_):
            seen.append(recovering)

        monkeypatch.setattr(s, "process_completed_album", fake_process)
        loaded = {"7": {"import_state": "importing", "title": "T", "artist": "A"}}
        out = s.recover_pending_imports(loaded)
        assert seen == [True]
        assert out == {}


# --------------------------------------------------------------------------- #
# The "discarded" outcome
# --------------------------------------------------------------------------- #
def _discard_album(files=None):
    """A grab_list entry shaped the way _import_with_beets reads one."""
    return {
        "album_id": 8412, "title": "Album", "artist": "Artist",
        "year": "2020", "filetype": "flac", "track_count": 1,
        "files": list(files or []),
    }


class TestDiscardedAccounting:
    def _wire(self, s, monkeypatch, outcome="discarded"):
        """Stub everything around _import_with_beets and report what it did."""
        seen = {"parked": [], "recorded": [], "dropped": [], "cleared": []}
        monkeypatch.setattr(s, "beets_import_album",
                            lambda *a, **kw: outcome)
        monkeypatch.setattr(s, "park_album_for_review",
                            lambda *a: seen["parked"].append(a) or "/review/A")
        monkeypatch.setattr(s.importer, "_drop_from_wanted",
                            lambda ad, why: seen["dropped"].append(why))
        monkeypatch.setattr(s, "stats_record_grab",
                            lambda ad, outcome, **kw: seen["recorded"].append(outcome))
        monkeypatch.setattr(s, "clear_search_denylist_entry",
                            lambda aid: seen["cleared"].append(aid))
        monkeypatch.setattr(s.importer, "record_import_success", lambda: None)
        seen["released"], seen["blocked"] = [], []
        monkeypatch.setattr(s.importer.claims, "release",
                            lambda ids: seen["released"].extend(ids))
        monkeypatch.setattr(s, "block_album_user",
                            lambda bl, aid, user, threshold, failures=1:
                            seen["blocked"].append((aid, user, failures)))
        monkeypatch.setattr(s, "save_download_blocklist", lambda *a: None)
        s.enable_download_blocklist = True
        s.max_peer_download_failures = 3
        return seen

    def test_discarded_album_stays_wanted_and_is_not_parked(
            self, s, monkeypatch, tmp_path):
        """User ruling 2026-09-29: a discard rejects the copy, not the want."""
        seen = self._wire(s, monkeypatch)
        s.delete_discards = True
        s._import_with_beets(_discard_album(), str(tmp_path / "staging"), "album")
        assert seen["parked"] == []          # the whole point: never reviewed
        assert seen["recorded"] == ["discarded"]
        assert seen["dropped"] == []
        assert seen["released"] == [8412]    # another stack may take it

    def test_the_discarded_copy_s_peer_is_blocked_for_the_album(
            self, s, monkeypatch, tmp_path):
        # One peer: the same folder is discarded again every time, so it is
        # excluded at once rather than re-downloaded.
        seen = self._wire(s, monkeypatch)
        s.delete_discards = True
        files = [{"filename": "a/01.flac", "username": "peer1"},
                 {"filename": "a/cover.jpg", "username": "peer1"}]
        s._import_with_beets(_discard_album(files), str(tmp_path / "staging"), "album")
        assert seen["blocked"] == [(8412, "peer1", 3)]

    def test_several_peers_are_each_charged_one_failure(
            self, s, monkeypatch, tmp_path):
        seen = self._wire(s, monkeypatch)
        s.delete_discards = True
        files = [{"filename": "a/01.flac", "username": "peer1"},
                 {"filename": "b/02.flac", "username": "peer2"}]
        s._import_with_beets(_discard_album(files), str(tmp_path / "staging"), "album")
        assert seen["blocked"] == [(8412, "peer1", 1), (8412, "peer2", 1)]

    def test_a_blocklist_failure_does_not_escape(self, s, monkeypatch, tmp_path):
        seen = self._wire(s, monkeypatch)
        s.delete_discards = True

        def boom(*a, **kw):
            raise RuntimeError("disk full")
        monkeypatch.setattr(s, "block_album_user", boom)
        files = [{"filename": "a/01.flac", "username": "peer1"}]
        s._import_with_beets(_discard_album(files), str(tmp_path / "staging"), "album")
        assert seen["released"] == [8412]

    def test_the_search_denylist_tally_is_cleared(self, s, monkeypatch, tmp_path):
        # The download itself succeeded; only the match failed. Same clearing
        # every other terminal beets outcome does.
        seen = self._wire(s, monkeypatch)
        s.delete_discards = True
        s._import_with_beets(_discard_album(), str(tmp_path / "staging"), "album")
        assert seen["cleared"] == [8412]

    def test_the_warning_names_the_setting_for_every_class(
            self, s, monkeypatch, tmp_path, caplog):
        """The operator reads this line to undo a discard they did not want.
        A class it does not mention sends them to a setting that changes
        nothing, and the next download of the same album goes the same way."""
        self._wire(s, monkeypatch)
        s.delete_discards = True
        with caplog.at_level("WARNING"):
            s._import_with_beets(_discard_album(), str(tmp_path / "staging"), "album")
        for setting, klass in (("discard_max_distance", "distance"),
                               ("discard_track_count", "track_count"),
                               ("discard_path_check", "path_mismatch")):
            assert setting in caplog.text and klass in caplog.text

    def test_a_needs_review_album_still_parks(self, s, monkeypatch, tmp_path):
        # Guards the guard: the discard branch must not have swallowed the
        # parking path it sits next to.
        seen = self._wire(s, monkeypatch, outcome="needs_review")
        s._import_with_beets(_discard_album(), str(tmp_path / "staging"), "album")
        assert seen["parked"]
        assert seen["recorded"] == ["needs_review"]


class TestDiscardedOutcomeColumn:
    def test_discarded_has_a_runs_column(self, s):
        assert s.stats._OUTCOME_COLUMNS["discarded"] == "discarded_count"


class TestNoDiscardSentinel:
    def test_constant_matches_the_plugin(self, s):
        """The two constants are separate because the plugin may not import the
        soularr package. Nothing but this test keeps them equal."""
        import sys
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "..", "tools", "beets-plugs"))
        import discard_weak
        assert s.NO_DISCARD_SENTINEL == discard_weak.SENTINEL

    def _wire(self, s, monkeypatch, staging, outcome, seen):
        monkeypatch.setattr(
            s, "beets_import_album",
            lambda *a, **kw: seen.update(
                present=os.path.exists(
                    os.path.join(str(staging), ".no-discard"))) or outcome)
        monkeypatch.setattr(s, "park_album_for_review", lambda *a: str(staging))
        monkeypatch.setattr(s.importer, "_drop_from_wanted", lambda *a: True)
        monkeypatch.setattr(s, "stats_record_grab", lambda *a, **kw: None)
        monkeypatch.setattr(s, "clear_search_denylist_entry", lambda *a: None)
        monkeypatch.setattr(s.importer, "record_import_success", lambda: None)

    def test_written_for_a_partially_consumed_album(
            self, s, monkeypatch, tmp_path):
        staging = tmp_path / "staging"
        staging.mkdir()
        album = _discard_album(files=[
            {"filename": "01.flac", "import_path": "x", "beets_consumed": True},
            {"filename": "02.flac", "import_path": "y"},
        ])
        seen = {}
        self._wire(s, monkeypatch, staging, "needs_review", seen)
        s._import_with_beets(album, str(staging), "album")
        assert seen["present"] is True

    def test_not_written_for_a_whole_album(self, s, monkeypatch, tmp_path):
        staging = tmp_path / "staging"
        staging.mkdir()
        album = _discard_album(files=[{"filename": "01.flac", "import_path": "x"}])
        seen = {}
        self._wire(s, monkeypatch, staging, "imported", seen)
        s._import_with_beets(album, str(staging), "album")
        assert seen["present"] is False

    def test_the_sentinel_never_outlives_the_run(
            self, s, monkeypatch, tmp_path):
        """Removed in a finally, so it is gone even when the import raises."""
        staging = tmp_path / "staging"
        staging.mkdir()
        album = _discard_album(files=[
            {"filename": "01.flac", "import_path": "x", "beets_consumed": True},
        ])

        def _boom(*a, **kw):
            raise RuntimeError("beets died mid-import")
        monkeypatch.setattr(s, "beets_import_album", _boom)
        with pytest.raises(RuntimeError):
            s._import_with_beets(album, str(staging), "album")
        assert not (staging / ".no-discard").exists()

    def test_removed_after_the_run(self, s, tmp_path):
        (tmp_path / ".no-discard").write_text("x", encoding="utf-8")
        s.remove_no_discard_sentinel(str(tmp_path))
        assert not (tmp_path / ".no-discard").exists()

    def test_removal_of_an_absent_sentinel_is_quiet(self, s, tmp_path):
        s.remove_no_discard_sentinel(str(tmp_path))  # must not raise

    def test_write_reports_failure_rather_than_raising(self, s, tmp_path):
        assert s.write_no_discard_sentinel(str(tmp_path / "no-such-dir")) is False

    def test_a_vanished_staging_folder_is_not_an_error(self, s, tmp_path, caplog):
        """Recovery re-drives an album whose tracks a previous run consumed, so
        there is nothing staged to protect. The scary "this album is PARTIAL
        and would be discarded" warning must not fire for that."""
        import logging as _logging
        with caplog.at_level(_logging.WARNING):
            assert s.write_no_discard_sentinel(str(tmp_path / "gone")) is False
        assert caplog.text == ""
