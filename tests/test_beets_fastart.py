"""fastart (tools/beets-plugs/fastart.py): album art fetched alongside the import
rather than in front of it, and only art that fits the album.

- matching: iTunes and Last.fm answers are taken only when they name this album;
  fetchart's blind first-result fallback never comes back;
- iTunes lanes: discogspacer's lanes, but a 429 benches one lane and resends;
- the overlap: fetches run on a pool, are waited for in order, and a failure
  costs only that album its art;
- embedded art is used first, without asking anyone;
- a real `beet import` with fetchart, embedart, beettiming and stand-in iTunes.

Skipped where beets isn't installed. Run under the repo .venv.
"""
import http.server
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("beets", reason="needs an interpreter that has beets")
pytest.importorskip("beetsplug.fetchart")

REPO = Path(__file__).resolve().parent.parent
PLUGS = REPO / "tools" / "beets-plugs"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"beetsplug.{name}", PLUGS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"beetsplug.{name}"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fa():
    module = _load("fastart")
    for key in module._stats:
        module._stats[key] = 0
    return module


@pytest.fixture
def dp():
    return _load("discogspacer")


# --- matching ---------------------------------------------------------------------

@pytest.mark.parametrize("want,got", [
    ("Simon & Garfunkel", "Simon and Garfunkel"),
    ("The Beatles", "Beatles"),
    ("Abbey Road", "Abbey Road (Remastered)"),
    ("Rumours", "Rumours (Super Deluxe Edition)"),
    ("Kids", "Kids - EP"),
    ("Kids EP", "Kids - EP"),
    ("Blue Monday", "Blue Monday - Single"),
    ("AC/DC", "AC DC"),
    ("Beyoncé", "Beyonce"),
    ("ＡＢＣ", "ABC"),
    ("Hello, Goodbye!", "hello goodbye"),
])
def test_names_that_are_the_same_album_match(fa, want, got):
    assert fa.name_distance(want, got) <= 0.15


@pytest.mark.parametrize("want,got", [
    ("Abbey Road", "Let It Be"),
    ("Greatest Hits", "Greatest Hits Volume 2"),
    ("Thriller", "Bad"),
    ("Madonna", "Madness"),
    ("", "Anything"),
])
def test_names_of_other_albums_do_not(fa, want, got):
    assert fa.name_distance(want, got) > 0.15


def test_track_count_must_be_close(fa):
    assert fa.tracks_fit(10, 11)
    assert fa.tracks_fit(10, 12)
    assert not fa.tracks_fit(10, 1)
    assert fa.tracks_fit(None, 3)
    assert fa.tracks_fit(10, None)


def _result(artist, album, url, tracks=10):
    return {"artistName": artist, "collectionName": album,
            "artworkUrl100": url, "trackCount": tracks}


def test_itunes_takes_the_fitting_result_not_the_first(fa):
    results = [_result("Artist", "Other Album", "wrong"),
               _result("Artist", "The Album (Deluxe Edition)", "right"),
               _result("Someone Else", "The Album", "namesake")]
    assert fa.rank_itunes(results, "Artist", "The Album", 10, 0.15) == ["right"]


def test_itunes_with_nothing_fitting_yields_nothing(fa):
    results = [_result("Artist", "Other Album", "wrong"),
               _result("Artist", "The Album", "single", tracks=1)]
    assert fa.rank_itunes(results, "Artist", "The Album", 12, 0.15) == []


def test_a_bigger_edition_of_the_same_title_fits(fa):
    deluxe = [_result("Oasis", "Definitely Maybe (Deluxe Edition Remastered)", "deluxe", 44)]
    assert fa.rank_itunes(deluxe, "Oasis", "Definitely Maybe", 13, 0.15) == ["deluxe"]
    # ...but not a smaller release that only shares the name.
    single = [_result("Oasis", "Definitely Maybe - Single", "single", 1)]
    assert fa.rank_itunes(single, "Oasis", "Definitely Maybe", 13, 0.15) == []


def test_itunes_exact_spelling_ranks_first(fa):
    results = [_result("Artist", "The Album - EP", "ep"),
               _result("Artist", "The Album", "exact")]
    assert fa.rank_itunes(results, "Artist", "The Album", 10, 0.15)[0] == "exact"


class _Response:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def raise_for_status(self):
        import requests
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


def _source(fa, cls_name, **attrs):
    from beets import config
    from beetsplug import fetchart
    cls = getattr(fetchart, cls_name)
    view = config["fastart-test"]
    view.add({"high_resolution": False, "lastfm_key": "k"})
    from beets import logging
    source = cls(logging.getLogger("beets"), view)
    for k, v in attrs.items():
        setattr(source, k, v)
    return source


def _album(**fields):
    album = SimpleNamespace(albumartist="Artist", album="The Album",
                            mb_albumid="mbid-1", _fastart_n_items=10)
    album.__dict__.update(fields)
    return album


def test_validated_itunes_never_yields_the_blind_fallback(fa):
    body = {"results": [_result("Artist", "Other Album", "http://x/wrong/100x100bb.jpg")]}
    source = _source(fa, "ITunesStore")
    get = fa.validated_itunes_get(source, 0.15, request=lambda url, **kw: _Response(body=body))
    assert list(get(_album(), None, None)) == []
    assert fa._stats["itunes_rejected"] == 1


def test_validated_itunes_yields_the_fitting_cover_at_1200(fa):
    body = {"results": [_result("Artist", "Other", "http://x/a/100x100bb.jpg"),
                        _result("Artist", "The Album", "http://x/b/100x100bb.jpg")]}
    source = _source(fa, "ITunesStore")
    get = fa.validated_itunes_get(source, 0.15, request=lambda url, **kw: _Response(body=body))
    assert [c.url for c in get(_album(), None, None)] == ["http://x/b/1200x1200bb.jpg"]


def test_validated_itunes_survives_a_429(fa):
    source = _source(fa, "ITunesStore")
    get = fa.validated_itunes_get(source, 0.15, request=lambda url, **kw: _Response(429))
    assert list(get(_album(), None, None)) == []


def _lastfm(fa, body):
    source = _source(fa, "LastFM")
    source.request = lambda url, **kw: _Response(body=body)
    return fa.validated_lastfm_get(source, 0.15)


def test_lastfm_answer_for_another_album_is_rejected(fa):
    body = {"album": {"name": "Something Else", "artist": "Artist",
                      "image": [{"size": "mega", "#text": "http://x/i.png"}]}}
    assert list(_lastfm(fa, body)(_album(), None, None)) == []
    # Asked by MBID, then by name: both answers are another album.
    assert fa._stats["lastfm_rejected"] == 2


def test_lastfm_answer_for_this_album_is_taken(fa):
    body = {"album": {"name": "The Album", "artist": "Artist",
                      "image": [{"size": "large", "#text": "http://x/l.png"},
                                {"size": "mega", "#text": "http://x/m.png"}]}}
    assert [c.url for c in _lastfm(fa, body)(_album(), None, None)] == [
        "http://x/m.png", "http://x/l.png"]


def test_art_match_names_how_the_cover_was_found(fa):
    from beetsplug.fetchart import MetadataMatch
    c = lambda source, match=MetadataMatch.EXACT: SimpleNamespace(source_name=source, match=match)
    assert fa.art_match(c("coverart")) == "release"
    assert fa.art_match(c("coverart", MetadataMatch.FALLBACK)) == "release-group"
    assert fa.art_match(c("itunes")) == "itunes-validated"
    assert fa.art_match(c("embedded")) == "embedded"
    assert fa.art_match(c("spotify")) == "spotify-id"
    assert fa.art_match(c("cover_art_url")) == "matched-source"


def test_this_beets_fetchart_has_the_expected_shape(fa):
    from beetsplug import fetchart
    plugin = object.__new__(fetchart.FetchArtPlugin)
    plugin.art_candidates = {}
    fa.fetchart_shape(fetchart, plugin)


# --- iTunes lanes -----------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeSession:
    def __init__(self, replies, proxies=None):
        self.replies = list(replies)
        self.proxies = proxies or {}
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0) if self.replies else _Response()
        if isinstance(reply, Exception):
            raise reply
        return reply


def _pool(fa, dp, sessions, per_minute=20):
    clock = FakeClock()
    pool = fa.build_itunes_lanes("http://rotator:3128", 0, True, per_minute, dp=dp,
                                 clock=clock, sleep=clock.sleep)
    pool.lanes = [dp.Lane(f"lane-{i}", s, dp.Pacer(headroom=0, limit=per_minute, clock=clock))
                  for i, s in enumerate(sessions)]
    return pool, clock


def test_a_429_benches_that_lane_only_and_resends(fa, dp):
    first = FakeSession([_Response(429, headers={"Retry-After": "120"})],
                        proxies={"https": "http://rotator:3128"})
    second = FakeSession([_Response(200)], proxies={"https": "http://rotator:3128"})
    pool, clock = _pool(fa, dp, [first, second])
    response = fa.lane_request(pool, dp=dp)("https://itunes/search", params={"term": "x"})
    assert response.status_code == 200
    assert len(first.calls) == 1 and len(second.calls) == 1
    assert pool.lanes[0].benched_until == clock.now + 120
    assert pool.lanes[1].benched_until == 0
    assert pool.parked_until == 0  # Discogs would have parked every lane
    assert fa._stats["itunes_429"] == 1


def test_proxies_go_with_every_attempt(fa, dp):
    lane = FakeSession([_Response(200)], proxies={"https": "http://rotator:3128"})
    pool, _ = _pool(fa, dp, [lane])
    fa.lane_request(pool, dp=dp)("https://itunes/search", params={})
    assert lane.calls[0]["proxies"] == {"https": "http://rotator:3128"}
    assert lane.calls[0]["headers"]["User-Agent"] == "beets"


def test_a_dead_lane_is_benched_and_the_search_resent(fa, dp):
    import requests
    dead = FakeSession([requests.exceptions.ProxyError("down")], proxies={"https": "p"})
    alive = FakeSession([_Response(200)])
    pool, clock = _pool(fa, dp, [dead, alive])
    assert fa.lane_request(pool, dp=dp)("https://itunes/search").status_code == 200
    assert pool.lanes[0].benched_until == clock.now + dp.BENCH


def test_every_lane_answering_429_gives_the_429_back(fa, dp):
    sessions = [FakeSession([_Response(429)]) for _ in range(3)]
    pool, _ = _pool(fa, dp, sessions)
    assert fa.lane_request(pool, dp=dp)("https://itunes/search").status_code == 429
    assert all(len(s.calls) == 1 for s in sessions)


def test_lanes_are_paced_per_minute(fa, dp):
    lane = FakeSession([_Response(200) for _ in range(5)])
    pool, clock = _pool(fa, dp, [lane], per_minute=2)
    request = fa.lane_request(pool, dp=dp)
    start = clock.now
    for _ in range(5):
        request("https://itunes/search")
    # 2 a minute: the 3rd and 5th waited a window each.
    assert clock.now - start >= 120


# --- the overlap ------------------------------------------------------------------

class FakeAlbum(dict):
    def __init__(self, name):
        super().__init__()
        self.albumartist = "Artist"
        self.album = name

    def items(self):
        return []

    def copy(self):
        twin = FakeAlbum(self.album)
        twin.update(self)
        return twin


class FakeTask:
    def __init__(self, name):
        self.album = FakeAlbum(name)


def _fetchart(art_for_album):
    from beets import logging
    return SimpleNamespace(art_for_album=art_for_album, art_candidates={},
                           _log=logging.getLogger("beets"))


def _candidate(name, path=None):
    from beetsplug.fetchart import MetadataMatch
    return SimpleNamespace(source_name="itunes", match=MetadataMatch.EXACT,
                           path=path, name=name)


def test_fetches_overlap_and_each_task_gets_its_own_art(fa):
    running, peak, lock = [0], [0], threading.Lock()

    def slow(album, paths, local_only=False):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)
        with lock:
            running[0] -= 1
        return _candidate(album.album)

    fetchart = _fetchart(slow)
    overlap = fa.Overlap(fetchart, workers=4, embedded=False, validated=True)
    overlap.install()
    overlap.start()
    tasks = [FakeTask(f"Album {i}") for i in range(4)]
    t0 = time.perf_counter()
    for task in tasks:  # what fetchart's stage does
        fetchart.art_candidates[task] = fetchart.art_for_album(task.album, [b"/x"])
    stage_secs = time.perf_counter() - t0
    for task in tasks:  # what assign_art does, in order
        assert task in fetchart.art_candidates
        assert fetchart.art_candidates.pop(task).name == task.album.album
        assert task.album["art_match"] == "itunes-validated"
    overlap.stop()
    assert stage_secs < 0.1  # the stage didn't wait for any fetch
    assert peak[0] == 4


def test_the_worker_gets_a_copy_of_the_album(fa):
    seen = []
    fetchart = _fetchart(lambda album, paths, local_only=False: seen.append(album))
    overlap = fa.Overlap(fetchart, workers=2, embedded=False, validated=False)
    overlap.install()
    overlap.start()
    task = FakeTask("A")
    fetchart.art_candidates[task] = fetchart.art_for_album(task.album, [b"/x"])
    assert task not in fetchart.art_candidates  # resolved: no art
    overlap.stop()
    assert seen and seen[0] is not task.album


def test_a_failed_fetch_costs_that_album_its_art_only(fa):
    def flaky(album, paths, local_only=False):
        if album.album == "Bad":
            raise RuntimeError("boom")
        return _candidate(album.album)

    fetchart = _fetchart(flaky)
    overlap = fa.Overlap(fetchart, workers=2, embedded=False, validated=True)
    overlap.install()
    overlap.start()
    bad, good = FakeTask("Bad"), FakeTask("Good")
    for task in (bad, good):
        fetchart.art_candidates[task] = fetchart.art_for_album(task.album, [])
    assert bad not in fetchart.art_candidates
    assert fetchart.art_candidates.pop(good).name == "Good"
    overlap.stop()
    assert fa._stats["failed"] == 1


def test_outside_an_import_the_fetch_is_inline(fa):
    fetchart = _fetchart(lambda album, paths, local_only=False: _candidate("inline"))
    overlap = fa.Overlap(fetchart, workers=4, embedded=False, validated=True)
    overlap.install()
    assert fetchart.art_for_album(FakeAlbum("A"), []).name == "inline"


def test_art_nobody_placed_is_deleted_at_the_end(fa, tmp_path):
    leftover = tmp_path / "art.jpg"
    leftover.write_bytes(b"x")
    fetchart = _fetchart(lambda album, paths, local_only=False:
                         _candidate("A", path=str(leftover).encode()))
    overlap = fa.Overlap(fetchart, workers=1, embedded=False, validated=True)
    overlap.install()
    overlap.start()
    task = FakeTask("A")
    fetchart.art_candidates[task] = fetchart.art_for_album(task.album, [])
    overlap.stop()  # the import ended before the task reached its files stage
    assert not leftover.exists()
    assert len(fetchart.art_candidates) == 0


# --- embedded art -----------------------------------------------------------------

def _png(size, colour):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, "PNG")
    return buf.getvalue()


def _wav(path, artist="Artist", album="Album 101", title="Song 1", art=None, track=1):
    mediafile = pytest.importorskip("mediafile")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(str(path))
    f.albumartist = f.artist = artist
    f.album = album
    f.title = title
    f.track = track
    if art is not None:
        f.images = [mediafile.Image(art, type=mediafile.ImageType.front)]
    f.save()


def _plugin(minwidth=0):
    pytest.importorskip("PIL")
    from beets import logging
    return SimpleNamespace(_log=logging.getLogger("beets"),
                           enforce_ratio=False, minwidth=minwidth, maxwidth=0,
                           max_filesize=0, deinterlace=False, cover_format=None,
                           margin_px=None, margin_percent=None)


def test_embedded_cover_is_used(fa, tmp_path):
    track = tmp_path / "a.wav"
    _wav(track, art=_png((500, 500), (0, 200, 0)))
    candidate = fa.embedded_candidate(_plugin(minwidth=400),
                                      [SimpleNamespace(path=str(track).encode())])
    assert candidate is not None and candidate.source_name == "embedded"
    assert Path(os.fsdecode(candidate.path)).read_bytes() == _png((500, 500), (0, 200, 0))


def test_embedded_cover_below_minwidth_is_not(fa, tmp_path):
    track = tmp_path / "a.wav"
    _wav(track, art=_png((100, 100), (0, 200, 0)))
    assert fa.embedded_candidate(_plugin(minwidth=400),
                                 [SimpleNamespace(path=str(track).encode())]) is None


def test_no_embedded_cover_means_none(fa, tmp_path):
    track = tmp_path / "a.wav"
    _wav(track)
    assert fa.embedded_candidate(_plugin(), [SimpleNamespace(path=str(track).encode())]) is None


# --- a real import ----------------------------------------------------------------

# Points fetchart's iTunes source at the stand-in, from inside `beet`.
POINTITUNES = """
import os
from beets.plugins import BeetsPlugin
from beetsplug.fetchart import ITunesStore

ITunesStore.API_URL = os.environ["ITUNES_BASE"] + "/search"


class PointItunes(BeetsPlugin):
    pass
"""


class _Itunes:
    """iTunes search whose FIRST result is the wrong album, plus the images."""

    def __init__(self):
        self.hits = []
        base_holder = {}
        hits = self.hits
        right, wrong = _png((600, 600), (200, 0, 0)), _png((600, 600), (0, 0, 200))

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                base = base_holder["base"]
                if self.path.startswith("/search"):
                    body = json.dumps({"results": [
                        {"artistName": "Artist", "collectionName": "Another Album",
                         "trackCount": 1, "artworkUrl100": base + "/img/wrong/100x100bb.png"},
                        {"artistName": "Artist", "collectionName": "Album 101",
                         "trackCount": 1, "artworkUrl100": base + "/img/right/100x100bb.png"},
                    ]}).encode()
                    ctype = "application/json"
                elif "/right/" in self.path:
                    body, ctype = right, "image/png"
                else:
                    body, ctype = wrong, "image/png"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        base_holder["base"] = self.url
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_a_real_import_places_the_right_cover_and_trusts_embedded_art(tmp_path):
    from PIL import Image

    fakedir = tmp_path / "fakeplugs"
    fakedir.mkdir()
    (fakedir / "pointitunes.py").write_text(POINTITUNES, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    timing = tmp_path / "timing.jsonl"
    lib = tmp_path / "lib.db"
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'music').as_posix()}\n"
        f"library: {lib.as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}, {fakedir.as_posix()}]\n"
        "plugins: pointitunes fetchart embedart beettiming fastart\n"
        f"beettiming:\n  path: {timing.as_posix()}\n"
        "fetchart:\n  sources: [itunes]\n  fetch_for_asis: yes\n  store_source: yes\n"
        "embedart:\n  auto: yes\n  ifempty: yes\n"
        # 0: Album 202's 500px embedded cover is used as it is (see
        # test_a_real_import_swaps_a_small_embedded_cover_for_a_bigger_one).
        "fastart:\n  workers: 4\n  prefer_width: 0\n"
        "import:\n  move: yes\n  write: yes\n  quiet: yes\n  autotag: no\n"
        "  resume: no\n  incremental: no\n",
        encoding="utf-8")
    stage = tmp_path / "stage"
    _wav(stage / "Album 101" / "01.wav", album="Album 101")
    _wav(stage / "Album 202" / "01.wav", album="Album 202",
         art=_png((500, 500), (0, 200, 0)))
    server = _Itunes()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "beets", "import", str(stage)],
            env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
                 "ITUNES_BASE": server.url},
            capture_output=True, text=True, timeout=180)
    finally:
        server.close()
    assert result.returncode == 0, result.stderr

    with sqlite3.connect(lib) as db:
        rows = dict(db.execute("SELECT album, artpath FROM albums").fetchall())
        match = dict(db.execute(
            "SELECT a.album, f.value FROM albums a JOIN album_attributes f "
            "ON f.entity_id = a.id AND f.key = 'art_match'").fetchall())
    assert set(rows) == {"Album 101", "Album 202"}
    assert match == {"Album 101": "itunes-validated", "Album 202": "embedded"}
    # Album 101: the fitting result, not iTunes' first.
    music = tmp_path / "music"  # artpath is relative to `directory`
    art_101 = Image.open(music / os.fsdecode(rows["Album 101"])).convert("RGB")
    assert art_101.getpixel((0, 0)) == (200, 0, 0)
    assert not any("/wrong/" in p for p in server.hits)
    # Album 202: its own embedded cover, and no search for it.
    art_202 = Image.open(music / os.fsdecode(rows["Album 202"])).convert("RGB")
    assert art_202.getpixel((0, 0)) == (0, 200, 0)
    assert sum(p.startswith("/search") for p in server.hits) == 1

    spans = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    fetches = [s for s in spans if s.get("kind") == "art" and s["name"] == "fetch"]
    waits = [s for s in spans if s.get("kind") == "art" and s["name"] == "wait"]
    assert len(fetches) == 1 and fetches[0]["album"].endswith("Album 101")
    assert fetches[0]["thread"].startswith("fastart")
    assert fetches[0]["match"] == "itunes-validated"
    assert len(waits) == 1 and waits[0]["album"].endswith("Album 101")


def test_a_real_batch_finds_the_embedded_art_of_a_library_album(tmp_path):
    # The music server, 2026-10-24: `beet fetchart` / importcheck's backfill read
    # the album's items on a pool thread, where beets 2.14 left their (relative)
    # paths unexpanded, so the embedded cover was never found ("no art found").
    from PIL import Image

    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    lib = tmp_path / "lib.db"
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'music').as_posix()}\n"
        f"library: {lib.as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}]\n"
        "plugins: fetchart embedart fastart\n"
        # No art at import: the album enters the library without a cover file.
        "fetchart:\n  auto: no\n  sources: [filesystem]\n  store_source: yes\n"
        "embedart:\n  auto: yes\n  ifempty: yes\n"
        "fastart:\n  workers: 2\n  prefer_width: 0\n"
        "import:\n  move: yes\n  write: yes\n  quiet: yes\n  autotag: no\n"
        "  resume: no\n  incremental: no\n",
        encoding="utf-8")
    stage = tmp_path / "stage"
    _wav(stage / "Album 303" / "01.wav", album="Album 303",
         art=_png((500, 500), (0, 0, 200)))
    env = {**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1"}
    imported = subprocess.run([sys.executable, "-m", "beets", "import", str(stage)],
                              env=env, capture_output=True, text=True, timeout=180)
    assert imported.returncode == 0, imported.stderr
    with sqlite3.connect(lib) as db:
        assert db.execute("SELECT artpath FROM albums").fetchone()[0] in (None, b"", "")

    fetched = subprocess.run([sys.executable, "-m", "beets", "fetchart"],
                             env=env, capture_output=True, text=True, timeout=180)
    assert fetched.returncode == 0, fetched.stderr
    assert "found album art" in fetched.stdout, fetched.stdout + fetched.stderr
    with sqlite3.connect(lib) as db:
        artpath = db.execute("SELECT artpath FROM albums").fetchone()[0]
        match = db.execute("SELECT value FROM album_attributes "
                           "WHERE key = 'art_match'").fetchone()
    assert match == ("embedded",)
    cover = Image.open(tmp_path / "music" / os.fsdecode(artpath)).convert("RGB")
    assert cover.getpixel((0, 0)) == (0, 0, 200)


def _big_itunes(album, image, delay=0.0):
    """iTunes search answering `album` with `image`, and serving it, each
    answer `delay` seconds late."""
    hits = []
    base_holder = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            time.sleep(delay)
            if self.path.startswith("/search"):
                body = json.dumps({"results": [
                    {"artistName": "Artist", "collectionName": album, "trackCount": 1,
                     "artworkUrl100": base_holder["base"] + "/img/big/100x100bb.png"},
                ]}).encode()
                ctype = "application/json"
            else:
                body, ctype = image, "image/png"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base_holder["base"] = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, base_holder["base"], hits


def _import_small_embedded(tmp_path, itunes_album):
    """A real import of one album carrying a 500px green embedded cover, with
    iTunes answering `itunes_album` with a 1200px blue one. Returns the cover
    file, the track's embedded image and art_match."""
    from PIL import Image

    mediafile = pytest.importorskip("mediafile")
    fakedir = tmp_path / "fakeplugs"
    fakedir.mkdir()
    (fakedir / "pointitunes.py").write_text(POINTITUNES, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    lib = tmp_path / "lib.db"
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'music').as_posix()}\n"
        f"library: {lib.as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}, {fakedir.as_posix()}]\n"
        "plugins: pointitunes fetchart embedart fastart\n"
        "fetchart:\n  sources: [itunes]\n  fetch_for_asis: yes\n  store_source: yes\n"
        "  minwidth: 300\n"
        "embedart:\n  auto: yes\n  ifempty: yes\n"
        "fastart:\n  workers: 2\n  prefer_width: 1000\n"
        "import:\n  move: yes\n  write: yes\n  quiet: yes\n  autotag: no\n"
        "  resume: no\n  incremental: no\n",
        encoding="utf-8")
    stage = tmp_path / "stage"
    _wav(stage / "Album 303" / "01.wav", album="Album 303",
         art=_png((500, 500), (0, 200, 0)))
    server, base, hits = _big_itunes(itunes_album, _png((1200, 1200), (0, 0, 200)))
    try:
        result = subprocess.run(
            [sys.executable, "-m", "beets", "import", str(stage)],
            env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
                 "ITUNES_BASE": base},
            capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stderr
    assert any(p.startswith("/search") for p in hits)  # the small one wasn't final

    with sqlite3.connect(lib) as db:
        (artpath,) = db.execute("SELECT artpath FROM albums").fetchone()
        (match,) = db.execute("SELECT value FROM album_attributes "
                              "WHERE key = 'art_match'").fetchone()
        (track,) = db.execute("SELECT path FROM items").fetchone()
    music = tmp_path / "music"
    cover = Image.open(music / os.fsdecode(artpath)).convert("RGB")
    images = mediafile.MediaFile(str(music / os.fsdecode(track))).images
    assert len(images) == 1
    embedded = Image.open(io.BytesIO(images[0].data)).convert("RGB")
    return cover, embedded, match


def test_a_real_import_swaps_a_small_embedded_cover_for_a_bigger_one(tmp_path):
    cover, embedded, match = _import_small_embedded(tmp_path, "Album 303")
    assert match == "itunes-validated"
    assert cover.size == (1200, 1200) and cover.getpixel((0, 0)) == (0, 0, 200)
    # In the file too, not the small one embedart's ifempty would have kept.
    assert embedded.size == (1200, 1200) and embedded.getpixel((0, 0)) == (0, 0, 200)


def test_a_real_import_keeps_a_small_embedded_cover_when_nothing_bigger(tmp_path):
    # iTunes has only another album's cover: nothing fits.
    cover, embedded, match = _import_small_embedded(tmp_path, "Another Album")
    assert match == "embedded"
    assert cover.size == (500, 500) and cover.getpixel((0, 0)) == (0, 200, 0)
    assert embedded.size == (500, 500) and embedded.getpixel((0, 0)) == (0, 200, 0)


def test_a_resized_cover_leaves_no_download_behind(fa, tmp_path):
    from PIL import Image

    from beetsplug.fetchart import Candidate

    class Patched(Candidate):  # a subclass, so the real class stays untouched
        pass

    temp = tmp_path / "beets"
    temp.mkdir()
    fa.drop_resized_originals(Patched, temp_dir=str(temp))
    plugin = _plugin()
    plugin.maxwidth, plugin.quality = 1200, 0
    for folder, kept in ((temp, False), (tmp_path / "album", True)):
        folder.mkdir(exist_ok=True)
        big = folder / "cover.png"
        Image.new("RGB", (1500, 1500), (9, 9, 9)).save(big)
        candidate = Patched(plugin._log, source_name="x", path=str(big).encode())
        candidate.resize(plugin)
        assert Image.open(os.fsdecode(candidate.path)).size == (1200, 1200)
        # A download in beets' temp dir goes; a file in the album's folder stays.
        assert big.exists() is kept


def test_fetchart_requests_ride_out_a_5xx_on_one_kept_alive_connection(fa):
    from beets import logging

    calls, ports = [], set()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            calls.append(self.path)
            ports.add(self.client_address[1])
            status = 500 if len(calls) == 1 else 200
            self.send_response(status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/release/x"
    try:
        log = logging.getLogger("beets")
        assert fa.logged_get(log, url).status_code == 200  # the 500 was retried
        assert fa.logged_get(log, url, message="again").status_code == 200
    finally:
        server.shutdown()
        server.server_close()
    assert len(calls) == 3
    assert len(ports) == 1  # one connection for all three


def test_a_failing_host_is_skipped_for_a_while_then_tried_again(fa):
    clock = FakeClock()
    breaker = fa.HostBreaker(failures=3, cooldown=300, clock=clock)
    for _ in range(3):
        assert breaker.allow("caa")
        breaker.record("caa", False)
    assert not breaker.allow("caa")
    assert breaker.allow("itunes")  # per host
    clock.now += 301
    assert breaker.allow("caa")  # one trial...
    assert not breaker.allow("caa")  # ...at a time
    breaker.record("caa", False)  # still failing: skipped again
    assert not breaker.allow("caa")
    clock.now += 301
    assert breaker.allow("caa")
    breaker.record("caa", True)  # back
    assert breaker.allow("caa") and breaker.allow("caa")


def test_a_404_is_an_answer_not_a_failure(fa):
    breaker = fa.HostBreaker(failures=1, cooldown=300, clock=FakeClock())
    breaker.record("caa", True)
    assert breaker.allow("caa")


def test_logged_get_skips_a_host_that_keeps_failing(fa, monkeypatch):
    import requests
    from beets import logging

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    monkeypatch.setattr(fa, "_breaker", fa.HostBreaker(failures=2, cooldown=300))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/release/x"
    log = logging.getLogger("beets")
    try:
        for _ in range(2):
            assert fa.logged_get(log, url).status_code == 503
        sent = len(hits)
        with pytest.raises(requests.ConnectionError):
            fa.logged_get(log, url)
        assert len(hits) == sent  # not asked
        assert fa._stats["host_skips"] == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("maxwidth,front", [(1200, "front-1200"), (500, "front-500"),
                                            (0, "front"), (800, "front")])
def test_cover_art_archive_is_asked_for_the_front_cover_directly(fa, maxwidth, front):
    from beetsplug.fetchart import MetadataMatch
    source = _source(fa, "CoverArtArchive")
    plugin = SimpleNamespace(maxwidth=maxwidth)
    album = _album(mb_albumid="r-1", mb_releasegroupid="g-1")
    got = [(c.url, c.match) for c in fa.direct_caa_get(source)(album, plugin, None)]
    assert got == [(f"https://coverartarchive.org/release/r-1/{front}", MetadataMatch.EXACT),
                   (f"https://coverartarchive.org/release-group/g-1/{front}",
                    MetadataMatch.FALLBACK)]


def test_cover_art_archive_by_release_only_when_so_configured(fa):
    source = _source(fa, "CoverArtArchive", match_by=["release"])
    album = _album(mb_albumid="", mb_releasegroupid="g-1")
    assert list(fa.direct_caa_get(source)(album, SimpleNamespace(maxwidth=1200), None)) == []



# --- more places to look ----------------------------------------------------------

def test_storefronts_start_with_the_release_country_then_the_script(fa):
    fr = _album(albumartist="Shy'm", album="Héros", country="FR")
    assert fa.storefronts(fr, ["us", "gb"], 6) == ["fr", "us", "gb"]
    jp = _album(albumartist="サニーデイ・サービス", album="MUGEN", country="XE")
    assert fa.storefronts(jp, ["us", "jp"], 6) == ["jp", "us"]  # XE is no store
    ru = _album(albumartist="Алёна Апина", album="Лимита", country="")
    assert fa.storefronts(ru, ["us", "gb", "de"], 3) == ["ru", "ua", "kz"]


def test_itunes_tries_the_next_store_when_one_has_nothing_fitting(fa):
    asked = []

    def request(url, params):
        asked.append(params["country"])
        hit = params["country"] == "fr"
        return _Response(body={"results": [
            _result("Artist", "The Album" if hit else "Other", "http://x/a/100x100bb.jpg")]})

    source = _source(fa, "ITunesStore")
    get = fa.validated_itunes_get(source, 0.15, request, ["us", "fr", "de"], 6)
    urls = [c.url for c in get(_album(country="XW"), None, None)]
    assert urls == ["http://x/a/1200x1200bb.jpg"]
    assert asked == ["us", "fr"]  # stopped at the first store that had it
    assert fa._stats["itunes_found_elsewhere"] == 1


def test_itunes_stops_on_an_exhausted_429(fa):
    asked = []

    def request(url, params):
        asked.append(params["country"])
        return _Response(429)

    get = fa.validated_itunes_get(_source(fa, "ITunesStore"), 0.15, request, ["us", "fr"], 6)
    assert list(get(_album(), None, None)) == [] and asked == ["us"]


def _deezer_album(artist, title, tracks=10, cover="http://dz/xl.jpg"):
    return {"artist": {"name": artist}, "title": title, "nb_tracks": tracks,
            "cover_xl": cover}


def test_deezer_results_are_checked_like_itunes(fa):
    results = [_deezer_album("Artist", "Other", cover="wrong"),
               _deezer_album("Artist", "The Album (Remastered)", cover="right")]
    assert fa.rank_deezer(results, "Artist", "The Album", 10, 0.15) == ["right"]


def _custom(fa, **kw):
    from beetsplug import fetchart
    return fa.custom_sources(fetchart, 0.15, **kw)


def _instance(fa, cls):
    from beets import config, logging
    view = config["fastart-test-custom"]
    return cls(logging.getLogger("beets"), view)


def test_upc_asks_deezer_then_itunes_by_barcode(fa, monkeypatch):
    calls = []

    def deezer(log, url, params=None):
        calls.append(url)
        return _Response(body={"error": {"code": 800}})

    monkeypatch.setattr(fa, "_deezer_get", deezer)

    def itunes(url, params):
        calls.append((url, params["upc"], params["country"]))
        return _Response(body={"results": [
            {"wrapperType": "track"},
            dict(_result("Artist", "The Album", "http://it/100x100bb.jpg"),
                 wrapperType="collection")]})

    upc = _instance(fa, _custom(fa, itunes_request=itunes)["upc"])
    album = _album(country="GB")
    album.get = lambda key, default=None: "0 720642-442524" if key == "barcode" else default
    urls = [c.url for c in upc.get(album, None, None)]
    assert urls == ["http://it/1200x1200bb.jpg"]
    assert calls[0].endswith("/album/upc:0720642442524")
    assert calls[1] == (fa.ITUNES_LOOKUP, "0720642442524", "gb")


def test_upc_takes_deezer_when_it_knows_the_barcode(fa, monkeypatch):
    monkeypatch.setattr(fa, "_deezer_get", lambda log, url, params=None: _Response(
        body=_deezer_album("Artist", "The Album (Remastered)", cover="http://dz/1000.jpg")))
    upc = _instance(fa, _custom(fa, itunes_request=lambda url, params: _Response(
        body={"results": []}))["upc"])
    album = _album()
    album.get = lambda key, default=None: "5099749534728" if key == "barcode" else default
    assert [c.url for c in upc.get(album, None, None)][0] == "http://dz/1000.jpg"


def test_no_barcode_no_lookup(fa, monkeypatch):
    monkeypatch.setattr(fa, "_deezer_get", lambda *a, **k: pytest.fail("asked"))
    upc = _instance(fa, _custom(fa)["upc"])
    album = _album()
    album.get = lambda key, default=None: default
    album.items = lambda: SimpleNamespace(get=lambda: SimpleNamespace(barcode=""))
    assert list(upc.get(album, None, None)) == []


def test_discogs_takes_the_primary_image_of_the_linked_release(fa, monkeypatch):
    import discogs_client

    class FakeRelease:
        def __init__(self, client, data):
            assert client == "client" and data == {"id": 478237}
            self.images = [{"type": "secondary", "uri": "http://d/back.jpg"},
                           {"type": "primary", "uri": "http://d/front.jpg"}]

    monkeypatch.setattr(discogs_client, "Release", FakeRelease)
    source = _instance(fa, _custom(fa, discogs=lambda: "client")["discogs"])
    album = _album()
    album.get = lambda key, default=None: "478237" if key == "discogs_album_id" else default
    assert [c.url for c in source.get(album, None, None)] == ["http://d/front.jpg"]


def test_discogs_is_unavailable_without_the_discogs_plugin(fa):
    from beets import config
    cls = _custom(fa)["discogs"]
    assert not cls.available(None, config)
    assert not _custom(fa)["discogssearch"].available(None, config)


# --- Discogs images of any shape (2026-10-24) ------------------------------------

def _image(tmp_path, size, colour=(200, 0, 0), name="img.jpg", border=None):
    from PIL import Image
    im = Image.new("RGB", size, colour)
    if border:
        for x in range(size[0]):
            for y in (0, size[1] - 1):
                im.putpixel((x, y), border)
        for y in range(size[1]):
            for x in (0, size[0] - 1):
                im.putpixel((x, y), border)
    path = tmp_path / name
    im.save(path)
    return path


def test_a_wide_image_is_padded_to_square_on_its_border_colour(fa, tmp_path):
    from PIL import Image
    # PNG: a JPEG would blur the 1px border into the red.
    path = _image(tmp_path, (600, 450), border=(10, 20, 30), name="wide.png")
    assert fa.square_image(str(path).encode(), min_edge=300, floor=150) == ((600, 600), True, False)
    im = Image.open(path).convert("RGB")
    assert im.size == (600, 600)
    pad = im.getpixel((300, 5))  # above the original, in the padding
    assert all(abs(a - b) <= 12 for a, b in zip(pad, (10, 20, 30)))
    assert im.getpixel((300, 300))[0] > 150  # the original, centred


def test_a_small_image_is_upscaled_to_the_minimum_then_padded(fa, tmp_path):
    from PIL import Image
    # The square is the long side once padded: that is what must reach 300.
    path = _image(tmp_path, (200, 250), name="small.png")
    assert fa.square_image(str(path).encode(), min_edge=300, floor=150) == ((300, 300), True, True)
    assert Image.open(path).size == (300, 300)
    square = _image(tmp_path, (240, 240), name="sq.jpg")
    assert fa.square_image(str(square).encode(), min_edge=300, floor=150) == ((300, 300), False, True)
    # Phuture's 563x270 label photo: padding alone makes 563x563, no resampling.
    wide = _image(tmp_path, (563, 270), name="wide.jpg")
    assert fa.square_image(str(wide).encode(), min_edge=300, floor=150) == ((563, 563), True, False)


def test_an_image_under_the_floor_or_unreadable_is_refused(fa, tmp_path):
    tiny = _image(tmp_path, (140, 140))
    assert fa.square_image(str(tiny).encode(), min_edge=300, floor=150) is None
    junk = tmp_path / "junk.jpg"
    junk.write_bytes(b"not an image")
    assert fa.square_image(str(junk).encode(), min_edge=300, floor=150) is None


def _plugin_checks(**over):
    # The fetchart settings the music server runs with (minwidth 300, 5%).
    checks = dict(minwidth=300, enforce_ratio=True, margin_px=0, margin_percent=0.05,
                  maxwidth=1200, max_filesize=0, deinterlace=False, cover_format=None)
    checks.update(over)
    return SimpleNamespace(**checks)


def test_a_discogs_candidate_passes_fetchart_s_checks_after_shaping(fa, tmp_path):
    from beets import logging
    from beetsplug import fetchart
    plugin = _plugin_checks()
    wide = _image(tmp_path, (600, 450))
    plain = fetchart.Candidate(logging.getLogger("beets"), "itunes", path=str(wide).encode())
    assert plain.validate(plugin) == fetchart.ImageAction.BAD  # other sources: unchanged

    cls = fa.shaped_candidate_class(fetchart, floor=150)
    shaped = cls(logging.getLogger("beets"), "discogs", path=str(wide).encode())
    assert shaped.validate(plugin) == fetchart.ImageAction.EXACT
    assert shaped.size == (600, 600) and shaped._fastart_padded and not shaped._fastart_upscaled
    # A second validate (fetchart's resize loop) does not shape it again.
    assert shaped.validate(plugin) == fetchart.ImageAction.EXACT

    tiny = cls(logging.getLogger("beets"), "discogs",
               path=str(_image(tmp_path, (120, 90), name="t.jpg")).encode())
    assert tiny.validate(plugin) == fetchart.ImageAction.BAD


def test_both_discogs_sources_yield_shaped_candidates(fa, monkeypatch):
    import discogs_client

    class FakeRelease:
        def __init__(self, client, data):
            self.images = [{"type": "primary", "uri": "http://d/front.jpg"}]

    monkeypatch.setattr(discogs_client, "Release", FakeRelease)
    source = _instance(fa, _custom(fa, discogs=lambda: "client")["discogs"])
    album = _album()
    album.get = lambda key, default=None: "478237" if key == "discogs_album_id" else default
    (candidate,) = source.get(album, None, None)
    assert getattr(candidate, "_fastart_shapes", False)


class _DiscogsResult:
    def __init__(self, rid, title):
        self.id = rid
        self.data = {"title": title}


class _DiscogsClient:
    def __init__(self, results):
        self.results = results
        self.searches = []

    def search(self, **fields):
        self.searches.append(fields)
        return SimpleNamespace(page=lambda n: list(self.results))


def _fake_releases(monkeypatch, releases):
    import discogs_client
    fetched = []

    class FakeRelease:
        def __init__(self, client, data):
            fetched.append(data["id"])
            rel = releases[data["id"]]
            self.id = data["id"]
            self.title = rel["title"]
            self.images = rel.get("images", [{"type": "primary", "uri": f"http://d/{data['id']}.jpg"}])
            self.data = {"tracklist": [{"type_": "track"}] * rel["tracks"] +
                         [{"type_": "heading"}]}

    monkeypatch.setattr(discogs_client, "Release", FakeRelease)
    return fetched


def test_discogs_search_takes_the_release_that_is_this_album(fa, monkeypatch):
    client = _DiscogsClient([
        _DiscogsResult(1, "Other Artist - The Album"),     # wrong artist: never fetched
        _DiscogsResult(2, "Artist (2) - The Album"),       # Discogs' "(2)": 4 tracks, no fit
        _DiscogsResult(3, "Artist - The Album (Deluxe)"),  # the album, 10 tracks
    ])
    fetched = _fake_releases(monkeypatch, {2: {"title": "The Album", "tracks": 4},
                                           3: {"title": "The Album (Deluxe)", "tracks": 10}})
    source = _instance(fa, _custom(fa, discogs=lambda: client)["discogssearch"])
    album = _album()
    album.get = lambda key, default=None: default
    urls = [c.url for c in source.get(album, None, None)]
    assert urls == ["http://d/3.jpg"]
    assert sorted(fetched) == [2, 3]
    assert client.searches == [{"type": "release", "artist": "Artist", "release_title": "The Album"}]


def test_discogs_search_skips_an_album_with_a_release_id_or_no_fit(fa, monkeypatch):
    client = _DiscogsClient([_DiscogsResult(2, "Artist - The Album")])
    _fake_releases(monkeypatch, {2: {"title": "The Album", "tracks": 3}})
    source = _instance(fa, _custom(fa, discogs=lambda: client)["discogssearch"])
    linked = _album()
    linked.get = lambda key, default=None: "99" if key == "discogs_albumid" else default
    assert list(source.get(linked, None, None)) == []
    assert client.searches == []  # the ID source covers it
    unlinked = _album()
    unlinked.get = lambda key, default=None: default
    assert list(source.get(unlinked, None, None)) == []  # 3 tracks against 10


def test_discogs_search_survives_a_failing_client(fa):
    class Broken:
        def search(self, **fields):
            raise RuntimeError("429")

    source = _instance(fa, _custom(fa, discogs=lambda: Broken())["discogssearch"])
    album = _album()
    album.get = lambda key, default=None: default
    assert list(source.get(album, None, None)) == []


def test_record_art_stores_the_match_and_how_the_cover_was_shaped(fa):
    album = {}
    candidate = SimpleNamespace(source_name="discogssearch", match=None,
                                _fastart_padded=True, _fastart_upscaled=False)
    fa.record_art(album, candidate)
    assert album == {"art_match": "discogs-search", "art_padded": 1}
    plain = {}
    fa.record_art(plain, SimpleNamespace(source_name="deezer", match=None))
    assert plain == {"art_match": "deezer-validated"}
    # A new cover from elsewhere clears the old one's shaping flags.
    fa.record_art(album, SimpleNamespace(source_name="deezer", match=None))
    assert album == {"art_match": "deezer-validated"}


def test_a_shaped_webp_stays_webp(fa, tmp_path):
    from PIL import Image
    path = tmp_path / "wide.webp"
    Image.new("RGB", (600, 450), (200, 0, 0)).save(path, format="WEBP")
    assert fa.square_image(str(path).encode(), min_edge=300, floor=150)[0] == (600, 600)
    with Image.open(path) as im:
        assert im.format == "WEBP"


def test_discogs_track_count_includes_index_sub_tracks(fa):
    release = SimpleNamespace(data={"tracklist": [
        {"type_": "track"}, {"type_": "heading"},
        {"type_": "index", "sub_tracks": [{"type_": "track"}] * 3}]})
    assert fa._discogs_tracks(release) == 4


def test_deezer_search_is_validated(fa, monkeypatch):
    monkeypatch.setattr(fa, "_deezer_get", lambda log, url, params=None: _Response(
        body={"data": [_deezer_album("Artist", "Other", cover="wrong"),
                       _deezer_album("Artist", "The Album", cover="right")]}))
    source = _instance(fa, _custom(fa)["deezer"])
    assert [c.url for c in source.get(_album(), None, None)] == ["right"]


@pytest.mark.parametrize("session", ["fastsources", "bare"])
def test_deezer_is_asked_in_english(fa, monkeypatch, session):
    # Deezer names its Various Artists entity (id 5080) in the caller's
    # language unless asked otherwise: "Verschiedene Interpreten" from a German
    # IP, which then fails the artist check against beets' "Various Artists".
    from beets import logging

    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers.get("Accept-Language"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    if session == "fastsources":
        deezer = SimpleNamespace(requests=_load("fastsources").DeezerRequests(40))
    else:
        deezer = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "beetsplug.deezer", deezer)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/search/album"
        fa._deezer_get(logging.getLogger("beets"), url, params={"q": "x"})
    finally:
        server.shutdown()
        server.server_close()
    assert asked == ["en"]


def test_mbsearch_finds_the_release_group_for_an_album_without_one(fa):
    source = _instance(fa, _custom(fa, mb_root="http://mb/ws/2")["mbsearch"])
    asked = []

    def request(url, params):
        asked.append((url, params["query"]))
        return _Response(body={"release-groups": [
            {"id": "rg-other", "title": "Other",
             "artist-credit": [{"name": "Artist"}]},
            {"id": "rg-1", "title": "The Album",
             "artist-credit": [{"name": "Artist", "joinphrase": ""}]}]})

    source.request = request
    album = _album(mb_releasegroupid="")
    urls = [c.url for c in source.get(album, SimpleNamespace(maxwidth=1200), None)]
    assert urls == ["https://coverartarchive.org/release-group/rg-1/front-1200"]
    assert asked[0][0] == "http://mb/ws/2/release-group"
    # Already has a release group: coverart: releasegroup covers it.
    assert list(source.get(_album(mb_releasegroupid="rg"), SimpleNamespace(maxwidth=0),
                           None)) == []


def test_sources_are_built_in_the_order_given_without_the_unusable(fa):
    from types import SimpleNamespace as NS

    from beets import config, logging
    from beetsplug import fetchart

    view = config["fastart-build"]
    view.add({"lastfm_key": None, "google_key": None, "fanarttv_key": None,
              "high_resolution": False, "google_engine": "x"})
    plugin = NS(_log=logging.getLogger("beets"), config=view)
    custom = fa.custom_sources(fetchart, 0.15)  # no discogs, no MB root
    built = fa.build_sources(plugin, fetchart, [
        {"coverart": "release"}, "upc", "discogs", "itunes", "nosuch", "lastfm",
        "amazon", {"coverart": "releasegroup"}, "mbsearch", "fanarttv", "wikipedia",
        "google"], custom)
    assert [s.description for s in built] == [
        "coverart[release]", "upc[default]", "itunes[default]", "amazon[default]",
        "coverart[releasegroup]", "fanarttv[default]", "wikipedia[default]"]


def test_amazon_uses_the_host_that_still_serves(fa):
    source = _source(fa, "Amazon")
    fa.fix_amazon(source)
    urls = [c.url for c in source.get(_album(asin="B000003TA4"), None, None)]
    assert urls == ["https://m.media-amazon.com/images/P/B000003TA4.01.LZZZZZZZ.jpg"]


def test_wikipedia_matches_the_whole_name_and_both_artist_spellings(fa):
    source = _source(fa, "Wikipedia")
    seen = []

    def inner(album, plugin, paths):
        seen.append((album.albumartist.title(), album.album))
        return iter(())

    source.get = inner
    get = fa.wikipedia_get(source)
    assert 'lcase(str(?name)) = lcase("{album}")' in source.SPARQL_QUERY
    assert "regex(?name" not in source.SPARQL_QUERY
    list(get(_album(albumartist="The xx", album='Say "Hi"?'), None, None))
    assert seen == [("The xx", 'Say \\"Hi\\"?'), ("The Xx", 'Say \\"Hi\\"?')]


class _BatchAlbum(FakeAlbum):
    def __init__(self, name, art=None):
        super().__init__(name)
        self.artpath = art
        self.path = b"/x"
        self.stored = 0

    def store(self):
        self.stored += 1

    def __str__(self):
        return self.album


def test_batch_fetches_in_parallel_and_places_art_in_order(fa, capsys):
    running, peak, lock = [0], [0], threading.Lock()

    def slow(album, paths, local_only=False):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.15)
        with lock:
            running[0] -= 1
        return None if album.album == "None" else _candidate(album.album)

    placed = []
    fetchart = _fetchart(slow)
    fetchart._set_art = lambda album, candidate: placed.append(album.album) or True
    overlap = fa.Overlap(fetchart, workers=4, embedded=False, validated=True)
    overlap.install()
    albums = [_BatchAlbum(f"A{i}") for i in range(6)] + [_BatchAlbum("None")]
    overlap.batch_fetch_art(None, albums, force=False, quiet=True)
    assert placed == [f"A{i}" for i in range(6)]
    assert peak[0] == 4
    assert albums[0]["art_match"] == "itunes-validated"
    assert albums[-1]["art_tried"] > 0 and albums[-1].stored == 1
    out = capsys.readouterr().out
    assert out.index("A0") < out.index("A5") < out.index("None")


def test_a_batch_reads_track_paths_in_the_callers_context(fa, monkeypatch):
    # beets 2.14 stores paths relative to the library and expands them through
    # a ContextVar (beets.context's music_dir). A pool thread starts with an
    # empty context: there the paths came back relative, so on the music server
    # (2026-10-24) every backfilled album's embedded art read failed with ENOENT.
    import contextvars

    music_dir = contextvars.ContextVar("music_dir", default=b"")
    seen = []

    def embedded_candidate(plugin, items):
        seen.append(items[0].path)
        return None

    monkeypatch.setattr(fa, "embedded_candidate", embedded_candidate)
    overlap = fa.Overlap(_fetchart(lambda album, paths, local_only=False: None),
                         workers=2, embedded=True, validated=True)
    overlap.install()
    album = _BatchAlbum("A")
    album.items = lambda: [SimpleNamespace(path=music_dir.get() + b"/A/01.flac")]
    token = music_dir.set(b"/mnt/data/music")
    try:
        overlap.batch_fetch_art(None, [album], force=False, quiet=True)
    finally:
        music_dir.reset(token)
    assert seen == [b"/mnt/data/music/A/01.flac"]


class _SizedSource:
    LOC = "remote"

    def __init__(self, sizes):
        self.sizes = list(sizes)
        self.cleaned = []

    def get(self, album, plugin, paths):
        for size in self.sizes:
            yield SimpleNamespace(size=size, resized=False, bad=size is None,
                                  source_name="itunes", match=None,
                                  validate=lambda plugin, s=size: (
                                      __import__("beetsplug.fetchart", fromlist=["x"])
                                      .ImageAction.BAD if s is None else
                                      __import__("beetsplug.fetchart", fromlist=["x"])
                                      .ImageAction.EXACT),
                                  resize=lambda plugin: None)

    def fetch_image(self, candidate, plugin):
        pass

    def cleanup(self, candidate):
        self.cleaned.append(candidate.size)


def test_a_small_cover_is_held_while_later_sources_are_asked_for_a_bigger_one(fa):
    small, none, big = _SizedSource([(600, 600)]), _SizedSource([None]), \
        _SizedSource([(1200, 1200)])
    fetchart = SimpleNamespace(sources=[small, none, big])
    got = fa.best_art(fetchart, None, None, prefer_width=1000)
    assert got.size == (1200, 1200)
    assert small.cleaned == [(600, 600)]  # the held one's download is dropped


def test_the_small_cover_is_used_when_nothing_bigger_fits(fa):
    small, other = _SizedSource([(600, 600)]), _SizedSource([(500, 500)])
    fetchart = SimpleNamespace(sources=[small, other])
    assert fa.best_art(fetchart, None, None, prefer_width=1000).size == (600, 600)
    assert other.cleaned == [(500, 500)] and small.cleaned == []


def test_without_prefer_width_the_first_fitting_cover_wins(fa):
    first, second = _SizedSource([(600, 600)]), _SizedSource([(1200, 1200)])
    fetchart = SimpleNamespace(sources=[first, second])
    assert fa.best_art(fetchart, None, None, prefer_width=0).size == (600, 600)


class _PaddedSource(_SizedSource):
    def get(self, album, plugin, paths):
        for candidate in super().get(album, plugin, paths):
            candidate._fastart_padded = True
            yield candidate


def test_a_padded_discogs_image_is_only_held_and_a_real_cover_replaces_it(fa):
    padded, real = _PaddedSource([(1200, 1200)]), _SizedSource([(600, 600)])
    fetchart = SimpleNamespace(sources=[padded, real])
    got = fa.best_art(fetchart, None, None, prefer_width=1000)
    assert got.size == (600, 600) and not getattr(got, "_fastart_padded", False)
    assert padded.cleaned == [(1200, 1200)]
    alone = _PaddedSource([(1200, 1200)])
    got = fa.best_art(SimpleNamespace(sources=[alone]), None, None, prefer_width=1000)
    assert got._fastart_padded  # nothing else: the padded one is used


# --- a small embedded cover asks the sources for a bigger one ----------------------


class _EmbeddedAlbum(FakeAlbum):
    def items(self):
        return [SimpleNamespace(path=b"/x/01.flac")]

    def copy(self):
        twin = _EmbeddedAlbum(self.album)
        twin.update(self)
        return twin


class _FailingSource:
    LOC = "remote"
    ID = "failing"

    def get(self, album, plugin, paths):
        raise ConnectionError("down")
        yield  # a generator, like the real sources

    def cleanup(self, candidate):
        pass


def _embedded(tmp_path, size):
    from beetsplug.fetchart import MetadataMatch
    path = tmp_path / "embedded.jpg"
    path.write_bytes(b"jpeg")
    return SimpleNamespace(source_name="embedded", match=MetadataMatch.EXACT,
                           size=size, path=str(path).encode(), resize=lambda plugin: None)


def _embedded_overlap(fa, monkeypatch, embedded, sources, prefer_width=1000):
    monkeypatch.setattr(fa, "embedded_candidate", lambda plugin, items: embedded)
    fetchart = _fetchart(None)
    fetchart.sources = sources
    overlap = fa.Overlap(fetchart, workers=0, embedded=True, validated=True,
                         prefer_width=prefer_width)
    overlap.install()
    overlap.start()
    return overlap


def test_a_small_embedded_cover_is_replaced_by_a_bigger_one(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (600, 600))
    overlap = _embedded_overlap(fa, monkeypatch, embedded, [_SizedSource([(1200, 1200)])])
    got = overlap.art_for_album(_EmbeddedAlbum("A"), None)
    assert got.size == (1200, 1200)
    assert not os.path.exists(os.fsdecode(embedded.path))  # its temp copy is dropped
    assert fa._stats["embedded"] == 0 and fa._stats["embedded_replaced"] == 1


def test_a_small_embedded_cover_is_kept_when_nothing_bigger_fits(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (600, 600))
    other = _SizedSource([(500, 500)])
    overlap = _embedded_overlap(fa, monkeypatch, embedded, [other])
    assert overlap.art_for_album(_EmbeddedAlbum("A"), None) is embedded
    assert os.path.exists(os.fsdecode(embedded.path))
    assert other.cleaned == [(500, 500)]
    assert fa._stats["embedded"] == 1 and fa._stats["embedded_replaced"] == 0
    assert fa._stats["no_art"] == 0


def test_a_small_embedded_cover_survives_a_failing_source(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (600, 600))
    overlap = _embedded_overlap(fa, monkeypatch, embedded, [_FailingSource()])
    assert overlap.art_for_album(_EmbeddedAlbum("A"), None) is embedded
    assert fa._stats["embedded"] == 1 and fa._stats["failed"] == 0


def test_a_big_embedded_cover_asks_no_source(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (1200, 1200))
    overlap = _embedded_overlap(fa, monkeypatch, embedded, [_FailingSource()])
    assert overlap.art_for_album(_EmbeddedAlbum("A"), None) is embedded
    assert fa._stats["embedded"] == 1


def test_without_prefer_width_a_small_embedded_cover_is_used(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (600, 600))
    overlap = _embedded_overlap(fa, monkeypatch, embedded, [_FailingSource()],
                                prefer_width=0)
    assert overlap.art_for_album(_EmbeddedAlbum("A"), None) is embedded


def test_a_small_embedded_cover_is_held_on_the_pool_too(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (600, 600))
    monkeypatch.setattr(fa, "embedded_candidate", lambda plugin, items: embedded)
    fetchart = _fetchart(None)
    fetchart.sources = [_SizedSource([(500, 500)])]
    overlap = fa.Overlap(fetchart, workers=2, embedded=True, validated=True,
                         prefer_width=1000)
    overlap.install()
    overlap.start()
    try:
        task = FakeTask("A")
        task.album = _EmbeddedAlbum("A")
        fetchart.art_candidates[task] = overlap.art_for_album(task.album, None)
        assert task in fetchart.art_candidates
        assert fetchart.art_candidates.pop(task) is embedded
    finally:
        overlap.stop()


def test_a_batch_replaces_a_small_embedded_cover_too(fa, monkeypatch, tmp_path):
    embedded = _embedded(tmp_path, (600, 600))
    monkeypatch.setattr(fa, "embedded_candidate", lambda plugin, items: embedded)
    fetchart = _fetchart(None)
    fetchart.sources = [_SizedSource([(1200, 1200)])]
    placed = []
    fetchart._set_art = lambda album, candidate: placed.append(candidate.size) or True
    overlap = fa.Overlap(fetchart, workers=1, embedded=True, validated=True,
                         prefer_width=1000)
    overlap.install()
    album = _BatchAlbum("A")
    album.items = lambda: [SimpleNamespace(path=b"/x/01.flac")]
    overlap.batch_fetch_art(None, [album], force=False, quiet=True)
    assert placed == [(1200, 1200)]
    assert not os.path.exists(os.fsdecode(embedded.path))


# --- the cover in the tag write (8.) -----------------------------------------------

# A metadata source that matches whatever it is given, so the import APPLIES a
# match and the files stage writes tags (an as-is import writes none).
MATCHALL = """
import os, time
from beets.autotag.hooks import AlbumInfo, TrackInfo
from beets.metadata_plugins import MetadataSourcePlugin
from beets.plugins import BeetsPlugin


class MatchAll(MetadataSourcePlugin):
    def candidates(self, items, artist, album, va_likely):
        tracks = [TrackInfo(title=i.title, track_id=f"t{n}", index=n, length=i.length)
                  for n, i in enumerate(items, 1)]
        yield AlbumInfo(tracks=tracks, album=album, album_id="fake-1", artist=artist,
                        artist_id="fake-artist", data_source=self.data_source)

    def item_candidates(self, item, artist, title):
        return []

    def album_for_id(self, album_id):
        return None

    def track_for_id(self, track_id):
        return None
"""

# An import stage after fetchart's: holds each album there for WAIT_STAGE
# seconds, so the cover's fetch has finished before the files stage writes.
WAITSTAGE = """
import os, time
from beets.plugins import BeetsPlugin


class WaitStage(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.import_stages = [self.hold]

    def hold(self, session, task):
        time.sleep(float(os.environ.get("WAIT_STAGE", "0")))
"""


def _applied_import(tmp_path, embedded_art=None, itunes_delay=0.0, wait=1.5,
                    tracks=2, embedart="  auto: yes\n  ifempty: yes\n",
                    fake_plugins=None):
    """A real import, APPLYing a match, of one album of `tracks` tracks
    (carrying `embedded_art` if given), with iTunes answering a 1200px blue
    cover. Returns (embedded images per track, cover file, beettiming spans,
    iTunes hits, beets' stderr)."""
    from PIL import Image

    mediafile = pytest.importorskip("mediafile")
    fakedir = tmp_path / "fakeplugs"
    fakedir.mkdir()
    (fakedir / "pointitunes.py").write_text(POINTITUNES, encoding="utf-8")
    (fakedir / "matchall.py").write_text(MATCHALL, encoding="utf-8")
    (fakedir / "waitstage.py").write_text(WAITSTAGE, encoding="utf-8")
    for name, source in (fake_plugins or {}).items():
        (fakedir / f"{name}.py").write_text(source, encoding="utf-8")
    beetsdir = tmp_path / "beetsdir"
    beetsdir.mkdir()
    lib = tmp_path / "lib.db"
    timing = tmp_path / "timing.jsonl"
    (beetsdir / "config.yaml").write_text(
        f"directory: {(tmp_path / 'music').as_posix()}\n"
        f"library: {lib.as_posix()}\n"
        f"pluginpath: [{PLUGS.as_posix()}, {fakedir.as_posix()}]\n"
        "plugins: matchall pointitunes fetchart embedart beettiming fastart waitstage"
        + "".join(f" {name}" for name in (fake_plugins or {})) + "\n"
        f"beettiming:\n  path: {timing.as_posix()}\n"
        "fetchart:\n  sources: [itunes]\n  store_source: yes\n  minwidth: 300\n"
        "embedart:\n" + embedart +
        "fastart:\n  workers: 2\n  prefer_width: 1000\n"
        "import:\n  move: yes\n  write: yes\n  quiet: yes\n  autotag: yes\n"
        "  resume: no\n  incremental: no\n",
        encoding="utf-8")
    stage = tmp_path / "stage"
    for n in range(1, tracks + 1):
        _wav(stage / "Album 404" / f"0{n}.wav", album="Album 404", title=f"Song {n}",
             track=n, art=embedded_art)
    server, base, hits = _big_itunes("Album 404", _png((1200, 1200), (0, 0, 200)),
                                     delay=itunes_delay)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "beets", "import", str(stage)],
            env={**os.environ, "BEETSDIR": str(beetsdir), "PYTHONUTF8": "1",
                 "ITUNES_BASE": base, "WAIT_STAGE": str(wait)},
            capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stderr

    with sqlite3.connect(lib) as db:
        (artpath,) = db.execute("SELECT artpath FROM albums").fetchone()
        paths = [r[0] for r in db.execute("SELECT path FROM items ORDER BY track")]
    assert len(paths) == tracks
    music = tmp_path / "music"
    cover = Image.open(music / os.fsdecode(artpath)).convert("RGB")
    embedded = []
    for path in paths:
        images = mediafile.MediaFile(str(music / os.fsdecode(path))).images or []
        embedded.append([Image.open(io.BytesIO(i.data)).convert("RGB") for i in images])
    spans = [json.loads(line) for line in timing.read_text(encoding="utf-8").splitlines()]
    return embedded, cover, spans, hits, result.stderr


def _writes(spans):
    """beettiming's file writes, by who asked for them."""
    out = {}
    for s in spans:
        if s.get("kind") == "item" and s["name"] == "write":
            out[s.get("parent")] = out.get(s.get("parent"), 0) + 1
    return out


def test_the_cover_goes_in_with_the_tags_one_write_per_track(tmp_path):
    embedded, cover, spans, _hits, _err = _applied_import(tmp_path)
    assert cover.size == (1200, 1200) and cover.getpixel((0, 0)) == (0, 0, 200)
    for images in embedded:
        assert len(images) == 1
        assert images[0].size == (1200, 1200) and images[0].getpixel((0, 0)) == (0, 0, 200)
    # The files stage's own write carried it; embedart had nothing left to do.
    assert _writes(spans) == {"files": 2}


def test_a_small_embedded_cover_is_replaced_in_the_same_write(tmp_path):
    embedded, cover, spans, hits, _err = _applied_import(
        tmp_path, embedded_art=_png((500, 500), (0, 200, 0)))
    assert any(p.startswith("/search") for p in hits)
    assert cover.size == (1200, 1200)
    for images in embedded:
        assert len(images) == 1 and images[0].size == (1200, 1200)
        assert images[0].getpixel((0, 0)) == (0, 0, 200)
    # Not the re-embed after the tags: fastart's art_set wrote nothing.
    assert _writes(spans) == {"files": 2}


def test_a_big_enough_embedded_cover_is_kept_and_not_written_again(tmp_path):
    embedded, cover, spans, hits, _err = _applied_import(
        tmp_path, embedded_art=_png((1000, 1000), (0, 200, 0)))
    assert not any(p.startswith("/search") for p in hits)
    assert cover.size == (1000, 1000) and cover.getpixel((0, 0)) == (0, 200, 0)
    for images in embedded:
        assert len(images) == 1 and images[0].getpixel((0, 0)) == (0, 200, 0)
    assert _writes(spans) == {"files": 2}


def test_a_fetch_still_going_at_write_time_is_embedded_by_embedart(tmp_path):
    # iTunes answers late and nothing holds the album back: the files are
    # written before the cover is known, so embedart embeds it, as before.
    embedded, cover, spans, _hits, _err = _applied_import(
        tmp_path, itunes_delay=1.5, wait=0)
    assert cover.size == (1200, 1200)
    for images in embedded:
        assert len(images) == 1 and images[0].getpixel((0, 0)) == (0, 0, 200)
    assert _writes(spans) == {"files": 2, "embedart:art_set": 2}


def test_embedart_maxwidth_is_applied_to_the_cover_written_with_the_tags(tmp_path):
    embedded, cover, spans, _hits, _err = _applied_import(
        tmp_path, tracks=1, embedart="  auto: yes\n  ifempty: yes\n  maxwidth: 600\n")
    assert cover.size == (1200, 1200)  # the file keeps fetchart's size
    assert embedded[0][0].size == (600, 600)
    assert _writes(spans) == {"files": 1}


@pytest.mark.parametrize("settings,applies", [
    ({}, True),
    ({"auto": False}, False),
    # Not mirrored: embedart's similarity check, and its clearing on import.
    # (Without ImageMagick embedart sets compare_threshold back to 0 itself.)
    ({"compare_threshold": 10}, False),
    ({"clearart_on_import": True}, False),
    ({"maxwidth": 600, "ifempty": True, "remove_art_file": True}, True),
])
def test_embedding_at_write_only_where_embedart_is_mirrored(fa, settings, applies):
    from beets import config

    view = config["fastart_test_embedart"]
    view.set({"auto": True, "compare_threshold": 0, "clearart_on_import": False,
              "maxwidth": 0, "ifempty": False, "remove_art_file": False, **settings})
    assert fa.EmbedAtWrite.applies(SimpleNamespace(config=view)) is applies


# Files that refuse any embedded image: saving one raises, as mutagen does on
# a picture frame the format can't hold.
REFUSEIMAGES = """
import mediafile
from beets.plugins import BeetsPlugin

_update, _save = mediafile.MediaFile.update, mediafile.MediaFile.save


def update(self, dict):
    self._has_images = bool(dict.get("images"))
    return _update(self, dict)


def save(self, **kwargs):
    if getattr(self, "_has_images", False):
        raise mediafile.UnreadableFileError(self.path, "no pictures in this file")
    return _save(self, **kwargs)


mediafile.MediaFile.update = update
mediafile.MediaFile.save = save


class RefuseImages(BeetsPlugin):
    pass
"""


def test_a_file_refusing_the_cover_still_gets_its_tags(tmp_path):
    mediafile = pytest.importorskip("mediafile")
    embedded, _cover, spans, _hits, err = _applied_import(
        tmp_path, tracks=1, fake_plugins={"refuseimages": REFUSEIMAGES})
    assert "refused the cover with its tags" in err, err
    assert embedded == [[]]  # no cover: embedart's own try is refused too
    with sqlite3.connect(tmp_path / "lib.db") as db:
        (path,) = db.execute("SELECT path FROM items").fetchone()
    # The match's tags were written all the same.
    assert mediafile.MediaFile(str(tmp_path / "music" / os.fsdecode(path))).mb_albumid == "fake-1"
    assert _writes(spans)["files"] >= 2  # the refused write, then the tags alone

