"""Pass planning: newest first, whole top-level units, skip what does not fit."""
import os
import time

from soularr import offload

GB = 1024 ** 3


def _unit(root, name, size, age_days):
    d = root / name / "Album"
    d.mkdir(parents=True)
    f = d / "01.flac"
    f.write_bytes(b"x" * size)
    t = time.time() - age_days * 86400
    for p in (f, d, root / name):
        os.utime(p, (t, t))


def test_list_units_is_newest_first_and_skips_what_is_not_a_unit(tmp_path):
    _unit(tmp_path, "Old", 10, 5)
    _unit(tmp_path, "New", 10, 1)
    (tmp_path / ".pn-claim").mkdir()
    (tmp_path / ".pn-offload").mkdir()
    (tmp_path / "Empty").mkdir()
    (tmp_path / "stray.txt").write_text("x")
    assert [u.name for u in offload.list_units(str(tmp_path))] == ["New", "Old"]


def test_list_units_measures_bytes(tmp_path):
    _unit(tmp_path, "A", 123, 1)
    assert offload.list_units(str(tmp_path))[0].bytes == 123


def U(name, gb):
    return offload.Unit(name, "/x/" + name, int(gb * GB), 0.0)


def test_next_unit_skips_rather_than_stops():
    units = [U("Huge", 30), U("TooBigForRoom", 8), U("Fits", 2)]
    got = offload.next_unit(units, moved=0, cap=25 * GB, remote_room=5 * GB, skip=set())
    assert got.name == "Fits"


def test_next_unit_respects_what_this_pass_already_moved():
    assert offload.next_unit([U("A", 10)], moved=20 * GB, cap=25 * GB,
                             remote_room=100 * GB, skip=set()) is None


def test_next_unit_honours_skip():
    assert offload.next_unit([U("A", 1)], moved=0, cap=25 * GB,
                             remote_room=100 * GB, skip={"A"}) is None


def test_target_is_the_clamped_resume_plus_margin(s):
    s.disk_headroom_gb, s.disk_resume_gb, s.offload_margin_gb = 40, 20, 10
    # disk_resume_gb below the headroom is clamped up to it, exactly as the gate does.
    assert offload.target_free_bytes() == 50 * GB
