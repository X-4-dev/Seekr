"""Tests for the optional beets import backend (beets_import.py).

The real `beet` CLI is never invoked: soularr.subprocess.run is patched with a fake
that records the call and simulates beets' effect on the staging folder (emptying it
on a confident match, leaving the audio in place on a skip). Outcome classification
keys off whether audio remains, so these fakes fully exercise the wrapper.
"""
import os
import sys
import time
import threading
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


def _fake_run(*, returncode=0, stdout="", stderr="", empties=False, raises=None,
              log_tags=None, discard_tags=None):
    """Build a fake subprocess.run. Records the last call on `.calls`.

    empties=True simulates a confident beets import (move: yes) by deleting the
    audio from EVERY staging folder in the call; empties=False leaves it (a skip).
    raises, when set, is raised instead of returning (for timeout /
    FileNotFoundError paths).

    log_tags maps a staging folder's BASENAME to the tag beets would append to the
    `-l` log for it ("skip", "duplicate-keep", ...). beets writes a session banner
    plus one line per unimported album, and appends to a log that survives across
    runs — both of which the wrapper's tag parsing has to cope with.

    discard_tags is the exact counterpart against the `discard_weak` plugin's own
    log: it maps a staging folder's BASENAME to the tag that plugin would append
    for it ("distance", "track_count", or a "would-" dry-run variant). Written
    BEFORE the empties step, because the real plugin logs only after it has
    disposed of the folder.
    """
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if raises is not None:
            raise raises
        if log_tags:
            log = cmd[cmd.index("-l") + 1]
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("import started Sun Jul 26 22:57:59 2026\n")
                for folder in _cmd_folders(cmd):
                    tag = log_tags.get(os.path.basename(folder))
                    if tag:
                        fh.write(f"{tag} {folder}\n")
        if discard_tags:
            import soularr as _s
            log = _s.discarded_log_path()
            os.makedirs(os.path.dirname(log), exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                for folder in _cmd_folders(cmd):
                    tag = discard_tags.get(os.path.basename(folder))
                    if tag:
                        fh.write(f"{tag} {folder}\n")
        if empties:
            for folder in _cmd_folders(cmd):
                _empty(folder)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    run.calls = calls
    return run


def _raises(exc):
    """A stand-in callable that always raises, for patching os.rename/shutil.move."""
    def fail(*args, **kwargs):
        raise exc
    return fail


@pytest.fixture(autouse=True)
def _skip_verdict_preflight(monkeypatch):
    """The preflights are memoized per process, so their one subprocess each
    would land in whichever test ran first. Disable them by default;
    TestVerdictPreflight and TestDiscardPreflight re-enable explicitly."""
    import soularr
    monkeypatch.setattr(soularr.beets_import, "_verdict_preflight_done", True)
    monkeypatch.setattr(soularr.beets_import, "_discard_preflight_done", True)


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
        # -c <overlay> always leads now (it pins the library; see
        # TestLibraryIsPinned), then -q for quiet and -l <log> so each parked
        # album's reason (skip/duplicate/error) is recorded to the needs-review log
        # in the beets config dir, then the folder.
        assert cmd[:2] == ["beet", "-c"]
        assert cmd[3:5] == ["import", "-q"]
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


class TestDuplicateOutcome:
    """beets skips an album already in the library rather than importing it twice
    (quiet mode answers its own duplicate prompt with "Skip new"), and says so ONLY
    in the `-l` log — the staging folder looks exactly like a weak-match skip. These
    cover splitting the two apart so a duplicate isn't parked as a metadata problem.
    """

    def test_duplicate_tag_returns_duplicate(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path)
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            log_tags={folder.name: "duplicate-keep"}))
        assert s.beets_import_album(str(folder)) == "duplicate"
        # Audio is left in place either way — the caller relocates it.
        assert (folder / "01 Song.flac").exists()

    def test_skip_tag_returns_needs_review(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path)
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            log_tags={folder.name: "skip"}))
        assert s.beets_import_album(str(folder)) == "needs_review"

    def test_only_the_lines_this_run_appended_are_read(self, s, tmp_path, monkeypatch):
        # The log is append-only and never pruned, so the same album can appear in
        # it from a previous run with a different outcome. Reading the whole file
        # would resurrect that stale tag.
        s.beets_config_dir = str(tmp_path)
        folder = _make_staging(tmp_path)
        (tmp_path / "needs_review.log").write_text(
            f"duplicate-keep {folder}\n", encoding="utf-8")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            log_tags={folder.name: "skip"}))
        assert s.beets_import_album(str(folder)) == "needs_review"

    def test_an_unsizeable_log_reads_no_tags_rather_than_a_stale_one(
            self, s, tmp_path, monkeypatch):
        # _log_size marks where THIS run's lines begin. When it can't be read, a 0
        # offset would read the whole append-only log and apply the previous run's
        # "duplicate-keep" as today's verdict — diverting the album to
        # duplicates_dir, where an operator never reviews it. No tag is the safe
        # answer; the album is parked for review as it would be with no log at all.
        s.beets_config_dir = str(tmp_path)
        folder = _make_staging(tmp_path)
        # An earlier run parked this album as an already-in-library duplicate.
        (tmp_path / "needs_review.log").write_text(
            f"duplicate-keep {folder}\n", encoding="utf-8")

        real_getsize = os.path.getsize

        def unsizeable(path):
            if str(path).endswith("needs_review.log"):
                raise OSError("EIO")
            return real_getsize(path)

        monkeypatch.setattr(s.os.path, "getsize", unsizeable)
        # This run leaves the album in staging and logs no line of its own for it
        # (beets stops walking at an error), so nothing overwrites the stale tag.
        monkeypatch.setattr(s.subprocess, "run", _fake_run())
        assert s.beets_import_album(str(folder)) == "needs_review"

    def test_an_untagged_album_in_a_tagged_run_is_needs_review(self, s, tmp_path, monkeypatch):
        # beets stops walking at an error, so an album can be left in staging with
        # no line of its own. Absent evidence of a duplicate, it needs review.
        s.beets_config_dir = str(tmp_path)
        folder = _make_staging(tmp_path)
        other = _make_staging(tmp_path, name="Other - Album (2021)")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            log_tags={other.name: "duplicate-keep"}))
        assert s.beets_import_album(str(folder)) == "needs_review"

    def test_an_unreadable_log_falls_back_to_needs_review(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path / "nonexistent")
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run())
        assert s.beets_import_album(str(folder)) == "needs_review"

    def test_an_imported_album_is_never_reported_duplicate(self, s, tmp_path, monkeypatch):
        # "duplicate-replace" means beets removed the old copy and imported this
        # one. The staging folder is empty, which is the import signal, and the tag
        # must not override it.
        s.beets_config_dir = str(tmp_path)
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            empties=True, log_tags={folder.name: "duplicate-replace"}))
        assert s.beets_import_album(str(folder)) == "imported"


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
    def _wait_for_queue(s, n, timeout=5):
        """Block until `n` imports are waiting on the beets lock.

        Makes coalescing deterministic instead of timing-dependent. Bounded, so a
        regression that stops entries reaching the queue FAILS the test rather than
        hanging pytest forever.
        """
        waiter = threading.Event()
        deadline = time.monotonic() + timeout
        while len(s.beets_import._batch_queue) < n:
            assert time.monotonic() < deadline, (
                f"only {len(s.beets_import._batch_queue)} of {n} import(s) reached "
                f"the batch queue"
            )
            waiter.wait(0.01)

    @staticmethod
    def _gate(s, monkeypatch, on_call):
        """Patch subprocess.run with a recording fake driven by `on_call(cmd)`."""
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return on_call(cmd) or SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(s.subprocess, "run", run)
        return calls

    def _drive_coalesced(self, s, monkeypatch, held, queued, on_call):
        """
        Hold `held` inside a fake `beet`, queue `queued` behind the lock, release.

        Guarantees the queued albums are all waiting before the lock frees, so
        whether they coalesce is determined by the implementation rather than by
        thread timing. Returns (calls, outcomes, errors).
        """
        first_started = threading.Event()
        release = threading.Event()

        def gated(cmd):
            if not first_started.is_set():
                first_started.set()
                release.wait(5)
            return on_call(cmd)

        calls = self._gate(s, monkeypatch, gated)
        outcomes, errors = {}, {}

        def go(folder):
            try:
                outcomes[folder.name] = s.beets_import_album(str(folder))
            except RuntimeError as exc:
                errors[folder.name] = exc

        t0 = threading.Thread(target=go, args=(held,))
        t0.start()
        assert first_started.wait(5), "the held import never reached `beet`"
        rest = [threading.Thread(target=go, args=(f,)) for f in queued]
        for t in rest:
            t.start()
        self._wait_for_queue(s, len(queued))
        release.set()
        for t in [t0] + rest:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in [t0] + rest), "an import thread hung"
        return calls, outcomes, errors

    def test_waiting_albums_are_coalesced_into_one_invocation(self, s, tmp_path, monkeypatch):
        f1 = _make_staging(tmp_path, name="A - One (2020)")
        f2 = _make_staging(tmp_path, name="B - Two (2020)")
        f3 = _make_staging(tmp_path, name="C - Three (2020)")

        def on_call(cmd):
            for folder in _cmd_folders(cmd):
                _empty(folder)

        calls, out, errors = self._drive_coalesced(
            s, monkeypatch, f1, [f2, f3], on_call)
        assert not errors
        assert len(calls) == 2, "the two waiting albums should share one `beet` run"
        assert _cmd_folders(calls[0]) == [str(f1)]
        assert sorted(_cmd_folders(calls[1])) == sorted([str(f2), str(f3)])
        assert set(out.values()) == {"imported"}

    def test_batched_albums_are_classified_individually(self, s, tmp_path, monkeypatch):
        # One album matches, the other is skipped, in the SAME `beet` run: each must
        # get its own outcome from its own staging folder.
        held = _make_staging(tmp_path, name="Held - Album (2020)")
        good = _make_staging(tmp_path, name="Good - Album (2020)")
        skipped = _make_staging(tmp_path, name="Skip - Album (2020)")
        monkeypatch.setattr(s.beets_import, "BEETS_BATCH_MAX", 8)

        def on_call(cmd):
            for folder in _cmd_folders(cmd):
                if folder != str(skipped):
                    _empty(folder)

        calls, out, errors = self._drive_coalesced(
            s, monkeypatch, held, [good, skipped], on_call)
        assert not errors
        # The premise the outcomes are testing: both albums really were in ONE run.
        assert sorted(_cmd_folders(calls[1])) == sorted([str(good), str(skipped)])
        assert out["Good - Album (2020)"] == "imported"
        assert out["Skip - Album (2020)"] == "needs_review"

    def test_batched_albums_get_their_own_log_tag(self, s, tmp_path, monkeypatch):
        # A duplicate and a weak match left in staging by the SAME `beet` run look
        # identical on disk; only the log tells them apart, and each album must read
        # its OWN line out of the chunk that run appended.
        s.beets_config_dir = str(tmp_path)
        held = _make_staging(tmp_path, name="Held - Album (2020)")
        dupe = _make_staging(tmp_path, name="Dupe - Album (2020)")
        weak = _make_staging(tmp_path, name="Weak - Album (2020)")
        monkeypatch.setattr(s.beets_import, "BEETS_BATCH_MAX", 8)
        tags = {"Dupe - Album (2020)": "duplicate-keep", "Weak - Album (2020)": "skip"}

        def on_call(cmd):
            log = cmd[cmd.index("-l") + 1]
            with open(log, "a", encoding="utf-8") as fh:
                for folder in _cmd_folders(cmd):
                    tag = tags.get(os.path.basename(folder))
                    if tag:
                        fh.write(f"{tag} {folder}\n")
                    else:
                        _empty(folder)

        calls, out, errors = self._drive_coalesced(
            s, monkeypatch, held, [dupe, weak], on_call)
        assert not errors
        assert sorted(_cmd_folders(calls[1])) == sorted([str(dupe), str(weak)])
        assert out["Dupe - Album (2020)"] == "duplicate"
        assert out["Weak - Album (2020)"] == "needs_review"

    def test_batch_size_is_capped(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s.beets_import, "BEETS_BATCH_MAX", 2)
        folders = [_make_staging(tmp_path, name=f"A{i} - Album (2020)") for i in range(5)]

        def on_call(cmd):
            for folder in _cmd_folders(cmd):
                _empty(folder)

        calls, out, errors = self._drive_coalesced(
            s, monkeypatch, folders[0], folders[1:], on_call)
        assert not errors

        sizes = [len(_cmd_folders(c)) for c in calls]
        assert max(sizes) == 2, f"cap not applied or never reached: {sizes}"
        # 4 albums waiting with a cap of 2 must take more than one run, and must not
        # degenerate into one run per album (which would pass a `<= 2` check alone).
        assert sizes.count(2) == 2, f"expected two full batches of 2, got {sizes}"
        # Every album still got imported despite the cap forcing several runs.
        assert sorted(f for c in calls for f in _cmd_folders(c)) == \
            sorted(str(f) for f in folders)
        assert set(out.values()) == {"imported"}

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
            if len(folders) > 1:
                # The batched run: f2 imports, then f3 errors and beets bails out.
                _empty(str(f2))
                return SimpleNamespace(returncode=1, stdout="", stderr="bad album")
            # Individual retry.
            if folders == [str(f3)]:
                return SimpleNamespace(returncode=1, stdout="", stderr="bad album")
            _empty(folders[0])
            return None

        calls, results, errors = self._drive_coalesced(
            s, monkeypatch, f1, [f2, f3], on_call)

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

        threads = [threading.Thread(target=go, args=(f,)) for f in (f1, f2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert len(errors) == 2
        assert all("not installed" in e for e in errors)
        # One invocation per batch — never a per-album retry storm.
        assert len(calls) <= 2

    def test_batch_timeout_budget(self, s, tmp_path, monkeypatch):
        # A hung `beet` holds the import lock for the whole timeout — nothing else
        # imports — and fails every album in the batch together, so the linear
        # scaling has to be bounded.
        monkeypatch.setattr(s.beets_import, "BEET_IMPORT_TIMEOUT", 900)
        monkeypatch.setattr(s.beets_import, "BEET_BATCH_TIMEOUT_MAX", 3600)
        seen = []

        def run(cmd, **kwargs):
            seen.append(kwargs["timeout"])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(s.subprocess, "run", run)
        def pending(*folders):
            return [s.beets_import._PendingImport(f) for f in folders]

        s.beets_import._invoke_beets(pending("/a"), "/cfg")
        s.beets_import._invoke_beets(pending("/a", "/b"), "/cfg")
        s.beets_import._invoke_beets(pending(*[f"/{i}" for i in range(8)]), "/cfg")
        # A caller-supplied budget caps it further (the shared fallback deadline).
        s.beets_import._invoke_beets(pending("/a"), "/cfg", budget=120)
        assert seen == [900, 1800, 3600, 120]

    def test_failed_batch_retries_share_one_deadline(self, s, tmp_path, monkeypatch):
        # The per-album retries run sequentially and still hold the beets lock, so
        # giving each a fresh BEET_IMPORT_TIMEOUT would let a batch hold it for
        # BEETS_BATCH_MAX * BEET_IMPORT_TIMEOUT — far past BEET_BATCH_TIMEOUT_MAX,
        # the exact wedge that cap exists to bound.
        monkeypatch.setattr(s.beets_import, "BEET_IMPORT_TIMEOUT", 900)
        monkeypatch.setattr(s.beets_import, "BEET_BATCH_TIMEOUT_MAX", 1000)
        entries = [s.beets_import._PendingImport(str(_make_staging(
            tmp_path, name=f"A{i} - Album (2020)"))) for i in range(4)]
        budgets = []
        clock = {"t": 10_000.0}
        monkeypatch.setattr(s.time, "time", lambda: clock["t"])

        def run(cmd, **kwargs):
            budgets.append(kwargs["timeout"])
            if len(_cmd_folders(cmd)) > 1:
                return SimpleNamespace(returncode=1, stdout="", stderr="bad")
            clock["t"] += 400          # each retry burns 400s of the shared deadline
            return SimpleNamespace(returncode=1, stdout="", stderr="bad")

        monkeypatch.setattr(s.subprocess, "run", run)
        s.beets_import._run_beets_batch(entries, "/cfg")

        assert all(e.done.is_set() for e in entries)
        # The batch itself gets the full cap, then each retry draws down the SAME
        # 1000s deadline (still capped per-album at BEET_IMPORT_TIMEOUT), as each
        # burns 400s: 1000 left -> 900 (per-album cap bites), 600, 200.
        assert budgets == [1000, 900, 600, 200]
        # The last album has no budget left: failed unattempted rather than
        # extending the lock hold. Without the shared deadline it would have been
        # handed another 900s, and the four together would have run to 4x900.
        # Each retry's timeout is clamped to what remains, so no retry can run past
        # the deadline and the fallback's total lock hold stays inside it.
        assert entries[3].error is not None
        assert "deadline" in str(entries[3].error)

    def test_queue_is_drained_after_every_import(self, s, tmp_path, monkeypatch):
        # A leaked queue entry would be re-imported by the next album's batch.
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(folder)) == "imported"
        assert s.beets_import._batch_queue == []


class TestReviewQueueSnapshot:
    def test_unconfigured(self, s):
        empty = {"configured": False, "albums": [], "total": 0}
        assert s.review_queue_snapshot(None) == empty
        assert s.review_queue_snapshot("") == empty

    def test_missing_dir_is_empty_queue(self, s, tmp_path):
        snap = s.review_queue_snapshot(str(tmp_path / "gone"))
        assert snap == {"configured": True, "albums": [], "total": 0}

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
        # The queue depth, whether or not the list itself is truncated.
        assert snap["total"] == 2

    def test_limit_truncates_the_list_but_not_the_total(self, s, tmp_path):
        # The Import activity page pages through this queue, and the Downloader
        # panel renders a "Needs review" COUNT from the same payload. Truncating
        # the list without reporting the true depth would silently cap that
        # counter at the limit.
        import time

        for i in range(5):
            folder = tmp_path / f"Artist {i} - Album"
            folder.mkdir()
            (folder / "01.flac").write_text("x")
            past = time.time() - (10 - i) * 60   # folder 4 is newest
            os.utime(folder, (past, past))

        snap = s.review_queue_snapshot(str(tmp_path), limit=2)
        assert snap["total"] == 5
        assert [a["folder"] for a in snap["albums"]] ==             ["Artist 4 - Album", "Artist 3 - Album"]

    def test_truncated_folders_are_never_walked(self, s, tmp_path, monkeypatch):
        # Costing the walk is the reason the limit exists: a review folder holds
        # a whole album, and os.walk over thousands of them runs on every 60s
        # poll of every stack.
        import time

        for i in range(5):
            folder = tmp_path / f"Artist {i} - Album"
            folder.mkdir()
            (folder / "01.flac").write_text("x")
            past = time.time() - (10 - i) * 60
            os.utime(folder, (past, past))

        walked = []
        real_walk = s.os.walk
        monkeypatch.setattr(s.os, "walk",
                            lambda top, *a, **k: (walked.append(top), real_walk(top, *a, **k))[1])
        s.review_queue_snapshot(str(tmp_path), limit=2)
        assert len(walked) == 2

    def test_no_limit_lists_the_whole_queue(self, s, tmp_path):
        for i in range(5):
            (tmp_path / f"Artist {i} - Album").mkdir()
        snap = s.review_queue_snapshot(str(tmp_path))
        assert snap["total"] == 5
        assert len(snap["albums"]) == 5


class TestAudioDetection:
    def test_detects_nested_audio(self, s, tmp_path):
        (tmp_path / "Disk 1").mkdir()
        (tmp_path / "Disk 1" / "t.mp3").write_text("x")
        assert s._audio_files_present(str(tmp_path)) is True

    def test_ignores_non_audio(self, s, tmp_path):
        (tmp_path / "notes.txt").write_text("x")
        (tmp_path / "cover.jpg").write_text("x")
        assert s._audio_files_present(str(tmp_path)) is False


class TestVerdictPreflight:
    """`beet config -d` prints a top-level `soularr_verdict:` key if and only if
    the plugin actually loaded (a plugin's `config.add` defaults show up in the
    dumped config). That makes it a functional check, not a guess at the plugins
    list — which is what we want, because a plugin named but not importable would
    otherwise read as enabled."""

    def _reset(self, s, monkeypatch):
        # The preflight is memoized to one subprocess per process lifetime.
        monkeypatch.setattr(s.beets_import, "_verdict_preflight_done", False)

    def test_warns_when_the_plugin_is_not_loaded(self, s, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(
            s.subprocess, "run",
            _fake_run(stdout="plugins:\n- musicbrainz\nlibrary: /data/x.db\n"),
        )
        with caplog.at_level("WARNING"):
            s.verdict_preflight("/data/beets")
        assert "soularr_verdict" in caplog.text
        assert "pluginpath" in caplog.text

    def test_silent_when_the_plugin_is_loaded(self, s, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(
            s.subprocess, "run",
            _fake_run(stdout="soularr_verdict:\n    candidates: 3\n"),
        )
        with caplog.at_level("WARNING"):
            s.verdict_preflight("/data/beets")
        assert "soularr_verdict" not in caplog.text

    def test_runs_at_most_once_per_process(self, s, monkeypatch):
        self._reset(s, monkeypatch)
        fake = _fake_run(stdout="soularr_verdict:\n")
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.verdict_preflight("/data/beets")
        s.verdict_preflight("/data/beets")
        assert len(fake.calls) == 1

    def test_swallows_a_beet_failure(self, s, monkeypatch):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(
            s.subprocess, "run", _fake_run(raises=FileNotFoundError()),
        )
        s.verdict_preflight("/data/beets")  # must not raise

    def test_passes_beetsdir_to_beet_config(self, s, monkeypatch):
        self._reset(s, monkeypatch)
        fake = _fake_run(stdout="soularr_verdict:\n")
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.verdict_preflight("/custom/beets")
        cmd, kwargs = fake.calls[0]
        assert cmd == ["beet", "config", "-d"]
        assert kwargs["env"]["BEETSDIR"] == "/custom/beets"

    def test_beets_import_album_runs_the_preflight(self, s, tmp_path, monkeypatch):
        # The integration point itself: beets_import_album must call
        # verdict_preflight (beside _ensure_beets_config), not just have it sitting
        # unused. The autouse _skip_verdict_preflight fixture disables the preflight
        # for every OTHER test in this file so it can't pollute their call-count
        # assertions; this test explicitly re-enables it to prove the wiring exists.
        self._reset(s, monkeypatch)
        folder = _make_staging(tmp_path)
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(folder))
        assert ["beet", "config", "-d"] in [cmd for cmd, _kwargs in fake.calls]


class TestAtomicPublish:
    """beets writes into a staging root; finished albums are RENAMED into place.

    beets does not publish an album atomically: ImportTask.manipulate_files is a
    plain per-item move loop, so the destination directory is created by the first
    track and stays partially populated until the last one lands. Anything reading
    that directory -- the PN pipeline walks it as a beets inbox, one directory per
    album -- can collect half an album, and did: two batches three minutes apart
    each took one track of the same two-track single.

    Every album is staged under its OWN wrapper directory, named for its beets
    album id (see TestStagingDirectoryOverride). That is what makes two albums
    whose names sanitize together separable: without the wrapper they merge inside
    the staging root exactly as they used to merge in the destination, and no later
    step can tell whose tracks are whose. With it, the clash surfaces at publish
    time as "destination exists" -- a whole-folder condition _relocate_album_folder
    already parks as `Album (2)`.

    The wrapper is discarded on the way out: the path BELOW it is beets' own, and
    is preserved exactly, so an operator's `paths` template still decides what the
    published folders are called.
    """

    def _tree(self, root):
        return sorted(
            os.path.relpath(os.path.join(dp, n), root).replace(os.sep, "/")
            for dp, _d, ns in os.walk(root) for n in ns
        )

    def _stage(self, staging, wrapper, relpath, *files):
        d = staging / wrapper
        for part in relpath.split("/"):
            d = d / part
        d.mkdir(parents=True)
        for name in files:
            (d / name).write_text(name)
        return d

    def test_a_finished_album_is_moved_into_the_destination(self, s, tmp_path):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album", "01 Song.flac")
        dest.mkdir()

        assert s.publish_staged_albums(str(staging), str(dest)) == 1
        assert self._tree(dest) == ["Artist/Album/01 Song.flac"]
        # The wrapper is scaffolding, not content: left behind it accumulates one
        # dead directory per album imported, forever.
        assert self._tree(staging) == []
        assert not (staging / "1").exists()

    def test_several_albums_in_one_run_all_publish(self, s, tmp_path):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "A/One", "t.flac")
        self._stage(staging, "2", "A/Two", "t.flac")
        self._stage(staging, "3", "B/Three", "t.flac")
        dest.mkdir()

        assert s.publish_staged_albums(str(staging), str(dest)) == 3
        assert self._tree(dest) == ["A/One/t.flac", "A/Two/t.flac", "B/Three/t.flac"]

    def test_two_albums_that_sanitize_alike_are_kept_apart(self, s, tmp_path):
        # THE within-batch collision, and the reason for the wrapper. Two releases
        # in ONE beets run whose names reduce to the same folder. Before the
        # wrapper they merged in staging and published as a single directory
        # holding both releases' tracks, silently. Now the second is parked
        # beside the first and both survive intact.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album", "ext.flac", "dub.flac")
        self._stage(staging, "2", "Artist/Album", "radio.flac")
        dest.mkdir()

        assert s.publish_staged_albums(str(staging), str(dest)) == 2
        assert self._tree(dest) == [
            "Artist/Album (2)/radio.flac",
            "Artist/Album/dub.flac",
            "Artist/Album/ext.flac",
        ]

    def test_an_existing_destination_is_parked_alongside_not_merged(self, s, tmp_path):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album", "new.flac")
        (dest / "Artist" / "Album").mkdir(parents=True)
        (dest / "Artist" / "Album" / "old.flac").write_text("old")

        assert s.publish_staged_albums(str(staging), str(dest)) == 1
        assert self._tree(dest) == ["Artist/Album (2)/new.flac", "Artist/Album/old.flac"]

    def test_the_album_directory_is_moved_whole_not_its_disc_folders(self, s, tmp_path):
        # A template that puts discs in subdirectories must still publish ONE
        # album directory. Moving CD1 and CD2 separately would split the release
        # across two destinations and hand the reader two half-albums.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album/CD1", "a.flac")
        self._stage(staging, "1", "Artist/Album/CD2", "b.flac")
        dest.mkdir()

        assert s.publish_staged_albums(str(staging), str(dest)) == 1
        assert self._tree(dest) == ["Artist/Album/CD1/a.flac", "Artist/Album/CD2/b.flac"]

    def test_a_single_disc_under_a_subfolder_moves_the_ALBUM_not_the_disc(self, s, tmp_path):
        # A template that puts discs below the album ($album/$disc/$track) leaves
        # the album directory holding exactly one subdirectory and no files. A
        # descent that only stops at "files or a branch" runs straight past the
        # album into the disc folder and moves THAT -- which places the files
        # correctly but makes the unit of atomicity the disc, not the release.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album/01", "a.flac", "b.flac")
        dest.mkdir()

        assert s.publish_staged_albums(str(staging), str(dest)) == 1
        assert self._tree(dest) == ["Artist/Album/01/a.flac", "Artist/Album/01/b.flac"]

    def test_a_single_disc_album_still_collides_as_a_whole_album(self, s, tmp_path):
        # And this is why it matters. If the disc folder is the unit, a colliding
        # release is parked as `Album/01 (2)` -- INSIDE the occupant's album
        # directory. Two different releases would then share one Artist/Album
        # folder, which is precisely the bug the wrapper exists to prevent, coming
        # back through a template shape.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album/01", "old.flac")
        dest.mkdir()
        assert s.publish_staged_albums(str(staging), str(dest)) == 1

        self._stage(staging, "2", "Artist/Album/01", "new.flac")
        assert s.publish_staged_albums(str(staging), str(dest)) == 1
        assert self._tree(dest) == ["Artist/Album (2)/01/new.flac",
                                    "Artist/Album/01/old.flac"]

    def test_a_flat_template_publishes_at_its_own_depth(self, s, tmp_path):
        # The path below the wrapper is beets' own and is preserved verbatim, so a
        # one-level template is published one level deep, not forced into
        # Artist/Album.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "7", "Album Only", "t.flac")
        dest.mkdir()

        assert s.publish_staged_albums(str(staging), str(dest)) == 1
        assert self._tree(dest) == ["Album Only/t.flac"]

    def test_it_refuses_when_the_roots_cannot_be_renamed_between(self, s, tmp_path, monkeypatch):
        # A cross-mount move is not a rename: shutil falls back to copy-then-
        # delete, which re-opens the very window this exists to close. Refusing is
        # correct -- the album stays in staging and nothing ships half-written.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album", "t.flac")
        dest.mkdir()
        monkeypatch.setattr(s.beets_import, "_rename_works", lambda a, b: False)

        assert s.publish_staged_albums(str(staging), str(dest)) == 0
        assert self._tree(dest) == []
        assert self._tree(staging) == ["1/Artist/Album/t.flac"]

    def test_the_probe_is_a_real_rename_not_a_device_comparison(self, s, tmp_path):
        # MEASURED, and the reason this is a probe at all: two separate Docker
        # bind mounts of sibling host directories report the SAME st_dev, and
        # os.rename between them still fails with EXDEV. A device comparison
        # therefore says "fine" for a layout where renaming is impossible -- and
        # the fallback it green-lights is a silent copy. Only attempting the
        # operation answers the question.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        staging.mkdir()
        dest.mkdir()
        assert s.beets_import._rename_works(str(staging), str(dest)) is True
        # It cleans up after itself: no probe residue in either root.
        assert os.listdir(staging) == []
        assert os.listdir(dest) == []

    def test_the_probe_says_no_when_rename_raises_exdev(self, s, tmp_path, monkeypatch):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        staging.mkdir()
        dest.mkdir()
        monkeypatch.setattr(s.beets_import.os, "rename",
                            _raises(OSError(18, "Cross-device link")))
        assert s.beets_import._rename_works(str(staging), str(dest)) is False
        assert os.listdir(staging) == []

    def test_an_album_is_never_copied_only_renamed(self, s, tmp_path, monkeypatch):
        # If the album move ever fell back to a copy, the window this whole
        # mechanism exists to close would be back -- silently, since a copy
        # succeeds. The publish must use os.rename and fail rather than copy.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album", "t.flac")
        dest.mkdir()
        monkeypatch.setattr(s.beets_import, "_rename_works", lambda a, b: True)
        # Only os.rename is broken. shutil.move is left WORKING on purpose: it
        # falls back to copytree when rename fails, so if the publish path used it
        # the album would arrive in the destination and this test would fail. A
        # raising stand-in would have been swallowed by the relocator's except.
        monkeypatch.setattr(s.beets_import.os, "rename",
                            _raises(OSError(18, "Cross-device link")))

        assert s.publish_staged_albums(str(staging), str(dest)) == 0
        assert self._tree(dest) == []
        assert self._tree(staging) == ["1/Artist/Album/t.flac"]

    def test_an_album_that_cannot_move_stays_in_staging(self, s, tmp_path, monkeypatch):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        self._stage(staging, "1", "Artist/Album", "t.flac")
        dest.mkdir()
        monkeypatch.setattr(s, "_relocate_album_folder",
                            lambda src, d, purpose, **kwargs: None)

        assert s.publish_staged_albums(str(staging), str(dest)) == 0
        assert self._tree(staging) == ["1/Artist/Album/t.flac"]

    def test_an_empty_or_missing_staging_root_is_a_no_op(self, s, tmp_path):
        dest = tmp_path / "processed"
        dest.mkdir()
        assert s.publish_staged_albums(str(tmp_path / "absent"), str(dest)) == 0
        (tmp_path / "empty").mkdir()
        assert s.publish_staged_albums(str(tmp_path / "empty"), str(dest)) == 0


class TestPublishRunsAfterEveryImport:
    """The sweep has to run on the import path, or nothing ever leaves staging."""

    def _beets_that_files_into_staging(self, s, staging, returncode=0):
        """A fake `beet` that behaves like the real one: consumes the input folder
        and writes the album into `directory:` (here, the staging root), beneath
        the per-album wrapper the overlay's `paths` put in front of the template."""
        def run(cmd, **kwargs):
            for folder in _cmd_folders(cmd):
                _empty(folder)
            album = os.path.join(str(staging), "1", "Artist", "Album")
            os.makedirs(album, exist_ok=True)
            with open(os.path.join(album, "01 Song.flac"), "w") as fh:
                fh.write("audio")
            return SimpleNamespace(returncode=returncode, stdout="", stderr="")
        return run

    def test_an_imported_album_reaches_processed_dir(self, s, tmp_path, monkeypatch):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        staging.mkdir()
        dest.mkdir()
        s.beets_staging_dir = str(staging)
        s.processed_dir = str(dest)
        s.beets_config_dir = str(tmp_path / "beetsdir")
        monkeypatch.setattr(s.subprocess, "run", self._beets_that_files_into_staging(s, staging))

        assert s.beets_import_album(str(_make_staging(tmp_path))) == "imported"
        assert (dest / "Artist" / "Album" / "01 Song.flac").exists()
        assert not (staging / "Artist").exists()

    def test_a_failed_run_still_publishes_what_beets_did_finish(self, s, tmp_path, monkeypatch):
        # `beet` exits non-zero if ANY album in the run errored and stops walking
        # there, so albums it already moved are complete. Stranding them in staging
        # would hide finished albums behind one bad one.
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        staging.mkdir()
        dest.mkdir()
        s.beets_staging_dir = str(staging)
        s.processed_dir = str(dest)
        s.beets_config_dir = str(tmp_path / "beetsdir")
        monkeypatch.setattr(s.subprocess, "run",
                            self._beets_that_files_into_staging(s, staging, returncode=1))

        # The album still fails for its caller -- that is unchanged and correct.
        # What must NOT happen is the finished work being stranded in staging.
        with pytest.raises(RuntimeError):
            s.beets_import_album(str(_make_staging(tmp_path)))
        assert (dest / "Artist" / "Album" / "01 Song.flac").exists()


class TestLibraryFollowsThePublish:
    """Renaming the album is invisible to beets unless we tell it.

    beets stores each item's path RELATIVE to `directory:` when the file sits
    under it. During a staged import that is the STAGING root, while every later
    `beet` invocation resolves the same value against `directory:` in config.yaml
    -- the destination. So an unfixed row does not merely go stale, it resolves to
    <destination>/<album id>/..., with the staging wrapper baked in, which is
    nowhere at all. `beet update` REMOVES items whose files are missing.
    """

    def _library(self, tmp_path, rows, artpath=None):
        """A minimal beets-shaped library DB: BLOB paths, one album."""
        import sqlite3

        db = tmp_path / "lib.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, album_id INTEGER, path BLOB)")
        conn.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, artpath BLOB)")
        for i, (album_id, path) in enumerate(rows, 1):
            conn.execute("INSERT INTO items (id, album_id, path) VALUES (?, ?, ?)",
                         (i, album_id, path))
        conn.execute("INSERT INTO albums (id, artpath) VALUES (?, ?)", (1, artpath))
        conn.commit()
        conn.close()
        (tmp_path / "beetsdir").mkdir(exist_ok=True)
        (tmp_path / "beetsdir" / "config.yaml").write_text(
            'library: "%s"\n' % str(db).replace("\\", "/"), encoding="utf-8")
        return db

    def _paths(self, db):
        import sqlite3

        conn = sqlite3.connect(str(db))
        try:
            return [r[0] for r in conn.execute("SELECT path FROM items ORDER BY id")]
        finally:
            conn.close()

    def _publish(self, s, tmp_path, wrapper="1"):
        staging, dest = tmp_path / "staging", tmp_path / "processed"
        album = staging / wrapper / "Artist" / "Album"
        album.mkdir(parents=True)
        (album / "01 Song.flac").write_text("audio")
        dest.mkdir(exist_ok=True)
        s.beets_config_dir = str(tmp_path / "beetsdir")
        return s.publish_staged_albums(str(staging), str(dest))

    def test_a_relative_path_is_rebased_on_the_destination(self, s, tmp_path):
        # The production shape: stored relative to the staging root, so the
        # wrapper has to come OUT or it reappears under the destination.
        db = self._library(tmp_path, [(1, b"1/Artist/Album/01 Song.flac")])
        assert self._publish(s, tmp_path) == 1
        assert self._paths(db) == [b"Artist/Album/01 Song.flac"]

    def test_an_absolute_path_is_rewritten_whole(self, s, tmp_path):
        old = os.path.join(str(tmp_path), "staging", "1", "Artist", "Album", "01 Song.flac")
        db = self._library(tmp_path, [(1, os.fsencode(old))])
        assert self._publish(s, tmp_path) == 1
        expected = os.fsencode(
            os.path.join(str(tmp_path), "processed", "Artist", "Album", "01 Song.flac"))
        assert self._paths(db) == [expected]

    def test_album_art_follows_too(self, s, tmp_path):
        import sqlite3

        db = self._library(tmp_path, [(1, b"1/Artist/Album/01 Song.flac")],
                           artpath=b"1/Artist/Album/cover.jpg")
        assert self._publish(s, tmp_path) == 1
        conn = sqlite3.connect(str(db))
        try:
            assert conn.execute("SELECT artpath FROM albums WHERE id = 1").fetchone()[0] \
                == b"Artist/Album/cover.jpg"
        finally:
            conn.close()

    def test_another_albums_rows_are_untouched(self, s, tmp_path):
        db = self._library(tmp_path, [(1, b"1/Artist/Album/01 Song.flac"),
                                      (2, b"2/Other/Thing/01 Other.flac")])
        assert self._publish(s, tmp_path) == 1
        assert self._paths(db) == [b"Artist/Album/01 Song.flac",
                                   b"2/Other/Thing/01 Other.flac"]

    def test_a_wrapper_that_is_not_an_album_id_is_reported(self, s, tmp_path, caplog):
        # Publishing still happens -- the files are what matter -- but a library
        # left pointing at nothing must not be silent.
        self._library(tmp_path, [(1, b"1/Artist/Album/01 Song.flac")])
        with caplog.at_level("WARNING"):
            assert self._publish(s, tmp_path, wrapper="not-an-id") == 1
        assert "not an album id" in caplog.text

    def test_a_broken_library_does_not_fail_the_publish(self, s, tmp_path, caplog):
        # The files have already moved by this point; refusing to finish would
        # strand a published album halfway.
        (tmp_path / "beetsdir").mkdir()
        (tmp_path / "beetsdir" / "config.yaml").write_text(
            'library: "%s"\n' % str(tmp_path / "absent.db").replace("\\", "/"),
            encoding="utf-8")
        with caplog.at_level("WARNING"):
            assert self._publish(s, tmp_path) == 1
        assert (tmp_path / "processed" / "Artist" / "Album" / "01 Song.flac").exists()
        assert "beet update" in caplog.text


class TestStagingDirectoryOverride:
    """Soularr owns the staging path at invocation time, not via config.yaml.

    /data/beets/config.yaml is seeded once and never updated by a rebuild, so a
    setting that has to be there for correctness would be absent on every existing
    deploy. `beet -c` layers an overlay over the seeded config, which is the same
    reasoning that already puts `-l` on the command line.
    """

    def test_the_overlay_points_beets_at_the_staging_root(self, s, tmp_path, monkeypatch):
        s.beets_staging_dir = str(tmp_path / "staging")
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        folder = _make_staging(tmp_path)
        s.beets_import_album(str(folder))

        cmd = fake.calls[0][0]
        assert "-c" in cmd
        overlay = cmd[cmd.index("-c") + 1]
        assert str(tmp_path / "staging").replace("\\", "/") in open(overlay, encoding="utf-8").read()

    def test_the_overlay_carries_only_the_library_when_nothing_else_needs_one(
            self, s, tmp_path, monkeypatch):
        # There is always an overlay now, because the library is always pinned --
        # but with neither staging nor a MusicBrainz host configured it must say
        # nothing else, leaving the rest of the operator's config untouched.
        s.beets_staging_dir = None
        s.musicbrainz_host = ""
        s.beets_config_dir = str(tmp_path / "beetsdir")
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(_make_staging(tmp_path)))

        cmd = fake.calls[0][0]
        text = open(cmd[cmd.index("-c") + 1], encoding="utf-8").read()
        assert text.strip() == 'library: "/data/musiclibrary.db"'


class TestMusicBrainzHostOverride:
    """Point beets at the local mirror's forwarder, via the RUN-TIME overlay.

    /data/beets/config.yaml is seeded once and never updated by a rebuild, so a
    `host:` committed there would do nothing on every existing deploy -- the exact
    mechanism behind the silent-no-telemetry and 100%-park incidents.

    beets hard-pins rate_limit=1.0 and ignores `ratelimit`/`https` whenever host is
    literally "musicbrainz.org" (beetsplug/_utils/musicbrainz.py:597). Those keys
    only become live once the host is something else, which is what this does.
    """

    def _overlay_for(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(_make_staging(tmp_path)))
        cmd = fake.calls[0][0]
        assert "-c" in cmd, "an overlay must be written when a host is configured"
        return open(cmd[cmd.index("-c") + 1], encoding="utf-8").read()

    def test_overlay_written_even_without_staging(self, s, tmp_path, monkeypatch):
        # The host override must apply on installs that do NOT stage. Writing the
        # overlay only when staging is set would drop it silently on those.
        s.beets_staging_dir = None
        s.musicbrainz_host = "100.64.10.3:5001"
        text = self._overlay_for(s, tmp_path, monkeypatch)
        assert "musicbrainz:" in text
        assert "100.64.10.3:5001" in text

    def test_overlay_sets_https_off_and_the_ratelimit(self, s, tmp_path, monkeypatch):
        s.beets_staging_dir = None
        s.musicbrainz_host = "100.64.10.3:5001"
        s.musicbrainz_ratelimit = 4
        text = self._overlay_for(s, tmp_path, monkeypatch)
        assert "https: no" in text
        assert "ratelimit: 4" in text
        assert "ratelimit_interval: 1" in text

    def test_host_and_staging_coexist_in_one_overlay(self, s, tmp_path, monkeypatch):
        s.beets_staging_dir = str(tmp_path / "staging")
        s.musicbrainz_host = "100.64.10.3:5001"
        text = self._overlay_for(s, tmp_path, monkeypatch)
        assert "musicbrainz:" in text
        assert "directory:" in text
        assert str(tmp_path / "staging").replace("\\", "/") in text

    def test_the_overlay_stays_valid_yaml_with_every_block_present(
            self, s, tmp_path, monkeypatch):
        # Three blocks are concatenated by hand from three writers. `musicbrainz:`
        # is a nested mapping, so a mis-indented key after it would either parse as
        # one of its members or not parse at all -- and beets would route at
        # musicbrainz.org, or file into the wrong library, while everything still
        # looked configured. The review overlay has the same assertion.
        import yaml

        s.beets_staging_dir = str(tmp_path / "staging")
        s.musicbrainz_host = "100.64.10.3:5001"
        parsed = yaml.safe_load(self._overlay_for(s, tmp_path, monkeypatch))
        assert parsed["library"] == "/data/musiclibrary.db"
        assert parsed["musicbrainz"]["host"] == "100.64.10.3:5001"
        assert parsed["musicbrainz"]["https"] is False
        assert parsed["directory"] == str(tmp_path / "staging").replace("\\", "/")
        assert parsed["paths"]["default"].startswith("$album_id/")

    def test_overlay_does_not_touch_search_limit(self, s, tmp_path, monkeypatch):
        # search_limit changes which candidates beets considers, so it changes
        # MATCH decisions. Raising it is SS9 follow-on work that needs verdict
        # telemetry to justify, not a side effect of a routing change.
        s.beets_staging_dir = None
        s.musicbrainz_host = "100.64.10.3:5001"
        text = self._overlay_for(s, tmp_path, monkeypatch)
        assert "search_limit" not in text


class TestLibraryIsPinned:
    """Both `beet` callers must resolve the SAME library, whatever the live config
    says.

    beets falls back to `<BEETSDIR>/library.db` -- silently, with no warning --
    whenever the user config is missing or has no `library:` key (confuse adds it
    with optional=True and skips it via os.path.isfile, which is also False when
    the stat itself fails). Neither the daemon nor `import-missing` pinned it, so
    both would have imported into a second, empty library that Seekr's scan never
    reads, while appearing to work. Observed for real: a full disk produced
    `database file /data/beets/library.db cannot not be opened: disk I/O error`,
    where the configured library is /data/musiclibrary.db.
    """

    def test_the_daemon_overlay_pins_the_library(self, s, tmp_path, monkeypatch):
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        s.beets_staging_dir = None
        s.musicbrainz_host = ""
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(_make_staging(tmp_path)))
        cmd = fake.calls[0][0]
        assert "-c" in cmd, "an overlay must be written even with nothing else to say"
        text = open(cmd[cmd.index("-c") + 1], encoding="utf-8").read()
        assert "library:" in text
        assert "/data/musiclibrary.db" in text

    def test_the_pinned_library_follows_an_operators_own_config(self, s, tmp_path,
                                                                monkeypatch):
        # Pinning must not override a library the operator deliberately relocated;
        # it exists to stop the SILENT default, not to impose the image's value.
        config_dir = tmp_path / "beetsdir"
        config_dir.mkdir()
        (config_dir / "config.yaml").write_text(
            "library: /mnt/elsewhere/mine.db\n", encoding="utf-8")
        s.beets_config_dir = str(config_dir)
        s.beets_staging_dir = None
        fake = _fake_run(empties=True)
        monkeypatch.setattr(s.subprocess, "run", fake)
        s.beets_import_album(str(_make_staging(tmp_path)))
        cmd = fake.calls[0][0]
        text = open(cmd[cmd.index("-c") + 1], encoding="utf-8").read()
        assert "/mnt/elsewhere/mine.db" in text
        assert "/data/musiclibrary.db" not in text


class TestConfigDrift:
    """/data/beets/config.yaml is seeded ONCE and never updated by an image
    rebuild, so a long-lived deploy silently runs a config the image stopped
    shipping years of changes ago. That has already cost two investigations: a
    stale `plugins:` list meant 0 candidates for every album (a 100% park rate
    that looked like a matcher bug), and a config predating soularr_verdict
    recorded no telemetry at all while appearing to work.

    The config is DELIBERATELY operator-editable, so a difference is not by
    itself a fault. Only drift that breaks something silently is reported:
    something the image ships that the live config lacks, or a load-bearing
    setting whose value changed. An operator ADDING a plugin or a key is their
    business and must stay quiet, or the warning gets ignored."""

    def test_no_drift_when_the_live_config_matches_the_image(self, s):
        cfg = {"directory": "/processed", "plugins": "scrub musicbrainz",
               "import": {"move": True, "write": True, "quiet": True,
                          "quiet_fallback": "skip"}}
        assert s.compare_beets_config(cfg, dict(cfg)) == []

    def test_reports_a_live_config_with_no_library_key(self, s):
        # The overlay now pins the library, so this can no longer misfile an
        # import -- but a config that has lost `library:` has lost something, and
        # the operator should hear about it once rather than discovering it from
        # a beets error naming a path they never configured.
        image = {"library": "/data/musiclibrary.db"}
        drift = s.compare_beets_config(image, {"directory": "/processed"})
        assert any("library" in d for d in drift), drift

    def test_an_operators_own_library_path_is_not_drift(self, s):
        # Relocating the library is a legitimate edit. Only its ABSENCE is the
        # silent failure, so a different value must stay quiet or the warning
        # becomes noise nobody reads.
        image = {"library": "/data/musiclibrary.db"}
        live = {"library": "/mnt/elsewhere/mine.db"}
        assert s.compare_beets_config(image, live) == []

    def test_reports_a_plugin_the_live_config_never_gained(self, s):
        image = {"plugins": "scrub musicbrainz duplicates soularr_verdict"}
        live = {"plugins": "scrub musicbrainz"}
        drift = s.compare_beets_config(image, live)
        assert len(drift) == 1
        assert "soularr_verdict" in drift[0] and "duplicates" in drift[0]

    def test_ignores_a_plugin_the_operator_added(self, s):
        image = {"plugins": "scrub musicbrainz"}
        live = {"plugins": "scrub musicbrainz lastgenre"}
        assert s.compare_beets_config(image, live) == []

    def test_reads_a_plugins_list_as_well_as_a_string(self, s):
        # beets accepts both spellings; drift detection must not depend on which
        # one the operator's editor left behind.
        image = {"plugins": ["scrub", "soularr_verdict"]}
        live = {"plugins": "scrub"}
        drift = s.compare_beets_config(image, live)
        assert len(drift) == 1 and "soularr_verdict" in drift[0]

    def test_reports_a_changed_load_bearing_import_setting(self, s):
        image = {"import": {"write": True}}
        live = {"import": {"write": False}}
        drift = s.compare_beets_config(image, live)
        assert len(drift) == 1
        assert "import.write" in drift[0]
        assert "True" in drift[0] and "False" in drift[0]

    def test_reports_a_load_bearing_setting_the_live_config_lost(self, s):
        # An absent key does not read as "off" -- it falls back to a beets
        # default that may differ, which is exactly the silent part.
        image = {"import": {"quiet_fallback": "skip"}}
        live = {"import": {}}
        drift = s.compare_beets_config(image, live)
        assert len(drift) == 1 and "quiet_fallback" in drift[0]

    def test_a_deploy_specific_directory_is_not_drift(self, s):
        # OBSERVED in the test environment: the image ships /processed and a
        # perfectly correct deploy uses /media/completed, so comparing `directory`
        # against the image warns on every install that is set up properly. A
        # warning that fires when nothing is wrong is one nobody reads -- which is
        # exactly how the two incidents this check exists for stayed invisible.
        drift = s.compare_beets_config({"directory": "/processed"},
                                       {"directory": "/media/completed"},
                                       processed_dir="/media/completed")
        assert drift == []

    def test_a_directory_that_disagrees_with_processed_dir_is_reported(self, s):
        # The invariant that DOES matter, and it is not "same as the image":
        # beets stores item paths relative to `directory`, so if this disagrees
        # with processed_dir every published path resolves somewhere that does not
        # exist -- and Soularr would publish albums beets then cannot find.
        drift = s.compare_beets_config({"directory": "/processed"},
                                       {"directory": "/elsewhere"},
                                       processed_dir="/media/completed")
        assert len(drift) == 1
        assert "/elsewhere" in drift[0] and "/media/completed" in drift[0]

    def test_the_directory_check_is_skipped_when_processed_dir_is_unknown(self, s):
        assert s.compare_beets_config({"directory": "/processed"},
                                      {"directory": "/elsewhere"},
                                      processed_dir=None) == []

    def test_ignores_keys_that_are_not_load_bearing(self, s):
        image = {"library": "/data/musiclibrary.db", "import": {"resume": False}}
        live = {"library": "/data/other.db", "import": {"resume": True},
                "discogs": {"user_token": "abc"}}
        assert s.compare_beets_config(image, live) == []


class TestConfigDriftPreflight:
    def _reset(self, s, monkeypatch):
        monkeypatch.setattr(s.beets_import, "_config_drift_preflight_done", False)

    def _configs(self, s, tmp_path, monkeypatch, image, live):
        seed = tmp_path / "image_config.yaml"
        seed.write_text(image)
        monkeypatch.setattr(s.beets_import, "_IMAGE_BEETS_CONFIG", str(seed))
        cfgdir = tmp_path / "beetsdir"
        cfgdir.mkdir()
        (cfgdir / "config.yaml").write_text(live)
        return str(cfgdir)

    def test_warns_naming_the_drifted_setting(self, s, tmp_path, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        cfgdir = self._configs(
            s, tmp_path, monkeypatch,
            image="plugins: scrub soularr_verdict\nimport:\n  write: yes\n",
            live="plugins: scrub\nimport:\n  write: no\n",
        )
        with caplog.at_level("WARNING"):
            s.config_drift_preflight(cfgdir)
        assert "soularr_verdict" in caplog.text
        assert "import.write" in caplog.text

    def test_silent_when_there_is_no_drift(self, s, tmp_path, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        same = "plugins: scrub\nimport:\n  write: yes\n"
        cfgdir = self._configs(s, tmp_path, monkeypatch, image=same, live=same)
        with caplog.at_level("WARNING"):
            s.config_drift_preflight(cfgdir)
        assert caplog.text == ""

    def test_runs_at_most_once_per_process(self, s, tmp_path, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        cfgdir = self._configs(
            s, tmp_path, monkeypatch,
            image="plugins: scrub soularr_verdict\n", live="plugins: scrub\n",
        )
        with caplog.at_level("WARNING"):
            s.config_drift_preflight(cfgdir)
            s.config_drift_preflight(cfgdir)
        assert caplog.text.count("soularr_verdict") == 1

    def test_says_nothing_when_a_config_is_missing(self, s, tmp_path, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(s.beets_import, "_IMAGE_BEETS_CONFIG", str(tmp_path / "absent.yaml"))
        with caplog.at_level("WARNING"):
            s.config_drift_preflight(str(tmp_path))  # no live config either
        assert caplog.text == ""

    def test_the_import_path_runs_the_check(self, s, tmp_path, monkeypatch):
        # A check nothing calls reports nothing. It rides the same entry point as
        # the verdict preflight: the first import of the process.
        self._reset(s, monkeypatch)
        calls = []
        # Patched on the package, not the module: `from beets_import import *`
        # binds a copy into soularr, and that is the name the import path calls.
        monkeypatch.setattr(s, "config_drift_preflight", lambda d: calls.append(d))
        s.beets_config_dir = str(tmp_path / "beetsdir")
        folder = _make_staging(tmp_path)
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(folder)) == "imported"
        assert calls == [str(tmp_path / "beetsdir")]

    def test_swallows_an_unparseable_config(self, s, tmp_path, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        cfgdir = self._configs(
            s, tmp_path, monkeypatch,
            image="plugins: scrub\n", live="plugins: [unclosed\n  : :\n",
        )
        with caplog.at_level("WARNING"):
            s.config_drift_preflight(cfgdir)  # must not raise
        assert "Traceback" not in caplog.text


class TestVerdictsLogPath:
    def test_sits_beside_the_needs_review_log(self, s, monkeypatch):
        monkeypatch.setattr(s, "beets_config_dir", "/data/beets")
        assert s.verdicts_log_path() == os.path.join("/data/beets", "verdicts.jsonl")

    def test_falls_back_when_unset(self, s, monkeypatch):
        monkeypatch.setattr(s, "beets_config_dir", None)
        assert s.verdicts_log_path() == os.path.join("/data/beets", "verdicts.jsonl")


class TestDiscardOverlay:
    def test_off_emits_nothing(self, s):
        s.discard_weak_matches = False
        assert s.discard_overlay_yaml() == ""

    def test_on_emits_an_enabled_block(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.beets_staging_dir = "/media/beets_staging"
        s.slskd_download_dir = "/downloads"
        out = s.discard_overlay_yaml()
        assert "discard_weak:\n" in out
        assert "  enabled: yes\n" in out
        assert "  max_distance: 0.85\n" in out
        assert "  no_candidates: park\n" in out
        assert "  track_count: discard\n" in out
        assert '  dest: "/discarded"\n' in out
        assert '    - "/downloads"\n' in out

    def test_beets_staging_dir_is_never_an_eligible_source(self, s):
        """beets_staging_dir holds albums beets imported SUCCESSFULLY, waiting
        to be published into processed_dir. Listing it as a source would make
        finished albums eligible for deletion."""
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.beets_staging_dir = "/media/beets_staging"
        s.slskd_download_dir = "/downloads"
        assert "/media/beets_staging" not in s.discard_overlay_yaml()

    def test_delete_discards_empties_dest(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.delete_discards = True
        assert '  dest: ""\n' in s.discard_overlay_yaml()

    def test_dry_run_is_carried(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.discard_dry_run = True
        assert "  dry_run: yes\n" in s.discard_overlay_yaml()

    def test_no_candidates_switch_is_carried(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.discard_no_candidates = True
        assert "  no_candidates: discard\n" in s.discard_overlay_yaml()

    def test_track_count_switch_is_carried(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.discard_track_count = False
        assert "  track_count: park\n" in s.discard_overlay_yaml()

    def test_path_check_is_off_by_default(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        out = s.discard_overlay_yaml()
        assert "  path_check: no\n" in out
        assert "  path_check_dry_run: yes\n" in out
        assert "  path_min_similarity: 0.8\n" in out

    def test_path_check_switches_are_carried(self, s):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.discard_path_check = True
        s.discard_path_check_dry_run = False
        s.discard_path_min_similarity = 0.9
        out = s.discard_overlay_yaml()
        assert "  path_check: yes\n" in out
        assert "  path_check_dry_run: no\n" in out
        assert "  path_min_similarity: 0.9\n" in out

    def test_overlay_file_carries_the_block(self, s, tmp_path):
        s.discard_weak_matches = True
        s.discard_dir = "/discarded"
        s.beets_staging_dir = str(tmp_path / "staging")
        path = s.beets_import._write_beets_overlay(
            str(tmp_path), s.beets_staging_dir)
        assert "discard_weak:" in open(path, encoding="utf-8").read()

    def test_overlay_file_omits_the_block_when_off(self, s, tmp_path):
        s.discard_weak_matches = False
        path = s.beets_import._write_beets_overlay(str(tmp_path), None)
        assert "discard_weak:" not in open(path, encoding="utf-8").read()


class TestDiscardedOutcome:
    def _staged(self, tmp_path):
        staging = tmp_path / "staging" / "8412" / "Artist - Album"
        staging.mkdir(parents=True)
        (staging / "01.flac").write_text("audio", encoding="utf-8")
        return staging

    def test_moved_away_album_with_a_log_line_is_discarded_not_imported(
            self, s, tmp_path, monkeypatch):
        """THE regression this whole task exists to prevent.

        beets_import_album infers "imported" from "no audio left in staging".
        A plugin that moved the folder away trips that inference, and the album
        is recorded as a successful import that never happened.
        """
        staging = self._staged(tmp_path)
        s.beets_config_dir = str(tmp_path / "beets")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            empties=True, discard_tags={"Artist - Album": "distance"}))
        assert s.beets_import_album(str(staging)) == "discarded"

    def test_moved_away_album_with_no_log_line_is_still_imported(
            self, s, tmp_path, monkeypatch):
        staging = self._staged(tmp_path)
        s.beets_config_dir = str(tmp_path / "beets")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(staging)) == "imported"

    def test_a_dry_run_line_does_not_make_it_discarded(
            self, s, tmp_path, monkeypatch):
        """A would- line means the plugin decided but disposed of nothing. The
        audio is still there, so this album parks."""
        staging = self._staged(tmp_path)
        s.beets_config_dir = str(tmp_path / "beets")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            empties=False, discard_tags={"Artist - Album": "would-distance"}))
        assert s.beets_import_album(str(staging)) == "needs_review"

    def test_a_line_from_an_earlier_run_is_not_read_as_this_run(
            self, s, tmp_path, monkeypatch):
        """The log is append-only and never pruned, so the same folder appears
        in it from earlier runs. Only bytes THIS run appended count."""
        staging = self._staged(tmp_path)
        s.beets_config_dir = str(tmp_path / "beets")
        os.makedirs(s.beets_config_dir, exist_ok=True)
        with open(s.discarded_log_path(), "w", encoding="utf-8") as fh:
            fh.write("distance %s\n" % staging)   # an EARLIER run's line
        monkeypatch.setattr(s.subprocess, "run", _fake_run(empties=True))
        assert s.beets_import_album(str(staging)) == "imported"

    def test_path_mismatch_class_is_carried_through(
            self, s, tmp_path, monkeypatch):
        staging = self._staged(tmp_path)
        s.beets_config_dir = str(tmp_path / "beets")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            empties=True, discard_tags={"Artist - Album": "path_mismatch"}))
        assert s.beets_import_album(str(staging)) == "discarded"

    def test_track_count_class_is_carried_through(
            self, s, tmp_path, monkeypatch):
        staging = self._staged(tmp_path)
        s.beets_config_dir = str(tmp_path / "beets")
        monkeypatch.setattr(s.subprocess, "run", _fake_run(
            empties=True, discard_tags={"Artist - Album": "track_count"}))
        assert s.beets_import_album(str(staging)) == "discarded"


class TestAssignDiscards:
    def _entry(self, s, folder):
        return s.beets_import._PendingImport(folder)

    def test_matches_by_exact_path(self, s, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("distance /staging/8412/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded == "distance"

    def test_matches_by_basename(self, s, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("track_count /other/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded == "track_count"

    def test_matches_the_no_candidates_class(self, s, tmp_path):
        """Every class the plugin can log must be read back. `no_candidates`
        only fires under the non-default discard_no_candidates, and leaving it
        out of _DISCARD_TAGS did not make that policy safe -- it made it silent:
        the album is deleted, staging is empty, and the audio check downstream
        then accounts the deletion as a successful import."""
        log = tmp_path / "discarded.log"
        log.write_text("no_candidates /staging/8412/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded == "no_candidates"

    def test_matches_the_path_mismatch_class(self, s, tmp_path):
        """Same trap as no_candidates: a class the plugin disposes under that
        is missing here is a deletion recorded as a successful import."""
        log = tmp_path / "discarded.log"
        log.write_text("path_mismatch /staging/8412/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded == "path_mismatch"

    def test_every_class_the_plugin_disposes_under_is_read(self, s):
        """Against the plugin's own constants, not a copy of their spelling:
        a class renamed on one side only is a deletion Soularr records as an
        import."""
        plugin_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "..", "tools", "beets-plugs")
        sys.path.insert(0, plugin_dir)
        try:
            import discard_weak
        finally:
            sys.path.remove(plugin_dir)
        disposed_under = {discard_weak.NO_CANDIDATES, discard_weak.TRACK_COUNT,
                          discard_weak.DISTANCE, discard_weak.PATH_MISMATCH,
                          discard_weak.INCOMPLETE_MATCH}
        assert disposed_under <= s.beets_import._DISCARD_TAGS
        assert discard_weak.SPARE not in s.beets_import._DISCARD_TAGS

    def test_a_spare_line_is_not_a_discard(self, s, tmp_path):
        # A spared album parks: its audio is still in staging.
        log = tmp_path / "discarded.log"
        log.write_text("spare /staging/8412/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded is None

    def test_matches_a_disposal_under_the_entry_folder(self, s, tmp_path):
        """beets makes its own tasks out of what it finds BELOW the path it was
        handed, so a staged album holding one audio-bearing subfolder is
        disposed of -- and logged -- by that subfolder's path. Neither the exact
        nor the basename match sees it."""
        log = tmp_path / "discarded.log"
        log.write_text("distance /staging/8412/A/CD1\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded == "distance"

    def test_a_sibling_folder_is_not_a_match(self, s, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("distance /staging/8412/AB/CD1\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded is None

    def test_dry_run_lines_are_ignored(self, s, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("would-distance /staging/8412/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), 0)
        assert entry.discarded is None

    def test_unknown_offset_assigns_nothing(self, s, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("distance /staging/8412/A\n", encoding="utf-8")
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards([entry], str(log), None)
        assert entry.discarded is None

    def test_missing_log_assigns_nothing(self, s, tmp_path):
        entry = self._entry(s, "/staging/8412/A")
        s.beets_import._assign_discards(
            [entry], str(tmp_path / "nope.log"), 0)
        assert entry.discarded is None

    def test_offset_scoping_skips_earlier_lines(self, s, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("distance /staging/8412/A\n", encoding="utf-8")
        offset = log.stat().st_size
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("track_count /staging/8412/B\n")
        a, b = self._entry(s, "/staging/8412/A"), self._entry(s, "/staging/8412/B")
        s.beets_import._assign_discards([a, b], str(log), offset)
        assert a.discarded is None
        assert b.discarded == "track_count"


class TestDiscardPreflight:
    """Same functional check as TestVerdictPreflight, against the same failure
    shape: /data/beets/config.yaml is seeded once and never reconciled, so an
    install predating the plugin has no `discard_weak` on its plugins line and
    the overlay carries a policy nothing reads."""

    def _reset(self, s, monkeypatch, enabled=True):
        monkeypatch.setattr(s.beets_import, "_discard_preflight_done", False)
        s.discard_weak_matches = enabled

    def test_warns_when_enabled_but_plugin_absent(self, s, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(
            s.subprocess, "run",
            _fake_run(stdout="plugins:\n- musicbrainz\nlibrary: /data/x.db\n"),
        )
        with caplog.at_level("WARNING"):
            s.discard_preflight("/data/beets")
        assert "discard_weak" in caplog.text

    def test_silent_when_plugin_present(self, s, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(
            s.subprocess, "run",
            _fake_run(stdout="discard_weak:\n  enabled: yes\nlibrary: /d.db\n"),
        )
        with caplog.at_level("WARNING"):
            s.discard_preflight("/data/beets")
        assert "discard_weak" not in caplog.text

    def test_silent_when_the_feature_is_off(self, s, monkeypatch, caplog):
        """The whole point of default-off: an install that never asked for
        discarding must not be told about a plugin it does not need."""
        self._reset(s, monkeypatch, enabled=False)
        ran = []
        monkeypatch.setattr(s.subprocess, "run",
                            lambda *a, **kw: ran.append(a) or None)
        with caplog.at_level("WARNING"):
            s.discard_preflight("/data/beets")
        assert caplog.text == ""
        assert ran == []     # not even a subprocess

    def test_a_failure_to_run_beet_is_quiet(self, s, monkeypatch, caplog):
        self._reset(s, monkeypatch)
        monkeypatch.setattr(s.subprocess, "run",
                            _fake_run(raises=FileNotFoundError("beet")))
        with caplog.at_level("WARNING"):
            s.discard_preflight("/data/beets")
        assert caplog.text == ""


class TestDiscardRemovesTheWholeFolder:
    """The real plugin MOVES the staging folder away, so the path stops
    existing -- `empties=True` above only deletes the audio and leaves the
    directory, which is what a beets import does. Verified against real beets
    in test_discard_weak_real_import.py; pinned here because this is the shape
    beets_import_album's tail actually sees in production."""

    def test_a_vanished_folder_with_a_log_line_is_discarded(
            self, s, tmp_path, monkeypatch):
        import shutil
        staging = tmp_path / "staging" / "8412" / "Artist - Album"
        staging.mkdir(parents=True)
        (staging / "01.flac").write_text("audio", encoding="utf-8")
        s.beets_config_dir = str(tmp_path / "beets")
        inner = _fake_run(discard_tags={"Artist - Album": "distance"})

        def run(cmd, **kwargs):
            result = inner(cmd, **kwargs)
            for folder in _cmd_folders(cmd):
                shutil.rmtree(folder, ignore_errors=True)   # the plugin's move
            return result

        run.calls = inner.calls
        monkeypatch.setattr(s.subprocess, "run", run)
        assert s.beets_import_album(str(staging)) == "discarded"

    def test_a_vanished_folder_with_no_log_line_is_still_imported(
            self, s, tmp_path, monkeypatch):
        import shutil
        staging = tmp_path / "staging" / "8412" / "Artist - Album"
        staging.mkdir(parents=True)
        (staging / "01.flac").write_text("audio", encoding="utf-8")
        s.beets_config_dir = str(tmp_path / "beets")
        inner = _fake_run()

        def run(cmd, **kwargs):
            result = inner(cmd, **kwargs)
            for folder in _cmd_folders(cmd):
                shutil.rmtree(folder, ignore_errors=True)
            return result

        run.calls = inner.calls
        monkeypatch.setattr(s.subprocess, "run", run)
        assert s.beets_import_album(str(staging)) == "imported"
