"""tools/music-server-scripts/genius-backfill/backfill.py: the snapshot, the
merge into production and the write step's hand-off to the lyrics fork.

Libraries are real beets libraries (beets builds the schema), so the merge's
raw SQL is checked against the tables beets reads back.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs an interpreter with beets installed")

from beets import config, plugins  # noqa: E402
from beets.library import Item, Library  # noqa: E402
from beets.util import cached_classproperty  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "music-server-scripts" / "genius-backfill" / "backfill.py"
FORK = ROOT / "tools" / "beets-plugs" / "lyrics.py"


@pytest.fixture(scope="module")
def backfill():
    spec = importlib.util.spec_from_file_location("genius_backfill", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def prod(tmp_path):
    config.clear()
    config.read(user=False, defaults=True)
    lib = Library(str(tmp_path / "library.db"), str(tmp_path / "music"))
    yield lib
    lib._close()
    config.clear()
    config.read(user=False, defaults=True)


def add(lib, name, lyrics="", **flex):
    item = Item(path=f"/music/{name}.mp3".encode(), artist="a", title=name,
                lyrics=lyrics)
    for k, v in flex.items():
        item[k] = v
    lib.add(item)
    return item


def found_by_genius(snapshot_db, item_id, text, **extra):
    """What the fork stores when Genius finds lyrics, done on the snapshot."""
    lib = Library(str(snapshot_db))
    try:
        item = lib.get_item(item_id)
        item.lyrics = text
        item["lyrics_backend"] = "genius"
        item["lyrics_url"] = f"https://genius.com/{item_id}"
        item["lyrics_language"] = "en"
        for k, v in extra.items():
            item[k] = v
        item.store()
    finally:
        lib._close()


def take(backfill, prod, tmp_path):
    out = tmp_path / "snap.db"
    backfill.snapshot(prod.path, str(out))
    return out


def flex(db, item_id):
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute(
            "SELECT key, value FROM item_attributes WHERE entity_id = ?",
            (item_id,)))
    finally:
        conn.close()


def lyrics_of(db, item_id):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT lyrics FROM items WHERE id = ?",
                            (item_id,)).fetchone()[0]
    finally:
        conn.close()


class TestSnapshot:
    def test_copies_the_library_and_records_it(self, backfill, prod, tmp_path):
        add(prod, "a")
        add(prod, "b", lyrics="words")
        out = take(backfill, prod, tmp_path)
        info = json.loads((tmp_path / "snap.db.info").read_text())
        assert (info["items"], info["without_lyrics"]) == (2, 1)
        assert info["max_item_id"] == 2
        assert lyrics_of(out, 2) == "words"
        assert not (tmp_path / "snap.db.tmp").exists()

    def test_never_overwrites_a_snapshot_a_run_may_use(self, backfill, prod,
                                                       tmp_path):
        add(prod, "a")
        out = take(backfill, prod, tmp_path)
        found_by_genius(out, 1, "found")
        with pytest.raises(backfill.Refused, match="--replace"):
            backfill.snapshot(prod.path, str(out))
        assert lyrics_of(out, 1) == "found"
        backfill.snapshot(prod.path, str(out), replace=True)
        assert lyrics_of(out, 1) == ""

    def test_a_replaced_snapshot_s_info_is_kept_for_since_previous(
            self, backfill, prod, tmp_path):
        add(prod, "a")
        out = take(backfill, prod, tmp_path)
        first = json.loads((tmp_path / "snap.db.info").read_text())
        backfill.snapshot(prod.path, str(out), replace=True)
        prev = json.loads((tmp_path / "snap.db.prev.info").read_text())
        assert prev == first
        assert backfill.parse_since("previous", str(out)) == first["taken_epoch"]

    def test_since_previous_needs_a_replaced_snapshot(self, backfill, prod,
                                                      tmp_path):
        add(prod, "a")
        out = take(backfill, prod, tmp_path)
        with pytest.raises(backfill.Refused, match="prev.info"):
            backfill.parse_since("previous", str(out))

    def test_an_export_is_one_self_contained_file(self, backfill, prod,
                                                  tmp_path):
        # The run's snapshot, exported mid-run to take to the music server.
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found")
        out = tmp_path / "export.db"
        backfill.snapshot(str(snap), str(out), wal=False)
        conn = sqlite3.connect(out)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        finally:
            conn.close()
        assert not (tmp_path / "export.db-wal").exists()
        assert backfill.merge(str(out), prod.path, ["genius"],
                              apply=True)["merged"] == 1

    def test_an_export_holds_only_what_merge_reads(self, backfill, prod,
                                                   tmp_path, capsys):
        # A whole-snapshot export was 5.9 GB per host per export: carry only
        # the tracks the run found, with everything merge reads of them.
        for name in "abcd":
            add(prod, name)
        add(prod, "had", lyrics="old words", lyrics_backend="lrclib")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 2, "found two")
        found_by_genius(snap, 4, "found four", lyrics_backend="lrcmux")
        out = tmp_path / "export.db"
        assert backfill.export(str(snap), str(out)) == 2
        assert "2 item(s) with lrcmux/genius lyrics" in capsys.readouterr().out
        conn = sqlite3.connect(out)
        try:
            assert [r[0] for r in conn.execute("SELECT id FROM items")] == [2, 4]
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        finally:
            conn.close()
        assert flex(out, 4) == flex(snap, 4)
        assert not (tmp_path / "export.db.tmp").exists()
        # Merging the export does what merging the whole snapshot does.
        assert backfill.merge(str(out), prod.path, ["genius"],
                              apply=False) == backfill.merge(
            str(snap), prod.path, ["genius"], apply=False)
        counts = backfill.merge(str(out), prod.path, ["lrcmux", "genius"],
                                apply=True)
        assert counts["merged"] == 2
        assert lyrics_of(prod.path, 4) == "found four"
        assert flex(prod.path, 4)["lyrics_backend"] == "lrcmux"

    def test_an_export_never_overwrites(self, backfill, prod, tmp_path):
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        out = tmp_path / "export.db"
        out.write_text("x")
        with pytest.raises(backfill.Refused, match="exists"):
            backfill.export(str(snap), str(out))
        with pytest.raises(backfill.Refused, match="snapshot itself"):
            backfill.export(str(snap), str(snap))

    def test_refuses_the_production_file_as_target(self, backfill, prod):
        with pytest.raises(backfill.Refused, match="production"):
            backfill.snapshot(prod.path, prod.path, replace=True)


class TestMerge:
    def test_a_dry_run_writes_nothing(self, backfill, prod, tmp_path):
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found")
        counts = backfill.merge(str(snap), prod.path, ["genius"])
        assert counts["merged"] == 1
        assert lyrics_of(prod.path, 1) == ""
        assert "lyrics_write_failed" not in flex(prod.path, 1)

    def test_copies_text_fields_and_flags_the_write(self, backfill, prod,
                                                    tmp_path):
        add(prod, "a", lyrics_language="xx", lyrics_url="old")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found")
        ids = tmp_path / "owed.txt"
        backfill.merge(str(snap), prod.path, ["genius"], apply=True,
                       ids_out=str(ids))
        assert lyrics_of(prod.path, 1) == "found"
        fields = flex(prod.path, 1)
        assert fields["lyrics_backend"] == "genius"
        assert fields["lyrics_url"] == "https://genius.com/1"
        assert fields["lyrics_language"] == "en"
        assert ids.read_text().split() == ["1"]
        # beets reads it all back as the fork wrote it.
        item = prod.get_item(1)
        assert item.lyrics == "found"
        assert item.get("lyrics_write_failed") in (True, 1, "1")

    def test_stale_lyrics_fields_go(self, backfill, prod, tmp_path):
        # A field the snapshot's result does not have must not survive from
        # production's older state.
        add(prod, "a", lyrics_translation_language="de")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found")
        conn = sqlite3.connect(snap)
        conn.execute("DELETE FROM item_attributes WHERE entity_id = 1"
                     " AND key = 'lyrics_translation_language'")
        conn.commit()
        conn.close()
        backfill.merge(str(snap), prod.path, ["genius"], apply=True)
        assert "lyrics_translation_language" not in flex(prod.path, 1)

    def test_production_changes_since_the_snapshot_win(self, backfill, prod,
                                                       tmp_path):
        for name in "abcd":
            add(prod, name)
        snap = take(backfill, prod, tmp_path)
        for i in (1, 2, 3, 4):
            found_by_genius(snap, i, f"genius {i}")
        # 1: lrclib found it at import since; 2: moved; 3: removed, and its
        # id reused by a new track at another path; 4: untouched.
        one = prod.get_item(1)
        one.lyrics = "from lrclib"
        one.store()
        two = prod.get_item(2)
        two.path = b"/music/elsewhere.mp3"
        two.store()
        prod.get_item(3).remove()
        conn = sqlite3.connect(prod.path)
        conn.execute("INSERT INTO items (id, path, lyrics) VALUES"
                     " (3, ?, '')", (b"/music/new.mp3",))
        conn.commit()
        conn.close()

        report = tmp_path / "report.tsv"
        counts = backfill.merge(str(snap), prod.path, ["genius"], apply=True,
                                report=str(report))
        assert (counts["has_lyrics"], counts["moved"], counts["merged"]) == (
            1, 2, 1)
        assert lyrics_of(prod.path, 1) == "from lrclib"
        assert lyrics_of(prod.path, 2) == ""
        assert lyrics_of(prod.path, 3) == ""
        assert lyrics_of(prod.path, 4) == "genius 4"
        rows = [r.split("\t") for r in report.read_text().splitlines()[1:]]
        assert [r[1] for r in rows] == ["has_lyrics", "moved", "moved", "merged"]
        assert rows[0][2] == "/music/a.mp3"

    def test_the_run_s_sources_by_default_and_already_rows_unreported(
            self, backfill, prod, tmp_path):
        # The run asks lrcmux, then Genius: both are its lyrics. Lyrics both
        # databases already share (an old import's) are counted, not listed.
        add(prod, "a")
        add(prod, "b")
        add(prod, "c", lyrics="old import", lyrics_backend="lrcmux")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "from lrcmux", lyrics_backend="lrcmux")
        found_by_genius(snap, 2, "from genius")
        report = tmp_path / "report.tsv"
        counts = backfill.merge(str(snap), prod.path,
                                list(backfill.RUN_SOURCES), apply=True,
                                report=str(report))
        assert (counts["merged"], counts["already"]) == (2, 1)
        assert lyrics_of(prod.path, 1) == "from lrcmux"
        assert flex(prod.path, 1)["lyrics_backend"] == "lrcmux"
        rows = [r.split("\t") for r in report.read_text().splitlines()[1:]]
        assert [r[:2] for r in rows] == [["1", "merged"], ["2", "merged"]]
        # The CLI's default is the run's sources too (dry run: 0 to merge).
        assert backfill.main(["merge", "--snapshot", str(snap), "--library",
                              str(prod.path)]) == 0

    def test_a_removed_item_is_gone(self, backfill, prod, tmp_path):
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found")
        prod.get_item(1).remove()
        assert backfill.merge(str(snap), prod.path, ["genius"],
                              apply=True)["gone"] == 1

    def test_only_the_named_sources(self, backfill, prod, tmp_path):
        # Lyrics the snapshot already had from other sources are not the
        # run's: production may have cleared them on purpose.
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found", lyrics_backend="lrclib")
        counts = backfill.merge(str(snap), prod.path, ["genius"], apply=True)
        assert sum(counts.values()) == 0
        assert lyrics_of(prod.path, 1) == ""

    def test_a_second_merge_is_harmless_and_keeps_owed_writes(
            self, backfill, prod, tmp_path):
        add(prod, "a")
        add(prod, "b")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "one")
        found_by_genius(snap, 2, "two")
        ids = tmp_path / "owed.txt"
        backfill.merge(str(snap), prod.path, ["genius"], apply=True,
                       ids_out=str(ids))
        # Item 2's tag write has happened since; item 1's has not.
        conn = sqlite3.connect(prod.path)
        conn.execute("DELETE FROM item_attributes WHERE entity_id = 2"
                     " AND key = 'lyrics_write_failed'")
        conn.commit()
        conn.close()
        ids.unlink()
        counts = backfill.merge(str(snap), prod.path, ["genius"], apply=True,
                                ids_out=str(ids))
        assert (counts["owed"], counts["already"], counts["merged"]) == (1, 1, 0)
        assert ids.read_text().split() == ["1"]

    def test_refuses_the_same_file_twice(self, backfill, prod):
        with pytest.raises(backfill.Refused):
            backfill.merge(prod.path, prod.path, ["genius"], apply=True)

    def test_still_owed(self, backfill, prod, tmp_path, capsys):
        add(prod, "a")
        add(prod, "b", lyrics_write_failed=True)
        ids = tmp_path / "ids.txt"
        ids.write_text("1\n2\n2\nx\n")
        backfill.still_owed(prod.path, str(ids))
        assert capsys.readouterr().out.split() == ["2"]


class TestPartition:
    def test_even_parts_that_cover_every_id(self, backfill, prod, tmp_path):
        for n in range(10):
            add(prod, f"t{n}", lyrics="words" if n in (0, 1, 2, 3) else "")
        snap = take(backfill, prod, tmp_path)
        # Owed: ids 5..10 (six tracks); ids 1..4 have lyrics.
        parts = backfill.partition(str(snap), 3)
        assert parts == [(["id:0..6"], 2), (["id:7..8"], 2), (["id:9.."], 2)]

    def test_skipped_tracks_do_not_count(self, backfill, prod, tmp_path):
        for n in range(6):
            add(prod, f"t{n}")
        snap = take(backfill, prod, tmp_path)
        skips = tmp_path / "skips.txt"
        skips.write_text("1\n2\n3\n")
        # Owed: ids 4..6.
        assert backfill.partition(str(snap), 2, [str(skips)]) == [
            (["id:0..4"], 1), (["id:5.."], 2)]

    def test_more_parts_than_tracks(self, backfill, prod, tmp_path):
        add(prod, "a")
        add(prod, "b")
        snap = take(backfill, prod, tmp_path)
        assert backfill.partition(str(snap), 5) == [(["id:0..1"], 1),
                                                    (["id:2.."], 1)]

    def test_one_part_is_everything(self, backfill, prod, tmp_path):
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        assert backfill.partition(str(snap), 1) == [(["id:0.."], 1)]

    def test_nothing_left(self, backfill, prod, tmp_path):
        add(prod, "a", lyrics="words")
        snap = take(backfill, prod, tmp_path)
        with pytest.raises(backfill.Refused, match="no track"):
            backfill.partition(str(snap), 2)

    def test_beets_reads_the_queries_as_the_parts(self, backfill, prod,
                                                  tmp_path):
        for n in range(7):
            add(prod, f"t{n}")
        snap = take(backfill, prod, tmp_path)
        found = [sorted(i.id for i in prod.items(q))
                 for q, _ in backfill.partition(str(snap), 3)]
        assert found == [[1, 2], [3, 4], [5, 6, 7]]

    def added_at(self, prod, item_id, epoch):
        item = prod.get_item(item_id)
        item.added = epoch
        item.store()

    def test_since_counts_and_asks_only_newer_imports(self, backfill, prod,
                                                      tmp_path):
        # A periodic update. Years apart, so no time zone moves a track
        # across the line (beets reads the query in this host's zone; the
        # run sets TZ=UTC).
        old, new = 1_600_000_000, 1_800_000_000  # 2020, 2027
        since = 1_700_000_000                    # 2023-11-14T22:13:20Z
        for n in range(6):
            add(prod, f"t{n}")
            self.added_at(prod, n + 1, new if n % 2 else old)
        add(prod, "has", lyrics="words")
        self.added_at(prod, 7, new)
        snap = take(backfill, prod, tmp_path)
        parts = backfill.partition(str(snap), 2, since=since)
        assert parts == [
            (["id:0..3", "added:2023-11-14T22:13:20.."], 1),
            (["id:4..", "added:2023-11-14T22:13:20.."], 2),
        ]
        found = [sorted(i.id for i in prod.items(q)
                        if not i.lyrics)  # the run adds --missing-only
                 for q, _ in parts]
        assert found == [[2], [4, 6]]

    def test_since_with_nothing_new(self, backfill, prod, tmp_path):
        add(prod, "a")
        self.added_at(prod, 1, 1_600_000_000)
        snap = take(backfill, prod, tmp_path)
        with pytest.raises(backfill.Refused, match="added since"):
            backfill.partition(str(snap), 1, since=1_700_000_000)

    def test_cli_prints_shell_quoted_queries(self, backfill, prod, tmp_path,
                                            capsys):
        add(prod, "a")
        self.added_at(prod, 1, 1_800_000_000)
        snap = take(backfill, prod, tmp_path)
        capsys.readouterr()
        assert backfill.main(["partition", "--snapshot", str(snap), "--parts",
                              "1", "--since", "2023-11-14T22:13:20+00:00"]) == 0
        out = capsys.readouterr().out.splitlines()
        assert out == [
            "# tracks added since 2023-11-14T22:13:20 UTC",
            "1/1\tid:0.. added:2023-11-14T22:13:20..\t1 tracks",
        ]

    def test_since_rejects_a_non_time(self, backfill, prod, tmp_path):
        add(prod, "a")
        snap = take(backfill, prod, tmp_path)
        with pytest.raises(backfill.Refused, match="ISO 8601"):
            backfill.parse_since("last tuesday", str(snap))


class TestPreflight:
    @pytest.fixture
    def beetsdir(self, tmp_path, monkeypatch):
        d = tmp_path / "beetsdir"
        d.mkdir()
        keys = tmp_path / "keys.txt"
        keys.write_text("k\n")
        plugdir = tmp_path / "plugins"
        plugdir.mkdir()
        shutil.copy(FORK, plugdir / "lyrics.py")
        (d / "config.yaml").write_text(
            f"library: {tmp_path / 'library.db'}\n"
            f"pluginpath: [{plugdir}]\n"
            "plugins: lyrics zero\n"
            "import:\n    write: yes\n"
            f"lyrics:\n    genius_api_keys_file: {keys}\n"
            "    sources: [lrclib, lrcmux]\n"
            "    proxy: http://user:pw@rotator:3128\n")
        monkeypatch.setenv("BEETSDIR", str(d))
        Library(str(tmp_path / "library.db"))._close()
        shutil.copy(tmp_path / "library.db", tmp_path / "snap.db")
        yield d
        config.clear()
        config.read(user=False, defaults=True)

    def overlay(self, tmp_path, text):
        path = tmp_path / "overlay.yaml"
        path.write_text(text)
        return str(path)

    GOOD = ("library: {snap}\nplugins: lyrics\nimport:\n    write: no\n"
            "lyrics:\n    auto: no\n    sources: [genius]\n    threads: 3\n"
            "    genius_min_interval: 1.0\n")

    def test_the_shipped_overlay_shape_passes(self, backfill, beetsdir,
                                              tmp_path, capsys):
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        backfill.preflight(ov, str(tmp_path / "library.db"))
        out = capsys.readouterr().out
        assert "http://***@rotator:3128" in out
        assert "3.00 requests/s" in out

    def test_a_direct_route_shows_one_pace_for_the_ip(self, backfill, beetsdir,
                                                      tmp_path, capsys):
        # Direct, the fork shares one pace between every thread's client.
        text = self.GOOD.format(snap=tmp_path / "snap.db") + "    proxy: ''\n"
        backfill.preflight(self.overlay(tmp_path, text),
                           str(tmp_path / "library.db"))
        out = capsys.readouterr().out
        assert "DIRECT" in out
        assert "shared by 3 thread(s) = at most 1.00 requests/s" in out

    @pytest.mark.parametrize("change, why", [
        (("{snap}", "{prod}"), "production library"),
        (("write: no", "write: yes"), "import.write"),
        (("[genius]", "[genius, lrclib]"), "lyrics.sources"),
        (("plugins: lyrics", "plugins: zero"), "plugins"),
    ])
    def test_refuses(self, backfill, beetsdir, tmp_path, change, why):
        text = self.GOOD.replace(*change).format(
            snap=tmp_path / "snap.db", prod=tmp_path / "library.db")
        with pytest.raises(backfill.Refused, match=why):
            backfill.preflight(self.overlay(tmp_path, text),
                               str(tmp_path / "library.db"))

    @pytest.mark.parametrize("sources, extra, why", [
        ("[lrcmux, genius]", "", "wait_for_every_source is off"),
        ("[genius, lrcmux]", "    wait_for_every_source: yes\n", "lyrics.sources"),
        ("[lrcmux, lrclib]", "", "lyrics.sources"),
        ("[]", "", "lyrics.sources"),
    ])
    def test_refuses_these_sources(self, backfill, beetsdir, tmp_path,
                                   sources, extra, why):
        text = self.GOOD.replace("[genius]", sources).format(
            snap=tmp_path / "snap.db") + extra
        with pytest.raises(backfill.Refused, match=why):
            backfill.preflight(self.overlay(tmp_path, text),
                               str(tmp_path / "library.db"))

    def test_lrcmux_then_genius_waiting_for_both_passes(
            self, backfill, beetsdir, tmp_path, capsys):
        text = self.GOOD.replace("[genius]", "[lrcmux, genius]").format(
            snap=tmp_path / "snap.db") + "    wait_for_every_source: yes\n"
        backfill.preflight(self.overlay(tmp_path, text),
                           str(tmp_path / "library.db"))
        out = capsys.readouterr().out
        assert "sources:  lrcmux, genius" in out
        assert "lrcmux:   via http://***@rotator:3128" in out

    def test_lrcmux_alone_needs_no_genius(self, backfill, beetsdir, tmp_path,
                                          monkeypatch):
        import importlib.util
        real = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util, "find_spec",
            lambda name, *a: None if name == "lyricsgenius" else real(name, *a))
        cfg = beetsdir / "config.yaml"  # no Genius key anywhere
        cfg.write_text(cfg.read_text().replace("genius_api_keys_file:",
                                               "unused:"))
        text = self.GOOD.replace("[genius]", "[lrcmux]").format(
            snap=tmp_path / "snap.db")
        backfill.preflight(self.overlay(tmp_path, text),
                           str(tmp_path / "library.db"))

    def test_a_single_key_config_passes(self, backfill, beetsdir, tmp_path):
        # No genius_api_keys_file anywhere: the plugin's defaults are not
        # loaded, so reading it used to raise NotFoundError.
        cfg = beetsdir / "config.yaml"
        cfg.write_text(cfg.read_text().replace(
            "genius_api_keys_file:", "genius_api_key: k\n    unused:"))
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        backfill.preflight(ov, str(tmp_path / "library.db"))

    def test_refuses_a_genius_proxy_overriding_the_overlay(
            self, backfill, beetsdir, tmp_path):
        cfg = beetsdir / "config.yaml"
        cfg.write_text(cfg.read_text()
                       + "    genius_proxy: http://user:pw@other:3128\n")
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        with pytest.raises(backfill.Refused, match=r"genius_proxy \(http://\*\*\*@other"):
            backfill.preflight(ov, str(tmp_path / "library.db"))
        # The shipped overlay's genius_proxy: '' puts the overlay's exit back.
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db")
                          + "    genius_proxy: ''\n")
        backfill.preflight(ov, str(tmp_path / "library.db"))

    def test_refuses_a_missing_dependency(self, backfill, beetsdir, tmp_path,
                                          monkeypatch):
        # Without lyricsgenius the fork logs every track failed, fast.
        import importlib.util
        real = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util, "find_spec",
            lambda name, *a: None if name == "lyricsgenius" else real(name, *a))
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        with pytest.raises(backfill.Refused, match="lyricsgenius"):
            backfill.preflight(ov, str(tmp_path / "library.db"))

    @pytest.mark.parametrize("fork, why", [
        (None, "bundled lyrics plugin"),
        ("def fetch(): pass\n", "predates this backfill"),
        # The pause wait alone: an older build of this branch.
        ("def paused_for(): pass\n", "predates this backfill"),
    ])
    def test_refuses_without_the_current_fork(self, backfill, beetsdir,
                                              tmp_path, fork, why):
        target = tmp_path / "plugins" / "lyrics.py"
        if fork is None:
            target.unlink()
        else:
            target.write_text(fork)
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        with pytest.raises(backfill.Refused, match=why):
            backfill.preflight(ov, str(tmp_path / "library.db"))

    def snap_with(self, tmp_path, n=3):
        lib = Library(str(tmp_path / "snap.db"))
        try:
            for i in range(n):
                add(lib, f"t{i}", lyrics="words" if i == 0 else "")
        finally:
            lib._close()

    def test_checkquery_counts_the_partition_in_sql(
            self, backfill, beetsdir, tmp_path, capsys, monkeypatch):
        # `beet ls` over a 240k-track partition held 4.2 GB and was
        # OOM-killed on the run hosts (2026-11-24): never load the items.
        self.snap_with(tmp_path)
        monkeypatch.setattr(Library, "items", lambda *a, **k: pytest.fail(
            "lib.items() loads every match"))
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        assert backfill.check_query(ov, ["id:0..2"]) == (2, 1)
        assert "2 tracks, 1 without lyrics" in capsys.readouterr().out
        # A periodic update's query, as `partition --since` prints it.
        assert backfill.check_query(ov, ["id:0..", "added:2000-01-01T00:00:00.."]) == (3, 2)

    @pytest.mark.parametrize("query, why", [
        (["mood:x"], "needs more than the items table"),
        (["artpath:x"], "needs more than the items table"),
        (["id:a..b"], "cannot parse"),
    ])
    def test_checkquery_refuses(self, backfill, beetsdir, tmp_path, query, why):
        self.snap_with(tmp_path)
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        with pytest.raises(backfill.Refused, match=why):
            backfill.check_query(ov, query)

    def test_checkquery_from_the_command_line(self, backfill, beetsdir, tmp_path,
                                              capsys):
        self.snap_with(tmp_path)
        ov = self.overlay(tmp_path, self.GOOD.format(snap=tmp_path / "snap.db"))
        assert backfill.main(["checkquery", "--overlay", ov, "--", "id:2.."]) == 0
        assert "2 tracks, 2 without lyrics" in capsys.readouterr().out
        assert backfill.main(["checkquery", "--overlay", ov, "--", "mood:x"]) == 1

    def test_the_shipped_overlay_file_is_well_formed(self, backfill, beetsdir,
                                                     tmp_path):
        shipped = (SCRIPT.parent / "overlay.yaml").read_text()
        text = shipped.replace(
            "/home/debian/beets/genius-backfill/library-snapshot.db",
            str(tmp_path / "snap.db"))
        assert text != shipped
        backfill.preflight(self.overlay(tmp_path, text),
                           str(tmp_path / "library.db"))


class TestWriteStep:
    """The merged items, written by the fork with the production config, as
    `genius-backfill.sh write` runs it."""

    @pytest.fixture
    def fork(self):
        pytest.importorskip("bs4", reason="the lyrics plugin needs beautifulsoup4")
        import beetsplug  # noqa: F401

        saved = sys.modules.get("beetsplug.lyrics")
        spec = importlib.util.spec_from_file_location("beetsplug.lyrics", FORK)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["beetsplug.lyrics"] = mod
        try:
            spec.loader.exec_module(mod)
            yield mod
        finally:
            plugins._instances.clear()
            cached_classproperty.cache.clear()
            if saved is None:
                sys.modules.pop("beetsplug.lyrics", None)
            else:
                sys.modules["beetsplug.lyrics"] = saved

    def run(self, fork, lib, *argv):
        plugin = fork.LyricsPlugin()
        plugins._instances[:] = [plugin]
        cached_classproperty.cache.clear()
        (cmd,) = plugin.commands()
        opts, args = cmd.parser.parse_args(list(argv))
        cmd.func(lib, opts, args)

    def test_writes_stored_lyrics_through_the_production_skip_file(
            self, backfill, fork, prod, tmp_path, monkeypatch):
        config["lyrics"]["sources"] = ["lrclib"]
        skips = tmp_path / "skips-lyrics.txt"
        config["lyrics"]["skip_file"] = str(skips)
        add(prod, "a")
        add(prod, "b")
        # lrclib had nothing for either: both are in the production skip file.
        skips.write_text("1\n2\n")
        snap = take(backfill, prod, tmp_path)
        found_by_genius(snap, 1, "found")
        backfill.merge(str(snap), prod.path, ["genius"], apply=True)

        def no_source(*_):
            raise AssertionError("the write step asked a source")

        monkeypatch.setattr(fork.LRCLib, "fetch", no_source)
        written = []
        monkeypatch.setattr(
            Item, "write", lambda self, *a, **k: written.append(self.id))
        log = tmp_path / "write.tsv"

        # Without --skip-file '' the configured skip file drops the item.
        self.run(fork, prod, "-w", "--log-file", str(log), "id:1")
        assert written == []
        self.run(fork, prod, "-w", "--skip-file", "", "--log-file", str(log),
                 "id:1")
        assert written == [1]
        rows = [r.split("\t") for r in log.read_text().splitlines()[1:]]
        assert [r[1:3] for r in rows] == [["rewritten", "genius"]]
        item = prod.get_item(1)
        assert item.lyrics == "found"
        assert "lyrics_write_failed" not in item
        # Again: nothing owed, nothing fetched, nothing written.
        self.run(fork, prod, "-w", "--skip-file", "", "--log-file", str(log),
                 "id:1")
        assert written == [1]
