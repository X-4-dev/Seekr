"""[Offload] mode = rclone: empty processed_dir onto an SFTP-only box on a disk pause."""
import json
import os
import re
import shutil
import subprocess
import threading
import time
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

    def __init__(self, box, rc=0, partial=None, stderr=b"", refuse=None):
        self.box, self.rc, self.partial, self.stderr = box, rc, partial, stderr
        # refuse(path segment) -> True when the box cannot create that name:
        # the file is not moved and rclone logs SSH_FX_BAD_MESSAGE for it.
        self.refuse = refuse
        # The longest SFTP path, in UTF-8 bytes, the box will create.
        self.max_path_bytes = 10 ** 6
        # Past this many UTF-8 bytes of SFTP path (a lower limit, which counts the
        # box's chroot folder too) the box answers the catch-all SSH_FX_FAILURE.
        self.failure_path_bytes = 10 ** 6
        self.calls = []
        self.lookups = []
        self.lookup_rc = None       # force lsjson's exit code (None: look at the box)
        # The box's size for `rclone about`: free = capacity - what it holds.
        self.capacity = 10 ** 15
        self.about_rc = 0
        self.about_rc_for = {}      # exit code by remote, e.g. a `path` not made yet
        # The longest folder path, in characters, the box will create; past it
        # rclone's Put fails making the parent folder.
        self.max_dir_chars = 10 ** 6
        self.abouts = []

    def __call__(self, argv, env=None, stdout=None, stderr=None):
        if argv[1] == "about":                  # rclone about :sftp:<path> --json
            self.abouts.append(argv[2])
            rc, out, err = self.about_rc_for.get(argv[2], self.about_rc), b"", b""
            if rc == 0:
                held = sum(os.lstat(os.path.join(d, f)).st_size
                           for d, _, fs in os.walk(self.box) for f in fs)
                out = json.dumps({"total": self.capacity, "used": held,
                                  "free": self.capacity - held}).encode()
            else:
                err = b"2026/10/18 17:00:00 ERROR : Failed to about: not supported\n"
            return types.SimpleNamespace(returncode=rc,
                                         communicate=lambda timeout=None: (out, err),
                                         kill=lambda: None)
        if argv[1] == "lsjson":     # lsjson --stat | -R --files-only ... :sftp:<path>
            path = os.path.join(self.box, argv[-1][len(":sftp:"):].lstrip("/"))
            self.lookups.append(argv[-1])
            rc = self.lookup_rc if self.lookup_rc is not None else (
                0 if os.path.lexists(path) else 3)
            files = [{"Path": f} for _, _, fs in os.walk(path) for f in fs] if rc == 0 else []
            out = json.dumps(files).encode()
            return types.SimpleNamespace(wait=lambda timeout=None: rc, returncode=rc,
                                         communicate=lambda timeout=None: (out, b""),
                                         kill=lambda: None)
        self.calls.append((list(argv), dict(env or {})))
        src, dest = argv[2], argv[3]
        assert dest.startswith(":sftp:")
        target = os.path.join(self.box, dest[len(":sftp:"):].lstrip("/"))
        bad_message = 'Update Create failed: sftp: "Bad message" (SSH_FX_BAD_MESSAGE)'
        failure = 'Update Create failed: sftp: "Failure" (SSH_FX_FAILURE)'
        refused = []
        for dirpath, _dirs, files in os.walk(src):
            for f in files:
                rel = os.path.relpath(os.path.join(dirpath, f), src)
                if os.path.islink(os.path.join(dirpath, f)):
                    continue            # rclone without -L skips a symlink, rc 0
                remote = dest[len(":sftp:"):] + "/" + rel.replace(os.sep, "/")
                if ((self.refuse and any(map(self.refuse, rel.split(os.sep))))
                        or len(remote.encode("utf-8")) > self.max_path_bytes):
                    refused.append((rel.replace(os.sep, "/"), bad_message))
                    continue
                folder = remote.rsplit("/", 1)[0]
                if len(folder) > self.max_dir_chars:
                    refused.append((rel.replace(os.sep, "/"),
                                    f'Put mkParentDir failed: mkdir "{folder}" failed: '
                                    f'sftp: "Failure" (SSH_FX_FAILURE)'))
                    continue
                if len(remote.encode("utf-8")) > self.failure_path_bytes:
                    # As real rclone does: Put made the folder, then the box
                    # refused the file in it.
                    os.makedirs(os.path.join(target, os.path.dirname(rel)), exist_ok=True)
                    refused.append((rel.replace(os.sep, "/"), failure))
                    continue
                if self.rc and rel not in (self.partial or ()):
                    continue
                os.makedirs(os.path.join(target, os.path.dirname(rel)), exist_ok=True)
                shutil.move(os.path.join(dirpath, f), os.path.join(target, rel))
        for dirpath, _dirs, _files in sorted(os.walk(src), reverse=True):
            if dirpath != src and not os.listdir(dirpath):
                os.rmdir(dirpath)
        out = b"2026/10/18 17:10:00 INFO  : 01.mp3: Copied (new)\n" + self.stderr
        for rel, err in refused:        # the lines real rclone 1.60 writes
            out += (f"2026/10/18 17:16:45 ERROR : {rel}: Failed to copy: {err}\n"
                    f"2026/10/18 17:16:45 ERROR : {rel}: Not deleting source as "
                    f"copy failed: {err}\n").encode()
        if refused:
            out += (b"2026/10/18 17:16:45 ERROR : Attempt 3/3 failed with 2 errors "
                    b"and: not deleting directories as there were IO errors\n")
        if stderr is not None:
            stderr.write(out)
        rc = self.rc or (1 if refused else 0)
        return types.SimpleNamespace(poll=lambda: rc, returncode=rc,
                                     terminate=lambda: None, kill=lambda: None,
                                     wait=lambda timeout=None: rc)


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


@pytest.mark.parametrize("min_free,state", [(50, "unreachable"), (0, "stuck")])
def test_rclone_missing_from_the_image_is_a_failure_not_a_crash(stack, s, monkeypatch,
                                                                 min_free, state):
    # With the box's free space checked, the check is the first thing to fail.
    s.offload_remote_min_free_gb = min_free
    def boom(*a, **k):
        raise FileNotFoundError("rclone")
    monkeypatch.setattr(rclone_offload, "_popen", boom)
    _album(stack, "Artist A/Album 1")
    _run()
    assert _status()["state"] == state
    assert "cannot start rclone" in _status()["detail"]
    # Nothing was lost: the album is still on the stack.
    assert any(f == "01.mp3" for _, _, fs in os.walk(stack.completed) for f in fs)


def test_a_known_hosts_mismatch_names_the_fix(stack):
    _album(stack, "Artist A/Album 1")
    stack.rclone.rc = 1
    stack.rclone.stderr = b"ssh: handshake failed: knownhosts: key mismatch"
    _run()
    assert "ssh-keyscan" in _status()["detail"]


def test_a_stop_mid_move_leaves_the_rest_for_next_time(stack, s, monkeypatch):
    s.offload_remote_min_free_gb = 0          # only the move's process is stubbed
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
# Names the box refuses (SSH_FX_BAD_MESSAGE)
# --------------------------------------------------------------------------- #
def _windows_box(max_len=255):
    """A Win32-OpenSSH box: refuses what Windows refuses, and names past max_len."""
    def refuse(name):
        return (bool(re.search(r'[<>:"\\|?*]', name)) or name != name.rstrip(" .")
                or len(name) > max_len)
    return refuse


def _arrived(stack):
    root = stack.box / "upload/downloader2"
    return sorted(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
                  for d, _, fs in os.walk(root) for f in fs)


# Names Windows cannot hold (or silently trims on create) exist only on the
# Linux stack: the tests that need one run on Linux (CI, the image).
linux_names = pytest.mark.skipif(os.name == "nt", reason="needs a Linux file name")


def _bad_name(stack, rel_dir, name):
    d = stack.completed / rel_dir
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(b"x")
    return d / name


@linux_names
def test_a_file_the_box_refuses_is_renamed_and_its_album_still_goes(stack, s):
    _album(stack, "Artist A/Album 1")
    _bad_name(stack, "Artist A/Album 1", "02 Who - What .mp3 ")
    stack.rclone.refuse = _windows_box()
    _run()
    assert _arrived(stack) == ["Artist A/Album 1/01.mp3",
                               "Artist A/Album 1/02 Who - What .mp3"]
    assert _status()["state"] == "idle"
    assert not (stack.completed / rclone_offload.CLAIM_DIR).exists()
    assert len(stack.rclone.calls) == 2          # tried again at once
    assert s.check_disk_gate() is False


def test_a_name_too_long_for_the_box_is_shortened(stack):
    long_name = "07 人にやさしく〜ダンス・ミックス〜" + "あ" * 50 + ".mp3"
    _bad_name(stack, "Artist A/Album 1", long_name)
    stack.rclone.refuse = _windows_box(max_len=60)
    _run()
    [arrived] = _arrived(stack)
    # Cut to SHORT_STEM UTF-8 bytes: 13 characters of 3 bytes each.
    assert arrived == "Artist A/Album 1/07 人にやさしく〜ダンス・ミ.mp3"
    assert _status()["state"] == "idle"


def test_the_blue_hearts_medley_that_stuck_downloader2(stack):
    # Prod, 2026-10-18: 135 characters, but 263 UTF-8 bytes as an SFTP path,
    # and the Windows box refused it with SSH_FX_BAD_MESSAGE. The album's other
    # tracks had already arrived; only this one was left, on every retry.
    album = "THE BLUE HEARTS/野音 Live on ’94 6.18_19"
    medley = ("14 メドレー：未来は僕等の手の中〜爆弾が落っこちる時〜ロクデナシ〜NO NO NO〜"
              "風船爆弾（バンバンバン）〜ハンマー〜人にやさしく〜ダンス・.mp3")
    _bad_name(stack, album, "13 TRAIN-TRAIN.mp3")
    _bad_name(stack, album, medley)
    stack.rclone.max_path_bytes = 260
    _run()
    # Cut to 40 UTF-8 bytes: "14 " and 12 characters of 3 bytes.
    shortened = "14 メドレー：未来は僕等の手.mp3"
    assert _arrived(stack) == [f"{album}/13 TRAIN-TRAIN.mp3", f"{album}/{shortened}"]
    assert len(f"/upload/downloader2/{album}/{shortened}".encode()) <= 260
    assert _status()["state"] == "idle"
    assert not (stack.completed / rclone_offload.CLAIM_DIR).exists()


_HKE_ALBUM = "Hong Kong Express/I Am Here, in Love............ (Exist... Exist.... Exist!!!)"
_HKE_TRACK = ("02 Existing Aesthetic of Photon Perspiration of Mythological Chaos Beauty "
              "Anxiety Trigger (The Evolution of Life, as Such. The Essence, That Is…).flac")


def test_the_hong_kong_express_track_past_max_path_is_shortened(stack):
    # Prod, 2026-10-18: 249 characters, only 251 UTF-8 bytes, nothing Windows
    # refuses; the box answered SSH_FX_FAILURE. Windows' 260 counts the box's
    # chroot folder too, which this stack cannot see.
    _bad_name(stack, _HKE_ALBUM, "01 Short.flac")
    _bad_name(stack, _HKE_ALBUM, _HKE_TRACK)
    stack.rclone.failure_path_bytes = 240
    _run()
    shortened = _HKE_TRACK[:rclone_offload.SHORT_STEM].rstrip(" .") + ".flac"
    assert _arrived(stack) == [f"{_HKE_ALBUM}/01 Short.flac", f"{_HKE_ALBUM}/{shortened}"]
    assert _status()["state"] == "idle"


_IOSYS_ALBUM = "IOSYS/チルノのパーフェクトさんすう教室 ⑨周年記念コンピレーションアルバム 東方氷雪大感謝"
_IOSYS_TRACK = "12 チルノのパーフェクトさんすう教室 オリジナルバージョン (instrumental).flac"


def test_the_iosys_track_past_the_byte_limit_is_shortened(stack):
    # Prod, 2026-10-19: only 119 characters as an SFTP path but 251 UTF-8
    # bytes -- exactly the Hong Kong Express track's bytes -- and the box
    # answered SSH_FX_FAILURE. Its limit is in bytes, not characters. The
    # album's first track is on the box, so its folder cannot be cut.
    _bad_name(stack, _IOSYS_ALBUM, "01 Short.flac")
    _bad_name(stack, _IOSYS_ALBUM, _IOSYS_TRACK)
    stack.rclone.max_path_bytes = 260
    stack.rclone.failure_path_bytes = 240
    _run()
    shortened = "12 チルノのパーフェクトさん.flac"  # the stem cut to SHORT_STEM bytes
    assert _arrived(stack) == [f"{_IOSYS_ALBUM}/01 Short.flac", f"{_IOSYS_ALBUM}/{shortened}"]
    assert _status()["state"] == "idle"
    assert len(stack.rclone.calls) == 2         # the cut was enough at once


def test_a_cut_keeps_whole_characters_and_drops_a_trailing_space():
    assert rclone_offload._cut("ab" + "あ" * 20) == "ab" + "あ" * 12      # 38 bytes
    assert rclone_offload._cut("a" * 39 + "あ") == "a" * 39              # not half of it
    assert rclone_offload._cut("x" * 39 + " yz") == "x" * 39
    assert rclone_offload._cut("short") == "short"


def test_a_failure_on_a_short_path_renames_nothing(stack):
    # SSH_FX_FAILURE is the catch-all: on a path this short it is not the name.
    _bad_name(stack, "Artist A/Album 1", "01 Song.flac")
    stack.rclone.failure_path_bytes = 10
    _run()
    assert len(stack.rclone.calls) == 1
    assert _status()["state"] == "stuck"
    assert any(f == "01 Song.flac" for _, _, fs in os.walk(stack.completed) for f in fs)


def test_a_failure_writing_a_long_path_renames_nothing(stack):
    # Only a failed CREATE says the name; a failed write or close does not.
    out = (f"2026/10/18 17:16:45 ERROR : {_HKE_ALBUM}/{_HKE_TRACK}: Failed to copy: "
           f'Update Close failed: sftp: "Failure" (SSH_FX_FAILURE)\n')
    assert rclone_offload.refused_paths(out) == []


def test_a_failure_creating_a_long_path_is_a_refusal(stack):
    out = (f"2026/10/18 17:16:45 ERROR : {_HKE_ALBUM}/{_HKE_TRACK}: Failed to copy: "
           f'Update Create failed: sftp: "Failure" (SSH_FX_FAILURE)\n')
    assert rclone_offload.refused_paths(out) == [f"{_HKE_ALBUM}/{_HKE_TRACK}"]


_LONG_ALBUM = ("Artist A/" + "The Complete Recordings, Outtakes, Rehearsals and Radio "
               "Sessions of a Band Whose Albums All Have Very Long Names, Disc One of Twelve "
               "(Remastered and Expanded Anniversary Edition With Bonus Tracks)")


def test_an_album_folder_too_long_for_the_box_is_shortened(stack):
    # rclone cannot even make the folder ("Put mkParentDir failed"), so no file
    # name can fix it, and none of the album can be on the box yet.
    _bad_name(stack, _LONG_ALBUM, "01 One.flac")
    _bad_name(stack, _LONG_ALBUM, "02 Two.flac")
    stack.rclone.max_dir_chars = 150
    _run()
    album = _LONG_ALBUM.split("/")[1][:rclone_offload.SHORT_STEM].rstrip(" .")
    assert _arrived(stack) == [f"Artist A/{album}/01 One.flac",
                               f"Artist A/{album}/02 Two.flac"]
    assert _status()["state"] == "idle"


def test_a_folder_already_on_the_box_is_never_renamed(stack):
    # Its first track arrived, so the folder is there: renaming it here would
    # split the album across two folders on the box. The file gives way instead.
    album = "Artist A/" + "B" * 150
    _bad_name(stack, album, "1.flac")
    _bad_name(stack, album, "02 A Longer Name.flac")
    # Room for "02 <hash>.flac" (16 characters) where "1.flac" is, not more.
    stack.rclone.failure_path_bytes = len(f"/upload/downloader2/{album}/1.flac") + 10
    _run()
    arrived = _arrived(stack)
    assert len(arrived) == 2
    assert all(a.startswith(album + "/") for a in arrived)
    assert _status()["state"] == "idle"


def test_an_album_folder_left_empty_on_the_box_is_shortened(stack):
    # The folder fits but no file in it does: rclone made the folder, then the
    # box refused every file. Empty, it splits nothing, so it is cut.
    album = "Artist A/" + "B" * 180         # past LONG_PATH with any file name
    _bad_name(stack, album, "01.flac")
    _bad_name(stack, album, "02.flac")
    stack.rclone.failure_path_bytes = len(f"/upload/downloader2/{album}")
    _run()
    short = "B" * rclone_offload.SHORT_STEM
    assert _arrived(stack) == [f"Artist A/{short}/01.flac", f"Artist A/{short}/02.flac"]
    assert _status()["state"] == "idle"


def test_a_failure_writing_a_file_renames_nothing(stack):
    # Only a failed CREATE (file or folder) says the box refused the name.
    for err in ('Update SetModTime failed: sftp: "Bad message" (SSH_FX_BAD_MESSAGE)',
                'Update ReadFrom failed: sftp: "Bad message" (SSH_FX_BAD_MESSAGE)'):
        out = f"2026/10/18 17:16:45 ERROR : Artist/Album/01.mp3: Failed to copy: {err}\n"
        assert rclone_offload.refused_paths(out) == []


def test_a_folder_failure_is_read_as_one(stack):
    out = ('2026/10/18 17:16:45 ERROR : Artist/Album: Live/01.mp3: Failed to copy: Put '
           'mkParentDir failed: mkdir "/upload/downloader2/Artist/Album: Live" failed: '
           'sftp: "Bad message" (SSH_FX_BAD_MESSAGE)\n')
    assert rclone_offload._refusals(out) == {
        "Artist/Album: Live/01.mp3": ("SSH_FX_BAD_MESSAGE", True)}


# --------------------------------------------------------------------------- #
# The box's free space (remote_min_free_gb)
# --------------------------------------------------------------------------- #
@pytest.fixture
def small_box(stack, s, monkeypatch):
    """GB shrunk to 100 bytes: remote_min_free_gb = 1 is a 100-byte floor."""
    monkeypatch.setattr(rclone_offload, "_GB", 100)
    s.offload_remote_min_free_gb = 1
    return stack


def test_a_full_box_takes_nothing_and_says_so(small_box, s, caplog):
    small_box.rclone.capacity = 105               # 5 bytes above the floor
    _album(small_box, "Artist A/Album 1")         # 10 bytes
    with caplog.at_level("INFO", logger="soularr"):
        _run()
    st = _status()
    assert st["state"] == "overflow_full"
    assert "remote_min_free_gb" in st["detail"]
    assert st["remote_free_gb"] == round(105 / 100, 1)
    assert small_box.rclone.calls == []           # no move started
    assert (small_box.completed / "Artist A/Album 1/01.mp3").is_file()   # not claimed
    assert any("until the box has room" in r.getMessage() for r in caplog.records)


def test_only_what_fits_above_the_floor_is_claimed(small_box):
    small_box.rclone.capacity = 125               # 25 bytes of room
    for artist in ("A", "B", "C"):
        _album(small_box, f"Artist {artist}/Album")   # 10 bytes each
    _run()
    assert _arrived(small_box) == ["Artist A/Album/01.mp3", "Artist B/Album/01.mp3"]
    assert (small_box.completed / "Artist C/Album/01.mp3").is_file()
    assert _status()["state"] == "overflow_full"


def test_a_later_batch_waits_when_the_box_fills(small_box, s):
    # Measured again before each batch: the first one filled the box.
    for n in ("000001", "000002"):
        d = small_box.completed / rclone_offload.CLAIM_DIR / n / f"Artist {n}" / "Album"
        d.mkdir(parents=True)
        (d / "01.mp3").write_bytes(b"x" * 10)
    small_box.rclone.capacity = 115               # room for one
    s.disk_pause_event.clear()
    _run()
    assert _arrived(small_box) == ["Artist 000001/Album/01.mp3"]
    assert rclone_offload._batches() == ["000002"]
    assert _status()["state"] == "overflow_full"
    assert len(small_box.rclone.abouts) == 2


def test_a_full_box_keeps_the_stack_paused(small_box, s):
    small_box.rclone.capacity = 115
    for artist in ("A", "B"):
        _album(small_box, f"Artist {artist}/Album")
    _run()                                        # A goes, B is left local
    d = small_box.completed / rclone_offload.CLAIM_DIR / "000009" / "Artist C"
    d.mkdir(parents=True)
    (d / "01.mp3").write_bytes(b"x" * 10)         # a claimed batch that cannot go
    _run(now=5000)
    assert _status()["state"] == "overflow_full"
    assert s.check_disk_gate() is True


def test_the_box_with_room_again_moves_what_waited(small_box, caplog):
    small_box.rclone.capacity = 105
    _album(small_box, "Artist A/Album 1")
    _run(now=1000)
    small_box.rclone.capacity = 10 ** 6
    assert _run(now=1000 + 600) is True           # after retry_interval
    assert _arrived(small_box) == ["Artist A/Album 1/01.mp3"]
    assert _status()["state"] == "idle"


def test_unreadable_free_space_moves_nothing(stack):
    stack.rclone.about_rc = 1
    _album(stack, "Artist A/Album 1")
    _run()
    st = _status()
    assert st["state"] == "unreachable"
    assert "cannot read the storage box's free space" in st["detail"]
    assert "not supported" in st["detail"]
    assert stack.rclone.calls == []


def test_a_zero_floor_turns_the_check_off(stack, s):
    s.offload_remote_min_free_gb = 0
    stack.rclone.about_rc = 1                     # a box that cannot answer
    _album(stack, "Artist A/Album 1")
    _run()
    assert stack.rclone.abouts == []
    assert _arrived(stack) == ["Artist A/Album 1/01.mp3"]


def test_a_free_space_timeout_is_not_waited_out_again_at_the_root(stack, monkeypatch):
    calls = []

    def hang(argv, **k):
        calls.append(argv)

        def communicate(timeout=None):
            if timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            return b"", b""
        return types.SimpleNamespace(returncode=None, communicate=communicate,
                                     kill=lambda: None)
    monkeypatch.setattr(rclone_offload, "_popen", hang)
    _album(stack, "Artist A/Album 1")
    _run()
    assert _status()["state"] == "unreachable"
    assert "timed out" in _status()["detail"]
    assert len(calls) == 1


def test_free_space_is_read_at_path_then_at_the_chroot_root(stack):
    stack.rclone.about_rc_for = {":sftp:/upload/downloader2": 3}   # not made yet
    _album(stack, "Artist A/Album 1")
    _run()
    assert stack.rclone.abouts[:2] == [":sftp:/upload/downloader2", ":sftp:/"]
    assert _arrived(stack) == ["Artist A/Album 1/01.mp3"]


def test_a_name_refused_after_every_rename_is_stuck_not_a_loop(stack):
    _bad_name(stack, "Artist A/Album 1", "01 Song.mp3")
    stack.rclone.refuse = lambda name: name.endswith(".mp3")
    _run()
    st = _status()
    assert st["state"] == "stuck"
    assert "SSH_FX_BAD_MESSAGE" in st["detail"]
    assert len(stack.rclone.calls) <= 1 + rclone_offload._RENAME_ROUNDS
    # Still on the stack, under its last name.
    left = [f for _, _, fs in os.walk(stack.completed) for f in fs]
    assert len(left) == 1 and left[0].endswith(".mp3")


@linux_names
def test_a_refused_folder_is_renamed(stack):
    _album(stack, "Artist A/Live. ")
    stack.rclone.refuse = _windows_box()
    _run()
    assert _arrived(stack) == ["Artist A/Live/01.mp3"]


@linux_names
def test_a_rename_never_overwrites_a_file_already_there(stack):
    _album(stack, "Artist A/Album 1")
    _bad_name(stack, "Artist A/Album 1", "01.mp3 ")
    stack.rclone.refuse = _windows_box()
    _run()
    assert _arrived(stack) == ["Artist A/Album 1/01 (2).mp3",
                               "Artist A/Album 1/01.mp3"]


def _batch_dir(stack, rel):
    d = stack.completed / rclone_offload.CLAIM_DIR / "000001" / rel
    d.mkdir(parents=True)
    return str(stack.completed / rclone_offload.CLAIM_DIR / "000001"), str(d)


def test_a_rename_never_takes_a_name_the_box_already_has(stack):
    # rclone has already moved the folder's other files to the box, so a name
    # free on the stack can still be taken there: renaming onto it would
    # overwrite the track already moved.
    batch, d = _batch_dir(stack, "Artist A/Album 1")
    held = stack.box / "upload/downloader2/Artist A/Album 1"
    held.mkdir(parents=True)
    (held / "01.mp3").write_bytes(b"moved earlier")
    assert rclone_offload._free_name(batch, d, "01.mp3") == "01 (2).mp3"
    assert stack.rclone.lookups[0] == ":sftp:/upload/downloader2/Artist A/Album 1/01.mp3"


def test_a_name_free_on_both_sides_is_kept(stack):
    batch, d = _batch_dir(stack, "Artist A/Album 1")
    assert rclone_offload._free_name(batch, d, "01.mp3") == "01.mp3"


def test_when_the_box_cannot_say_the_name_is_hashed(stack):
    batch, d = _batch_dir(stack, "Artist A/Album 1")
    stack.rclone.lookup_rc = 1                # connection failed
    name = rclone_offload._free_name(batch, d, "01.mp3")
    assert re.fullmatch(r"01 [0-9a-f]{8}\.mp3", name)


def test_a_hashed_name_never_overwrites_one_given_earlier(stack):
    # Two refused names that both become "a_.mp3" while the box cannot say:
    # the second must not get the first one's hashed name (a rename onto it
    # would overwrite that track on the stack).
    batch, d = _batch_dir(stack, "Artist A/Album 1")
    stack.rclone.lookup_rc = 1
    first = rclone_offload._free_name(batch, d, "a_.mp3")
    open(os.path.join(d, first), "wb").close()
    second = rclone_offload._free_name(batch, d, "a_.mp3")
    assert second != first and re.fullmatch(r"a_ [0-9a-f]{8}\.mp3", second)


@linux_names
def test_files_under_a_folder_renamed_this_round_are_renamed_too(stack):
    batch, d = _batch_dir(stack, "Artist A/Live. ")
    for name in ("01 a?.mp3", "02 b?.mp3"):
        open(os.path.join(d, name), "wb").close()
    err = 'Update Create failed: sftp: "Bad message" (SSH_FX_BAD_MESSAGE)'
    out = "".join(f"x ERROR : Artist A/Live. /{n}: Failed to copy: {err}\n"
                  for n in ("01 a?.mp3", "02 b?.mp3"))
    assert rclone_offload._rename_refused(batch, out) == 3
    assert sorted(os.listdir(os.path.join(batch, "Artist A", "Live"))) == [
        "01 a_.mp3", "02 b_.mp3"]


def test_other_failures_rename_nothing(stack):
    _bad_name(stack, "Artist A/Album 1", "01 Song.mp3")
    stack.rclone.rc = 1
    stack.rclone.stderr = (b"2026/10/18 17:16:45 ERROR : 01 Song.mp3: Failed to "
                           b"copy: connection reset\n")
    _run()
    assert len(stack.rclone.calls) == 1
    assert any(f == "01 Song.mp3" for _, _, fs in os.walk(stack.completed) for f in fs)


@pytest.mark.parametrize("name,safe", [
    ("Who? What.mp3", "Who_ What.mp3"),
    ('A "B" <C>|D*.mp3', "A _B_ _C__D_.mp3"),
    ("Live. ", "Live"),
    ("CON.mp3", "_CON.mp3"),
    ("nul", "_nul"),
    ("人にやさしく〜ダンス・.mp3", "人にやさしく〜ダンス・.mp3"),
])
def test_windows_safe(name, safe):
    assert rclone_offload.windows_safe(name) == safe


def test_refused_paths_reads_rclones_lines(stack):
    out = ('2026/10/18 17:16:45 ERROR : Artist: Live/人にやさしく〜ダンス・.mp3: Not '
           'deleting source as copy failed: Update Create failed: sftp: "Bad message" '
           '(SSH_FX_BAD_MESSAGE)\n'
           "2026/10/18 17:16:45 ERROR : Local file system at /x: not deleting "
           "directories as there were IO errors\n")
    assert rclone_offload.refused_paths(out) == ["Artist: Live/人にやさしく〜ダンス・.mp3"]


# --------------------------------------------------------------------------- #
# rclone's log
# --------------------------------------------------------------------------- #
def test_rclones_output_is_kept_in_its_log(stack, s):
    _album(stack, "Artist A/Album 1")
    _run(now=1000)
    _album(stack, "Artist B/Album 2")
    _run(now=2000)
    with open(s.rclone_log_path, encoding="utf-8") as f:
        assert f.read().count("Copied (new)") == 2       # appended, not replaced


def test_rclone_logs_each_file_and_its_progress(stack):
    _album(stack, "Artist A/Album 1")
    _run()
    argv, _env = stack.rclone.calls[0]
    assert argv[argv.index("--log-level") + 1] == "INFO"
    assert argv[argv.index("--stats") + 1] == "1m"


def test_a_failed_runs_errors_go_into_soularrs_log(stack, caplog):
    _bad_name(stack, "Artist A/Album 1", "01 Song.mp3")
    stack.rclone.refuse = lambda name: name.endswith(".mp3")
    with caplog.at_level("WARNING", logger="soularr"):
        _run()
    lines = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("rclone: ") and "SSH_FX_BAD_MESSAGE" in m for m in lines)
    assert any("renamed" in m for m in lines)


def test_the_panel_shows_the_first_error_not_the_retry_summary(stack):
    _bad_name(stack, "Artist A/Album 1", "01 Song.mp3")
    stack.rclone.refuse = lambda name: name.endswith(".mp3")
    _run()
    detail = _status()["detail"]
    assert ".mp3: Failed to copy" in detail
    assert "Attempt 3/3" not in detail


def test_a_big_log_is_set_aside_before_a_run(stack, s, monkeypatch):
    monkeypatch.setattr(rclone_offload, "LOG_KEEP_BYTES", 10)
    with open(s.rclone_log_path, "w") as f:
        f.write("x" * 100)
    _album(stack, "Artist A/Album 1")
    _run()
    assert os.path.getsize(s.rclone_log_path + ".1") == 100
    assert os.path.getsize(s.rclone_log_path) < 100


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

    def slow(argv, **k):
        if argv[1] == "move":
            clock[0] += 900                  # the failing upload took 15 minutes
        return real(argv, **k)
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


# --------------------------------------------------------------------------- #
# What PN left on the stack before it switched to mode = rclone
# --------------------------------------------------------------------------- #
def _pn_claimed(stack, rel, slot="a0", pipeline="pnbox", batch="20261019-1200",
                age_hours=48):
    # PN's layout: the slot IS the album folder, and <slot>.rel beside it names
    # where in processed_dir it came from. PN dates a claim by its BATCH folder.
    d = stack.completed / ".pn-claim" / pipeline / batch / slot
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"x")
    d.with_name(d.name + ".rel").write_text(rel)
    old = time.time() - age_hours * 3600
    os.utime(d.parent, (old, old))
    return d


def _pn_failed(stack, name="pnbox+20261015-0900+a0", day="2026-10-15"):
    d = stack.completed / ".pn-failed" / day / name
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"x")
    return d


def _said(caplog, folder):
    return [r.getMessage() for r in caplog.records if folder in r.getMessage()]


def test_albums_pn_left_claimed_are_reported_once(stack, caplog):
    # PN does not gather from a stack in mode = rclone once its last batch from
    # it is done, and rclone never moves a dot-folder: unsaid, these would sit
    # there for good. Looked at hourly, said again only when the count changes.
    _pn_claimed(stack, "Artist A/Album 1")
    _pn_claimed(stack, "Artist B/Album 2", slot="a1")
    with caplog.at_level("WARNING", logger="soularr"):
        _run(now=1000)
        _run(now=1000 + 2 * 3600)
    [warning] = _said(caplog, ".pn-claim")
    assert "2 album(s)" in warning


def test_a_claim_a_batch_may_still_finish_is_not_reported(stack, caplog):
    # PN finishes a batch in flight from a stack that switched (it keeps the
    # source for that batch), and caps a batch at 12 hours: a younger claim is
    # one PN may be pulling right now, and moving it back would race that.
    _pn_claimed(stack, "Artist A/Album 1", age_hours=1)
    with caplog.at_level("WARNING", logger="soularr"):
        _run()
    assert _said(caplog, ".pn-claim") == []


def test_more_albums_left_claimed_are_said_again(stack, caplog):
    _pn_claimed(stack, "Artist A/Album 1")
    with caplog.at_level("WARNING", logger="soularr"):
        _run(now=1000)
        _pn_claimed(stack, "Artist B/Album 2", batch="20261019-1300")
        _run(now=1000 + 2 * 3600)
    assert ["1 album(s)" in m for m in _said(caplog, ".pn-claim")] == [True, False]
    assert "2 album(s)" in _said(caplog, ".pn-claim")[1]


def test_moving_one_album_back_does_not_hide_the_rest(stack, caplog):
    # Moving a<N> out (as the warning asks) touches the batch folder; the rest of
    # that batch must stay counted rather than look young for another day.
    a0 = _pn_claimed(stack, "Artist A/Album 1")
    _pn_claimed(stack, "Artist B/Album 2", slot="a1")
    _pn_claimed(stack, "Artist C/Album 3", slot="a2")
    with caplog.at_level("WARNING", logger="soularr"):
        _run(now=1000)
        shutil.move(str(a0), str(stack.completed / "Artist A" / "Album 1"))
        os.utime(a0.parent)  # what the move does to the batch folder anyway
        _run(now=1000 + 2 * 3600)
    said = _said(caplog, ".pn-claim")
    assert len(said) == 2
    assert "3 album(s)" in said[0] and "2 album(s)" in said[1]


def test_albums_pn_already_pulled_are_not_reported(stack, caplog):
    # .committed holds what PN has already pulled; it deletes them itself.
    _pn_claimed(stack, "Artist A/Album 1", slot=".committed/a0")
    with caplog.at_level("WARNING", logger="soularr"):
        _run()
    assert _said(caplog, ".pn-claim") == []


def test_albums_pn_could_not_pull_are_reported(stack, caplog):
    # PN expires .pn-failed after StackFailedRetentionDays -- on a stack it
    # visits. Nothing expires them on this one now.
    _pn_failed(stack)
    _pn_failed(stack, name="pnbox+20261015-0900+a1")
    with caplog.at_level("WARNING", logger="soularr"):
        _run()
    [warning] = _said(caplog, ".pn-failed")
    assert "2 album(s)" in warning


def test_pn_claims_never_move_with_the_offload(stack):
    claimed = _pn_claimed(stack, "Artist A/Album 1")
    _album(stack, "Artist B/Album 2")
    _run()
    assert _arrived(stack) == ["Artist B/Album 2/01.mp3"]
    assert (claimed / "01.flac").exists()


def test_pn_claims_are_not_reported_under_an_unknown_mode(s, stack, caplog, monkeypatch):
    # An unknown mode is declared to Seekr as pn, so PN still gathers from this
    # stack: its claims are live, and moving one back would race PN's pull.
    monkeypatch.setattr(s, "offload_mode", "rclon")
    _pn_claimed(stack, "Artist A/Album 1")
    with caplog.at_level("WARNING", logger="soularr"):
        _run()
    assert _said(caplog, ".pn-claim") == []


def test_pn_claims_are_counted_once_the_checkin_is_answered(s, stack, caplog, monkeypatch):
    # Before that, Seekr still lists this stack as pn and PN may claim more.
    joined = [False]
    monkeypatch.setattr(s.registration, "has_joined", lambda: joined[0])
    _pn_claimed(stack, "Artist A/Album 1")
    with caplog.at_level("WARNING", logger="soularr"):
        _run(now=1000)
        assert _said(caplog, ".pn-claim") == []
        joined[0] = True
        _run(now=5000)
    [warning] = _said(caplog, ".pn-claim")
    assert "1 album(s)" in warning


def test_pn_claims_wait_for_seekr_to_store_the_rclone_mode(s, stack, caplog, monkeypatch):
    # In the fleet, joining is not enough: an old Seekr drops the mode and PN
    # goes on gathering here, and a live reload to rclone reaches Seekr only at
    # the next check-in. Until Seekr answers with rclone, every claim may be live.
    ack = [""]
    monkeypatch.setattr(s.registration, "is_configured", lambda: True)
    monkeypatch.setattr(s.registration, "has_joined", lambda: True)
    monkeypatch.setattr(s.registration, "offload_mode_acknowledged", lambda: ack[0])
    _pn_claimed(stack, "Artist A/Album 1")
    with caplog.at_level("WARNING", logger="soularr"):
        _run(now=1000)
        ack[0] = "pn"
        _run(now=5000)
        assert _said(caplog, ".pn-claim") == []
        ack[0] = "rclone"
        _run(now=9000)
    [warning] = _said(caplog, ".pn-claim")
    assert "1 album(s)" in warning
