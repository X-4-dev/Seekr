"""fastsources (tools/beets-plugs/fastsources.py), each part against beets' own
source plugins:

- MusicBrainz is paced by `musicbrainz.ratelimit` alone, not also by the
  hardcoded 4/s adapter under it;
- candidates are fetched in parallel, in order;
- Deezer goes through one kept-alive, paced session that rides out its
  quota error, and fetches a track list alongside its album;
- a whole MBID is no Deezer or Discogs id.

Each case runs in its own interpreter: the plugin patches beets' classes, and
beets' MusicBrainz session is a process-wide singleton, so either would leak
between cases. Requests go to local stand-ins for the mirror and for Deezer.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")

REPO = Path(__file__).resolve().parent.parent
PLUGS = REPO / "tools" / "beets-plugs"
REQUESTS = 12

# Loads the configured plugins as `beet` does, then sends REQUESTS requests
# through beets' own MusicBrainz API helper, one after another.
SCRIPT = f"""
import json, time
from beets import plugins
plugins.load_plugins()
from beetsplug._utils.musicbrainz import MusicBrainzAPI
api = MusicBrainzAPI()
gaps = sorted(a.rate_limit for a in api.session.adapters.values()
              if hasattr(a, "rate_limit"))
t0 = time.perf_counter()
for _ in range({REQUESTS}):
    api.get_json(api.api_root + "/release/x")
print(json.dumps({{"secs": time.perf_counter() - t0, "gaps": gaps}}))
"""


@pytest.fixture(scope="module")
def mirror():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"127.0.0.1:{httpd.server_address[1]}", hits
    finally:
        httpd.shutdown()


def _run(tmp_path, host, plugins, ratelimit):
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    (beetsdir / "config.yaml").write_text(
        f"library: {(tmp_path / 'lib.db').as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}]\n"
        f"plugins: {plugins}\n"
        f"musicbrainz:\n  host: {host}\n  https: no\n"
        f"  ratelimit: {ratelimit}\n  ratelimit_interval: 1\n",
        encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_without_the_plugin_beets_caps_musicbrainz_at_four_a_second(tmp_path, mirror):
    # The premise: ratelimit 100 is configured, yet 12 requests take ~2.75s.
    host, _hits = mirror
    out = _run(tmp_path, host, "musicbrainz", 100)
    assert out["gaps"] == [0.25, 0.25]
    assert out["secs"] >= (REQUESTS - 1) * 0.25 * 0.9


def test_the_plugin_leaves_ratelimit_as_the_only_limit(tmp_path, mirror):
    host, hits = mirror
    before = len(hits)
    out = _run(tmp_path, host, "musicbrainz fastsources", 100)
    assert out["gaps"] == [0, 0]
    assert len(hits) - before == REQUESTS
    assert out["secs"] < 1.0, out


def test_the_configured_ratelimit_still_paces(tmp_path, mirror):
    # ratelimit 4 a second, the hidden gap gone: still ~4 a second.
    host, _hits = mirror
    out = _run(tmp_path, host, "musicbrainz fastsources", 4)
    assert out["gaps"] == [0, 0]
    assert out["secs"] >= 2.0, out


# --- Deezer and parallel fetches ---------------------------------------------------

DELAY = 0.2

# Loads the configured plugins, points beets' Deezer plugin at the stand-in, runs
# one lookup's worth of Deezer work (a search, then each album and its track
# list) and the other checks, and prints what it saw.
DEEZER_SCRIPT = r"""
import json, sys, time
from beets import plugins
plugins.load_plugins()
from beets.metadata_plugins import find_metadata_source_plugins
from beetsplug.deezer import DeezerPlugin
import beetsplug.deezer as deezer_mod

base = sys.argv[1]
DeezerPlugin.search_url = base + "/search/"
DeezerPlugin.album_url = base + "/album/"
try:
    import beetsplug.fastsources as fs
    fs.DEEZER_QUOTA_WAIT = 0.05
    if isinstance(deezer_mod.requests, fs.DeezerRequests):
        deezer_mod.requests.limit.window = float(sys.argv[2])
except ImportError:
    pass

deezer = next(p for p in find_metadata_source_plugins() if p.data_source == "Deezer")
t0 = time.perf_counter()
albums = list(deezer.candidates([], "Artist", "Album", False))
secs = time.perf_counter() - t0
mbid = "3f1e3c2a-1111-2222-3333-444455556666"
out = {
    "secs": secs,
    "albums": [[a.album_id, len(a.tracks)] for a in albums],
    "mbid_album": repr(deezer.album_for_id(mbid)),
    "mbid_deezer_id": deezer._extract_id(mbid),
    "plain_deezer_id": deezer._extract_id("https://www.deezer.com/album/302127"),
}
try:
    from beetsplug.discogs import DiscogsPlugin
    out["mbid_discogs_id"] = DiscogsPlugin._extract_id(
        DiscogsPlugin, "12345678-1234-1234-1234-123456789012")
    out["plain_discogs_id"] = DiscogsPlugin._extract_id(DiscogsPlugin, "[r4321]")
    out["discogs_parallel"] = getattr(DiscogsPlugin.albums_for_ids, "_fastsources", False)
except ImportError:
    pass

# MusicBrainz: the real class's albums_for_ids over a slow stand-in album_for_id,
# the first id slowest, so out-of-order completion would show.
from beetsplug.musicbrainz import MusicBrainzPlugin
mb = next(p for p in find_metadata_source_plugins() if p.data_source == "MusicBrainz")
def slow(self, album_id):
    time.sleep({"a": 0.3, "b": 0.1, "c": 0.2}[album_id])
    return album_id
MusicBrainzPlugin.album_for_id = slow
t0 = time.perf_counter()
out["mb_order"] = list(mb.albums_for_ids(iter(["a", "b", "c"])))
out["mb_secs"] = time.perf_counter() - t0
print(json.dumps(out))
"""


def _album(n):
    return {"id": n, "title": f"Album {n}", "release_date": "2020-01-02",
            "contributors": [{"id": 1, "name": "Artist"}],
            "artist": {"id": 1, "name": "Artist"}, "record_type": "album",
            "label": "Label", "link": f"https://www.deezer.com/album/{n}"}


def _track(n, pos):
    return {"id": n * 10 + pos, "title": f"Song {pos}", "duration": 200,
            "link": "https://www.deezer.com/track/1", "track_position": pos,
            "disk_number": 1, "artist": {"id": 1, "name": "Artist"}}


class _Deezer:
    """Deezer's API, slowly: every request takes DELAY. Album 102's track list
    has a second page. With `quota`, the first album/101 answers Deezer's
    over-quota error (HTTP 200, error code 4)."""

    def __init__(self, quota=False):
        self.log = []
        self.arrived = {}
        self.quota = quota
        self.lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                path = self.path.split("?")[0]
                with outer.lock:
                    outer.log.append((self.client_address, self.path))
                    outer.arrived.setdefault(self.path, time.monotonic())
                    first_101 = sum(p == "/album/101" for _, p in outer.log) == 1
                time.sleep(DELAY)
                base = f"http://127.0.0.1:{outer.port}"
                if path.startswith("/search/album"):
                    body = {"data": [{"id": 101}, {"id": 102}]}
                elif path == "/album/101" and outer.quota and first_101:
                    body = {"error": {"type": "Exception",
                                      "message": "Quota limit exceeded", "code": 4}}
                elif path.endswith("/tracks") and "index=" in self.path:
                    body = {"data": [_track(102, 2)]}
                elif path.endswith("/tracks"):
                    n = int(path.split("/")[2])
                    body = {"data": [_track(n, 1)]}
                    if n == 102:
                        body["next"] = f"{base}/album/102/tracks?index=1"
                else:
                    body = _album(int(path.split("/")[2]))
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _deezer_run(tmp_path, plugins, extra="", quota=False, window=5.0):
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    (beetsdir / "config.yaml").write_text(
        f"library: {(tmp_path / 'lib.db').as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}]\n"
        f"plugins: {plugins}\n"
        "deezer:\n  search_limit: 2\n"
        # A token, so the discogs plugin never starts its OAuth flow online.
        "discogs:\n  user_token: test-not-a-token\n" + extra,
        encoding="utf-8")
    server = _Deezer(quota=quota)
    try:
        result = subprocess.run(
            [sys.executable, "-c", DEEZER_SCRIPT, server.url, str(window)],
            env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"},
            capture_output=True, text=True, timeout=120)
    finally:
        server.close()
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    return out, server.log, server.arrived


def _clients(log):
    return {client for client, _ in log}


def test_without_the_plugin_deezer_is_serial_unpooled_and_takes_mbids(tmp_path):
    # The premise, on beets' own Deezer plugin: 6 requests one after another,
    # each on a new connection; an MBID read as Deezer album 3.
    out, log, arrived = _deezer_run(tmp_path, "musicbrainz deezer")
    assert out["albums"] == [["101", 1], ["102", 2]]
    assert out["secs"] >= 6 * DELAY * 0.9
    assert len(_clients(log)) == len(log)
    assert out["mbid_deezer_id"] == "3"
    assert any(p == "/album/3" for _, p in log)
    assert out["mb_order"] == ["a", "b", "c"] and out["mb_secs"] >= 0.55


def test_deezer_is_parallel_kept_alive_and_in_order(tmp_path):
    out, log, arrived = _deezer_run(tmp_path, "musicbrainz deezer discogs fastsources")
    # The search, then both albums with their track lists at once, then 102's
    # second page: 3 rounds, not 6.
    assert out["albums"] == [["101", 1], ["102", 2]]
    assert out["secs"] < 4.5 * DELAY, out
    assert len(log) == 6
    # Pooled connections: fewer than one per request.
    assert len(_clients(log)) < len(log)
    # The MBID guard: no Deezer request for an MBID; real ids still parse.
    assert out["mbid_album"] == "None" and out["mbid_deezer_id"] is None
    assert not any(p.startswith("/album/3") for _, p in log)
    assert out["plain_deezer_id"] == "302127"
    assert out["mbid_discogs_id"] is None and out["plain_discogs_id"] == "4321"
    assert out["discogs_parallel"] is True
    # Each track list was asked for while its album was still being fetched.
    for n in (101, 102):
        assert arrived[f"/album/{n}/tracks"] - arrived[f"/album/{n}"] < DELAY / 2
    # MusicBrainz candidates in parallel, still in input order.
    assert out["mb_order"] == ["a", "b", "c"] and out["mb_secs"] < 0.5, out


def test_deezer_quota_error_is_waited_out_not_dropped(tmp_path):
    out, log, arrived = _deezer_run(tmp_path, "musicbrainz deezer fastsources", quota=True)
    assert out["albums"] == [["101", 1], ["102", 2]]
    assert sum(p == "/album/101" for _, p in log) == 2


def test_without_the_plugin_a_deezer_quota_error_loses_the_candidate(tmp_path):
    out, _log, _arrived = _deezer_run(tmp_path, "musicbrainz deezer", quota=True)
    assert out["albums"] == [["102", 2]]


def test_deezer_is_paced_to_its_window(tmp_path):
    # 3 requests per 1s window: 6 requests need a second window.
    out, log, arrived = _deezer_run(tmp_path, "musicbrainz deezer fastsources",
                           extra="fastsources:\n  deezer_per_5s: 3\n", window=1.0)
    assert len(log) == 6
    assert out["secs"] >= 1.0, out


def test_parts_can_be_switched_off(tmp_path):
    out, _log, _arrived = _deezer_run(
        tmp_path, "musicbrainz deezer fastsources",
        extra="fastsources:\n  parallel_fetches: 1\n  deezer_session: no\n"
              "  mbid_guard: no\n")
    assert out["secs"] >= 6 * DELAY * 0.9
    assert out["mbid_deezer_id"] == "3"
    assert out["mb_secs"] >= 0.55


# --- a real import -------------------------------------------------------------------

# Points beets' Deezer plugin at the stand-in, from inside `beet`.
POINTDEEZER = """
import os
from beets.plugins import BeetsPlugin
from beetsplug.deezer import DeezerPlugin

DeezerPlugin.search_url = os.environ["DEEZER_BASE"] + "/search/"
DeezerPlugin.album_url = os.environ["DEEZER_BASE"] + "/album/"


class PointDeezer(BeetsPlugin):
    pass
"""


def test_a_real_import_with_beettiming_matches_and_labels_the_parallel_fetches(tmp_path):
    import sqlite3
    import wave

    mediafile = pytest.importorskip("mediafile")
    fakedir = tmp_path / "fakeplugs"
    fakedir.mkdir()
    (fakedir / "pointdeezer.py").write_text(POINTDEEZER, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    timing = tmp_path / "timing.jsonl"
    lib = tmp_path / "lib.db"
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'processed').as_posix()}\n"
        f"library: {lib.as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}, {fakedir.as_posix()}]\n"
        "plugins: pointdeezer deezer beettiming discogsfallback fastsources\n"
        f"beettiming:\n  path: {timing.as_posix()}\n"
        "deezer:\n  search_limit: 2\n  data_source_mismatch_penalty: 0.0\n"
        "match:\n  strong_rec_thresh: 0.5\n"
        "import:\n  move: yes\n  write: yes\n  quiet: yes\n  quiet_fallback: skip\n"
        "  resume: no\n  incremental: no\n",
        encoding="utf-8")
    album = tmp_path / "stage" / "Album 101"
    album.mkdir(parents=True)
    track = album / "01.wav"
    with wave.open(str(track), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(track))
    f.albumartist = f.artist = "Artist"
    f.album = "Album 101"
    f.title = "Song 1"
    f.track = 1
    f.save()
    server = _Deezer()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "beets", "import", "-q", str(album.parent)],
            env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
                 "DEEZER_BASE": server.url},
            capture_output=True, text=True, timeout=180)
    finally:
        server.close()
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(lib) as db:
        assert db.execute("SELECT album FROM albums").fetchall() == [("Album 101",)]
    spans = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    fetched = [s for s in spans if s.get("kind") == "source"
               and s.get("plugin") == "deezer" and s.get("name") == "album_for_id"]
    assert len(fetched) == 2
    # Fetched on fastsources' pool threads, yet nested under albums_for_ids and
    # labelled with the album, so the report counts the lookup once.
    assert {s.get("parent") for s in fetched} == {"albums_for_ids"}
    assert all(s.get("album", "").endswith("Album 101") for s in fetched)

