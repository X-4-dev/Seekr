"""
Tests for the on-demand orphan/duplicate cleanup tool (`python -m soularr.orphans`).

The live fixes stop new litter being created, but they do nothing about what has
already accumulated: slskd write-conflict orphans sitting in the download dir, and
albums already parked in needs_review_dir with surplus tracks. This tool sweeps
both so the existing backlog can be cleaned and re-driven through `soularr.review`.

Unlike the staging guard it has no tracked file set to compare against, so
redundancy is judged purely within a folder: two files whose names normalise to the
same thing, or whose bytes are identical.
"""
import os

from soularr import orphans

TICKS = "639193163838853764"
TICKS2 = "639193163838853999"


class TestFindRedundant:
    def test_ticks_variant_loses_to_clean_sibling(self, s, tmp_path):
        (tmp_path / "song.flac").write_text("aaaa")
        (tmp_path / f"song_{TICKS}.flac").write_text("bbbb")
        groups = orphans.find_redundant(str(tmp_path))
        assert len(groups) == 1
        keeper, losers = groups[0]
        assert os.path.basename(keeper) == "song.flac"
        assert [os.path.basename(p) for p in losers] == [f"song_{TICKS}.flac"]

    def test_lone_ticks_file_is_not_redundant(self, s, tmp_path):
        # The only copy of the track. Removing it would lose the song outright, and
        # the import path adopts it anyway.
        (tmp_path / f"song_{TICKS}.flac").write_text("aaaa")
        assert orphans.find_redundant(str(tmp_path)) == []

    def test_multiple_ticks_variants_keep_one(self, s, tmp_path):
        # No clean sibling, but three copies of the same track: keep the oldest.
        for i, t in enumerate([TICKS, TICKS2]):
            p = tmp_path / f"song_{t}.flac"
            p.write_text("aaaa")
            os.utime(p, (1000 + i * 100, 1000 + i * 100))
        groups = orphans.find_redundant(str(tmp_path))
        assert len(groups) == 1
        keeper, losers = groups[0]
        assert os.path.basename(keeper) == f"song_{TICKS}.flac"
        assert len(losers) == 1

    def test_byte_identical_under_different_names(self, s, tmp_path):
        (tmp_path / "01 song.flac").write_text("same bytes")
        (tmp_path / "01 - song.flac").write_text("same bytes")
        groups = orphans.find_redundant(str(tmp_path))
        assert len(groups) == 1
        _keeper, losers = groups[0]
        assert len(losers) == 1

    def test_distinct_tracks_are_left_alone(self, s, tmp_path):
        (tmp_path / "01 one.flac").write_text("aaaa")
        (tmp_path / "02 two.flac").write_text("bbbb")
        assert orphans.find_redundant(str(tmp_path)) == []

    def test_same_size_different_content_is_not_redundant(self, s, tmp_path):
        (tmp_path / "01 one.flac").write_text("aaaa")
        (tmp_path / "02 two.flac").write_text("bbbb")
        assert orphans.find_redundant(str(tmp_path)) == []

    def test_non_audio_ignored(self, s, tmp_path):
        (tmp_path / "cover.jpg").write_text("same")
        (tmp_path / "cover (1).jpg").write_text("same")
        assert orphans.find_redundant(str(tmp_path)) == []

    def test_missing_folder_is_empty(self, s, tmp_path):
        assert orphans.find_redundant(str(tmp_path / "nope")) == []


class TestSweepFolders:
    def test_dry_run_reports_without_moving(self, s, tmp_path):
        album = tmp_path / "Album"
        album.mkdir()
        (album / "song.flac").write_text("aaaa")
        (album / f"song_{TICKS}.flac").write_text("bbbb")
        report = orphans.sweep_folders([str(tmp_path)], quarantine_dir=str(tmp_path / "q"),
                                 apply=False)
        assert report["redundant"] == 1
        assert report["moved"] == 0
        assert (album / f"song_{TICKS}.flac").exists()

    def test_apply_quarantines_losers_only(self, s, tmp_path):
        album = tmp_path / "Album"
        album.mkdir()
        (album / "song.flac").write_text("aaaa")
        (album / f"song_{TICKS}.flac").write_text("bbbb")
        report = orphans.sweep_folders([str(tmp_path)], quarantine_dir=str(tmp_path / "q"),
                                 apply=True)
        assert report["moved"] == 1
        assert (album / "song.flac").exists()
        assert not (album / f"song_{TICKS}.flac").exists()
        assert (tmp_path / "q" / "Album" / f"song_{TICKS}.flac").exists()

    def test_scans_nested_album_folders(self, s, tmp_path):
        for name in ("A", "B"):
            d = tmp_path / name
            d.mkdir()
            (d / "song.flac").write_text("aaaa")
            (d / f"song_{TICKS}.flac").write_text("bbbb")
        report = orphans.sweep_folders([str(tmp_path)], quarantine_dir=str(tmp_path / "q"),
                                 apply=True)
        assert report["moved"] == 2

    def test_missing_root_is_skipped(self, s, tmp_path):
        report = orphans.sweep_folders([str(tmp_path / "nope")],
                                 quarantine_dir=str(tmp_path / "q"), apply=True)
        assert report["moved"] == 0


class TestUnreadableFoldersAreCounted:
    """A folder that cannot be listed was never examined. Reporting it as having
    nothing redundant turns this tool's whole output — "here is what is left to
    clean up" — into a false all-clear."""

    def test_find_redundant_missing_folder_is_empty(self, tmp_path):
        assert orphans.find_redundant(str(tmp_path / "absent")) == []

    def test_find_redundant_unlistable_folder_raises(self, tmp_path, monkeypatch):
        def boom(path):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(os, "listdir", boom)
        try:
            orphans.find_redundant(str(tmp_path))
        except PermissionError:
            pass
        else:
            raise AssertionError("expected PermissionError")

    def test_sweep_counts_unreadable_folders_separately(self, tmp_path, monkeypatch):
        album = tmp_path / "Artist - Album"
        album.mkdir()
        real_listdir = os.listdir

        def boom(path):
            if str(path) == str(album):
                raise PermissionError(13, "Permission denied", str(path))
            return real_listdir(path)

        monkeypatch.setattr(os, "listdir", boom)
        report = orphans.sweep_folders([str(tmp_path)],
                                       quarantine_dir=str(tmp_path / "q"))
        assert report["unreadable"] == 1
        assert report["redundant"] == 0


def test_an_unlistable_root_is_counted_once_not_twice(tmp_path, monkeypatch):
    # The root's subfolder enumeration and find_redundant(root) both fail on the
    # same os.listdir; the tally must not charge the operator twice for one folder.
    def boom(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "listdir", boom)
    report = orphans.sweep_folders([str(tmp_path)], quarantine_dir=str(tmp_path / "q"))
    assert report["unreadable"] == 1
