"""The lyrics fork (tools/beets-plugs/lyrics.py) against real beets.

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
LRCLib entries without text, a configurable LRCLib URL (`lrclib.url`, for a
local mirror), the lrcmux backend, the threaded path, and the
`proxy` option with its fresh-exit-IP retry.

Needs beets >= 2.13 (instrumental tracking lives in beets core) plus the
plugin's own dependencies, which neither CI nor the server image installs:

    pip install "beets[discogs]==2.14.1" beautifulsoup4 requests-mock trustme lyricsgenius

Skipped where any of them is missing (lyricsgenius only gates the one test
that builds a real Genius client; the Genius backend is optional and the
image does not enable it).
"""
from __future__ import annotations

import http.server
import importlib.util
import itertools
import json
import os
import select
import shutil
import socket
import sqlite3
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path

import pytest

pytest.importorskip("beets", reason="needs an interpreter with beets installed")
pytest.importorskip("bs4", reason="the lyrics plugin needs beautifulsoup4")
pytest.importorskip("requests_mock", reason="needs requests-mock")

import requests  # noqa: E402
from beets import config, plugins  # noqa: E402
from beets.library import Item, Library  # noqa: E402
from beets.util import cached_classproperty, displayable_path  # noqa: E402
from beets.util.lyrics import Lyrics  # noqa: E402

if "instrumental" not in getattr(Lyrics, "__dataclass_fields__", {}):
    pytest.skip("instrumental tracking needs beets >= 2.13", allow_module_level=True)

FORK = (Path(__file__).resolve().parent.parent
        / "tools" / "beets-plugs" / "lyrics.py")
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


@pytest.fixture(scope="module")
def migrated_library(tmp_path_factory):
    """An empty library file that beets has already migrated.

    A new Library runs beets' schema migrations and backs the file up before
    each one: ~0.4s, most of every test's setup here. A copy of an empty,
    migrated file opens in ~5ms and is the same starting state.
    """
    config.clear()
    config.read(user=False, defaults=True)
    path = tmp_path_factory.mktemp("beets-template") / "lib.db"
    Library(str(path), str(path.parent / "music"))._close()
    return path


@pytest.fixture
def lib(tmp_path, lyrics, migrated_library):
    """A fresh beets config and on-disk library for one test."""
    # requests-mock un-patches a session by binding Session.get_adapter onto
    # the INSTANCE, which hides LyricsSession's own (the proxy bypass) from
    # every later test: the session is a process-wide singleton.
    lyrics.LyricsSession().__dict__.pop("get_adapter", None)
    config.clear()
    config.read(user=False, defaults=True)
    config["directory"] = str(tmp_path / "music")
    config["import"]["write"] = False  # items have no real files behind them
    register(lyrics.LyricsPlugin())
    shutil.copyfile(migrated_library, tmp_path / "lib.db")
    library = Library(str(tmp_path / "lib.db"), str(tmp_path / "music"))
    yield library
    library._close()
    plugins._instances.clear()
    cached_classproperty.cache.clear()
    config.clear()
    config.read(user=False, defaults=True)
    lyrics.LyricsSession.proxy_url = None
    lyrics.LyricsSession.no_proxy = ()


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


def trip(lyrics, monkeypatch, cooldowns):
    """Start every new plugin with ``cooldowns`` (source -> seconds left)."""
    real_init = lyrics.LyricsPlugin.__init__

    def init(self):
        real_init(self)
        now = time.monotonic()
        self._backend_cooldown_until.update(
            {name: now + left for name, left in cooldowns.items()})

    monkeypatch.setattr(lyrics.LyricsPlugin, "__init__", init)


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


@pytest.mark.parametrize("length", [0, 3708])
def test_lrclib_get_is_not_asked_outside_its_duration_range(
        lib, lyrics, lrclib, requests_mock, tmp_path, length):
    """LRCLib answers /get 400 for a duration outside 1-3600s ("must be
    between 1 and 3600"): a strike against the source each time, and three
    pause it for every track (an album of hour-long DJ mixes did)."""
    config["lyrics"]["sources"] = ["lrclib"]
    lrclib()
    add_item(lib, length=length)
    log = tmp_path / "lyrics.tsv"

    run_lyrics(lyrics, lib, "--log-file", str(log))
    assert not [r for r in requests_mock.request_history
                if r.url.startswith(lyrics.LRCLib.GET_URL)]
    assert TestLogFile.rows(log)[1][1] == "not_found"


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


@pytest.mark.parametrize("title, expected", [
    ("Lost Vagueness (Josh Wink's Deep dub)", {"josh wink deep"}),
    ("Lost Vagueness (Oliver Lieb Mix)", {"oliver lieb"}),
    ("Lost Vagueness (Oliver Lieb's main mix)", {"oliver lieb"}),
    ("Lost Vagueness [Oliver Lieb Mix]", {"oliver lieb"}),
    ("Funky Music - Dope Smugglaz Remix", {"dope smugglaz"}),
    ("Song (Rob Searle Main Mix Edit)", {"rob searle"}),
    # Generic mixes and versions name no remixer: no constraint.
    ("Song (Radio Mix)", set()),
    ("Song (Extended Mix) (2024 Remaster)", set()),
    ("Song (Original Mix)", set()),
    ('Song (7" Mix)', set()),
    ("Song (Radio Edit)", set()),
    ("Song (feat. Someone)", set()),
    ("Song (A Trance for The Saints)", set()),
    ("Song", set()),
])
def test_mix_names(lyrics, title, expected):
    assert lyrics.mix_names(title) == expected


@pytest.mark.parametrize("item, candidate, conflict", [
    # Another named mix: the 2026-11-23 sample's wrong matches.
    ("Lost Vagueness (Maverick Olsen mix)", "Lost Vagueness (Oliver Lieb Mix)", True),
    ("Lost Vagueness (Josh Wink's Deep dub)", "Lost Vagueness (Oliver Lieb Mix)", True),
    ("Funky Music (Monetshot Mix)", "Funky Music (Dope Smugglaz Remix)", True),
    # The same mix, named a bit differently.
    ("Lost Vagueness (Oliver Lieb's main mix)", "Lost Vagueness (Oliver Lieb Mix)", False),
    ("Song (Central club remix edit)", "Song (Central Club Remix)", False),
    # A remix may take the original song's lyrics, and the other way round.
    ("What Can You Do For Me (Klub Dub)", "What Can You Do For Me", False),
    ("Lost Vagueness", "Lost Vagueness [Oliver Lieb Mix]", False),
    # Generic versions never conflict.
    ("Song (Radio Mix)", "Song (Extended Mix)", False),
    ("Song (Maverick Olsen mix)", "Song (Radio Edit)", False),
])
def test_mix_conflict(lyrics, item, candidate, conflict):
    assert lyrics.mixes_conflict(item, candidate) is conflict


class TestRemixMatching:
    """A track naming a mix never takes another named mix's lyrics, also
    when the search without the brackets found it (2026-11-23 sample)."""

    def test_another_named_mix_is_rejected(
            self, lib, lyrics, lrclib, requests_mock):
        config["lyrics"]["sources"] = ["lrclib"]
        other = lrclib_entry(trackName="Lost Vagueness (Oliver Lieb Mix)")
        lrclib(other)
        # The mirror's /get, asked without the brackets, answers with the
        # other mix (how the sample's wrong matches came in).
        requests_mock.get(lyrics.LRCLib.GET_URL, json=other)
        item = add_item(lib, title="Lost Vagueness (Maverick Olsen mix)")

        run_lyrics(lyrics, lib, "-f")
        item.load()
        assert item.lyrics == ""

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_the_search_without_brackets_knows_the_mix(
            self, lib, lyrics, lrclib, threads):
        # A long title is close to its other mixes once the brackets are
        # gone: only the track's full title, not the searched one, says
        # which mix it is.
        config["lyrics"]["sources"] = ["lrclib"]
        long = "Take On the Theme From a Rather Long Film Title"
        lrclib(lrclib_entry(trackName=f"{long} (Oliver Lieb Mix)"))
        item = add_item(lib, title=f"{long} (Maverick Olsen mix)")

        run_lyrics(lyrics, lib, "-f", "-t", threads)
        item.load()
        assert item.lyrics == ""
        # Both search pairs were asked: with and without the brackets.
        assert len(lrclib.searches()) == 2

    def test_the_original_song_is_accepted(self, lib, lyrics, lrclib):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry(trackName="Lost Vagueness"))
        item = add_item(lib, title="Lost Vagueness (Maverick Olsen mix)")

        run_lyrics(lyrics, lib, "-f")
        item.load()
        assert item.lyrics == "plain"

    def test_the_same_mix_is_accepted(self, lib, lyrics, lrclib):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry(trackName="Lost Vagueness (Oliver Lieb Mix)"))
        item = add_item(lib, title="Lost Vagueness (Oliver Lieb's main mix)")

        run_lyrics(lyrics, lib, "-f", "-t", "2")
        item.load()
        assert item.lyrics == "plain"

    def test_the_rule_applies_to_every_source(self, lyrics):
        # lrcmux and the search sources go through mismatch / check_match.
        backend = lyrics.Backend.__new__(lyrics.Backend)
        backend.dist_thresh = 0.2
        long = "a song with a long enough title"
        with lyrics.track_title(f"{long} (Maverick Olsen mix)"):
            assert backend.mismatch(
                "artist", long, "artist", f"{long} (Oliver Lieb Mix)"
            ).endswith("(another mix)")
            assert backend.mismatch("artist", long, "artist", long) is None
        # Outside a track, the searched title is all there is.
        assert backend.mismatch(
            "artist", long, "artist", f"{long} (Oliver Lieb Mix)") is None
        assert lyrics.conflicts_with_track(
            f"{long} (Maverick Olsen mix)", f"{long} (Oliver Lieb Mix)")


class TestSyltOnRealFiles:
    """Lyrics stored without timestamps take a stale SYLT frame out of the file.

    mediafile 0.17's SYLT field cannot delete itself (its ``delete`` looks for
    the key ``SYLT``; mutagen's is ``SYLT::<lang>``), so writing
    ``synced_lyrics: None`` left another mix's synced lyrics in place under
    new plain ones (measured on real files 2026-11-23). An empty list goes
    through ``delall``.
    """

    SINE = (Path(__file__).resolve().parent.parent
            / "soularr" / "tests" / "fixtures" / "sine_10s_128k.mp3")

    @pytest.fixture
    def mp3(self, tmp_path):
        from mutagen.id3 import ID3, SYLT, USLT
        path = tmp_path / "track.mp3"
        shutil.copyfile(self.SINE, path)
        tags = ID3(path)
        tags.add(USLT(encoding=3, lang="eng", desc="",
                      text="[00:01.000] old mix"))
        tags.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="",
                      text=[("old mix", 1000)]))
        tags.save(path)
        return path

    @staticmethod
    def frames(path):
        from mutagen.id3 import ID3
        tags = ID3(path)
        return ([f.text for f in tags.getall("USLT")],
                [f.text for f in tags.getall("SYLT")])

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_plain_lyrics_remove_the_old_sylt(
            self, lib, lyrics, lrclib, mp3, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        config["lyrics"]["replace_synced"] = True
        lrclib(lrclib_entry(syncedLyrics=None))
        add_item(lib, path=os.fsencode(mp3), lyrics="[00:01.000] old mix")

        run_lyrics(lyrics, lib, "-f", "-w", "-t", threads)
        assert self.frames(mp3) == (["plain"], [])

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_a_miss_blanks_the_lyrics_and_removes_the_sylt(
            self, lib, lyrics, lrclib, mp3, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["fallback"] = ""
        lrclib()
        item = add_item(lib, path=os.fsencode(mp3),
                        lyrics="[00:01.000] old mix")

        run_lyrics(lyrics, lib, "-f", "-w", "-t", threads)
        item.load()
        assert item.lyrics == ""
        assert self.frames(mp3) == ([""], [])

    def test_a_miss_that_blanks_drops_the_old_source(
            self, lib, lyrics, lrclib):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["fallback"] = ""
        lrclib()
        item = add_item(lib, lyrics="wrong mix")
        item["lyrics_backend"] = "genius"
        item["lyrics_url"] = "https://genius.com/x"
        item.store()

        run_lyrics(lyrics, lib, "-f")
        item.load()
        assert item.lyrics == ""
        assert "lyrics_backend" not in item.keys(with_album=False)
        assert "lyrics_url" not in item.keys(with_album=False)

    def test_synced_lyrics_replace_the_sylt(self, lib, lyrics, lrclib, mp3):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        lrclib(lrclib_entry())
        add_item(lib, path=os.fsencode(mp3), lyrics="old plain")

        run_lyrics(lyrics, lib, "-f", "-w")
        assert self.frames(mp3) == (["[00:00.000] synced three digit"],
                                    [[("synced three digit", 0)]])

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_unchanged_synced_lyrics_get_their_missing_sylt(
            self, lib, lyrics, lrclib, tmp_path, threads):
        # Stock beets stored LRC text in USLT and never wrote SYLT: the same
        # text found again changed nothing, so the file never got its SYLT
        # (7 of 40 such tracks in the 2026-11-23 sample).
        from mutagen.id3 import ID3, USLT
        path = tmp_path / "stock.mp3"
        shutil.copyfile(self.SINE, path)
        tags = ID3(path)
        tags.add(USLT(encoding=3, lang="eng", desc="",
                      text="[00:00.000] synced three digit"))
        tags.save(path)
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        lrclib(lrclib_entry())
        add_item(lib, path=os.fsencode(path),
                 lyrics="[00:00.000] synced three digit")

        run_lyrics(lyrics, lib, "-f", "-w", "-t", threads)
        assert self.frames(path) == (["[00:00.000] synced three digit"],
                                     [[("synced three digit", 0)]])
        # Once it has one, the same answer leaves the file alone.
        before = path.stat().st_mtime_ns
        time.sleep(0.02)
        run_lyrics(lyrics, lib, "-f", "-w", "-t", threads)
        assert path.stat().st_mtime_ns == before

    def test_a_retried_write_of_plain_lyrics_removes_the_sylt(
            self, lib, lyrics, lrclib, mp3):
        config["lyrics"]["sources"] = ["lrclib"]
        item = add_item(lib, path=os.fsencode(mp3), lyrics="stored plain")
        item["lyrics_write_failed"] = True
        item.store()

        run_lyrics(lyrics, lib, "-w", "-t", "2")
        assert self.frames(mp3) == (["stored plain"], [])
        assert not lrclib.searches()


class TestConfigDefaults:
    """``lyrics.threads`` and ``lyrics.skip_file`` set what ``--threads`` and
    ``--skip-file`` default to; the flags still win."""

    @pytest.fixture
    def pools(self, lyrics, monkeypatch):
        """max_workers of every thread pool the command builds."""
        made = []
        real = lyrics.ThreadPoolExecutor

        def recording(*args, **kwargs):
            made.append(kwargs.get("max_workers"))
            return real(*args, **kwargs)

        monkeypatch.setattr(lyrics, "ThreadPoolExecutor", recording)
        return made

    def test_threads_from_config(self, lib, lyrics, lrclib, pools):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["threads"] = 3
        lrclib(lrclib_entry())
        item = add_item(lib)

        run_lyrics(lyrics, lib)
        item.load()
        assert item.lyrics == "plain"
        assert pools == [3]

    def test_threads_flag_overrides_config(self, lib, lyrics, lrclib, pools):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["threads"] = 3
        lrclib(lrclib_entry())
        add_item(lib)

        run_lyrics(lyrics, lib, "-t", "1")
        assert pools == []          # the sequential path builds no pool

    def test_threads_default_is_one(self, lib, lyrics, lrclib, pools):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        add_item(lib)

        run_lyrics(lyrics, lib)
        assert pools == []

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_skip_file_from_config(self, lib, lyrics, lrclib, tmp_path,
                                   threads):
        config["lyrics"]["sources"] = ["lrclib"]
        skips = tmp_path / "skips.txt"
        config["lyrics"]["skip_file"] = str(skips)
        lrclib()                    # nothing found
        item = add_item(lib)

        run_lyrics(lyrics, lib, "-t", threads)
        assert skips.read_text(encoding="utf-8").split() == [str(item.id)]

        # The next run reads it and asks the source nothing.
        before = len(lrclib.searches())
        run_lyrics(lyrics, lib, "-t", threads)
        assert len(lrclib.searches()) == before

    def test_skip_file_flag_overrides_config(self, lib, lyrics, lrclib,
                                             tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        configured = tmp_path / "configured.txt"
        flagged = tmp_path / "flagged.txt"
        config["lyrics"]["skip_file"] = str(configured)
        lrclib()
        item = add_item(lib)

        run_lyrics(lyrics, lib, "--skip-file", str(flagged))
        assert flagged.read_text(encoding="utf-8").split() == [str(item.id)]
        assert not configured.exists()

    def test_empty_skip_file_flag_ignores_the_configured_one(
            self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        skips = tmp_path / "skips.txt"
        config["lyrics"]["skip_file"] = str(skips)
        lrclib()
        item = add_item(lib)
        skips.write_text(f"{item.id}\n", encoding="utf-8")

        run_lyrics(lyrics, lib, "--skip-file", "")
        assert len(lrclib.searches()) == 1      # asked despite the entry
        assert skips.read_text(encoding="utf-8") == f"{item.id}\n"

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_a_failed_item_is_not_skipped(self, lib, lyrics, monkeypatch,
                                          tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        skips = tmp_path / "skips.txt"
        config["lyrics"]["skip_file"] = str(skips)

        def broken(*_):
            raise ValueError("bad JSON")

        monkeypatch.setattr(lyrics.LRCLib, "fetch", broken)
        add_item(lib)

        run_lyrics(lyrics, lib, "-t", threads)
        assert not skips.exists() or skips.read_text(encoding="utf-8") == ""


class TestLogFile:
    """``--log-file`` (or ``lyrics.log_file``) appends one tab-separated line
    per item the command handles: what happened and which source found it."""

    @staticmethod
    def rows(path):
        lines = path.read_text(encoding="utf-8").splitlines()
        return [line.split("\t") for line in lines]

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_found_and_not_found(self, lib, lyrics, requests_mock, tmp_path,
                                 threads):
        config["lyrics"]["sources"] = ["lrclib"]
        requests_mock.get(lyrics.LRCLib.GET_URL,
                          status_code=HTTPStatus.NOT_FOUND)
        requests_mock.get(lyrics.LRCLib.SEARCH_URL, json=[])
        requests_mock.get(lyrics.LRCLib.SEARCH_URL
                          + "?artist_name=artist&track_name=hit",
                          json=[lrclib_entry(id=7, trackName="hit")])
        hit = add_item(lib, title="hit", path=b"/music/a/01 hit.flac")
        miss = add_item(lib, title="miss", path=b"/music/a/02 miss.flac")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        header, *body = self.rows(log)
        assert header == lyrics.LOG_FILE_COLUMNS
        hit.load()                  # the stored path, as the plugin reads it
        miss.load()
        by_id = {row[3]: row for row in body}
        assert len(body) == 2
        _, status, source, _, path, url, detail = by_id[str(hit.id)]
        assert (status, source, path) == ("found", "lrclib",
                                          displayable_path(hit.path))
        assert url.endswith("/get/7")
        # What the source matched, to audit against the item's tags.
        assert detail == "matched artist - hit (950s)"
        assert by_id[str(miss.id)][1:3] == ["not_found", ""]
        assert by_id[str(miss.id)][4:] == [displayable_path(miss.path), "", ""]

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_a_source_error_is_failed_not_not_found(
            self, lib, lyrics, monkeypatch, tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]

        def broken(*_):
            raise ValueError("bad JSON")

        monkeypatch.setattr(lyrics.LRCLib, "fetch", broken)
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        row = self.rows(log)[1]
        assert row[1:3] == ["failed", ""]
        assert row[6] == "lrclib: bad JSON"

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_running_out_of_time_is_failed(
            self, lib, lyrics, monkeypatch, tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]

        def slow(*_):
            raise lyrics.ItemBudgetSpent("deadline")

        monkeypatch.setattr(lyrics.LRCLib, "fetch", slow)
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        row = self.rows(log)[1]
        assert row[1] == "failed"
        assert row[6] == "lrclib: out of time (30s)"

    def test_a_tag_write_error_is_failed_but_names_the_source(
            self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        item = add_item(lib, path=str(tmp_path / "missing.mp3").encode())
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-w", "--log-file", str(log))
        row = self.rows(log)[1]
        assert row[1:3] == ["failed", "lrclib"]
        assert row[6].startswith("matched artist - title (950s); tag write: ")
        item.load()
        assert item.lyrics == "plain"   # still stored in the library

    def test_from_config_appends_without_a_second_header(
            self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        log = tmp_path / "lyrics.tsv"
        config["lyrics"]["log_file"] = str(log)
        lrclib()
        add_item(lib)

        run_lyrics(lyrics, lib)
        run_lyrics(lyrics, lib)
        rows = self.rows(log)
        assert [r[1] for r in rows] == ["status", "not_found", "not_found"]

    def test_flag_overrides_config(self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        configured = tmp_path / "configured.tsv"
        flagged = tmp_path / "flagged.tsv"
        config["lyrics"]["log_file"] = str(configured)
        lrclib()
        add_item(lib)

        run_lyrics(lyrics, lib, "--log-file", str(flagged))
        assert len(self.rows(flagged)) == 2
        assert not configured.exists()

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_items_left_alone_are_logged_too(self, lib, lyrics, lrclib,
                                             tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        present = add_item(lib, title="plain", lyrics="already here")
        synced = add_item(lib, title="synced", lyrics="[00:01.500] synced")
        log = tmp_path / "lyrics.tsv"

        # Explicit query args: the default query only selects lyric-less items.
        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log),
                   "title:plain")
        # keep_synced only matters under --force; without it "present" wins.
        run_lyrics(lyrics, lib, "-t", threads, "-f", "--keep-synced",
                   "--log-file", str(log), "title:synced")
        by_id = {row[3]: row[1] for row in self.rows(log)[1:]}
        assert by_id == {str(present.id): "present",
                         str(synced.id): "kept_synced"}
        assert lrclib.searches() == []

    def test_instrumental(self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry(instrumental=True, syncedLyrics=None,
                            plainLyrics=None))
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "--log-file", str(log))
        assert self.rows(log)[1][1:3] == ["instrumental", "lrclib"]

    def test_a_failed_tag_write_is_retried_from_the_stored_lyrics(
            self, lib, lyrics, lrclib, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        item = add_item(lib)
        log = tmp_path / "lyrics.tsv"
        writes = []

        def write(self, *args, **kwargs):
            writes.append(kwargs.get("tags"))
            if len(writes) == 1:
                raise OSError("disk full")

        monkeypatch.setattr(Item, "write", write)

        run_lyrics(lyrics, lib, "-w", "--log-file", str(log))
        item.load()
        assert item.get("lyrics_write_failed") is True
        # Without -w nothing is owed: the item has lyrics, so it is not picked.
        run_lyrics(lyrics, lib, "--log-file", str(log))
        # With -w it is picked again and written without asking any source.
        run_lyrics(lyrics, lib, "-w", "--log-file", str(log))
        rows = self.rows(log)[1:]
        assert [r[1] for r in rows] == ["failed", "rewritten"]
        assert rows[0][6] == "matched artist - title (950s); tag write: disk full"
        assert rows[1][2] == "lrclib"
        assert len(lrclib.searches()) == 1
        assert len(writes) == 2
        item.load()
        assert "lyrics_write_failed" not in item
        # Done: the next -w run picks nothing.
        run_lyrics(lyrics, lib, "-w", "--log-file", str(log))
        assert len(self.rows(log)) == 3

    def test_a_forced_refetch_of_the_same_text_still_writes(
            self, lib, lyrics, lrclib, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        item = add_item(lib, lyrics="plain")
        item["lyrics_write_failed"] = True
        item.store()
        monkeypatch.setattr(Item, "write", lambda self, *a, **k: None)

        run_lyrics(lyrics, lib, "-w", "-f", "--log-file",
                   str(tmp_path / "l.tsv"), "artist:artist")
        item.load()
        assert "lyrics_write_failed" not in item

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_an_unexpected_error_fails_that_item_only(
            self, lib, lyrics, lrclib, monkeypatch, tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry(trackName="good"))
        real = lyrics.LyricsPlugin.get_lyrics

        def get_lyrics(self, artist, title, *args):
            if title == "bad":
                raise RuntimeError("boom")
            return real(self, artist, title, *args)

        monkeypatch.setattr(lyrics.LyricsPlugin, "get_lyrics", get_lyrics)
        bad = add_item(lib, title="bad")
        good = add_item(lib, title="good")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        by_id = {r[3]: r for r in self.rows(log)[1:]}
        assert by_id[str(bad.id)][1] == "failed"
        assert by_id[str(bad.id)][6] == "error: boom"
        assert by_id[str(good.id)][1] == "found"

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_an_error_applying_found_lyrics_fails_that_item_only(
            self, lib, lyrics, lrclib, monkeypatch, tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        real = lyrics.LyricsPlugin._apply_lyrics
        first = add_item(lib)
        second = add_item(lib)

        def apply(self, item, *args, **kwargs):
            if item.id == first.id:
                raise RuntimeError("store broke")
            return real(self, item, *args, **kwargs)

        monkeypatch.setattr(lyrics.LyricsPlugin, "_apply_lyrics", apply)
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        by_id = {r[3]: r for r in self.rows(log)[1:]}
        assert by_id[str(first.id)][1:3] == ["failed", "lrclib"]
        assert by_id[str(first.id)][6] == (
            "matched artist - title (950s); error: store broke")
        assert by_id[str(second.id)][1] == "found"

    def test_unsynced_lyrics_not_stored_over_synced_ones(
            self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        lrclib(lrclib_entry(syncedLyrics=None))
        item = add_item(lib, lyrics="[00:01.500] mine")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-f", "--log-file", str(log), "artist:artist")
        row = self.rows(log)[1]
        assert row[1:3] == ["kept_synced", "lrclib"]
        assert row[6] == ("matched artist - title (950s);"
                          " found unsynced lyrics; kept the synced ones")
        item.load()
        assert item.lyrics == "[00:01.500] mine"

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_replace_synced_stores_unsynced_lyrics_over_synced_ones(
            self, lib, lyrics, lrclib, tmp_path, threads):
        # The 2026-11 re-tag: synced lyrics from the stock plugin may belong
        # to another mix, so LRCLIB's plain text must win over them.
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        config["lyrics"]["replace_synced"] = True
        lrclib(lrclib_entry(syncedLyrics=None))
        item = add_item(lib, lyrics="[00:01.500] wrong mix")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-f", "-t", threads, "--log-file", str(log))
        assert self.rows(log)[1][1:3] == ["found", "lrclib"]
        item.load()
        assert item.lyrics == "plain"
        assert item.lyrics_backend == "lrclib"

    def test_replace_synced_still_prefers_synced_lyrics(
            self, lib, lyrics, lrclib):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["synced"] = True
        config["lyrics"]["replace_synced"] = True
        lrclib(lrclib_entry())
        item = add_item(lib, lyrics="old plain")

        run_lyrics(lyrics, lib, "-f")
        item.load()
        assert item.lyrics == "[00:00.000] synced three digit"

    def test_the_command_waits_out_the_cooldown_of_its_only_source(
            self, lib, lyrics, monkeypatch, tmp_path):
        # Failing the item instead failed the library: with the LRCLIB
        # mirror the only source, 16 threads failed ~150k items "cooling
        # down" per 300s pause (2026-10-07).
        config["lyrics"]["sources"] = ["lrclib"]
        threshold = lyrics.LyricsPlugin.BACKEND_ERROR_THRESHOLD
        monkeypatch.setattr(lyrics.LyricsPlugin, "BACKEND_COOLDOWN_SECONDS",
                            0.3)
        calls = itertools.count()

        def broken_then_fine(*_):
            if next(calls) < threshold:
                raise ValueError("bad JSON")

        monkeypatch.setattr(lyrics.LRCLib, "fetch", broken_then_fine)
        for n in range(threshold + 1):
            add_item(lib, title=f"t{n}")
        log = tmp_path / "lyrics.tsv"

        start = time.monotonic()
        run_lyrics(lyrics, lib, "--log-file", str(log))
        assert time.monotonic() - start >= 0.3
        rows = self.rows(log)[1:]
        assert [r[6] for r in rows] == ["lrclib: bad JSON"] * threshold + [""]
        assert rows[-1][1] == "not_found"

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_no_item_fails_while_every_source_cools_down(
            self, lib, lyrics, monkeypatch, tmp_path, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        trip(lyrics, monkeypatch, {"lrclib": 0.3})
        monkeypatch.setattr(lyrics.LRCLib, "fetch", lambda *_: None)
        for n in range(5):
            add_item(lib, title=f"t{n}")
        log = tmp_path / "lyrics.tsv"

        start = time.monotonic()
        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        assert time.monotonic() - start >= 0.3
        assert [r[1] for r in self.rows(log)[1:]] == ["not_found"] * 5

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_missing_only_keeps_a_query_to_the_items_without_lyrics(
            self, lib, lyrics, monkeypatch, tmp_path, threads):
        # A partition of the Genius backfill is an id range over the whole
        # library: without --missing-only every item in it that has lyrics
        # is logged "present", on every start.
        config["lyrics"]["sources"] = ["lrclib"]
        asked = []
        monkeypatch.setattr(lyrics.LRCLib, "fetch",
                            lambda self, artist, title, *_: asked.append(title))
        add_item(lib, title="has", lyrics="words")
        add_item(lib, title="empty")
        add_item(lib, title="outside")  # id 3: not in the query
        log = tmp_path / "lyrics.tsv"

        # Without it, the query's item with lyrics is logged present. (This
        # run first: the command stores its options in the shared config, so
        # a --missing-only run would carry over to the next one in-process.)
        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log),
                   "id:1..2")
        assert [r[1] for r in self.rows(log)[1:]] == ["present", "not_found"]

        asked.clear()
        run_lyrics(lyrics, lib, "-t", threads, "--missing-only",
                   "--log-file", str(log), "id:1..2")
        assert asked == ["empty"]
        assert [r[3] for r in self.rows(log)[3:]] == ["2"]

    @pytest.mark.parametrize("missing_only", [False, True])
    def test_a_query_reads_only_ids_never_whole_items(
            self, lib, lyrics, monkeypatch, tmp_path, missing_only):
        # A backfill partition is 240k items of 1.85M: lib.items() held them
        # all with every column and flexible attribute, 4.2 GB, and the
        # run hosts were OOM-killed (2026-11-24). An SQL-only query must
        # never build the matches as Items.
        config["lyrics"]["sources"] = ["lrclib"]
        monkeypatch.setattr(lyrics.LRCLib, "fetch", lambda *_: None)
        add_item(lib, title="has", lyrics="words")
        add_item(lib, title="empty")
        add_item(lib, title="outside")

        def no_fetch(*_a, **_k):
            raise AssertionError("lib.items() would load every match")

        monkeypatch.setattr(type(lib), "items", no_fetch)
        log = tmp_path / "lyrics.tsv"
        argv = ["--log-file", str(log), "id:1..2"]
        run_lyrics(lyrics, lib, *(["--missing-only"] if missing_only else []),
                   *argv)
        rows = [r[1:4:2] for r in self.rows(log)[1:]]
        if missing_only:
            assert rows == [["not_found", "2"]]
        else:
            assert rows == [["present", "1"], ["not_found", "2"]]

    def test_a_query_sql_alone_cannot_answer_still_runs(
            self, lib, lyrics, monkeypatch, tmp_path):
        # A flexible attribute has no column to put in a WHERE clause:
        # beets' own matching, as before.
        config["lyrics"]["sources"] = ["lrclib"]
        monkeypatch.setattr(lyrics.LRCLib, "fetch", lambda *_: None)
        tagged = add_item(lib, title="tagged")
        tagged["mood"] = "x"
        tagged.store()
        add_item(lib, title="other")
        log = tmp_path / "lyrics.tsv"
        run_lyrics(lyrics, lib, "--log-file", str(log), "mood:x")
        assert [r[3] for r in self.rows(log)[1:]] == ["1"]

    @pytest.mark.parametrize("parts, sql", [
        (["id:0..706979"], True),
        (["id:0..", "added:2026-10-09T15:32:03.."], True),
        (["artist:a"], True),
        (["mood:x"], False),          # flexible attribute
        (["artpath:x"], False),       # an albums column: needs the join
        (["label:x"], True),          # an items column of the same name
        (["album_id:1"], True),
    ])
    def test_item_query_clause(self, lib, lyrics, parts, sql):
        assert (lyrics.item_query_clause(parts) is not None) is sql

    def test_an_id_batch_is_looked_up_by_id_not_scanned(self, lib, lyrics):
        # The Genius backfill's write step: lyrics-gate.py batches of 500
        # `id:` terms joined by `,`. Production has an index on albumartist
        # (the first ORDER BY key), and SQLite walked it to skip the sort,
        # reading every row: ~265s and ~4.7 GB of a 6.5 GB library per
        # batch of ~850 items (measured 2026-11-28).
        add_item(lib, title="one")
        conn = sqlite3.connect(os.fsdecode(lib.path))
        try:
            conn.execute(
                "CREATE INDEX idx_items_albumartist ON items(albumartist)"
            )
            # Production's ANALYZE statistics, which the planner costs the
            # two plans by: a handful of test rows plans differently.
            conn.execute("ANALYZE")
            conn.execute("DELETE FROM sqlite_stat1")
            conn.execute(
                "INSERT INTO sqlite_stat1 VALUES"
                " ('items', 'idx_items_albumartist', '1267013 36')"
            )
            conn.commit()
            conn.execute("ANALYZE sqlite_schema")  # reload the statistics
            parts = []
            for n in range(500):
                parts += [","] if parts else []
                parts.append(f"id:{n * 3}" if n % 2 else
                             f"id:{n * 3}..{n * 3 + 1}")
            where, subvals = lyrics.item_query_clause(parts)
            plan = [row[3] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM items"
                f" WHERE {where} ORDER BY {lyrics.ITEM_ORDER}",
                subvals,
            )]
        finally:
            conn.close()
        assert not [p for p in plan if p.startswith("SCAN items")], plan

    @pytest.mark.parametrize("parts", [["id:abc"], ["title::["]])
    def test_an_invalid_query_is_beets_invalid_query_error(
            self, lib, lyrics, parts):
        # What beet's main() reports as "invalid query"; the bare
        # InvalidQueryArgumentValueError would print a traceback.
        from beets.dbcore.query import InvalidQueryError
        with pytest.raises(InvalidQueryError, match=parts[0].split(":")[0]):
            lyrics.item_query_clause(parts)

    def test_missing_only_with_write_keeps_items_owing_a_write(
            self, lib, lyrics, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        monkeypatch.setattr(lyrics.LRCLib, "fetch", lambda *_: None)
        monkeypatch.setattr(Item, "write", lambda self, *a, **k: None)
        owing = add_item(lib, lyrics="stored")
        owing["lyrics_write_failed"] = True
        owing.store()
        add_item(lib, lyrics="done")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-w", "--missing-only", "--log-file",
                   str(log), "id:1..2")
        assert [r[1:4] for r in self.rows(log)[1:]] == [
            ["rewritten", "", "1"]]

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_the_command_waits_while_its_only_source_paused_itself(
            self, lib, lyrics, monkeypatch, tmp_path, threads):
        # A Genius-only run (the backfill): Genius pausing itself for 10
        # minutes over a Cloudflare streak failed every item the threads
        # reached in the pause.
        config["lyrics"]["sources"] = ["genius"]
        config["lyrics"]["genius_api_key"] = "key"
        resume = time.monotonic() + 0.3
        monkeypatch.setattr(lyrics.Genius, "warm", lambda self: None)
        monkeypatch.setattr(lyrics.Genius, "paused_for",
                            lambda self: max(resume - time.monotonic(), 0.0))
        monkeypatch.setattr(lyrics.Genius, "fetch", lambda *_: None)
        for n in range(5):
            add_item(lib, title=f"t{n}")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        assert time.monotonic() >= resume
        assert [r[1] for r in self.rows(log)[1:]] == ["not_found"] * 5

    @pytest.mark.parametrize("threads", ["1", "2"])
    def test_wait_for_every_source_waits_out_one_paused_source(
            self, lib, lyrics, monkeypatch, tmp_path, threads):
        # The backfill's lrcmux + Genius: during a Genius pause lrcmux still
        # answers, and every track it missed would be failed, not skipped.
        config["lyrics"]["sources"] = ["lrcmux", "genius"]
        config["lyrics"]["genius_api_key"] = "key"
        config["lyrics"]["wait_for_every_source"] = True
        resume = time.monotonic() + 0.3
        monkeypatch.setattr(lyrics.Genius, "warm", lambda self: None)
        monkeypatch.setattr(lyrics.Genius, "paused_for",
                            lambda self: max(resume - time.monotonic(), 0.0))
        monkeypatch.setattr(lyrics.Genius, "fetch", lambda *_: None)
        monkeypatch.setattr(lyrics.LRCMux, "fetch", lambda *_: None)
        for n in range(3):
            add_item(lib, title=f"t{n}")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", threads, "--log-file", str(log))
        assert time.monotonic() >= resume
        assert [r[1] for r in self.rows(log)[1:]] == ["not_found"] * 3

    def test_a_paused_source_does_not_hold_up_one_that_answers(
            self, lib, lyrics, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib", "genius"]
        config["lyrics"]["genius_api_key"] = "key"
        monkeypatch.setattr(lyrics.Genius, "warm", lambda self: None)
        monkeypatch.setattr(lyrics.Genius, "paused_for", lambda self: 60.0)
        monkeypatch.setattr(lyrics.Genius, "fetch", lambda *_: None)
        monkeypatch.setattr(lyrics.LRCLib, "fetch", lambda *_: None)
        add_item(lib)

        start = time.monotonic()
        run_lyrics(lyrics, lib, "--log-file", str(tmp_path / "l.tsv"))
        assert time.monotonic() - start < 5

    def test_a_source_on_cooldown_is_failed_while_another_answers(
            self, lib, lyrics, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib", "lrcmux"]
        trip(lyrics, monkeypatch, {"lrclib": 60})
        monkeypatch.setattr(lyrics.LRCMux, "fetch", lambda *_: None)
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        start = time.monotonic()
        run_lyrics(lyrics, lib, "--log-file", str(log))
        assert time.monotonic() - start < 5
        assert self.rows(log)[1][6] == "lrclib: cooling down"

    def test_an_import_never_waits_for_a_source(self, lib, lyrics,
                                                monkeypatch):
        # Soularr kills an import at 900s; a 300s wait per track would.
        config["lyrics"]["sources"] = ["lrclib"]
        trip(lyrics, monkeypatch, {"lrclib": 60})
        plugin = lyrics.LyricsPlugin()
        start = time.monotonic()
        found, problems = plugin.find_lyrics_noting(add_item(lib))
        assert time.monotonic() - start < 5
        assert (found, problems) == (None, ["lrclib: cooling down"])

    def test_an_interrupt_ends_the_wait(self, lib, lyrics, monkeypatch):
        config["lyrics"]["sources"] = ["lrclib"]
        trip(lyrics, monkeypatch, {"lrclib": 60})
        monkeypatch.setattr(lyrics.LRCLib, "fetch", lambda *_: None)
        add_item(lib)
        add_item(lib)

        def interrupted(*args, **kwargs):
            time.sleep(0.2)  # the workers are waiting by now
            raise KeyboardInterrupt

        # Ctrl-C lands in the main thread's wait for results; shutting the
        # pool down then waits for the workers.
        monkeypatch.setattr(lyrics, "wait", interrupted)
        start = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            run_lyrics(lyrics, lib, "-t", "2")
        assert time.monotonic() - start < 5

    def test_running_out_of_time_between_sources(
            self, lib, lyrics, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib", "lrcmux"]
        config["lyrics"]["per_item_timeout"] = 0.1
        asked = []

        def slow(*_):
            time.sleep(0.2)

        monkeypatch.setattr(lyrics.LRCLib, "fetch", slow)
        monkeypatch.setattr(lyrics.LRCMux, "fetch",
                            lambda *a: asked.append(a))
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "--log-file", str(log))
        row = self.rows(log)[1]
        assert row[1] == "failed"
        assert row[6] == "out of time (0.1s) before lrcmux"
        assert asked == []

    def test_a_real_stalled_source_is_failed(self, lib, lyrics, trickler,
                                             tmp_path):
        # No mocks: LRCLib is a server that never finishes its answer, and
        # the per-track deadline cuts the connection.
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["lrclib"]["url"] = trickler
        config["lyrics"]["per_item_timeout"] = 0.5
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        start = time.monotonic()
        run_lyrics(lyrics, lib, "--log-file", str(log))
        assert time.monotonic() - start < 3
        row = self.rows(log)[1]
        assert row[1] == "failed"
        assert row[6] == "lrclib: out of time (0.5s)"

    def test_detail_masks_credentials_and_is_capped(
            self, lib, lyrics, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]

        def broken(*_):
            raise ValueError("via http://user:secret@rot:3128 " + "x" * 1000)

        monkeypatch.setattr(lyrics.LRCLib, "fetch", broken)
        add_item(lib)
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "--log-file", str(log))
        detail = self.rows(log)[1][6]
        assert "secret" not in detail and "user" not in detail
        assert detail.startswith("lrclib: via http://***@rot:3128 x")
        assert len(detail) == lyrics.LOG_DETAIL_MAX

    def test_tabs_and_newlines_in_a_path_stay_on_one_row(
            self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib()
        add_item(lib, path=b"/music/odd\tname\n.flac")
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "--log-file", str(log))
        rows = self.rows(log)
        assert len(rows) == 2 and len(rows[1]) == 7
        assert rows[1][4].endswith("odd name .flac")


class TestThreadedApply:
    """``beet lyrics -t N`` (N > 1) applies every result on the main thread,
    which capped a bulk run at 6.5 tracks/s on the music server (2026-10-06:
    88% busy, half of it writing tags, a quarter in one ``lib.get_item`` per
    item, twice). So items load in chunks, and tags are written on a pool.
    """

    @pytest.fixture
    def media(self, lyrics, monkeypatch):
        """The pooled file writes, recorded instead of touching files."""
        calls = []

        def write_media(path, tags, id3v23):
            calls.append((path, dict(tags), threading.current_thread()))

        monkeypatch.setattr(lyrics, "write_media", write_media)
        # Items here have no files; a written file's mtime is read back.
        monkeypatch.setattr(Item, "current_mtime", lambda self: 7.0)
        return calls

    def test_items_load_in_chunks_not_one_by_one(
            self, lib, lyrics, lrclib, monkeypatch):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        monkeypatch.setattr(lyrics.LyricsPlugin, "LOAD_CHUNK", 2)
        items = [add_item(lib) for _ in range(5)]
        gets = []
        real = Library.get_item
        monkeypatch.setattr(Library, "get_item",
                            lambda self, i: gets.append(i) or real(self, i))

        run_lyrics(lyrics, lib, "-t", "2")
        assert gets == []
        for item in items:
            item.load()
            assert item.lyrics == "plain"

    @pytest.mark.parametrize("fmt, label", [
        (None, "artist - album - title"),          # beets' default
        ("$title by $artist", "title by artist"),  # a custom one still works
    ])
    def test_item_labels_skip_the_album_lookup(
            self, lib, lyrics, lrclib, monkeypatch, fmt, label):
        """``str(item)`` builds the album's keys, a query per item: 54% of
        the main thread once loads and tag writes were fixed (2026-10-06)."""
        config["lyrics"]["sources"] = ["lrclib"]
        if fmt:
            config["format_item"] = fmt
        lrclib(lrclib_entry())
        lib.add_album([add_item(lib, album="album")])
        albums, said = [], []
        real = Library.get_album
        monkeypatch.setattr(Library, "get_album",
                            lambda self, i: albums.append(i) or real(self, i))
        monkeypatch.setattr(lyrics.LyricsPlugin, "info",
                            lambda self, msg, *a: said.append(msg.format(*a)))

        run_lyrics(lyrics, lib, "-t", "2")
        assert f"🟢 Found lyrics (lrclib): {label}" in said
        if fmt is None:
            assert albums == []

    def test_an_item_changed_during_its_fetch_is_reloaded(
            self, lib, lyrics, lrclib, media, monkeypatch):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        item = add_item(lib, path=b"/music/a.mp3")
        real = lyrics.LyricsPlugin.get_lyrics

        def get_lyrics(self, *args):
            # Another process (an import, `beet modify`) changes the item
            # and its file while this run is fetching for it.
            with sqlite3.connect(os.fsdecode(lib.path)) as conn:
                conn.execute("UPDATE items SET title = 'renamed', mtime = 9"
                             " WHERE id = ?", (item.id,))
            return real(self, *args)

        monkeypatch.setattr(lyrics.LyricsPlugin, "get_lyrics", get_lyrics)

        run_lyrics(lyrics, lib, "-t", "2", "-w")
        # The file gets the current tags, not the ones loaded before.
        (_, tags, _), = media
        assert (tags["title"], tags["lyrics"]) == ("renamed", "plain")
        item.load()
        assert (item.title, item.lyrics) == ("renamed", "plain")

    def test_tags_are_written_off_the_main_thread(
            self, lib, lyrics, lrclib, media):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        items = [add_item(lib, path=f"/music/{n}.mp3".encode())
                 for n in range(3)]

        run_lyrics(lyrics, lib, "-t", "2", "-w")
        # The same tags Item.write would write.
        item = lib.get_item(items[0].id)
        expected = {k: v for k, v in dict(item).items()
                    if k in item._media_fields}
        (tags,) = [t for p, t, _ in media if p == item.path]
        # [], not None: see TestSyltOnRealFiles.
        assert tags == {**expected, "synced_lyrics": []}
        for item in items:
            item.load()   # the path as beets normalised it
        assert sorted(path for path, _, _ in media) == sorted(
            i.path for i in items)
        assert all(tags["lyrics"] == "plain" for _, tags, _ in media)
        assert all(thread is not threading.main_thread()
                   for _, _, thread in media)
        for item in items:
            item.load()
            # Written, so nothing is owed, and the file's new mtime is kept.
            assert "lyrics_write_failed" not in item
            assert item.lyrics == "plain"

    def test_the_write_event_still_reaches_plugins(
            self, lib, lyrics, lrclib, media):
        """``zero`` and friends edit the tags in the ``write`` event."""
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        add_item(lib, path=b"/music/a.mp3", comments="secret")
        seen = []

        def on_write(item, path, tags):
            tags["comments"] = None
            seen.append("write")

        plugin = lyrics.LyricsPlugin
        real_init = plugin.__init__

        def init(self, *a, **k):
            real_init(self, *a, **k)
            self.register_listener("write", on_write)
            self.register_listener(
                "after_write", lambda item, path: seen.append("after_write"))

        try:
            plugin.__init__ = init
            run_lyrics(lyrics, lib, "-t", "2", "-w")
        finally:
            plugin.__init__ = real_init
        (_, tags, _), = media
        assert tags["comments"] is None
        assert seen == ["write", "after_write"]

    def test_a_failed_pooled_write_fails_that_item_only(
            self, lib, lyrics, lrclib, media, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        bad = add_item(lib, path=b"/music/bad.mp3")
        good = add_item(lib, path=b"/music/good.mp3")
        recorded = lyrics.write_media

        def write_media(path, tags, id3v23):
            if path.endswith(b"bad.mp3"):
                raise OSError("disk full")
            recorded(path, tags, id3v23)

        monkeypatch.setattr(lyrics, "write_media", write_media)
        log, errors, skips = (tmp_path / n for n in ("l.tsv", "e.log", "s"))

        run_lyrics(lyrics, lib, "-t", "2", "-w", "--log-file", str(log),
                   "-e", str(errors), "--skip-file", str(skips))
        by_id = {r[3]: r for r in TestLogFile.rows(log)[1:]}
        assert by_id[str(bad.id)][1:3] == ["failed", "lrclib"]
        assert by_id[str(bad.id)][6] == (
            "matched artist - title (950s); tag write: disk full")
        assert by_id[str(good.id)][1] == "found"
        (error,) = errors.read_text(encoding="utf-8").splitlines()
        assert error.split("\t")[0].endswith("bad.mp3")
        assert skips.read_text(encoding="utf-8") == ""
        bad.load()
        good.load()
        assert bad.get("lyrics_write_failed") is True
        assert "lyrics_write_failed" not in good
        assert bad.lyrics == good.lyrics == "plain"

    def test_a_missing_file_fails_through_the_real_writer(
            self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        item = add_item(lib, path=str(tmp_path / "missing.mp3").encode())
        log = tmp_path / "lyrics.tsv"

        run_lyrics(lyrics, lib, "-t", "2", "-w", "--log-file", str(log))
        row = TestLogFile.rows(log)[1]
        assert row[1:3] == ["failed", "lrclib"]
        assert row[6].startswith("matched artist - title (950s); tag write: ")
        item.load()
        assert item.get("lyrics_write_failed") is True

    def test_stored_lyrics_always_carry_the_owed_write(
            self, lib, lyrics, lrclib, monkeypatch):
        """A crash between the store and the file write must leave the item
        for the next ``-w`` run: it has lyrics, so only the flag picks it."""
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib(lrclib_entry())
        monkeypatch.setattr(lyrics.LyricsPlugin, "COMMIT_INTERVAL", 0.0)
        monkeypatch.setattr(Item, "current_mtime", lambda self: 7.0)
        items = [add_item(lib, path=f"/music/{n}.mp3".encode())
                 for n in range(3)]
        committed = []

        def write_media(path, tags, id3v23):
            time.sleep(0.3)   # the main thread commits meanwhile
            with sqlite3.connect(os.fsdecode(lib.path)) as conn:
                committed.extend(conn.execute(
                    "SELECT i.lyrics, a.value FROM items i"
                    " LEFT JOIN item_attributes a ON a.entity_id = i.id"
                    " AND a.key = 'lyrics_write_failed'"
                    # beets stores the raw path, normalising it on load.
                    " WHERE CAST(i.path AS TEXT) LIKE '%' || ?",
                    (os.path.basename(os.fsdecode(path)),)))

        monkeypatch.setattr(lyrics, "write_media", write_media)

        run_lyrics(lyrics, lib, "-t", "2", "-w")
        assert any(text == "plain" for text, _ in committed)
        assert all(flag is not None for text, flag in committed if text)
        for item in items:
            item.load()
            assert "lyrics_write_failed" not in item


@pytest.mark.parametrize("journal, expect", [
    ("wal", (1, 10000)),        # synchronous=NORMAL, a 40 MB checkpoint
    ("delete", (2, 1000)),      # untouched: NORMAL can corrupt a rollback DB
])
def test_commits_skip_the_fsync_in_wal_mode(lib, lyrics, lrclib, journal,
                                            expect):
    """Commits were half of a bulk run's main thread on the server's HDDs
    (2026-10-06); in WAL mode each one fsynced and every 4 MB checkpointed
    random pages."""
    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry())
    add_item(lib)
    lib._connection().execute(f"PRAGMA journal_mode={journal}")

    run_lyrics(lyrics, lib, "-t", "2")
    conn = lib._connection()
    assert (conn.execute("PRAGMA synchronous").fetchone()[0],
            conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]) == expect


class _ImportTask:
    def __init__(self, items):
        self.items = items

    def imported_items(self):
        return self.items


def run_import_stage(lyrics, *items):
    """The plugin's import stage over one task, as `beet import` runs it."""
    plugin = register(lyrics.LyricsPlugin())
    (stage,) = plugin.import_stages
    stage(None, _ImportTask(list(items)))


class TestImportLog:
    """``lyrics.log_file`` also gets a row per track fetched at import, the
    same columns, its detail starting "at import"."""

    rows = staticmethod(TestLogFile.rows)

    def test_found_and_not_found(self, lib, lyrics, requests_mock, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        log = tmp_path / "lyrics.tsv"
        config["lyrics"]["log_file"] = str(log)
        requests_mock.get(lyrics.LRCLib.GET_URL,
                          status_code=HTTPStatus.NOT_FOUND)
        requests_mock.get(lyrics.LRCLib.SEARCH_URL, json=[])
        requests_mock.get(lyrics.LRCLib.SEARCH_URL
                          + "?artist_name=artist&track_name=hit",
                          json=[lrclib_entry(id=7, trackName="hit")])
        hit = add_item(lib, title="hit", path=b"/music/a/01 hit.flac")
        miss = add_item(lib, title="miss", path=b"/music/a/02 miss.flac")

        run_import_stage(lyrics, hit, miss)
        header, *body = self.rows(log)
        assert header == lyrics.LOG_FILE_COLUMNS
        by_id = {row[3]: row for row in body}
        assert len(body) == 2
        _, status, source, _, path, url, detail = by_id[str(hit.id)]
        assert (status, source, path) == ("found", "lrclib",
                                          displayable_path(hit.path))
        assert url.endswith("/get/7")
        assert detail == "at import; matched artist - hit (950s)"
        assert by_id[str(miss.id)][1:3] == ["not_found", ""]
        assert by_id[str(miss.id)][6] == "at import"

    def test_appends_to_a_bulk_runs_log(self, lib, lyrics, lrclib, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        log = tmp_path / "lyrics.tsv"
        config["lyrics"]["log_file"] = str(log)
        lrclib()
        add_item(lib, title="old")

        run_lyrics(lyrics, lib)
        run_import_stage(lyrics, add_item(lib, title="new"))
        assert [(r[1], r[6]) for r in self.rows(log)] == [
            ("status", "detail"), ("not_found", ""),
            ("not_found", "at import")]

    def test_a_source_error_is_failed(self, lib, lyrics, monkeypatch,
                                      tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        log = tmp_path / "lyrics.tsv"
        config["lyrics"]["log_file"] = str(log)

        def broken(*_):
            raise ValueError("bad JSON")

        monkeypatch.setattr(lyrics.LRCLib, "fetch", broken)
        run_import_stage(lyrics, add_item(lib))
        row = self.rows(log)[1]
        assert row[1:3] == ["failed", ""]
        assert row[6] == "at import; lrclib: bad JSON"

    def test_tracks_left_alone_are_logged_too(self, lib, lyrics, lrclib,
                                              tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        log = tmp_path / "lyrics.tsv"
        config["lyrics"]["log_file"] = str(log)
        lrclib(lrclib_entry())
        tagged = add_item(lib, lyrics="from the file's tags")

        run_import_stage(lyrics, tagged)
        assert self.rows(log)[1][1] == "present"
        assert lrclib.searches() == []

    def test_an_unexpected_error_is_logged_and_still_raised(
            self, lib, lyrics, monkeypatch, tmp_path):
        config["lyrics"]["sources"] = ["lrclib"]
        log = tmp_path / "lyrics.tsv"
        config["lyrics"]["log_file"] = str(log)

        def boom(*_):
            raise RuntimeError("boom")

        monkeypatch.setattr(lyrics.LyricsPlugin, "get_lyrics", boom)
        with pytest.raises(RuntimeError):
            run_import_stage(lyrics, add_item(lib))
        row = self.rows(log)[1]
        assert row[1] == "failed"
        assert row[6] == "at import; error: boom"

    def test_no_log_file_writes_nothing(self, lib, lyrics, lrclib, tmp_path,
                                        monkeypatch):
        config["lyrics"]["sources"] = ["lrclib"]
        lrclib()
        monkeypatch.chdir(tmp_path)
        run_import_stage(lyrics, add_item(lib))
        assert list(tmp_path.glob("*.tsv")) == []


@pytest.mark.parametrize("threads", ["1", "2"])
class TestLRCLibURL:
    """``lrclib.url`` points the backend at another LRCLIB, e.g. a local
    mirror served from LRCLIB's database dump."""

    MIRROR = "http://mirror.test:3300/api"

    def test_configured_url_is_queried(self, lib, lyrics, requests_mock,
                                       threads):
        config["lyrics"]["sources"] = ["lrclib"]
        # A trailing slash must not double up in the request path.
        config["lyrics"]["lrclib"]["url"] = f"{self.MIRROR}/"
        requests_mock.get(f"{self.MIRROR}/search", json=[lrclib_entry()])
        item = add_item(lib)

        run_lyrics(lyrics, lib, "-t", threads)
        item.load()
        assert (item.lyrics, item.lyrics_backend) == ("plain", "lrclib")
        assert item.lyrics_url == f"{self.MIRROR}/get/1"
        assert all(r.url.startswith(f"{self.MIRROR}/search?")
                   for r in requests_mock.request_history)

    def test_get_fallback_uses_configured_url(self, lib, lyrics,
                                              requests_mock, threads):
        config["lyrics"]["sources"] = ["lrclib"]
        config["lyrics"]["lrclib"]["url"] = self.MIRROR
        requests_mock.get(f"{self.MIRROR}/search", json=[])
        requests_mock.get(f"{self.MIRROR}/get", json=lrclib_entry())
        item = add_item(lib)

        run_lyrics(lyrics, lib, "-t", threads)
        item.load()
        assert item.lyrics == "plain"
        assert [r.path for r in requests_mock.request_history] == [
            "/api/search", "/api/get"]


def lrcmux_json(artist="artist", title="title", duration=DURATION,
                lines=None, instrumental=None, source="kugou"):
    """An lrcmux ``format=json`` answer (schema of lrcmux v1.7.0)."""
    if lines is None:
        lines = [{"text": "first", "start": 1000, "end": 2000},
                 {"text": "", "start": 61500, "end": 62000},
                 {"text": "second", "start": 62340, "end": 63000}]
    meta = {"source": {"id": source, "name": source, "url": "https://x"},
            "level": "line" if lines and "start" in lines[0] else "none"}
    if instrumental is not None:
        meta["instrumental"] = instrumental
    return {"track": {"artist": artist, "title": title, "album": "alb",
                      "duration": duration, "isrc": "X", "cover": {}},
            "meta": meta, "lines": lines}


@pytest.mark.parametrize("threads", ["1", "2"])
class TestLRCMux:
    """lrcmux resolves the query to a track first (it fixes typos, picks a
    version); its JSON names that track, so it is checked like any other
    source's answer before it is stored."""

    URL = "https://api.lrcmux.dev/get"

    def run(self, lyrics, lib, requests_mock, threads, answer, *argv, **item):
        config["lyrics"]["sources"] = ["lrcmux"]
        if isinstance(answer, int):
            requests_mock.get(self.URL, status_code=answer)
        else:
            requests_mock.get(self.URL, json=answer)
        stored = add_item(lib, **item)
        run_lyrics(lyrics, lib, "-t", threads, *argv)
        stored.load()
        return stored

    def test_fetches_with_config(self, lib, lyrics, requests_mock, threads):
        config["lyrics"]["synced"] = True
        config["lyrics"]["lrcmux"]["sources"] = ["a", "b"]
        item = self.run(lyrics, lib, requests_mock, threads, lrcmux_json(),
                        album="alb")
        assert item.lyrics == "[00:01.00] first\n[01:01.50]\n[01:02.34] second"
        assert item.lyrics_backend == "lrcmux"
        (req,) = requests_mock.request_history
        assert req.qs["format"] == ["json"]
        assert req.qs["level"] == ["line"]
        assert req.qs["sources"] == ["a,b"]
        assert req.qs["album"] == ["alb"]

    def test_plain_lines_are_lrcmux_txt(self, lib, lyrics, requests_mock,
                                        threads):
        answer = lrcmux_json(lines=[{"text": "one"}, {"text": ""},
                                    {"text": "two"}])
        item = self.run(lyrics, lib, requests_mock, threads, answer)
        assert item.lyrics == "one\n\ntwo"
        assert requests_mock.request_history[0].qs["level"] == ["none"]

    def test_unsynced_wanted_drops_the_times(self, lib, lyrics,
                                             requests_mock, threads):
        item = self.run(lyrics, lib, requests_mock, threads, lrcmux_json())
        assert item.lyrics == "first\n\nsecond"

    @pytest.mark.parametrize("track", [
        {"artist": "someone else"},
        {"title": "another song"},
        {"duration": DURATION * 1.2},          # a different version
        {"title": "title (Instrumental)"},     # never the song itself
    ])
    def test_another_track_is_not_stored(self, lib, lyrics, requests_mock,
                                         threads, track):
        item = self.run(lyrics, lib, requests_mock, threads,
                        lrcmux_json(**track))
        assert item.lyrics == ""

    def test_a_duet_resolved_to_its_main_artist(self, lib, lyrics,
                                                requests_mock, threads):
        # Measured: "Elton John & Kiki Dee" comes back as "Elton John".
        answer = lrcmux_json(artist="Elton John", title="Song")
        item = self.run(lyrics, lib, requests_mock, threads, answer,
                        artist="Elton John & Kiki Dee", title="Song")
        assert item.lyrics == "first\n\nsecond"
        assert len(requests_mock.request_history) == 1

    def test_instrumental_is_not_trusted_alone(self, lib, lyrics,
                                               requests_mock, threads):
        # It said Sigur Rós' "Hoppípolla" is instrumental: the next source
        # gets asked instead of the marker being stored for good.
        answer = lrcmux_json(lines=[], instrumental=True)
        item = self.run(lyrics, lib, requests_mock, threads, answer)
        assert item.lyrics == ""

    def test_instrumental_version_takes_the_flag(self, lib, lyrics,
                                                 requests_mock, threads):
        title = "title (Instrumental)"
        answer = lrcmux_json(title=title, lines=[], instrumental=True)
        item = self.run(lyrics, lib, requests_mock, threads, answer,
                        title=title)
        assert item.lyrics == "[Instrumental]"

    def test_instrumental_version_never_takes_lyrics(self, lib, lyrics,
                                                     requests_mock, threads):
        title = "title (Instrumental)"
        item = self.run(lyrics, lib, requests_mock, threads,
                        lrcmux_json(title=title), title=title)
        assert item.lyrics == ""

    def test_kugou_instrumental_text_is_not_lyrics(self, lib, lyrics,
                                                   requests_mock, threads):
        answer = lrcmux_json(lines=[{"text": "纯音乐，请欣赏"}])
        item = self.run(lyrics, lib, requests_mock, threads, answer)
        assert item.lyrics == ""

    def test_the_log_names_the_match_and_provider(
            self, lib, lyrics, requests_mock, tmp_path, threads):
        log = tmp_path / "l.tsv"
        self.run(lyrics, lib, requests_mock, threads,
                 lrcmux_json(artist="Artist", duration=951),
                 "--log-file", str(log))
        row = log.read_text(encoding="utf-8").splitlines()[1].split("\t")
        assert row[1:3] == ["found", "lrcmux"]
        assert row[6] == "matched Artist - title (951s) via kugou"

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
#: The origin answers the next BUSY[0] requests (any exit) with 503 and
#: Retry-After: BUSY_AFTER[0], as LRCLIB does when it sheds load.
BUSY = [0]
BUSY_AFTER = ["1"]


#: How long a trickling response keeps going before the server gives up. Long
#: enough that a client without a deadline visibly overruns the budget, short
#: enough that a regression fails in seconds instead of hanging the suite.
TRICKLE_FOR = 6.0


def trickle(handler):
    """Answer with a byte every 0.2s, so no read ever times out.

    ``/head`` trickles header lines (the status line is complete, the header
    block never ends); anything else sends full headers and trickles the body.
    """
    end = time.monotonic() + TRICKLE_FOR
    try:
        if handler.path.endswith("/head"):
            handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
            line = b"X-Slow: 1\r\n"
        else:
            handler.send_response(200)
            handler.send_header("Content-Length", "100000")
            handler.end_headers()
            line = b"x"
        while time.monotonic() < end:
            handler.wfile.write(line)
            handler.wfile.flush()
            time.sleep(0.2)
    except OSError:
        pass  # the client hung up: what a deadline should do
    handler.close_connection = True


class _Origin(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        exit_id = PORT_TO_EXIT.get(self.client_address[1], 0)
        LOG.append((exit_id, self.path))
        if self.path.startswith("/trickle"):
            return trickle(self)
        retry_after = None
        if BUSY[0] > 0:
            BUSY[0] -= 1
            body, status, retry_after = b"busy", 503, BUSY_AFTER[0]
        elif exit_id in BLOCKED:
            body, status = b"slow down", BLOCK_STATUS[0]
            if status == 429:
                retry_after = "30"
        else:
            body, status = json.dumps({"exit": exit_id}).encode(), 200
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if retry_after is not None:
            self.send_header("Retry-After", retry_after)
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
        # The origin is an IPv4 HTTPServer, named ORIGIN_HOST so that the
        # client sends it through the proxy (a local name would bypass it).
        # Dialled by name, "localhost" would also resolve to ::1 first, and
        # on Windows a refused loopback connect takes ~2s before the IPv4
        # fallback. The client still verifies TLS against the name; only
        # this hop is by address.
        if host in (ORIGIN_HOST, "localhost"):
            host = "127.0.0.1"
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


#: The stub origin's name: public-looking, so it goes through the proxy.
#: It is only ever resolved by the stub proxy.
ORIGIN_HOST = "origin.test"


@pytest.fixture(scope="module")
def rotator(tmp_path_factory):
    trustme = pytest.importorskip("trustme", reason="needs trustme")
    ca = trustme.CA()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert(ORIGIN_HOST).configure_cert(ctx)
    origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Origin)
    origin.socket = ctx.wrap_socket(origin.socket, server_side=True)
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    for server in (origin, proxy):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    bundle = tmp_path_factory.mktemp("ca") / "ca.pem"
    ca.cert_pem.write_to_path(str(bundle))
    yield (f"https://{ORIGIN_HOST}:{origin.server_port}",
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
        BUSY[:] = [0]
        BUSY_AFTER[:] = ["1"]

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

    def test_exhausted_retries_use_distinct_exits(
        self, lib, lyrics, rotator, monkeypatch
    ):
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        # Which exits the retries use is the claim, not how long urllib3
        # backs off between them (0s + 1s + 2s at backoff_factor=0.5).
        monkeypatch.setattr(lyrics.RotatingRetry, "get_backoff_time",
                            lambda self: 0)
        BLOCKED.update(range(1, 100_000))
        with pytest.raises(requests.exceptions.RetryError):
            backend.get_json(f"{origin}/always")
        exits = [e for e, p in LOG if p == "/always"]
        assert len(exits) == 4 and len(set(exits)) == 4, exits

    def test_a_trickling_response_stops_at_the_track_budget(
        self, lib, lyrics, rotator
    ):
        # The production shape: TLS inside a CONNECT tunnel. Each byte resets
        # the read timeout, so only a deadline on the whole request ends it.
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        start = time.monotonic()
        with item_budget(lyrics, 0.5), pytest.raises(lyrics.ItemBudgetSpent):
            backend.get_text(f"{origin}/trickle")
        assert time.monotonic() - start < 2.5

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

    # lrclib.net sheds load: 503 + Retry-After: 1, for every exit alike
    # (measured 2026-10-01, 1% to 34% of requests by the hour). Rotating
    # without waiting made 4 tries in ~3s, and 9 of 2,030 tracks failed.

    def test_a_busy_server_is_waited_out_on_the_same_exit(
        self, lib, lyrics, rotator
    ):
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        backend.get_json(f"{origin}/warm")
        connects = len(CONNECTS)
        BUSY[0] = 2

        start = time.monotonic()
        assert backend.get_json(f"{origin}/busy")["exit"] == CONNECTS[-1]
        assert time.monotonic() - start >= 2.0  # Retry-After: 1, twice
        assert len(CONNECTS) == connects       # the connection was kept
        assert [p for _, p in LOG].count("/busy") == 3

    def test_busy_answers_do_not_use_up_the_retries(
        self, lib, lyrics, rotator, monkeypatch
    ):
        origin, proxy, ca = rotator
        monkeypatch.setattr(lyrics.CappedRetry, "BUSY_SPREAD", 0)
        BUSY_AFTER[0] = "0"
        backend = self.backend(lyrics, proxy, ca)
        busy = lyrics.CappedRetry.BUSY_RETRIES + 3   # more than ``total``
        BUSY[0] = busy
        assert "exit" in backend.get_json(f"{origin}/busy")
        assert [p for _, p in LOG].count("/busy") == busy + 1

        # Still bounded: busy retries, then the 3 of ``total``.
        BUSY[0] = 1000
        with pytest.raises(requests.exceptions.RetryError):
            backend.get_json(f"{origin}/always-busy")
        assert [p for _, p in LOG].count("/always-busy") == (
            1 + lyrics.CappedRetry.BUSY_RETRIES + 3)

    def test_a_busy_wait_stops_at_the_track_budget(
        self, lib, lyrics, rotator
    ):
        origin, proxy, ca = rotator
        backend = self.backend(lyrics, proxy, ca)
        BUSY[0] = 1000
        BUSY_AFTER[0] = "30"
        start = time.monotonic()
        with item_budget(lyrics, 0.5), pytest.raises(lyrics.ItemBudgetSpent):
            backend.get_json(f"{origin}/busy")
        assert time.monotonic() - start < 2.5


def test_no_proxy_means_direct_and_retry_after_honoured(lib, lyrics):
    plugin = lyrics.LyricsPlugin()
    session = lyrics.LRCLib(plugin.config, plugin._log).session
    assert session.proxies == {}
    retry = session.get_adapter("https://x").max_retries
    assert type(retry) is lyrics.CappedRetry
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


# ---------------------------------------------------------------------------
# Genius: telling the three limits apart, and what the fetch loop does
# ---------------------------------------------------------------------------
#
# Measured against genius.com and the rotator on 2026-09-19 (see
# docs/handoff-2026-09-16-genius-cloudflare-challenge.md §5): a Cloudflare
# challenge per exit IP, a Cloudflare 1015 per-IP ban, and a per-KEY daily
# quota. The responses below reproduce the headers and bodies seen there.


def genius_response(status, url, headers=None, body=b""):
    r = requests.Response()
    r.status_code = status
    r.url = url
    r.headers.update(headers or {})
    r._content = body
    return r


QUOTA_BODY = (
    b'{"meta":{"status":429,"message":"API rate limit exceeded. You have'
    b" made 26814 requests (limit: 10000) in the last 1 day. Try again in"
    b" 2099-09-20 17:23:51 UTC or contact api@genius.com for higher"
    b' limits."}}'
)


class TestGeniusClassification:
    def test_cloudflare_challenge(self, lyrics):
        exc = lyrics.GeniusBlocked.from_response(genius_response(
            403, "https://genius.com/api/search/multi?q=x",
            {"cf-mitigated": "challenge", "content-type": "text/html"}))
        assert (exc.kind, exc.host, exc.retry_after) == ("challenge", "genius.com", None)

    @pytest.mark.parametrize("host", ["genius.com", "api.genius.com"])
    def test_cloudflare_1015_ban_on_either_host(self, lyrics, host):
        exc = lyrics.GeniusBlocked.from_response(genius_response(
            429, f"https://{host}/x",
            {"server": "cloudflare", "content-type": "text/html; charset=UTF-8",
             "Retry-After": "3600"},
            b"<!doctype html>... Error 1015 ... You are being rate limited"))
        assert (exc.kind, exc.retry_after) == ("ip_ban", 3600.0)

    def test_key_quota_uses_the_reset_header(self, lyrics):
        exc = lyrics.GeniusBlocked.from_response(genius_response(
            429, "https://api.genius.com/songs/1",
            {"server": "cloudflare", "content-type": "application/json; charset=utf-8",
             "X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "76747"},
            QUOTA_BODY))
        assert (exc.kind, exc.retry_after) == ("key_quota", 76747.0)

    def test_key_quota_falls_back_to_the_message(self, lyrics):
        exc = lyrics.GeniusBlocked.from_response(genius_response(
            429, "https://api.genius.com/songs/1",
            {"content-type": "application/json"}, QUOTA_BODY))
        assert exc.kind == "key_quota"
        assert exc.retry_after > 24 * 3600  # 2099: far in the future, but parsed

    def test_the_backend_never_rests_a_key_for_an_ip_ban(self, lib, lyrics):
        # The defect this replaces: an api.genius.com 429 was always a KEY
        # rate limit, so a 1015 rested every key it touched for an hour.
        g = make_genius(lyrics)
        ban = lyrics.GeniusBlocked(429, "api.genius.com", 3600.0, "ip_ban")
        quota = lyrics.GeniusBlocked(429, "api.genius.com", 60.0, "key_quota")
        assert g._classify_error(ban) == "ip_ban"
        assert g._classify_error(quota) == "rate_limited"


class FakeSession:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


class FakeSong:
    artist = "artist"
    title = "title"
    url = "https://genius.com/x"
    lyrics = "la la la"


SONG = FakeSong()


class FakeGeniusClient:
    """Stands in for a lyricsgenius client: ``search_song`` pops the next
    scripted outcome (an exception to raise, or a song to return)."""

    def __init__(self, name, outcomes=()):
        self.name = name
        self.outcomes = list(outcomes)
        self.calls = 0
        self.kwargs = []
        self._session = FakeSession()

    def search_song(self, title, artist, **kwargs):
        self.calls += 1
        self.kwargs.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else SONG
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_genius(lyrics, clients=(), proxied=True, **cfg):
    config["lyrics"]["genius_proxy"] = "http://rotator:3128" if proxied else None
    for key, value in cfg.items():
        config["lyrics"][key] = value
    plugin = lyrics.LyricsPlugin()
    g = lyrics.Genius(plugin.config, plugin._log)
    g.__dict__["genius_available"] = True  # no lyricsgenius, no network
    g._genius_clients = list(clients)
    return g


def in_thread(fn, *args):
    """Run ``fn`` on a fresh thread (a new thread id) and return its result,
    or the exception it raised."""
    out = []

    def run():
        try:
            out.append(fn(*args))
        except Exception as exc:
            out.append(exc)

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return out[0]


def outcome(fn, *args):
    """``fn(*args)``, or the exception it raised."""
    try:
        return fn(*args)
    except Exception as exc:
        return exc


def challenge(lyrics):
    return lyrics.GeniusBlocked(403, "genius.com", None, "challenge")


def unavailable(lyrics, result, why=""):
    """Genius said it could not ask (not "no lyrics"), and why."""
    return isinstance(result, lyrics.SourceUnavailable) and why in str(result)


class TestGeniusPausedFor:
    def test_not_paused(self, lib, lyrics):
        g = make_genius(lyrics, [FakeGeniusClient("a")])
        assert g.paused_for() == 0.0

    def test_while_every_exit_is_blocked(self, lib, lyrics):
        g = make_genius(lyrics, [FakeGeniusClient("a")])
        g._block_all(challenge(lyrics), 600)
        assert 590 < g.paused_for() <= 600

    def test_while_every_key_is_rate_limited_until_the_soonest(self, lib, lyrics):
        a, b = FakeGeniusClient("a"), FakeGeniusClient("b")
        g = make_genius(lyrics, [a, b])
        now = time.monotonic()
        g._client_cooldown = {id(a): now + 100, id(b): now + 50}
        assert 40 < g.paused_for() <= 50

    def test_one_usable_key_is_enough(self, lib, lyrics):
        a, b = FakeGeniusClient("a"), FakeGeniusClient("b")
        g = make_genius(lyrics, [a, b])
        g._client_cooldown = {id(a): time.monotonic() + 100}
        assert g.paused_for() == 0.0

    def test_no_key_is_not_a_pause(self, lib, lyrics):
        # Unusable for good: a wait would never end.
        assert make_genius(lyrics, []).paused_for() == 0.0


class TestGeniusFetch:
    def test_challenge_rotates_the_connection_on_the_same_key(self, lib, lyrics):
        c = FakeGeniusClient("a", [challenge(lyrics)] * 3)
        other = FakeGeniusClient("b")
        g = make_genius(lyrics, [c, other])

        assert g.fetch("artist", "title").text == "la la la"
        assert (c.calls, c._session.closed) == (4, 3)  # 3 new connections
        assert other.calls == 0  # the key was never the problem
        assert g._client_cooldown == {}

    def test_rotation_budget_then_skip_only_this_item(self, lib, lyrics):
        c = FakeGeniusClient("a", [challenge(lyrics)] * 50)
        g = make_genius(lyrics, [c], genius_rotations=4)

        # Not "no lyrics": Genius was never really asked.
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "Cloudflare challenge on 5 exits in a row")
        assert c.calls == 5  # 1 + 4 rotations
        assert g._blocked_until == 0.0  # no Genius-wide pause for one item

    def test_a_run_of_skipped_items_pauses_genius(self, lib, lyrics):
        # One item per thread, so no single thread reaches its own give-up:
        # this is "every exit refuses", not "the good exits are taken".
        c = FakeGeniusClient("a", [challenge(lyrics)] * 500)
        g = make_genius(lyrics, [c], genius_rotations=1)
        for _ in range(g.EXHAUSTED_STREAK - 1):
            assert unavailable(lyrics, in_thread(g.fetch, "artist", "title"))
        assert g._blocked_until == 0.0
        assert unavailable(lyrics, in_thread(g.fetch, "artist", "title"))
        assert g._blocked_until > time.monotonic() + g.STREAK_PAUSE_SECONDS - 5

    def test_a_success_resets_the_streak(self, lib, lyrics):
        blocked_item = [challenge(lyrics)] * 2  # 1 + 1 rotation
        c = FakeGeniusClient("a", blocked_item * 4 + [SONG] + blocked_item * 4)
        g = make_genius(lyrics, [c], genius_rotations=1)
        for _ in range(4):
            assert unavailable(lyrics, in_thread(g.fetch, "artist", "title"))
        assert in_thread(g.fetch, "artist", "title").text == "la la la"
        for _ in range(4):
            assert unavailable(lyrics, in_thread(g.fetch, "artist", "title"))
        assert g._blocked_until == 0.0  # 4 + 4, never 5 in a row

    def test_a_thread_that_keeps_failing_takes_itself_off_genius(
        self, lib, lyrics
    ):
        # The measured failure: the exits that pass are held by other threads,
        # so this thread's rotations only ever reach challenged exits.
        c = FakeGeniusClient("a", [challenge(lyrics)] * 500)
        g = make_genius(lyrics, [c], genius_rotations=2)
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))
        assert c.calls == 3
        # 2nd in a row: gives up
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "Cloudflare challenge on 3 exits in a row")
        assert c.calls == 6
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "paused on this thread")
        assert c.calls == 7  # one try, no rotations
        paused = g._thread_paused_until[threading.get_ident()] - time.monotonic()
        assert g.THREAD_PAUSE_SECONDS - 5 < paused <= g.THREAD_PAUSE_SECONDS
        assert g._blocked_until == 0.0  # Genius as a whole carries on
        # Failed tries while paused are not more give-ups.
        for _ in range(g.EXHAUSTED_STREAK):
            outcome(g.fetch, "artist", "title")
        assert g._blocked_until == 0.0
        assert g._exhausted_streak == 2

    def test_a_paused_thread_resumes_when_genius_answers(self, lib, lyrics):
        blocked_item = [challenge(lyrics)] * 2  # 1 + 1 rotation
        c = FakeGeniusClient("a", blocked_item * 2 + [SONG, challenge(lyrics),
                                                      SONG])
        g = make_genius(lyrics, [c], genius_rotations=1)
        for _ in range(g.THREAD_GIVE_UP_STREAK):
            outcome(g.fetch, "artist", "title")
        assert g._thread_paused_until  # paused...
        assert g.fetch("artist", "title").text == "la la la"
        assert g._thread_paused_until == {}  # ...and back
        # Rotating again: a challenge is retried on another exit.
        assert g.fetch("artist", "title").text == "la la la"
        assert c.calls == 7

    def test_other_threads_carry_on(self, lib, lyrics):
        bad = FakeGeniusClient("bad", [challenge(lyrics)] * 500)
        good = FakeGeniusClient("good")
        g = make_genius(lyrics, [bad, good], genius_rotations=1)
        g._genius_counter = itertools.count(0)  # this thread takes "bad"
        for _ in range(g.THREAD_GIVE_UP_STREAK):
            outcome(g.fetch, "artist", "title")
        assert in_thread(g.fetch, "artist", "title").text == "la la la"

    def test_one_success_resets_the_thread_streak(self, lib, lyrics):
        blocked_item = [challenge(lyrics)] * 2  # 1 + 1 rotation
        c = FakeGeniusClient("a", blocked_item + [SONG] + blocked_item)
        g = make_genius(lyrics, [c], genius_rotations=1)
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))
        assert g.fetch("artist", "title").text == "la la la"
        # 1 in a row again, not 2
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))
        assert g._thread_paused_until == {}

    def test_ip_ban_rotates_and_never_rests_the_key(self, lib, lyrics):
        ban = lyrics.GeniusBlocked(429, "api.genius.com", 3600.0, "ip_ban")
        c = FakeGeniusClient("a", [ban])
        g = make_genius(lyrics, [c])
        assert g.fetch("artist", "title").text == "la la la"
        assert (c.calls, c._session.closed) == (2, 1)
        assert g._client_cooldown == {}

    def test_key_quota_rests_that_key_until_reset_and_moves_on(self, lib, lyrics):
        quota = lyrics.GeniusBlocked(429, "api.genius.com", 76747.0, "key_quota")
        a = FakeGeniusClient("a", [quota])
        b = FakeGeniusClient("b")
        g = make_genius(lyrics, [a, b])

        assert g.fetch("artist", "title").text == "la la la"
        assert a._session.closed == 0  # the connection was fine
        rest = g._client_cooldown[id(a)] - time.monotonic()
        assert 76700 < rest <= 76747
        assert b.calls == 1

    def test_a_thread_keeps_its_key(self, lib, lyrics):
        clients = [FakeGeniusClient(n) for n in "abcd"]
        g = make_genius(lyrics, clients)
        for _ in range(5):
            g.fetch("artist", "title")
        assert sorted(c.calls for c in clients) == [0, 0, 0, 5]

    def test_a_thread_does_not_take_another_threads_key(self, lib, lyrics):
        clients = [FakeGeniusClient(n) for n in "ab"]
        g = make_genius(lyrics, clients)
        picked = {}

        def pick(name):
            # Point round-robin at clients[0] every time, so only ownership
            # can steer the second thread away from the first one's key.
            g._genius_counter = itertools.count(0)
            picked[name] = g._next_genius()[0].name

        for name in ("t1", "t2"):
            t = threading.Thread(target=pick, args=(name,))
            t.start()
            t.join()
        assert picked == {"t1": "a", "t2": "b"}

    def test_unproxied_challenge_pauses_genius(self, lib, lyrics):
        c = FakeGeniusClient("a", [challenge(lyrics)])
        g = make_genius(lyrics, [c], proxied=False)
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "paused for another 10m")
        assert c.calls == 1 and c._session.closed == 0
        assert g._blocked_until > time.monotonic() + g.CHALLENGE_PAUSE_SECONDS - 5

    def test_unproxied_ban_pauses_for_its_retry_after(self, lib, lyrics):
        ban = lyrics.GeniusBlocked(429, "genius.com", 3600.0, "ip_ban")
        g = make_genius(lyrics, [FakeGeniusClient("a", [ban])], proxied=False)
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))
        assert g._blocked_until > time.monotonic() + 3590

    def test_searches_spend_no_key_quota(self, lib, lyrics):
        # The full info is an api.genius.com call: the only one that counts
        # against a key's 10,000 a day. The search hit has all we use.
        c = FakeGeniusClient("a")
        g = make_genius(lyrics, [c])
        g.fetch("artist", "title")
        assert c.kwargs == [{"get_full_info": False}]

    def test_an_instrumental_version_asks_nothing(self, lib, lyrics):
        c = FakeGeniusClient("a")
        g = make_genius(lyrics, [c])
        assert g.fetch("artist", "title (Instrumental)") is None
        assert c.calls == 0

    def test_another_song_is_no_match(self, lib, lyrics):
        class Other(FakeSong):
            title = "title (Instrumental)"

        g = make_genius(lyrics, [FakeGeniusClient("a", [Other()])])
        assert g.fetch("artist", "title") is None

    def test_a_duet_credited_to_its_main_artist(self, lib, lyrics):
        g = make_genius(lyrics, [FakeGeniusClient("a")])
        found = g.fetch("artist & guest", "title")
        assert found.text == "la la la"
        assert found.match == "artist - title"

    def test_every_try_erroring_is_an_error_not_a_miss(self, lib, lyrics):
        # An error for the circuit breaker, and the track is "failed", not
        # "not_found": Genius never said it has no lyrics.
        reset = requests.exceptions.ConnectionError("proxy down")
        clients = [FakeGeniusClient(n, [reset] * 2) for n in "ab"]
        g = make_genius(lyrics, clients)
        assert outcome(g.fetch, "artist", "title") is reset
        assert sum(c.calls for c in clients) == 2  # one try per key

    def test_every_key_resting_is_unavailable(self, lib, lyrics):
        quota = lyrics.GeniusBlocked(429, "api.genius.com", 76747.0,
                                     "key_quota")
        g = make_genius(lyrics, [FakeGeniusClient("a", [quota])])
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))
        # The next track does not even try.
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "paused for another 21.3h")

    def test_no_valid_key_left_is_unavailable(self, lib, lyrics):
        bad = AssertionError("Unexpected response status code: 401.")
        g = make_genius(lyrics, [FakeGeniusClient("a", [bad])])
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "no valid API key left")
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))

    def test_without_lyricsgenius_it_is_unavailable(self, lib, lyrics):
        g = make_genius(lyrics)
        g.__dict__["genius_available"] = False
        g._unavailable = "lyricsgenius is not installed"
        assert unavailable(lyrics, outcome(g.fetch, "artist", "title"),
                           "lyricsgenius is not installed")


def test_a_key_is_retired_when_the_api_says_none_left(lib, lyrics):
    c = FakeGeniusClient("a")
    g = make_genius(lyrics, [c])
    g._on_response(c, genius_response(
        200, "https://api.genius.com/songs/1",
        {"X-Ratelimit-Remaining": "12", "X-Ratelimit-Reset": "5000"}))
    assert g._client_cooldown == {}
    g._on_response(c, genius_response(
        200, "https://api.genius.com/songs/1",
        {"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "5000"}))
    assert 4990 < g._client_cooldown[id(c)] - time.monotonic() <= 5000


def test_the_hook_raises_classified_blocks(lib, lyrics):
    c = FakeGeniusClient("a")
    g = make_genius(lyrics, [c])
    with pytest.raises(lyrics.GeniusBlocked) as info:
        g._on_response(c, genius_response(
            403, "https://genius.com/x", {"cf-mitigated": "challenge"}))
    assert info.value.kind == "challenge"


# ---------------------------------------------------------------------------
# Genius through real lyricsgenius, against a local stand-in for genius.com
# ---------------------------------------------------------------------------
#
# The tests above script lyricsgenius' search_song. These run the real one
# (search, hit selection, page scrape) so its behaviour on error pages is
# covered: it never checks a lyrics page's status, and a page without lyrics
# reads as "this song has no lyrics".

GENIUS_SITE: dict[str, tuple[int, str, str]] = {}  # path -> status, type, body
GENIUS_ASKED: list[str] = []  # every path requested, in order


class _GeniusSite(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        GENIUS_ASKED.append(path)
        status, ctype, body = GENIUS_SITE.get(path, (404, "text/html", "nope"))
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def genius_site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GeniusSite)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


def genius_hit(title="title", artist="artist", path="artist-title-lyrics"):
    return {
        "id": 1, "title": title, "primary_artist": {"name": artist},
        "url": f"https://genius.com/{path}", "path": f"/{path}",
        "lyrics_state": "complete", "instrumental": False,
    }


def serve_genius(page_status=200, page_body=None, hit=None):
    hit = hit or genius_hit()
    GENIUS_SITE.clear()
    GENIUS_ASKED.clear()
    GENIUS_SITE["/api/search/multi"] = (200, "application/json", json.dumps({
        "meta": {"status": 200},
        "response": {"sections": [
            {"type": "song", "hits": [{"index": "song", "type": "song",
                                       "result": hit}]}]},
    }))
    # lyricsgenius' second try when nothing in the multi search matched.
    GENIUS_SITE["/api/search"] = (200, "application/json", json.dumps({
        "meta": {"status": 200},
        "response": {"hits": [{"index": "song", "type": "song",
                               "result": hit}]},
    }))
    if page_body is None:
        page_body = ('<html><body><div data-lyrics-container="true">'
                     "[Verse 1]<br/>first line<br/>second line</div>"
                     "</body></html>")
    GENIUS_SITE["/" + hit["path"].lstrip("/")] = (page_status, "text/html",
                                                  page_body)


def real_genius(lyrics, site, n_keys=1):
    pytest.importorskip("lyricsgenius")
    g = make_genius(lyrics, proxied=False)
    g._genius_clients = [g._make_client(f"{k}" * 64) for k in range(n_keys)]
    for client in g._genius_clients:
        client.PUBLIC_API_ROOT = f"{site}api/"
        client.WEB_ROOT = site
    return g


class TestDirectGeniusPace:
    """Direct, every client leaves from one IP: one pace for all of them, so
    threads overlap lrcmux's ~1.6 s answers instead of multiplying Genius
    requests (a backfill host ran 0.3 tracks/s on one thread, 2026-11-24)."""

    @staticmethod
    def adapter(client):
        return client._session.get_adapter("https://genius.com/")

    def test_direct_clients_share_one_pace(self, lib, lyrics):
        pytest.importorskip("lyricsgenius")
        g = make_genius(lyrics, proxied=False)
        a, b = g._make_client("a" * 64), g._make_client("b" * 64)
        assert self.adapter(a) is self.adapter(b)

    def test_proxied_clients_keep_one_pace_each(self, lib, lyrics):
        # One client = one connection = one exit IP behind the proxy.
        pytest.importorskip("lyricsgenius")
        g = make_genius(lyrics, proxied=True)
        a, b = g._make_client("a" * 64), g._make_client("b" * 64)
        assert self.adapter(a) is not self.adapter(b)

    def test_two_threads_on_two_keys_stay_one_interval_apart(
            self, lib, lyrics, genius_site, monkeypatch):
        serve_genius()
        config["lyrics"]["genius_min_interval"] = 0.3
        g = real_genius(lyrics, genius_site, n_keys=2)
        stamps = []
        lock = threading.Lock()
        # Below the pace: when each request really leaves.
        real_send = requests.adapters.HTTPAdapter.send

        def stamped(self, request, *a, **k):
            with lock:
                stamps.append(time.monotonic())
            return real_send(self, request, *a, **k)

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", stamped)
        found = []
        threads = [
            threading.Thread(
                target=lambda: found.append(g.fetch("artist", "title")))
            for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(found) == 2 and all(found)
        # Both threads' clients were different keys ...
        assert len({id(c) for c in g._genius_clients}) == 2
        # ... yet the host's IP saw one request per interval.
        assert len(stamps) == 4  # two searches, two pages
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        assert min(gaps) >= 0.28


class TestRealLyricsgenius:
    def test_a_rejected_hit_costs_no_lyrics_page(self, lib, lyrics,
                                                 genius_site):
        # search_song fetched the page of whatever it picked, and the fork
        # rejected the pick only then: on the backfill most picks are
        # rejected, a paced request each (0.3 tracks/s, 2026-11-24).
        serve_genius(hit=genius_hit(title="another song entirely",
                                    artist="someone else"))
        assert real_genius(lyrics, genius_site).fetch("artist", "title") is None
        assert GENIUS_ASKED == ["/api/search/multi"]

    def test_an_accepted_hit_costs_its_search_and_its_page(
            self, lib, lyrics, genius_site):
        serve_genius()
        found = real_genius(lyrics, genius_site).fetch("artist", "title")
        assert found.text == "first line\nsecond line"
        assert GENIUS_ASKED == ["/api/search/multi", "/artist-title-lyrics"]

    def test_the_second_search_runs_only_without_a_song_in_the_first(
            self, lib, lyrics, genius_site):
        serve_genius()
        GENIUS_SITE["/api/search/multi"] = (200, "application/json", json.dumps(
            {"meta": {"status": 200}, "response": {"sections": [
                {"type": "song", "hits": []}]}}))
        found = real_genius(lyrics, genius_site).fetch("artist", "title")
        assert found.text == "first line\nsecond line"
        assert GENIUS_ASKED == ["/api/search/multi", "/api/search",
                                "/artist-title-lyrics"]

    def test_lyrics_are_scraped_and_cleaned(self, lib, lyrics, genius_site):
        serve_genius()
        found = real_genius(lyrics, genius_site).fetch("artist", "title")
        assert found.text == "first line\nsecond line"
        assert found.url == "https://genius.com/artist-title-lyrics"
        assert found.match == "artist - title"

    @pytest.mark.parametrize("status", [500, 502, 503, 520])
    def test_an_error_page_is_an_error_not_a_miss(self, lib, lyrics,
                                                   genius_site, status):
        # lyricsgenius returned None ("no lyrics") for any page it could not
        # find lyrics in, so the track went to the skip file for good.
        serve_genius(page_status=status, page_body="<html>Bad gateway</html>")
        g = real_genius(lyrics, genius_site, n_keys=2)
        result = outcome(g.fetch, "artist", "title")
        assert isinstance(result, lyrics.GeniusHTTPError), result
        assert f"HTTP {status}" in str(result)

    def test_a_missing_page_is_a_miss(self, lib, lyrics, genius_site):
        serve_genius(page_status=404, page_body="<html>Not found</html>")
        assert real_genius(lyrics, genius_site).fetch("artist", "title") is None

    def test_an_error_page_makes_the_track_failed(self, lib, lyrics,
                                                  genius_site):
        serve_genius(page_status=502, page_body="<html>Bad gateway</html>")
        plugin = lyrics.LyricsPlugin()
        plugin.__dict__["backends"] = [real_genius(lyrics, genius_site)]
        item = Item(artist="artist", title="title", album="", length=100)
        found, problems = plugin.find_lyrics_noting(item)
        assert found is None
        assert problems == ["genius: HTTP 502 from 127.0.0.1"]

    def test_another_artists_song_is_no_match(self, lib, lyrics, genius_site):
        serve_genius(hit=genius_hit(artist="someone else"))
        assert real_genius(lyrics, genius_site).fetch("artist", "title") is None


def test_each_client_connection_is_paced(lib, lyrics):
    pytest.importorskip("lyricsgenius")
    g = make_genius(lyrics, genius_min_interval=0.5)
    client = g._make_client("k" * 64)
    adapter = client._session.get_adapter("https://genius.com/")
    assert isinstance(adapter, lyrics.RateLimitAdapter)
    assert adapter.rate_limit == 0.5


# ---------------------------------------------------------------------------
# Bounding the time a track can cost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("proxied", [False, True])
def test_a_retry_after_is_capped(lib, lyrics, proxied):
    # urllib3 sleeps Retry-After in full, so an hour-long one would park the
    # thread inside one request -- inside an import Soularr kills at 900s.
    if proxied:
        config["lyrics"]["proxy"] = "http://rotator:3128"
    plugin = lyrics.LyricsPlugin()
    retry = lyrics.LRCLib(plugin.config, plugin._log).session.get_adapter(
        "https://x").max_retries
    response = genius_response(429, "https://lrclib.net/x", {"Retry-After": "3600"})
    assert retry.get_retry_after(response) == lyrics.CappedRetry.RETRY_AFTER_CAP
    short = genius_response(429, "https://lrclib.net/x", {"Retry-After": "5"})
    assert retry.get_retry_after(short) == 5
    assert retry.get_retry_after(genius_response(429, "https://lrclib.net/x")) is None


class SlowBackend:
    """A source that takes `delay` seconds and finds nothing."""

    name = "slow"

    def __init__(self, delay, log=None):
        self.delay = delay
        self.calls = 0

    def fetch(self, artist, title, *args):
        self.calls += 1
        time.sleep(self.delay)
        return None

    def warm(self):
        pass


def plugin_with(lyrics, backends, **cfg):
    for key, value in cfg.items():
        config["lyrics"][key] = value
    plugin = lyrics.LyricsPlugin()
    plugin.__dict__["backends"] = list(backends)
    for b in backends:
        type(b).name = b.name  # backends are looked up by class attribute
    return plugin


def test_a_track_stops_at_its_budget(lib, lyrics):
    first, second = SlowBackend(0.15), SlowBackend(0.15)
    plugin = plugin_with(lyrics, [first, second], per_item_timeout=0.05)
    with plugin.item_budget():
        assert plugin.get_lyrics("artist", "title", "album", 100) is None
    assert (first.calls, second.calls) == (1, 0)  # no time left for the second


def test_the_budget_also_stops_further_search_candidates(lib, lyrics):
    backend = SlowBackend(0.15)
    plugin = plugin_with(lyrics, [backend], per_item_timeout=0.05)
    item = Item(artist="A feat. B", title="T (Live) [Explicit]", album="al", length=100)
    assert len(list(lyrics.unique_search_candidates(lyrics.search_pairs(item)))) > 1
    assert plugin.find_lyrics(item) is None
    assert backend.calls == 1  # not once per candidate


def test_zero_disables_the_budget(lib, lyrics):
    first, second = SlowBackend(0.05), SlowBackend(0.05)
    plugin = plugin_with(lyrics, [first, second], per_item_timeout=0)
    with plugin.item_budget():
        plugin.get_lyrics("artist", "title", "album", 100)
    assert (first.calls, second.calls) == (1, 1)


def test_the_budget_is_per_thread(lib, lyrics):
    backend = SlowBackend(0.0)
    plugin = plugin_with(lyrics, [backend], per_item_timeout=30)
    with plugin.item_budget():
        inner = []
        t = threading.Thread(target=lambda: inner.append(plugin._budget_spent()))
        t.start()
        t.join()
    assert inner == [False]  # another worker's deadline is not this thread's


@contextmanager
def item_budget(lyrics, seconds):
    """Run the body as one track with ``seconds`` of lyrics budget."""
    config["lyrics"]["per_item_timeout"] = seconds
    with lyrics.LyricsPlugin().item_budget():
        yield


class _Trickle(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        trickle(self)


@pytest.fixture(scope="module")
def trickler():
    """A plain-HTTP server whose every response trickles (see ``trickle``)."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Trickle)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize("phase", ["head", "body"])
def test_a_trickling_response_stops_at_the_track_budget(
    lib, lyrics, trickler, phase
):
    plugin = lyrics.LyricsPlugin()
    backend = lyrics.LRCLib(plugin.config, plugin._log)
    start = time.monotonic()
    with item_budget(lyrics, 0.5), pytest.raises(lyrics.ItemBudgetSpent):
        backend.get_text(f"{trickler}/{phase}")
    assert time.monotonic() - start < 2.5


def test_a_request_after_the_budget_is_never_sent(lib, lyrics, trickler):
    plugin = lyrics.LyricsPlugin()
    backend = lyrics.LRCLib(plugin.config, plugin._log)
    with item_budget(lyrics, 0.01):
        time.sleep(0.05)
        start = time.monotonic()
        with pytest.raises(lyrics.ItemBudgetSpent):
            backend.get_text(f"{trickler}/body")
    assert time.monotonic() - start < 0.5


def test_without_a_budget_requests_are_untouched(lib, lyrics, requests_mock):
    # Outside a track (or with per_item_timeout: 0) nothing is cut short.
    requests_mock.get("https://lrclib.net/x", text="ok")
    plugin = lyrics.LyricsPlugin()
    assert lyrics.LRCLib(plugin.config, plugin._log).get_text(
        "https://lrclib.net/x") == "ok"


def test_a_genius_client_connection_stops_at_the_track_budget(
    lib, lyrics, trickler
):
    pytest.importorskip("lyricsgenius")
    client = make_genius(lyrics, proxied=False)._make_client("k" * 64)
    start = time.monotonic()
    with item_budget(lyrics, 0.5), pytest.raises(requests.exceptions.Timeout):
        client._session.get(f"{trickler}/body", timeout=15)
    assert time.monotonic() - start < 2.5


def test_running_out_of_time_is_not_the_sources_fault(lib, lyrics):
    # The budget a source runs out of may have been spent by the sources
    # before it; parking it for that would punish the wrong one.
    class OutOfTime(SlowBackend):
        name = "late"

        def fetch(self, *args):
            self.calls += 1
            raise lyrics.ItemBudgetSpent("out of time")

    late = OutOfTime(0)
    plugin = plugin_with(lyrics, [late])
    for _ in range(plugin.BACKEND_ERROR_THRESHOLD + 1):
        assert plugin.get_lyrics("artist", "title", "album", 100) is None
    assert late.calls == plugin.BACKEND_ERROR_THRESHOLD + 1
    assert not plugin._backend_on_cooldown("late")


class SlowGeniusClient(FakeGeniusClient):
    """A Genius client whose every search takes ``delay`` seconds first."""

    def __init__(self, name, outcomes=(), delay=0.1):
        super().__init__(name, outcomes)
        self.delay = delay

    def search_song(self, title, artist, **kwargs):
        time.sleep(self.delay)
        return super().search_song(title, artist, **kwargs)


class TestGeniusBudget:
    def test_rotations_stop_at_the_track_budget(self, lib, lyrics):
        c = SlowGeniusClient("a", [challenge(lyrics)] * 50)
        g = make_genius(lyrics, [c], genius_rotations=40)
        with item_budget(lyrics, 0.25), pytest.raises(lyrics.ItemBudgetSpent):
            g.fetch("artist", "title")
        assert c.calls <= 4  # ~0.25s / 0.1s, not 1 + 40

    def test_a_track_cut_short_is_not_a_failed_item(self, lib, lyrics):
        # It never tried all its exits, so it says nothing about whether
        # Genius is refusing them: no streak, no pause.
        c = SlowGeniusClient("a", [challenge(lyrics)] * 500)
        g = make_genius(lyrics, [c], genius_rotations=40)
        for _ in range(g.EXHAUSTED_STREAK + g.THREAD_GIVE_UP_STREAK):
            with item_budget(lyrics, 0.15):
                assert isinstance(outcome(g.fetch, "artist", "title"),
                                  lyrics.ItemBudgetSpent)
        assert g._exhausted_streak == 0
        assert g._thread_paused_until == {}
        assert g._blocked_until == 0.0

    def test_no_other_key_after_the_budget(self, lib, lyrics):
        # lyricsgenius re-raises a request the deadline cut as a plain
        # Timeout; it is still the track's time that ran out.
        slow = SlowGeniusClient(
            "slow", [requests.exceptions.Timeout("Request timed out")],
            delay=0.3)
        other = FakeGeniusClient("other")
        g = make_genius(lyrics, [slow, other])
        g._genius_counter = itertools.count(0)  # this thread takes "slow"
        with item_budget(lyrics, 0.2), pytest.raises(lyrics.ItemBudgetSpent):
            g.fetch("artist", "title")
        assert other.calls == 0

    def test_never_waits_for_a_key_past_the_budget(self, lib, lyrics):
        c = FakeGeniusClient("a")
        g = make_genius(lyrics, [c])
        g._client_cooldown[id(c)] = time.monotonic() + 3  # all keys resting
        start = time.monotonic()
        with item_budget(lyrics, 0.2):
            assert unavailable(lyrics, outcome(g.fetch, "artist", "title"))
        assert time.monotonic() - start < 1
        assert c.calls == 0


def test_langdetect_is_loaded_before_the_workers_start(lib, lyrics, lrclib,
                                                      monkeypatch):
    # beets' Lyrics runs langdetect on the worker threads; its lazy profile
    # loading is not thread-safe (threads starting together got English
    # tagged "AF", or no language). The run loads it on the main thread.
    import types

    calls = []
    pkg = types.ModuleType("langdetect")
    factory = types.ModuleType("langdetect.detector_factory")
    factory.init_factory = lambda: calls.append(threading.current_thread())
    pkg.detector_factory = factory
    monkeypatch.setitem(sys.modules, "langdetect", pkg)
    monkeypatch.setitem(sys.modules, "langdetect.detector_factory", factory)
    monkeypatch.setattr(lyrics.LyricsPlugin, "get_lyrics",
                        lambda self, *a: calls.append("fetch"))
    config["lyrics"]["sources"] = ["lrclib"]
    add_item(lib)

    run_lyrics(lyrics, lib, "-t", "2")
    assert calls == [threading.main_thread(), "fetch"]


def test_a_dead_source_is_parked_after_three_tracks(lib, lyrics):
    plugin = lyrics.LyricsPlugin()
    assert plugin.BACKEND_ERROR_THRESHOLD == 3
    for _ in range(plugin.BACKEND_ERROR_THRESHOLD):
        assert not plugin._backend_on_cooldown("lrclib")
        plugin._record_backend_result("lrclib", failed=True)
    assert plugin._backend_on_cooldown("lrclib")


# ---------------------------------------------------------------------------
# Accuracy guards: wrong lyrics are the hardest thing to unwind later
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("title, expected", [
    ("Dynamite (Instrumental)", True),
    ("Dynamite - Instrumental", True),
    ("Blueming (Inst.)", True),
    ("Song (Inst)", True),
    ("Song [Off Vocal]", True),
    ("Song (off-vocal ver.)", True),
    ("Song (TV Size) [Instrumental Version]", True),
    ("Song (Instr.)", True),
    ("Friends (track - no vocal)", True),        # Led Zeppelin's Companion
    ("Bathroom Sound (track – No Vocals)", True),
    ("Song (without vocals)", True),
    ("Song (No Vocalist Remix)", False),
    ("No Vocals", False),                         # a song called that
    ("Song (Instructions)", False),
    ("Instrumental", False),             # a song called that
    ("The Instrumental Song", False),
    ("Song (Institute Remix)", False),
    ("Song (Instrumentalist Mix)", False),
    ("Song (Live)", False),
    ("", False),
])
def test_instrumental_version_titles(lyrics, title, expected):
    assert lyrics.is_instrumental_version(title) is expected


@pytest.mark.parametrize("text, expected", [
    ("[Instrumental]", True),
    ("(instrumental)", True),
    ("♪ Instrumental ♪", True),
    ("纯音乐，请欣赏", True),                         # KuGou, via lrcmux
    ("此歌曲为没有填词的纯音乐，请您欣赏", True),
    ("Instrumental love\nla la la", False),
    ("♪", False),
    ("", False),
])
def test_instrumental_marker_texts(lyrics, text, expected):
    assert lyrics.is_instrumental_text(text) is expected


class TestCleanText:
    """What sources put around the words (measured in a 2,030-track live
    run, 2026-10-01) is not stored."""

    def test_file_info_alone_is_no_lyrics(self, lyrics):
        # Daft Punk "Motherboard" (an instrumental), from LRCLib.
        motherboard = ("Artist: Daft Punk\r\nAlbum: Random Access Memories"
                       "\r\nTitle: Motherboard\r\n")
        # Pink Floyd "Any Colour You Like" (an instrumental), via lrcmux.
        any_colour = ("[ti:Any Colour You Like (1973)]\n[ar:Pink Floyd]\n"
                      "[al:The Dark Side Of The Moon]\n[by:]\n[offset:0]\n"
                      "Artist: Pink Floyd\nAlbum: The Dark Side of the Moon\n"
                      "Title: Any Colour You Like")
        for text in (motherboard, any_colour, "♫\n\n♪", "", None):
            assert lyrics.clean_text(text, synced=False) == ""

    def test_tags_and_line_endings_go_the_words_stay(self, lyrics):
        text = ("[ti:The Great Gig In The Sky (1973)]\r\n[ar:Pink Floyd]\r\n"
                "\r\n♫\r\n \r\nI am not frightened of dying\r\n"
                "Any time will do, I don't mind\r\n")
        assert lyrics.clean_text(text, synced=False) == (
            "♫\n\nI am not frightened of dying\nAny time will do, I don't mind")

    def test_timestamps_go_unless_synced_is_wanted(self, lyrics):
        # Adele "Hello" on LRCLib: timestamps in its plain lyrics.
        text = "Hello, it's me\n[00:23.54] I was wondering\n[00:29.72][01:10.00] To go"
        assert lyrics.clean_text(text, synced=False) == (
            "Hello, it's me\nI was wondering\nTo go")
        assert lyrics.clean_text(text, synced=True) == text

    def test_credit_lines_above_the_lyrics_go(self, lyrics):
        text = " 作词 : 米津玄師\n 作曲 : 米津玄師\n夢ならばどれほどよかったでしょう"
        assert lyrics.clean_text(text, synced=False) == "夢ならばどれほどよかったでしょう"
        synced = "[00:00.00] 作词 : 米津玄師\n[00:12.34] 夢ならば"
        assert lyrics.clean_text(synced, synced=True) == "[00:12.34] 夢ならば"

    def test_lyrics_that_look_like_a_header_stay(self, lyrics):
        text = "By the rivers of Babylon\nWhere we sat down"
        assert lyrics.clean_text(text, synced=False) == text

    def test_a_title_heading_goes(self, lyrics):
        # Beastie Boys "Pass the Mic", via lrcmux (from Genius).
        text = "Pass the Mic Lyrics\nBeastie Boys\nIf You Can Feel What I'm Feeling"
        assert lyrics.clean_text(text, False, "Pass the Mic", "Beastie Boys") == (
            "If You Can Feel What I'm Feeling")
        # Only a heading naming this song.
        other = "Song Lyrics\nmore"
        assert lyrics.clean_text(other, False, "Pass the Mic", "x") == other

    def test_genius_lookalike_characters_are_undone(self, lyrics):
        # Bad Bunny "Tití Me Preguntó" on Genius: Cyrillic "е", U+2005.
        text = "Tengo una colombiana que mе escribe\nEn un VIP, un​ VIP"
        assert lyrics.clean_text(text, synced=False) == (
            "Tengo una colombiana que me escribe\nEn un VIP, un VIP")
        # A whole word of look-alikes (Lacrimosa "Raubtier", via KuGou).
        german = "Du warst ѕо schüchtern"
        assert lyrics.clean_text(german, synced=False) == "Du warst so schüchtern"
        russian = "Тёплое место, но улицы ждут\nОтпечатков наших ног"
        assert lyrics.clean_text(russian, synced=False) == russian
        # Russian with an English word: the Cyrillic is not all look-alikes.
        mixed = "Москва never sleeps\nА я иду, шагаю по Москве (OK)"
        assert lyrics.clean_text(mixed, synced=False) == mixed


@pytest.mark.parametrize("query, result, close", [
    ("밤편지", "Through the Night (밤편지)", True),
    ("Through the Night", "밤편지 (Through the Night)", True),
    ("夜に駆ける", "Into the Night (夜に駆ける)", True),
    ("밤편지 (Through the Night)", "Through the Night (밤편지)", True),
    # A same-script bracket is a version, not another name for the song.
    ("Live", "Song (Live)", False),
    ("Song", "Other Song (Song)", False),
    ("밤편지", "Palette (팔레트)", False),
])
def test_two_script_titles_match_either_half(lyrics, query, result, close):
    assert (lyrics.title_dist(query, result) <= 0.2) is close


def test_lyrics_under_a_translated_title_beat_a_wrong_instrumental_flag(
        lib, lyrics, lrclib):
    # Measured on lrclib.net: the entries with IU's lyrics are titled
    # "Through the Night (밤편지)"; two flagged instrumental (wrongly) are
    # "밤편지 (Through the Night)". The marker would have been final.
    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry(id=1, artistName="IU", trackName="밤편지 (Through the Night)",
                        instrumental=True, plainLyrics=None, syncedLyrics=None),
           lrclib_entry(id=2, artistName="IU", trackName="Through the Night (밤편지)",
                        plainLyrics="이 밤 그날의 반딧불을", syncedLyrics=None))
    item = add_item(lib, artist="IU", title="밤편지")
    run_lyrics(lyrics, lib)
    item.load()
    assert item.lyrics == "이 밤 그날의 반딧불을"


def test_lrclib_passes_over_an_entry_with_only_file_info(lib, lyrics, lrclib):
    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry(id=1, plainLyrics="Artist: artist\nTitle: title",
                        syncedLyrics=None),
           lrclib_entry(id=2, instrumental=True, plainLyrics=None,
                        syncedLyrics=None, duration=DURATION + 20))
    item = add_item(lib)
    run_lyrics(lyrics, lib)
    item.load()
    assert item.lyrics == "[Instrumental]"


@pytest.mark.parametrize("threads", ["1", "2"])
def test_a_source_with_only_file_info_lets_the_next_one_answer(
        lib, lyrics, requests_mock, lrclib, threads):
    config["lyrics"]["sources"] = ["lrcmux", "lrclib"]
    requests_mock.get(TestLRCMux.URL, json=lrcmux_json(
        lines=[{"text": "[ti:title]"}, {"text": "Artist: artist"},
               {"text": "Title: title"}]))
    lrclib(lrclib_entry(plainLyrics="\r\n[ar:artist]\r\nthe words\r\n",
                        syncedLyrics=None))
    item = add_item(lib)
    run_lyrics(lyrics, lib, "-t", threads)
    item.load()
    assert (item.lyrics, item.lyrics_backend) == ("the words", "lrclib")


def test_artist_dist_allows_only_the_main_artist(lyrics):
    assert lyrics.artist_dist("Elton John & Kiki Dee", "Elton John") == 0
    assert lyrics.artist_dist("A feat. B", "A") == 0
    # Not the other way round: "Simon" is not "Simon & Garfunkel".
    assert lyrics.artist_dist("Simon", "Simon & Garfunkel") > 0.5


def test_an_instrumental_version_keeps_its_marker_in_every_search(lyrics):
    # Without it the vocal song is found, at the same length.
    item = Item(artist="A feat. B", title="Song: Part 2 (Instrumental)",
                artist_sort="")
    titles = {t for _, t in
              lyrics.unique_search_candidates(lyrics.search_pairs(item))}
    assert titles == {"Song: Part 2 (Instrumental)"}


class TestLRCLibAccuracy:
    """Measured 2026-10-01 on lrclib.net: entries titled "(Instrumental)"
    often carry the vocal song's lyrics, at the same length."""

    @pytest.fixture(autouse=True)
    def _sources(self, lib):
        config["lyrics"]["sources"] = ["lrclib"]

    def run(self, lyrics, lib, **item):
        stored = add_item(lib, **item)
        run_lyrics(lyrics, lib)
        stored.load()
        return stored.lyrics

    VOCALS = {"plainLyrics": "vocal lyrics", "syncedLyrics": None}
    FLAGGED = {"instrumental": True, "plainLyrics": None, "syncedLyrics": None}

    def test_an_instrumental_version_takes_only_a_flag(self, lib, lyrics,
                                                      lrclib):
        title = "title (Instrumental)"
        lrclib(lrclib_entry(id=1, trackName=title, plainLyrics="vocal lyrics",
                            syncedLyrics="[00:01.00] vocal lyrics"),
               lrclib_entry(id=2, trackName=title, **self.FLAGGED))
        assert self.run(lyrics, lib, title=title) == "[Instrumental]"

    def test_an_instrumental_version_never_takes_lyrics(self, lib, lyrics,
                                                        lrclib):
        title = "title (Instrumental)"
        lrclib(lrclib_entry(trackName=title, **self.VOCALS),
               lrclib_entry(trackName="title", **self.VOCALS))
        assert self.run(lyrics, lib, title=title) == ""

    def test_a_song_never_takes_its_instrumental_version(self, lib, lyrics,
                                                         lrclib):
        lrclib(lrclib_entry(trackName="title (Instrumental)", **self.FLAGGED),
               lrclib_entry(trackName="title", duration=DURATION + 30,
                            **self.VOCALS))
        assert self.run(lyrics, lib) == "vocal lyrics"

    def test_lyrics_beat_an_instrumental_flag_for_the_same_song(
            self, lib, lyrics, lrclib):
        # The flag is whoever uploaded it, and the marker would be final.
        lrclib(lrclib_entry(**self.FLAGGED),
               lrclib_entry(duration=DURATION + 30, **self.VOCALS))
        assert self.run(lyrics, lib) == "vocal lyrics"

    def test_a_flag_alone_is_still_an_instrumental(self, lib, lyrics, lrclib):
        lrclib(lrclib_entry(**self.FLAGGED))
        assert self.run(lyrics, lib) == "[Instrumental]"

    def test_a_marker_text_is_an_instrumental(self, lib, lyrics, lrclib):
        lrclib(lrclib_entry(plainLyrics="(Instrumental)", syncedLyrics=None))
        assert self.run(lyrics, lib) == "[Instrumental]"

    def test_the_searched_artist_beats_the_main_artist(self, lib, lyrics,
                                                       lrclib):
        # A duet's own entry wins over a solo song of the same name, even a
        # closer, synced one.
        lrclib(lrclib_entry(artistName="artist", plainLyrics="solo"),
               lrclib_entry(artistName="artist & guest", plainLyrics="duet",
                            syncedLyrics=None, duration=DURATION + 30))
        assert self.run(lyrics, lib, artist="artist & guest") == "duet"

    def test_the_main_artist_when_nothing_else(self, lib, lyrics, lrclib):
        lrclib(lrclib_entry(artistName="artist", plainLyrics="solo"))
        assert self.run(lyrics, lib, artist="artist & guest") == "solo"


def test_lyrics_for_an_instrumental_version_are_refused_from_any_source(
        lib, lyrics):
    class Careless(SlowBackend):
        name = "careless"

        def fetch(self, artist, title, *args):
            return Lyrics("vocal lyrics", "careless", "u")

    plugin = lyrics.LyricsPlugin()
    plugin.__dict__["backends"] = [Careless(0)]
    with plugin.item_budget():
        assert plugin.get_lyrics(
            "artist", "title (Instrumental)", "", 100) is None
        assert plugin.get_lyrics(
            "artist", "title", "", 100).text == "vocal lyrics"


# ---------------------------------------------------------------------------
# "not_found" only when every source answered
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("threads", ["1", "2"])
def test_a_source_that_could_not_be_asked_makes_the_track_failed(
        lib, lyrics, monkeypatch, tmp_path, threads):
    config["lyrics"]["sources"] = ["lrclib"]

    def paused(*_):
        raise lyrics.SourceUnavailable("paused for another 10m")

    monkeypatch.setattr(lyrics.LRCLib, "fetch", paused)
    for n in range(lyrics.LyricsPlugin.BACKEND_ERROR_THRESHOLD + 1):
        add_item(lib, title=f"t{n}")
    skips, log = tmp_path / "skips.txt", tmp_path / "l.tsv"

    run_lyrics(lyrics, lib, "-t", threads, "--skip-file", str(skips),
               "--log-file", str(log))
    rows = [r.split("\t")
            for r in log.read_text(encoding="utf-8").splitlines()[1:]]
    # Not skipped next run, and never parked: pausing is not failing.
    assert {(r[1], r[6]) for r in rows} == {
        ("failed", "lrclib: paused for another 10m")}
    assert len(rows) == lyrics.LyricsPlugin.BACKEND_ERROR_THRESHOLD + 1
    assert not skips.exists() or skips.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("threads", ["1", "2"])
def test_a_failed_lookup_never_applies_the_fallback(lib, lyrics, monkeypatch,
                                                    threads):
    # With -f it replaced lyrics the track had on a transient error; with a
    # non-empty fallback the track had "lyrics" and was never retried.
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["fallback"] = "no lyrics"

    def broken(*_):
        raise ValueError("bad JSON")

    monkeypatch.setattr(lyrics.LRCLib, "fetch", broken)
    had = add_item(lib, lyrics="kept")
    empty = add_item(lib)
    run_lyrics(lyrics, lib, "-t", threads, "-f", "artist:artist")
    had.load()
    empty.load()
    assert (had.lyrics, empty.lyrics) == ("kept", "")


def test_a_confirmed_miss_still_applies_the_fallback(lib, lyrics, lrclib):
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["fallback"] = "no lyrics"
    lrclib()
    item = add_item(lib)
    run_lyrics(lyrics, lib)
    item.load()
    assert item.lyrics == "no lyrics"


def test_genius_giving_up_on_a_track_makes_it_failed(lib, lyrics):
    # It used to return None, "Genius has no lyrics", so the track went to
    # the skip file although Genius was never really asked.
    c = FakeGeniusClient("a", [challenge(lyrics)] * 50)
    g = make_genius(lyrics, [c], genius_rotations=1)
    plugin = lyrics.LyricsPlugin()
    plugin.__dict__["backends"] = [g]
    item = Item(artist="artist", title="title", album="", length=100)
    found, problems = plugin.find_lyrics_noting(item)
    assert found is None
    assert problems == ["genius: Cloudflare challenge on 2 exits in a row"]
    assert not plugin._backend_on_cooldown("genius")


def test_no_usable_source_refuses_to_run(lib, lyrics, tmp_path, caplog):
    # A typo in lyrics.sources ("irclib") left no source at all, and every
    # track was "not_found": all of them would go to the skip file.
    from beets.ui import UserError

    config["lyrics"]["sources"] = ["irclib"]
    skips = tmp_path / "skips.txt"
    add_item(lib)
    with pytest.raises(UserError, match="no usable source"):
        run_lyrics(lyrics, lib, "--skip-file", str(skips))
    assert not skips.exists()
    assert "unknown lyrics source(s) irclib" in caplog.text


def test_configured_paths_expand_the_home_dir(lib, lyrics, lrclib, tmp_path,
                                              monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["skip_file"] = "~/skips.txt"
    config["lyrics"]["log_file"] = "~/log.tsv"
    config["lyrics"]["error_log"] = "~/errors.txt"
    lrclib()
    item = add_item(lib)

    run_lyrics(lyrics, lib)
    skipped = (tmp_path / "skips.txt").read_text(encoding="utf-8").split()
    assert skipped == [str(item.id)]
    assert (tmp_path / "log.tsv").exists()
    assert (tmp_path / "errors.txt").exists()


@pytest.mark.parametrize("threads", ["1", "2"])
def test_progress_has_the_rate_and_time_left(lib, lyrics, lrclib, monkeypatch,
                                             threads):
    config["lyrics"]["sources"] = ["lrclib"]
    monkeypatch.setattr(lyrics.LyricsPlugin, "PROGRESS_EVERY", 2)
    said = []
    monkeypatch.setattr(lyrics.LyricsPlugin, "info",
                        lambda self, msg, *a: said.append(msg.format(*a)))
    lrclib()
    for n in range(5):
        add_item(lib, title=f"t{n}")

    run_lyrics(lyrics, lib, "-t", threads)
    lines = [s for s in said if s.startswith("Progress")]
    assert [s.split(",")[0] for s in lines] == [
        "Progress: 2/5 processed", "Progress: 4/5 processed"]
    assert lines[0].endswith(" left")


# ---------------------------------------------------------------------------
# A local mirror with the proxy configured
# ---------------------------------------------------------------------------


#: The mirror sheds its next MIRROR_BUSY[0] requests (503 + Retry-After: 0).
MIRROR_BUSY = [0]


class _Mirror(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        busy = MIRROR_BUSY[0] > 0
        if busy:
            MIRROR_BUSY[0] -= 1
            body, status = b'{"message": "busy"}', 503
        elif self.path.startswith("/api/search"):
            body, status = json.dumps([lrclib_entry()]).encode(), 200
        else:
            body, status = b'{"message": "not found"}', 404
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if busy:
            self.send_header("Retry-After", "0")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def mirror():
    """A local LRCLIB that knows one song."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mirror)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize("url, local", [
    ("http://127.0.0.1:3300/api", True),
    ("http://localhost:3300/api", True),
    ("http://[::1]:3300/api", True),
    ("http://100.64.10.14:3300/api", True),     # the tailnet
    ("http://192.168.1.5/api", True),
    ("http://lrclib:3300/api", True),          # a docker service name
    ("http://mirror.lan/api", True),
    ("https://lrclib.net/api", False),
    ("https://api.lrcmux.dev/get", False),
    ("http://8.8.8.8/x", False),
])
def test_which_hosts_bypass_the_proxy(lyrics, url, local):
    assert lyrics.bypasses_proxy(url) is local


def test_no_proxy_hosts_bypass_it_too(lyrics, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "mirror.example.com")
    lyrics._bypasses_proxy.cache_clear()
    try:
        assert lyrics.bypasses_proxy("http://mirror.example.com/api")
    finally:
        lyrics._bypasses_proxy.cache_clear()


@pytest.mark.parametrize("value, hosts", [
    (["lrclib.net"], ("lrclib.net",)),
    ("lrclib.net, .example.org", ("lrclib.net", "example.org")),
    (["*.lrclib.net", "LRCLIB.NET:443", "10.0.0.0/8"], ("lrclib.net", "10.0.0.0/8")),
    ([], ()),
])
def test_the_no_proxy_option_is_read(lib, lyrics, value, hosts):
    config["lyrics"]["no_proxy"] = value
    lyrics.LyricsPlugin()
    assert lyrics.LyricsSession.no_proxy == hosts


@pytest.mark.parametrize("url, direct", [
    ("https://lrclib.net/api/search", True),
    ("https://LRCLIB.net:443/api/get", True),
    ("https://api.lrclib.net/x", True),        # a subdomain
    ("https://notlrclib.net/x", False),        # not just any suffix
    ("https://api.lrcmux.dev/get", False),
    ("http://203.0.113.9/x", True),            # in the listed range
    ("http://8.8.8.8/x", False),
])
def test_no_proxy_hosts_are_asked_directly(lib, lyrics, url, direct):
    config["lyrics"]["proxy"] = "http://rotator:3128"
    config["lyrics"]["no_proxy"] = ["lrclib.net", "203.0.113.0/24"]
    plugin = lyrics.LyricsPlugin()
    session = lyrics.LRCLib(plugin.config, plugin._log).session
    assert lyrics.bypasses_proxy(url) is direct
    adapter = session.get_adapter(url)
    assert isinstance(adapter, lyrics.DirectAdapter) is direct
    # Direct, the unproxied retry policy: Retry-After honoured, 403 final.
    assert (type(adapter.max_retries) is lyrics.CappedRetry) is direct


def test_no_proxy_star_asks_everything_directly(lib, lyrics):
    config["lyrics"]["proxy"] = "http://rotator:3128"
    config["lyrics"]["no_proxy"] = "*"
    lyrics.LyricsPlugin()
    assert lyrics.bypasses_proxy("https://api.lrcmux.dev/get")


@pytest.mark.parametrize("threads", ["1", "2"])
def test_a_no_proxy_host_works_with_the_proxy_down(lib, lyrics, mirror,
                                                   monkeypatch, threads):
    # A public-looking name, resolved to the local mirror stub: through
    # the (unreachable) proxy every request would fail.
    real = socket.getaddrinfo
    port = mirror.rsplit(":", 1)[1]

    def resolve(host, *args, **kwargs):
        if host == "lyrics.example.net":
            host = "127.0.0.1"
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["lrclib"]["url"] = f"http://lyrics.example.net:{port}/api"
    config["lyrics"]["proxy"] = "http://127.0.0.1:9"
    config["lyrics"]["no_proxy"] = ["example.net"]
    item = add_item(lib)
    run_lyrics(lyrics, lib, "-t", threads)
    item.load()
    assert item.lyrics == "plain"


def test_a_proxied_session_asks_local_hosts_directly(lib, lyrics):
    config["lyrics"]["proxy"] = "http://rotator:3128"
    plugin = lyrics.LyricsPlugin()
    session = lyrics.LRCLib(plugin.config, plugin._log).session
    public = session.get_adapter("https://lrclib.net/api/search")
    local = session.get_adapter("http://127.0.0.1:3300/api/search")
    assert type(public.max_retries) is lyrics.RotatingRetry
    assert isinstance(local, lyrics.DirectAdapter)
    # The unproxied policy: Retry-After honoured (a mirror's load shedding
    # answers 503 + Retry-After: 1), a 403 final.
    assert type(local.max_retries) is lyrics.CappedRetry
    assert local.max_retries.respect_retry_after_header
    assert 403 not in local.max_retries.status_forcelist


@pytest.mark.parametrize("threads", ["1", "2"])
def test_a_local_mirror_works_with_the_proxy_set(lib, lyrics, mirror,
                                                 threads):
    # Sent through the proxy, every request to it failed and the source was
    # parked. The proxy here is not even there.
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["lrclib"]["url"] = f"{mirror}/api"
    config["lyrics"]["proxy"] = "http://127.0.0.1:9"
    item = add_item(lib)
    run_lyrics(lyrics, lib, "-t", threads)
    item.load()
    assert item.lyrics == "plain"


@pytest.mark.parametrize("threads", ["1", "2"])
def test_a_busy_mirror_is_waited_out(lib, lyrics, mirror, monkeypatch,
                                     threads):
    # LRCLIB's own load shedding, which a mirror runs too: more busy
    # answers in a row than ``total`` retries allows still end in lyrics.
    monkeypatch.setattr(lyrics.CappedRetry, "BUSY_SPREAD", 0)
    config["lyrics"]["sources"] = ["lrclib"]
    config["lyrics"]["lrclib"]["url"] = f"{mirror}/api"
    config["lyrics"]["proxy"] = "http://127.0.0.1:9"
    MIRROR_BUSY[0] = lyrics.CappedRetry.BUSY_RETRIES
    try:
        item = add_item(lib)
        run_lyrics(lyrics, lib, "-t", threads)
    finally:
        MIRROR_BUSY[0] = 0
    item.load()
    assert item.lyrics == "plain"


# ---------------------------------------------------------------------------
# The request watchdog
# ---------------------------------------------------------------------------


class _Conn:
    def __init__(self):
        self.sock, self.peer = socket.socketpair()

    def cut(self):
        """Whether the socket was shut down."""
        try:
            self.sock.send(b"x")
        except OSError:
            return True
        return False


def test_a_connection_back_in_the_pool_is_never_cut(lyrics):
    # Another thread may already be using it for its own request.
    guard, conn = lyrics._RequestDeadline(), _Conn()
    guard.attach(conn)
    guard.release(conn)
    guard.fire()
    assert not conn.cut()


def test_a_finished_request_is_never_cut(lyrics):
    guard, conn = lyrics._RequestDeadline(), _Conn()
    guard.attach(conn)
    guard.finish()
    guard.fire()
    assert not conn.cut() and not guard.fired


def test_the_watchdog_fires_due_guards_only(lyrics):
    dog = lyrics._Watchdog()
    soon, later, done = (lyrics._RequestDeadline() for _ in range(3))
    conns = [_Conn() for _ in range(3)]
    for guard, conn in zip((soon, later, done), conns):
        guard.attach(conn)
    now = time.monotonic()
    dog.watch(now + 30, later)
    dog.watch(now + 0.05, done)
    dog.watch(now + 0.1, soon)
    done.finish()
    time.sleep(0.4)
    assert soon.fired and conns[0].cut()
    assert not later.fired and not conns[1].cut()
    assert not done.fired and not conns[2].cut()


# ---------------------------------------------------------------------------
# Commits in batches on the threaded path
# ---------------------------------------------------------------------------


def test_a_commit_batch_commits_on_its_interval(lib, lyrics):
    import sqlite3

    item = add_item(lib)
    batch = lyrics.CommitBatch(lib, 60)
    other = sqlite3.connect(os.fsdecode(lib.path))

    def stored():
        return other.execute("SELECT lyrics FROM items WHERE id = ?",
                             (item.id,)).fetchone()[0]

    batch.begin()
    item.lyrics = "batched"
    item.store()
    batch.tick()                    # not 60s old yet
    assert stored() == ""
    batch.commit()
    assert stored() == "batched"
    other.close()


@pytest.mark.parametrize("threads", ["1", "3"])
def test_ctrl_c_keeps_what_was_done(lib, lyrics, lrclib, monkeypatch,
                                    tmp_path, threads):
    # A bulk run takes days and gets interrupted: everything handled before
    # the interrupt is in the database, the skip file and the log, and the
    # rerun picks up the rest.
    import sqlite3

    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry(trackName="hit"))
    items = [add_item(lib, title="hit" if n % 2 else "miss") for n in range(8)]
    real = lyrics.LyricsPlugin._apply_lyrics
    applied = []

    def apply(self, item, *args, **kwargs):
        if len(applied) == 4:
            raise KeyboardInterrupt
        applied.append(item.id)
        return real(self, item, *args, **kwargs)

    monkeypatch.setattr(lyrics.LyricsPlugin, "_apply_lyrics", apply)
    skips, log = tmp_path / "skips.txt", tmp_path / "l.tsv"
    with pytest.raises(KeyboardInterrupt):
        run_lyrics(lyrics, lib, "-t", threads, "-s", str(skips),
                   "--log-file", str(log))

    other = sqlite3.connect(os.fsdecode(lib.path), timeout=0)
    stored = dict(other.execute("SELECT id, lyrics FROM items"))
    other.execute("BEGIN IMMEDIATE")  # nothing left holding the write lock
    other.rollback()
    other.close()
    by_title = {i.id: i.title for i in items}
    assert {i for i in applied if by_title[i] == "hit"} == {
        i for i, text in stored.items() if text}
    skipped = {int(x) for x in skips.read_text(encoding="utf-8").split()}
    assert skipped == {i for i in applied if by_title[i] == "miss"}
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1 + 4

    monkeypatch.setattr(lyrics.LyricsPlugin, "_apply_lyrics", real)
    run_lyrics(lyrics, lib, "-t", threads, "-s", str(skips))
    for item in items:
        item.load()
        assert bool(item.lyrics) == (item.title == "hit")


def test_a_threaded_run_loads_items_without_holding_the_write_lock(
        lib, lyrics, lrclib, monkeypatch):
    """Loading the next items (a chunk query, then items already done) can
    take seconds on the music server's library. Inside an open batch that
    held the write lock past beets' 5s busy timeout, and a concurrent
    ``beet import`` failed with "database is locked" (2026-10-06)."""
    import sqlite3

    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry())
    monkeypatch.setattr(lyrics.LyricsPlugin, "LOAD_CHUNK", 2)
    monkeypatch.setattr(lyrics.LyricsPlugin, "COMMIT_INTERVAL", 60.0)
    for n in range(30):
        add_item(lib, lyrics="present" if n % 3 == 0 else "")
    locked = []
    real = Library.items

    def items(self, *args, **kwargs):
        other = sqlite3.connect(os.fsdecode(lib.path), timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        except sqlite3.OperationalError:
            locked.append(True)
        finally:
            other.close()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Library, "items", items)
    run_lyrics(lyrics, lib, "-t", "2")
    assert locked == []


def test_a_threaded_run_leaves_the_database_unlocked(lib, lyrics, lrclib):
    import sqlite3

    config["lyrics"]["sources"] = ["lrclib"]
    lrclib(lrclib_entry())
    items = [add_item(lib) for _ in range(6)]
    run_lyrics(lyrics, lib, "-t", "3")
    for item in items:
        item.load()
        assert item.lyrics == "plain"
    other = sqlite3.connect(os.fsdecode(lib.path), timeout=0)
    other.execute("BEGIN IMMEDIATE")  # raises if a write lock were held
    other.rollback()
    other.close()

