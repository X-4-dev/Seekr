"""The lyrics fork (soularr/beets/pluginpath/lyrics.py) against real beets.

The fork replaces beets' own lyrics plugin -- in Soularr's image, which fetches
lyrics as each album imports, and on the music server -- so each test
loads it AS `beetsplug.lyrics` -- the relative `._utils` import then resolves
against the installed beets, exactly as a pluginpath deployment does -- and
drives `beet lyrics` through its real command function on an on-disk library.
An on-disk library matters: the fork's fast path reads item ids straight from
the SQLite file, which an in-memory library does not have.

Covers what the fork adds on top of upstream and the upstream features merged
into it (ba1e02e, e8f92b9): instrumentals stored as the [Instrumental] marker
(which beets >= 2.13 would otherwise leave empty, so they are refetched every
run), --keep-synced/--no-keep-synced, 3-digit LRC timestamps,
LRCLib entries without text, the lrcmux backend, the threaded path, and the
`proxy` option with its fresh-exit-IP retry.

Needs beets >= 2.13 (instrumental tracking lives in beets core) plus the
plugin's own dependencies, which neither CI nor the server image installs:

    pip install "beets[discogs]==2.14.1" beautifulsoup4 requests-mock trustme

Skipped where any of them is missing.
"""
from __future__ import annotations

import http.server
import importlib.util
import itertools
import json
import select
import socket
import ssl
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs an interpreter with beets installed")
pytest.importorskip("bs4", reason="the lyrics plugin needs beautifulsoup4")
pytest.importorskip("requests_mock", reason="needs requests-mock")

import requests  # noqa: E402
from beets import config, plugins  # noqa: E402
from beets.library import Item, Library  # noqa: E402
from beets.util import cached_classproperty  # noqa: E402
from beets.util.lyrics import Lyrics  # noqa: E402

if "instrumental" not in getattr(Lyrics, "__dataclass_fields__", {}):
    pytest.skip("instrumental tracking needs beets >= 2.13", allow_module_level=True)

FORK = (Path(__file__).resolve().parent.parent
        / "soularr" / "beets" / "pluginpath" / "lyrics.py")
DURATION = 950


@pytest.fixture(scope="module")
def lyrics():
    """The fork, installed as beetsplug.lyrics for this module only."""
    import beetsplug  # noqa: F401  (the package the relative imports resolve in)

    saved = sys.modules.get("beetsplug.lyrics")
    spec = importlib.util.spec_from_file_location("beetsplug.lyrics", FORK)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["beetsplug.lyrics"] = mod
    try:
        spec.loader.exec_module(mod)
        yield mod
    finally:
        mod.LyricsSession.proxy_url = None
        session = mod.LyricsSession()
        session.proxies = {}
        session.verify = True
        session.close()
        if saved is None:
            sys.modules.pop("beetsplug.lyrics", None)
        else:
            sys.modules["beetsplug.lyrics"] = saved


@pytest.fixture
def lib(tmp_path, lyrics):
    """A fresh beets config and on-disk library for one test."""
    config.clear()
    config.read(user=False, defaults=True)
    config["directory"] = str(tmp_path / "music")
    config["import"]["write"] = False  # items have no real files behind them
    register(lyrics.LyricsPlugin())
    library = Library(str(tmp_path / "lib.db"), str(tmp_path / "music"))
    yield library
    library._close()
    plugins._instances.clear()
    cached_classproperty.cache.clear()
    config.clear()
    config.read(user=False, defaults=True)
    lyrics.LyricsSession.proxy_url = None


def register(plugin):
    """Make `plugin` the loaded plugin, as `beet` does at startup.

    Item's field types (and so the plugin's `lyrics_instrumental: BOOLEAN`) are
    a cached class property built from the loaded plugins. Without this a flex
    field reads back as the string '0'/'1' instead of a bool.
    """
    plugins._instances[:] = [plugin]
    cached_classproperty.cache.clear()
    return plugin


def add_item(lib, **kw):
    kw.setdefault("artist", "artist")
    kw.setdefault("albumartist", "artist")
    kw.setdefault("title", "title")
    kw.setdefault("album", "")
    kw.setdefault("length", DURATION)
    kw.setdefault("lyrics", "")
    item = Item(**kw)
    lib.add(item)
    return item


def run_lyrics(lyrics, lib, *argv):
    """One `beet lyrics` invocation: a fresh plugin, as a new process has."""
    plugin = register(lyrics.LyricsPlugin())
    (cmd,) = plugin.commands()
    opts, args = cmd.parser.parse_args(list(argv))
    cmd.func(lib, opts, args)


def lrclib_entry(**overrides):
    return {
        "id": 1,
        "artistName": "artist",
        "trackName": "title",
        "instrumental": False,
        "duration": DURATION,
        "syncedLyrics": "[00:00.000] synced three digit",
        "plainLyrics": "plain",
        **overrides,
    }


@pytest.fixture
def lrclib(requests_mock, lyrics):
    """Serve `entries` from LRCLib's search; /get always 404s."""
    requests_mock.get(lyrics.LRCLib.GET_URL, status_code=HTTPStatus.NOT_FOUND)

    def serve(*entries):
        requests_mock.get(lyrics.LRCLib.SEARCH_URL, json=list(entries))

    def searches():
        return [r for r in requests_mock.request_history
                if r.url.startswith(lyrics.LRCLib.SEARCH_URL)]

    serve.searches = searches
    return serve


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class TestLRCLibBackend:
    def fetch(self, lyrics, synced=False):
        config["lyrics"]["synced"] = synced
        plugin = lyrics.LyricsPlugin()
        backend = lyrics.LRCLib(plugin.config, plugin._log)
        return backend.fetch("artist", "title", "", DURATION)

    def test_three_digit_timestamps_count_as_synced(self, lib, lyrics, lrclib):
        lrclib(lrclib_entry())
        found = self.fetch(lyrics, synced=True)
        assert found.text == "[00:00.000] synced three digit"
        assert found.synced

    def test_null_plain_falls_back_to_synced_without_timestamps(
        self, lib, lyrics, lrclib
    ):
        lrclib(lrclib_entry(plainLyrics=None))
        assert self.fetch(lyrics).text == "synced three digit"

    def test_entry_without_any_text_is_no_match(self, lib, lyrics, lrclib):
        lrclib(lrclib_entry(plainLyrics=None, syncedLyrics=None))
        assert self.fetch(lyrics) is None

    def test_instrumental_is_flagged_with_empty_text(self, lib, lyrics, lrclib):
        lrclib(lrclib_entry(instrumental=True, plainLyrics=None,
                            syncedLyrics=None))
        found = self.fetch(lyrics)
        assert (found.text, found.instrumental) == ("", True)


def test_musixmatch_slug_replaces_apostrophes(lyrics):
    assert lyrics.MusiXmatch.encode("Don't Stop") == "Don-t-Stop"
    assert lyrics.MusiXmatch.encode("’Round Midnight") == "-Round-Midnight"


# ---------------------------------------------------------------------------
# `beet lyrics`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("threads", ["1", "3"])
class TestInstrumental:
    def test_marker_stored_and_not_refetched(self, lib, lyrics, lrclib, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry(instrumental=True, plainLyrics=None,
                            syncedLyrics=None))
        item = add_item(lib)

        run_lyrics(lyrics, lib, "-t", threads)
        item.load()
        assert item.lyrics == "[Instrumental]"
        assert item.get("lyrics_instrumental") is True
        assert len(lrclib.searches()) == 1

        # The marker is lyrics text, so the next run skips the track...
        run_lyrics(lyrics, lib, "-t", threads)
        assert len(lrclib.searches()) == 1
        # ...unless forced.
        run_lyrics(lyrics, lib, "-t", threads, "-f")
        assert len(lrclib.searches()) == 2
        item.load()
        assert item.lyrics == "[Instrumental]"

    def test_found_lyrics_clear_the_flag(self, lib, lyrics, lrclib, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        lrclib(lrclib_entry())
        item = add_item(lib, lyrics="[Instrumental]")
        item["lyrics_instrumental"] = True
        item.store()

        run_lyrics(lyrics, lib, "-t", threads, "-f")
        item.load()
        assert item.lyrics == "[00:00.000] synced three digit"
        assert item.get("lyrics_instrumental") is False
        assert item.lyrics_backend == "lrclib"


@pytest.mark.parametrize(
    "config_keep, argv, expect_fetch",
    [
        (False, (), True),
        (True, (), False),
        (False, ("--keep-synced",), False),
        (True, ("--no-keep-synced",), True),
    ],
)
def test_keep_synced_flags(lib, lyrics, lrclib, config_keep, argv, expect_fetch):
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["keep_synced"] = config_keep
    lrclib(lrclib_entry())
    add_item(lib, lyrics="[00:01.500] already synced")  # 3-digit counts as synced

    run_lyrics(lyrics, lib, "-f", *argv)
    assert bool(lrclib.searches()) is expect_fetch


@pytest.mark.parametrize("threads", ["1", "2"])
class TestLRCMux:
    def test_fetches_with_config(self, lib, lyrics, requests_mock, threads):
        config["lyrics"]["sources"] = ["lrcmux"]
        config["lyrics"]["synced"] = True
        config["lyrics"]["lrcmux"]["sources"] = ["a", "b"]
        requests_mock.get(f"{lyrics.LRCMux.DEFAULT_URL}/get",
                          text="[00:01.00] mux\n")
        item = add_item(lib, album="alb")

        run_lyrics(lyrics, lib, "-t", threads)
        item.load()
        assert (item.lyrics, item.lyrics_backend) == ("[00:01.00] mux", "lrcmux")
        (req,) = requests_mock.request_history
        assert req.qs["format"] == ["lrc"]
        assert req.qs["sources"] == ["a,b"]
        assert req.qs["album"] == ["alb"]

    def test_404_is_no_result(self, lib, lyrics, requests_mock, threads):
        config["lyrics"]["sources"] = ["lrcmux"]
        requests_mock.get(f"{lyrics.LRCMux.DEFAULT_URL}/get",
                          status_code=HTTPStatus.NOT_FOUND)
        item = add_item(lib)
        run_lyrics(lyrics, lib, "-t", threads)
        item.load()
        assert item.lyrics == ""


def test_rest_files_are_written(lib, lyrics, lrclib, tmp_path):
    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry())
    add_item(lib)
    run_lyrics(lyrics, lib, "-r", str(tmp_path / "rest"), "-t", "2")
    assert (tmp_path / "rest" / "artists" / "artist.rst").exists()


# ---------------------------------------------------------------------------
# The `proxy` option, against a stub rotating proxy
# ---------------------------------------------------------------------------
#
# The stub proxy treats every client connection as one exit IP, as the real
# rotator does, and tunnels CONNECT to a local TLS origin. The origin learns
# which exit a request came through from the upstream socket's port, and
# answers 429 + Retry-After: 30 for exits listed in BLOCKED.

EXIT_IDS = itertools.count(1)
PORT_TO_EXIT: dict[int, int] = {}
BLOCKED: set[int] = set()
BLOCK_STATUS = [429]  # what the origin answers a blocked exit with
LOG: list[tuple[int, str]] = []  # (exit id, path) per request at the origin
CONNECTS: list[int] = []


class _Origin(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        exit_id = PORT_TO_EXIT.get(self.client_address[1], 0)
        LOG.append((exit_id, self.path))
        if exit_id in BLOCKED:
            body, status = b"slow down", BLOCK_STATUS[0]
        else:
            body, status = json.dumps({"exit": exit_id}).encode(), 200
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if status == 429:
            self.send_header("Retry-After", "30")
        self.end_headers()
        self.wfile.write(body)


class _Proxy(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_CONNECT(self):
        exit_id = next(EXIT_IDS)
        CONNECTS.append(exit_id)
        host, port = self.path.split(":")
        upstream = socket.create_connection((host, int(port)))
        PORT_TO_EXIT[upstream.getsockname()[1]] = exit_id
        self.send_response(200)
        self.end_headers()
        client = self.connection
        try:
            while True:
                ready, _, _ = select.select([client, upstream], [], [], 5)
                if not ready:
                    return
                for s in ready:
                    try:
                        data = s.recv(65536)
                    except OSError:
                        return
                    if not data:
                        return
                    (upstream if s is client else client).sendall(data)
        finally:
            upstream.close()
            self.close_connection = True


@pytest.fixture(scope="module")
def rotator(tmp_path_factory):
    trustme = pytest.importorskip("trustme", reason="needs trustme")
    ca = trustme.CA()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost").configure_cert(ctx)
    origin = http.server.ThreadingHTTPServer(("localhost", 0), _Origin)
    origin.socket = ctx.wrap_socket(origin.socket, server_side=True)
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    for server in (origin, proxy):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    bundle = tmp_path_factory.mktemp("ca") / "ca.pem"
    ca.cert_pem.write_to_path(str(bundle))
    yield (f"https://localhost:{origin.server_port}",
           f"http://127.0.0.1:{proxy.server_port}", str(bundle))
    origin.shutdown()
    proxy.shutdown()


class TestProxy:
    @pytest.fixture(autouse=True)
    def _reset(self):
        BLOCK_STATUS[:] = [429]
        BLOCKED.clear()
        LOG.clear()
        CONNECTS.clear()

    def backend(self, lyrics, proxy, ca):
        config["lyrics"]["proxy"] = proxy
        plugin = lyrics.LyricsPlugin()
        backend = lyrics.LRCLib(plugin.config, plugin._log)
        lyrics.LyricsSession().close()  # no pooled connections from earlier tests
        backend.session.verify = ca
        return backend

    def test_requests_go_through_the_proxy_with_keepalive(
        self, lib, lyrics, rotator
    ):
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        for _ in range(3):
            backend.get_json(f"{origin}/ok")
        assert len(CONNECTS) == 1
        assert [e for e, _ in LOG] == [CONNECTS[0]] * 3

    @pytest.mark.parametrize("status", [429, 403])
    def test_a_block_retries_at_once_on_a_fresh_exit(
        self, lib, lyrics, rotator, status
    ):
        origin, proxy, ca = rotator
        BLOCK_STATUS[:] = [status]
        backend = self.backend(lyrics, proxy, ca)
        backend.get_json(f"{origin}/warm")
        BLOCKED.add(CONNECTS[-1])

        start = time.monotonic()
        data = backend.get_json(f"{origin}/limited")
        assert time.monotonic() - start < 5, "waited out Retry-After"
        assert data["exit"] not in BLOCKED
        first, second = [e for e, p in LOG if p == "/limited"]
        assert first in BLOCKED and second not in BLOCKED
        # The fresh connection is kept alive afterwards.
        before = len(CONNECTS)
        backend.get_json(f"{origin}/after")
        assert len(CONNECTS) == before

    def test_exhausted_retries_use_distinct_exits(self, lib, lyrics, rotator):
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        BLOCKED.update(range(1, 100_000))
        with pytest.raises(requests.exceptions.RetryError):
            backend.get_json(f"{origin}/always")
        exits = [e for e, p in LOG if p == "/always"]
        assert len(exits) == 4 and len(set(exits)) == 4, exits

    def test_threads_spread_over_exits(self, lib, lyrics, rotator):
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        barrier = threading.Barrier(6)

        def hit():
            barrier.wait()
            backend.get_json(f"{origin}/t")

        threads = [threading.Thread(target=hit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len({e for e, p in LOG if p == "/t"}) > 1


def test_no_proxy_means_direct_and_retry_after_honoured(lib, lyrics):
    plugin = lyrics.LyricsPlugin()
    session = lyrics.LRCLib(plugin.config, plugin._log).session
    assert session.proxies == {}
    retry = session.get_adapter("https://x").max_retries
    assert type(retry) is lyrics.Retry
    assert retry.respect_retry_after_header
    # Direct, a 403 is final: retrying from the same IP cannot help.
    assert 403 not in retry.status_forcelist


def test_genius_falls_back_to_the_plugin_proxy(lib, lyrics):
    config["lyrics"]["proxy"] = "http://u:p@rot:3128"
    plugin = lyrics.LyricsPlugin()
    assert lyrics.Genius(plugin.config, plugin._log).proxy_url == "http://u:p@rot:3128"
    config["lyrics"]["genius_proxy"] = "http://other:1"
    assert lyrics.Genius(plugin.config, plugin._log).proxy_url == "http://other:1"


def test_proxy_credentials_are_redacted(lib, lyrics):
    config["lyrics"]["proxy"] = "http://u:p@rot:3128"
    plugin = lyrics.LyricsPlugin()
    assert "u:p" not in str(plugin.config.flatten(redact=True))
