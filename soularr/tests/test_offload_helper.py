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


def run(cmd, root, *args):
    with open(HELPER, "rb") as fh:
        script = fh.read().replace(b"\r\n", b"\n")
    proc = subprocess.run([BASH, "-s", "--", cmd, bp(root), *args],
                          input=script, capture_output=True, timeout=60)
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
