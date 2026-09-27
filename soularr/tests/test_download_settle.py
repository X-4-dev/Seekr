"""
Regression tests for the "slskd said Completed before the bytes landed" race.

slskd's incomplete and downloads directories are separate mounts, so its last act
on a finished transfer is a cross-device COPY. The transfer flips to
"Completed, Succeeded" when that copy STARTS, not when it finishes. Soularr used
to stage the album in that same instant, so `shutil.move` saw either no file at
all (FileNotFoundError -> "Source file missing at import") or a partial one (the
completeness check then failed) -- 114 rollbacks in the test environment, every
one of which put a complete copy back in the download folder for the re-search to
collide with. See docs/handoff-2026-09-19-soularr-double-downloads.md §7.

The fix: an album is only done when every tracked file is on disk AT ITS FULL
SIZE, bounded by files_settle_grace so a file slskd never delivers still fails
visibly instead of wedging the album forever.
"""
import os
import threading

import pytest


def _file(tmp_path, name="song.flac", size=10, state="Completed, Succeeded"):
    """A tracked-file dict shaped like slskd_do_enqueue's, with a live status."""
    return {
        "filename": f"peer\\dir\\{name}",
        "file_dir": "peer\\dir",
        "id": "1",
        "username": "peer",
        "size": size,
        "status": {"state": state, "size": size, "bytesTransferred": size},
    }


def _write(tmp_path, name, nbytes):
    folder = tmp_path / "dir"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(b"x" * nbytes)
    return path


# --------------------------------------------------------------------------- #
# unlanded_files — the pure on-disk check
# --------------------------------------------------------------------------- #
class TestUnlandedFiles:
    @pytest.fixture(autouse=True)
    def _dl_dir(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "slskd_download_dir", str(tmp_path))

    def test_whole_file_has_landed(self, s, tmp_path):
        _write(tmp_path, "song.flac", 10)
        assert s.unlanded_files([_file(tmp_path)]) == []

    def test_absent_file_has_not_landed(self, s, tmp_path):
        # The 2-of-3 case from the race probe: slskd reports success, the
        # downloads-dir file does not exist yet at all.
        assert s.unlanded_files([_file(tmp_path)]) == ["song.flac"]

    def test_partial_file_has_not_landed(self, s, tmp_path):
        # The 1-of-3 case: 1.18 MB of a 27 MB file present at the moment of success.
        _write(tmp_path, "song.flac", 3)
        assert s.unlanded_files([_file(tmp_path)]) == ["song.flac"]

    def test_ticks_renamed_variant_counts_as_landed(self, s, tmp_path):
        # The clean name is absent but slskd's write-conflict rename is there whole;
        # the importer adopts it (find_renamed_source), so it must count as landed
        # or the album would wait out the whole grace for nothing.
        _write(tmp_path, "song_639193163838853764.flac", 10)
        assert s.unlanded_files([_file(tmp_path)]) == []

    def test_whole_ticks_variant_beside_a_wrong_sized_clean_file_has_landed(self, s, tmp_path):
        # Mirror the importer exactly. It stages the one right-sized rename when the
        # CLEAN name holds the wrong size (importer._sized_source: a leftover under
        # the clean name, the real download renamed), so that album has landed.
        _write(tmp_path, "song.flac", 3)
        _write(tmp_path, "song_639193163838853764.flac", 10)
        assert s.unlanded_files([_file(tmp_path)]) == []

    def test_partial_clean_file_with_no_whole_variant_has_not_landed(self, s, tmp_path):
        # ...and with no right-sized rename the importer takes the clean file as it is.
        _write(tmp_path, "song.flac", 3)
        _write(tmp_path, "song_639193163838853764.flac", 7)
        assert s.unlanded_files([_file(tmp_path)]) == ["song.flac"]

    def test_unknown_expected_size_falls_back_to_existence(self, s, tmp_path):
        # Nothing to compare against — don't invent a reason to wedge the album.
        f = _file(tmp_path)
        f["size"] = None
        f["status"].pop("size")
        assert s.unlanded_files([f]) == ["song.flac"]
        _write(tmp_path, "song.flac", 1)
        assert s.unlanded_files([f]) == []

    def test_status_size_preferred_over_journaled_size(self, s, tmp_path):
        # The journal's size is what the enqueue recorded; the live transfer record
        # is slskd's own final word (and is what an adopted re-enqueued copy carries).
        _write(tmp_path, "song.flac", 10)
        f = _file(tmp_path, size=10)
        f["size"] = 999
        assert s.unlanded_files([f]) == []

    def test_reports_every_pending_file(self, s, tmp_path):
        a, b = _file(tmp_path, "a.flac"), _file(tmp_path, "b.flac")
        _write(tmp_path, "a.flac", 10)
        assert s.unlanded_files([a, b]) == ["b.flac"]

    def test_missing_folder_is_not_landed(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "slskd_download_dir", str(tmp_path / "nope"))
        assert s.unlanded_files([_file(tmp_path)]) == ["song.flac"]


# --------------------------------------------------------------------------- #
# _album_bytes_landed — the bounded wait
# --------------------------------------------------------------------------- #
class TestAlbumBytesLanded:
    @pytest.fixture(autouse=True)
    def _dl_dir(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "slskd_download_dir", str(tmp_path))
        monkeypatch.setattr(s, "files_settle_grace", 120)

    def _entry(self, tmp_path):
        return {"title": "T", "artist": "A", "files": [_file(tmp_path)]}

    def test_landed_album_passes_immediately(self, s, tmp_path):
        _write(tmp_path, "song.flac", 10)
        entry = self._entry(tmp_path)
        assert s._album_bytes_landed(1, entry) is True
        assert "all_succeeded_at" not in entry

    def test_unlanded_album_waits_and_records_when(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s.time, "time", lambda: 1000.0)
        entry = self._entry(tmp_path)
        assert s._album_bytes_landed(1, entry) is False
        assert entry["all_succeeded_at"] == 1000.0

    def test_still_waiting_inside_the_grace(self, s, tmp_path, monkeypatch):
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        entry = self._entry(tmp_path)
        assert s._album_bytes_landed(1, entry) is False
        clock["t"] = 1119.0
        assert s._album_bytes_landed(1, entry) is False
        assert entry["all_succeeded_at"] == 1000.0   # not re-stamped

    def test_proceeds_once_the_bytes_land(self, s, tmp_path, monkeypatch):
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        entry = self._entry(tmp_path)
        assert s._album_bytes_landed(1, entry) is False
        clock["t"] = 1002.0
        _write(tmp_path, "song.flac", 10)
        assert s._album_bytes_landed(1, entry) is True
        # Cleared, so a later album in the same entry never inherits a stale clock.
        assert "all_succeeded_at" not in entry

    def test_gives_up_after_the_grace(self, s, tmp_path, monkeypatch):
        # Bounded: a file slskd never delivers must still reach the existing,
        # visible failure path rather than holding a window slot forever.
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        entry = self._entry(tmp_path)
        assert s._album_bytes_landed(1, entry) is False
        clock["t"] = 1121.0
        assert s._album_bytes_landed(1, entry) is True
        assert "all_succeeded_at" not in entry

    def test_a_stranded_file_is_named_and_marked_for_requeue(
            self, s, tmp_path, monkeypatch, caplog):
        # The Terri Walker case: slskd reported the transfer succeeded and left
        # the bytes in its incomplete dir. Without the log line the operator sees
        # only "Source file missing at import" and has no idea the file exists.
        # And the album is NOT handed to the importer short: the file is marked
        # for the per-file retry ladder (TestStrandedFileIsRequeued).
        stranded = tmp_path / "incomplete" / "jrcjrc90" / "dir" / "song.flac"
        stranded.parent.mkdir(parents=True)
        stranded.write_bytes(b"x" * 3)
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        entry = self._entry(tmp_path)
        s._album_bytes_landed(1, entry)
        clock["t"] = 1121.0
        with caplog.at_level("WARNING"):
            assert s._album_bytes_landed(1, entry) is False
        assert "incomplete dir" in caplog.text
        assert str(stranded) in caplog.text
        assert entry["files"][0]["stranded"] is True

    def test_a_landed_disc_twin_is_not_marked_stranded(
            self, s, tmp_path, monkeypatch):
        # Multi-disc: CD1 and CD2 both carry "01.flac". CD2's landed; CD1's is
        # stuck in the incomplete dir. Only CD1's may be re-downloaded -- the
        # ladder clears the file's path first, which would delete CD2's good copy.
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        cd1 = dict(_file(tmp_path, name="01.flac"),
                   filename="peer\\CD1\\01.flac", file_dir="peer\\CD1")
        cd2 = dict(_file(tmp_path, name="01.flac"),
                   filename="peer\\CD2\\01.flac", file_dir="peer\\CD2")
        (tmp_path / "CD2").mkdir()
        (tmp_path / "CD2" / "01.flac").write_bytes(b"x" * 10)
        left = tmp_path / "incomplete" / "peer" / "CD1" / "01.flac"
        left.parent.mkdir(parents=True)
        left.write_bytes(b"x" * 10)
        entry = {"title": "T", "artist": "A", "files": [cd1, cd2]}
        s._album_bytes_landed(1, entry)
        clock["t"] = 1121.0
        assert s._album_bytes_landed(1, entry) is False
        assert cd1.get("stranded") is True
        assert "stranded" not in cd2

    def test_giving_up_without_the_incomplete_dir_still_warns(
            self, s, tmp_path, monkeypatch, caplog):
        # incomplete_dir is unset on a stack that was never given the mount.
        monkeypatch.setattr(s, "slskd_incomplete_dir", None)
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        entry = self._entry(tmp_path)
        s._album_bytes_landed(1, entry)
        clock["t"] = 1121.0
        with caplog.at_level("WARNING"):
            assert s._album_bytes_landed(1, entry) is True
        assert "song.flac" in caplog.text
        assert "incomplete dir" not in caplog.text


# --------------------------------------------------------------------------- #
# _poll_cycle — the gate in place
# --------------------------------------------------------------------------- #
class TestPollCycleWaitsForBytes:
    @pytest.fixture(autouse=True)
    def _env(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "slskd_download_dir", str(tmp_path))
        monkeypatch.setattr(s, "files_settle_grace", 120)
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "slskd_download_status", lambda files, index=None: True)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)

    def _grab(self, tmp_path):
        return {1: {"title": "T", "artist": "A", "files": [_file(tmp_path)]}}

    def test_no_import_while_bytes_are_missing(self, s, tmp_path, monkeypatch):
        launched = []
        monkeypatch.setattr(s, "_launch_import", lambda *a, **k: launched.append(a))
        grab = self._grab(tmp_path)
        any_downloading, _, state_by_id = s._poll_cycle(grab, [], s.ImportThreads(), threading.Lock())
        assert launched == []                 # the rollback never gets its chance
        assert 1 in grab                      # album still tracked
        assert any_downloading is True        # and the driver stays awake for it
        assert state_by_id[1] == "downloading"

    def test_imports_once_the_bytes_land(self, s, tmp_path, monkeypatch):
        launched = []
        monkeypatch.setattr(s, "_launch_import", lambda *a, **k: launched.append(a))
        grab = self._grab(tmp_path)
        s._poll_cycle(grab, [], s.ImportThreads(), threading.Lock())
        assert launched == []
        _write(tmp_path, "song.flac", 10)
        s._poll_cycle(grab, [], s.ImportThreads(), threading.Lock())
        assert len(launched) == 1
        assert grab[1]["import_state"] == "importing"

    def test_wait_clock_resets_if_the_album_goes_back_to_downloading(
            self, s, tmp_path, monkeypatch):
        # An adopted re-enqueued copy can flip a succeeded file back to InProgress.
        # The settle clock must not keep running across that, or the album would
        # burn its grace while it is legitimately still transferring.
        clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])
        monkeypatch.setattr(s, "_launch_import", lambda *a, **k: None)
        grab = self._grab(tmp_path)
        s._poll_cycle(grab, [], s.ImportThreads(), threading.Lock())
        assert grab[1]["all_succeeded_at"] == 1000.0
        grab[1]["files"][0]["status"]["state"] = "InProgress"
        clock["t"] = 1005.0
        s._poll_cycle(grab, [], s.ImportThreads(), threading.Lock())
        assert "all_succeeded_at" not in grab[1]


# --------------------------------------------------------------------------- #
# A file slskd stranded in its incomplete dir is re-downloaded ON ITS OWN
# --------------------------------------------------------------------------- #
class TestStrandedFileIsRequeued:
    """slskd reported every transfer succeeded but never moved one file out of
    its incomplete dir. Importing anyway rolled the album back ("Source file
    missing at import"), the re-search picked the same peer -- nothing below the
    blocklist threshold steers it -- and the WHOLE album downloaded a second time
    into the folder the first copy still occupied, landing as ticks-suffixed
    duplicates. Downloader1, 2026-09-25: Hemp Gru - Lojalnosc (jrcjrc90) and
    Andre Nickatina - Midnight Machine Gun Rhymes and Alibis (delprimero). In
    both the retry delivered the one missing file cleanly -- the residue folders
    held exactly N-1 suffixed files -- so that file is all that needed fetching.

    The stranded file now goes through the same per-file retry ladder as an
    Errored one: cancel its transfer, clear its path, re-enqueue it alone, bounded
    by max_file_retries."""

    GRACE = 120
    BACKOFF = 10

    @pytest.fixture(autouse=True)
    def _env(self, s, tmp_path, monkeypatch, mock_slskd):
        monkeypatch.setattr(s, "slskd_download_dir", str(tmp_path))
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "incomplete"))
        monkeypatch.setattr(s, "files_settle_grace", self.GRACE)
        monkeypatch.setattr(s, "file_retry_base_delay", self.BACKOFF)
        monkeypatch.setattr(s, "max_file_retries", 3)
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "slskd_download_status", lambda files, index=None: True)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        self.clock = {"t": 1000.0}
        monkeypatch.setattr(s.time, "time", lambda: self.clock["t"])
        self.launched = []
        monkeypatch.setattr(s, "_launch_import", lambda *a, **k: self.launched.append(a))
        self.enqueued = []

        def enqueue(username, files, file_dir, keep_filenames=None, **k):
            self.enqueued.append([f["filename"] for f in files])
            return [{"filename": files[0]["filename"], "id": f"re-{len(self.enqueued)}"}]
        monkeypatch.setattr(s, "slskd_do_enqueue", enqueue)
        self.slskd = mock_slskd

    def _album(self, tmp_path, names=("a.flac", "b.flac"), stranded="b.flac"):
        files = []
        for i, name in enumerate(names):
            f = _file(tmp_path, name=name)
            f["id"] = str(i)
            files.append(f)
            if name != stranded:
                _write(tmp_path, name, 10)
        left = tmp_path / "incomplete" / "peer" / "dir" / stranded
        left.parent.mkdir(parents=True)
        left.write_bytes(b"x" * 10)
        return {1: {"title": "T", "artist": "A", "files": files}}

    def _poll(self, s, grab, failed=None):
        s._poll_cycle(grab, failed if failed is not None else [],
                      s.ImportThreads(), threading.Lock())

    def _strand(self, s, grab, failed=None):
        """Poll through the settle grace until the wait gives up on the file."""
        self._poll(s, grab, failed)                  # stamps the settle clock
        self.clock["t"] += self.GRACE + 1
        self._poll(s, grab, failed)                  # grace over: stranded

    def _requeue(self, s, grab, failed=None):
        """The ladder's own two steps, exactly as for an Errored file: the first
        poll schedules the back-off, the first poll after it re-enqueues."""
        self._poll(s, grab, failed)
        self.clock["t"] += self.BACKOFF + 1
        self._poll(s, grab, failed)

    def test_the_stranded_file_alone_is_re_enqueued(self, s, tmp_path):
        grab = self._album(tmp_path)
        self._strand(s, grab)
        assert self.launched == [], "a short album must not reach the importer"
        assert 1 in grab
        self._requeue(s, grab)
        assert self.enqueued == [["peer\\dir\\b.flac"]]
        # The old transfer is dropped, as for any requeue.
        self.slskd.transfers.cancel_download.assert_called_with(
            username="peer", id="1", remove=True)
        # The file that DID land is left exactly where it is.
        assert (tmp_path / "dir" / "a.flac").exists()
        assert self.launched == []

    def test_the_peer_is_not_charged(self, s, tmp_path, monkeypatch):
        """The peer delivered; slskd failed to move the bytes."""
        charged = []
        monkeypatch.setattr(s, "block_album_user",
                            lambda *a, **k: charged.append(a))
        grab = self._album(tmp_path)
        self._strand(s, grab)
        self._requeue(s, grab)
        assert charged == []

    def test_the_album_imports_once_the_requeued_file_lands(self, s, tmp_path):
        grab = self._album(tmp_path)
        self._strand(s, grab)
        self._requeue(s, grab)
        assert grab[1]["files"][1]["id"] == "re-1"
        _write(tmp_path, "b.flac", 10)
        self._poll(s, grab)
        assert len(self.launched) == 1

    def test_a_single_track_release_is_requeued_too(self, s, tmp_path):
        """The ladder fails an album outright when EVERY file is a problem --
        right for a peer that vanished, wrong here: a stranded file says nothing
        about the peer, and singles are one file."""
        grab = self._album(tmp_path, names=("b.flac",))
        failed = []
        self._strand(s, grab, failed)
        self._requeue(s, grab, failed)
        assert self.enqueued == [["peer\\dir\\b.flac"]]
        assert failed == [] and 1 in grab

    def test_retries_are_bounded(self, s, tmp_path, monkeypatch):
        """A file slskd strands every time must still end in the visible failure,
        not hold a window slot for ever."""
        monkeypatch.setattr(s, "max_file_retries", 1)
        grab = self._album(tmp_path)
        failed = []
        self._strand(s, grab, failed)
        self._requeue(s, grab, failed)               # requeued: attempt 1 of 1
        assert self.enqueued == [["peer\\dir\\b.flac"]]
        self._strand(s, grab, failed)                # stranded again
        self._poll(s, grab, failed)                  # the ladder: out of retries
        assert self.enqueued == [["peer\\dir\\b.flac"]], "no second requeue"
        assert 1 not in grab
        assert [f["id"] for f in failed] == [1]


# --------------------------------------------------------------------------- #
# find_in_incomplete — say WHERE a file slskd never delivered actually is
# --------------------------------------------------------------------------- #
class TestFindInIncomplete:
    """
    nl3, 2026-09-19: the import said "Source file missing at import" for
    `0106 - The Truth.flac`, and two hours later the reaper removed that exact
    file from `slskd_incomplete/jrcjrc90/Musica/Terri Walker/Terri Walker -
    Album - 2006 - I Am/` at 33.1 MB. slskd had reported the transfer succeeded
    and then never moved the bytes across. Naming that on the spot is the
    difference between a diagnosis and a mystery.
    """
    def _incomplete(self, s, tmp_path, monkeypatch, *parts):
        """Create <incomplete>/<parts...> and point Soularr at the root."""
        root = tmp_path / "incomplete"
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(root))
        path = root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 7)
        return root, path

    def test_unset_incomplete_dir_finds_nothing(self, s, tmp_path, monkeypatch):
        # Not mounted is the shipped default; the check must degrade silently.
        monkeypatch.setattr(s, "slskd_incomplete_dir", None)
        assert s.find_in_incomplete([_file(tmp_path)]) == {}

    def test_configured_but_absent_dir_finds_nothing(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path / "nope"))
        assert s.find_in_incomplete([_file(tmp_path)]) == {}

    def test_finds_the_file_nested_under_peer_and_path(self, s, tmp_path, monkeypatch):
        # The real shape: <incomplete>/<peer>/<remote path...>/<folder leaf>/<name>
        _root, path = self._incomplete(
            s, tmp_path, monkeypatch, "jrcjrc90", "Musica", "dir", "song.flac")
        found = s.find_in_incomplete([_file(tmp_path)])
        assert set(found) == {"song.flac"}
        assert found["song.flac"] == (str(path), 7)

    def test_matches_the_folder_leaf_not_the_peer_name(self, s, tmp_path, monkeypatch):
        # reap_incomplete_files matches "on the folder alone, never the peer,
        # because the peer dir on disk need not spell the username the API
        # reports". Mirror that: the peer dir here is nothing like "peer".
        self._incomplete(s, tmp_path, monkeypatch,
                         "some-other-spelling", "dir", "song.flac")
        assert set(s.find_in_incomplete([_file(tmp_path)])) == {"song.flac"}

    def test_same_basename_in_a_different_folder_is_not_claimed(self, s, tmp_path, monkeypatch):
        # Only the album's own remote folder leaf counts, or a co-located
        # album's identically-named track would be reported as ours.
        self._incomplete(s, tmp_path, monkeypatch, "peer", "OtherAlbum", "song.flac")
        assert s.find_in_incomplete([_file(tmp_path)]) == {}

    def test_absent_file_is_not_reported(self, s, tmp_path, monkeypatch):
        self._incomplete(s, tmp_path, monkeypatch, "peer", "dir", "other.flac")
        assert s.find_in_incomplete([_file(tmp_path)]) == {}

    def test_only_the_files_asked_about(self, s, tmp_path, monkeypatch):
        self._incomplete(s, tmp_path, monkeypatch, "peer", "dir", "a.flac")
        self._incomplete(s, tmp_path, monkeypatch, "peer", "dir", "b.flac")
        assert set(s.find_in_incomplete([_file(tmp_path, "a.flac")])) == {"a.flac"}

    def test_never_raises(self, s, tmp_path, monkeypatch):
        # Diagnostics must never be able to break the import path.
        monkeypatch.setattr(s, "slskd_incomplete_dir", str(tmp_path))
        monkeypatch.setattr(s.os, "walk", lambda *a, **k: 1 / 0)
        assert s.find_in_incomplete([_file(tmp_path)]) == {}


# --------------------------------------------------------------------------- #
# The wait clock across a restart
# --------------------------------------------------------------------------- #
class TestSettleClockOnResume:
    def test_reconcile_clears_a_persisted_wait_clock(self, s, tmp_path, monkeypatch, mock_slskd):
        # all_succeeded_at is wall-clock and is persisted with the grab entry. A
        # resumed album carrying a stamp from before the restart is already past
        # files_settle_grace for any downtime longer than it, so it would skip the
        # wait and import straight back into the race -- on exactly the albums a
        # restart makes riskiest. Resume must hand out a fresh grace.
        f = _file(tmp_path)
        mock_slskd.transfers.get_all_downloads.return_value = []
        loaded = {1: {"title": "T", "artist": "A", "files": [f],
                      "all_succeeded_at": 1000.0}}
        reconciled = s.reconcile_in_flight(loaded)
        assert 1 in reconciled, "a succeeded-but-cleaned-up album must survive resume"
        assert "all_succeeded_at" not in reconciled[1]

    def test_importing_albums_are_untouched_by_the_clear(self, s, tmp_path, mock_slskd):
        # An interrupted import already passed the gate and is re-driven, not
        # re-polled; reconcile keeps it whole without walking its files.
        entry = {"title": "T", "artist": "A", "files": [_file(tmp_path)],
                 "import_state": "importing"}
        mock_slskd.transfers.get_all_downloads.return_value = []
        reconciled = s.reconcile_in_flight({1: entry})
        assert reconciled[1]["import_state"] == "importing"


# --------------------------------------------------------------------------- #
# Rollback containment (§7.1 B): steer the re-search off the rolled-back folder
# --------------------------------------------------------------------------- #
class TestRollbackBlocksPeers:
    """
    A rollback puts the downloaded files back and fails the album for re-search.
    The failed entry records no peer, so the re-search could return to the same one
    and download the whole album again into the folder still holding copy A -- every
    file of copy B then lands as "<stem>_<ticks><ext>". Charging the supplying peers
    one download failure for this album steers the retry elsewhere.
    """
    @pytest.fixture(autouse=True)
    def _blocklist_on(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "enable_download_blocklist", True)
        monkeypatch.setattr(s, "max_peer_download_failures", 3)

    def _album(self, s, tmp_path, peers=("peer",), present=()):
        """Tracked files from `peers`; only those named in `present` exist on disk."""
        s.slskd_download_dir = str(tmp_path)
        src = tmp_path / "SrcFolder"
        src.mkdir(exist_ok=True)
        files = []
        for i, peer in enumerate(peers):
            name = f"t{i}.flac"
            if name in present:
                (src / name).write_text("d")
            files.append({
                "file_dir": "remote\\SrcFolder",
                "filename": f"remote\\SrcFolder\\{name}",
                "username": peer,
            })
        import_folder = tmp_path / "import"
        import_folder.mkdir(exist_ok=True)
        return {"album_id": 1, "title": "Album", "artist": "Artist",
                "year": "2020", "filetype": "flac", "files": files}, import_folder

    def test_source_missing_rollback_charges_the_peer(self, s, tmp_path):
        album_data, import_folder = self._album(s, tmp_path)
        _rm, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False
        assert s.download_blocklist["1|peer"]["failures"] == 1

    def test_every_supplying_peer_is_charged(self, s, tmp_path):
        # Multi-disc: the album came from two peers and we can't say which folder
        # the retry would collide with, so both are steered away from.
        album_data, import_folder = self._album(
            s, tmp_path, peers=("peerA", "peerB"), present=("t0.flac",))
        _rm, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False
        assert s.download_blocklist["1|peerA"]["failures"] == 1
        assert s.download_blocklist["1|peerB"]["failures"] == 1

    def test_one_failure_not_the_whole_threshold(self, s, tmp_path):
        # A rollback is usually OUR fault (the settle race), not the peer's, so it
        # must not exclude a peer that can actually serve the album. Contrast
        # _coverage_ok, which charges the full threshold for a deterministic fact.
        album_data, import_folder = self._album(s, tmp_path)
        s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert s.download_blocklist["1|peer"]["failures"] < s.max_peer_download_failures

    def test_disabled_blocklist_is_a_no_op(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "enable_download_blocklist", False)
        album_data, import_folder = self._album(s, tmp_path)
        _rm, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False                    # still rolled back and failed
        assert s.download_blocklist == {}

    def test_coverage_exit_is_not_double_charged(self, s, tmp_path):
        # _coverage_ok already charges the peers itself, at the full threshold for a
        # single supplier. The rollback must not add a second failure on top.
        album_data, import_folder = self._album(
            s, tmp_path, present=("t0.flac",))
        album_data["track_count"] = 5
        _rm, ok = s.move_files_to_import_folder(album_data, str(import_folder), [])
        assert ok is False
        assert s.download_blocklist["1|peer"]["failures"] == s.max_peer_download_failures

    def test_blocklist_failure_does_not_break_the_rollback(self, s, tmp_path, monkeypatch):
        # Containment is best-effort: the album must still be failed for re-search
        # even if recording the block blows up.
        monkeypatch.setattr(s, "block_album_user", lambda *a, **k: 1 / 0)
        album_data, import_folder = self._album(s, tmp_path)
        failed_grab = []
        _rm, ok = s.move_files_to_import_folder(
            album_data, str(import_folder), failed_grab)
        assert ok is False
        assert failed_grab == [{"id": 1, "title": "Album", "artistName": "Artist"}]
