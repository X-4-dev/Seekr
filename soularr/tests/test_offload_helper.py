"""The box-side helper, run for real under bash against a real directory.

Overflow offload spec 3.4 step 3 and 3.6. mkdir is the exclusive reservation;
mv -T lands an album on OUR OWN empty reservation, so it appears complete or not
at all.
"""
import os
import re
import shutil
import subprocess
import sys
import threading
import time

import pytest

HELPER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "soularr", "offload_helper.sh")


def _find_bash():
    if os.environ.get("SOULARR_TEST_BASH"):
        return os.environ["SOULARR_TEST_BASH"]
    if sys.platform == "win32":
        # NOT shutil.which: C:\Windows\System32\bash.exe is the WSL launcher,
        # which sees a different filesystem.
        for c in (r"C:\Program Files\Git\bin\bash.exe",
                  r"C:\Program Files\Git\usr\bin\bash.exe"):
            if os.path.exists(c):
                return c
        return None
    return shutil.which("bash")


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash for the helper")


def bp(p):
    """A path as Git Bash spells it (C:\\x -> /c/x); unchanged on Linux."""
    p = str(p).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    return f"/{m.group(1).lower()}/{m.group(2)}" if m else p


NO_QUOTA = ["KERNEL 6.1.0", "Q user errno ESRCH", "Q group errno ESRCH"]
_ENV = {}
_stub_seq = [0]


def q(*lines, kernel="6.1.0"):
    """The quota snippet's raw output (spec 2026-09-27 §4) for a stub to print."""
    return [f"KERNEL {kernel}", *lines]


def write_stub(directory, lines, rc=0):
    """A stand-in for python3 that prints LINES and exits RC. LF only: a CRLF
    heredoc terminator is 'EOF\\r' to bash and the stub would never end."""
    _stub_seq[0] += 1
    path = os.path.join(str(directory), f"py_stub_{_stub_seq[0]}")
    body = "#!/usr/bin/env bash\ncat <<'EOF'\n" + "\n".join(lines) + "\nEOF\n"
    if rc:
        body += f"exit {rc}\n"
    with open(path, "w", newline="\n") as fh:
        fh.write(body)
    os.chmod(path, 0o755)
    return bp(path)


@pytest.fixture(autouse=True)
def _hermetic_python(tmp_path, monkeypatch):
    # Every helper call gets a no-quota stub unless the test passes python=.
    monkeypatch.setitem(_ENV, "OFFLOAD_PYTHON", write_stub(tmp_path, NO_QUOTA))


def run(cmd, root, *args, python=None):
    """Run the helper. python=None: the no-quota stub; python="": the box's own
    python3 (the real snippet); anything else: that interpreter path."""
    env = dict(os.environ, **_ENV)
    if python == "":
        env.pop("OFFLOAD_PYTHON", None)
    elif python is not None:
        env["OFFLOAD_PYTHON"] = python
    with open(HELPER, "rb") as fh:
        script = fh.read().replace(b"\r\n", b"\n")
    proc = subprocess.run([BASH, "-s", "--", cmd, bp(root), *args],
                          input=script, capture_output=True, timeout=60, env=env)
    return proc.stdout.decode("utf-8").splitlines()


def mk(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "overflow"
    root.mkdir()
    return root


def incoming(box, oid, unit):
    return box / ".pn-incoming" / oid / unit


def test_every_reply_ends_with_a_sentinel(box):
    assert run("df", box)[-1] == "OFFLOAD_OK"
    assert run("nonsense", box)[-1].startswith("OFFLOAD_ERR")
    assert run("df", box / "missing")[-1].startswith("OFFLOAD_ERR")


def test_df_reports_bytes(box):
    lines = run("df", box)
    assert int(lines[0]) > 0


# --- capacity: the quota, not the filesystem (spec 2026-09-27 §4) ------------
# The test directory's real filesystem has GBs free, so these small stub limits
# are always the binding figure.
@pytest.mark.parametrize("stub,want", [
    # soft limit wins over hard: 100KiB soft - 1024 used
    (q("Q user ok 100 200 1024 0 0 1", "Q group errno ESRCH"), 100 * 1024 - 1024),
    # no soft limit: the hard one applies
    (q("Q user ok 0 200 1024 0 0 1", "Q group errno ESRCH"), 200 * 1024 - 1024),
    # soft set ABOVE hard (misconfigured): the hard one still binds
    (q("Q user ok 300 200 1024 0 0 1", "Q group errno ESRCH"), 200 * 1024 - 1024),
    # past soft (in grace): full, never negative
    (q("Q user ok 1 2 999999 0 0 1", "Q group errno ESRCH"), 0),
    # user and group both limited: the smaller room wins
    (q("Q user ok 100 0 0 0 0 1", "Q group ok 50 0 0 0 0 1"), 50 * 1024),
    (q("Q user ok 100 0 0 0 0 1", "Q group errno EOPNOTSUPP"), 100 * 1024),
    (q("Q user ok 100 0 0 0 0 1", "Q group errno ENOTSUP"), 100 * 1024),
])
def test_df_is_bounded_by_the_quota(box, tmp_path, stub, want):
    assert run("df", box, python=write_stub(tmp_path, stub)) == [str(want), "OFFLOAD_OK"]


def test_df_without_any_limit_is_the_filesystem_figure(box, tmp_path):
    lines = run("df", box, python=write_stub(
        tmp_path, q("Q user ok 0 0 5 0 0 1", "Q group errno ESRCH")))
    assert lines[-1] == "OFFLOAD_OK"
    assert int(lines[0]) > 100 * 1024 * 1024          # the fs, not a stub limit


@pytest.mark.parametrize("kernel,none", [
    ("6.1.0-49-amd64", True),
    ("5.14.0-362.el9.x86_64", True),                  # the boundary
    ("5.15.0", True),
    ("5.9.0", False),                                 # 9 < 14: numeric, not string
    ("4.19.0-27-amd64", False),
])
def test_enosys_means_none_only_on_a_kernel_with_quotactl_fd(box, tmp_path, kernel, none):
    lines = run("df", box, python=write_stub(tmp_path, q(
        "Q user errno ENOSYS", "Q group errno ENOSYS", kernel=kernel)))
    if none:
        assert lines[-1] == "OFFLOAD_OK" and int(lines[0]) > 100 * 1024 * 1024
    else:
        assert len(lines) == 1 and lines[0].startswith("OFFLOAD_ERR")
        assert "ENOSYS" in lines[0] and kernel in lines[0]


@pytest.mark.parametrize("stub,rc,why", [
    # Review Focus 5: a box that is itself a container -- named, not guessed
    (q("Q user errno EPERM", "Q group errno ESRCH"), 0, "seccomp"),
    (q("Q user errno ESRCH", "Q group errno EACCES"), 0, "quota group: cannot read it (EACCES)"),
    (["hello"], 0, "unexpected answer"),
    (q("Q user errno ESRCH"), 0, "no answer for group"),
    (q("Q group errno ESRCH"), 0, "no answer for user"),
    (q("Q user ok x 0 0 0 0 1", "Q group errno ESRCH"), 0, "unexpected answer"),
    (q("Q other errno ESRCH", "Q group errno ESRCH"), 0, "unexpected answer"),
    (NO_QUOTA, 1, "exited 1"),                        # python crashed after printing
])
def test_an_unknowable_quota_fails_closed(box, tmp_path, stub, rc, why):
    # Spec Q3: NEVER a number -- the filesystem figure is exactly the wrong
    # answer a quota'd box gives (62TB on a 500GiB account).
    lines = run("df", box, python=write_stub(tmp_path, stub, rc=rc))
    assert len(lines) == 1 and lines[0].startswith("OFFLOAD_ERR")
    assert why in lines[0]


def test_a_missing_python_fails_closed(box):
    lines = run("df", box, python="/nonexistent/python3")
    assert len(lines) == 1 and lines[0].startswith("OFFLOAD_ERR")
    assert "python3 is required" in lines[0]


def test_a_python_that_fails_names_its_error_not_a_missing_python(box, tmp_path):
    # Final review M3: python IS there but the snippet failed (here it could not
    # open the root). Saying "python3 is required" would send the operator to
    # install something they already have.
    stub = write_stub(tmp_path, ["KERNEL 6.1.0",
                                 "ERR PermissionError: [Errno 13] Permission denied"], rc=3)
    lines = run("df", box, python=stub)
    assert len(lines) == 1 and lines[0].startswith("OFFLOAD_ERR")
    assert "exited 3: PermissionError: [Errno 13] Permission denied" in lines[0]
    assert "required" not in lines[0]


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="quotactl_fd is Linux-only")
def test_the_real_snippet_answers_on_this_filesystem(box):
    # CI's filesystem has no quota: ESRCH (ext4/xfs) or ENOSYS (old tmpfs),
    # both "none" on a 5.14+ kernel -- this runs the REAL syscall.
    lines = run("df", box, python="")
    assert lines[-1] == "OFFLOAD_OK", lines
    assert int(lines[0]) > 0
    lines = run("probe", box, python="")
    assert lines[-1] == "OFFLOAD_OK", lines
    assert any(l.startswith("INFO quota user ") for l in lines)


def test_state(box):
    assert run("state", box, "s+1")[0] == "absent"
    mk(str(incoming(box, "s+1", "Artist") / "Album" / "01.flac"))
    assert run("state", box, "s+1")[0] == "incoming"


def test_finalize_places_each_album_of_a_nested_unit(box):
    mk(str(incoming(box, "s+1", "Björk") / "Homogenic" / "01.flac"))
    mk(str(incoming(box, "s+1", "Björk") / "Post" / "01.flac"))
    lines = run("finalize", box, "s+1")
    assert lines[-1] == "OFFLOAD_OK"
    assert (box / "Björk" / "Homogenic" / "01.flac").exists()
    assert (box / "Björk" / "Post" / "01.flac").exists()
    assert run("state", box, "s+1")[0] == "done"


def test_loose_artist_files_do_not_make_an_artist_folder_one_album(box):
    # Review minor 5: an artist.jpg or .DS_Store beside the album folders made
    # the whole unit "an album" -- placed as "Björk (2)" beside the Björk the
    # box already held, so PN pulled "Björk (2)/Post" under the wrong artist.
    mk(str(box / "Björk" / "Homogenic" / "01.flac"), b"old")
    unit = incoming(box, "s+1", "Björk")
    mk(str(unit / "Post" / "01.flac"))
    mk(str(unit / "artist.jpg"), b"img")
    mk(str(unit / ".DS_Store"), b"junk")
    lines = run("finalize", box, "s+1")
    assert lines[-1] == "OFFLOAD_OK", lines
    assert (box / "Björk" / "Post" / "01.flac").exists()
    assert (box / "Björk" / "artist.jpg").read_bytes() == b"img"
    assert not (box / "Björk (2)").exists()
    assert not (box / "Björk" / ".DS_Store").exists()      # junk is dropped


def test_a_loose_artist_file_never_overwrites_the_boxs_own(box):
    mk(str(box / "Björk" / "artist.jpg"), b"theirs")
    mk(str(incoming(box, "s+1", "Björk") / "Post" / "01.flac"))
    mk(str(incoming(box, "s+1", "Björk") / "artist.jpg"), b"mine")
    assert run("finalize", box, "s+1")[-1] == "OFFLOAD_OK"
    kept = sorted(p.read_bytes() for p in (box / "Björk").iterdir() if p.is_file())
    assert kept == [b"mine", b"theirs"]


def test_a_unit_of_files_without_audio_or_subfolders_is_still_one_album(box):
    mk(str(incoming(box, "s+1", "Booklet") / "scan.pdf"), b"pdf")
    assert run("finalize", box, "s+1")[-1] == "OFFLOAD_OK"
    assert (box / "Booklet" / "scan.pdf").exists()


def test_a_parent_swept_away_mid_reservation_keeps_its_name(box, tmp_path):
    # Review minor 9: PN's empty-directory sweep can remove the artist folder
    # reserve() just created, between its `mkdir -p` and the album's `mkdir`.
    # That failure is not "name taken"; it must retry the SAME name, never
    # fall through to "Homogenic (2)".
    hook = tmp_path / "sweep_hook.sh"
    with open(hook, "w", newline="\n") as fh:
        fh.write('mkdir() {\n'
                 '  if [ -z "${_SWEPT:-}" ] && [ "$1" = "--" ] && [ "${2##*/}" = "Homogenic" ]; then\n'
                 '    _SWEPT=1; command rmdir -- "${2%/*}"\n'
                 '  fi\n'
                 '  command mkdir "$@"\n'
                 '}\n')
    mk(str(incoming(box, "s+1", "Björk") / "Homogenic" / "01.flac"))
    _ENV["BASH_ENV"] = bp(hook)
    try:
        lines = run("finalize", box, "s+1")
    finally:
        _ENV.pop("BASH_ENV")
    assert lines[-1] == "OFFLOAD_OK", lines
    assert (box / "Björk" / "Homogenic" / "01.flac").exists()
    assert not (box / "Björk" / "Homogenic (2)").exists()


def test_a_taken_album_name_gets_a_suffix_never_a_merge(box):
    mk(str(box / "Artist" / "Album" / "01.flac"), b"old")
    mk(str(incoming(box, "s+1", "Artist") / "Album" / "01.flac"), b"new")
    run("finalize", box, "s+1")
    assert (box / "Artist" / "Album" / "01.flac").read_bytes() == b"old"
    assert (box / "Artist" / "Album (2)" / "01.flac").read_bytes() == b"new"


def test_an_existing_EMPTY_directory_is_not_landed_on(box):
    # rename(2) would silently replace it, and that directory is not ours.
    (box / "Artist" / "Album").mkdir(parents=True)
    mk(str(incoming(box, "s+1", "Artist") / "Album" / "01.flac"))
    run("finalize", box, "s+1")
    assert (box / "Artist" / "Album (2)" / "01.flac").exists()


def test_a_flat_unit_is_one_album(box):
    mk(str(box / "Single" / "01.flac"), b"old")
    mk(str(incoming(box, "s+1", "Single") / "01.flac"), b"new")
    run("finalize", box, "s+1")
    assert (box / "Single (2)" / "01.flac").read_bytes() == b"new"


def test_finalize_is_idempotent_after_a_partial_run(box):
    mk(str(box / "A" / "One" / "01.flac"))            # already placed earlier
    mk(str(incoming(box, "s+1", "A") / "Two" / "01.flac"))
    assert run("finalize", box, "s+1")[-1] == "OFFLOAD_OK"
    assert (box / "A" / "Two" / "01.flac").exists()
    assert run("finalize", box, "s+1")[-1] == "OFFLOAD_OK"   # receipt: no-op


@pytest.mark.parametrize("artist,album", [
    ("Guns N' Roses", "[1987] Appetite for Destruction"),
    ("-Ziq", "Lunatic Harness"),
    # Every name here must also be legal on NTFS (no " ? * < > |), because the
    # suite runs on Windows too. $HOME and backticks prove nothing is expanded.
    ("A  B", "It's $HOME & `date`"),
])
def test_awkward_names_survive(box, artist, album):
    mk(str(incoming(box, "s+1", artist) / album / "01.flac"))
    assert run("finalize", box, "s+1")[-1] == "OFFLOAD_OK"
    assert (box / artist / album / "01.flac").exists()


def test_ack_refuses_without_a_receipt(box):
    mk(str(incoming(box, "s+1", "A") / "B" / "01.flac"))
    assert run("ack", box, "s+1")[-1].startswith("OFFLOAD_ERR")
    assert incoming(box, "s+1", "A").exists()


def test_ack_removes_a_finalized_incoming(box):
    mk(str(incoming(box, "s+1", "A") / "B" / "01.flac"))
    run("finalize", box, "s+1")
    assert run("ack", box, "s+1")[-1] == "OFFLOAD_OK"
    assert not (box / ".pn-incoming" / "s+1").exists()


def _age(path, days):
    past = time.time() - days * 86400
    for dirpath, dirnames, filenames in os.walk(path):
        for n in dirnames + filenames:
            os.utime(os.path.join(dirpath, n), (past, past))
    os.utime(path, (past, past))


def test_sweep_removes_only_old_unkept_dirs_of_its_own_prefix(box):
    for oid in ("s1+old", "s1+young", "s1+kept", "s2+old"):
        mk(str(box / ".pn-incoming" / oid / "A" / "01.flac"))
    for oid in ("s1+old", "s1+kept", "s2+old"):
        _age(box / ".pn-incoming" / oid, 2)
    lines = run("sweep", box, "s1+", "1440", "s1+kept")
    assert lines[-1] == "OFFLOAD_OK" and lines[0] == "1"
    left = sorted(os.listdir(box / ".pn-incoming"))
    assert left == ["s1+kept", "s1+young", "s2+old"]


def test_held_counts_albums_and_bytes_visible_to_pn(box):
    mk(str(box / "Artist" / "One" / "01.flac"), b"12345")
    mk(str(box / "Artist" / "Two" / "01.flac"), b"12345")
    mk(str(box / "Single" / "01.flac"), b"12345")
    mk(str(box / ".pn-claim" / "pn" / "x" / "01.flac"), b"ignored")
    mk(str(box / ".pn-incoming" / "s+1" / "A" / "01.flac"), b"ignored")
    lines = run("held", box)
    assert lines[-1] == "OFFLOAD_OK"
    assert "ALBUMS 3" in lines
    assert int([l for l in lines if l.startswith("BYTES ")][0].split()[1]) >= 15


def test_held_counts_an_artist_folder_with_loose_files_by_album(box):
    mk(str(box / "Artist" / "One" / "01.flac"))
    mk(str(box / "Artist" / "Two" / "01.flac"))
    mk(str(box / "Artist" / "artist.jpg"))
    assert "ALBUMS 2" in run("held", box)


# --- final review C1/C2: one incoming dir is reused by every claim of a name ---
def test_finalize_after_a_stale_receipt_still_places_new_albums(box):
    # C1: a lost ack left `.done` behind; the NEXT claim of the same unit must
    # not be waved through by it, or Soularr deletes the only local copy.
    mk(str(incoming(box, "s+1", "A") / "Old" / "01.flac"))
    run("finalize", box, "s+1")                       # writes the receipt
    mk(str(incoming(box, "s+1", "A") / "New" / "01.flac"))
    assert run("finalize", box, "s+1")[-1] == "OFFLOAD_OK"
    assert (box / "A" / "New" / "01.flac").exists()


def test_prepare_clears_the_receipt_and_stale_siblings_but_keeps_the_unit(box):
    # C2: leftovers from an earlier claim of the same name must not ride along.
    mk(str(incoming(box, "s+1", "A") / "Partial" / "01.flac"))
    mk(str(box / ".pn-incoming" / "s+1" / "OtherUnit" / "x.flac"))
    (box / ".pn-incoming" / "s+1" / ".done").write_text("")
    assert run("prepare", box, "s+1", "A")[-1] == "OFFLOAD_OK"
    assert sorted(os.listdir(box / ".pn-incoming" / "s+1")) == ["A"]
    assert (incoming(box, "s+1", "A") / "Partial" / "01.flac").exists()  # resume


def test_prepare_creates_the_incoming_dir(box):
    assert run("prepare", box, "s+2", "B")[-1] == "OFFLOAD_OK"
    assert (box / ".pn-incoming" / "s+2").is_dir()


# --- probe (spec 2026-09-27 §5) ------------------------------------------------
def test_probe_passes_on_a_plain_directory_and_leaves_nothing(box):
    lines = run("probe", box)
    assert lines[-1] == "OFFLOAD_OK", lines
    assert "INFO quota user none (ESRCH)" in lines
    assert "INFO quota group none (ESRCH)" in lines
    assert any(l.startswith("INFO bash ") for l in lines)
    assert any(l.startswith("INFO filesystem free ") for l in lines)
    assert any(l.startswith("INFO effective free ") for l in lines)
    assert os.listdir(box / ".pn-incoming") == []          # no .probe-* left


def test_probe_reports_the_effective_quota_figure(box, tmp_path):
    lines = run("probe", box, python=write_stub(
        tmp_path, q("Q user ok 100 0 24 0 0 1", "Q group errno ESRCH")))
    assert lines[-1] == "OFFLOAD_OK"
    assert "INFO quota user limit 102400 used 24" in lines
    assert "INFO effective free 102376" in lines


def test_probe_fails_closed_on_an_unreadable_quota(box, tmp_path):
    lines = run("probe", box, python=write_stub(
        tmp_path, q("Q user errno EPERM", "Q group errno ESRCH")))
    assert len(lines) == 1
    assert lines[0].startswith("OFFLOAD_ERR quota user: cannot read it (EPERM")
    assert os.listdir(box / ".pn-incoming") == []


def test_probe_warns_about_an_inode_limit_and_still_passes(box, tmp_path):
    lines = run("probe", box, python=write_stub(
        tmp_path, q("Q user ok 0 0 5 100 200 7", "Q group errno ESRCH")))
    assert lines[-1] == "OFFLOAD_OK"
    assert any(l.startswith("WARN quota user has an inode limit") for l in lines)


def test_probe_needs_the_root_to_exist(box):
    assert run("probe", box / "missing")[-1].startswith("OFFLOAD_ERR")


def test_concurrent_probes_all_pass_and_leave_nothing(box):
    # Review Focus 1: on a jailshell box every ssh session is PID 1 in its own
    # namespace, so stacks sharing a box probe with the SAME $$. The scratch
    # name must not rely on it.
    results = [None] * 6

    def one(i):
        results[i] = run("probe", box)[-1]

    threads = [threading.Thread(target=one, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert results == ["OFFLOAD_OK"] * 6
    assert os.listdir(box / ".pn-incoming") == []
