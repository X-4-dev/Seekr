"""
Tests for soularr/reaper.py — the periodic sweep that reclaims the storage the
import pipeline leaves behind: already-in-the-library copies, quarantined
surplus files, and album folders sitting untracked in the slskd download dir.

This is the only code in Soularr that deletes audio without an operator asking,
so most of what is asserted here is what it REFUSES to do.
"""
import os
import time
import logging

import pytest


DAY = 86400


def _aged(path, age):
    """Backdate `path` (and everything under it) by `age` seconds."""
    when = time.time() - age
    for root, dirs, files in os.walk(path):
        for name in files:
            os.utime(os.path.join(root, name), (when, when))
        for name in dirs:
            os.utime(os.path.join(root, name), (when, when))
    if os.path.isdir(path) or os.path.isfile(path):
        os.utime(path, (when, when))


def _album(parent, name, age=2 * DAY, size=10):
    folder = parent / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "01.flac").write_text("x" * size)
    _aged(str(folder), age)
    return folder


# --------------------------------------------------------------------------- #
# _newest_mtime — the age every deletion decision rests on
# --------------------------------------------------------------------------- #
class TestNewestMtime:
    def test_reports_the_newest_file_in_the_tree(self, s, tmp_path):
        # A multi-disc album still downloading into CD2: everything visible from
        # the top level is old, and only a file one directory down is recent. A
        # top-level-only reading calls this ancient and deletes a live download.
        album = _album(tmp_path, "Artist - Album", age=10 * DAY)
        disc = album / "CD2"
        disc.mkdir()
        (disc / "01.flac").write_text("audio")
        _aged(str(album), 10 * DAY)
        os.utime(str(disc / "01.flac"), None)
        assert s.reaper._newest_mtime(str(album)) > time.time() - 60

    def test_a_plain_file_reports_its_own_mtime(self, s, tmp_path):
        # dupe_quarantine_dir holds loose files, not album folders.
        stray = tmp_path / "surplus.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        assert s.reaper._newest_mtime(str(stray)) == pytest.approx(
            time.time() - 2 * DAY, abs=5)

    def test_an_unstattable_path_reports_none_not_zero(self, s, tmp_path):
        # None, never 0. Zero is "the epoch", i.e. older than every cutoff, so
        # returning it would delete the entry we know least about.
        assert s.reaper._newest_mtime(str(tmp_path / "gone")) is None

    def test_an_unreadable_subdirectory_reports_none(
            self, s, tmp_path, monkeypatch):
        album = _album(tmp_path, "Artist - Album")

        def denied(path, **kw):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.reaper.os, "scandir", denied)
        assert s.reaper._newest_mtime(str(album)) is None

    def test_a_file_that_vanishes_mid_walk_does_not_lose_the_age(
            self, s, tmp_path, monkeypatch):
        # A racing delete tells us nothing about the entry's age; treating it as
        # unknowable would keep crud on disk for ever.
        album = _album(tmp_path, "Artist - Album", age=2 * DAY)
        real_getmtime = s.reaper.os.path.getmtime

        def sometimes_gone(path):
            if path.endswith("01.flac"):
                raise FileNotFoundError(2, "No such file", path)
            return real_getmtime(path)

        monkeypatch.setattr(s.reaper.os.path, "getmtime", sometimes_gone)
        assert s.reaper._newest_mtime(str(album)) == pytest.approx(
            time.time() - 2 * DAY, abs=5)


# --------------------------------------------------------------------------- #
# reap_directory_contents — duplicates_dir and dupe_quarantine_dir
# --------------------------------------------------------------------------- #
class TestReapDirectoryContents:
    def test_removes_an_entry_older_than_the_cutoff(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        album = _album(tmp_path / "dupes", "Artist - Album", age=2 * DAY)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert not album.exists()
        assert report["removed"] == 1
        assert report["errors"] == 0

    def test_dotfiles_survive_and_are_not_counted(self, s, tmp_path):
        """F-17 (config drive 2026-09-28): the reaper deleted the repo's
        .gitkeep placeholders and reported each as "1 duplicate album"."""
        s.duplicates_dir = str(tmp_path / "dupes")
        os.makedirs(s.duplicates_dir)
        keep = tmp_path / "dupes" / ".gitkeep"
        keep.write_text("")
        marker = tmp_path / "dupes" / ".stfolder"
        marker.mkdir()
        _aged(str(keep), 30 * DAY)
        _aged(str(marker), 30 * DAY)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert keep.exists() and marker.exists()
        assert report == {"removed": 0, "bytes": 0, "errors": 0}

    def test_keeps_an_entry_newer_than_the_cutoff(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        album = _album(tmp_path / "dupes", "Artist - Album", age=0)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert album.exists()
        assert report["removed"] == 0

    def test_the_root_itself_survives_an_empty_sweep(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        os.makedirs(s.duplicates_dir)
        s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert os.path.isdir(s.duplicates_dir)

    def test_the_root_survives_a_sweep_that_removes_everything_in_it(
            self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "A - One")
        _album(tmp_path / "dupes", "B - Two")
        s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert os.path.isdir(s.duplicates_dir)
        assert os.listdir(s.duplicates_dir) == []

    def test_removes_loose_files_too(self, s, tmp_path):
        # dupe_quarantine_dir holds surplus FILES, not album folders.
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        os.makedirs(s.dupe_quarantine_dir)
        stray = tmp_path / "quarantine" / "track_638000000000000000.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        report = s.reaper.reap_directory_contents(
            s.dupe_quarantine_dir, time.time() - DAY, "quarantine")
        assert not stray.exists()
        assert report["removed"] == 1

    def test_reports_the_bytes_reclaimed(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "Artist - Album", size=1234)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert report["bytes"] == 1234

    def test_an_unset_root_is_a_clean_noop(self, s):
        report = s.reaper.reap_directory_contents(None, time.time(), "duplicates")
        assert report == {"removed": 0, "bytes": 0, "errors": 0}

    def test_a_missing_root_is_a_clean_noop(self, s, tmp_path):
        # An install that never configured the directory, or one that has not
        # filed anything yet. Absent is a real empty answer, not a failure.
        report = s.reaper.reap_directory_contents(
            str(tmp_path / "never-created"), time.time(), "duplicates")
        assert report == {"removed": 0, "bytes": 0, "errors": 0}

    def test_an_unreadable_root_is_an_error_not_an_empty_answer(
            self, s, tmp_path, monkeypatch):
        # The distinction the rest of this codebase turns on: FileNotFoundError
        # means "nothing here", every other OSError means "we could not look".
        # Reporting the latter as a clean zero hides a directory filling forever.
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "Artist - Album")

        def denied(path):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.os, "listdir", denied)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert report["errors"] == 1
        assert report["removed"] == 0

    def test_one_failing_entry_does_not_stop_the_rest(self, s, tmp_path):
        s.duplicates_dir = str(tmp_path / "dupes")
        _album(tmp_path / "dupes", "A - One")
        bad = _album(tmp_path / "dupes", "B - Two")
        _album(tmp_path / "dupes", "C - Three")
        real_rmtree = s.shutil.rmtree

        def rmtree(path, **kw):
            if os.path.normpath(path) == os.path.normpath(str(bad)):
                raise PermissionError(13, "Permission denied", path)
            return real_rmtree(path, **kw)

        s.shutil.rmtree = rmtree
        try:
            report = s.reaper.reap_directory_contents(
                s.duplicates_dir, time.time() - DAY, "duplicates")
        finally:
            s.shutil.rmtree = real_rmtree
        assert report["removed"] == 2
        assert report["errors"] == 1
        assert bad.exists()

    def test_an_entry_whose_age_cannot_be_read_is_kept(
            self, s, tmp_path, monkeypatch):
        # An unreadable mtime must never be treated as "ancient". Encoding
        # unknown as a plausible value is how every real defect in this codebase
        # has started, and here the plausible value deletes an album.
        s.duplicates_dir = str(tmp_path / "dupes")
        album = _album(tmp_path / "dupes", "Artist - Album")
        monkeypatch.setattr(s.reaper, "_newest_mtime", lambda p: None)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert album.exists()
        assert report["removed"] == 0
        assert report["errors"] == 1

    def test_a_protected_entry_is_refused(self, s, tmp_path):
        # needs_review_dir configured INSIDE duplicates_dir is a misconfiguration,
        # but the guard is what stops it costing the review queue.
        s.duplicates_dir = str(tmp_path / "dupes")
        s.needs_review_dir = str(tmp_path / "dupes" / "review")
        os.makedirs(s.needs_review_dir)
        _aged(s.needs_review_dir, 2 * DAY)
        report = s.reaper.reap_directory_contents(
            s.duplicates_dir, time.time() - DAY, "duplicates")
        assert os.path.isdir(s.needs_review_dir)
        assert report["removed"] == 0

# --------------------------------------------------------------------------- #
# reap_empty_dirs — the slskd incomplete dir
#
# slskd writes a partial transfer to <incomplete>/<peer>/<remote folder>/ and
# moves the finished file out to the download dir, but never removes the two
# directories it made. They accumulate for ever. Nothing of value can be in a
# directory holding no files, so this sweep deletes exactly those — and, because
# the only thing it may ever remove is an empty shell, it removes them with
# os.rmdir rather than shutil.rmtree so the OS itself refuses a directory that
# turns out to hold something after all.
# --------------------------------------------------------------------------- #
class TestReapEmptyDirs:
    def test_removes_an_empty_directory_older_than_the_cutoff(self, s, tmp_path):
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        stale = tmp_path / "incomplete" / "peer"
        stale.mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert not stale.exists()
        assert report == {"removed": 1, "errors": 0}

    def test_a_directory_holding_a_file_is_kept(self, s, tmp_path):
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        live = tmp_path / "incomplete" / "peer"
        live.mkdir(parents=True)
        (live / "01.flac.incomplete").write_text("partial")
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert live.exists()
        # Clean, not merely kept: a transfer in progress is the ordinary state of
        # this directory, and a pass that bills the operator an error for one
        # would report a permanent fault on a perfectly healthy tree.
        assert report == {"removed": 0, "errors": 0}

    def test_a_directory_whose_only_file_is_nested_is_kept(self, s, tmp_path):
        # The layout slskd actually writes: <peer>/<remote folder>/<part file>.
        # A top-level-only emptiness reading calls <peer> empty and takes the
        # transfer with it.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        album = tmp_path / "incomplete" / "peer" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "01.flac.incomplete").write_text("partial")
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert (album / "01.flac.incomplete").exists()
        assert (tmp_path / "incomplete" / "peer").exists()
        assert report["removed"] == 0

    def test_nested_empty_directories_collapse_in_one_pass(self, s, tmp_path):
        # <peer> is only empty once <album> has gone, so a top-down walk visits
        # it while it still has a child and leaves it behind — one level freed
        # per pass, and the peer dirs, which are what actually accumulate, never.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        album = tmp_path / "incomplete" / "peer" / "Artist - Album"
        album.mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert not (tmp_path / "incomplete" / "peer").exists()
        assert report["removed"] == 2

    def test_a_parent_emptied_by_this_pass_is_judged_on_its_age_before_it(
            self, s, tmp_path):
        # Removing a child updates the parent's own mtime to NOW. Reading the
        # parent's age after that makes it newer than any cutoff, so it survives
        # its own pass and every level above it waits another whole retention
        # window. The age has to be the one it had when the pass found it.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        peer = tmp_path / "incomplete" / "peer"
        (peer / "Artist - Album").mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        s.reaper.reap_empty_dirs(s.slskd_incomplete_dir, time.time() - DAY)
        assert not peer.exists()

    def test_an_empty_directory_newer_than_the_cutoff_is_kept(self, s, tmp_path):
        # slskd creates the folder before the first byte lands, so a transfer
        # that has just started is indistinguishable from a leftover shell.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        fresh = tmp_path / "incomplete" / "peer"
        fresh.mkdir(parents=True)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert fresh.exists()
        assert report["removed"] == 0

    def test_a_loose_file_in_the_root_is_never_touched(self, s, tmp_path):
        # This sweep deletes empty shells. A file is somebody's bytes, whatever
        # its age, and reclaiming those is a different decision.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        os.makedirs(s.slskd_incomplete_dir)
        stray = tmp_path / "incomplete" / "abandoned.flac.incomplete"
        stray.write_text("partial")
        _aged(str(tmp_path / "incomplete"), 30 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert stray.exists()
        assert report == {"removed": 0, "errors": 0}

    def test_the_root_survives_a_sweep_that_empties_it(self, s, tmp_path):
        # slskd keeps writing into it; removing it is an outage, not a clean-up.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        (tmp_path / "incomplete" / "peer").mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        s.reaper.reap_empty_dirs(s.slskd_incomplete_dir, time.time() - DAY)
        assert os.path.isdir(s.slskd_incomplete_dir)
        assert os.listdir(s.slskd_incomplete_dir) == []

    def test_an_unset_root_is_a_clean_noop(self, s):
        # The shipped default: an install that has not been given the mount.
        assert s.reaper.reap_empty_dirs(None, time.time()) == {
            "removed": 0, "errors": 0}

    def test_a_missing_root_is_a_clean_noop(self, s, tmp_path):
        assert s.reaper.reap_empty_dirs(
            str(tmp_path / "never-created"), time.time()) == {
                "removed": 0, "errors": 0}

    def test_a_missing_root_still_says_so(self, s, tmp_path, caplog):
        # Not an error — the sweep did not fail — but not silence either. A path
        # the operator explicitly named and that is not there means the bind
        # mount was never added, and the failure mode is a sweep that does
        # nothing whatsoever for ever while looking perfectly healthy.
        with caplog.at_level(logging.WARNING, logger="soularr"):
            s.reaper.reap_empty_dirs(str(tmp_path / "never-created"), time.time())
        assert any("never-created" in r.getMessage() for r in caplog.records)

    def test_an_unreadable_root_is_an_error_not_an_empty_answer(
            self, s, tmp_path, monkeypatch):
        # A configured path Soularr cannot read is a directory filling for ever.
        # Reported as a clean zero it is indistinguishable from a tidy one.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        (tmp_path / "incomplete" / "peer").mkdir(parents=True)

        def denied(path):
            raise PermissionError(13, "Permission denied", path)

        monkeypatch.setattr(s.os, "listdir", denied)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert report["errors"] == 1
        assert report["removed"] == 0

    def test_a_subdirectory_that_cannot_be_listed_is_kept(
            self, s, tmp_path, monkeypatch):
        # "Could not look inside" must never read as "nothing inside" — that is
        # the reading that deletes it.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        peer = tmp_path / "incomplete" / "peer"
        peer.mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        real_listdir = s.os.listdir

        def denied(path):
            if os.path.normpath(path) == os.path.normpath(str(peer)):
                raise PermissionError(13, "Permission denied", path)
            return real_listdir(path)

        monkeypatch.setattr(s.os, "listdir", denied)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert peer.exists()
        assert report["removed"] == 0
        assert report["errors"] == 1

    def test_a_directory_whose_age_cannot_be_read_is_kept(
            self, s, tmp_path, monkeypatch):
        # Same rule the rest of the module runs on: unknown is its own answer,
        # never the plausible one, and here the plausible one deletes.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        peer = tmp_path / "incomplete" / "peer"
        peer.mkdir(parents=True)
        monkeypatch.setattr(s.reaper, "_newest_mtime", lambda p: None)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert peer.exists()
        assert report["removed"] == 0
        assert report["errors"] == 1

    def test_a_directory_that_gains_a_file_mid_pass_is_not_emptied(
            self, s, tmp_path, monkeypatch):
        # The reason the removal is os.rmdir and not shutil.rmtree. slskd writes
        # into this tree the whole time the pass runs, so "held no files when we
        # looked" is a fact with a shelf life; rmdir makes the OS re-check it at
        # the instant of deletion instead of trusting our walk.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        peer = tmp_path / "incomplete" / "peer"
        peer.mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        real_guard = s._safe_to_delete

        def lands_a_file(path):
            allowed = real_guard(path)
            if allowed and os.path.normpath(path) == os.path.normpath(str(peer)):
                (peer / "01.flac.incomplete").write_text("partial")
            return allowed

        monkeypatch.setattr(s, "_safe_to_delete", lands_a_file)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert (peer / "01.flac.incomplete").read_text() == "partial"
        assert report["removed"] == 0
        assert report["errors"] == 1

    def test_a_protected_directory_is_skipped_silently(self, s, tmp_path):
        # An operator who pointed a configured directory inside the incomplete
        # tree has an odd layout, not a broken one — refusing it loudly would
        # bill them an error on every pass for ever.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        s.needs_review_dir = str(tmp_path / "incomplete" / "review")
        os.makedirs(s.needs_review_dir)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert os.path.isdir(s.needs_review_dir)
        assert report == {"removed": 0, "errors": 0}

    def test_the_parent_of_a_protected_directory_is_kept(self, s, tmp_path):
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        s.needs_review_dir = str(tmp_path / "incomplete" / "peer" / "review")
        os.makedirs(s.needs_review_dir)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        s.reaper.reap_empty_dirs(s.slskd_incomplete_dir, time.time() - DAY)
        assert os.path.isdir(s.needs_review_dir)

    def test_one_failing_removal_does_not_stop_the_rest(
            self, s, tmp_path, monkeypatch):
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        for name in ("alice", "bob", "carol"):
            (tmp_path / "incomplete" / name).mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        bad = tmp_path / "incomplete" / "bob"
        real_rmdir = s.os.rmdir

        def rmdir(path):
            if os.path.normpath(path) == os.path.normpath(str(bad)):
                raise PermissionError(13, "Permission denied", path)
            return real_rmdir(path)

        monkeypatch.setattr(s.os, "rmdir", rmdir)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert report["removed"] == 2
        assert report["errors"] == 1
        assert bad.exists()

    def test_a_symlinked_directory_is_never_followed_or_removed(
            self, s, tmp_path):
        # Following one would let a link inside the incomplete tree point the
        # sweep at somebody else's directory.
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        os.makedirs(s.slskd_incomplete_dir)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        try:
            os.symlink(str(elsewhere), str(tmp_path / "incomplete" / "link"),
                       target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            pytest.skip("symlinks are not available to this user")
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.reap_empty_dirs(
            s.slskd_incomplete_dir, time.time() - DAY)
        assert elsewhere.exists()
        assert os.path.islink(str(tmp_path / "incomplete" / "link"))
        assert report["removed"] == 0


# --------------------------------------------------------------------------- #
# reap_untracked_downloads — the slskd download dir
# --------------------------------------------------------------------------- #
class TestReapUntrackedDownloads:
    """
    Two phases, and the split matters. `import_untracked_folder` returns
    "failed" ONLY when the machinery broke — beets crashed, or a move failed. An
    album beets genuinely refuses comes back "parked" (it is in needs_review_dir
    by then). So "failed" is the we-could-not-try case and must never authorise a
    deletion; what is actually left on disk to reclaim is RESIDUE: entries with
    no audio in them at all, which is what an import leaves behind once beets has
    moved the tracks out, and what an abandoned download leaves from the start.
    """

    def _quiet(self, s, monkeypatch):
        """slskd holds nothing and nothing is journaled."""
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})

    def _residue(self, parent, name, age=2 * DAY):
        """A folder with files but no audio — what an import leaves behind."""
        folder = parent / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cover.jpg").write_text("image")
        (folder / "info.nfo").write_text("notes")
        _aged(str(folder), age)
        return folder

    # --- phase 1: salvage --------------------------------------------------

    def test_every_discovered_folder_is_offered_to_beets(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        self._quiet(s, monkeypatch)
        folders = [_album(tmp_path, "A - One"), _album(tmp_path, "B - Two")]
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(f) for f in folders])
        offered = []
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: offered.append(f) or "imported")
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert offered == [str(f) for f in folders]
        assert report["imported"] == 2

    def test_a_folder_the_import_could_not_process_is_kept(
            self, s, tmp_path, monkeypatch):
        # "failed" means beets crashed or a move failed — never that beets
        # looked at the album and refused it. Deleting on it would turn a broken
        # `beet` binary into a verdict on every album in the download dir.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        self._quiet(s, monkeypatch)
        folder = _album(tmp_path, "A - One", age=30 * DAY)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])
        monkeypatch.setattr(s.tasks, "import_untracked_folder", lambda f: "failed")
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert folder.exists()
        assert report["failed"] == 1
        assert report["removed"] == 0

    def test_a_folder_claimed_after_discovery_is_not_offered(
            self, s, tmp_path, monkeypatch):
        # A continuous stream keeps claiming while the salvage runs, and slskd
        # downloads into <download_dir>/<remote folder basename> -- so a new
        # album can land in a folder discovery called untracked. Re-confirm
        # right before handing it to beets.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folder = _album(tmp_path, "A - One")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {
            7: {"files": [{"file_dir": r"@@x\music\A - One"}]}})
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])
        offered = []
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: offered.append(f) or "imported")
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert offered == []
        assert folder.exists()

    def test_a_folder_with_a_live_transfer_is_not_offered(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folder = _album(tmp_path, "A - One")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {
            ("peer", "id1"): {"filename": r"@@x\music\A - One\02.flac",
                              "state": "InProgress"}})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])
        offered = []
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: offered.append(f) or "imported")
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert offered == []

    def test_an_unreadable_index_at_offer_time_offers_nothing(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        folder = _album(tmp_path, "A - One")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])
        offered = []
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: offered.append(f) or "imported")
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert offered == []
        assert report["errors"] >= 1

    def test_a_parked_album_is_counted_not_deleted(self, s, tmp_path, monkeypatch):
        # Parking MOVED it to needs_review_dir, the operator's queue, which the
        # reaper never touches.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        self._quiet(s, monkeypatch)
        folder = _album(tmp_path, "A - One")
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(folder)])
        monkeypatch.setattr(s.tasks, "import_untracked_folder", lambda f: "parked")
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["parked"] == 1
        assert report["removed"] == 0

    def test_a_raising_import_does_not_abort_the_sweep(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        self._quiet(s, monkeypatch)
        folders = [_album(tmp_path, "A - One"), _album(tmp_path, "B - Two")]
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(f) for f in folders])
        calls = []

        def sometimes_boom(f):
            calls.append(f)
            if len(calls) == 1:
                raise RuntimeError("beet exploded")
            return "imported"

        monkeypatch.setattr(s.tasks, "import_untracked_folder", sometimes_boom)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert len(calls) == 2
        assert report["errors"] == 1
        assert report["imported"] == 1
        assert folders[0].exists()

    def test_shutdown_stops_the_salvage_between_folders(
            self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        self._quiet(s, monkeypatch)
        folders = [_album(tmp_path, "A - One"), _album(tmp_path, "B - Two")]
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [str(f) for f in folders])

        def stop_after_first(f):
            s.shutdown_event.set()
            return "imported"

        monkeypatch.setattr(s.tasks, "import_untracked_folder", stop_after_first)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["interrupted"] is True
        assert report["imported"] == 1

    def test_beets_disabled_skips_the_salvage(self, s, tmp_path, monkeypatch):
        # Without beets there is no salvage attempt to make. Residue still goes
        # (it has no audio, so there was never anything to salvage in it).
        s.use_beets = False
        s.slskd_download_dir = str(tmp_path)
        self._quiet(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: pytest.fail("must not discover"))
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["skipped"] == "beets disabled"
        assert not leftovers.exists()

    def test_a_force_import_in_flight_skips_the_whole_step(
            self, s, tmp_path, monkeypatch):
        # Both sweeps work the same directory; running them together means one
        # deletes what the other is midway through.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        leftovers = self._residue(tmp_path, "A - One")
        s.tasks.request_force_import(nonce=1)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: pytest.fail("must not discover"))
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["skipped"] == "force import in flight"
        assert leftovers.exists()

    # --- phase 2: residue --------------------------------------------------

    def _salvage_nothing(self, s, monkeypatch):
        s.use_beets = True
        self._quiet(s, monkeypatch)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [])

    def test_a_folder_with_no_audio_is_deleted(self, s, tmp_path, monkeypatch):
        # discover_untracked_folders requires audio, deliberately, so it never
        # hands beets an empty folder — which means nothing else in Soularr ever
        # looks at these again. They are what an import leaves behind once beets
        # has moved the tracks out, and what an abandoned download leaves whole.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert not leftovers.exists()
        assert report["removed"] == 1
        assert report["bytes"] > 0

    def test_residue_is_never_handed_to_beets(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        self._residue(tmp_path, "A - One")
        monkeypatch.setattr(s.tasks, "import_untracked_folder",
                            lambda f: pytest.fail("residue has nothing to import"))
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)

    def test_a_folder_holding_audio_is_not_residue(self, s, tmp_path, monkeypatch):
        # It has audio, so it is the salvage phase's business, not this one —
        # even when the salvage phase declined to discover it.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        album = _album(tmp_path, "A - One", age=30 * DAY)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert album.exists()
        assert report["removed"] == 0

    def test_a_loose_file_in_the_download_root_is_deleted(
            self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        stray = tmp_path / "readme.nfo"
        stray.write_text("notes")
        _aged(str(stray), 2 * DAY)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert not stray.exists()
        assert report["removed"] == 1

    def test_a_dotfile_in_the_download_root_is_not_residue(
            self, s, tmp_path, monkeypatch):
        """F-17: /media/slskd_downloads/.gitkeep was removed as a "download
        entry" once it aged past reap_min_age."""
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        keep = tmp_path / ".gitkeep"
        keep.write_text("")
        _aged(str(keep), 30 * DAY)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert keep.exists()
        assert report["removed"] == 0

    def test_residue_newer_than_the_cutoff_is_kept(self, s, tmp_path, monkeypatch):
        # A download that has created its folder but not yet written a track
        # looks exactly like residue.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One", age=0)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["removed"] == 0

    def test_residue_whose_age_cannot_be_read_is_kept(
            self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        monkeypatch.setattr(s.reaper, "_newest_mtime", lambda p: None)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["errors"] == 1

    def test_a_folder_whose_contents_cannot_be_listed_is_not_residue(
            self, s, tmp_path, monkeypatch):
        # "No audio in it" must be something we established, not something we
        # failed to disprove.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        album = _album(tmp_path, "A - One")
        real_listdir = s.reaper.os.listdir

        def denied(path):
            if os.path.normpath(path) == os.path.normpath(str(album)):
                raise PermissionError(13, "Permission denied", path)
            return real_listdir(path)

        monkeypatch.setattr(s.reaper.os, "listdir", denied)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert album.exists()
        assert report["errors"] == 1

    def test_the_staging_dir_is_never_residue(self, s, tmp_path, monkeypatch):
        # .staging holds albums a live import is midway through, and it holds no
        # audio at its own top level — so it looks exactly like residue.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        staging = tmp_path / s.importer.STAGING_SUBDIR / "42"
        staging.mkdir(parents=True)
        (staging / "01.flac").write_text("audio")
        _aged(str(tmp_path / s.importer.STAGING_SUBDIR), 30 * DAY)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert staging.exists()
        assert report["removed"] == 0
        assert report["errors"] == 0   # skipped, not refused

    def test_a_configured_dir_inside_the_download_dir_is_skipped_silently(
            self, s, tmp_path, monkeypatch):
        # The shipped layout puts processed_dir, needs_review_dir and the
        # download dir under one parent mount, and some installs nest them.
        # Refusing them once per pass would be a permanent error count.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        s.processed_dir = str(tmp_path / "processed")
        s.needs_review_dir = str(tmp_path / "review")
        for d in (s.processed_dir, s.needs_review_dir):
            os.makedirs(d)
            _aged(d, 30 * DAY)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert os.path.isdir(s.processed_dir)
        assert os.path.isdir(s.needs_review_dir)
        assert report["errors"] == 0

    def test_the_download_root_itself_survives_emptying(
            self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        self._residue(tmp_path, "A - One")
        self._residue(tmp_path, "B - Two")
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert os.path.isdir(s.slskd_download_dir)
        assert os.listdir(s.slskd_download_dir) == []

    def test_an_unset_download_dir_is_a_clean_noop(self, s, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = None
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [])
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["removed"] == 0
        assert report["errors"] == 0

    # --- the end-of-pass re-confirmation -----------------------------------

    def test_residue_claimed_during_the_pass_is_not_deleted(
            self, s, tmp_path, monkeypatch):
        # A pass can run for hours while the stack keeps claiming albums, and
        # slskd downloads into <download_dir>/<remote folder basename> — so the
        # folder a stale download left behind is exactly the one a new album can
        # land in.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        monkeypatch.setattr(
            s, "load_grab_list",
            lambda p: {9: {"files": [{"file_dir": r"remote\path\A - One",
                                      "filename": r"remote\path\A - One\01.flac"}]}})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["removed"] == 0

    def test_residue_with_a_live_transfer_is_not_deleted(
            self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        monkeypatch.setattr(
            s, "fetch_downloads_index",
            lambda: {("peer", 1): {"filename": r"@@x\Music\A - One\01.flac",
                                   "state": "InProgress"}})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["removed"] == 0

    def test_an_unreadable_index_at_the_end_deletes_nothing(
            self, s, tmp_path, monkeypatch):
        # Same rule discovery uses: without slskd's index there is no way to
        # tell a finished folder from one being written into.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: None)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["errors"] == 1

    def test_an_unreadable_grab_list_at_the_end_deletes_nothing(
            self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")

        def unreadable(path):
            raise OSError(5, "I/O error", path)

        monkeypatch.setattr(s, "load_grab_list", unreadable)
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["errors"] == 1

    def test_the_recheck_costs_one_query_however_much_residue(
            self, s, tmp_path, monkeypatch):
        # One confirmation for the pass, not one per entry: the sweep can face
        # hundreds and slskd is already the busiest thing in the stack.
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        for name in ("A - One", "B - Two", "C - Three"):
            self._residue(tmp_path, name)
        queries = []
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: queries.append(1) or {})
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert report["removed"] == 3
        assert len(queries) == 1

    def test_no_residue_asks_slskd_nothing(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        monkeypatch.setattr(s, "fetch_downloads_index",
                            lambda: pytest.fail("must not query slskd"))
        s.reaper.reap_untracked_downloads({}, time.time() - DAY)

    def test_a_shutdown_skips_the_residue_sweep(self, s, tmp_path, monkeypatch):
        s.slskd_download_dir = str(tmp_path)
        self._salvage_nothing(s, monkeypatch)
        leftovers = self._residue(tmp_path, "A - One")
        s.shutdown_event.set()
        report = s.reaper.reap_untracked_downloads({}, time.time() - DAY)
        assert leftovers.exists()
        assert report["interrupted"] is True

# --------------------------------------------------------------------------- #
# run_pass
# --------------------------------------------------------------------------- #
class TestRunPass:
    def test_sweeps_all_three_locations(self, s, tmp_path, monkeypatch):
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path / "downloads")
        s.duplicates_dir = str(tmp_path / "dupes")
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        s.reap_min_age = DAY
        os.makedirs(s.slskd_download_dir)
        _album(tmp_path / "dupes", "A - One")
        os.makedirs(s.dupe_quarantine_dir)
        stray = tmp_path / "quarantine" / "surplus.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        # An album beets took: the tracks are gone into the library and the
        # cue/jpg it does not manage are what is left behind.
        leftovers = tmp_path / "downloads" / "C - Three"
        leftovers.mkdir()
        (leftovers / "cover.jpg").write_text("image")
        _aged(str(leftovers), 2 * DAY)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [])
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})

        report = s.reaper.run_pass({})

        assert report["duplicates_removed"] == 1
        assert report["quarantine_removed"] == 1
        assert report["downloads_removed"] == 1
        assert not leftovers.exists()
        assert not stray.exists()

    def test_a_failing_step_does_not_stop_the_others(
            self, s, tmp_path, monkeypatch):
        # Each location is an independent claim on disk space. A permission
        # problem on one must not silently stop reclaiming the other two.
        s.use_beets = True
        s.duplicates_dir = str(tmp_path / "dupes")
        s.dupe_quarantine_dir = str(tmp_path / "quarantine")
        s.slskd_download_dir = str(tmp_path / "downloads")
        s.reap_min_age = DAY
        os.makedirs(s.dupe_quarantine_dir)
        stray = tmp_path / "quarantine" / "surplus.flac"
        stray.write_text("audio")
        _aged(str(stray), 2 * DAY)
        leftovers = tmp_path / "downloads" / "C - Three"
        leftovers.mkdir(parents=True)
        (leftovers / "cover.jpg").write_text("image")
        _aged(str(leftovers), 2 * DAY)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [])
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})
        monkeypatch.setattr(s, "load_grab_list", lambda p: {})

        real = s.reaper.reap_directory_contents

        def first_step_explodes(root, cutoff, purpose):
            if purpose == "duplicates":
                raise RuntimeError("boom")
            return real(root, cutoff, purpose)

        monkeypatch.setattr(s.reaper, "reap_directory_contents", first_step_explodes)
        report = s.reaper.run_pass({})
        assert report["errors"] >= 1
        assert report["quarantine_removed"] == 1
        assert report["downloads_removed"] == 1

    def test_the_grab_list_is_read_at_pass_time_not_handed_in(
            self, s, tmp_path, monkeypatch):
        # The pass runs on a thread minutes after it was scheduled. A snapshot
        # taken when it was scheduled would not name albums admitted since, and
        # the claimed-folder exclusion is one of the guards that stops the sweep
        # deleting an album somebody is actively downloading.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)
        journal = {7: {"files": [{"file_dir": "x", "filename": "y"}]}}
        monkeypatch.setattr(s, "load_grab_list", lambda p: journal)
        seen = []
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: seen.append(gl) or [])
        s.reaper.run_pass()
        assert seen == [journal]

    def test_an_unreadable_grab_list_skips_the_download_sweep(
            self, s, tmp_path, monkeypatch):
        # load_grab_list raises rather than returning {} precisely so a read
        # failure is not mistaken for "nothing is claimed" — which here would
        # authorise deleting every album in flight.
        s.use_beets = True
        s.slskd_download_dir = str(tmp_path)

        def unreadable(path):
            raise OSError(5, "I/O error", path)

        monkeypatch.setattr(s, "load_grab_list", unreadable)
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: pytest.fail("must not discover"))
        report = s.reaper.run_pass()
        assert report["skipped"] == "grab list unreadable"
        assert report["errors"] >= 1

    def test_sweeps_the_incomplete_dir(self, s, tmp_path, monkeypatch):
        s.use_beets = False
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        s.reap_min_age = DAY
        shell = tmp_path / "incomplete" / "peer" / "Artist - Album"
        shell.mkdir(parents=True)
        _aged(str(tmp_path / "incomplete"), 2 * DAY)
        report = s.reaper.run_pass({})
        assert not (tmp_path / "incomplete" / "peer").exists()
        assert report["incomplete_removed"] == 2

    def test_an_unset_incomplete_dir_is_not_an_error(self, s, monkeypatch):
        # The shipped default, and what every stack looks like until its compose
        # gains the mount. It must be silent, not a fault reported every 6 hours.
        s.use_beets = False
        s.reap_min_age = DAY
        report = s.reaper.run_pass({})
        assert report["incomplete_removed"] == 0
        assert report["errors"] == 0

    def test_a_failing_incomplete_sweep_does_not_stop_the_others(
            self, s, tmp_path, monkeypatch):
        s.use_beets = False
        s.duplicates_dir = str(tmp_path / "dupes")
        s.slskd_incomplete_dir = str(tmp_path / "incomplete")
        s.reap_min_age = DAY
        _album(tmp_path / "dupes", "A - One")

        def explodes(root, cutoff):
            raise RuntimeError("boom")

        monkeypatch.setattr(s.reaper, "reap_empty_dirs", explodes)
        report = s.reaper.run_pass({})
        assert report["errors"] >= 1
        assert report["duplicates_removed"] == 1

    def test_the_cutoff_comes_from_reap_min_age(self, s, tmp_path, monkeypatch):
        s.use_beets = False
        s.duplicates_dir = str(tmp_path / "dupes")
        s.reap_min_age = 3 * DAY
        album = _album(tmp_path / "dupes", "A - One", age=2 * DAY)
        s.reaper.run_pass({})
        assert album.exists()


# --------------------------------------------------------------------------- #
# service — the interval gate the daemon calls
# --------------------------------------------------------------------------- #
class TestService:
    def _stub_pass(self, s, monkeypatch, runs):
        monkeypatch.setattr(s.reaper, "run_pass",
                            lambda gl, **kw: runs.append(gl) or {})

    def test_a_zero_interval_disables_the_reaper(self, s, monkeypatch):
        s.reap_interval = 0
        self._stub_pass(s, monkeypatch, runs := [])
        assert s.reaper.service({}, now=1000.0) is False
        s.reaper.join(5)
        assert runs == []

    def test_the_first_call_runs_a_pass(self, s, monkeypatch):
        s.reap_interval = 3600
        self._stub_pass(s, monkeypatch, runs := [])
        assert s.reaper.service({}, now=1000.0) is True
        s.reaper.join(5)
        assert len(runs) == 1

    def test_a_second_call_inside_the_interval_does_nothing(self, s, monkeypatch):
        s.reap_interval = 3600
        self._stub_pass(s, monkeypatch, runs := [])
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        assert s.reaper.service({}, now=1000.0 + 3599) is False
        s.reaper.join(5)
        assert len(runs) == 1

    def test_a_call_after_the_interval_runs_again(self, s, monkeypatch):
        s.reap_interval = 3600
        self._stub_pass(s, monkeypatch, runs := [])
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        s.reaper.service({}, now=1000.0 + 3601)
        s.reaper.join(5)
        assert len(runs) == 2

    def test_a_raising_pass_still_advances_the_clock(self, s, monkeypatch):
        # Otherwise a pass that fails immediately re-runs on every single poll,
        # which is a hot loop over the whole download directory.
        s.reap_interval = 3600
        calls = []

        def boom(gl, **kw):
            calls.append(gl)
            raise RuntimeError("boom")

        monkeypatch.setattr(s.reaper, "run_pass", boom)
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        assert s.reaper.service({}, now=1000.0 + 10) is False
        s.reaper.join(5)
        assert len(calls) == 1

    def test_service_does_not_block_on_the_pass(self, s, monkeypatch):
        # The caller is the daemon's poll loop. Blocking it for the length of a
        # beets run over the whole download dir stalls everything the daemon does.
        import threading
        release = threading.Event()
        started = threading.Event()

        def slow(gl, **kw):
            started.set()
            release.wait(5)
            return {}

        s.reap_interval = 3600
        monkeypatch.setattr(s.reaper, "run_pass", slow)
        s.reaper.service({}, now=1000.0)
        assert started.wait(5) is True
        # The pass is still running and service() has already returned.
        assert s.reaper.service({}, now=1000.0 + 7200) is False
        release.set()
        s.reaper.join(5)

    def test_a_pass_publishes_its_result_to_status(self, s, monkeypatch):
        s.reap_interval = 3600
        monkeypatch.setattr(s.reaper, "run_pass",
                            lambda gl, **kw: {"duplicates_removed": 3})
        published = {}
        monkeypatch.setattr(s, "update_status",
                            lambda **kw: published.update(kw))
        s.reaper.service({}, now=1000.0)
        s.reaper.join(5)
        assert published["reaper"]["duplicates_removed"] == 3


# --------------------------------------------------------------------------- #
# the continuous stream services the reaper
# --------------------------------------------------------------------------- #
class TestContinuousStreamServicesTheReaper:
    """
    run_daemon returns straight out of _run_continuous, so the discrete loop's
    reaper.service() call is never reached in continuous mode: production stacks
    ran for weeks with no reaper pass at all. The windowed driver is the only
    loop a continuous stream runs, so it has to service the reaper itself.
    """

    def _drive(self, s, monkeypatch, status_enabled=True):
        from collections import deque
        calls = []
        polls = {"n": 0}

        def fake_resolve():
            polls["n"] += 1
            if polls["n"] >= 2:
                s.shutdown_event.set()
            return (2, 2)

        monkeypatch.setattr(s.reaper, "service",
                            lambda *a, **k: calls.append((a, k)) or False)
        monkeypatch.setattr(s, "_status_enabled", status_enabled)
        monkeypatch.setattr(s, "apply_control", lambda *a, **k: None)
        monkeypatch.setattr(s.tasks, "service", lambda *a, **k: None)
        monkeypatch.setattr(s, "_resolve_window", fake_resolve)
        monkeypatch.setattr(s, "_poll_cycle",
                            lambda g, fg, it, lock: (False, set(), {}))
        monkeypatch.setattr(s, "_apply_not_started_grace", lambda *a, **k: None)
        monkeypatch.setattr(s, "save_grab_list_locked", lambda p, g: None)
        monkeypatch.setattr(s, "update_status", lambda **k: None)
        s.monitor_downloads_windowed({}, deque(), [], [], set(), {},
                                     continuous=True)
        return calls

    def test_the_windowed_driver_services_the_reaper(self, s, monkeypatch):
        assert self._drive(s, monkeypatch)

    def test_it_hands_over_no_grab_list(self, s, monkeypatch):
        # The pass must read the journal itself when it starts (see run_pass);
        # the driver's live dict would be read on another thread unlocked.
        for args, kwargs in self._drive(s, monkeypatch):
            assert args == () and kwargs.get("grab_list") is None

    def test_a_run_once_invocation_does_not_reap(self, s, monkeypatch):
        # Outside daemon mode nothing ever ran the reaper; keep it that way.
        assert self._drive(s, monkeypatch, status_enabled=False) == []


# --------------------------------------------------------------------------- #
# The discard dir, on its own retention window
# --------------------------------------------------------------------------- #
class TestDiscardSweep:
    def _quiet(self, s, tmp_path, monkeypatch):
        """Leave only the discard sweep doing anything this pass."""
        s.slskd_download_dir = str(tmp_path / "downloads")
        s.duplicates_dir = None
        s.dupe_quarantine_dir = None
        s.reap_min_age = DAY
        monkeypatch.setattr(s.tasks, "discover_untracked_folders",
                            lambda gl, now=None: [])
        monkeypatch.setattr(s, "fetch_downloads_index", lambda: {})

    def test_old_discards_are_removed(self, s, tmp_path, monkeypatch):
        self._quiet(s, tmp_path, monkeypatch)
        s.discard_dir = str(tmp_path / "discarded")
        s.discard_retention_days = 14
        old = _album(tmp_path / "discarded", "Artist - Album", age=15 * DAY)
        report = s.reaper.run_pass({})
        assert report["discarded_removed"] == 1
        assert not old.exists()

    def test_recent_discards_survive(self, s, tmp_path, monkeypatch):
        self._quiet(s, tmp_path, monkeypatch)
        s.discard_dir = str(tmp_path / "discarded")
        s.discard_retention_days = 14
        recent = _album(tmp_path / "discarded", "Artist - Album", age=0)
        report = s.reaper.run_pass({})
        assert report["discarded_removed"] == 0
        assert recent.exists()

    def test_retention_is_independent_of_reap_min_age(
            self, s, tmp_path, monkeypatch):
        """A discard two days old must survive even though reap_min_age is 24h.
        The discard window is the safety net for a wrong threshold; sharing the
        general cutoff would shrink it to a day."""
        self._quiet(s, tmp_path, monkeypatch)
        s.discard_dir = str(tmp_path / "discarded")
        s.discard_retention_days = 14
        s.reap_min_age = DAY
        album = _album(tmp_path / "discarded", "Artist - Album", age=2 * DAY)
        report = s.reaper.run_pass({})
        assert report["discarded_removed"] == 0
        assert album.exists()

    def test_zero_retention_keeps_everything(self, s, tmp_path, monkeypatch):
        """0 means "never sweep", not "delete immediately" — a retention window
        that deletes on 0 does the exact opposite of its job."""
        self._quiet(s, tmp_path, monkeypatch)
        s.discard_dir = str(tmp_path / "discarded")
        s.discard_retention_days = 0
        album = _album(tmp_path / "discarded", "A", age=400 * DAY)
        report = s.reaper.run_pass({})
        assert report["discarded_removed"] == 0
        assert album.exists()

    def test_unset_discard_dir_sweeps_nothing(self, s, tmp_path, monkeypatch):
        self._quiet(s, tmp_path, monkeypatch)
        s.discard_dir = None
        s.discard_retention_days = 14
        report = s.reaper.run_pass({})
        assert report["discarded_removed"] == 0
        assert report["errors"] == 0

    def test_the_discard_dir_itself_is_never_removed(
            self, s, tmp_path, monkeypatch):
        # reap_directory_contents empties the CONTENTS; the directory is a
        # configured filing destination the plugin keeps writing into.
        self._quiet(s, tmp_path, monkeypatch)
        s.discard_dir = str(tmp_path / "discarded")
        s.discard_retention_days = 14
        _album(tmp_path / "discarded", "A", age=400 * DAY)
        _aged(s.discard_dir, 400 * DAY)
        s.reaper.run_pass({})
        assert os.path.isdir(s.discard_dir)
