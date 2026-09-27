"""Leftovers in .pn-offload after a crash, per phase (plan deviation 1)."""
import json
import os
import threading

import pytest

from soularr import offload


class OkBox:
    def __init__(self):
        self.calls = []

    def finalize(self, oid):
        self.calls.append(("finalize", oid))
        return []

    def ack(self, oid):
        self.calls.append(("ack", oid))


@pytest.fixture
def stack(s, tmp_path):
    s.processed_dir = str(tmp_path / "completed")
    s.worker_name = "stack1"
    os.makedirs(s.processed_dir)
    return tmp_path


def _leftover(stack, unit, phase):
    oid = offload.unit_id(unit)
    d = stack / "completed" / ".pn-offload" / oid / unit / "Album"
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"audio")
    (stack / "completed" / ".pn-offload" / f"{oid}.json").write_text(
        json.dumps({"id": oid, "unit": unit, "phase": phase}))
    return oid


@pytest.mark.parametrize("phase", ["claimed", "copying"])
def test_a_copy_phase_leftover_is_restored(stack, phase):
    _leftover(stack, "Artist", phase)
    assert offload.reconcile(None) == 0
    assert (stack / "completed" / "Artist" / "Album" / "01.flac").exists()
    assert os.listdir(stack / "completed" / ".pn-offload") == []


def test_a_finalizing_leftover_is_finished_never_restored(stack):
    oid = _leftover(stack, "Artist", "finalizing")
    box = OkBox()
    assert offload.reconcile(box) == 0
    assert box.calls == [("finalize", oid), ("ack", oid)]
    assert not (stack / "completed" / "Artist").exists()
    assert os.listdir(stack / "completed" / ".pn-offload") == []


def test_a_finalizing_leftover_with_no_box_is_kept_and_stuck(stack):
    oid = _leftover(stack, "Artist", "finalizing")
    assert offload.reconcile(None) == 1
    assert not (stack / "completed" / "Artist").exists()
    assert offload._read_state(oid)["phase"] == "finalizing"


def test_a_finalized_leftover_is_deleted_locally(stack):
    _leftover(stack, "Artist", "finalized")
    assert offload.reconcile(OkBox()) == 0
    assert os.listdir(stack / "completed" / ".pn-offload") == []


def test_an_unreadable_state_file_is_left_alone_and_counted(stack):
    oid = _leftover(stack, "Artist", "copying")
    (stack / "completed" / ".pn-offload" / f"{oid}.json").write_text("{torn")
    assert offload.reconcile(None) == 1
    assert (stack / "completed" / ".pn-offload" / oid / "Artist").exists()


def test_shutdown_mid_copy_restores_the_unit(stack, s):
    d = stack / "completed" / "Artist" / "Album"
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"audio")
    unit = offload.list_units(s.processed_dir)[0]
    started = threading.Event()

    class SlowBox:
        def copy(self, local_dir, oid, u, should_stop):
            started.set()
            while not should_stop():
                pass
            raise offload.RemoteError("copy stopped: shutting down")

    t = threading.Thread(target=offload.move_unit,
                         args=(SlowBox(), unit, offload._stopping))
    t.start()
    started.wait(5)
    offload.shutdown(timeout=0)
    t.join(5)
    assert (stack / "completed" / "Artist" / "Album" / "01.flac").exists()
    assert os.listdir(stack / "completed" / ".pn-offload") == []


# --- review minors (2026-09-27) -----------------------------------------------
def test_an_unreadable_state_file_shows_on_the_panel(stack):
    # Minor 2: logged AND visible, like any other stuck claim.
    oid = _leftover(stack, "Artist", "copying")
    (stack / "completed" / ".pn-offload" / f"{oid}.json").write_text("{torn")
    offload.reconcile(None)
    st = offload.status_fields()["offload"]
    assert st["state"] == "stuck" and f"{oid}.json" in st["detail"]


def test_an_empty_claim_dir_with_no_state_is_removed(stack, caplog):
    # Minor 3: an empty directory with no state file holds nothing to lose; an
    # older build could leave one on a kill. It was logged every pass for ever.
    d = stack / "completed" / ".pn-offload" / "stack1+0123456789ab"
    d.mkdir(parents=True)
    offload.reconcile(None)
    assert not d.exists()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_stateless_claim_dir_that_holds_files_is_kept(stack):
    d = stack / "completed" / ".pn-offload" / "stack1+0123456789ab" / "Artist"
    d.mkdir(parents=True)
    (d / "01.flac").write_bytes(b"audio")
    offload.reconcile(None)
    assert (d / "01.flac").exists()


# --- merge review (2026-09-27) ------------------------------------------------
def test_a_finalized_leftover_that_cannot_be_deleted_is_stuck_not_fatal(
        stack, monkeypatch):
    # rmtree raising used to abort the whole pass at reconcile(); uncounted, it
    # would re-arm the immediate re-run and re-ack the box on every 5s poll.
    oid = _leftover(stack, "Artist", "finalized")

    real_rmtree, fail = offload.shutil.rmtree, [True]

    def refuse(path):
        if fail[0]:
            raise PermissionError(13, "denied", path)
        real_rmtree(path)
    monkeypatch.setattr(offload.shutil, "rmtree", refuse)
    box = OkBox()
    assert offload.reconcile(box) == 1
    assert box.calls == []
    assert offload._read_state(oid)["phase"] == "finalized"
    assert offload.status_fields()["offload"]["state"] == "stuck"
    fail[0] = False
    assert offload.reconcile(box) == 0
    assert box.calls == [("ack", oid)]


def test_a_leftover_temp_file_is_removed_silently(stack, caplog):
    d = stack / "completed" / ".pn-offload"
    d.mkdir()
    (d / "abc.json.tmp").write_text("{torn")
    with caplog.at_level("INFO", logger="soularr"):
        assert offload.reconcile(None) == 0
    assert os.listdir(d) == []
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
