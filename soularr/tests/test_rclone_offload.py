"""[Offload] mode = rclone: empty processed_dir onto an SFTP-only box on a disk pause."""
import os
import shutil
import threading
import types

import pytest

from soularr import offload, rclone_offload


@pytest.fixture(autouse=True)
def _no_thread_outlives_a_test():
    yield
    rclone_offload.join(5)


class FakeRclone:
    """Stands in for subprocess.Popen. `rclone move SRC :sftp:PATH` is acted out
    by moving SRC's contents into box/<PATH> -- unless told to fail, in which case
    only the files listed in `partial` arrive."""

    def __init__(self, box, rc=0, partial=None, stderr=b""):
        self.box, self.rc, self.partial, self.stderr = box, rc, partial, stderr
        self.calls = []

    def __call__(self, argv, env=None, stdout=None, stderr=None):
        self.calls.append((list(argv), dict(env or {})))
        src, dest = argv[2], argv[3]
        assert dest.startswith(":sftp:")
        target = os.path.join(self.box, dest[len(":sftp:"):].lstrip("/"))
        for dirpath, _dirs, files in os.walk(src):
            for f in files:
                rel = os.path.relpath(os.path.join(dirpath, f), src)
                if os.path.islink(os.path.join(dirpath, f)):
                    continue            # rclone without -L skips a symlink, rc 0
                if self.rc and rel not in (self.partial or ()):
                    continue
                os.makedirs(os.path.join(target, os.path.dirname(rel)), exist_ok=True)
                shutil.move(os.path.join(dirpath, f), os.path.join(target, rel))
        for dirpath, _dirs, _files in sorted(os.walk(src), reverse=True):
            if dirpath != src and not os.listdir(dirpath):
                os.rmdir(dirpath)
        if stderr is not None and self.stderr:
            stderr.write(self.stderr)
        return types.SimpleNamespace(poll=lambda: self.rc, returncode=self.rc,
                                     terminate=lambda: None, kill=lambda: None,
                                     wait=lambda timeout=None: self.rc)


@pytest.fixture
def stack(s, tmp_path, monkeypatch):
    s.processed_dir = str(tmp_path / "completed")
    s.slskd_download_dir = str(tmp_path)
    os.makedirs(s.processed_dir)
    s.disk_headroom_gb, s.disk_resume_gb = 1, 2
    s.offload_mode = "rclone"
    s.offload_enabled = True
    s.offload_sftp_host = "192.0.2.1"
    s.offload_sftp_port = 4896
    s.offload_sftp_user = "uploader"
    s.offload_sftp_key_file = "/data/offload/id_rsa"
    s.offload_known_hosts_file = "/data/offload/known_hosts"
    s.offload_host_key_fingerprint = None      # not needed in this mode
    s.offload_path = "/upload/downloader2"
    s.offload_retry_interval = 600
    s.disk_pause_event.set()
    # Free space past disk_resume_gb, whatever the test box has: check_disk_gate
    # must not depend on the real disk the tests run on.
    monkeypatch.setattr(s.diskguard, "disk_free_bytes", lambda path: 100 * 1024 ** 3)
    box = tmp_path / "box"
    box.mkdir()
    fake = FakeRclone(str(box))
    monkeypatch.setattr(rclone_offload, "_popen", fake)
    monkeypatch.setattr(rclone_offload, "_sleep", lambda secs: None)
    return types.SimpleNamespace(root=tmp_path, completed=tmp_path / "completed",
                                 box=box, rclone=fake)


def _album(stack, rel, size=10):
    d = stack.completed / rel
    d.mkdir(parents=True)
    (d / "01.mp3").write_bytes(b"x" * size)
    return d


def _run(now=1000):
    started = rclone_offload.service(now=now)
    rclone_offload.join(5)
    return started


def _status():
    return offload.status_fields()["offload"]


# --------------------------------------------------------------------------- #
# The move
# --------------------------------------------------------------------------- #
def test_a_pause_empties_processed_dir_into_this_stacks_folder(stack):
    _album(stack, "Artist A/Album 1")
    _album(stack, "Artist B/Album 2")
    assert _run() is True
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    assert (stack.box / "upload/downloader2/Artist B/Album 2/01.mp3").is_file()
    assert [n for n in os.listdir(stack.completed) if not n.startswith(".")] == []
    assert _status()["state"] == "idle"


def test_the_claim_folder_is_removed_after_a_clean_move(stack):
    _album(stack, "Artist A/Album 1")
    _run()
    assert not (stack.completed / rclone_offload.CLAIM_DIR).exists()


def test_hidden_entries_in_processed_dir_are_never_moved(stack):
    _album(stack, "Artist A/Album 1")
    (stack.completed / ".pn-claim" / "x").mkdir(parents=True)
    (stack.completed / ".pn-claim" / "x" / "01.mp3").write_bytes(b"x")
    _run()
    assert (stack.completed / ".pn-claim" / "x" / "01.mp3").is_file()
    assert not (stack.box / "upload/downloader2/.pn-claim").exists()


def test_the_rclone_command_and_its_connection_settings(stack):
    _album(stack, "Artist A/Album 1")
    _run()
    argv, env = stack.rclone.calls[0]
    assert argv[:2] == ["rclone", "move"]
    assert os.path.dirname(argv[2]) == os.path.join(str(stack.completed),
                                                    rclone_offload.CLAIM_DIR)
    assert argv[3] == ":sftp:/upload/downloader2"
    assert "--delete-empty-src-dirs" in argv
    assert env["RCLONE_CONFIG"] == os.devnull
    assert env["RCLONE_SFTP_HOST"] == "192.0.2.1"
    assert env["RCLONE_SFTP_PORT"] == "4896"
    assert env["RCLONE_SFTP_USER"] == "uploader"
    assert env["RCLONE_SFTP_KEY_FILE"] == "/data/offload/id_rsa"
    assert env["RCLONE_SFTP_KNOWN_HOSTS_FILE"] == "/data/offload/known_hosts"
    # An SFTP-only box has no shell: rclone must not try md5sum/df there.
    assert env["RCLONE_SFTP_SHELL_TYPE"] == "none"
    assert env["RCLONE_SFTP_DISABLE_HASHCHECK"] == "true"


def test_progress_is_reported_in_gb(stack, monkeypatch):
    monkeypatch.setattr(rclone_offload, "_GB", 10)
    _album(stack, "Artist A/Album 1", size=30)
    _run()
    st = _status()
    assert st["pass_target_gb"] == 3.0
    assert st["pass_moved_gb"] == 3.0


# --------------------------------------------------------------------------- #
# Failure and retry
# --------------------------------------------------------------------------- #
def test_a_failed_move_keeps_what_did_not_arrive_and_says_why(stack):
    _album(stack, "Artist A/Album 1")
    _album(stack, "Artist B/Album 2")
    stack.rclone.rc = 1
    stack.rclone.partial = {os.path.join("Artist A", "Album 1", "01.mp3")}
    stack.rclone.stderr = b"Failed to copy: connection reset"
    _run()
    st = _status()
    assert st["state"] == "stuck"
    assert "rclone exited 1" in st["detail"]
    assert "connection reset" in st["detail"]
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    # The rest is still on this stack, in the claim folder, whole.
    left = [os.path.join(d, f) for d, _, fs in os.walk(stack.completed) for f in fs]
    assert len(left) == 1 and left[0].endswith(os.path.join("Album 2", "01.mp3"))


def test_after_a_failure_it_waits_retry_interval_then_finishes_the_leftovers(stack):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    stack.rclone.rc = 0
    assert rclone_offload.service(now=1000 + 599) is False
    assert _run(now=1000 + 600) is True
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    assert not (stack.completed / rclone_offload.CLAIM_DIR).exists()
    assert _status()["state"] == "idle"


def test_leftovers_and_new_albums_both_go_on_the_next_run(stack):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    stack.rclone.rc = 0
    _album(stack, "Artist A/Album 3")         # published since: same artist folder
    _run(now=2000)
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    assert (stack.box / "upload/downloader2/Artist A/Album 3/01.mp3").is_file()


def test_a_batch_that_keeps_failing_does_not_hold_the_batches_after_it(stack, monkeypatch):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1                       # Album 1 never arrives
    _run(now=1000)
    first = os.path.join(rclone_offload.claim_root(), rclone_offload._batches()[0])

    def per_batch(argv, **kw):
        # the old batch keeps failing; the new one goes through
        stack.rclone.rc = 1 if argv[2] == first else 0
        return stack.rclone(argv, **kw)
    monkeypatch.setattr(rclone_offload, "_popen", per_batch)
    _album(stack, "Artist B/Album 2")
    _run(now=2000)
    assert (stack.box / "upload/downloader2/Artist B/Album 2/01.mp3").is_file()
    assert _status()["state"] == "stuck"


def test_a_leftover_drain_without_a_pause_claims_no_new_albums(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    stack.rclone.rc = 0
    s.disk_pause_event.clear()
    _album(stack, "Artist B/Album 2")         # the disk is no longer short
    assert _run(now=2000) is True
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    assert (stack.completed / "Artist B/Album 2/01.mp3").is_file()


def test_leftovers_are_drained_with_enabled_off_but_nothing_new_is_claimed(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    stack.rclone.rc = 0
    s.offload_enabled = False
    _album(stack, "Artist B/Album 2")
    assert _run(now=2000) is True
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    assert (stack.completed / "Artist B/Album 2/01.mp3").is_file()


def test_rclone_missing_from_the_image_is_a_failure_not_a_crash(stack, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("rclone")
    monkeypatch.setattr(rclone_offload, "_popen", boom)
    _album(stack, "Artist A/Album 1")
    _run()
    assert _status()["state"] == "stuck"
    assert "cannot start rclone" in _status()["detail"]
    # Nothing was lost: the album is still on the stack.
    assert any(f == "01.mp3" for _, _, fs in os.walk(stack.completed) for f in fs)


def test_a_known_hosts_mismatch_names_the_fix(stack):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    stack.rclone.stderr = b"ssh: handshake failed: knownhosts: key mismatch"
    _run()
    assert "ssh-keyscan" in _status()["detail"]


def test_a_stop_mid_move_leaves_the_rest_for_next_time(stack, monkeypatch):
    _album(stack, "Artist A/Album 1")
    proc = types.SimpleNamespace(returncode=None, terminated=False)
    proc.poll = lambda: proc.returncode
    def terminate():
        proc.terminated, proc.returncode = True, -15
    proc.terminate, proc.kill = terminate, terminate
    proc.wait = lambda timeout=None: proc.returncode
    monkeypatch.setattr(rclone_offload, "_popen", lambda *a, **k: proc)
    monkeypatch.setattr(rclone_offload, "_sleep", lambda secs: rclone_offload._stop.set())
    _run()
    assert proc.terminated
    assert _status()["state"] != "stuck"
    assert any(f == "01.mp3" for _, _, fs in os.walk(stack.completed) for f in fs)


# --------------------------------------------------------------------------- #
# When it runs
# --------------------------------------------------------------------------- #
def test_nothing_happens_without_a_disk_pause(stack):
    stack_pause = rclone_offload.soularr.disk_pause_event
    stack_pause.clear()
    _album(stack, "Artist A/Album 1")
    assert _run() is False
    assert stack.rclone.calls == []


def test_nothing_happens_while_disabled(stack, s):
    s.offload_enabled = False
    _album(stack, "Artist A/Album 1")
    assert _run() is False


def test_an_empty_processed_dir_starts_nothing(stack):
    (stack.completed / ".pn-claim").mkdir()
    assert _run() is False
    assert stack.rclone.calls == []


def test_one_move_at_a_time(stack, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(rclone_offload, "_work", lambda: gate.wait(5))
    _album(stack, "Artist A/Album 1")
    assert rclone_offload.service(now=1000) is True
    assert rclone_offload.service(now=1100) is False
    gate.set()


def test_a_clean_run_is_followed_by_a_short_gap_not_a_hot_loop(stack):
    _album(stack, "Artist A/Album 1")
    _run(now=1000)
    _album(stack, "Artist B/Album 2")         # published right after
    assert rclone_offload.service(now=1005) is False
    assert _run(now=1000 + rclone_offload.MIN_GAP) is True


def test_leftovers_are_drained_even_after_the_pause_clears(stack, s):
    # Once claimed, an album is committed to the box: it must not sit hidden in
    # the claim folder until the next time the disk fills.
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    stack.rclone.rc = 0
    s.disk_pause_event.clear()
    assert _run(now=2000) is True
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()


# --------------------------------------------------------------------------- #
# Downloads wait for the move
# --------------------------------------------------------------------------- #
# The stack fixture reports 100GB free, far above disk_resume_gb (2), so
# check_disk_gate would resume at once.
def test_the_disk_pause_holds_while_a_move_runs(stack, s, monkeypatch):
    # rclone frees space file by file, so the resume threshold is crossed long
    # before the move ends: admission must not restart under it.
    gate = threading.Event()
    monkeypatch.setattr(rclone_offload, "_work", lambda: gate.wait(5))
    _album(stack, "Artist A/Album 1")
    assert rclone_offload.service(now=1000) is True
    assert s.check_disk_gate() is True
    gate.set()
    rclone_offload.join(5)
    assert s.check_disk_gate() is False


def test_the_disk_pause_holds_until_a_failed_move_is_retried(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    assert s.check_disk_gate() is True
    stack.rclone.rc = 0
    _run(now=2000)
    assert s.check_disk_gate() is False


def _symlink(target, link):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("this box cannot create symlinks")


def test_a_symlink_inside_an_album_cannot_hold_downloads_for_ever(stack, s):
    # rclone skips it and still exits 0; left in the batch, the batch never
    # empties, every retry "fails" and admission stays paused for good.
    album = _album(stack, "Artist A/Album 1")
    _symlink(str(album / "01.mp3"), str(album / "cover.lnk"))
    _album(stack, "Artist B/Album 2")
    _run(now=1000)
    assert (stack.box / "upload/downloader2/Artist A/Album 1/01.mp3").is_file()
    assert not (stack.completed / rclone_offload.CLAIM_DIR).exists()
    assert _status()["state"] == "idle"
    assert s.check_disk_gate() is False


def test_status_says_when_the_pause_is_held_for_the_offload(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    s.check_disk_gate()
    assert s.disk_pause_fields()["offload_hold"] is True
    stack.rclone.rc = 0
    _run(now=2000)
    s.check_disk_gate()
    assert s.disk_pause_fields()["offload_hold"] is False


def test_a_pause_for_low_space_is_not_reported_as_a_hold(stack, s, monkeypatch):
    # Batches waiting, but the disk is still under its resume threshold: that
    # pause is the disk's, whatever the offload is doing.
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    monkeypatch.setattr(s.diskguard, "disk_free_bytes", lambda path: 1 * 1024 ** 3)
    assert s.check_disk_gate() is True
    assert s.disk_pause_fields()["offload_hold"] is False


def test_with_nothing_to_move_the_pause_clears_as_before(stack, s):
    assert s.check_disk_gate() is False


def test_a_move_never_starts_a_pause(stack, s, monkeypatch):
    # Leftovers drained with the disk fine: nothing to hold, so nothing paused.
    gate = threading.Event()
    monkeypatch.setattr(rclone_offload, "_work", lambda: gate.wait(5))
    s.disk_pause_event.clear()
    (stack.completed / rclone_offload.CLAIM_DIR / "000001").mkdir(parents=True)
    assert rclone_offload.service(now=1000) is True
    assert s.check_disk_gate() is False
    gate.set()


def test_batches_with_no_host_do_not_hold_downloads(stack, s):
    # Nothing can ever move them: holding would wedge the stack for good.
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    s.offload_sftp_host = None
    assert s.check_disk_gate() is False


def test_batches_under_a_broken_config_do_not_hold_downloads(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    s.offload_sftp_user = None
    assert s.check_disk_gate() is False


def test_pn_mode_is_not_held(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    s.offload_mode = "pn"
    assert s.check_disk_gate() is False


def test_the_hold_is_logged_once_and_the_resume_after_it(stack, s, caplog):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    with caplog.at_level("INFO", logger="soularr"):
        s.check_disk_gate()
        s.check_disk_gate()
    assert sum("until the offload" in r.getMessage() for r in caplog.records) == 1
    stack.rclone.rc = 0
    _run(now=2000)
    caplog.clear()
    with caplog.at_level("INFO", logger="soularr"):
        s.check_disk_gate()
    assert any("resuming admission" in r.getMessage() for r in caplog.records)


def test_a_hold_after_a_release_is_logged_again(stack, s, caplog):
    # Turning the gate off mid-hold releases it; the next hold is a new one.
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    with caplog.at_level("INFO", logger="soularr"):
        s.check_disk_gate()
        s.disk_headroom_gb = 0
        s.check_disk_gate()
        s.disk_headroom_gb = 1
        s.disk_pause_event.set()
        s.check_disk_gate()
    assert sum("until the offload" in r.getMessage() for r in caplog.records) == 2


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("key", ["sftp_user", "sftp_key_file", "known_hosts_file", "path"])
def test_a_missing_setting_turns_it_off_with_the_reason(stack, s, key):
    setattr(s, "offload_" + key, None)
    _album(stack, "Artist A/Album 1")
    assert _run() is False
    assert _status()["state"] == "invalid"
    assert key in _status()["detail"]


def test_the_fingerprint_is_not_required(stack):
    assert rclone_offload.validate() == ""


def test_a_relative_path_is_refused(stack, s):
    s.offload_path = "upload/downloader2"
    assert "absolute" in rclone_offload.validate()


def test_no_disk_headroom_is_refused(stack, s):
    s.disk_headroom_gb = 0
    assert "disk_headroom_gb" in rclone_offload.validate()


def test_processed_dir_on_another_device_is_refused(stack, monkeypatch):
    monkeypatch.setattr(offload, "_same_device", lambda a, b: False)
    assert "different devices" in rclone_offload.validate()


def test_an_unknown_mode_is_refused(stack, s):
    s.offload_mode = "rsync"
    assert "mode" in rclone_offload.validate()


def test_fixing_the_config_clears_the_invalid_state(stack, s):
    s.offload_path = None
    _run(now=1000)
    assert _status()["state"] == "invalid"
    s.offload_path = "/upload/downloader2"
    s.disk_pause_event.clear()
    _run(now=1001)
    assert _status()["state"] == "idle"


# --------------------------------------------------------------------------- #
# Alongside the PN mode
# --------------------------------------------------------------------------- #
def test_offload_service_hands_rclone_mode_to_this_module(stack, monkeypatch):
    seen = []
    monkeypatch.setattr(rclone_offload, "service", lambda now=None: seen.append(now) or True)
    monkeypatch.setattr(offload, "_work", lambda: pytest.fail("PN mode ran"))
    assert offload.service(now=1000) is True
    assert seen == [1000]


def test_rclone_mode_declares_no_overflow_box_to_seekr(stack, s):
    s.offload_host_key_fingerprint = "ssh-ed25519 255 AAAA"
    assert offload.declaration() is None


def test_pn_mode_still_declares_its_box(stack, s):
    s.offload_mode = "pn"
    s.offload_host_key_fingerprint = "ssh-ed25519 255 AAAA"
    assert offload.declaration()["host"] == "192.0.2.1"


def test_offload_shutdown_stops_an_rclone_move_too(stack):
    offload.shutdown(timeout=1)
    assert rclone_offload._stop.is_set()


# --------------------------------------------------------------------------- #
# Review follow-ups
# --------------------------------------------------------------------------- #
def test_leftovers_with_no_host_are_shown_not_left_silent(stack, s):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    _run(now=1000)
    s.offload_sftp_host = None
    assert _run(now=5000) is False
    assert _status()["state"] == "invalid"
    assert "sftp_host" in _status()["detail"]
    assert rclone_offload.CLAIM_DIR in _status()["detail"]


def test_the_retry_gap_counts_from_the_end_of_a_long_failed_move(stack, monkeypatch):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    clock = [0.0]
    monkeypatch.setattr(rclone_offload.time, "monotonic", lambda: clock[0])
    real = stack.rclone.__call__

    def slow(*a, **k):
        clock[0] += 900                      # the failing upload took 15 minutes
        return real(*a, **k)
    monkeypatch.setattr(rclone_offload, "_popen", slow)
    _run(now=1000)
    assert rclone_offload.service(now=1000 + 900 + 599) is False
    assert _run(now=1000 + 900 + 600) is True


def test_batches_are_ordered_by_sequence_not_by_the_clock(stack, monkeypatch):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    monkeypatch.setattr(rclone_offload.time, "strftime", lambda fmt, *a: "20261018T120000")
    _run(now=1000)
    monkeypatch.setattr(rclone_offload.time, "strftime", lambda fmt, *a: "20261018T110000")
    _album(stack, "Artist B/Album 2")
    _run(now=5000)
    first, second = sorted(os.listdir(stack.completed / rclone_offload.CLAIM_DIR))
    assert os.listdir(stack.completed / rclone_offload.CLAIM_DIR / first) == ["Artist A"]
    assert os.listdir(stack.completed / rclone_offload.CLAIM_DIR / second) == ["Artist B"]


def test_offload_shutdown_shares_one_timeout_between_both_workers(stack, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(offload.time, "monotonic", lambda: clock[0])

    def slow_rclone_stop(timeout=10):
        clock[0] += 8                         # the rclone worker took 8 of the 10s
    monkeypatch.setattr(rclone_offload, "shutdown", slow_rclone_stop)
    seen = {}
    monkeypatch.setattr(offload, "join", lambda timeout=None: seen.update(t=timeout))
    offload.shutdown(timeout=10)
    assert seen["t"] == pytest.approx(2)
