"""
Tests for the pre-beets staging guard.

move_files_to_import_folder's only post-condition is the missing-file check: it
verifies PRESENCE of every expected file but never ABSENCE of unexpected ones. So
anything already sitting in the staging folder -- a slskd write-conflict orphan, a
co-located album whose remote folder shared a basename, residue from a prior failed
attempt -- is handed straight to beets. beets weights unmatched_tracks at 99.0
against a strong_rec_thresh of 0.18, so a single surplus file parks the whole album
in needs-review for manual cleanup.

The guard closes that gap. Because album_data["files"] carries the exact tracked
set, a surplus file is identified EXACTLY, not heuristically; hashing and name
normalisation only decide whether it is safe to remove.
"""
import os

TICKS = "639193163838853764"


def _album(staging, names, beets_consumed=()):
    return {
        "album_id": 1,
        "title": "Album",
        "artist": "Artist",
        "files": [
            {"import_path": os.path.join(str(staging), n),
             **({"beets_consumed": True} if n in beets_consumed else {})}
            for n in names
        ],
    }


class TestNameCollision:
    def test_quarantines_ticks_variant(self, s, tmp_path):
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / f"song_{TICKS}.flac").write_text("orphan")
        quarantine = tmp_path / "dupes"
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), str(quarantine))
        assert len(removed) == 1
        assert left == []
        assert (staging / "song.flac").read_text() == "real"
        assert not (staging / f"song_{TICKS}.flac").exists()
        assert (quarantine / "album" / f"song_{TICKS}.flac").read_text() == "orphan"

    def test_quarantines_paren_copy_suffix(self, s, tmp_path):
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / "song (1).flac").write_text("copy")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), str(tmp_path / "dupes"))
        assert len(removed) == 1
        assert not (staging / "song (1).flac").exists()


class TestByteIdentical:
    def test_quarantines_identical_content_under_other_name(self, s, tmp_path):
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "01 song.flac").write_text("identical bytes")
        (staging / "01 - song.flac").write_text("identical bytes")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["01 song.flac"]), str(staging), str(tmp_path / "dupes"))
        assert len(removed) == 1
        assert (staging / "01 song.flac").exists()
        assert not (staging / "01 - song.flac").exists()

    def test_same_size_different_content_is_left_alone(self, s, tmp_path):
        # Equal sizes but different bytes: a genuinely different recording. Not ours
        # to judge -- leave it and let the album behave exactly as it does today.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "a.flac").write_text("aaaaaaaa")
        (staging / "b.flac").write_text("bbbbbbbb")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["a.flac"]), str(staging), str(tmp_path / "dupes"))
        assert removed == []
        assert len(left) == 1
        assert (staging / "b.flac").exists()


    def test_kept_files_are_hashed_at_most_once(self, s, tmp_path, monkeypatch):
        # Several surplus files can collide on one kept file's size (identical-length
        # tracks, or one track left behind by several rolled-back attempts). Hashing
        # reads the whole file, so the kept track must not be re-read per candidate.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "01 song.flac").write_text("identical bytes")
        for name in ("01 - song.flac", "01_song.flac", "01  song.flac"):
            (staging / name).write_text("identical bytes")

        digested = []
        real = s.staging_guard._digest
        monkeypatch.setattr(s.staging_guard, "_digest",
                            lambda p: (digested.append(p), real(p))[1])

        removed, left = s.sweep_staging_folder(
            _album(staging, ["01 song.flac"]), str(staging), str(tmp_path / "dupes"))
        assert len(removed) == 3
        kept = os.path.join(str(staging), "01 song.flac")
        assert digested.count(kept) == 1, "kept file re-hashed once per surplus candidate"


class TestConservatism:
    def test_unrelated_extra_track_is_left_alone(self, s, tmp_path):
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / "bonus track.flac").write_text("something else entirely")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), str(tmp_path / "dupes"))
        assert removed == []
        assert len(left) == 1
        assert (staging / "bonus track.flac").exists()

    def test_non_audio_never_touched(self, s, tmp_path):
        # beets ignores these and they carry no unmatched-track penalty.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / "cover.jpg").write_text("real")          # byte-identical!
        (staging / f"notes_{TICKS}.log").write_text("x")    # ticks-renamed!
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), str(tmp_path / "dupes"))
        assert removed == []
        assert (staging / "cover.jpg").exists()
        assert (staging / f"notes_{TICKS}.log").exists()

    def test_expected_files_never_removed(self, s, tmp_path):
        # Two tracked tracks with identical content (a real album can repeat a
        # silent/interlude track). Both are expected, so neither may be swept.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "01 silence.flac").write_text("same")
        (staging / "02 silence.flac").write_text("same")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["01 silence.flac", "02 silence.flac"]),
            str(staging), str(tmp_path / "dupes"))
        assert removed == []
        assert (staging / "01 silence.flac").exists()
        assert (staging / "02 silence.flac").exists()

    def test_beets_consumed_files_still_count_as_expected(self, s, tmp_path):
        # A file a prior beets run already moved out is still part of the album, so a
        # ticks variant of it is a dupe, not an unknown extra.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / f"gone_{TICKS}.flac").write_text("orphan")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["gone.flac"], beets_consumed=("gone.flac",)),
            str(staging), str(tmp_path / "dupes"))
        assert len(removed) == 1


class TestQuarantineDisabled:
    def test_empty_quarantine_dir_is_log_only(self, s, tmp_path):
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / f"song_{TICKS}.flac").write_text("orphan")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), "")
        # Detected and reported, but nothing is moved.
        assert len(removed) == 1
        assert (staging / f"song_{TICKS}.flac").exists()


class TestRobustness:
    def test_missing_staging_folder_is_noop(self, s, tmp_path):
        removed, left = s.sweep_staging_folder(
            _album(tmp_path / "nope", ["song.flac"]),
            str(tmp_path / "nope"), str(tmp_path / "dupes"))
        assert removed == []
        assert left == []

    def test_quarantine_failure_leaves_file_in_place(self, s, tmp_path, monkeypatch):
        # The guard must never fail an album it was only meant to tidy.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / f"song_{TICKS}.flac").write_text("orphan")

        def boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(s.staging_guard.shutil, "move", boom)
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), str(tmp_path / "dupes"))
        assert removed == []
        assert (staging / f"song_{TICKS}.flac").exists()

    def test_name_collision_does_not_overwrite_in_quarantine(self, s, tmp_path):
        # Two albums can produce the same orphan basename; the second must not
        # silently clobber the first.
        staging = tmp_path / "album"
        staging.mkdir()
        (staging / "song.flac").write_text("real")
        (staging / f"song_{TICKS}.flac").write_text("second")
        quarantine = tmp_path / "dupes"
        (quarantine / "album").mkdir(parents=True)
        (quarantine / "album" / f"song_{TICKS}.flac").write_text("first")
        removed, left = s.sweep_staging_folder(
            _album(staging, ["song.flac"]), str(staging), str(quarantine))
        assert len(removed) == 1
        assert (quarantine / "album" / f"song_{TICKS}.flac").read_text() == "first"
        assert len(list((quarantine / "album").iterdir())) == 2
