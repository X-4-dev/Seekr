"""Tests for the optional beets import backend (beets_import.py).

The real `beet` CLI is never invoked: soularr.subprocess.run is patched with a fake
that records the call and simulates beets' effect on the staging folder (emptying it
on a confident match, leaving the audio in place on a skip). Outcome classification
keys off whether audio remains, so these fakes fully exercise the wrapper.
"""
import os
from types import SimpleNamespace

import pytest


def _make_staging(tmp_path, name="Artist - Album (2020)", audio="01 Song.flac"):
    folder = tmp_path / name
    folder.mkdir()
    (folder / audio).write_text("audio-bytes")
    return folder


def _fake_run(*, returncode=0, stdout="", stderr="", empties=False, raises=None):
    """Build a fake subprocess.run. Records the last call on `.calls`.

    empties=True simulates a confident beets import (move: yes) by deleting the
    audio from the staging folder; empties=False leaves it (a skip). raises, when
    set, is raised instead of returning (for timeout / FileNotFoundError paths).
    """
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if raises is not None:
            raise raises
        if empties:
            folder = cmd[-1]
            for root, _dirs, names in os.walk(folder):
                for n in names:
                    if n.endswith(".flac"):
                        os.remove(os.path.join(root, n))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    run.calls = calls
    return run


class TestBeetsImportAlbum:
    def test_confident_match_returns_imported(self, s, tmp_path, monkeypatch):
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(folder)) == "imported"

    def test_skip_returns_needs_review(self, s, tmp_path, monkeypatch):
        folder = _make_staging(tmp_path)
        fake = _fake_run(empties=False)
        monkeypatch.setattr(s.subprocess, "run", fake)
        assert s.beets_import_album(str(folder)) == "needs_review"
        # audio is left in place for the caller to park
        assert (folder / "01 Song.flac").exists()

    def test_passes_beetsdir_env_and_command(self, s, tmp_path, monkeypatch):
        folder = _make_staging(tmp_path)
        s.beets_config_dir = "/custom/beets"
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(folder))
        cmd, kwargs = fake.calls[0]
        # -q for quiet, -l <log> so each parked album's reason (skip/duplicate/error)
        # is recorded to the needs-review log in the beets config dir, then the folder.
        assert cmd[:3] == ["beet", "import", "-q"]
        assert cmd[-1] == str(folder)
        assert "-l" in cmd
        assert cmd[cmd.index("-l") + 1] == os.path.join("/custom/beets", "needs_review.log")
        assert kwargs["env"]["BEETSDIR"] == "/custom/beets"
        assert kwargs["timeout"] == s.BEET_IMPORT_TIMEOUT

    def test_nonzero_exit_raises(self, s, tmp_path, monkeypatch):
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(
            s.subprocess, "run",
            _fake_run(returncode=1, stderr="beets exploded"),
        )
        with pytest.raises(RuntimeError, match="exit 1"):
            s.beets_import_album(str(folder))

    def test_timeout_raises(self, s, tmp_path, monkeypatch):
        folder = _make_staging(tmp_path)
        exc = s.subprocess.TimeoutExpired(cmd="beet", timeout=1)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(raises=exc))
        with pytest.raises(RuntimeError, match="timed out"):
            s.beets_import_album(str(folder))

    def test_beet_not_found_raises(self, s, tmp_path, monkeypatch):
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(
            s.subprocess, "run", _fake_run(raises=FileNotFoundError()),
        )
        with pytest.raises(RuntimeError, match="not installed"):
            s.beets_import_album(str(folder))


class TestRecoveryIdempotency:
    def test_missing_folder_is_imported_without_invoking_beets(self, s, tmp_path, monkeypatch):
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        assert s.beets_import_album(str(tmp_path / "gone")) == "imported"
        assert fake.calls == []  # beets never invoked on a vanished folder

    def test_no_audio_left_is_imported_without_invoking_beets(self, s, tmp_path, monkeypatch):
        folder = tmp_path / "Artist - Album"
        folder.mkdir()
        (folder / "cover.jpg").write_text("art")  # non-audio leftover only
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        assert s.beets_import_album(str(folder)) == "imported"
        assert fake.calls == []


class TestEnsureBeetsConfig:
    def _seed(self, s, tmp_path, monkeypatch, content="directory: /processed\n"):
        seed = tmp_path / "image_config.yaml"
        seed.write_text(content)
        monkeypatch.setattr(s.beets_import, "_IMAGE_BEETS_CONFIG", str(seed))
        return seed

    def test_seeds_when_missing(self, s, tmp_path, monkeypatch):
        self._seed(s, tmp_path, monkeypatch, content="directory: /processed\n")
        cfgdir = tmp_path / "beetsdir"  # does not exist yet
        s._ensure_beets_config(str(cfgdir))
        assert (cfgdir / "config.yaml").read_text() == "directory: /processed\n"

    def test_never_overwrites_existing(self, s, tmp_path, monkeypatch):
        self._seed(s, tmp_path, monkeypatch, content="image-default\n")
        cfgdir = tmp_path / "beetsdir"
        cfgdir.mkdir()
        (cfgdir / "config.yaml").write_text("operator-edited\n")
        s._ensure_beets_config(str(cfgdir))
        # operator edits are preserved — the image seed is not copied over them
        assert (cfgdir / "config.yaml").read_text() == "operator-edited\n"

    def test_noop_without_image_seed(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s.beets_import, "_IMAGE_BEETS_CONFIG", str(tmp_path / "absent.yaml"))
        cfgdir = tmp_path / "beetsdir"
        s._ensure_beets_config(str(cfgdir))
        assert not cfgdir.exists()  # nothing created, no crash

    def test_import_seeds_config_dir_before_invoking(self, s, tmp_path, monkeypatch):
        # The real call path seeds the config dir the wrapper points `beet` at, even
        # when it differs from wherever run.sh seeded BEETSDIR.
        self._seed(s, tmp_path, monkeypatch, content="directory: /processed\n")
        cfgdir = tmp_path / "unseeded_beetsdir"
        s.beets_config_dir = str(cfgdir)
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(folder)) == "imported"
        assert (cfgdir / "config.yaml").exists()


class TestConcurrency:
    def test_concurrent_imports_are_serialized(self, s, tmp_path, monkeypatch):
        # One SQLite library + one import log are shared by every beets run, and the
        # monitor launches one import thread per completed album — two threads must
        # never have `beet` running at the same time (observed concurrency stays 1).
        import threading

        f1 = _make_staging(tmp_path, name="A - One (2020)")
        f2 = _make_staging(tmp_path, name="B - Two (2020)")
        state = {"active": 0, "max": 0}
        guard = threading.Lock()

        def run(cmd, **kwargs):
            with guard:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            # Real wait (time.sleep is no-opped by conftest) to hold the "beet is
            # running" window open long enough for the other thread to overlap if
            # nothing serialises them.
            threading.Event().wait(0.05)
            for root, _dirs, names in os.walk(cmd[-1]):
                for n in names:
                    if n.endswith(".flac"):
                        os.remove(os.path.join(root, n))
            with guard:
                state["active"] -= 1
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(s.subprocess, "run", run)
        results = []
        threads = [
            threading.Thread(target=lambda f=f: results.append(s.beets_import_album(str(f))))
            for f in (f1, f2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(results) == ["imported", "imported"]
        assert state["max"] == 1


class TestReviewQueueSnapshot:
    def test_unconfigured(self, s):
        assert s.review_queue_snapshot(None) == {"configured": False, "albums": []}
        assert s.review_queue_snapshot("") == {"configured": False, "albums": []}

    def test_missing_dir_is_empty_queue(self, s, tmp_path):
        snap = s.review_queue_snapshot(str(tmp_path / "gone"))
        assert snap == {"configured": True, "albums": []}

    def test_lists_folders_with_counts_newest_first(self, s, tmp_path):
        import time

        old = tmp_path / "Old - Album (1999)"
        old.mkdir()
        (old / "01.flac").write_text("aaaa")   # audio, 4 bytes
        (old / "cover.jpg").write_text("bb")   # non-audio, 2 bytes
        new = tmp_path / "New - Album (2024)"
        new.mkdir()
        (new / "Disk 1").mkdir()
        (new / "Disk 1" / "01.mp3").write_text("cccccc")  # nested audio, 6 bytes
        (tmp_path / "stray.txt").write_text("x")  # top-level file: not an album
        past = time.time() - 3600
        os.utime(old, (past, past))

        snap = s.review_queue_snapshot(str(tmp_path))
        assert snap["configured"] is True
        assert [a["folder"] for a in snap["albums"]] == \
            ["New - Album (2024)", "Old - Album (1999)"]
        newer, older = snap["albums"]
        assert newer["files"] == 1
        assert newer["audio_files"] == 1
        assert newer["bytes"] == 6
        assert older["files"] == 2
        assert older["audio_files"] == 1
        assert older["bytes"] == 6
        # parked_at uses the stats TS format so UIs render it like recorded_at.
        assert older["parked_at"] and "T" in older["parked_at"]


class TestAudioDetection:
    def test_detects_nested_audio(self, s, tmp_path):
        (tmp_path / "Disk 1").mkdir()
        (tmp_path / "Disk 1" / "t.mp3").write_text("x")
        assert s._audio_files_present(str(tmp_path)) is True

    def test_ignores_non_audio(self, s, tmp_path):
        (tmp_path / "notes.txt").write_text("x")
        (tmp_path / "cover.jpg").write_text("x")
        assert s._audio_files_present(str(tmp_path)) is False
