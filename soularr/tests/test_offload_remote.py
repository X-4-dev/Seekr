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


def test_an_OFFLOAD_ERR_is_a_box_refusal_and_still_a_remote_error():
    with pytest.raises(offload.BoxRefused, match="full"):
        offload.parse_reply("OFFLOAD_ERR box is full\n", "df")
    assert issubclass(offload.BoxRefused, offload.RemoteError)


def test_a_missing_sentinel_is_not_a_box_refusal():
    # A truncated reply means the TRANSPORT failed (unreachable), not that the
    # box refused -- the probe gate treats the two differently.
    with pytest.raises(offload.RemoteError) as caught:
        offload.parse_reply("123\n", "df")
    assert not isinstance(caught.value, offload.BoxRefused)


def test_helper_keeps_the_refusal_class_through_its_stderr_rewrap():
    def run(argv, **kw):
        return types.SimpleNamespace(
            stdout=b"OFFLOAD_ERR quota user: cannot read it (EPERM)\n",
            stderr=b"a jailshell notice", returncode=0)
    with pytest.raises(offload.BoxRefused, match="EPERM.*jailshell notice"):
        _remote(run=run).probe()


def test_probe_sends_probe_and_returns_its_lines():
    seen = {}

    def run(argv, **kw):
        seen["cmd"] = argv[-1]
        return types.SimpleNamespace(stdout=b"INFO a\nWARN b\nOFFLOAD_OK\n",
                                     stderr=b"", returncode=0)
    assert _remote(run=run).probe() == ["INFO a", "WARN b"]
    assert seen["cmd"] == "bash -s -- probe /home/overflow"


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


def _ok_run(argv, **kw):
    return types.SimpleNamespace(stdout=b"OFFLOAD_OK\n", stderr=b"", returncode=0)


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

    _remote(run=_ok_run, popen=popen).copy("/c/.pn-offload/s+1/Björk", "s+1", "Björk",
                                           lambda: False)
    # SYNC, not copy (final review C2): files a failed earlier claim of the same
    # name left in the incoming dir must not be published with this one.
    assert seen["argv"][:3] == ["rclone", "sync", "/c/.pn-offload/s+1/Björk"]
    assert seen["argv"][3] == ":sftp:/home/overflow/.pn-incoming/s+1/Björk"
    assert seen["env"]["RCLONE_SFTP_HOST"] == "box.example.net"
    assert seen["env"]["RCLONE_SFTP_KNOWN_HOSTS_FILE"] == "/k/kh"


def test_a_failed_copy_raises():
    with pytest.raises(offload.RemoteError, match="rclone exited 1"):
        _remote(run=_ok_run, popen=lambda argv, **kw: _Proc(polls=0, rc=1)).copy(
            "/x", "s+1", "U", lambda: False)


def test_a_copy_stops_when_asked():
    proc = _Proc(polls=10**6, rc=0)
    with pytest.raises(offload.RemoteError, match="stopped"):
        _remote(run=_ok_run, popen=lambda argv, **kw: proc).copy("/x", "s+1", "U", lambda: True)
    assert proc.terminated


# --- a uid with no passwd entry (found by the test-environment drive) --------
# OpenSSH exits "No user exists for uid 1000" when the container runs as a uid
# /etc/passwd does not name -- which is how compose runs Soularr (`user:`).
class _FakePwd:
    def __init__(self, known):
        self.known = known

    def getpwuid(self, uid):
        if uid not in self.known:
            raise KeyError(uid)
        return ("someone",)


def _capture_env():
    seen = {}

    def run(argv, **kw):
        seen["env"] = kw.get("env")
        return types.SimpleNamespace(stdout=b"123\nOFFLOAD_OK\n", stderr=b"",
                                     returncode=0)
    return seen, run


def test_a_uid_without_a_passwd_entry_runs_ssh_under_nss_wrapper(monkeypatch, tmp_path):
    import os
    import sys
    monkeypatch.setattr(os, "getuid", lambda: 4242, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 4343, raising=False)
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd(known=set()))
    monkeypatch.setattr(offload, "_nss_wrapper_lib", lambda: "/usr/lib/x/libnss_wrapper.so")
    monkeypatch.setattr(offload.tempfile, "gettempdir", lambda: str(tmp_path))
    seen, run = _capture_env()
    assert _remote(run=run).free_bytes() == 123
    env = seen["env"]
    assert env["LD_PRELOAD"] == "/usr/lib/x/libnss_wrapper.so"
    with open(env["NSS_WRAPPER_PASSWD"], encoding="utf-8") as fh:
        assert ":4242:4343:" in fh.read()
    with open(env["NSS_WRAPPER_GROUP"], encoding="utf-8") as fh:
        assert ":4343:" in fh.read()


def test_a_uid_with_a_passwd_entry_runs_ssh_unchanged(monkeypatch):
    import os
    import sys
    monkeypatch.setattr(os, "getuid", lambda: 4242, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 4343, raising=False)
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd(known={4242}))
    seen, run = _capture_env()
    _remote(run=run).free_bytes()
    assert "LD_PRELOAD" not in (seen["env"] or {})


def test_no_passwd_entry_and_no_wrapper_names_the_fix(monkeypatch):
    import os
    import sys
    monkeypatch.setattr(os, "getuid", lambda: 4242, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 4343, raising=False)
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd(known=set()))
    monkeypatch.setattr(offload, "_nss_wrapper_lib", lambda: None)
    seen, run = _capture_env()
    with pytest.raises(offload.RemoteError, match="passwd"):
        _remote(run=run).free_bytes()


def test_a_known_hosts_type_mismatch_names_the_fix():
    # Found by the test-environment drive: Go's ssh (rclone) negotiates its own
    # preferred host-key type, so a known_hosts holding only the ed25519 key
    # fails with "knownhosts: key mismatch" although that key is right.
    class Proc(_Proc):
        pass

    def popen(argv, **kw):
        kw["stderr"].write(b"NewFs: couldn't connect SSH: ssh: handshake failed: "
                           b"knownhosts: key mismatch\n")
        return Proc(polls=0, rc=1)

    with pytest.raises(offload.RemoteError, match="every host key"):
        _remote(run=_ok_run, popen=popen).copy("/x", "s+1", "U", lambda: False)


def test_copy_prepares_the_incoming_dir_before_rclone_runs():
    order = []

    def run(argv, **kw):
        order.append(("helper", argv[-1]))
        return types.SimpleNamespace(stdout=b"OFFLOAD_OK\n", stderr=b"", returncode=0)

    def popen(argv, **kw):
        order.append(("rclone", argv[1]))
        return _Proc(polls=0, rc=0)

    _remote(run=run, popen=popen).copy("/x", "s+1", "Guns N' Roses", lambda: False)
    assert order[0][0] == "helper" and order[0][1].startswith("bash -s -- prepare ")
    assert "'s+1'" in order[0][1] or " s+1 " in order[0][1]
    assert order[1] == ("rclone", "sync")
