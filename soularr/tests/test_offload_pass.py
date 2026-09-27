"""The pass: target, caps, box full, unreachable; service gating; validation."""
import base64
import hashlib
import logging
import os
import threading
import types

import pytest

from soularr import offload


@pytest.fixture(autouse=True)
def _no_thread_outlives_a_test():
    yield
    offload.join(5)


class Box:
    """A fake box whose copy frees local space by the unit's size."""
    def __init__(self, free, disk, fail=None, free_after=None):
        self.free, self.disk, self.fail = free, disk, fail or set()
        self.free_after = list(free_after or [])
        self.moved = []

    def free_bytes(self):
        if "df" in self.fail:
            raise offload.RemoteError("unreachable")
        if self.free_after:
            self.free = self.free_after.pop(0)
        return self.free

    def copy(self, local_dir, oid, unit, should_stop):
        size = sum(os.path.getsize(os.path.join(d, f))
                   for d, _, fs in os.walk(local_dir) for f in fs)
        self.disk["free"] += size
        self.moved.append(unit)

    def finalize(self, oid):
        return []

    def ack(self, oid):
        pass

    def held(self):
        return (len(self.moved), 0)

    def sweep(self, prefix, keep, age):
        return 0


@pytest.fixture
def stack(s, tmp_path, monkeypatch):
    s.processed_dir = str(tmp_path / "completed")
    s.slskd_download_dir = str(tmp_path)
    s.worker_name = "stack1"
    s.disk_headroom_gb, s.disk_resume_gb = 1, 1
    s.offload_margin_gb = 0
    s.offload_max_gb_per_pass = 25
    s.offload_remote_min_free_gb = 0
    os.makedirs(s.processed_dir)
    disk = {"free": 0}
    monkeypatch.setattr(offload.diskguard, "disk_free_bytes", lambda p: disk["free"])
    # The target is in GB; make each test unit "1GB" by scaling the GB constant.
    monkeypatch.setattr(offload, "_GB", 100)
    return types.SimpleNamespace(root=tmp_path, disk=disk)


def _unit(stack, name, size, age):
    d = stack.root / "completed" / name / "A"
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"x" * size)
    t = 1_000_000 + age
    for p in (d / "01.flac", d, stack.root / "completed" / name):
        os.utime(p, (t, t))


def test_moves_newest_first_until_the_target_is_reached(stack):
    _unit(stack, "Oldest", 100, 1)
    _unit(stack, "Middle", 100, 2)
    _unit(stack, "Newest", 100, 3)
    stack.disk["free"] = 0          # target = (1 + 0) * 100 = 100 bytes
    box = Box(free=10**9, disk=stack.disk)
    offload.run_pass(box)
    assert box.moved == ["Newest"]
    assert offload.status_fields()["offload"]["state"] == "idle"


def test_stops_at_the_per_pass_cap(stack, s):
    s.disk_resume_gb = 10           # wants 1000 bytes
    s.offload_max_gb_per_pass = 2   # cap 200 bytes
    for i in range(5):
        _unit(stack, f"U{i}", 100, i)
    box = Box(free=10**9, disk=stack.disk)
    offload.run_pass(box)
    assert len(box.moved) == 2


def test_a_full_box_moves_nothing_and_says_so(stack, s):
    s.offload_remote_min_free_gb = 50   # 5000 bytes
    _unit(stack, "A", 100, 1)
    box = Box(free=4000, disk=stack.disk)
    offload.run_pass(box)
    assert box.moved == []
    assert offload.status_fields()["offload"]["state"] == "overflow_full"


def test_the_box_is_re_measured_before_every_unit(stack, s):
    # Another stack sharing the box fills it mid-pass.
    s.disk_resume_gb = 10
    s.offload_remote_min_free_gb = 1    # 100 bytes
    for i in range(3):
        _unit(stack, f"U{i}", 100, i)
    box = Box(free=10**6, disk=stack.disk, free_after=[10**6, 50])
    offload.run_pass(box)
    assert len(box.moved) == 1
    assert offload.status_fields()["offload"]["state"] == "overflow_full"


def test_an_unreachable_box_is_reported(stack):
    _unit(stack, "A", 100, 1)
    offload.run_pass(Box(free=0, disk=stack.disk, fail={"df"}))
    st = offload.status_fields()["offload"]
    assert st["state"] == "unreachable" and "unreachable" in st["detail"]


def test_a_refusal_from_df_mid_pass_reads_as_unreachable(stack):
    # Review Focus 4: the probe passed, then the quota became unreadable. The
    # pass must stop, report it and move nothing -- never crash, never guess.
    _unit(stack, "A", 100, 1)
    box = Box(free=0, disk=stack.disk)

    def refused():
        raise offload.BoxRefused("df: quota user: cannot read it (EPERM)")
    box.free_bytes = refused
    offload.run_pass(box)
    st = offload.status_fields()["offload"]
    assert st["state"] == "unreachable" and "EPERM" in st["detail"]
    assert box.moved == []


# --- validation --------------------------------------------------------------
@pytest.fixture
def valid(s, tmp_path, monkeypatch):
    blob = b"\x00\x00\x00\x0bssh-ed25519" + bytes(32)
    kh = tmp_path / "kh"
    kh.write_text(f"box ssh-ed25519 {base64.b64encode(blob).decode()}\n")
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    s.offload_sftp_host, s.offload_sftp_user = "box", "u"
    s.offload_sftp_key_file, s.offload_known_hosts_file = str(tmp_path / "id"), str(kh)
    s.offload_host_key_fingerprint = f"ssh-ed25519 255 SHA256:{digest}"
    s.offload_path = "/home/overflow"
    s.processed_dir = str(tmp_path / "completed")
    s.slskd_download_dir = str(tmp_path)
    os.makedirs(s.processed_dir)
    s.disk_headroom_gb = 10
    monkeypatch.setattr(offload, "_overflow_acknowledged", lambda: True)
    return s


def test_a_valid_configuration_validates(valid):
    assert offload.validate() == ""


def test_validation_names_each_cause(valid):
    valid.disk_headroom_gb = 0
    assert "disk_headroom_gb" in offload.validate()
    valid.disk_headroom_gb = 10
    valid.offload_host_key_fingerprint = "ssh-ed25519 255 SHA256:WRONG"
    assert "known_hosts" in offload.validate()


def test_no_ack_from_seekr_means_no_offload(valid, monkeypatch):
    monkeypatch.setattr(offload, "_overflow_acknowledged", lambda: False)
    assert "acknowledge" in offload.validate()


def test_different_devices_are_refused(valid, monkeypatch):
    monkeypatch.setattr(offload, "_same_device", lambda a, b: False)
    assert "device" in offload.validate()


# --- service -----------------------------------------------------------------
def test_service_does_nothing_when_unconfigured_and_nothing_is_left(s, tmp_path):
    s.processed_dir = str(tmp_path)
    assert offload.service(now=1000) is False


def test_service_runs_one_pass_at_a_time_and_respects_the_interval(valid, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(offload, "_work", lambda: gate.wait(5))
    assert offload.service(now=1000) is True
    assert offload.service(now=1001) is False        # still running
    gate.set()
    offload.join(5)
    assert offload.service(now=1002) is False        # inside retry_interval
    assert offload.service(now=1000 + 600) is True
    offload.join(5)


def test_a_pause_after_a_refresh_starts_a_pass_at_once(valid, monkeypatch, s):
    s.offload_enabled = True
    monkeypatch.setattr(offload, "_work", lambda: None)
    offload.service(now=1000)
    offload.join(5)
    offload._last_kind[0] = "refresh"
    s.disk_pause_event.set()
    assert offload.service(now=1001) is True
    offload.join(5)


def test_declaration_is_sent_even_while_disabled(valid):
    valid.offload_enabled = False
    d = offload.declaration()
    assert d == {"host": "box", "port": 22, "user": "u", "path": "/home/overflow",
                 "host_key": valid.offload_host_key_fingerprint}


def test_status_fields_shape(valid):
    st = offload.status_fields()["offload"]
    assert st["state"] in ("off", "idle", "offloading", "overflow_full",
                           "unreachable", "stuck", "invalid")


def test_a_stuck_or_invalid_pass_waits_the_interval_even_while_paused(valid, monkeypatch, s):
    # Final review I1: stuck/invalid are exactly when the stack IS paused; they
    # must not re-run ssh finalize + sweep + du on every 5s poll.
    s.offload_enabled = True
    s.disk_pause_event.set()
    monkeypatch.setattr(offload, "reconcile", lambda remote: 1)     # stuck
    monkeypatch.setattr(offload, "make_remote", lambda: types.SimpleNamespace(
        sweep=lambda *a: 0, held=lambda: (0, 0), free_bytes=lambda: 0,
        probe=lambda: []))
    assert offload.service(now=1000) is True
    offload.join(5)
    assert offload.status_fields()["offload"]["state"] == "stuck"
    assert offload.service(now=1005) is False


def test_shutdown_does_not_hold_the_stop_grace_period(monkeypatch):
    # Final review I2: cli stops the offloader FIRST; waiting 60s there would
    # let Docker SIGKILL the process before claims are released and the stack
    # checks out. Crash recovery covers every phase, so the wait is short.
    seen = {}
    monkeypatch.setattr(offload, "join", lambda timeout=None: seen.update(t=timeout))
    offload.shutdown()
    assert seen["t"] is not None and seen["t"] <= 10


# --- the box probe (spec 2026-09-27 §6) ----------------------------------------
class ProbeBox:
    """Just enough remote for _work(): a scripted probe, and a quiet rest."""
    def __init__(self, probe):
        self.probe_answer = probe          # lines to return, or an exception to raise
        self.probes = 0
        self.sweeps = 0
        self.held_answer = (0, 0)
        self.free_answer = 10 ** 12        # bytes, or an exception to raise

    def probe(self):
        self.probes += 1
        if isinstance(self.probe_answer, Exception):
            raise self.probe_answer
        return list(self.probe_answer)

    def sweep(self, *a):
        self.sweeps += 1
        return 0

    def held(self):
        return self.held_answer

    def free_bytes(self):
        if isinstance(self.free_answer, Exception):
            raise self.free_answer
        return self.free_answer


@pytest.fixture
def probing(valid, monkeypatch):
    """A valid, enabled, disk-paused stack whose passes are counted, not run."""
    valid.offload_enabled = True
    valid.disk_pause_event.set()
    seen = types.SimpleNamespace(passes=0, reconciles=0, box=ProbeBox(["INFO ok"]))
    monkeypatch.setattr(offload, "make_remote", lambda: seen.box)

    def reconcile(remote):
        seen.reconciles += 1
        return 0

    def run_pass(remote):
        seen.passes += 1
    monkeypatch.setattr(offload, "reconcile", reconcile)
    monkeypatch.setattr(offload, "run_pass", run_pass)
    return seen


def test_no_pass_runs_until_the_probe_passes(probing):
    probing.box.probe_answer = offload.BoxRefused("probe: find is not GNU findutils")
    offload._work()
    st = offload.status_fields()["offload"]
    assert probing.passes == 0
    assert st["state"] == "invalid"
    assert st["detail"] == "box probe: find is not GNU findutils"


def test_a_refused_probe_is_logged_once_and_waits_the_interval(probing, caplog):
    probing.box.probe_answer = offload.BoxRefused("probe: quota user: cannot read it (EPERM)")
    with caplog.at_level(logging.ERROR, logger="soularr"):
        assert offload.service(now=1000) is True
        offload.join(5)
        offload._work()                                # a later pass, same answer
    errors = [r for r in caplog.records if "box probe" in r.getMessage()]
    assert len(errors) == 1
    # Parent review I1: paused, yet NOT re-run on the next 5s poll.
    assert offload.service(now=1005) is False


def test_an_unreachable_probe_is_retried_then_lets_passes_through(probing, caplog):
    probing.box.probe_answer = offload.RemoteError("probe: no sentinel (empty reply)")
    with caplog.at_level(logging.WARNING, logger="soularr"):
        offload._work()
    st = offload.status_fields()["offload"]
    assert st["state"] == "unreachable" and probing.passes == 0
    assert not [r for r in caplog.records if "offload is OFF" in r.getMessage()]
    probing.box.probe_answer = ["INFO effective free 1"]
    offload._work()
    assert probing.passes == 1
    offload._work()
    assert probing.box.probes == 2                   # latched: not re-probed
    assert probing.passes == 2


def test_reconcile_still_runs_while_the_probe_fails(probing):
    probing.box.probe_answer = offload.BoxRefused("probe: bash 3.2.57 is older than 4")
    offload._work()
    assert probing.reconciles == 1


def test_a_refused_probe_is_visible_while_offloading_is_disabled(probing, caplog, s):
    # Review Focus 2 / DEPLOY step 5: the operator looks for `offload is OFF:`
    # with enabled = false, BEFORE enabling.
    s.offload_enabled = False
    probing.box.probe_answer = offload.BoxRefused(
        "probe: mv is not GNU coreutils (finalize needs mv -T)")
    with caplog.at_level(logging.ERROR, logger="soularr"):
        offload._work()
    assert offload.status_fields()["offload"]["state"] == "invalid"
    assert any("offload is OFF: box probe: mv is not GNU" in r.getMessage()
               for r in caplog.records)


def test_probe_lines_are_logged_at_their_level(probing, caplog):
    probing.box.probe_answer = ["INFO effective free 42",
                                "WARN quota user has an inode limit"]
    with caplog.at_level(logging.INFO, logger="soularr"):
        offload._work()
    got = {(r.levelno, r.getMessage()) for r in caplog.records}
    assert (logging.INFO, "offload: box probe: effective free 42") in got
    assert (logging.WARNING, "offload: box probe: quota user has an inode limit") in got


def test_a_refused_probe_still_sweeps_and_shows_what_the_box_holds(probing):
    # Final review M2 / parent O10: a retired box (enabled = false, keys kept)
    # is still drained by PN. If its probe starts failing -- here the quota
    # became unreadable, so df refuses too -- its backlog must stay VISIBLE and
    # its stale incoming copies swept; only new moves are refused.
    probing.box.probe_answer = offload.BoxRefused("probe: quota user: cannot read it (EPERM)")
    probing.box.held_answer = (3, 2 * 1024 ** 3)
    probing.box.free_answer = offload.BoxRefused("df: quota user: cannot read it (EPERM)")
    offload._work()
    st = offload.status_fields()["offload"]
    assert probing.passes == 0
    assert probing.box.sweeps == 1
    assert st["held_albums"] == 3 and st["held_gb"] == 2.0
    assert st["state"] == "invalid"                  # not masked by df's refusal
    assert st["detail"].startswith("box probe: ")


def test_stuck_claims_show_over_a_failing_probe(probing, monkeypatch):
    # Final review M2: `stuck` is the state that needs the operator's hands;
    # a failing probe must not hide it (the probe's ERROR is still logged).
    monkeypatch.setattr(offload, "reconcile", lambda remote: 1)
    probing.box.probe_answer = offload.BoxRefused("probe: bash 3.2.57 is older than 4")
    offload._work()
    assert offload.status_fields()["offload"]["state"] == "stuck"
    assert probing.passes == 0


def test_reset_forgets_a_passed_probe(probing):
    offload._work()
    assert offload._probed[0]
    offload.reset()
    assert not offload._probed[0]


@pytest.mark.parametrize("key,value", [
    ("offload_sftp_host", "other-box"),
    ("offload_sftp_port", 2222),
    ("offload_sftp_user", "someone"),
    ("offload_path", "/home/elsewhere"),
])
def test_a_box_changed_by_a_config_reload_is_probed_again(probing, s, key, value):
    # Final review I1: [Offload] reloads live, so a passed probe vouches only
    # for the box it ran against, never for the next one configured.
    offload._work()
    assert probing.box.probes == 1
    setattr(s, key, value)
    offload._work()
    assert probing.box.probes == 2
    offload._work()
    assert probing.box.probes == 2                   # latched for the new box


def test_a_pass_stops_when_the_space_came_back_during_the_claim(stack, monkeypatch):
    # Review minor 7: the claim waits on the beets lock; an import that held it
    # may have freed the space meanwhile. Nothing is claimed, the pass ends.
    _unit(stack, "A", 100, 1)
    box = Box(free=10 ** 9, disk=stack.disk)

    class FreesSpace:
        def __enter__(self):
            stack.disk["free"] = 10 ** 9            # beets moved things out
        def __exit__(self, *a):
            return False
    monkeypatch.setattr(offload, "_beets_lock", FreesSpace())
    offload.run_pass(box)
    assert box.moved == []
    assert (stack.root / "completed" / "A").exists()


def test_no_error_while_the_stack_waits_for_its_first_checkin(valid, monkeypatch, caplog):
    # Review minor 1: at every startup the offloader ran before the first
    # check-in answered and logged "offload is OFF: Seekr has not acknowledged"
    # at ERROR -- the line DEPLOY step 5 tells the operator to look for.
    monkeypatch.setattr(offload, "_overflow_acknowledged", lambda: False)
    monkeypatch.setattr(offload, "_has_joined", lambda: False)
    monkeypatch.setattr(offload, "reconcile", lambda remote: 0)
    with caplog.at_level(logging.INFO, logger="soularr"):
        offload._work()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not [r for r in caplog.records if "offload is OFF" in r.getMessage()]
    assert any("first check-in" in r.getMessage() for r in caplog.records)
    assert "first check-in" in offload.status_fields()["offload"]["detail"]


def test_a_joined_stack_whose_box_seekr_ignored_is_still_an_error(valid, monkeypatch, caplog):
    # Joined, but Seekr dropped the overflow field (an older Seekr): that IS
    # the operator's problem, and stays an ERROR.
    monkeypatch.setattr(offload, "_overflow_acknowledged", lambda: False)
    monkeypatch.setattr(offload, "_has_joined", lambda: True)
    monkeypatch.setattr(offload, "reconcile", lambda remote: 0)
    with caplog.at_level(logging.INFO, logger="soularr"):
        offload._work()
    assert any(r.levelno == logging.ERROR and "offload is OFF: Seekr has not acknowledged"
               in r.getMessage() for r in caplog.records)


# --- merge review (2026-09-27) ------------------------------------------------
@pytest.mark.parametrize("key", ["offload_sftp_user", "offload_path",
                                 "offload_host_key_fingerprint"])
def test_a_half_filled_section_is_not_declared(valid, key):
    # Seekr 422s an incomplete declaration and registration treats that as
    # fatal: an [Offload] still being filled in must not stop the stack.
    setattr(valid, key, "")
    assert offload.declaration() is None


def test_waiting_for_the_first_checkin_does_not_hold_a_paused_stack(valid, monkeypatch):
    monkeypatch.setattr(offload, "_overflow_acknowledged", lambda: False)
    monkeypatch.setattr(offload, "_has_joined", lambda: False)
    monkeypatch.setattr(offload, "reconcile", lambda remote: 0)
    offload._work()
    assert offload._last_kind[0] == "refresh"


def test_stuck_claims_while_waiting_for_the_checkin_stay_held(valid, monkeypatch):
    monkeypatch.setattr(offload, "_overflow_acknowledged", lambda: False)
    monkeypatch.setattr(offload, "_has_joined", lambda: False)
    monkeypatch.setattr(offload, "reconcile", lambda remote: 1)
    offload._work()
    assert offload._last_kind[0] == "held"
