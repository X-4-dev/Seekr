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
from time import sleep  # a pre-patch copy, as discogs_client.utils has
import requests
from beets.util.artresizer import ArtResizer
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
        sleep(0.05)
        return None

    def track_for_id(self, track_id):
        return None

    def slow_stage(self, session, task):
        time.sleep(0.1)
        # As fetchart downloads art: streamed, a 32-byte header first, the rest after.
        resp = requests.get(os.environ["FAKESRC_URL"] + "/image", stream=True, timeout=5)
        data = resp.iter_content(chunk_size=1024)
        header = b""
        for chunk in data:
            header += chunk
            if len(header) >= 32:
                break
        rest = b"".join(data)
        resp.close()
        assert len(header) + len(rest) == 5000
        try:
            ArtResizer.shared.get_size(os.environ["FAKESRC_PNG"].encode())
        except RuntimeError:
            pass  # no Pillow or ImageMagick: beets raises; the span is still recorded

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
    """/search: 429 to the first request, 200 after, with rate-limit headers.
    /image: a 5000-byte body."""

    def __init__(self):
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/image"):
                    body = b"x" * 5000
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                outer.hits += 1
                self.send_response(429 if outer.hits == 1 else 200)
                self.send_header("X-Discogs-Ratelimit-Remaining", "7")
                if outer.hits == 1:
                    self.send_header("Retry-After", "1")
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


# A valid 1x1 PNG, so ArtResizer.get_size has something to measure.
_PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)


def _posix(p):
    return str(p).replace("\\", "/")


@pytest.fixture(scope="module")
def imported(tmp_path_factory):
    # One real import (~2s, a `beet` subprocess) for the whole module: every
    # test below only reads what it recorded, so a fresh import per test
    # bought nothing but ~20s.
    tmp_path = tmp_path_factory.mktemp("imported")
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

    png = tmp_path / "cover.png"
    png.write_bytes(_PNG_1PX)
    server = _Server()
    try:
        env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
               "FAKESRC_URL": server.url, "FAKESRC_PNG": str(png)}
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
    # ...but the 0.2s backoff sleep is a child span now, not the source's own time.
    assert source["self_ms"] < source["ms"] - 150


def test_http_records_each_call_without_the_query_string(imported):
    _result, records, _timing, _tmp = imported
    calls = _one(records, kind="http", name="127.0.0.1", path="/search")
    assert [c["status"] for c in calls] == [429, 200]
    assert calls[0]["rl"] == {"x-discogs-ratelimit-remaining": "7", "retry-after": "1"}
    assert calls[1]["rl"] == {"x-discogs-ratelimit-remaining": "7"}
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


def test_database_transactions_are_recorded_under_their_caller(imported):
    _result, records, _timing, _tmp = imported
    txs = _one(records, kind="db", name="transaction")
    parents = {t.get("parent") for t in txs}
    # The album added to the library, and each file move storing its new path.
    assert {"library_add", "move"} <= parents, parents
    add = _one(records, kind="db", parent="library_add")[0]
    assert add["mutated"] and add["n_stmt"] > 0 and add["album"].endswith("album")
    for t in txs:
        assert t["wait_ms"] >= 0 and t["commit_ms"] >= 0
        assert t["stmt_ms"] + t["wait_ms"] + t["commit_ms"] <= t["ms"] + 0.05
    # Its time counts as the caller's child, not the caller's own.
    library_add = _one(records, kind="task", name="library_add")[0]
    assert library_add["self_ms"] <= library_add["ms"] - add["ms"] + 0.05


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
    assert "deliberate sleeps" in out.stdout and "beetsplug.fakesrc._get" in out.stdout
    assert "streamed bodies" in out.stdout
    assert ("x-discogs-ratelimit-remaining min 7, at 0 on 0; Retry-After on 1"
            in out.stdout), out.stdout
    assert "image get_size [" in out.stdout
    assert "database transactions by caller" in out.stdout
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


def test_sleeps_are_spans_including_pre_patch_module_copies(imported):
    _result, records, _timing, _tmp = imported
    backoff = _one(records, kind="sleep", name="beetsplug.fakesrc._get")[0]
    assert backoff["parent"] == "candidates" and backoff["requested_ms"] == 200.0
    assert backoff["ms"] >= 190
    # album_for_id sleeps through `from time import sleep`, taken at plugin import,
    # before beettiming installed: the path discogs_client's backoff takes.
    copied = _one(records, kind="sleep", name="beetsplug.fakesrc.album_for_id")[0]
    assert copied["parent"] == "album_for_id"


def test_streamed_body_is_timed_after_the_call_returns(imported):
    _result, records, _timing, _tmp = imported
    call = _one(records, kind="http", path="/image")[0]
    assert call["status"] == 200 and call["parent"] == "slow_stage"
    body = _one(records, kind="http_body", name="127.0.0.1")
    # One record for the whole body, across fetchart's break-then-resume.
    assert len(body) == 1 and body[0]["bytes"] == 5000
    assert body[0]["parent"] == "slow_stage" and body[0]["album"].endswith("album")


def test_image_work_is_recorded(imported):
    _result, records, _timing, _tmp = imported
    image = _one(records, kind="image", name="get_size")[0]
    assert image["parent"] == "slow_stage" and image["backend"]
    # With no backend installed (system py -3.14 has no Pillow) beets raises;
    # the span records that rather than going missing.
    if image["backend"] == "WEBPROXY":
        assert image["err"] == "RuntimeError"
    else:
        assert "err" not in image


# ------------------------------------------------ http_timeout (docs/handoff-beets-hang.md)

# A TLS server that accepts the TCP connection and then never answers the
# ClientHello: the state api.discogs.com left a production import in for 2h13m.
# Runs in a subprocess so the requests patch never leaks into this process.
STALLED_HANDSHAKE = r'''
import json, socket, sys, threading, time
sys.path.insert(0, sys.argv[1])
import discogs_client
import beettiming

held = []
listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen(8)
def accept():
    while True:
        conn, _ = listener.accept()
        held.append(conn)  # never read, never written, never closed
threading.Thread(target=accept, daemon=True).start()

def lookup(out):
    client = discogs_client.Client("beettiming-test/1")
    client._base_url = "https://127.0.0.1:%d" % listener.getsockname()[1]
    t0 = time.monotonic()
    try:
        client.release(5332317).title
        out["result"] = "returned"
    except BaseException as exc:
        out["exc"] = exc
    out["secs"] = time.monotonic() - t0

report = {}
# Unpatched: the lookup is still stuck in the handshake after 3s.
before = {}
t = threading.Thread(target=lookup, args=(before,), daemon=True)
t.start()
t.join(3)
report["unpatched_stuck"] = t.is_alive()

# Read 30s: if the handshake ends in ~1s, the CONNECT part is what bounds it.
beettiming._state["http_timeout"] = (1.0, 30.0)
beettiming._install_http()
after = {}
t = threading.Thread(target=lookup, args=(after,), daemon=True)
t.start()
t.join(15)
report["patched_stuck"] = t.is_alive()
exc = after.get("exc")
report["exc"] = type(exc).__name__ if exc is not None else after.get("result")
report["secs"] = after.get("secs")
# What beets' discogs plugin catches and turns into "no match" for the album.
from beetsplug.discogs import CONNECTION_ERRORS
report["beets_catches"] = isinstance(exc, CONNECTION_ERRORS)
import requests
report["is_timeout"] = isinstance(exc, requests.exceptions.Timeout)
print(json.dumps(report))
'''


def test_a_stalled_tls_handshake_times_out_instead_of_hanging(tmp_path):
    pytest.importorskip("discogs_client")
    script = tmp_path / "stall.py"
    script.write_text(STALLED_HANDSHAKE, encoding="utf-8")
    out = subprocess.run([sys.executable, str(script), str(PLUGS)],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    report = json.loads(out.stdout.strip().splitlines()[-1])
    assert report["unpatched_stuck"], report  # the test reproduces the hang
    assert not report["patched_stuck"], report
    # urllib3 2.x reports a handshake timeout as a ReadTimeout, but the elapsed
    # time shows the connect value (1s, not 30s) is the one that applied.
    assert report["is_timeout"], report
    assert report["secs"] < 10, report
    assert report["beets_catches"], report


def _beettiming():
    sys.path.insert(0, str(PLUGS))
    try:
        import beettiming
    finally:
        sys.path.remove(str(PLUGS))
    return beettiming


@pytest.mark.parametrize("given, expected", [
    (None, (10, 30)),
    ((None, None), (10, 30)),         # truthy, and exactly what discogs_client sends
    ((5, None), (5, 30)),
    ((None, 60), (10, 60)),
    ((3, 4), (3, 4)),
    (7, 7),
])
def test_missing_timeout_parts_are_filled_and_explicit_ones_kept(given, expected):
    assert _beettiming()._with_default_timeout(given, (10, 30)) == expected


def test_timeout_default_off_leaves_timeout_alone():
    assert _beettiming()._with_default_timeout((None, None), None) == (None, None)


@pytest.mark.parametrize("value, expected", [
    ([10, 30], (10.0, 30.0)),
    (20, (20.0, 20.0)),
    (None, None),
    (False, None),
])
def test_http_timeout_setting_parses(value, expected):
    assert _beettiming()._parse_http_timeout(value) == expected


@pytest.mark.parametrize("value", [[1, 2, 3], "ten", [0, 30], -1, True])
def test_bad_http_timeout_setting_is_rejected(value):
    with pytest.raises((ValueError, TypeError)):
        _beettiming()._parse_http_timeout(value)


def test_plugin_reads_http_timeout_and_a_typo_keeps_the_guard_on(tmp_path):
    script = tmp_path / "cfg.py"
    script.write_text(
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import beets, beettiming\n"
        "out = []\n"
        "for v in ([5, 45], None, 'oops'):\n"
        "    beets.config['beettiming']['http_timeout'] = v\n"
        "    beettiming.BeetTimingPlugin()\n"
        "    out.append(beettiming._state['http_timeout'])\n"
        "print(json.dumps(out))\n",
        encoding="utf-8",
    )
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    out = subprocess.run([sys.executable, str(script), str(PLUGS)], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [[5, 45], None, [10, 30]]


class _Task:
    def __init__(self, path):
        self.paths = [path]


def test_concurrent_lookups_label_each_source_span_with_its_own_album(monkeypatch):
    # Two albums in the lookup stage at once (concurrent lookups), each fanning
    # out to a source on its own executor, as beets' _yield_from_plugins does.
    # One global "album being looked up" would give both spans the same album.
    from concurrent.futures import ThreadPoolExecutor

    bt = _beettiming()
    records = []
    monkeypatch.setattr(bt, "_emit", records.append)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", ThreadPoolExecutor.submit)
    bt._install_executor()
    both_in_lookup = threading.Barrier(2)
    both_in_source = threading.Barrier(2)

    def source(name):
        with bt._span("source", "candidates", plugin=name):
            both_in_source.wait(timeout=5)

    def lookup(path, name):
        with bt._span("task", "lookup", task=_Task(path)):
            both_in_lookup.wait(timeout=5)
            with ThreadPoolExecutor() as pool:
                pool.submit(source, name).result()

    threads = [threading.Thread(target=lookup, args=(f"/in/{n}", n)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    sources = {r["plugin"]: r for r in records if r["kind"] == "source"}
    lookups = {r["album"]: r for r in records if r["kind"] == "task"}
    assert set(sources) == {"a", "b"}
    for name in ("a", "b"):
        assert sources[name]["album"] == f"/in/{name}"
        assert sources[name]["task"] == lookups[f"/in/{name}"]["task"]
        assert sources[name]["thread"] != lookups[f"/in/{name}"]["thread"]


def test_work_submitted_outside_any_album_carries_none(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    bt = _beettiming()
    records = []
    monkeypatch.setattr(bt, "_emit", records.append)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", ThreadPoolExecutor.submit)
    bt._install_executor()

    def work():
        with bt._span("http", "example.org"):
            return 7

    with ThreadPoolExecutor() as pool:
        assert pool.submit(work).result() == 7
    assert "task" not in records[0]


def test_report_stage_busy_is_the_union_of_overlapping_spans():
    busy_ms = _report_module().busy_ms
    # Serial spans: the sum, as before.
    assert busy_ms([{"t": 0.0, "ms": 1000.0}, {"t": 2.0, "ms": 500.0}]) == 1500.0
    # Four lookups in flight over the same 10s: 10s busy, not 40s.
    assert busy_ms([{"t": 0.0, "ms": 10000.0} for _ in range(4)]) == 10000.0
    # Partial overlap, one nested inside another, then a gap.
    assert busy_ms([{"t": 0.0, "ms": 2000.0}, {"t": 1.0, "ms": 2000.0},
                    {"t": 1.5, "ms": 100.0}, {"t": 5.0, "ms": 1000.0}]) == 4000.0
    assert busy_ms([]) == 0.0


def test_work_fanned_out_inside_a_source_call_counts_as_nested(monkeypatch):
    # fastsources fetches a source's candidates on pool threads, inside its
    # albums_for_ids span. Those album_for_id spans must read as nested (the
    # report counts only outermost source time per album), not as new calls.
    from concurrent.futures import ThreadPoolExecutor

    bt = _beettiming()
    records = []
    monkeypatch.setattr(bt, "_emit", records.append)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", ThreadPoolExecutor.submit)
    bt._install_executor()

    def fetch(n):
        with bt._span("source", "album_for_id", plugin="mb"):
            return n

    with bt._span("task", "lookup", task=_Task("/in/x")):
        with bt._span("source", "albums_for_ids", plugin="mb"):
            with ThreadPoolExecutor(2) as pool:
                assert list(pool.map(fetch, [1, 2])) == [1, 2]

    fetched = [r for r in records if r["name"] == "album_for_id"]
    assert len(fetched) == 2
    assert {r["parent"] for r in fetched} == {"albums_for_ids"}
    assert {r["album"] for r in fetched} == {"/in/x"}
    rows, per_lookup = _report_module().source_times(records)
    outer = [r for r in records if r["name"] == "albums_for_ids"][0]
    assert list(per_lookup.values()) == [{"mb": outer["ms"]}]


def test_report_shows_fastart_fetch_and_wait():
    # Two fetches overlapping on fastart's pool, one wait by the files stage.
    spans = [
        {"kind": "session", "name": "import", "t": 0.0, "ms": 10000.0},
        {"kind": "task", "name": "lookup", "t": 0.0, "ms": 100.0, "task": 1},
        {"kind": "art", "name": "fetch", "t": 0.0, "ms": 4000.0, "task": 1,
         "match": "release"},
        {"kind": "art", "name": "fetch", "t": 1.0, "ms": 4000.0, "task": 2,
         "source": None},
        {"kind": "art", "name": "wait", "t": 4.0, "ms": 500.0, "task": 1},
    ]
    text = _report_module().run_report("r", None, spans, 5)
    fetch = next(line for line in text.splitlines() if "art fetch" in line)
    wait = next(line for line in text.splitlines() if "art wait" in line)
    assert "50.0%" in fetch  # busy 0-5s of 10s: the union, not the 8s sum
    assert "5.0%" in wait
    assert "release 1" in text and "(no art) 1" in text
