"""One unit end to end against a fake box. The rules:
copy-phase failure restores; finalize-phase failure is STUCK and never restores."""
import os
import shutil
import threading

import pytest

from soularr import offload


class FakeBox:
    def __init__(self, root, fail=None, on_copy=None):
        self.root, self.fail, self.on_copy = root, fail or set(), on_copy
        self.calls = []

    def copy(self, local_dir, oid, unit, should_stop):
        self.calls.append(("copy", oid))
        if self.on_copy:
            self.on_copy()
        if "copy" in self.fail:
            raise offload.RemoteError("link down")
        shutil.copytree(local_dir, os.path.join(self.root, ".pn-incoming", oid, unit))

    def finalize(self, oid):
        self.calls.append(("finalize", oid))
        if "finalize" in self.fail:
            raise offload.RemoteError("box refused")
        inc = os.path.join(self.root, ".pn-incoming", oid)
        for unit in os.listdir(inc):
            shutil.copytree(os.path.join(inc, unit), os.path.join(self.root, unit),
                            dirs_exist_ok=True)
            shutil.rmtree(os.path.join(inc, unit))
        open(os.path.join(inc, ".done"), "w").close()
        return []

    def ack(self, oid):
        self.calls.append(("ack", oid))
        if "ack" in self.fail:
            raise offload.RemoteError("ack lost")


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
    return offload.list_units(str(stack / "completed"))[0]


def _never():
    return False


def test_a_moved_unit_leaves_nothing_behind(stack):
    unit = _album(stack, "Artist", "Album")
    box = FakeBox(str(stack / "box"))
    assert offload.move_unit(box, unit, _never) == "moved"
    assert not (stack / "completed" / "Artist").exists()
    assert os.listdir(offload.offload_dir()) == []
    assert (stack / "box" / "Artist" / "Album" / "01.flac").exists()
    assert [c[0] for c in box.calls] == ["copy", "finalize", "ack"]


def test_the_claim_rename_happens_under_the_beets_lock(stack, monkeypatch):
    # Soularr's publish renames into processed_dir under _beets_lock; without the
    # lock it could recreate Artist/ between the offloader's check and its rename.
    unit = _album(stack, "Artist", "Album")
    lock = threading.Lock()
    monkeypatch.setattr(offload, "_beets_lock", lock)
    held = {"during_claim": None}
    real_rename = os.rename

    def rename(a, b):
        if held["during_claim"] is None and offload.OFFLOAD_DIR in str(b):
            held["during_claim"] = lock.locked()
        return real_rename(a, b)

    monkeypatch.setattr(offload.os, "rename", rename)
    offload.move_unit(FakeBox(str(stack / "box")), unit, _never)
    assert held["during_claim"] is True


def test_a_copy_failure_restores_the_unit_whole(stack):
    unit = _album(stack, "Artist", "Album", b"precious")
    box = FakeBox(str(stack / "box"), fail={"copy"})
    assert offload.move_unit(box, unit, _never) == "restored"
    assert (stack / "completed" / "Artist" / "Album" / "01.flac").read_bytes() == b"precious"
    assert os.listdir(offload.offload_dir()) == []
    assert "finalize" not in [c[0] for c in box.calls]


def test_a_restore_onto_a_name_published_meanwhile_merges_by_album(stack):
    unit = _album(stack, "Artist", "Album", b"mine")

    def publish_same_names():
        d = stack / "completed" / "Artist"
        (d / "Other").mkdir(parents=True)
        (d / "Other" / "01.flac").write_bytes(b"other")
        (d / "Album").mkdir()
        (d / "Album" / "01.flac").write_bytes(b"theirs")

    box = FakeBox(str(stack / "box"), fail={"copy"}, on_copy=publish_same_names)
    offload.move_unit(box, unit, _never)
    art = stack / "completed" / "Artist"
    assert (art / "Other" / "01.flac").read_bytes() == b"other"
    assert (art / "Album" / "01.flac").read_bytes() == b"theirs"
    assert (art / "Album (2)" / "01.flac").read_bytes() == b"mine"


def test_a_finalize_failure_is_stuck_and_never_restored(stack):
    unit = _album(stack, "Artist", "Album")
    box = FakeBox(str(stack / "box"), fail={"finalize"})
    assert offload.move_unit(box, unit, _never) == "stuck"
    # Not back in completed/: some albums may already be visible to PN on the box.
    assert not (stack / "completed" / "Artist").exists()
    oid = offload.unit_id("Artist")
    assert offload._read_state(oid)["phase"] == "finalizing"


def test_a_unit_pn_took_first_is_gone_quietly(stack):
    unit = _album(stack, "Artist", "Album")
    shutil.rmtree(stack / "completed" / "Artist")
    assert offload.move_unit(FakeBox(str(stack / "box")), unit, _never) == "gone"
    # The claim never started, so .pn-offload may not even exist.
    assert (not os.path.exists(offload.offload_dir())
            or os.listdir(offload.offload_dir()) == [])


def test_a_unit_pn_took_part_of_is_offloaded_without_it(stack):
    # PN claims per album: it may have renamed one album out of the artist folder
    # between our listing and our claim. We move what is left.
    _album(stack, "Artist", "Taken")
    unit = _album(stack, "Artist", "Left")
    shutil.rmtree(stack / "completed" / "Artist" / "Taken")
    box = FakeBox(str(stack / "box"))
    assert offload.move_unit(box, unit, _never) == "moved"
    assert (stack / "box" / "Artist" / "Left" / "01.flac").exists()
    assert not (stack / "box" / "Artist" / "Taken").exists()


def test_a_lost_ack_still_counts_as_moved(stack):
    unit = _album(stack, "Artist", "Album")
    box = FakeBox(str(stack / "box"), fail={"ack"})
    assert offload.move_unit(box, unit, _never) == "moved"
    assert os.listdir(offload.offload_dir()) == []


def test_unit_ids_are_stable_and_prefixed(s):
    s.worker_name = "stack1"
    a = offload.unit_id("Björk")
    assert a == offload.unit_id("Björk")
    assert a.startswith("stack1+") and len(a.split("+")[1]) == 12


def test_a_unit_pn_emptied_before_the_claim_is_gone_not_stuck(stack):
    # Final review I3: PN claims every album out of Artist/ between our listing
    # and our claim, leaving an empty shell (PN sweeps shells later). Claiming
    # it would copy nothing, finalize would find nothing, and the claim would be
    # stuck for ever.
    unit = _album(stack, "Artist", "Album")
    shutil.rmtree(stack / "completed" / "Artist" / "Album")
    box = FakeBox(str(stack / "box"))
    assert offload.move_unit(box, unit, _never) == "gone"
    assert box.calls == []
    assert os.listdir(offload.offload_dir()) == []


# --- review minors (2026-09-27) -----------------------------------------------
def test_a_failed_put_back_is_stuck_and_on_the_panel(stack, monkeypatch):
    # Minor 2: a put-back that fails must not escape as "pass failed" with
    # nothing on the panel. The unit stays claimed (whole) for the operator.
    unit = _album(stack, "Artist", "Album", b"precious")
    real_rename = os.rename

    def rename(a, b):
        if offload.OFFLOAD_DIR in str(a):          # the put-back, not the claim
            raise OSError("read-only file system")
        return real_rename(a, b)

    monkeypatch.setattr(offload.os, "rename", rename)
    box = FakeBox(str(stack / "box"), fail={"copy"})
    assert offload.move_unit(box, unit, _never) == "stuck"
    st = offload.status_fields()["offload"]
    assert st["state"] == "stuck"
    assert "Artist" in st["detail"] and "put it back" in st["detail"]
    oid = offload.unit_id("Artist")
    assert (stack / "completed" / ".pn-offload" / oid / "Artist" / "Album" / "01.flac").read_bytes() == b"precious"


def test_a_kill_before_the_state_file_leaves_no_claim_dir(stack, monkeypatch):
    # Minor 3: the state file is written BEFORE the claim dir exists, so a kill
    # between the two can never leave a directory reconcile cannot account for.
    unit = _album(stack, "Artist", "Album")

    def killed(*a, **kw):
        raise KeyboardInterrupt("SIGKILL stand-in")
    monkeypatch.setattr(offload, "_write_state", killed)
    with pytest.raises(KeyboardInterrupt):
        offload.claim(unit)
    leftovers = os.listdir(offload.offload_dir()) if os.path.isdir(offload.offload_dir()) else []
    assert leftovers == []
    assert (stack / "completed" / "Artist" / "Album" / "01.flac").exists()


def test_a_claim_never_overwrites_an_existing_state_file(stack):
    # Minor 6: a same-named unit published while an earlier claim of that name
    # is still stuck in `finalizing` must not replace the record of that claim.
    unit = _album(stack, "Artist", "Album")
    oid = offload.unit_id("Artist")
    state = stack / "completed" / ".pn-offload" / f"{oid}.json"
    state.parent.mkdir()
    state.write_text('{"id": "%s", "unit": "Artist", "phase": "finalizing"}' % oid)
    assert offload.claim(unit) is None
    assert '"finalizing"' in state.read_text()
    assert (stack / "completed" / "Artist" / "Album" / "01.flac").exists()


def test_a_name_that_is_not_valid_utf8_has_a_stable_id(s):
    # Minor 4: os.listdir hands such a name back with surrogate escapes, and a
    # plain .encode("utf-8") raised on it -- aborting every pass.
    s.worker_name = "stack1"
    raw = b"Caf\xe9".decode("utf-8", "surrogateescape")
    assert offload.unit_id(raw) == offload.unit_id(raw)
    assert offload.unit_id(raw) != offload.unit_id("Café")


@pytest.mark.skipif(os.name == "nt",
                    reason="a non-UTF-8 file name needs a POSIX filesystem")
def test_a_unit_named_in_latin1_is_offloaded(stack):
    d = os.path.join(os.fsencode(str(stack / "completed")), b"Caf\xe9", b"Album")
    os.makedirs(d)
    with open(os.path.join(d, b"01.flac"), "wb") as fh:
        fh.write(b"audio")
    unit = offload.list_units(str(stack / "completed"))[0]
    assert offload.move_unit(FakeBox(str(stack / "box")), unit, _never) == "moved"


def test_a_put_back_merges_by_album_despite_loose_artist_files(stack):
    # Minor 5: artist.jpg or .DS_Store beside the albums does not make the
    # artist folder ONE album. Put back onto a name published meanwhile, it
    # still merges album by album instead of landing as "Artist (2)".
    unit = _album(stack, "Artist", "Album", b"mine")
    (stack / "completed" / "Artist" / "artist.jpg").write_bytes(b"img")
    (stack / "completed" / "Artist" / ".DS_Store").write_bytes(b"junk")
    unit = offload.list_units(str(stack / "completed"))[0]

    def publish_same_artist():
        d = stack / "completed" / "Artist" / "Other"
        d.mkdir(parents=True)
        (d / "01.flac").write_bytes(b"other")

    box = FakeBox(str(stack / "box"), fail={"copy"}, on_copy=publish_same_artist)
    assert offload.move_unit(box, unit, _never) == "restored"
    art = stack / "completed" / "Artist"
    assert (art / "Album" / "01.flac").read_bytes() == b"mine"
    assert (art / "Other" / "01.flac").read_bytes() == b"other"
    assert (art / "artist.jpg").read_bytes() == b"img"
    assert not (stack / "completed" / "Artist (2)").exists()


def test_a_claim_is_skipped_when_the_space_came_back_while_waiting(stack):
    # Minor 7: the claim can wait on the beets lock; if space was freed
    # meanwhile, the unit must not be claimed at all.
    unit = _album(stack, "Artist", "Album")
    box = FakeBox(str(stack / "box"))
    assert offload.move_unit(box, unit, _never, still_needed=lambda: False) == "not_needed"
    assert box.calls == []
    assert (stack / "completed" / "Artist" / "Album" / "01.flac").exists()
    if os.path.isdir(offload.offload_dir()):
        assert os.listdir(offload.offload_dir()) == []
