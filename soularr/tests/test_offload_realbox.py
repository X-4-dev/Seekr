"""move_unit through the production SshRemote.copy(), the REAL box-side helper
under bash, and a fake rclone that honours copy-vs-sync semantics.

Final review C1/C2: the incoming dir is keyed on the unit NAME, so every claim
of that name reuses it. FakeBox-based tests could not see what a reused dir
does; these run the real helper against a real directory.
"""
import os
import re
import shutil
import subprocess
import sys

import pytest

from soularr import offload

HELPER = offload.HELPER_PATH


def _find_bash():
    if os.environ.get("SOULARR_TEST_BASH"):
        return os.environ["SOULARR_TEST_BASH"]
    if sys.platform == "win32":
        for c in (r"C:\Program Files\Git\bin\bash.exe",
                  r"C:\Program Files\Git\usr\bin\bash.exe"):
            if os.path.exists(c):
                return c
        return None
    return shutil.which("bash")


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash for the helper")


def bp(p):
    p = str(p).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    return f"/{m.group(1).lower()}/{m.group(2)}" if m else p


class _Done:
    def __init__(self, rc):
        self.returncode = rc

    def poll(self):
        return self.returncode


class HelperRemote(offload.SshRemote):
    """The production remote with ssh replaced by local bash and rclone by a
    faithful fake: `copy` is additive, `sync` makes dest equal source."""

    def __init__(self, box, fail_ack=False, fail_copy=False):
        self.box, self.fail_ack, self.fail_copy = str(box), fail_ack, fail_copy
        super().__init__(host="h", port=22, user="u", key_file="k",
                         known_hosts_file="kh", path=bp(box), popen=self._rclone)

    def helper(self, command, *args, timeout=None):
        if command == "ack" and self.fail_ack:
            raise offload.RemoteError("ack: connection lost")
        with open(HELPER, "rb") as fh:
            script = fh.read().replace(b"\r\n", b"\n")
        proc = subprocess.run([BASH, "-s", "--", command, bp(self.box), *args],
                              input=script, capture_output=True, timeout=60)
        return offload.parse_reply(proc.stdout.decode("utf-8"), command)

    def _rclone(self, argv, **kw):
        verb, src, dest = argv[1], argv[2], argv[3]
        rel = dest.split(":sftp:", 1)[1][len(self.path) + 1:]
        target = os.path.join(self.box, *rel.split("/"))
        if verb == "sync" and os.path.exists(target):
            shutil.rmtree(target)
        shutil.copytree(src, target, dirs_exist_ok=True)
        return _Done(1 if self.fail_copy else 0)


@pytest.fixture
def stack(s, tmp_path):
    s.processed_dir = str(tmp_path / "completed")
    s.worker_name = "stack1"
    os.makedirs(s.processed_dir)
    (tmp_path / "box").mkdir()
    return tmp_path


def _album(stack, artist, album, data=b"audio"):
    d = stack / "completed" / artist / album
    d.mkdir(parents=True, exist_ok=True)
    (d / "01.flac").write_bytes(data)


def _unit(stack, name):
    return [u for u in offload.list_units(str(stack / "completed")) if u.name == name][0]


def _never():
    return False


def test_a_lost_ack_then_the_same_artist_again_loses_nothing(stack):
    # C1: the lost ack leaves a receipt; the next claim of the same artist must
    # still be placed before its only local copy is deleted.
    _album(stack, "Artist", "Old")
    assert offload.move_unit(HelperRemote(stack / "box", fail_ack=True),
                             _unit(stack, "Artist"), _never) == "moved"
    _album(stack, "Artist", "New", b"new audio")
    assert offload.move_unit(HelperRemote(stack / "box"),
                             _unit(stack, "Artist"), _never) == "moved"
    assert (stack / "box" / "Artist" / "Old" / "01.flac").exists()
    assert (stack / "box" / "Artist" / "New" / "01.flac").read_bytes() == b"new audio"


def test_an_album_pn_took_after_a_failed_copy_is_not_published_again(stack):
    # C2: a failed copy leaves Artist/{A,B} in incoming and the unit is restored.
    # PN then ships B from the stack. Re-offloading must publish A only.
    _album(stack, "Artist", "A")
    _album(stack, "Artist", "B")
    assert offload.move_unit(HelperRemote(stack / "box", fail_copy=True),
                             _unit(stack, "Artist"), _never) == "restored"
    shutil.rmtree(stack / "completed" / "Artist" / "B")      # PN took it
    assert offload.move_unit(HelperRemote(stack / "box"),
                             _unit(stack, "Artist"), _never) == "moved"
    assert (stack / "box" / "Artist" / "A" / "01.flac").exists()
    assert not (stack / "box" / "Artist" / "B").exists()


def test_a_stale_sibling_in_incoming_is_not_published(stack):
    # C2, the other shape: something else left in this claim's incoming dir.
    oid = offload.unit_id("Artist")
    stale = stack / "box" / ".pn-incoming" / oid / "Somebody Else" / "X"
    stale.mkdir(parents=True)
    (stale / "01.flac").write_bytes(b"stale")
    _album(stack, "Artist", "A")
    assert offload.move_unit(HelperRemote(stack / "box"),
                             _unit(stack, "Artist"), _never) == "moved"
    assert not (stack / "box" / "Somebody Else").exists()
