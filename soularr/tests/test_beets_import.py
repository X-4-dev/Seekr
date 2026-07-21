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


def _cmd_folders(cmd):
    """The staging folders a fake `beet import` invocation was handed.

    The wrapper builds ["beet", "import", "-q", "-l", <log>, *folders] and may pass
    several folders in one call (group-commit batching), so everything after the
    `-l <log>` pair is a folder.
    """
    return cmd[cmd.index("-l") + 2:]


def _empty(folder):
    """Simulate beets' `move: yes` on a confident match: audio leaves staging."""
    for root, _dirs, names in os.walk(folder):
        for n in names:
            if n.endswith(".flac"):
                os.remove(os.path.join(root, n))


def _fake_run(*, returncode=0, stdout="", stderr="", empties=False, raises=None):
    """Build a fake subprocess.run. Records the last call on `.calls`.

    empties=True simulates a confident beets import (move: yes) by deleting the
    audio from EVERY staging folder in the call; empties=False leaves it (a skip).
    raises, when set, is raised instead of returning (for timeout /
    FileNotFoundError paths).
    """
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if raises is not None:
            raise raises
        if empties:
            for folder in _cmd_folders(cmd):
                _empty(folder)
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
            for folder in _cmd_folders(cmd):
                _empty(folder)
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


class TestBatching:
    """Group-commit batching: albums whose import threads are waiting on the beets
    lock are coalesced into ONE `beet import` call, so the per-process startup cost
    (interpreter + plugin imports) is paid once for the group instead of per album."""

    @staticmethod
    def _run_all(s, folders):
        """Import every folder on its own thread; returns {folder_name: outcome}."""
        import threading

        out = {}
        lock = threading.Lock()

        def go(f):
            r = s.beets_import_album(str(f))
            with lock:
                out[f.name] = r

        threads = [threading.Thread(target=go, args=(f,)) for f in folders]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in threads), "an import thread never finished"
        return out

    @staticmethod
    def _gate(s, monkeypatch, on_call):
        """Patch subprocess.run with a recording fake driven by `on_call(cmd)`."""
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return on_call(cmd) or SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(s.subprocess, "run", run)
        return calls

    def test_waiting_albums_are_coalesced_into_one_invocation(self, s, tmp_path, monkeypatch):
        import threading

        first_started = threading.Event()
        release = threading.Event()
        f1 = _make_staging(tmp_path, name="A - One (2020)")
        f2 = _make_staging(tmp_path, name="B - Two (2020)")
        f3 = _make_staging(tmp_path, name="C - Three (2020)")

        def on_call(cmd):
            if not first_started.is_set():
                first_started.set()
                # Hold the beets lock so f2 and f3 pile up behind it.
                release.wait(5)
            for folder in _cmd_folders(cmd):
                _empty(folder)

        calls = self._gate(s, monkeypatch, on_call)

        t1 = threading.Thread(target=lambda: s.beets_import_album(str(f1)))
        t1.start()
        assert first_started.wait(5)
        rest = [threading.Thread(target=lambda f=f: s.beets_import_album(str(f)))
                for f in (f2, f3)]
        for t in rest:
            t.start()
        # Wait until both are queued behind the running import before releasing it,
        # so the coalescing is deterministic rather than timing-dependent.
        deadline = threading.Event()
        while len(s.beets_import._batch_queue) < 2:
            deadline.wait(0.01)
        release.set()
        for t in [t1] + rest:
            t.join(timeout=10)

        assert len(calls) == 2, "the two waiting albums should share one `beet` run"
        assert _cmd_folders(calls[0]) == [str(f1)]
        assert sorted(_cmd_folders(calls[1])) == sorted([str(f2), str(f3)])

    def test_batched_albums_are_classified_individually(self, s, tmp_path, monkeypatch):
        # One album matches, the other is skipped, in the SAME `beet` run: each must
        # get its own outcome from its own staging folder.
        good = _make_staging(tmp_path, name="Good - Album (2020)")
        skipped = _make_staging(tmp_path, name="Skip - Album (2020)")
        monkeypatch.setattr(s.beets_import, "BEETS_BATCH_MAX", 8)

        def on_call(cmd):
            for folder in _cmd_folders(cmd):
                if folder == str(good):
                    _empty(folder)

        self._gate(s, monkeypatch, on_call)
        out = self._run_all(s, [good, skipped])
        assert out["Good - Album (2020)"] == "imported"
        assert out["Skip - Album (2020)"] == "needs_review"

    def test_batch_size_is_capped(self, s, tmp_path, monkeypatch):
        import threading

        monkeypatch.setattr(s.beets_import, "BEETS_BATCH_MAX", 2)
        first_started = threading.Event()
        release = threading.Event()
        folders = [_make_staging(tmp_path, name=f"A{i} - Album (2020)") for i in range(5)]

        def on_call(cmd):
            if not first_started.is_set():
                first_started.set()
                release.wait(5)
            for folder in _cmd_folders(cmd):
                _empty(folder)

        calls = self._gate(s, monkeypatch, on_call)
        t0 = threading.Thread(target=lambda: s.beets_import_album(str(folders[0])))
        t0.start()
        assert first_started.wait(5)
        rest = [threading.Thread(target=lambda f=f: s.beets_import_album(str(f)))
                for f in folders[1:]]
        for t in rest:
            t.start()
        waiter = threading.Event()
        while len(s.beets_import._batch_queue) < 4:
            waiter.wait(0.01)
        release.set()
        for t in [t0] + rest:
            t.join(timeout=10)

        assert all(len(_cmd_folders(c)) <= 2 for c in calls)
        # Every album still got imported despite the cap forcing several runs.
        assert sorted(f for c in calls for f in _cmd_folders(c)) == \
            sorted(str(f) for f in folders)

    def test_failed_batch_retries_each_album_individually(self, s, tmp_path, monkeypatch):
        # `beet` exits non-zero if ANY album in the run errored — the healthy albums
        # in that batch must not be failed with it.
        import threading

        first_started = threading.Event()
        release = threading.Event()
        f1 = _make_staging(tmp_path, name="A - One (2020)")
        f2 = _make_staging(tmp_path, name="B - Two (2020)")
        f3 = _make_staging(tmp_path, name="C - Bad (2020)")

        def on_call(cmd):
            folders = _cmd_folders(cmd)
            if not first_started.is_set():
                first_started.set()
                release.wait(5)
                _empty(folders[0])
                return None
            if len(folders) > 1:
                # The batched run: f2 imports, then f3 errors and beets bails out.
                _empty(str(f2))
                return SimpleNamespace(returncode=1, stdout="", stderr="bad album")
            # Individual retry.
            if folders == [str(f3)]:
                return SimpleNamespace(returncode=1, stdout="", stderr="bad album")
            _empty(folders[0])
            return None

        calls = self._gate(s, monkeypatch, on_call)
        results = {}
        errors = {}

        def go(f):
            try:
                results[f.name] = s.beets_import_album(str(f))
            except RuntimeError as exc:
                errors[f.name] = exc

        t1 = threading.Thread(target=go, args=(f1,))
        t1.start()
        assert first_started.wait(5)
        rest = [threading.Thread(target=go, args=(f,)) for f in (f2, f3)]
        for t in rest:
            t.start()
        waiter = threading.Event()
        while len(s.beets_import._batch_queue) < 2:
            waiter.wait(0.01)
        release.set()
        for t in [t1] + rest:
            t.join(timeout=10)

        assert results["A - One (2020)"] == "imported"
        # f2 was imported by the failed batch; its individual retry is a no-op
        # (nothing left in staging) rather than a re-invocation.
        assert results["B - Two (2020)"] == "imported"
        assert "C - Bad (2020)" in errors and "exit 1" in str(errors["C - Bad (2020)"])
        assert [str(f2)] not in [_cmd_folders(c) for c in calls], \
            "an already-emptied folder should not be re-invoked on the fallback"

    def test_beet_missing_fails_whole_batch_without_retry(self, s, tmp_path, monkeypatch):
        # A missing `beet` binary is about the invocation, not any one album:
        # retrying each individually would just repeat the same error N times.
        f1 = _make_staging(tmp_path, name="A - One (2020)")
        f2 = _make_staging(tmp_path, name="B - Two (2020)")
        calls = self._gate(s, monkeypatch, lambda cmd: (_ for _ in ()).throw(FileNotFoundError()))
        errors = []

        def go(f):
            try:
                s.beets_import_album(str(f))
            except RuntimeError as exc:
                errors.append(str(exc))

        import threading
        threads = [threading.Thread(target=go, args=(f,)) for f in (f1, f2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert len(errors) == 2
        assert all("not installed" in e for e in errors)
        # One invocation per batch — never a per-album retry storm.
        assert len(calls) <= 2

    def test_batch_timeout_scales_but_is_capped(self, s, tmp_path, monkeypatch):
        # A hung `beet` holds the import lock for the whole timeout — nothing else
        # imports — and fails every album in the batch together, so the linear
        # scaling has to be bounded.
        import threading

        monkeypatch.setattr(s.beets_import, "BEETS_BATCH_MAX", 8)
        monkeypatch.setattr(s.beets_import, "BEET_IMPORT_TIMEOUT", 900)
        monkeypatch.setattr(s.beets_import, "BEET_BATCH_TIMEOUT_MAX", 3600)
        first_started = threading.Event()
        release = threading.Event()
        folders = [_make_staging(tmp_path, name=f"A{i} - Album (2020)") for i in range(6)]
        timeouts = []

        def run(cmd, **kwargs):
            timeouts.append((len(_cmd_folders(cmd)), kwargs["timeout"]))
            if not first_started.is_set():
                first_started.set()
                release.wait(5)
            for folder in _cmd_folders(cmd):
                _empty(folder)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(s.subprocess, "run", run)
        t0 = threading.Thread(target=lambda: s.beets_import_album(str(folders[0])))
        t0.start()
        assert first_started.wait(5)
        rest = [threading.Thread(target=lambda f=f: s.beets_import_album(str(f)))
                for f in folders[1:]]
        for t in rest:
            t.start()
        waiter = threading.Event()
        while len(s.beets_import._batch_queue) < 5:
            waiter.wait(0.01)
        release.set()
        for t in [t0] + rest:
            t.join(timeout=10)

        by_size = dict(timeouts)
        assert by_size[1] == 900          # a lone album keeps the per-album budget
        assert by_size[5] == 3600         # 5 * 900 = 4500 would exceed the cap
        assert all(v <= 3600 for v in by_size.values())

    def test_queue_is_drained_after_every_import(self, s, tmp_path, monkeypatch):
        # A leaked queue entry would be re-imported by the next album's batch.
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(folder)) == "imported"
        assert s.beets_import._batch_queue == []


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
