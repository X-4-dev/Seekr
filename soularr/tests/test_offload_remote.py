"""offload.py's key helpers and the ssh/rclone remote layer, with the
subprocess calls faked. The real protocol is pinned by test_offload_helper.py."""
import base64
import hashlib
import subprocess
import types

import pytest

from soularr import offload


def test_overflow_key_matches_the_pn_parity_vector():
    # Repeated verbatim in tools/pn-pipeline/tests/FleetOverflow.Tests.ps1.
    key = offload.overflow_key("ssh-ed25519 255 SHA256:AAAA", "/srv//overflow/")
    assert key == "AAAA|/srv/overflow"
    assert "ovf-" + hashlib.sha256(key.encode()).hexdigest()[:8] == "ovf-74f2f1bb"


def test_a_digest_without_its_prefix_reads_the_same():
    assert offload.fingerprint_digest("ssh-ed25519 255 AAAA") == "AAAA"
    assert offload.normalise_path("/") == "/"


def test_known_hosts_digest_is_what_ssh_and_winscp_print(tmp_path):
    blob = b"\x00\x00\x00\x0bssh-ed25519" + bytes(range(32))
    b64 = base64.b64encode(blob).decode()
    kh = tmp_path / "known_hosts"
    kh.write_text(f"# comment\n@revoked * ssh-ed25519 {b64}\n"
                  f"box.example.net ssh-ed25519 {b64}\n")
    want = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    # @revoked/@cert-authority lines are NOT pins and must not count.
    assert offload.known_hosts_digests(str(kh)) == {want}


def test_a_revoked_key_alone_is_not_a_pin(tmp_path):
    blob = b"\x00\x00\x00\x0bssh-ed25519" + bytes(range(32))
    kh = tmp_path / "known_hosts"
    kh.write_text(f"@revoked * ssh-ed25519 {base64.b64encode(blob).decode()}\n")
    assert offload.known_hosts_digests(str(kh)) == set()


def test_parse_reply():
    assert offload.parse_reply("123\nOFFLOAD_OK\n", "df") == ["123"]
    with pytest.raises(offload.RemoteError, match="full"):
        offload.parse_reply("OFFLOAD_ERR box is full\n", "df")
    with pytest.raises(offload.RemoteError, match="no sentinel"):
        offload.parse_reply("123\n", "df")          # truncated: never a value


def _remote(run=None, popen=None):
    return offload.SshRemote(host="box.example.net", port=23, user="u123",
                             key_file="/k/id", known_hosts_file="/k/kh",
                             path="/home/overflow", run=run, popen=popen)


def test_every_remote_argument_is_quoted_for_the_remote_shell():
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["input"] = argv, kw["input"]
        return types.SimpleNamespace(stdout=b"absent\nOFFLOAD_OK\n", stderr=b"",
                                     returncode=0)

    assert _remote(run=run).state("stack1+abc 'x'") == "absent"
    remote_cmd = seen["argv"][-1]
    # ssh joins its remote argv into ONE string for the remote shell, so an
    # unquoted id with a space or a quote would be split or break the command.
    assert remote_cmd == "bash -s -- state /home/overflow 'stack1+abc '\"'\"'x'\"'\"''"
    assert "StrictHostKeyChecking=yes" in seen["argv"]
    assert "UserKnownHostsFile=/k/kh" in seen["argv"]
    assert b"\r" not in seen["input"]              # a CRLF checkout must not reach bash


def test_a_timeout_is_a_remote_error():
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    with pytest.raises(offload.RemoteError):
        _remote(run=run).free_bytes()


class _Proc:
    def __init__(self, polls, rc):
        self._polls, self.returncode, self.terminated = polls, None, False
        self._rc = rc

    def poll(self):
        if self._polls > 0:
            self._polls -= 1
            return None
        self.returncode = self._rc
        return self._rc

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


def test_copy_runs_rclone_into_the_hidden_incoming_dir():
    seen = {}

    def popen(argv, **kw):
        seen["argv"], seen["env"] = argv, kw["env"]
        return _Proc(polls=1, rc=0)

    _remote(popen=popen).copy("/c/.pn-offload/s+1/Björk", "s+1", "Björk",
                              lambda: False)
    assert seen["argv"][:3] == ["rclone", "copy", "/c/.pn-offload/s+1/Björk"]
    assert seen["argv"][3] == ":sftp:/home/overflow/.pn-incoming/s+1/Björk"
    assert seen["env"]["RCLONE_SFTP_HOST"] == "box.example.net"
    assert seen["env"]["RCLONE_SFTP_KNOWN_HOSTS_FILE"] == "/k/kh"


def test_a_failed_copy_raises():
    with pytest.raises(offload.RemoteError, match="rclone exited 1"):
        _remote(popen=lambda argv, **kw: _Proc(polls=0, rc=1)).copy(
            "/x", "s+1", "U", lambda: False)


def test_a_copy_stops_when_asked():
    proc = _Proc(polls=10**6, rc=0)
    with pytest.raises(offload.RemoteError, match="stopped"):
        _remote(popen=lambda argv, **kw: proc).copy("/x", "s+1", "U", lambda: True)
    assert proc.terminated
