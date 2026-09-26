"""Audio validation wired into staging (importer._validation_ok). The checker
itself is patched: these tests are about what a verdict does to an album.
Spec: docs/superpowers/specs/2026-09-26-soularr-audio-validation-design.md 4.3."""
import json
import os

import pytest

from soularr.audio_check import FileResult


@pytest.fixture(autouse=True)
def _held(s, monkeypatch):
    monkeypatch.setattr(s.claims, "may_import", lambda album_id: True)


@pytest.fixture
def staged(s, tmp_path):
    """(album_data, import_folder) with tracks from peers p1 (t0,t1) and p2 (t2)."""
    s.slskd_download_dir = str(tmp_path)
    s.beets_config_dir = str(tmp_path / "beets")
    src = tmp_path / "SrcFolder"
    src.mkdir()
    import_folder = tmp_path / "import"
    import_folder.mkdir()
    files = []
    for i, peer in enumerate(("p1", "p1", "p2")):
        (src / f"t{i}.flac").write_text("d")
        files.append({"file_dir": "remote\\SrcFolder",
                      "filename": f"remote\\SrcFolder\\t{i}.flac", "username": peer})
    (src / "cover.jpg").write_text("img")
    files.append({"file_dir": "remote\\SrcFolder",
                  "filename": "remote\\SrcFolder\\cover.jpg", "username": "p1"})
    album = {"album_id": 1, "title": "Album", "artist": "Artist", "year": "2020",
             "filetype": "flac", "track_count": 3, "files": files}
    return album, import_folder


def _verdicts(s, monkeypatch, bad=(), verdict="corrupt"):
    """Patch check_files: basenames in `bad` get `verdict`, the rest ok."""
    seen = []

    def fake(paths, timeout):
        seen.append(list(paths))
        return [FileResult(p, verdict if os.path.basename(p) in bad else "ok", "flac",
                           "boom" if os.path.basename(p) in bad else "")
                for p in paths]

    monkeypatch.setattr(s.audio_check, "check_files", fake)
    return seen


def _log_lines(s):
    path = os.path.join(s.beets_config_dir, "audio_validation.jsonl")
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


class TestModes:
    def test_off_never_checks(self, s, monkeypatch, staged):
        s.validate_audio = "off"
        monkeypatch.setattr(s.audio_check, "check_files",
                            lambda p, t: pytest.fail("off must not check"))
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True

    def test_log_mode_stages_a_corrupt_album_and_records_it(self, s, monkeypatch, staged):
        s.validate_audio = "log"
        s.enable_download_blocklist = True
        seen = _verdicts(s, monkeypatch, bad={"t2.flac"})
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True
        assert s.download_blocklist == {}
        assert s.user_corruptions == {}
        # Only audio, never the cover.
        assert sorted(os.path.basename(p) for p in seen[0]) == ["t0.flac", "t1.flac", "t2.flac"]
        (line,) = _log_lines(s)
        assert (line["mode"], line["action"], line["corrupt"], line["ok"]) == ("log", "none", 1, 2)
        assert line["problems"] == [{"file": "t2.flac", "user": "p2", "verdict": "corrupt",
                                     "stage": "flac", "detail": "boom"}]

    def test_enforce_clean_album_stages(self, s, monkeypatch, staged):
        s.validate_audio = "enforce"
        _verdicts(s, monkeypatch)
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True
        assert _log_lines(s)[0]["problems"] == []


class TestEnforceRejection:
    def test_rejects_rolls_back_deletes_and_charges_only_the_bad_peer(
            self, s, monkeypatch, staged, tmp_path):
        s.validate_audio = "enforce"
        s.enable_download_blocklist = True
        s.max_peer_download_failures = 3
        s.max_user_corruptions = 3
        _verdicts(s, monkeypatch, bad={"t2.flac"})
        album, folder = staged
        failed = []
        _rm, ok = s.move_files_to_import_folder(album, str(folder), failed)
        assert ok is False
        assert album["validation_rejected"] is True
        assert len(failed) == 1
        # Every tracked file deleted -- p1's good tracks included.
        assert not any((tmp_path / "SrcFolder" / f"t{i}.flac").exists() for i in range(3))
        assert not folder.exists()
        # p2: one ordinary per-album failure (grace), not the full threshold.
        assert s.is_album_user_blocked(s.download_blocklist, 1, "p2", 3) is False
        assert s.download_blocklist  # but it WAS charged
        assert "p1" not in json.dumps(s.download_blocklist)
        assert list(s.user_corruptions) == ["p2"]
        assert _log_lines(s)[0]["action"] == "rejected"

    def test_two_bad_files_from_one_peer_are_one_strike(self, s, monkeypatch, staged):
        s.validate_audio = "enforce"
        _verdicts(s, monkeypatch, bad={"t0.flac", "t1.flac"})
        album, folder = staged
        s.move_files_to_import_folder(album, str(folder), [])
        assert len(s.user_corruptions["p1"]) == 1

    @pytest.mark.parametrize("verdict", ["unknown", "warning"])
    def test_unknown_and_warning_never_reject(self, s, monkeypatch, staged, verdict):
        s.validate_audio = "enforce"
        _verdicts(s, monkeypatch, bad={"t2.flac"}, verdict=verdict)
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True
        assert s.user_corruptions == {}

    def test_corrupt_file_without_username_still_rejects(self, s, monkeypatch, staged):
        # Review Focus 5: older grab entries carry no username.
        s.validate_audio = "enforce"
        s.enable_download_blocklist = True
        _verdicts(s, monkeypatch, bad={"t2.flac"})
        album, folder = staged
        for f in album["files"]:
            f.pop("username")
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is False
        assert s.download_blocklist == {}
        assert s.user_corruptions == {}

    def test_beets_consumed_files_are_not_checked(self, s, monkeypatch, staged, tmp_path):
        s.validate_audio = "enforce"
        s.use_beets = True
        seen = _verdicts(s, monkeypatch)
        album, folder = staged
        album["beets_import_started"] = True
        os.remove(tmp_path / "SrcFolder" / "t0.flac")
        s.move_files_to_import_folder(album, str(folder), [], recovering=True)
        assert "t0.flac" not in [os.path.basename(p) for p in seen[0]]


class TestValidationLog:
    def test_log_write_failure_changes_nothing(self, s, monkeypatch, staged, tmp_path):
        s.validate_audio = "log"
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("x")
        s.beets_config_dir = str(blocker)  # makedirs/open will fail
        _verdicts(s, monkeypatch, bad={"t2.flac"})
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True


class TestNeverRaises:
    """Final review #3: validation is telemetry in log mode and a verdict only
    on `corrupt`; an unexpected failure anywhere in it must not escape, leave
    files staged, or change the album's outcome."""

    @pytest.mark.parametrize("mode", ["log", "enforce"])
    def test_checker_exception_lets_the_album_through(self, s, monkeypatch, staged, mode):
        s.validate_audio = mode

        def boom(paths, timeout):
            raise RuntimeError("checker bug")

        monkeypatch.setattr(s.audio_check, "check_files", boom)
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True

    def test_unencodable_log_line_changes_nothing(self, s, monkeypatch, staged):
        # A surrogate-escaped filename (undecodable bytes on disk) cannot be
        # written as UTF-8 with ensure_ascii=False: UnicodeEncodeError, not OSError.
        s.validate_audio = "log"

        def fake(paths, timeout):
            return [FileResult(p.replace("t2", "t2\udcff"), "corrupt" if "t2" in p else "ok",
                               "flac", "boom") for p in paths]

        monkeypatch.setattr(s.audio_check, "check_files", fake)
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is True

    def test_charging_failure_still_rejects(self, s, monkeypatch, staged):
        s.validate_audio = "enforce"
        _verdicts(s, monkeypatch, bad={"t2.flac"})

        def boom(*a, **k):
            raise RuntimeError("tally bug")

        monkeypatch.setattr(s, "record_corrupt_peers", boom)
        album, folder = staged
        assert s.move_files_to_import_folder(album, str(folder), [])[1] is False
        assert album["validation_rejected"] is True


class TestOutcome:
    def test_rejected_album_is_recorded_corrupt(self, s, monkeypatch, staged):
        s.validate_audio = "enforce"
        _verdicts(s, monkeypatch, bad={"t2.flac"})
        recorded = []
        monkeypatch.setattr(s, "stats_record_grab", lambda ad, outcome: recorded.append(outcome))
        monkeypatch.setattr(s, "delete_from_wanted",
                            lambda *a, **k: pytest.fail("a rejected album stays wanted"))
        album, _folder = staged
        s.process_completed_album(album, [])
        assert recorded == ["corrupt"]

    def test_other_staging_failures_stay_download_failed(self, s, monkeypatch, staged, tmp_path):
        s.validate_audio = "enforce"
        _verdicts(s, monkeypatch)
        recorded = []
        monkeypatch.setattr(s, "stats_record_grab", lambda ad, outcome: recorded.append(outcome))
        album, _folder = staged
        os.remove(tmp_path / "SrcFolder" / "t1.flac")   # source missing -> rollback
        s.process_completed_album(album, [])
        assert recorded == ["download_failed"]
