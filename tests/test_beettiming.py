"""beettiming (tools/beets-plugs/beettiming.py) against a real `beet import`.

The plugin works by wrapping beets internals, so only a real import can show
that every hook fires and that nothing it wraps stops working. The fake metadata
source here makes real HTTP calls to a local server (the first one gets a 429,
as Discogs gives under load). A fake import stage and an `import_task_files`
listener that rewrites tags, as scrub does, cover the other span kinds.

Skipped where beets isn't installed. Both the repo .venv and the system py -3.14 have it.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import wave
from pathlib import Path

import pytest

beets = pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")
mediafile = pytest.importorskip("mediafile")

REPO = Path(__file__).resolve().parent.parent
PLUGS = REPO / "tools" / "beets-plugs"

FAKESRC = '''
import os, time
import requests
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin


class FakeSrc(MetadataSourcePlugin):
    def __init__(self):
        super().__init__()
        self.import_stages = [self.slow_stage]
        self.register_listener("import_task_files", self.rewrite_tags)

    def _get(self):
        base = os.environ["FAKESRC_URL"]
        for _ in range(3):
            r = requests.get(base + "/search?token=SECRET", timeout=5)
            if r.status_code != 429:
                return r
            time.sleep(0.2)

    def candidates(self, items, artist, album, va_likely):
        self._get()
        # As beets' SearchApiMetadataSourcePlugin does: candidates() calls
        # album_for_id() per result, so the spans nest.
        self.album_for_id("nested-1")
        tracks = [TrackInfo(title=i.title, track_id=f"t{n}", index=n, length=i.length)
                  for n, i in enumerate(items, 1)]
        yield AlbumInfo(tracks=tracks, album=album, album_id="fake-1",
                        artist=artist, artist_id="fake-artist",
                        data_source=self.data_source)

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        time.sleep(0.05)
        return None

    def track_for_id(self, track_id):
        return None

    def slow_stage(self, session, task):
        time.sleep(0.1)

    def rewrite_tags(self, session, task):
        for item in task.imported_items():
            item.try_write()
'''

CONFIG = """directory: {directory}
library: {library}
pluginpath: [{plugs}, {fakedir}]
plugins: fakesrc beettiming
beettiming:
  path: {timing}
fakesrc:
  data_source_mismatch_penalty: 0.0
match:
  strong_rec_thresh: 0.5
import:
  move: yes
  write: yes
  quiet: yes
  quiet_fallback: skip
  resume: no
  incremental: no
"""


def _write_track(path, n):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(path))
    f.albumartist = f.artist = "Timing Artist"
    f.album = "Timing Album"
    f.title = f"Song {n}"
    f.track = n
    f.save()


class _Server:
    """Answers 429 to the first request, 200 after."""

    def __init__(self):
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                self.send_response(429 if outer.hits == 1 else 200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _posix(p):
    return str(p).replace("\\", "/")


@pytest.fixture
def imported(tmp_path):
    fakedir = tmp_path / "fakeplugs"
    fakedir.mkdir()
    (fakedir / "fakesrc.py").write_text(FAKESRC, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    timing = tmp_path / "timing.jsonl"
    (beetsdir / "config.yaml").write_text(CONFIG.format(
        directory=_posix(tmp_path / "processed"), library=_posix(tmp_path / "lib.db"),
        plugs=_posix(PLUGS), fakedir=_posix(fakedir), timing=_posix(timing),
    ), encoding="utf-8")
    album = tmp_path / "stage" / "album"
    album.mkdir(parents=True)
    for n in (1, 2):
        _write_track(album / f"{n:02d}.wav", n)

    server = _Server()
    try:
        env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
               "FAKESRC_URL": server.url}
        result = subprocess.run(
            [sys.executable, "-m", "beets", "import", "-q", str(album)],
            env=env, capture_output=True, text=True, timeout=180,
        )
    finally:
        server.close()
    records = []
    if timing.exists():
        records = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    return result, records, timing, tmp_path


def _one(records, **match):
    found = [r for r in records if all(r.get(k) == v for k, v in match.items())]
    assert found, f"no record matching {match}"
    return found


def test_the_import_itself_still_works(imported):
    result, _records, _timing, tmp_path = imported
    assert result.returncode == 0, result.stderr
    moved = list((tmp_path / "processed").rglob("*.wav"))
    assert len(moved) == 2, result.stderr
    assert not list((tmp_path / "stage" / "album").glob("*.wav"))


def test_every_span_kind_is_recorded(imported):
    result, records, _timing, _tmp = imported
    assert result.returncode == 0, result.stderr
    meta = _one(records, kind="meta")[0]
    assert "fakesrc" in meta["plugins"] and meta["beets"]
    _one(records, kind="session", name="import")
    for step in ("lookup", "choose", "duplicate_check", "library_add", "files", "finalize"):
        _one(records, kind="task", name=step)
    lookup = _one(records, kind="task", name="lookup")[0]
    assert lookup["best_source"] and lookup["n_candidates"] == 1
    assert _one(records, kind="task", name="choose")[0]["action"] == "APPLY"
    _one(records, kind="stage", plugin="fakesrc", name="slow_stage")
    _one(records, kind="listener", plugin="fakesrc", name="import_task_files")
    assert _one(records, kind="stage", name="slow_stage")[0]["ms"] >= 100


def test_source_spans_carry_the_album_across_the_executor_thread(imported):
    _result, records, _timing, _tmp = imported
    lookup = _one(records, kind="task", name="lookup")[0]
    source = _one(records, kind="source", plugin="fakesrc", name="candidates")[0]
    # beets runs sources on a ThreadPoolExecutor; the span must still name the album.
    assert source["thread"] != lookup["thread"]
    assert source["task"] == lookup["task"] and source["album"].endswith("album")
    # The source's generator is drained inside the span, so its HTTP (a 429, a
    # 0.2s sleep, then a 200) is inside the source's time, not after it.
    assert source["ms"] >= 200
    assert source["self_ms"] >= 200 - 50


def test_http_records_each_call_without_the_query_string(imported):
    _result, records, _timing, _tmp = imported
    calls = _one(records, kind="http", name="127.0.0.1")
    assert [c["status"] for c in calls] == [429, 200]
    for c in calls:
        assert c["parent"] == "candidates"
        assert c["path"] == "/search"
        assert "SECRET" not in json.dumps(c)
        assert c["attempts"] == 1 and 0 < c["wire_ms"] <= c["ms"] + 0.01


def test_file_writes_are_attributed_to_their_caller(imported):
    _result, records, _timing, _tmp = imported
    writes = _one(records, kind="item", name="write")
    parents = sorted(w["parent"] for w in writes)
    # Two tracks: written once by the importer, then again by the listener,
    # which is exactly scrub's double write.
    assert parents == ["fakesrc:import_task_files"] * 2 + ["files"] * 2
    files = _one(records, kind="task", name="files")[0]
    assert files["self_ms"] <= files["ms"]
    _one(records, kind="item", name="move", parent="files")


def test_report_runs_on_the_output(imported):
    _result, _records, timing, _tmp = imported
    out = subprocess.run(
        [sys.executable, str(PLUGS / "beettiming_report.py"), str(timing)],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    for heading in ("1. Pipeline stages", "2. Metadata sources", "3. HTTP by host",
                    "4. Plugin listeners", "5. Slowest"):
        assert heading in out.stdout, out.stdout
    assert "429:1" in out.stdout and "fakesrc" in out.stdout
    # beets' end-of-directory sentinel task is not counted as a second album.
    assert ", 1 albums," in out.stdout, out.stdout
    assert "Slowest 1 albums" in out.stdout, out.stdout


def test_plain_commands_do_not_create_the_file(tmp_path):
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    timing = tmp_path / "timing.jsonl"
    (beetsdir / "config.yaml").write_text(
        f"library: {_posix(tmp_path / 'lib.db')}\n"
        f"pluginpath: [{_posix(PLUGS)}]\nplugins: beettiming\n"
        f"beettiming:\n  path: {_posix(timing)}\n",
        encoding="utf-8",
    )
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-m", "beets", "ls"], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert not timing.exists()


def test_nested_source_calls_are_recorded_under_their_caller(imported):
    _result, records, _timing, _tmp = imported
    nested = _one(records, kind="source", plugin="fakesrc", name="album_for_id")[0]
    assert nested["parent"] == "candidates"
    outer = _one(records, kind="source", plugin="fakesrc", name="candidates")[0]
    assert outer["self_ms"] <= outer["ms"] - nested["ms"] + 0.01


def _report_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "beettiming_report", PLUGS / "beettiming_report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_report_counts_only_outermost_source_time():
    # candidates (1000ms) contains albums_for_ids (900ms), which contains two
    # album_for_id calls (400ms each). The album waited 1000ms on "mb", not 2700.
    spans = [
        {"kind": "source", "plugin": "mb", "name": "candidates", "ms": 1000.0,
         "task": 1, "parent": "lookup"},
        {"kind": "source", "plugin": "mb", "name": "albums_for_ids", "ms": 900.0,
         "task": 1, "parent": "candidates"},
        {"kind": "source", "plugin": "mb", "name": "album_for_id", "ms": 400.0,
         "task": 1, "parent": "albums_for_ids"},
        {"kind": "source", "plugin": "mb", "name": "album_for_id", "ms": 400.0,
         "task": 1, "parent": "albums_for_ids"},
        {"kind": "source", "plugin": "discogs", "name": "candidates", "ms": 1500.0,
         "task": 1},
    ]
    rows, per_lookup = _report_module().source_times(spans)
    assert per_lookup == {1: {"mb": 1000.0, "discogs": 1500.0}}
    assert rows["mb.album_for_id (inside albums_for_ids)"] == [400.0, 400.0]
    assert rows["mb.candidates"] == [1000.0]


def test_unwritable_output_disables_itself_once_and_the_import_still_works(tmp_path):
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    blocked = tmp_path / "blocked"
    blocked.mkdir()  # a directory where the .jsonl file should be
    (beetsdir / "config.yaml").write_text(
        f"directory: {_posix(tmp_path / 'processed')}\n"
        f"library: {_posix(tmp_path / 'lib.db')}\n"
        f"pluginpath: [{_posix(PLUGS)}]\nplugins: beettiming\n"
        f"beettiming:\n  path: {_posix(blocked)}\n"
        "import: {move: yes, quiet: yes, resume: no, incremental: no}\n",
        encoding="utf-8",
    )
    album = tmp_path / "stage" / "album"
    album.mkdir(parents=True)
    for n in (1, 2):
        _write_track(album / f"{n:02d}.wav", n)
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    result = subprocess.run(
        [sys.executable, "-m", "beets", "import", "-q", "-A", str(album)],
        env=env, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert len(list((tmp_path / "processed").rglob("*.wav"))) == 2
    assert result.stderr.count("beettiming: disabled") == 1, result.stderr
