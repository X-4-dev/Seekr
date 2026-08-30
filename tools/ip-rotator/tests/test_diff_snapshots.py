"""The diff must not repeat the error it exists to prevent.

Its whole purpose is that cumulative totals answer a different question than
"what happened in this window". Two ways to get that wrong silently: read the
pair backwards, and difference the swap log's length after it has rolled.
"""
import gzip
import io
import json
import contextlib

from diff_snapshots import (
    SWAP_LOG_LIMIT,
    discover,
    endpoint_deltas,
    load,
    main,
    report,
    reversed_pair,
    swaps_in_window,
)


def state(endpoints=None, swaps=()):
    return {"endpoints": endpoints or {}, "swaps": list(swaps), "lanes": {},
            "version": 1}


def ep(ok, bad, **extra):
    return dict(success_count=ok, fail_count=bad, **extra)


def swap(epoch, lane=1, reason="down"):
    return {"epoch": epoch, "at": f"t{epoch}", "lane": lane, "reason": reason,
            "from": "a.example", "to": "b.example"}


def run(a, b, first="A.json.gz", last="B.json.gz", top=20):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = report(a, b, first, last, top)
    return code, out.getvalue()


# ---- the counter delta ----------------------------------------------------


def test_delta_is_the_window_not_the_lifetime():
    """The reason this tool exists.

    An endpoint at 90/10 lifetime that went 1/1 in the window is a 50% window
    rate, not 90%. Reading the cumulative figure here is the mistake.
    """
    a = state({"x": ep(89, 9)})
    b = state({"x": ep(90, 10)})
    row, = endpoint_deltas(a, b)
    assert row["ok"] == 1 and row["fail"] == 1
    assert row["rate"] == 0.5


def test_an_endpoint_absent_from_the_baseline_is_new_not_an_error():
    """The pool gained an endpoint mid-census; that must not crash the diff."""
    row, = endpoint_deltas(state({}), state({"x": ep(3, 1)}))
    assert row["new"] is True
    assert row["attempts"] == 4


def test_endpoints_that_did_nothing_are_omitted():
    rows = endpoint_deltas(state({"x": ep(5, 5)}), state({"x": ep(5, 5)}))
    assert rows == []


# ---- the order guard ------------------------------------------------------


def test_reversed_pair_is_detected():
    """Reversed, every rate inverts and the report still looks plausible."""
    a = state({"x": ep(90, 10)})
    b = state({"x": ep(89, 9)})
    assert reversed_pair(a, b) is True


def test_correct_order_is_not_flagged():
    assert reversed_pair(state({"x": ep(1, 0)}), state({"x": ep(9, 1)})) is False


def test_report_refuses_a_reversed_pair():
    code, out = run(state({"x": ep(90, 10)}), state({"x": ep(89, 9)}))
    assert code == 2
    assert "wrong order" in out
    assert "%" not in out, "it must not print rates it knows are inverted"


# ---- the swap log ---------------------------------------------------------


def test_swaps_are_selected_by_epoch_not_by_length():
    a = state(swaps=[swap(1), swap(2)])
    b = state(swaps=[swap(1), swap(2), swap(3)])
    newer, truncated = swaps_in_window(a, b)
    assert [s["epoch"] for s in newer] == [3]
    assert truncated is False


def test_a_rolled_swap_log_is_flagged_rather_than_miscounted():
    """Differencing lengths is wrong once the cap is hit.

    Here the log rolled: 200 entries in both, but the window's swaps are real.
    len(b)-len(a) would report ZERO swaps while swaps were happening.
    """
    a = state(swaps=[swap(i) for i in range(SWAP_LOG_LIMIT)])
    b = state(swaps=[swap(i) for i in range(5, SWAP_LOG_LIMIT + 5)])
    newer, truncated = swaps_in_window(a, b)

    assert len(b["swaps"]) - len(a["swaps"]) == 0, "the naive count sees nothing"
    assert len(newer) == 5, "selecting by epoch still finds them"
    assert truncated is True


def test_the_floor_warning_reaches_the_report():
    a = state({"x": ep(0, 0)}, swaps=[swap(i) for i in range(SWAP_LOG_LIMIT)])
    b = state({"x": ep(1, 0)}, swaps=[swap(i) for i in range(5, SWAP_LOG_LIMIT + 5)])
    _, out = run(a, b)
    assert "FLOOR" in out


# ---- reading snapshots ----------------------------------------------------


def test_load_reads_gzip_and_plain_alike(tmp_path):
    """Snapshots are .json.gz but the parked baselines are plain .json."""
    plain = tmp_path / "a.json"
    plain.write_text(json.dumps(state({"x": ep(1, 0)})), encoding="utf-8")
    gz = tmp_path / "b.json.gz"
    with gzip.open(gz, "wt", encoding="utf-8") as fh:
        json.dump(state({"x": ep(2, 0)}), fh)

    assert load(str(plain))["endpoints"]["x"]["success_count"] == 1
    assert load(str(gz))["endpoints"]["x"]["success_count"] == 2


def test_discover_orders_oldest_first(tmp_path):
    for name in ("rotator-state-20260830T060000Z.json.gz",
                 "rotator-state-20260829T205628Z.json.gz",
                 "rotator-state-20260830T010000Z.json.gz"):
        (tmp_path / name).write_bytes(b"")
    found = [f.rsplit("-", 1)[-1] for f in discover(str(tmp_path))]
    assert found == ["20260829T205628Z.json.gz", "20260830T010000Z.json.gz",
                     "20260830T060000Z.json.gz"]


def test_discover_ignores_the_containers_sidecar(tmp_path):
    (tmp_path / "rotator-state-20260830T060000Z.json.gz").write_bytes(b"")
    (tmp_path / "containers-20260830T060000Z.txt").write_bytes(b"")
    assert len(discover(str(tmp_path))) == 1


# ---- the empty window -----------------------------------------------------


def test_a_window_with_no_probes_says_so_rather_than_dividing_by_zero():
    code, out = run(state({"x": ep(5, 5)}), state({"x": ep(5, 5)}))
    assert code == 1
    assert "No probes" in out


def test_the_window_rate_is_labelled_as_the_one_to_quote():
    code, out = run(state({"x": ep(0, 0)}), state({"x": ep(9, 1)}))
    assert code == 0
    assert "WINDOW success rate" in out and "90.0%" in out
    assert "not the cumulative" in out


# ---- the CSV must not escape the guard -----------------------------------


def write_pair(tmp_path, first_state, second_state):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps(first_state), encoding="utf-8")
    b.write_text(json.dumps(second_state), encoding="utf-8")
    return str(a), str(b)


def test_a_refused_pair_writes_no_csv(tmp_path):
    """A refusal that covers only one of two outputs is not a refusal.

    The CSV used to be written before the report ran, so a reversed pair was
    rejected on screen and dumped to disk anyway -- with negative counts whose
    rate still reads as an ordinary 91%, because -92/-101 is positive.
    """
    newer, older = write_pair(tmp_path, state({"x": ep(90, 10)}), state({"x": ep(89, 9)}))
    out = tmp_path / "out.csv"

    with contextlib.redirect_stdout(io.StringIO()):
        code = main(["--from", newer, "--to", older, "--csv", str(out)])

    assert code == 2
    assert not out.exists(), "a refused diff must leave no CSV behind"


def test_an_empty_window_writes_no_csv(tmp_path):
    same = state({"x": ep(5, 5)})
    first, second = write_pair(tmp_path, same, same)
    out = tmp_path / "out.csv"

    with contextlib.redirect_stdout(io.StringIO()):
        code = main(["--from", first, "--to", second, "--csv", str(out)])

    assert code == 1
    assert not out.exists()


def test_a_good_pair_still_writes_the_csv(tmp_path):
    first, second = write_pair(tmp_path, state({"x": ep(1, 0)}), state({"x": ep(9, 1)}))
    out = tmp_path / "out.csv"

    with contextlib.redirect_stdout(io.StringIO()):
        code = main(["--from", first, "--to", second, "--csv", str(out)])

    assert code == 0
    body = out.read_text(encoding="utf-8")
    assert "host,ok,fail" in body
    assert ",-" not in body, "no negative counts should ever reach the CSV"
