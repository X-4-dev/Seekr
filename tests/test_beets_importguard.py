"""importguard (tools/beets-plugs/importguard.py) in real `beet import`s.

The corpus is 6 albums of 3 silent MP3s; a stand-in source (`guardsrc`) matches
each exactly. `guardstage`, an import stage after the library add, is slow, so
albums queue between "added to the library" and "files moved" as they do on the
server. It can ask for the stop itself after a given album (deterministic), or
the test sends a real signal.

Skipped where beets isn't installed. Both the repo .venv and the system py -3.14 have it.
"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")
mediafile = pytest.importorskip("mediafile")

REPO = Path(__file__).resolve().parent.parent
PLUGS = REPO / "tools" / "beets-plugs"
FRAME = bytes([0xFF, 0xF3, 0x18, 0xC0]) + bytes(32)  # MPEG-2 L3 8 kbps mono, 36 ms
ALBUMS = [f"Album {n}" for n in range(1, 7)]
TRACKS = 3

GUARDSRC = '''
import json, os, time
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin
from beets.plugins import BeetsPlugin


class GuardSrc(MetadataSourcePlugin):
    def candidates(self, items, artist, album, va_likely):
        # As slow as a real lookup, so albums reach the library add one by
        # one rather than all at once.
        time.sleep(float(os.environ.get("GUARD_LOOKUP_DELAY", "0.3")))
        tracks = [TrackInfo(title=i.title, track_id=f"{album}-{n}", index=n,
                            length=i.length)
                  for n, i in enumerate(sorted(items, key=lambda i: i.track), 1)]
        yield AlbumInfo(tracks=tracks, album=album, album_id=f"id-{album}",
                        artist="Guard Artist", artist_id="guard",
                        data_source=self.data_source)

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
'''

GUARDSTAGE = '''
import json, os, time
from beets.plugins import BeetsPlugin


class GuardStage(BeetsPlugin):
    """After the library add: slow, records each album, and with
    GUARD_STOP_AFTER=N asks importguard to stop once N albums got here."""

    def __init__(self):
        super().__init__()
        self.import_stages = [self.slow]
        self.seen = 0

    def slow(self, session, task):
        if not getattr(task, "is_album", False) or not task.imported_items():
            return
        self.seen += 1
        with open(os.environ["GUARD_LOG"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"stage": task.imported_items()[0].album}) + "\\n")
        stop_after = int(os.environ.get("GUARD_STOP_AFTER", "0"))
        if stop_after and self.seen == stop_after:
            import beetsplug.importguard as guard
            guard.request_stop()
        time.sleep(float(os.environ.get("GUARD_DELAY", "0.4")))
'''

CONFIG = """directory: {music}
library: {library}
pluginpath: [{plugs}, {fake}]
plugins: guardsrc guardstage fetchart embedart {extra_plugins} importguard
guardsrc:
  data_source_mismatch_penalty: 0.0
fetchart:
  sources: [filesystem]
  auto: no
embedart:
  auto: yes
match:
  strong_rec_thresh: 0.3
import:
  move: yes
  write: yes
  quiet: yes
  quiet_fallback: skip
  resume: yes
  incremental: no
paths:
  default: $albumartist/$album/$track $title
importguard:
  inbox: [{inbox}]
"""


def _mp3(path, seconds, album, n):
    path.write_bytes(FRAME * round(seconds / 0.036))
    f = mediafile.MediaFile(str(path))
    f.albumartist = f.artist = "Guard Artist"
    f.album = album
    f.title = f"{album} song {n}"
    f.track = n
    f.save()


@pytest.fixture
def env(tmp_path):
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "guardsrc.py").write_text(GUARDSRC, encoding="utf-8")
    (fake / "guardstage.py").write_text(GUARDSTAGE, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    inbox = tmp_path / "inbox"
    for a, album in enumerate(ALBUMS):
        folder = inbox / album
        folder.mkdir(parents=True)
        for n in range(1, TRACKS + 1):
            _mp3(folder / f"{n:02d}.mp3", 30 + a * 7 + n, album, n)

    def write_config(extra_plugins=""):
        (beetsdir / "config.yaml").write_text(CONFIG.format(
            music=(tmp_path / "music").as_posix(), library=(tmp_path / "lib.db").as_posix(),
            plugs=PLUGS.as_posix(), fake=fake.as_posix(), extra_plugins=extra_plugins,
            inbox=inbox.as_posix()),
            encoding="utf-8")

    write_config()
    base = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
            "GUARD_LOG": str(tmp_path / "guard.jsonl")}
    return {"tmp": tmp_path, "inbox": inbox, "music": tmp_path / "music",
            "lib": tmp_path / "lib.db", "env": base, "write_config": write_config}


def _beet(env, *args, extra=None, timeout=180):
    return subprocess.run([sys.executable, "-m", "beets", *args],
                          env={**env["env"], **(extra or {})}, capture_output=True,
                          text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def _state(env):
    """Per album: 'imported' (all in the library, files under music/),
    'inbox' (untouched, not in the library) or a description of the mess."""
    db = sqlite3.connect(env["lib"]) if env["lib"].exists() else None
    out = {}
    for album in ALBUMS:
        in_inbox = sorted((env["inbox"] / album).glob("*.mp3")) \
            if (env["inbox"] / album).exists() else []
        rows = db.execute("SELECT path FROM items WHERE album=?", (album,)).fetchall() \
            if db else []
        paths = [os.fsdecode(p) for (p,) in rows]
        on_disk = all((env["music"] / p).exists() if not os.path.isabs(p)
                      else os.path.exists(p) for p in paths)
        if len(rows) == TRACKS and not in_inbox and on_disk and \
                not any(os.path.isabs(p) for p in paths):
            out[album] = "imported"
        elif not rows and len(in_inbox) == TRACKS:
            out[album] = "inbox"
        else:
            out[album] = f"MESS rows={len(rows)} inbox={len(in_inbox)} files_ok={on_disk}"
    if db:
        db.close()
    return out


def test_without_importguard_a_stop_mid_pipeline_leaves_a_half_imported_album(env):
    # The premise: beets' own reaction to Ctrl-C (KeyboardInterrupt, here from
    # inside the slow stage) drops albums already added to the library.
    env["write_config"]()
    stage = (env["tmp"] / "fake" / "guardstage.py")
    stage.write_text(GUARDSTAGE.replace(
        "            import beetsplug.importguard as guard\n            guard.request_stop()\n",
        "            import _thread\n            _thread.interrupt_main()\n"),
        encoding="utf-8")
    cfg = (env["tmp"] / "beetsdir" / "config.yaml")
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(" importguard", ""),
                   encoding="utf-8")
    _beet(env, "import", "-q", str(env["inbox"]), extra={"GUARD_STOP_AFTER": "2"})
    states = _state(env)
    assert any(s.startswith("MESS") for s in states.values()), states


def test_a_requested_stop_drains_and_a_rerun_finishes(env):
    result = _beet(env, "-v", "import", "-q", str(env["inbox"]),
                   extra={"GUARD_STOP_AFTER": "2"})
    assert result.returncode == 130, result.stderr[-2000:]
    assert "stop requested" in result.stderr
    states = _state(env)
    # Every album is whole: imported, or untouched in the inbox.
    assert not [s for s in states.values() if s.startswith("MESS")], states
    imported = [a for a, s in states.items() if s == "imported"]
    assert 2 <= len(imported) < len(ALBUMS), states
    assert _beet(env, "importcheck").returncode == 0

    again = _beet(env, "import", "-q", str(env["inbox"]))
    assert again.returncode == 0, again.stderr[-2000:]
    assert set(_state(env).values()) == {"imported"}
    check = _beet(env, "importcheck")
    assert check.returncode == 0 and "importcheck: ok" in check.stdout


def _stop_signal(proc):
    if sys.platform == "win32":
        os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGTERM)


def test_a_real_signal_drains(env):
    log = Path(env["env"]["GUARD_LOG"])
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    proc = subprocess.Popen([sys.executable, "-m", "beets", "-v", "import", "-q",
                             str(env["inbox"])], env=env["env"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, creationflags=flags,
                            stdin=subprocess.DEVNULL)
    deadline = time.time() + 60
    while time.time() < deadline and (not log.exists() or not log.read_text().strip()):
        time.sleep(0.05)
    _stop_signal(proc)
    # A second at once, as systemd and `timeout` both send one: still a drain.
    time.sleep(0.2)
    _stop_signal(proc)
    _out, err = proc.communicate(timeout=120)
    assert proc.returncode == 130, err[-2000:]
    states = _state(env)
    assert not [s for s in states.values() if s.startswith("MESS")], states
    assert "inbox" in states.values(), states


def test_a_later_second_signal_aborts_with_exit_143():
    sys.path.insert(0, str(PLUGS))
    try:
        import importguard
    finally:
        sys.path.remove(str(PLUGS))
    importguard._state["stopped_at"] = None
    importguard._state["exit_hooked"] = True  # don't touch beets' listeners here
    importguard.request_stop()
    assert importguard.stopping()
    # systemd + timeout deliver two SIGTERMs at once: the same request.
    try:
        importguard.request_stop()
    except SystemExit:
        pytest.fail("a second signal right after the first aborted the import")
    importguard._state["stopped_at"] -= importguard.DEBOUNCE
    with pytest.raises(SystemExit) as aborted:
        importguard.request_stop()
    assert aborted.value.code == 143
    importguard._state["stopped_at"] = None


def test_signals_are_only_taken_over_during_an_import(env):
    # `beet version` (any non-import command) keeps Python's own SIGINT.
    script = ("import signal; from beets import plugins; plugins.load_plugins(); "
              "print(signal.getsignal(signal.SIGINT) is signal.default_int_handler)")
    out = subprocess.run([sys.executable, "-c", script], env=env["env"],
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "True", out.stderr


# --- importcheck ---------------------------------------------------------------------


def _imported(env):
    result = _beet(env, "import", "-q", str(env["inbox"]))
    assert result.returncode == 0, result.stderr[-2000:]
    assert set(_state(env).values()) == {"imported"}


def _crash_state(env, album, n_unmoved):
    """What a kill mid file stage leaves: `n_unmoved` of the album's files back
    in the inbox, their rows pointing there."""
    db = sqlite3.connect(env["lib"])
    rows = db.execute("SELECT id, path FROM items WHERE album=? ORDER BY track",
                      (album,)).fetchall()
    folder = env["inbox"] / album
    folder.mkdir(parents=True, exist_ok=True)
    moved_back = []
    for item_id, raw in rows[-n_unmoved:]:
        src = env["music"] / os.fsdecode(raw)
        dst = folder / src.name
        os.replace(src, dst)
        db.execute("UPDATE items SET path=? WHERE id=?", (os.fsencode(str(dst)), item_id))
        moved_back.append(dst)
    db.commit()
    db.close()
    return moved_back


def test_importcheck_finds_and_repairs_an_unmoved_album(env):
    _imported(env)
    moved_back = _crash_state(env, "Album 3", 2)
    # Tags in the stray files differ from the library: the repair writes them.
    f = mediafile.MediaFile(str(moved_back[0]))
    f.title = "stale"
    f.save()
    found = _beet(env, "importcheck")
    assert found.returncode == 2
    assert "unmoved: Guard Artist - Album 3" in found.stdout and "2 item(s) still in the inbox" in found.stdout

    repaired = _beet(env, "importcheck", "--repair")
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert "repaired: 2 file(s) in place" in repaired.stdout
    assert set(_state(env).values()) == {"imported"}
    db = sqlite3.connect(env["lib"])
    title, raw = db.execute("SELECT title, path FROM items WHERE album='Album 3' "
                            "ORDER BY track DESC").fetchone()
    db.close()
    assert mediafile.MediaFile(str(env["music"] / os.fsdecode(raw))).title == title
    assert _beet(env, "importcheck").returncode == 0


def test_importcheck_never_repairs_an_album_with_a_lost_file(env):
    _imported(env)
    moved_back = _crash_state(env, "Album 2", 2)
    moved_back[0].unlink()
    repaired = _beet(env, "importcheck", "--repair")
    assert repaired.returncode == 2
    assert "1 with no file" in repaired.stdout
    # Untouched: the other stray file is still in the inbox.
    assert moved_back[1].exists()


def test_importcheck_reports_missing_files_above_since_item(env):
    _imported(env)
    db = sqlite3.connect(env["lib"])
    item_id, raw = db.execute("SELECT id, path FROM items WHERE album='Album 5' "
                              "ORDER BY id DESC").fetchone()
    db.close()
    (env["music"] / os.fsdecode(raw)).unlink()
    assert _beet(env, "importcheck").returncode == 0          # not looked for
    found = _beet(env, "importcheck", "--repair", "--since-item", str(item_id - 1))
    assert found.returncode == 2
    assert f"missing file: item {item_id}" in found.stdout


def test_importcheck_fetches_art_for_new_albums_without_it(env):
    _imported(env)
    db = sqlite3.connect(env["lib"])
    # The last album added: its items are the only ones above --since-item.
    album_id, first = db.execute("SELECT album_id, min(id) FROM items GROUP BY album_id "
                                 "ORDER BY min(id) DESC").fetchone()
    (raw,) = db.execute("SELECT path FROM items WHERE id=?", (first,)).fetchone()
    db.close()
    # As if killed before fetchart: no art; a cover sits in the album's folder.
    (env["music"] / os.fsdecode(raw)).parent.joinpath("cover.png").write_bytes(_PNG_1PX)
    out = _beet(env, "-v", "importcheck", "--repair", "--since-item", str(first - 1))
    assert out.returncode == 0, out.stdout + out.stderr
    assert "no cover art: 1 album(s)" in out.stdout and "art fetched for 1" in out.stdout
    db = sqlite3.connect(env["lib"])
    (artpath,) = db.execute("SELECT artpath FROM albums WHERE id=?", (album_id,)).fetchone()
    db.close()
    assert artpath
    assert mediafile.MediaFile(str(env["music"] / os.fsdecode(raw))).art, out.stderr[-3000:]


_PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)


def test_a_signal_inside_the_first_handler_is_the_same_request():
    # Found on debian:12: systemd's SIGTERM and timeout's forwarded one arrive
    # so close that the second handler runs inside the first. Here it re-enters
    # from the first handler's log call.
    sys.path.insert(0, str(PLUGS))
    try:
        import importguard
    finally:
        sys.path.remove(str(PLUGS))

    class ReenteringLog:
        calls = 0

        def warning(self, *args):
            ReenteringLog.calls += 1
            if ReenteringLog.calls == 1:
                importguard.request_stop()

    saved = importguard._state["log"]
    importguard._state.update(stopped_at=None, exit_hooked=True, log=ReenteringLog())
    try:
        importguard.request_stop()
    except SystemExit:
        pytest.fail("a signal inside the first handler aborted the import")
    finally:
        importguard._state.update(stopped_at=None, log=saved)
    assert ReenteringLog.calls == 1


def test_importcheck_ignores_items_kept_outside_the_library_on_purpose(env):
    # Review finding: the first run after deploy scans a library of a million
    # items. One stored outside the library (an in-place import, a legacy
    # path) is not half-imported: never moved, never blocking.
    _imported(env)
    elsewhere = env["tmp"] / "elsewhere"
    elsewhere.mkdir()
    db = sqlite3.connect(env["lib"])
    item_id, raw = db.execute("SELECT id, path FROM items WHERE album='Album 1'").fetchone()
    src = env["music"] / os.fsdecode(raw)
    dst = elsewhere / src.name
    os.replace(src, dst)
    db.execute("UPDATE items SET path=? WHERE id=?", (os.fsencode(str(dst)), item_id))
    gone = db.execute("SELECT id FROM items WHERE album='Album 2'").fetchone()[0]
    db.execute("UPDATE items SET path=? WHERE id=?",
               (os.fsencode(str(elsewhere / "never-existed.mp3")), gone))
    db.commit()
    db.close()
    out = _beet(env, "importcheck", "--repair")
    assert out.returncode == 0 and "importcheck: ok" in out.stdout, out.stdout
    assert dst.exists()


def test_importcheck_records_a_file_moved_but_not_recorded(env):
    # A kill between a move and its store (beets', or an earlier --repair's):
    # the file is at its library path, the row still names the inbox.
    _imported(env)
    db = sqlite3.connect(env["lib"])
    rows = db.execute("SELECT id, path FROM items WHERE album='Album 4' ORDER BY track"
                      ).fetchall()
    item_id, raw = rows[0]
    library_file = env["music"] / os.fsdecode(raw)
    stale = env["inbox"] / "Album 4" / library_file.name
    db.execute("UPDATE items SET path=? WHERE id=?", (os.fsencode(str(stale)), item_id))
    db.commit()
    db.close()
    found = _beet(env, "importcheck")
    assert found.returncode == 2 and "1 already moved but not recorded" in found.stdout
    assert "with no file" not in found.stdout
    repaired = _beet(env, "importcheck", "--repair")
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert set(_state(env).values()) == {"imported"}
    assert library_file.exists()


def test_importcheck_without_an_inbox_does_not_look_for_unmoved_albums(env):
    _imported(env)
    _crash_state(env, "Album 3", 1)
    cfg = env["tmp"] / "beetsdir" / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").split("importguard:\n")[0],
                   encoding="utf-8")
    out = _beet(env, "importcheck")
    assert out.returncode == 0 and "no inbox given" in out.stdout
    flagged = _beet(env, "importcheck", "--inbox", str(env["inbox"]))
    assert flagged.returncode == 2 and "unmoved: Guard Artist - Album 3" in flagged.stdout


def test_only_quiet_imports_take_over_the_signals(env):
    # Review finding: at an interactive prompt a drain would wait on the
    # keyboard. Interactive imports keep beets' own Ctrl-C.
    script = (
        "import signal\n"
        "from beets import config, plugins\n"
        "plugins.load_plugins()\n"
        "guard = next(p for p in plugins.find_plugins() if p.name == 'importguard')\n"
        "config['import']['quiet'] = False\n"
        "guard._begin()\n"
        "print(signal.getsignal(signal.SIGINT) is signal.default_int_handler)\n"
        "config['import']['quiet'] = True\n"
        "guard._begin()\n"
        "import beetsplug.importguard as g\n"
        "print(signal.getsignal(signal.SIGINT) is g.request_stop)\n")
    out = subprocess.run([sys.executable, "-c", script], env=env["env"],
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["True", "True"], out.stderr


def test_art_backfill_picks_newest_artless_albums_not_tried_lately(env):
    import importlib.util

    _imported(env)
    spec = importlib.util.spec_from_file_location("beetsplug.importguard_t",
                                                  PLUGS / "importguard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    from beets.library import Library

    lib = Library(str(env["lib"]), str(env["music"]))
    ids = sorted((a.id for a in lib.albums()), reverse=True)
    assert len(ids) >= 3
    tried = lib.get_album(ids[0])
    tried["art_tried"] = 1_000_000          # long ago: due again
    tried.store()
    recent = lib.get_album(ids[1])
    recent["art_tried"] = 2_000_000_000     # "now": not due yet
    recent.store()
    cover = env["tmp"] / "cover.jpg"
    cover.write_bytes(b"x")
    has_art = lib.get_album(ids[2])
    has_art.artpath = os.fsencode(str(cover))
    has_art.store()
    picked = guard.art_backfill_ids(lib, 10, 7, now=2_000_000_000 + 3600)
    assert picked[0] == ids[0]              # newest first
    assert ids[1] not in picked and ids[2] not in picked
    assert guard.art_backfill_ids(lib, 1, 7, now=2_000_000_000 + 3600) == [ids[0]]
    assert ids[0] not in guard.art_backfill_ids(lib, 10, 7, exclude=[ids[0]],
                                                now=2_000_000_000 + 3600)
    # Its cover file deleted: due again, after the albums with none recorded.
    cover.unlink()
    picked = guard.art_backfill_ids(lib, 10, 7, now=2_000_000_000 + 3600)
    assert picked[-1] == ids[2] and ids[1] not in picked


def test_art_backfill_finds_gone_cover_files_in_a_moving_window(env, tmp_path):
    import importlib.util

    _imported(env)
    spec = importlib.util.spec_from_file_location("beetsplug.importguard_t2",
                                                  PLUGS / "importguard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    from beets.library import Library

    lib = Library(str(env["lib"]), str(env["music"]))
    ids = sorted((a.id for a in lib.albums()), reverse=True)
    assert len(ids) >= 3
    kept = tmp_path / "kept.jpg"
    kept.write_bytes(b"x")
    for album_id in ids:
        album = lib.get_album(album_id)
        album.artpath = os.fsencode(str(kept))
        album.store()
    gone = lib.get_album(ids[-1])           # the oldest: only a later window reaches it
    gone.artpath = os.fsencode(str(tmp_path / "gone.jpg"))
    gone.store()
    cursor = tmp_path / "cursor"
    # A window of 1 album per run: the newest first, then the next one down.
    assert guard.art_backfill_ids(lib, 5, 7, scan=1, cursor_path=str(cursor)) == []
    assert cursor.read_text() == str(ids[0])
    runs = [guard.art_backfill_ids(lib, 5, 7, scan=1, cursor_path=str(cursor))
            for _ in range(len(ids) - 1)]
    assert runs[-1] == [ids[-1]] and not any(runs[:-1])
    # Past the bottom: the next window starts at the top again.
    guard.art_backfill_ids(lib, 5, 7, scan=1, cursor_path=str(cursor))
    assert guard.art_backfill_ids(lib, 5, 7, scan=len(ids) + 1,
                                  cursor_path=str(cursor)) == [ids[-1]]
    assert cursor.read_text() == ""


def test_importcheck_art_backfill_fetches_and_stamps(env):
    _imported(env)
    db = sqlite3.connect(env["lib"])
    rows = db.execute("SELECT a.id, min(i.path) FROM albums a JOIN items i "
                      "ON i.album_id = a.id GROUP BY a.id ORDER BY a.id").fetchall()
    db.close()
    # One album has a cover beside its files (found by fetchart's filesystem
    # source); the rest have none anywhere.
    with_cover = rows[0]
    (env["music"] / os.fsdecode(with_cover[1])).parent.joinpath("cover.png") \
        .write_bytes(_PNG_1PX)
    out = _beet(env, "importcheck", "--repair", "--art-backfill", "50")
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"art backfill: {len(rows)} album(s)" in out.stdout
    assert "art fetched for 1;" in out.stdout
    db = sqlite3.connect(env["lib"])
    stamped = {i for (i,) in db.execute(
        "SELECT entity_id FROM album_attributes WHERE key='art_tried'")}
    db.close()
    assert stamped == {r[0] for r in rows[1:]}
    # Tried just now: the next backfill leaves them alone.
    again = _beet(env, "importcheck", "--repair", "--art-backfill", "50")
    assert "art backfill: 0 album(s)" in again.stdout
