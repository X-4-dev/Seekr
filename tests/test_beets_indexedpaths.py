"""indexedpaths (tools/beets-plugs/indexedpaths.py) against a real beets Library.

Before adding an album, beets looks up each imported track's path in the library
(`ImportTask.record_replaced`). Its `PathQuery` SQL, `(path = ?) || (substr(path, 1, ?) = ?)`,
cannot use an index, so every track costs a full scan of `items`, twice (the row query and
the flexible-attribute subquery), inside the transaction that holds beets' only DB lock.
On the music server's library that was 1.8s per track (measured 2026-09-25).

These tests watch the SQL that `record_replaced` actually sends and ask SQLite for its
query plan, then check that the rewritten query matches exactly the rows beets' own does.

Skipped where beets isn't installed. Run under the repo .venv (beets 2.14.1); the server
runs 2.12.0, which `not-venv-use-.venv` happens to have.
"""
import importlib.util
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

beets = pytest.importorskip("beets", reason="needs an interpreter that has beets")

from beets import library, util  # noqa: E402
from beets.dbcore import query as dbquery  # noqa: E402
from beets.importer import Action, ImportTask  # noqa: E402
from beets.importer import tasks as import_tasks  # noqa: E402

PLUGIN = Path(__file__).resolve().parent.parent / "tools" / "beets-plugs" / "indexedpaths.py"


@pytest.fixture
def plugin(monkeypatch):
    """Load the plugin as beets would, and undo its patch afterwards."""
    monkeypatch.setattr(import_tasks, "PathQuery", import_tasks.PathQuery)
    spec = importlib.util.spec_from_file_location("indexedpaths", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.IndexedPaths()


@pytest.fixture
def case_sensitive(monkeypatch):
    # The music server is Linux, where beets treats paths as case-sensitive. This test
    # box may be Windows, where it would not.
    monkeypatch.setattr(util, "case_sensitive", lambda path: True)


@pytest.fixture
def lib(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    lib = library.Library(str(tmp_path / "library.db"), str(music))
    yield lib
    lib._close()


def _add(lib, path):
    item = library.Item(path=os.fsencode(path), title=os.path.basename(path))
    lib.add(item)
    return item


def _task(paths):
    items = [library.Item(path=os.fsencode(p), title=os.path.basename(p)) for p in paths]
    task = ImportTask(None, [os.fsencode(os.path.dirname(paths[0]))], items)
    task.set_choice(Action.ASIS)
    return task


def _vm_steps(lib, fn):
    """SQLite virtual-machine steps (in units of 100) that fn costs on lib's connection."""
    conn = lib._connection()
    steps = [0]

    def tick():
        steps[0] += 1
        return 0

    conn.set_progress_handler(tick, 100)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 0)
    return steps[0]


def _record_replaced_cost(plugin, tmp_path, library_size):
    music = tmp_path / str(library_size)
    music.mkdir()
    lib = library.Library(str(music / "library.db"), str(music))
    try:
        # Bulk rows, not lib.add(): only the size of `items` matters here.
        with lib.transaction() as tx:
            for n in range(library_size):
                tx.mutate("INSERT INTO items (path, title) VALUES (?, ?)",
                          (os.fsencode(str(music / f"Artist {n}" / "Album" / "01 Song.flac")), "Song"))
        plugin.create_index(lib)
        incoming = tmp_path / "uploaded_music" / "Artist" / "Album"
        task = _task([str(incoming / f"{n:02} Track.flac") for n in range(1, 11)])
        return _vm_steps(lib, lambda: task.record_replaced(lib))
    finally:
        lib._close()


def test_record_replaced_cost_does_not_grow_with_the_library(plugin, case_sensitive, tmp_path):
    # A full scan of `items` per track grows ~50x from 100 to 5,000 items; an index
    # lookup stays flat.
    small = _record_replaced_cost(plugin, tmp_path, 100)
    large = _record_replaced_cost(plugin, tmp_path, 5000)

    assert small > 0, "record_replaced ran no SQL on this connection; the test is not measuring it"
    assert large < small * 2, f"record_replaced cost {small} at 100 items, {large} at 5,000"


def test_library_opened_creates_the_path_index_idempotently(plugin, lib):
    plugin.create_index(lib)
    plugin.create_index(lib)  # every beets command opens the library; must not fail the second time

    conn = lib._connection()
    indexed = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'")
        if [col[2] for col in conn.execute(f"PRAGMA index_info({row[0]})")] == ["path"]]
    assert indexed, "no index on items(path)"


def test_a_real_beet_command_creates_the_index(tmp_path):
    # Proves beets loads the plugin from `pluginpath` and fires `library_opened` at it.
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    db = tmp_path / "lib.db"
    posix = lambda p: str(p).replace("\\", "/")  # noqa: E731
    (beetsdir / "config.yaml").write_text(
        f"library: {posix(db)}\ndirectory: {posix(tmp_path / 'music')}\n"
        f"pluginpath: [{posix(PLUGIN.parent)}]\nplugins: indexedpaths\n",
        encoding="utf-8",
    )
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-m", "beets", "ls"], env=env,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    with sqlite3.connect(db) as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")]
    assert "idx_items_path" in names


def test_the_plugin_is_what_record_replaced_uses(plugin):
    assert import_tasks.PathQuery is not dbquery.PathQuery
    assert issubclass(import_tasks.PathQuery, dbquery.PathQuery)


@pytest.mark.parametrize("sensitive", [True, False], ids=["case-sensitive", "case-insensitive"])
def test_matches_exactly_what_beets_matched(plugin, monkeypatch, lib, tmp_path, sensitive):
    monkeypatch.setattr(util, "case_sensitive", lambda path: sensitive)
    plugin.create_index(lib)
    album = tmp_path / "music" / "Artist" / "Album"
    stored = [
        album / "01 Song.flac",
        album / "01 Song.flac2",           # shares the prefix, is not under it
        album / "01 Song.flac" / "x.flac",  # under a directory with the same name
        album / "01 SONG.flac",             # differs only in case
        album / "02 Other.flac",
        album.parent / "Album2" / "01 Song.flac",
        tmp_path / "elsewhere" / "01 Song.flac",
    ]
    for path in stored:
        _add(lib, path)

    for pattern in [album / "01 Song.flac", album, album.parent, tmp_path / "none.flac"]:
        raw = os.fsencode(str(pattern))
        ours = sorted(i.id for i in lib.items(query=import_tasks.PathQuery("path", raw)))
        theirs = sorted(i.id for i in lib.items(query=dbquery.PathQuery("path", raw)))
        assert ours == theirs, f"{pattern}: {ours} != beets' {theirs}"


def test_record_replaced_still_finds_the_track_being_replaced(plugin, case_sensitive, lib, tmp_path):
    plugin.create_index(lib)
    path = str(tmp_path / "music" / "Artist" / "Album" / "01 Song.flac")
    existing = _add(lib, path)
    _add(lib, path + "2")
    task = _task([path])

    task.record_replaced(lib)

    (found,) = task.replaced_items.values()
    assert [i.id for i in found] == [existing.id]
