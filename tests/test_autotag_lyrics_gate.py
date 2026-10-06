"""tools/music-server-scripts/autotag/lyrics-gate.py: the post-import lyrics step's
id-list query and its pass/fail verdict, which blocks autotag.sh's imports.

The script name has a hyphen, so it is loaded from its path.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = (Path(__file__).resolve().parent.parent
         / "tools" / "music-server-scripts" / "autotag" / "lyrics-gate.py")
_spec = importlib.util.spec_from_file_location("lyrics_gate", _PATH)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

HEADER = "time\tstatus\tsource\titem_id\tpath\turl\tdetail\n"


def row(status, source="", detail="", item_id=1):
    return {"status": status, "source": source, "detail": detail,
            "item_id": str(item_id)}


def judge(rows, pct=20.0, min_items=10, streak=5):
    return gate.judge(rows, pct, min_items, streak)


# --- query -----------------------------------------------------------------

def test_query_packs_consecutive_ids_into_ranges():
    assert gate.query_terms([3, 4, 5, 9, 11, 12]) == [
        "id:3..5", ",", "id:9", ",", "id:11..12"]


def test_query_single_id():
    assert gate.query_terms([7]) == ["id:7"]


def test_read_ids_dedupes_sorts_and_ignores_junk(tmp_path):
    f = tmp_path / "ids"
    f.write_text("12\n3\n\n12\nabc\n 4 \n", encoding="utf-8")
    assert gate.read_ids(f) == [3, 4, 12]


def test_query_command_exits_1_on_empty_file(tmp_path, capsys):
    f = tmp_path / "ids"
    f.write_text("\n", encoding="utf-8")
    assert gate.main(["query", str(f)]) == 1
    assert capsys.readouterr().out == ""


def test_query_command_prints_one_argument_per_line(tmp_path, capsys):
    f = tmp_path / "ids"
    f.write_text("2\n1\n5\n", encoding="utf-8")
    assert gate.main(["query", str(f)]) == 0
    assert capsys.readouterr().out.splitlines() == ["id:1..2", ",", "id:5"]


# --- failed_sources --------------------------------------------------------

def test_failed_sources_reads_source_prefixes_only():
    detail = ("at import; lrcmux: ReadTimeout(x; y); lrclib: cooling down;"
              " error: boom; tag write: denied; out of time (30s) before genius")
    assert gate.failed_sources(detail) == ["lrcmux", "lrclib"]


# --- judge -----------------------------------------------------------------

def test_scattered_failures_under_the_share_pass():
    rows = [row("found", "lrclib")] * 9 + [row("failed", detail="lrclib: 400")]
    passed, _ = judge(rows)
    assert passed


def test_failed_share_over_the_limit_fails():
    rows = ([row("found", "lrclib")] * 7
            + [row("failed", detail="error: boom")] * 3)
    passed, report = judge(rows)
    assert not passed
    assert any("3 of 10 fetched item(s) failed (30%" in line for line in report)


def test_failed_share_at_exactly_the_limit_passes():
    rows = ([row("found", "lrclib")] * 8
            + [row("failed", detail="error: boom")] * 2)
    assert judge(rows)[0]


def test_share_not_judged_under_min_items():
    rows = [row("found", "lrclib"), row("failed", detail="error: boom")]
    passed, report = judge(rows)
    assert passed
    assert any("not judged" in line for line in report)


def test_items_not_fetched_for_do_not_count():
    # 2 failed of 10 fetched = 20%: passes. Counting the 20 `present` rows
    # in or out must not change that, and they must not reach min_items.
    rows = ([row("present")] * 20 + [row("found", "lrclib")] * 8
            + [row("failed", detail="error: boom")] * 2)
    assert judge(rows)[0]
    assert judge([row("present")] * 20 + [row("failed", detail="error: x")])[0]


def test_consecutive_source_failures_fail_even_in_a_small_run():
    rows = [row("failed", detail="lrcmux: ConnectionError")] * 2 + [
        row("failed", detail="lrcmux: cooling down")] * 3
    passed, report = judge(rows)
    assert not passed
    assert any("lrcmux failed on 5 item(s) in a row" in line
               for line in report)


def test_items_the_source_was_not_asked_about_do_not_break_its_run():
    # lrclib finding an item means lrcmux was never asked: lrcmux's run of
    # failures carries on through it.
    rows = []
    for _ in range(5):
        rows += [row("failed", detail="lrcmux: timeout"),
                 row("found", "lrclib")]
    passed, report = judge(rows, pct=60)
    assert not passed
    assert any("lrcmux failed on 5 item(s) in a row" in line
               for line in report)


def test_the_source_answering_breaks_its_run():
    rows = []
    for _ in range(4):
        rows += [row("failed", detail="lrcmux: timeout")] * 4
        rows += [row("found", "lrcmux")]
    passed, report = judge(rows, pct=100)
    assert passed
    assert any("lrcmux failed on 16 item(s), at most 4 in a row" in line
               for line in report)


def test_not_found_breaks_every_run():
    rows = []
    for _ in range(4):
        rows += [row("failed", detail="lrcmux: timeout")] * 4
        rows += [row("not_found")]
    assert judge(rows, pct=100)[0]


def test_empty_log_passes():
    passed, report = judge([])
    assert passed
    assert report == ["lyrics: no items"]


# --- check command ---------------------------------------------------------

def write_log(tmp_path, lines):
    f = tmp_path / "run.tsv"
    f.write_text(HEADER + "".join(lines), encoding="utf-8")
    return f


def test_check_command_passes_and_fails(tmp_path):
    ok = write_log(tmp_path, [
        "t\tfound\tlrclib\t1\t/m/a.mp3\thttp://x\tmatched A - B (200s)\n"])
    assert gate.main(["check", str(ok)]) == 0
    bad = write_log(tmp_path, [
        f"t\tfailed\t\t{i}\t/m/a.mp3\t\tlrcmux: timeout\n" for i in range(5)])
    assert gate.main(["check", str(bad)]) == 1
    assert gate.main(["check", "--max-source-streak", "6", str(bad)]) == 0


def test_check_command_reads_quotes_in_fields(tmp_path):
    f = write_log(tmp_path, [
        't\tfound\tlrclib\t1\t/m/"Hits".mp3\tu\tmatched "A" - B (1s)\n'])
    assert gate.main(["check", str(f)]) == 0


@pytest.mark.parametrize("content", [None, "", "no header here\n"])
def test_check_command_exits_2_when_the_log_is_unreadable(tmp_path, content):
    f = tmp_path / "run.tsv"
    if content is not None:
        f.write_text(content, encoding="utf-8")
    assert gate.main(["check", str(f)]) == 2
