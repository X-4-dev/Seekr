"""discogsfallback (tools/beets-plugs/discogsfallback.py) in a real `beet import`.

Two stand-in sources: `fakemb` (data source "FakeMB") and `fakediscogs` (a class
named Discogs, so its data source is "Discogs", as the real plugin's is).
FakeMB matches "Strong Album" exactly and offers only a wrong release for
"Weak Album"; Discogs matches both exactly. Every candidates() call and every
albuminfo_received event is appended to a log the test reads back.

Skipped where beets isn't installed. Both the repo .venv and the system py -3.14 have it.
"""
import json
import os
import sqlite3
import subprocess
import sys
import wave
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")
mediafile = pytest.importorskip("mediafile")

REPO = Path(__file__).resolve().parent.parent
PLUGS = REPO / "tools" / "beets-plugs"

COMMON = '''
import json, os
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin


def log(**rec):
    with open(os.environ["FALLBACK_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\\n")


def album(source, items, album_name, titles):
    tracks = [TrackInfo(title=t, track_id=f"{source}-{album_name}-{n}", index=n,
                        length=i.length)
              for n, (i, t) in enumerate(zip(items, titles), 1)]
    return AlbumInfo(tracks=tracks, album=album_name, album_id=f"{source}-{album_name}",
                     artist="Fallback Artist", artist_id=f"{source}-artist",
                     data_source=source)
'''

FAKEMB = COMMON + '''

class FakeMB(MetadataSourcePlugin):
    def candidates(self, items, artist, album_name, va_likely):
        log(source="FakeMB", album=album_name)
        if album_name == "Strong Album":
            yield album("FakeMB", items, album_name, [i.title for i in items])
        else:
            yield album("FakeMB", items, "Something Else Entirely",
                        ["Wrong Title %d" % n for n in range(len(items))])

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
'''

FAKEDISCOGS = COMMON + '''

class Discogs(MetadataSourcePlugin):
    def __init__(self):
        super().__init__()
        self.register_listener("albuminfo_received", self.received)

    def received(self, info):
        log(event="albuminfo_received", source=info.data_source, album=info.album)

    def candidates(self, items, artist, album_name, va_likely):
        log(source="Discogs", album=album_name, va_likely=va_likely,
            n_items=len(items))
        yield album("Discogs", items, album_name, [i.title for i in items])

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
'''

CONFIG = """directory: {directory}
library: {library}
pluginpath: [{plugs}, {fakedir}]
plugins: {plugins}
fakemb:
  data_source_mismatch_penalty: 0.0
fakediscogs:
  data_source_mismatch_penalty: 0.0
{extra}
import:
  move: yes
  write: yes
  quiet: yes
  quiet_fallback: skip
  resume: no
  incremental: no
"""


def _write_track(path, album, n):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(path))
    f.albumartist = f.artist = "Fallback Artist"
    f.album = album
    f.title = f"Song {n}"
    f.track = n
    f.save()


def _import(tmp_path, plugins, extra="", files=None):
    fakedir = tmp_path / "fakeplugs"
    fakedir.mkdir()
    (fakedir / "fakemb.py").write_text(FAKEMB, encoding="utf-8")
    (fakedir / "fakediscogs.py").write_text(FAKEDISCOGS, encoding="utf-8")
    for name, text in (files or {}).items():
        (fakedir / name).write_text(text, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    lib = tmp_path / "lib.db"
    (beetsdir / "config.yaml").write_text(CONFIG.format(
        directory=(tmp_path / "processed").as_posix(), library=lib.as_posix(),
        plugs=PLUGS.as_posix(), fakedir=fakedir.as_posix(), plugins=plugins,
        extra=extra,
    ), encoding="utf-8")
    stage = tmp_path / "stage"
    for name in ("Strong Album", "Weak Album"):
        folder = stage / name
        folder.mkdir(parents=True)
        for n in (1, 2, 3):
            _write_track(folder / f"{n:02d}.wav", name, n)
    log = tmp_path / "calls.jsonl"
    result = subprocess.run(
        [sys.executable, "-m", "beets", "-v", "import", "-q", str(stage)],
        env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
             "FALLBACK_LOG": str(log)},
        capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr
    calls = ([json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
             if log.exists() else [])
    with sqlite3.connect(lib) as db:
        # data_source is a flexible attribute, not a column.
        applied = dict(db.execute(
            "SELECT a.album, f.value FROM albums a JOIN album_attributes f "
            "ON f.entity_id = a.id AND f.key = 'data_source'"))
    return result, calls, applied


def _searched(calls, source):
    return sorted(c["album"] for c in calls if c.get("source") == source and "event" not in c)


def test_without_the_plugin_discogs_is_searched_for_every_album(tmp_path):
    # The premise: beets asks Discogs about every album.
    _result, calls, applied = _import(tmp_path, "fakemb fakediscogs")
    assert _searched(calls, "Discogs") == ["Strong Album", "Weak Album"]
    assert applied["Strong Album"] in ("FakeMB", "Discogs")


def test_discogs_is_searched_only_when_the_others_have_no_strong_match(tmp_path):
    result, calls, applied = _import(tmp_path, "fakemb fakediscogs discogsfallback")
    assert _searched(calls, "FakeMB") == ["Strong Album", "Weak Album"]
    assert _searched(calls, "Discogs") == ["Weak Album"]
    # The strong album keeps its FakeMB match; the weak one is won by Discogs'
    # candidate, scored and ranked against FakeMB's wrong one.
    assert applied == {"Strong Album": "FakeMB", "Weak Album": "Discogs"}
    # Deferred candidates still reach albuminfo_received listeners.
    events = [c for c in calls if c.get("event") == "albuminfo_received"]
    assert {"source": "Discogs", "album": "Weak Album"} in [
        {"source": e["source"], "album": e["album"]} for e in events]
    # Discogs got the same search terms beets would have given it.
    discogs = next(c for c in calls if c.get("source") == "Discogs" and "event" not in c)
    assert discogs["va_likely"] is False and discogs["n_items"] == 3
    assert "Discogs searched for 1 of 2 albums" in result.stderr


def test_skip_at_medium_is_honoured_and_a_bad_value_falls_back_to_strong(tmp_path):
    result, calls, _applied = _import(
        tmp_path, "fakemb fakediscogs discogsfallback",
        extra="discogsfallback:\n  skip_at: sometimes\n")
    assert "skip_at must be one of" in result.stderr
    assert _searched(calls, "Discogs") == ["Weak Album"]


def test_the_plugin_does_nothing_without_a_discogs_source(tmp_path):
    result, calls, applied = _import(tmp_path, "fakemb discogsfallback")
    assert "the discogs plugin is not loaded" in result.stderr
    assert _searched(calls, "FakeMB") == ["Strong Album", "Weak Album"]
    assert applied == {"Strong Album": "FakeMB"}


@pytest.mark.parametrize("plugins", [
    "fakemb fakediscogs beettiming discogsfallback",
    "fakemb fakediscogs discogsfallback beettiming",
])
def test_works_beside_beettiming_in_either_order(tmp_path, plugins):
    # Both wrap the Discogs source's candidates() once every plugin has loaded.
    timing = tmp_path / "timing.jsonl"
    _result, calls, applied = _import(
        tmp_path, plugins, extra=f"beettiming:\n  path: {timing.as_posix()}\n")
    assert _searched(calls, "Discogs") == ["Weak Album"]
    assert applied == {"Strong Album": "FakeMB", "Weak Album": "Discogs"}
    spans = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    discogs = [s for s in spans if s.get("kind") == "source"
               and s.get("plugin") == "fakediscogs" and s.get("name") == "candidates"]
    # The deferred search is timed and labelled with its album.
    assert any(s.get("album", "").endswith("Weak Album") and s.get("n") == 1
               for s in discogs), discogs


BREAKMATCH = '''
from beets.autotag import match
from beets.plugins import BeetsPlugin

# A beets whose private _add_candidate has changed shape.
_orig = match._add_candidate


def _add_candidate(source, candidates, info, extra=None):
    return _orig(source, candidates, info)


match._add_candidate = _add_candidate


class BreakMatch(BeetsPlugin):
    pass
'''


def test_a_beets_with_different_internals_leaves_discogs_alone(tmp_path):
    # Review finding: pass 2 scores with beets' private helpers. If they change,
    # the plugin must not install (Discogs asked for every album, as plain
    # beets does), not fail album by album inside a log-only handler.
    result, calls, applied = _import(
        tmp_path, "breakmatch fakemb fakediscogs discogsfallback",
        files={"breakmatch.py": BREAKMATCH})
    assert "this beets differs from the one the plugin was written for" in result.stderr
    assert _searched(calls, "Discogs") == ["Strong Album", "Weak Album"]
    assert applied["Weak Album"] == "Discogs"
