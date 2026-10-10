"""indexedpaths (tools/beets-plugs/indexedpaths.py) against a real beets Library.

beets' `PathQuery` SQL, `(path = ?) || (substr(path, 1, ?) = ?)`, cannot use an index,
so every path lookup is a full scan of `items`, twice (the row query and the
flexible-attribute subquery). The importer does one per imported track
(`ImportTask.record_replaced`), inside the transaction that holds beets' only DB lock.
On the music server's library that was 1.8s per track (measured 2026-09-25), and the
Soularr stacks run on copies of that library.

These tests count the SQLite work a path lookup costs as the library grows, check that
the rewritten query matches exactly the rows beets' own SQL does, and check that both
the music server's copy and Soularr's image carry the same plugin.

Skipped where beets isn't installed. Run under the repo .venv (beets 2.14.1, as Soularr
pins); the music server runs 2.12.0, which `not-venv-use-.venv` happens to have.
"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import wave
from pathlib import Path

import pytest

beets = pytest.importorskip("beets", reason="needs an interpreter that has beets")
yaml = pytest.importorskip("yaml")
mediafile = pytest.importorskip("mediafile")

from beets import library, util  # noqa: E402
from beets.dbcore import query as dbquery  # noqa: E402
from beets.dbcore.db import Database  # noqa: E402
from beets.importer import Action, ImportTask  # noqa: E402
from beets.plugins import BeetsPlugin  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "tools" / "beets-plugs" / "indexedpaths.py"
SOULARR_CONFIG = REPO / "soularr" / "beets" / "config.yaml"


def _yaml_path(p):
    """p as a YAML scalar with forward slashes. JSON strings are valid YAML
    double-quoted scalars, so odd temp paths stay one value."""
    return json.dumps(str(p).replace("\\", "/"))


class BeetsPathQuery(dbquery.PathQuery):
    """beets' PathQuery with its own SQL, captured before any test loads the plugin."""

    col_clause = dbquery.PathQuery.col_clause


@pytest.fixture
def plugin(monkeypatch):
    """Load the plugin as beets would, and undo its patch afterwards."""
    monkeypatch.setattr(dbquery.PathQuery, "col_clause", dbquery.PathQuery.col_clause)
    monkeypatch.setattr(Database, "_create_connection", Database._create_connection)
    # register_listener appends to BeetsPlugin's class-level registries; give each test
    # its own list so plugin instances don't pile up across tests.
    for registry in (BeetsPlugin.listeners, BeetsPlugin._raw_listeners):
        monkeypatch.setitem(registry, "library_opened", list(registry["library_opened"]))
    spec = importlib.util.spec_from_file_location("indexedpaths", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.IndexedPaths()


@pytest.fixture
def case_sensitive(monkeypatch):
    # The music server and the Soularr containers are Linux, where beets treats paths
    # as case-sensitive. This test box may be Windows, where it would not.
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


def _cost(plugin, tmp_path, library_size, lookup):
    """What `lookup(lib, music_dir)` costs in a library of `library_size` items."""
    music = tmp_path / str(library_size)
    music.mkdir()
    # Tracks outside the library `directory` are stored as full native paths on every
    # platform. (Inside it, beets 2.14 stores `a/b` but builds a Windows folder query
    # as `a/b\`, which matches nothing: a beets quirk the Linux hosts never meet.)
    lib = library.Library(str(music / "library.db"), str(music / "library"))
    try:
        # Bulk rows, not lib.add(): only the size of `items` matters here.
        with lib.transaction() as tx:
            for n in range(library_size):
                tx.mutate("INSERT INTO items (path, title) VALUES (?, ?)",
                          (os.fsencode(str(music / f"Artist {n}" / "Album" / "01 Song.flac")), "Song"))
        plugin.create_index(lib)
        return _vm_steps(lib, lambda: lookup(lib, music))
    finally:
        lib._close()


def _assert_flat(plugin, tmp_path, lookup):
    # A full scan of `items` grows ~50x from 100 to 5,000 items; an index lookup stays flat.
    small = _cost(plugin, tmp_path, 100, lookup)
    large = _cost(plugin, tmp_path, 5000, lookup)
    assert small > 0, "the lookup ran no SQL on this connection; the test is not measuring it"
    assert large < small * 2, f"cost {small} at 100 items, {large} at 5,000"


def test_record_replaced_cost_does_not_grow_with_the_library(plugin, case_sensitive, tmp_path):
    def record_replaced(lib, music):
        incoming = music.parent / "uploaded_music" / "Artist" / "Album"
        _task([str(incoming / f"{n:02} Track.flac") for n in range(1, 11)]).record_replaced(lib)

    _assert_flat(plugin, tmp_path, record_replaced)


def test_a_path_query_does_not_grow_with_the_library(plugin, case_sensitive, tmp_path):
    # What `beet ls/rm/move path:<dir>` builds, and what other plugins call.
    def path_query(lib, music):
        album = os.fsencode(str(music / "Artist 7" / "Album"))
        assert len(list(lib.items(dbquery.PathQuery("path", album)))) == 1

    _assert_flat(plugin, tmp_path, path_query)


def test_library_opened_creates_the_path_index_idempotently(plugin, lib):
    plugin.create_index(lib)
    plugin.create_index(lib)  # every beets command opens the library; must not fail the second time

    conn = lib._connection()
    indexed = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'")
        if [col[2] for col in conn.execute(f"PRAGMA index_info({row[0]})")] == ["path"]]
    assert indexed, "no index on items(path)"


def test_an_existing_path_index_under_another_name_is_reused(plugin, lib):
    with lib.transaction() as tx:
        tx.mutate("CREATE INDEX hand_made_path ON items (path)")

    plugin.create_index(lib)

    names = [r[0] for r in lib._connection().execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'")]
    assert "hand_made_path" in names and "idx_items_path" not in names, names


def test_a_failed_index_build_does_not_fail_the_command(plugin, lib, monkeypatch):
    # A read-only library, or another beets process holding the write lock: every beet
    # command fires library_opened, so raising here would make all of them fail.
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    # The plugin module is loaded from a file path, not sys.modules: patch its globals.
    monkeypatch.setitem(type(plugin).create_index.__globals__, "_has_path_index", locked)
    warnings = []
    monkeypatch.setattr(plugin._log, "warning", lambda msg, *args: warnings.append(msg.format(*args)))
    plugin.create_index(lib)

    assert warnings == ["could not create idx_items_path: database is locked"], warnings


def test_a_nocase_path_index_is_not_mistaken_for_a_usable_one(plugin, lib):
    # SQLite will not search a NOCASE index for the plugin's BINARY comparisons, so
    # reusing it would leave every path lookup a full scan.
    with lib.transaction() as tx:
        tx.mutate("CREATE INDEX nocase_path ON items (path COLLATE NOCASE)")

    plugin.create_index(lib)

    names = [r[0] for r in lib._connection().execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'items'")]
    assert "idx_items_path" in names, names


def test_every_connection_gets_the_bigger_page_cache(plugin, tmp_path):
    import threading

    lib = library.Library(str(tmp_path / "library.db"), str(tmp_path))
    sizes = [lib._connection().execute("PRAGMA cache_size").fetchone()[0]]
    # beets opens one connection per thread: the importer's stages each get one.
    worker = threading.Thread(target=lambda: sizes.append(
        lib._connection().execute("PRAGMA cache_size").fetchone()[0]))
    worker.start()
    worker.join()

    assert sizes == [-64 * 1024, -64 * 1024]


def test_cache_mb_0_leaves_sqlites_own_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(Database, "_create_connection", Database._create_connection)
    spec = importlib.util.spec_from_file_location("indexedpaths", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.install_cache(0)

    lib = library.Library(str(tmp_path / "library.db"), str(tmp_path))
    with sqlite3.connect(":memory:") as fresh:
        default = fresh.execute("PRAGMA cache_size").fetchone()[0]
    assert lib._connection().execute("PRAGMA cache_size").fetchone()[0] == default


def test_installing_twice_wraps_once(plugin, tmp_path):
    type(plugin).__init__.__globals__["install_cache"](32)

    lib = library.Library(str(tmp_path / "library.db"), str(tmp_path))
    assert lib._connection().execute("PRAGMA cache_size").fetchone()[0] == -32 * 1024


def test_a_real_beet_command_creates_the_index(tmp_path):
    # Proves beets loads the plugin from `pluginpath` and fires `library_opened` at it.
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    db = tmp_path / "lib.db"
    (beetsdir / "config.yaml").write_text(
        f"library: {_yaml_path(db)}\ndirectory: {_yaml_path(tmp_path / 'music')}\n"
        f"pluginpath: [{_yaml_path(PLUGIN.parent)}]\nplugins: indexedpaths\n",
        encoding="utf-8",
    )
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-m", "beets", "ls"], env=env,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    with sqlite3.connect(db) as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")]
    assert "idx_items_path" in names


@pytest.mark.parametrize("sensitive", [True, False], ids=["case-sensitive", "case-insensitive"])
def test_matches_exactly_what_beets_matched(plugin, monkeypatch, lib, tmp_path, sensitive):
    monkeypatch.setattr(util, "case_sensitive", lambda path: sensitive)
    plugin.create_index(lib)
    # Outside the library `directory`, for the reason given in _cost.
    album = tmp_path / "outside" / "Artist" / "Album"
    stored = [
        album / "01 Song.flac",
        album / "01 Song.flac2",           # shares the prefix, is not under it
        album / "01 Song.flac" / "x.flac",  # under a directory with the same name
        album / "01 SONG.flac",             # differs only in case
        album / "02 Other.flac",
        album.parent / "Album2" / "01 Song.flac",
        # Exactly the range's end: the folder query's name plus the byte after the
        # separator ('/' then '0' on Linux, '\' then ']' on Windows).
        album.parent / "Album0",
        album.parent / "Album]",
        tmp_path / "elsewhere" / "01 Song.flac",
    ]
    for path in stored:
        _add(lib, path)

    absent = tmp_path / "none.flac"
    for pattern in [album / "01 Song.flac", album, album.parent, tmp_path, absent]:
        raw = os.fsencode(str(pattern))
        ours = sorted(i.id for i in lib.items(query=dbquery.PathQuery("path", raw)))
        theirs = sorted(i.id for i in lib.items(query=BeetsPathQuery("path", raw)))
        assert bool(theirs) == (pattern != absent), f"{pattern}: the fixture is not testing anything"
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


CASE_SENSITIVE_PLUGIN = '''
from beets import util
from beets.plugins import BeetsPlugin

util.case_sensitive = lambda path: True  # as on the Linux hosts


class CaseSensitive(BeetsPlugin):
    pass
'''


def _write_track(path, n):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(path))
    f.albumartist = f.artist = "Path Artist"
    f.album = "Path Album"
    f.title = f"Song {n}"
    f.track = n
    f.save()


def _import_then_reimport(tmp_path, plugins):
    """Import a 3-track album, then import it again where it now lives, as-is.

    The second import is the case record_replaced exists for: every track is already
    in the library at that path, so beets must replace the rows rather than add
    three more. Returns what the library holds afterwards.
    """
    beetsdir = tmp_path / "beetsdir"
    fakedir = tmp_path / "fakeplugs"
    for d in (beetsdir, fakedir):
        d.mkdir(parents=True)
    (fakedir / "casesensitive.py").write_text(CASE_SENSITIVE_PLUGIN, encoding="utf-8")
    db = tmp_path / "lib.db"
    processed = tmp_path / "processed"
    (beetsdir / "config.yaml").write_text(
        f"library: {_yaml_path(db)}\ndirectory: {_yaml_path(processed)}\n"
        f"pluginpath: [{_yaml_path(PLUGIN.parent)}, {_yaml_path(fakedir)}]\nplugins: {plugins}\n"
        "import: {move: yes, quiet: yes, resume: no, incremental: no}\n",
        encoding="utf-8",
    )
    album = tmp_path / "stage" / "album"
    album.mkdir(parents=True)
    for n in (1, 2, 3):
        _write_track(album / f"{n:02d}.wav", n)
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}

    def beet_import(source):
        result = subprocess.run([sys.executable, "-m", "beets", "import", "-q", "-A", str(source)],
                                env=env, capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, result.stderr

    beet_import(album)
    (moved_to,) = {p.parent for p in processed.rglob("*.wav")}
    beet_import(moved_to)

    with sqlite3.connect(db) as conn:
        paths = sorted(os.fsdecode(p) for (p,) in conn.execute("SELECT path FROM items"))
        albums = conn.execute("SELECT count(*) FROM albums").fetchone()[0]
        indexes = {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    return paths, albums, indexes


def test_a_real_reimport_replaces_the_tracks_exactly_as_beets_does(tmp_path):
    ours = _import_then_reimport(tmp_path / "with", "casesensitive indexedpaths")
    theirs = _import_then_reimport(tmp_path / "without", "casesensitive")

    assert "idx_items_path" in ours[2]
    assert len(ours[0]) == 3 and ours[1] == 1, ours  # replaced, not added again
    assert ours[:2] == theirs[:2]


def test_soularr_loads_the_plugin():
    # The Soularr stacks import against copies of the music server's library.
    plugins = yaml.safe_load(SOULARR_CONFIG.read_text(encoding="utf-8"))["plugins"]
    assert "indexedpaths" in plugins.split()
