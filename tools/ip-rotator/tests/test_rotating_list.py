"""The durable list of rotating endpoints.

Its purpose is not the manager's own bookkeeping -- state.json already holds
that -- but the operator's: these are the endpoints that may be re-pointed at
idle VPS capacity or reused by another project, so the list has to be readable
by a human and trivially parseable by a script.
"""
import dataclasses
import os

from manager.config import load_config
from manager.rotatinglist import COLUMNS, hosts_in, render, write_rotating_list
from manager.state import State
from test_loop import FakeHaproxy, FakeProber, FakeSwapper, build

CFG = load_config(None, env={})
T0 = 1_756_000_000.0
V4A, V4B, V4C = "203.0.113.1", "203.0.113.2", "203.0.113.3"


def rotating_state():
    state = State()
    state.record_probe("auau", "ok", 100.0, V4C, 25, T0, CFG, exit_ips=(V4A, V4B, V4C))
    state.record_probe("de-dus1", "ok", 100.0, V4A, 25, T0, CFG, exit_ips=(V4A, V4A, V4A))
    return state


def test_a_rotating_endpoint_is_listed():
    assert hosts_in(render(rotating_state(), T0)) == ["auau"]


def test_a_fixed_exit_is_not_listed():
    assert "de-dus1" not in render(rotating_state(), T0)


def test_the_hostname_is_the_first_field_so_cut_f1_works():
    """`grep -v '^#' file | cut -f1` has to be the whole recipe for feeding
    these endpoints to something else."""
    body = render(rotating_state(), T0)
    row = [ln for ln in body.splitlines() if ln and not ln.startswith("#")][0]
    assert row.split("\t")[0] == "auau"


def test_the_header_names_every_column():
    body = render(rotating_state(), T0)
    header = [ln for ln in body.splitlines() if ln.startswith("# columns:")][0]
    for column in COLUMNS:
        assert column in header


def test_a_row_carries_a_field_for_every_column():
    body = render(rotating_state(), T0)
    row = [ln for ln in body.splitlines() if ln and not ln.startswith("#")][0]
    assert len(row.split("\t")) == len(COLUMNS)


def test_the_reason_is_recorded_so_a_false_positive_is_visible():
    assert "within-probe" in render(rotating_state(), T0)


def test_an_empty_pool_still_writes_a_file(tmp_path):
    """Absence of rotators is a result, and a missing file is indistinguishable
    from a manager that never got that far."""
    path = tmp_path / "endpoints-rotating.txt"
    write_rotating_list(str(path), State(), T0)
    assert path.exists()
    assert hosts_in(path.read_text()) == []


def test_the_write_leaves_no_temporary_file_behind(tmp_path):
    path = tmp_path / "endpoints-rotating.txt"
    write_rotating_list(str(path), rotating_state(), T0)
    assert os.listdir(tmp_path) == ["endpoints-rotating.txt"]


def test_an_unwritable_path_does_not_raise(tmp_path):
    """This runs at the end of a sweep pass. A report that cannot be written is
    not worth losing the pass -- or the loop -- over."""
    write_rotating_list(str(tmp_path / "no-such-dir" / "x" / "list.txt"),
                        rotating_state(), T0)


# ---- when it is written ---------------------------------------------

def _sweep_loop(state, cfg, prober):
    return build(state, FakeHaproxy({}), FakeSwapper(), prober=prober, cfg=cfg)


def test_the_list_is_written_when_a_pass_completes(tmp_path):
    path = tmp_path / "endpoints-rotating.txt"
    cfg = dataclasses.replace(CFG, rotating_list_path=str(path),
                              endpoints_path=str(tmp_path / "endpoints.txt"),
                              sweep_batch=2)
    (tmp_path / "endpoints.txt").write_text("a\nb\n")
    loop = _sweep_loop(rotating_state(), cfg, FakeProber())

    loop.tick_sweep(T0)

    assert path.exists()


def test_the_list_is_not_written_mid_pass(tmp_path):
    """A pass is spread across loop iterations so the reactive path keeps its
    cadence; a half-swept pool is not a report."""
    path = tmp_path / "endpoints-rotating.txt"
    cfg = dataclasses.replace(CFG, rotating_list_path=str(path),
                              endpoints_path=str(tmp_path / "endpoints.txt"),
                              sweep_batch=1)
    (tmp_path / "endpoints.txt").write_text("a\nb\n")
    loop = _sweep_loop(rotating_state(), cfg, FakeProber())

    loop.tick_sweep(T0)

    assert not path.exists()


def test_a_later_pass_refreshes_the_file(tmp_path):
    """The endpoints may be re-homed onto fixed datacentre addresses, so the
    report has to be re-derived from the whole pool every pass, not appended."""
    path = tmp_path / "endpoints-rotating.txt"
    state = rotating_state()
    write_rotating_list(str(path), state, T0)
    state.record("auau").rotating_reason = "off-a-record"
    write_rotating_list(str(path), state, T0 + 3600)
    body = path.read_text()
    assert "off-a-record" in body
    assert "within-probe" not in body
